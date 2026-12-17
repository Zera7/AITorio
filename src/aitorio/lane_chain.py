"""Compact one-line lane-sharing item chain.

All machines stand in one horizontal line.  In the two-producer variant the
left producers share one dual-lane supplied-input row above them and a vertical
supplier feed on the far left; their outputs merge onto one dual-lane belt
below the machine row that feeds the consumer row.  The multi-stage variant
lays internal row buses directly from the inserted block geometry.  Every
coordinate is derived from instantiated block ports and the plan DAG (no
recipe/item/coordinate hard-coding).
"""
from __future__ import annotations

import math
from collections import defaultdict

from .config import Config
from .model import BBox, BlockInstance, Entity, Layout, Net, Plan, Port, PortRef, Registry, Wire
from .routing import place_power

DIR_N, DIR_E, DIR_S, DIR_W = 0, 4, 8, 12
_DIRS = {0: (0, -1), 4: (1, 0), 8: (0, 1), 12: (-1, 0)}

_PRODUCER_PREFIX = "lane|producer|"
_CONSUMER_PREFIX = "lane|row|"
_LINE_PREFIX = "lane|line|"


def _producer_line_key(b: BlockInstance) -> tuple[int, str]:
    """Leftmost producer is the one with west-edge unique inputs."""
    has_unique = any(p.kind == "item" and p.role == "input" and p.x < 0
                     for p in b.ports)
    return (0 if has_unique else 1, b.recipe)


def _producer_blocks(blocks: list[BlockInstance]) -> list[BlockInstance]:
    return sorted([b for b in blocks if str(b.template).startswith(_PRODUCER_PREFIX)],
                  key=_producer_line_key)


def _consumer_rows(blocks: list[BlockInstance]) -> list[BlockInstance]:
    return [b for b in blocks if str(b.template).startswith(_CONSUMER_PREFIX)]


def _port_ref(block_id: str, port: Port) -> PortRef:
    return PortRef(block_id=block_id, port_id=port.port_id, x=port.x, y=port.y,
                   direction=port.direction)


def _terminal_ref(terminal_id: str, x: int, y: int, direction: int = DIR_E) -> PortRef:
    return PortRef(block_id=terminal_id, port_id=terminal_id, x=x, y=y, direction=direction)


def _companions(item: str, mixed_pairs: set[tuple[str, str]]) -> list[str]:
    out: set[str] = set()
    for a, b in mixed_pairs:
        if a == item:
            out.add(b)
        elif b == item:
            out.add(a)
    return sorted(out)


def _bbox_of(entities: list[Entity]) -> BBox:
    xs = [e.x for e in entities if not e.virtual]
    ys = [e.y for e in entities if not e.virtual]
    xe = [e.x + e.width for e in entities if not e.virtual]
    ye = [e.y + e.height for e in entities if not e.virtual]
    if not xs:
        return BBox()
    minx, miny, maxx, maxy = min(xs), min(ys), max(xe), max(ye)
    return BBox(min_x=minx, min_y=miny, max_x=maxx, max_y=maxy,
                width=maxx - minx, height=maxy - miny, area=(maxx - minx) * (maxy - miny))


def _stamp_occupied(occupied: set[tuple[int, int]], e: Entity) -> None:
    for dx in range(e.width):
        for dy in range(e.height):
            occupied.add((e.x + dx, e.y + dy))


def _backpressure_warnings(plan: Plan) -> list[dict]:
    warnings: list[dict] = []
    for item, surplus in sorted(plan.surplus.items()):
        if plan.surplus_mode.get(item) == "backpressure":
            warnings.append({
                "code": "surplus_backpressure", "severity": "info", "item": item,
                "rate": round(float(surplus), 6), "mode": "backpressure",
                "message": f"surplus {surplus:.3g}/s of {item} fills the belt; "
                           f"no terminal is routed",
            })
    return warnings


def _terminal_entity(item: str, role: str, kind: str, x: int, y: int,
                     entity_id: str) -> Entity:
    return Entity(
        entity_id=entity_id, name="supplied-terminal" if role == "producer" else "product-terminal",
        kind="terminal", x=x, y=y, width=1, height=1, direction=0, layer="terminals",
        item=item, fluid=item if kind == "fluid" else None, virtual=True, electric=False,
        extra={"role": role, "kind": kind},
    )


class _Builder:
    """Place lane-chain belts, terminals and nets on top of instantiated blocks."""

    def __init__(self, entities: list[Entity], blocks: list[BlockInstance],
                 plan: Plan, reg: Registry, cfg: Config):
        self.entities = entities
        self.blocks = blocks
        self.plan = plan
        self.reg = reg
        self.cfg = cfg
        self.belt_name = cfg.tiers.belt_max or "transport-belt"
        self.belt_cap = reg.belts[self.belt_name].items_per_s
        self.new_entities: list[Entity] = []
        self.terminals: list[Entity] = []
        self.nets: list[Net] = []
        self.occupied: set[tuple[int, int]] = set()
        self.terminal_tiles: set[tuple[int, int]] = set()
        for e in self.entities:
            if e.virtual or e.kind not in ("machine", "inserter", "belt", "splitter", "pipe"):
                continue
            _stamp_occupied(self.occupied, e)

    def add_belt(self, x: int, y: int, direction: int, item: str,
                 role: str | None = None, lanes: list[str] | None = None) -> Entity:
        tile = (x, y)
        if tile in self.occupied:
            raise RuntimeError(f"lane chain: belt collision at {tile}")
        self.occupied.add(tile)
        extra = {"role": role} if role else {}
        if lanes:
            entity = Entity(
                entity_id=f"belt:lanes:{x}:{y}", name=self.belt_name, kind="belt",
                x=x, y=y, width=1, height=1, direction=direction, layer="belts",
                item=None, lanes=list(lanes), net_id=None, electric=False, extra=extra,
            )
        else:
            entity = Entity(
                entity_id=f"belt:{item}:{x}:{y}", name=self.belt_name, kind="belt",
                x=x, y=y, width=1, height=1, direction=direction, layer="belts",
                item=item, net_id=f"net:{item}", electric=False, extra=extra,
            )
        self.new_entities.append(entity)
        return entity

    def add_net(self, item: str, rate: float, source: PortRef, sinks: list[PortRef],
                tiles: list[list[int]], *, mixed_with: list[str] | None = None,
                deficit: float = 0.0) -> None:
        self.nets.append(Net(
            net_id=f"net:{item}", kind="belt", item=item, rate=rate,
            capacity=self.belt_cap, util=round(rate / self.belt_cap, 6),
            source=source, sinks=sinks, tiles=tiles,
            mixed_with=mixed_with or [], deficit=deficit,
        ))

    def place_terminal(self, base: tuple[int, int], item: str, role: str,
                       entity_id: str, offsets: list[tuple[int, int]]) -> tuple[int, int]:
        for dx, dy in offsets:
            tile = (base[0] + dx, base[1] + dy)
            if tile in self.occupied or tile in self.terminal_tiles:
                continue
            self.terminal_tiles.add(tile)
            self.terminals.append(_terminal_entity(item, role, "item", tile[0], tile[1],
                                                   entity_id))
            return tile
        raise RuntimeError(f"lane chain: no compact terminal slot near {base} for {item}")

    def build_supply(self) -> None:
        """Lay the shared dual-lane input row and unique producer feeds."""
        producers = _producer_blocks(self.blocks)
        inputs: dict[str, list[tuple[BlockInstance, Port]]] = defaultdict(list)
        for b in producers:
            for p in b.ports:
                if p.kind == "item" and p.role == "input":
                    inputs[p.item].append((b, p))
        items = sorted(inputs)
        shared = [it for it in items if len(inputs[it]) == 2]
        unique = [it for it in items if len(inputs[it]) == 1]
        if len(shared) != 2 or len(shared) + len(unique) != len(items):
            raise RuntimeError("lane chain: expected two shared plus unique supplied inputs")
        shared_ports = [(it, b, p) for it in shared for b, p in inputs[it]]
        row_y = shared_ports[0][2].y
        if any(p.y != row_y for _it, _b, p in shared_ports):
            raise RuntimeError("lane chain: shared supply ports must share one row")
        min_x = min(p.x for _it, _b, p in shared_ports)
        max_x = max(p.x for _it, _b, p in shared_ports)
        for x in range(min_x, max_x + 1):
            self.add_belt(x, row_y, DIR_E, "", role="input_port", lanes=list(shared))
        shared_tiles = {(x, row_y) for x in range(min_x, max_x + 1)}
        shared_term_pos: dict[str, tuple[int, int]] = {}
        for item in shared:
            shared_term_pos[item] = self.place_terminal(
                (min_x, row_y), item, "producer", f"terminal:supplied:{item}",
                [(-1, 0), (0, -1), (0, 1), (1, 0), (-1, -1)])
        for item in shared:
            sinks = sorted(inputs[item], key=lambda pair: (pair[1].x, pair[1].y))
            refs = [_port_ref(b.block_id, p) for b, p in sinks]
            tx, ty = shared_term_pos[item]
            terminal_id = f"terminal:supplied:{item}"
            rate = round(sum(p.flow for _, p in sinks), 9)
            tiles = set(shared_tiles) | {(tx, ty)} | {(p.x, p.y) for _, p in sinks}
            self.add_net(
                item, rate, _terminal_ref(terminal_id, tx, ty), refs,
                [[x, y] for x, y in sorted(tiles)],
                mixed_with=[other for other in shared if other != item], deficit=0.0,
            )
        for item in unique:
            sinks = inputs[item]
            if len(sinks) != 1:
                raise RuntimeError("lane chain: unique supplied input needs one sink")
            b, p = sinks[0]
            self.add_belt(p.x, p.y, DIR_E, item, role="input_port")
            tx, ty = self.place_terminal(
                (p.x, p.y), item, "producer", f"terminal:supplied:{item}",
                [(-1, 0), (0, -1), (0, 1), (1, 0)])
            terminal_id = f"terminal:supplied:{item}"
            rate = round(p.flow, 9)
            tiles = {(p.x, p.y), (tx, ty)}
            self.add_net(
                item, rate, _terminal_ref(terminal_id, tx, ty), [_port_ref(b.block_id, p)],
                [[x, y] for x, y in sorted(tiles)], deficit=0.0,
            )

    def build_outputs(self) -> None:
        """Merge producer outputs onto one dual-lane belt feeding the consumer."""
        producers = _producer_blocks(self.blocks)
        consumers = _consumer_rows(self.blocks)
        if len(producers) != 2 or len(consumers) != 1:
            raise RuntimeError("lane chain: expected two producers and one consumer")
        consumer = consumers[0]
        out_ports: list[tuple[BlockInstance, Port, str]] = []
        for b in producers:
            port = next((q for q in b.ports if q.kind == "item" and q.role == "output"), None)
            if port is None or port.item is None:
                raise RuntimeError(f"lane chain: missing output port on {b.block_id}")
            out_ports.append((b, port, port.item))
        in_ports = [q for q in consumer.ports if q.kind == "item" and q.role == "input"]
        in_ports.sort(key=lambda q: q.lane)
        if len(in_ports) != 2:
            raise RuntimeError("lane chain: consumer needs two input ports")
        lane_items = [out_ports[0][2], out_ports[1][2]]
        if [q.item for q in in_ports] != lane_items:
            raise RuntimeError("lane chain: consumer lane order does not match producers")
        target_y = in_ports[0].y
        target_x = in_ports[0].x
        p1_port, p2_port = out_ports[0][1], out_ports[1][1]
        if p1_port.y != target_y or p2_port.y != target_y:
            raise RuntimeError("lane chain: producer outputs must align with consumer input row")
        if not (p1_port.x < p2_port.x < target_x):
            raise RuntimeError("lane chain: unexpected horizontal order of output ports")
        route_tiles: dict[str, set[tuple[int, int]]] = {it: set() for it in lane_items}
        for x in range(p1_port.x, target_x):
            if x < p2_port.x:
                item = lane_items[0]
                self.add_belt(x, target_y, DIR_E, item, role="input_port")
                route_tiles[item].add((x, target_y))
            else:
                self.add_belt(x, target_y, DIR_E, "", role="input_port",
                              lanes=list(lane_items))
                for item in lane_items:
                    route_tiles[item].add((x, target_y))
        for idx, item in enumerate(lane_items):
            pb, port, _ = out_ports[idx]
            sink = in_ports[idx]
            other = lane_items[1 - idx]
            rate = round(max(port.flow, sink.flow), 9)
            tiles = set(route_tiles[item]) | {(port.x, port.y), (sink.x, sink.y)}
            self.add_net(
                item, rate, _port_ref(pb.block_id, port),
                [_port_ref(consumer.block_id, sink)],
                [[x, y] for x, y in sorted(tiles)], mixed_with=[other],
            )
        product_port = next((q for q in consumer.ports
                             if q.kind == "item" and q.role == "output"), None)
        if product_port is None or product_port.item is None:
            raise RuntimeError("lane chain: consumer has no product port")
        item = product_port.item
        entity_id = f"terminal:product:{item}"
        tx, ty = self.place_terminal(
            (product_port.x, product_port.y), item, "consumer", entity_id,
            [(1, 0), (0, -1), (0, 1), (-1, 0)])
        rate = round(max(product_port.flow, self.plan.products.get(item, 0.0)), 9)
        self.add_net(
            item, rate, _port_ref(consumer.block_id, product_port),
            [_terminal_ref(entity_id, tx, ty)],
            [[product_port.x, product_port.y], [tx, ty]],
        )


    def _arm_tiles(
        self,
    ) -> tuple[dict[str, list[tuple[int, int]]], dict[str, list[tuple[int, int]]]]:
        """Collect pickup/drop tiles of input/output inserters keyed by item."""
        input_pickups: dict[str, list[tuple[int, int]]] = defaultdict(list)
        output_drops: dict[str, list[tuple[int, int]]] = defaultdict(list)
        for e in self.entities:
            if e.kind != "inserter":
                continue
            role = str((e.extra or {}).get("role") or "")
            items = list(e.items) if e.items else ([e.item] if e.item else [])
            pick = e.pickup_direction if e.pickup_direction is not None else e.direction
            drop = e.drop_direction if e.drop_direction is not None else e.direction
            pdx, pdy = _DIRS[int(pick)]
            ddx, ddy = _DIRS[int(drop)]
            pickup = (e.x + pdx * int(e.pickup_distance), e.y + pdy * int(e.pickup_distance))
            drop_tile = (e.x + ddx * int(e.drop_distance), e.y + ddy * int(e.drop_distance))
            if role == "input":
                for item in items:
                    input_pickups[item].append(pickup)
            elif role == "output":
                for item in items:
                    output_drops[item].append(drop_tile)
        return input_pickups, output_drops

    def _multi_intervals(
        self,
        input_pickups: dict[str, list[tuple[int, int]]],
        output_drops: dict[str, list[tuple[int, int]]],
        source_ports: dict[str, list[tuple[BlockInstance, Port]]],
        sink_ports: dict[str, list[tuple[BlockInstance, Port]]],
        consumer: BlockInstance,
        consumer_input_items: set[str],
        product_item: str,
        top_y: int,
        bottom_y: int,
    ) -> dict[str, tuple[int, int, int]]:
        """Derive each item's horizontal bus interval on the top/bottom row."""
        all_items = sorted(set(self.plan.supplied) | set(self.plan.products)
                           | set(source_ports) | set(sink_ports))
        intervals: dict[str, tuple[int, int, int]] = {}
        for item in all_items:
            tiles = input_pickups.get(item, []) + output_drops.get(item, [])
            if not tiles:
                raise RuntimeError(f"lane multi-chain: no arm tiles for {item}")
            ys = {t[1] for t in tiles}
            if len(ys) != 1:
                raise RuntimeError(f"lane multi-chain: item {item} uses multiple rows {ys}")
            y = next(iter(ys))
            if y not in (top_y, bottom_y):
                raise RuntimeError(f"lane multi-chain: unexpected row {y} for {item}")
            if item == product_item:
                continue
            if item in self.plan.supplied:
                xs = [t[0] for t in input_pickups.get(item, [])]
                if not xs:
                    raise RuntimeError(f"lane multi-chain: supplied item {item} unused")
                start, end = min(xs), max(xs)
            else:
                drops = output_drops.get(item, [])
                picks = input_pickups.get(item, [])
                if not drops:
                    raise RuntimeError(f"lane multi-chain: produced item {item} has no output")
                start = min(t[0] for t in drops)
                end = max([t[0] for t in picks], default=start)
            if item in consumer_input_items:
                end = min(end, consumer.x - 1)
            if end < start:
                raise RuntimeError(f"lane multi-chain: empty interval for {item}")
            intervals[item] = (y, start, end)
        return intervals

    def _lay_multi_rows(
        self,
        intervals: dict[str, tuple[int, int, int]],
        output_drops: dict[str, list[tuple[int, int]]],
        top_y: int,
        bottom_y: int,
    ) -> tuple[dict[str, set[tuple[int, int]]], set[tuple[str, str]]]:
        """Place eastbound row buses for all intervals and return tile sets."""
        mixed_pairs: set[tuple[str, str]] = set()
        for e in self.entities:
            if e.kind == "belt" and len(e.lanes) >= 2:
                for i in range(len(e.lanes)):
                    for j in range(i + 1, len(e.lanes)):
                        ia, ib = sorted((e.lanes[i], e.lanes[j]))
                        mixed_pairs.add((ia, ib))
        item_tiles: dict[str, set[tuple[int, int]]] = defaultdict(set)
        for y in sorted({v[0] for v in intervals.values()}):
            row_items = [(it, s, e) for it, (_yy, s, e) in intervals.items() if _yy == y]
            if not row_items:
                continue
            min_x = min(s for _, s, _ in row_items)
            max_x = max(e for _, _, e in row_items)
            # Output arms drop onto the shared row from the machine side: the
            # top row receives from the south (far lane = north = lane 0), the
            # bottom row from the north (far lane = south = lane 1).  Keep that
            # item on its physically reachable lane when choosing lane order.
            drop_lane = 0 if y == top_y else 1 if y == bottom_y else None
            prefs: dict[str, int] = {}
            if drop_lane is not None:
                for it, _s, _e in row_items:
                    if any(ty == y for _tx, ty in output_drops.get(it, [])):
                        prefs[it] = drop_lane
            for x in range(min_x, max_x + 1):
                active = sorted(it for it, s, e in row_items if s <= x <= e)
                if not active:
                    continue
                if len(active) == 1:
                    self.add_belt(x, y, DIR_E, active[0], role="input_port")
                elif len(active) == 2:
                    ordered = active
                    if len(prefs) == 1:
                        only = next(iter(prefs))
                        other = active[1] if active[0] == only else active[0]
                        ordered = ([only, other] if prefs[only] == 0
                                   else [other, only])
                    elif len(prefs) == 2 and len(set(prefs.values())) == 2:
                        ordered = sorted(active, key=lambda it: prefs[it])
                    self.add_belt(x, y, DIR_E, "", role="input_port", lanes=ordered)
                    ia, ib = sorted(ordered)
                    mixed_pairs.add((ia, ib))
                else:
                    raise RuntimeError(f"lane multi-chain: >2 items on row {y} at x={x}")
                for it in active:
                    item_tiles[it].add((x, y))
        return item_tiles, mixed_pairs

    def build_multichain(self) -> None:
        """Lay top/bottom row buses for a multi-stage lane line."""
        consumers = _consumer_rows(self.blocks)
        if len(consumers) != 1:
            raise RuntimeError("lane multi-chain: expected one consumer row")
        consumer = consumers[0]
        in_ports = [p for p in consumer.ports if p.kind == "item" and p.role == "input"]
        out_ports = [p for p in consumer.ports if p.kind == "item" and p.role == "output"]
        if len(in_ports) != 2 or len(out_ports) != 1:
            raise RuntimeError("lane multi-chain: unsupported consumer ports")
        bottom_y = in_ports[0].y
        top_y = out_ports[0].y
        consumer_input_items = {p.item for p in in_ports}
        product_item = out_ports[0].item
        if product_item is None:
            raise RuntimeError("lane multi-chain: missing product item")
        input_pickups, output_drops = self._arm_tiles()
        source_ports: dict[str, list[tuple[BlockInstance, Port]]] = defaultdict(list)
        sink_ports: dict[str, list[tuple[BlockInstance, Port]]] = defaultdict(list)
        for b in self.blocks:
            for p in b.ports:
                if p.kind != "item":
                    continue
                (source_ports if p.role == "output" else sink_ports)[p.item].append((b, p))
        intervals = self._multi_intervals(
            input_pickups, output_drops, source_ports, sink_ports, consumer,
            consumer_input_items, product_item, top_y, bottom_y)
        item_tiles, mixed_pairs = self._lay_multi_rows(
            intervals, output_drops, top_y, bottom_y)

        for item in sorted(self.plan.supplied):
            if item not in intervals:
                raise RuntimeError(f"lane multi-chain: missing supplied interval {item}")
            y, start, _end = intervals[item]
            terminal_id = f"terminal:supplied:{item}"
            tx, ty = self.place_terminal(
                (start, y), item, "producer", terminal_id,
                [(-1, 0), (0, -1), (0, 1), (1, 0), (-1, -1), (1, -1)])
            sinks = sorted(sink_ports.get(item, []),
                           key=lambda pair: (pair[1].x, pair[1].y, pair[0].block_id))
            if not sinks:
                raise RuntimeError(f"lane multi-chain: supplied item {item} has no sinks")
            refs = [_port_ref(b.block_id, p) for b, p in sinks]
            rate = round(sum(p.flow for _, p in sinks), 9)
            net_tiles = set(item_tiles[item]) | {(tx, ty)} | {(p.x, p.y) for _, p in sinks}
            self.add_net(
                item, rate, _terminal_ref(terminal_id, tx, ty), refs,
                [[x, y] for x, y in sorted(net_tiles)],
                mixed_with=_companions(item, mixed_pairs), deficit=0.0,
            )
        for item in sorted(set(source_ports) - {product_item}):
            sources = source_ports[item]
            sinks = sorted(sink_ports.get(item, []),
                           key=lambda pair: (pair[1].x, pair[1].y, pair[0].block_id))
            if not sources or not sinks:
                raise RuntimeError(f"lane multi-chain: incomplete net for {item}")
            sb, sp = sources[0]
            rate = round(max(sum(p.flow for _, p in sources),
                             sum(p.flow for _, p in sinks)), 9)
            net_tiles = set(item_tiles.get(item, set()))
            net_tiles.update((p.x, p.y) for _, p in sources)
            net_tiles.update((p.x, p.y) for _, p in sinks)
            refs = [_port_ref(b.block_id, p) for b, p in sinks]
            self.add_net(
                item, rate, _port_ref(sb.block_id, sp), refs,
                [[x, y] for x, y in sorted(net_tiles)],
                mixed_with=_companions(item, mixed_pairs),
            )
        port = out_ports[0]
        entity_id = f"terminal:product:{product_item}"
        tx, ty = self.place_terminal(
            (port.x, port.y), product_item, "consumer", entity_id,
            [(1, 0), (0, -1), (0, 1), (-1, 0)])
        rate = round(max(port.flow, self.plan.products.get(product_item, 0.0)), 9)
        self.add_net(
            product_item, rate, _port_ref(consumer.block_id, port),
            [_terminal_ref(entity_id, tx, ty)],
            [[port.x, port.y], [tx, ty]],
            mixed_with=_companions(product_item, mixed_pairs),
        )


def _place_inside_power(entities: list[Entity], occupied: set[tuple[int, int]],
                        cfg: Config, reg: Registry
                        ) -> tuple[list[Entity], list[Wire], dict] | None:
    """Cover electric entities with up to two poles minimizing the bbox area."""
    allowed = [p for p in (cfg.tiers.pole_types or []) if p in reg.poles]
    if not allowed and cfg.tiers.pole_max in reg.poles:
        allowed = [cfg.tiers.pole_max]
    if not allowed:
        allowed = sorted(reg.poles)[:1]
    if not allowed:
        return None
    pole_name = max(allowed, key=lambda n: (reg.poles[n].supply_area,
                                            reg.poles[n].wire_reach, n))
    pole = reg.poles[pole_name]
    supply_radius = int(math.floor(pole.supply_area))
    elec = [e for e in entities if e.electric and e.kind in ("machine", "inserter", "pump")]
    if not elec:
        return [], [], {"pole_count": 0, "coverage": 1.0}
    routed = [e for e in entities if not e.virtual]
    minx = min(e.x for e in routed)
    maxx = max(e.x + e.width for e in routed)
    miny = min(e.y for e in routed)
    maxy = max(e.y + e.height for e in routed)
    pw, ph = pole.width, pole.height
    cands: list[tuple[int, int]] = []
    for y in range(miny - ph, maxy + ph + 1):
        for x in range(minx - pw, maxx + pw + 1):
            if all((x + i, y + j) not in occupied
                   for i in range(pw) for j in range(ph)):
                cands.append((x, y))
    if not cands:
        return None

    def covers(px: int, py: int, e: Entity) -> bool:
        return (e.x - supply_radius <= px < e.x + e.width + supply_radius
                and e.y - supply_radius <= py < e.y + e.height + supply_radius)

    full = (1 << len(elec)) - 1
    masks = []
    for c in cands:
        mask = 0
        for i, e in enumerate(elec):
            if covers(c[0], c[1], e):
                mask |= 1 << i
        masks.append(mask)

    def bbox_area(ps: tuple[tuple[int, int], ...]) -> int:
        lo_x = min([minx] + [p[0] for p in ps])
        hi_x = max([maxx] + [p[0] + pw for p in ps])
        lo_y = min([miny] + [p[1] for p in ps])
        hi_y = max([maxy] + [p[1] + ph for p in ps])
        return (hi_x - lo_x) * (hi_y - lo_y)

    best: tuple[tuple[int, float, int, int, int, int],
                tuple[tuple[int, int], ...]] | None = None
    for i, c in enumerate(cands):
        if masks[i] == full:
            key = (bbox_area((c,)), 0.0, c[0], c[1], c[0], c[1])
            if best is None or key < best[0]:
                best = (key, (c,))
    if best is None:
        reach = pole.wire_reach
        for i, a in enumerate(cands):
            for j in range(i + 1, len(cands)):
                if (masks[i] | masks[j]) != full:
                    continue
                b = cands[j]
                dist = math.dist(a, b)
                if dist > reach + 1e-9:
                    continue
                area = bbox_area((a, b))
                key = (area, round(dist, 4), a[0], a[1], b[0], b[1])
                if best is None or key < best[0]:
                    best = (key, (a, b))
    if best is None:
        return None
    chosen = sorted(best[1])
    wires: list[Wire] = []
    if len(chosen) > 1:
        d = math.dist(chosen[0], chosen[1])
        wires.append(Wire(wire_id="wire:0", a=[chosen[0][0], chosen[0][1]],
                          b=[chosen[1][0], chosen[1][1]], length=round(d, 4)))
    pole_entities = [
        Entity(entity_id=f"pole:{i}", name=pole_name, kind="pole", x=px, y=py,
               width=pole.width, height=pole.height, direction=0, layer="poles",
               electric=False)
        for i, (px, py) in enumerate(chosen)
    ]
    report = {"pole_count": len(pole_entities), "coverage": 1.0, "uncovered": 0,
              "wire_count": len(wires), "wire_length": round(sum(w.length for w in wires), 4),
              "pole_type": pole_name}
    return pole_entities, wires, report


def build_lane_chain(entities: list[Entity], blocks: list[BlockInstance],
                     plan: Plan, reg: Registry, cfg: Config,
                     method: str = "sa") -> Layout:
    """Complete a lane-chain layout: buses, terminals, power and backpressure warnings."""
    builder = _Builder(list(entities), blocks, plan, reg, cfg)
    if any(str(b.template).startswith(_LINE_PREFIX) for b in blocks):
        builder.build_multichain()
    else:
        builder.build_supply()
        builder.build_outputs()
    all_entities = list(builder.entities) + builder.new_entities + builder.terminals
    occupied: set[tuple[int, int]] = set()
    for e in all_entities:
        if e.kind in ("machine", "inserter", "belt", "splitter", "pipe", "pole"):
            _stamp_occupied(occupied, e)
        elif e.kind == "terminal":
            occupied.add((e.x, e.y))
    inside_power = _place_inside_power(all_entities, occupied, cfg, reg)
    if inside_power is not None:
        poles, wires, power = inside_power
    else:
        poles, wires, power = place_power(
            all_entities, cfg, reg, occupied, prefer_inside=bool(cfg.place.compact))
    all_entities.extend(poles)
    warnings: list[dict] = list(plan.warnings)
    warnings.extend(_backpressure_warnings(plan))
    bbox = _bbox_of(all_entities)
    return Layout(
        config=cfg.model_dump(mode="json"),
        bbox=bbox,
        entities=sorted(all_entities, key=lambda e: (e.layer, e.entity_id)),
        nets=sorted(builder.nets, key=lambda n: n.net_id),
        wires=sorted(wires, key=lambda w: w.wire_id),
        blocks=sorted(blocks, key=lambda b: b.block_id),
        warnings=warnings,
        meta={"seed": cfg.seed, "method": method, "power": power, "fluid_flow": {}},
    )
