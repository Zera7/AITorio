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

from .belt_rules import (
    DIR_E,
    DIR_N,
    DIR_S,
    DIR_W,
    DIRS,
    produced_output_lane,
    supplied_terminal_lane,
    terminal_side_dy,
)
from .config import Config
from .inserter_rates import inserter_rate
from .model import BBox, BlockInstance, Entity, Layout, Net, Plan, Port, PortRef, Registry, Wire
from .routing import Terminal, place_power, route_fluid_nets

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
        self.lane_cap = self.belt_cap * 0.5
        self.new_entities: list[Entity] = []
        self.terminals: list[Entity] = []
        self.nets: list[Net] = []
        self.occupied: set[tuple[int, int]] = set()
        self.belt_tiles: set[tuple[int, int]] = set()
        self.terminal_tiles: set[tuple[int, int]] = set()
        self.pipe_warnings: list[dict] = []
        self.fluid_flow: dict = {}
        for e in self.entities:
            if e.virtual or e.kind not in ("machine", "inserter", "belt", "splitter", "pipe"):
                continue
            _stamp_occupied(self.occupied, e)
            if e.kind in ("belt", "splitter", "underground-belt"):
                _stamp_occupied(self.belt_tiles, e)

    def add_belt(self, x: int, y: int, direction: int, item: str,
                 role: str | None = None, lanes: list[str] | None = None) -> Entity:
        tile = (x, y)
        if tile in self.occupied:
            raise RuntimeError(f"lane chain: belt collision at {tile}")
        self.occupied.add(tile)
        self.belt_tiles.add(tile)
        extra: dict[str, object] = {"role": role} if role else {}
        if lanes and any(not it for it in lanes):
            extra["lane_optional"] = True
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
                deficit: float = 0.0, policy: str = "") -> None:
        self.nets.append(Net(
            net_id=f"net:{item}", kind="belt", item=item, rate=rate,
            capacity=self.belt_cap, util=round(rate / self.belt_cap, 6),
            source=source, sinks=sinks, tiles=tiles,
            mixed_with=mixed_with or [], deficit=deficit, policy=policy,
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

    def place_lane_terminal(self, xs: range, row_y: int, lane: int, item: str,
                            role: str, entity_id: str) -> tuple[int, int]:
        """Place a supply terminal on the side of an east belt feeding lane."""
        dy = terminal_side_dy(lane)
        cands = [(x, row_y + dy) for x in xs]
        return self.place_terminal((0, 0), item, role, entity_id, cands)

    def place_row_terminal(
        self,
        item: str,
        role: str,
        entity_id: str,
        row_y: int,
        lo: int,
        hi: int,
        sink_x: int,
        item_tiles: dict[str, set[tuple[int, int]]],
        *,
        lane: int | None = None,
        lanes: list[str] | None = None,
        any_side: bool = False,
        require_side_load: bool = False,
        dense_rows: bool = False,
    ) -> tuple[int, int]:
        """Place a supply terminal on an accessible side of an eastbelt row.

        The feed lands on the near lane, so lane 0 needs the north side and
        lane 1 the south side.  The terminal must seed the belt at or west of
        its leftmost sink for directed flow; when every slot in the existing
        interval is blocked, extend the row west one free column at a time.
        With ``require_side_load`` the feed tile also keeps one upstream belt
        tile to its left so the terminal visibly and physically side-loads into
        an already moving belt instead of turning the head of a new line.
        """
        north_side = row_y + terminal_side_dy(0)
        south_side = row_y + terminal_side_dy(1)
        if any_side or lane is None:
            sides = [north_side, south_side]
            if lane is not None:
                first = row_y + terminal_side_dy(lane)
                sides = [first] + [s for s in sides if s != first]
        else:
            sides = [row_y + terminal_side_dy(lane)]

        def belt_at(tx: int, ty: int):
            return next(
                (e for e in self.new_entities
                 if e.kind == "belt" and e.x == tx and e.y == ty),
                None)

        def side_free(x: int, side_y: int) -> bool:
            tile = (x, side_y)
            if tile in self.occupied or tile in self.terminal_tiles:
                return False
            if not dense_rows:
                return True
            # A terminal must not sit next to a belt segment from another bus
            # row: the validator treats every adjacent belt as a side feed and
            # would mix this item into that row's lane.
            away_y = side_y + (side_y - row_y)
            for neighbor in ((x - 1, side_y), (x + 1, side_y), (x, away_y)):
                if neighbor in self.belt_tiles:
                    return False
            return True

        def place(x: int, side_y: int) -> tuple[int, int]:
            target = belt_at(x, row_y)
            if (dense_rows and target is not None and target.lanes is not None
                    and len(target.lanes) == 2
                    and not (target.extra or {}).get("lane_optional")):
                fl = 0 if side_y < row_y else 1
                up = belt_at(x - 1, row_y)
                up_lanes = None
                if up is not None:
                    if up.lanes is not None and len(up.lanes) == 2:
                        up_lanes = list(up.lanes)
                    elif up.item:
                        up_lanes = [up.item, up.item]
                    elif up.net_id and up.net_id.startswith("net:"):
                        net_item = up.net_id[4:]
                        up_lanes = [net_item, net_item]
                if up_lanes != list(target.lanes) and target.lanes[fl] == item:
                    target.extra = dict(target.extra or {})
                    target.extra["lane_optional"] = True
            return self.place_terminal((0, 0), item, role, entity_id, [(x, side_y)])

        row_uses_lanes = dense_rows and any(
            e.kind == "belt" and e.y == row_y and len(e.lanes) == 2
            for e in self.new_entities)

        def lane_compatible(e, fl: int) -> bool:
            if e is None:
                return False
            if e.lanes is not None and len(e.lanes) == 2:
                return e.lanes[fl] in (item, "")
            if e.lanes:
                return item in e.lanes
            return e.item == item

        def add_row_tile(x: int, *, fill_item: bool = False) -> None:
            if lanes is not None:
                self.add_belt(x, row_y, DIR_E, "", role="input_port",
                              lanes=list(lanes))
                for lane_item in lanes:
                    if lane_item:
                        item_tiles[lane_item].add((x, row_y))
            elif row_uses_lanes and lane is not None:
                tile_lanes = ["", ""]
                if fill_item:
                    tile_lanes[lane] = item
                self.add_belt(x, row_y, DIR_E, "", role="input_port",
                              lanes=tile_lanes)
                if fill_item:
                    item_tiles[item].add((x, row_y))
            else:
                self.add_belt(x, row_y, DIR_E, item, role="input_port")
                item_tiles[item].add((x, row_y))

        def dense_bridge(x: int, fl: int) -> None:
            """Fill the item's lane from the terminal east through the sink."""
            if not dense_rows:
                return
            for tx in range(x, sink_x + 1):
                e = belt_at(tx, row_y)
                if e is None:
                    continue
                if e.lanes is not None and len(e.lanes) == 2:
                    if e.lanes[fl] == "":
                        e.lanes[fl] = item
                    if e.lanes[fl] == item:
                        item_tiles[item].add((tx, row_y))

        def dense_accept(x: int, side_y: int) -> bool:
            """Check that a dense-row terminal can legally seed a lane."""
            if not dense_rows or not require_side_load:
                return True
            fl = 0 if side_y < row_y else 1
            target_e = belt_at(x, row_y)
            if target_e is None:
                return False
            if int(target_e.direction) % 16 != DIR_E:
                return False
            if not lane_compatible(target_e, fl):
                return False
            for tx in range(x, sink_x + 1):
                e = belt_at(tx, row_y)
                if e is None or not lane_compatible(e, fl):
                    return False
            up_e = belt_at(x - 1, row_y)
            if up_e is None:
                if (x - 1, row_y) in self.occupied:
                    return False
            elif (int(up_e.direction) % 16 != DIR_E
                  or not lane_compatible(up_e, fl)):
                return False
            return True

        def add_upstream_tile(tx: int, feed_x: int) -> None:
            target = belt_at(feed_x, row_y)
            if (row_uses_lanes and lane is not None
                    and target is not None and not target.lanes):
                self.add_belt(tx, row_y, DIR_E, item, role="input_port")
                item_tiles[item].add((tx, row_y))
                return
            add_row_tile(tx)

        upper = min(hi, sink_x)
        if upper >= lo:
            for x in range(lo, upper + 1):
                if (require_side_load and x == lo
                        and (x - 1, row_y) in self.occupied and not dense_rows):
                    continue
                for side_y in sides:
                    if side_free(x, side_y) and dense_accept(x, side_y):
                        fl = 0 if side_y < row_y else 1
                        if (require_side_load and (x - 1, row_y) not in self.occupied
                                and belt_at(x - 1, row_y) is None):
                            add_upstream_tile(x - 1, x)
                        if dense_rows:
                            dense_bridge(x, fl)
                        return place(x, side_y)

        x = lo - 1
        limit = lo - 64
        if not dense_rows:
            while x >= limit:
                if (x, row_y) in self.occupied:
                    break
                if require_side_load and (x - 1, row_y) in self.occupied:
                    break
                add_row_tile(x)
                for side_y in sides:
                    if side_free(x, side_y):
                        if require_side_load:
                            add_row_tile(x - 1)
                        return place(x, side_y)
                x -= 1
            raise RuntimeError(
                f"lane chain: no accessible terminal slot for {item} on row {row_y}"
            )
        while x >= limit:
            tile_belt = belt_at(x, row_y)
            if (x, row_y) in self.occupied and tile_belt is None:
                break
            for side_y in sides:
                if not side_free(x, side_y):
                    continue
                fl = 0 if side_y < row_y else 1
                if tile_belt is not None:
                    if (int(tile_belt.direction) % 16 != DIR_E
                            or not lane_compatible(tile_belt, fl)):
                        continue
                bad = False
                for tx in range(x + 1, sink_x + 1):
                    e = belt_at(tx, row_y)
                    if e is None:
                        if tx >= lo:
                            bad = True
                            break
                    elif not lane_compatible(e, fl):
                        bad = True
                        break
                if bad:
                    continue
                up_e = belt_at(x - 1, row_y)
                if up_e is None:
                    if (x - 1, row_y) in self.occupied:
                        continue
                elif (int(up_e.direction) % 16 != DIR_E
                      or not lane_compatible(up_e, fl)):
                    continue
                # Create the missing contiguous west extension and upstream tile.
                for tx in range(x, lo):
                    if belt_at(tx, row_y) is None:
                        add_row_tile(tx)
                if (require_side_load and belt_at(x - 1, row_y) is None
                        and (x - 1, row_y) not in self.occupied):
                    add_upstream_tile(x - 1, x)
                dense_bridge(x, fl)
                return place(x, side_y)
            x -= 1
        raise RuntimeError(
            f"lane chain: no accessible terminal slot for {item} on row {row_y}"
        )

    def ensure_upstream_belt(
        self,
        target_x: int,
        row_y: int,
        *,
        item: str | None = None,
        lanes: list[str] | None = None,
        item_tiles: dict[str, set[tuple[int, int]]] | None = None,
        tile_set: set[tuple[int, int]] | None = None,
    ) -> None:
        """Ensure a side-loaded belt tile has a matching belt tile behind it."""
        px = target_x - 1
        tile = (px, row_y)
        for e in list(self.entities) + list(self.new_entities):
            if e.kind != "belt" or (e.x, e.y) != tile:
                continue
            if lanes is not None:
                ok = list(e.lanes) == list(lanes) and                     int(e.direction) % 16 == DIR_E
            else:
                ok = (not e.lanes and e.item == item
                      and int(e.direction) % 16 == DIR_E)
            if not ok:
                raise RuntimeError(
                    f"lane chain: incompatible upstream tile at {tile}")
            if tile_set is not None:
                tile_set.add(tile)
            if item_tiles is not None:
                for it in (lanes if lanes is not None else [str(item)]):
                    item_tiles[it].add(tile)
            return
        if tile in self.occupied:
            raise RuntimeError(f"lane chain: upstream tile {tile} is occupied")
        if lanes is not None:
            self.add_belt(px, row_y, DIR_E, "", role="input_port",
                          lanes=list(lanes))
            if item_tiles is not None:
                for it in lanes:
                    item_tiles[it].add(tile)
        else:
            self.add_belt(px, row_y, DIR_E, str(item), role="input_port")
            if item_tiles is not None:
                item_tiles[str(item)].add(tile)
        if tile_set is not None:
            tile_set.add(tile)

    def _turn_broken_ends(self) -> None:
        """Turn single-item belt ends that would otherwise feed another item.

        A belt end pointing into an inserter/machine/empty tile stops the flow
        instead of becoming a continuous belt into a different item segment.
        """
        if not self.blocks:
            return
        mid = min(b.y for b in self.blocks) + max(b.height for b in self.blocks) / 2.0
        belt_map: dict[tuple[int, int], Entity] = {}
        for e in list(self.entities) + list(self.new_entities):
            if e.kind == "belt":
                belt_map[(e.x, e.y)] = e
        for e in self.new_entities:
            if e.kind != "belt" or int(e.direction) != DIR_E or e.lanes:
                continue
            nxt = belt_map.get((e.x + 1, e.y))
            if nxt is None:
                continue
            compatible = (nxt.item == e.item) or (
                bool(nxt.lanes) and e.item in nxt.lanes)
            if compatible:
                continue
            e.direction = DIR_S if e.y < mid else DIR_N

    def _lay_consumer_shared(
        self,
        consumer: BlockInstance,
        in_ports: list[Port],
        out_by_item: dict[str, tuple[BlockInstance, Port]],
        item_tiles: dict[str, set[tuple[int, int]]],
        mixed_pairs: set[tuple[str, str]],
    ) -> None:
        """Build the physical shared consumer row with a short side-load loop.

        lane0 item comes from the left producer via a free-column loop that
        side-loads from the north; lane1 item drops directly from the right
        producer's fast output inserter (north -> far lane1).
        """
        lane_items = [q.item for q in in_ports]
        if len(lane_items) != 2 or any(it not in out_by_item for it in lane_items):
            raise RuntimeError("lane chain: consumer inputs missing producer ports")
        loop_item, direct_item = lane_items
        _lb, loop_port = out_by_item[loop_item]
        _db, direct_port = out_by_item[direct_item]
        bottom_y = in_ports[0].y
        if loop_port.y != bottom_y or direct_port.y != bottom_y:
            raise RuntimeError("lane chain: consumer input ports must align on one row")
        loop_x = loop_port.x
        direct_x = direct_port.x
        center_x = direct_x - 2
        target_x = direct_x - 1
        if center_x <= loop_x:
            raise RuntimeError("lane chain: no space for shared-row side-load loop")
        loop_tiles: set[tuple[int, int]] = set()
        self.add_belt(loop_x, bottom_y, DIR_E, loop_item, role="input_port")
        loop_tiles.add((loop_x, bottom_y))
        self.add_belt(loop_x + 1, bottom_y, DIR_N, loop_item, role="input_port")
        loop_tiles.add((loop_x + 1, bottom_y))
        for x in range(loop_x + 1, target_x):
            self.add_belt(x, bottom_y - 1, DIR_E, loop_item, role="input_port")
            loop_tiles.add((x, bottom_y - 1))
        self.add_belt(target_x, bottom_y - 1, DIR_S, loop_item, role="input_port")
        loop_tiles.add((target_x, bottom_y - 1))
        center_entity = self.add_belt(
            center_x, bottom_y, DIR_E, loop_item, role="input_port")
        center_entity.extra["empty"] = True
        loop_tiles.add((center_x, bottom_y))
        shared_tiles: set[tuple[int, int]] = set()
        for x in range(target_x, consumer.x):
            self.add_belt(x, bottom_y, DIR_E, "", role="input_port",
                          lanes=list(lane_items))
            shared_tiles.add((x, bottom_y))
        item_tiles[loop_item].update(loop_tiles)
        item_tiles[loop_item].update(shared_tiles)
        item_tiles[direct_item].update(shared_tiles)
        ia, ib = sorted(lane_items)
        mixed_pairs.add((ia, ib))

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
        start_x = min_x - 1
        for x in range(start_x, max_x + 1):
            self.add_belt(x, row_y, DIR_E, "", role="input_port", lanes=list(shared))
        shared_tiles = {(x, row_y) for x in range(start_x, max_x + 1)}
        self.ensure_upstream_belt(
            start_x, row_y, lanes=list(shared), tile_set=shared_tiles)
        shared_term_pos: dict[str, tuple[int, int]] = {}
        for lane, item in enumerate(shared):
            shared_term_pos[item] = self.place_lane_terminal(
                range(start_x, start_x + 1), row_y, lane, item, "producer",
                f"terminal:supplied:{item}")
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
        """Lay the shared consumer input row with the compact side-load loop."""
        producers = _producer_blocks(self.blocks)
        consumers = _consumer_rows(self.blocks)
        if len(producers) != 2 or len(consumers) != 1:
            raise RuntimeError("lane chain: expected two producers and one consumer")
        consumer = consumers[0]
        out_by_item: dict[str, tuple[BlockInstance, Port]] = {}
        for b in producers:
            port = next((q for q in b.ports if q.kind == "item" and q.role == "output"), None)
            if port is None or port.item is None:
                raise RuntimeError(f"lane chain: missing output port on {b.block_id}")
            out_by_item[port.item] = (b, port)
        in_ports = [q for q in consumer.ports if q.kind == "item" and q.role == "input"]
        in_ports.sort(key=lambda q: q.lane)
        if len(in_ports) != 2 or set(out_by_item) != {q.item for q in in_ports}:
            raise RuntimeError("lane chain: consumer lane order does not match producers")
        lane_items = [q.item for q in in_ports]
        item_tiles: dict[str, set[tuple[int, int]]] = defaultdict(set)
        mixed_pairs: set[tuple[str, str]] = set()
        self._lay_consumer_shared(consumer, in_ports, out_by_item,
                                  item_tiles, mixed_pairs)
        self._turn_broken_ends()
        sinks = {q.item: q for q in in_ports}
        for item in lane_items:
            pb, port = out_by_item[item]
            sink = sinks[item]
            other = lane_items[1] if item == lane_items[0] else lane_items[0]
            rate = round(max(port.flow, sink.flow), 9)
            tiles = set(item_tiles[item]) | {(port.x, port.y), (sink.x, sink.y)}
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
            if (e.extra or {}).get("side_arm"):
                continue
            role = str((e.extra or {}).get("role") or "")
            items = list(e.items) if e.items else ([e.item] if e.item else [])
            pick = e.pickup_direction if e.pickup_direction is not None else e.direction
            drop = e.drop_direction if e.drop_direction is not None else e.direction
            pdx, pdy = DIRS[int(pick)]
            ddx, ddy = DIRS[int(drop)]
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
        exclude: set[str] | None = None,
    ) -> dict[str, tuple[int, int, int]]:
        """Derive each non-consumer item's bus interval on its physical row."""
        all_items = sorted(set(self.plan.supplied) | set(self.plan.products)
                           | set(source_ports) | set(sink_ports))
        intervals: dict[str, tuple[int, int, int]] = {}
        for item in all_items:
            if item == product_item or item in consumer_input_items:
                continue
            if exclude and item in exclude:
                continue
            picks = input_pickups.get(item, [])
            drops = output_drops.get(item, [])
            if item in self.plan.supplied:
                if not picks:
                    raise RuntimeError(f"lane multi-chain: supplied item {item} unused")
                ys = {t[1] for t in picks}
                if len(ys) != 1:
                    raise RuntimeError(f"lane multi-chain: item {item} uses multiple rows {ys}")
                y = next(iter(ys))
                start, end = min(t[0] for t in picks), max(t[0] for t in picks)
            else:
                if not drops:
                    raise RuntimeError(f"lane multi-chain: produced item {item} has no output")
                ys = {t[1] for t in drops} | {t[1] for t in picks}
                if len(ys) != 1:
                    raise RuntimeError(f"lane multi-chain: item {item} uses multiple rows {ys}")
                y = next(iter(ys))
                start = min(t[0] for t in drops)
                end = max([t[0] for t in picks], default=start)
            if end < start:
                raise RuntimeError(f"lane multi-chain: empty interval for {item}")
            intervals[item] = (y, start, end)
        return intervals

    def _lay_multi_rows(
        self,
        intervals: dict[str, tuple[int, int, int]],
        output_drops: dict[str, list[tuple[int, int]]],
        top_y: int,
        supplied_items: set[str],
        consumer_lane_order: list[str],
    ) -> tuple[dict[str, set[tuple[int, int]]], set[tuple[str, str]]]:
        """Place compact eastbound row buses and side-load feeder tiles."""
        mixed_pairs: set[tuple[str, str]] = set()
        for e in self.entities:
            if e.kind == "belt" and len(e.lanes) >= 2:
                for i in range(len(e.lanes)):
                    for j in range(i + 1, len(e.lanes)):
                        ia, ib = sorted((e.lanes[i], e.lanes[j]))
                        mixed_pairs.add((ia, ib))
        self._lane_info: dict[str, tuple[int, int, int, int]] = {}
        self._lane_items: dict[str, list[str]] = {}
        item_tiles: dict[str, set[tuple[int, int]]] = defaultdict(set)

        def lane_order_for(pair: list[str], y: int) -> list[str]:
            if set(pair) <= set(consumer_lane_order):
                ordered = [it for it in consumer_lane_order if it in pair]
                if len(ordered) == len(pair):
                    return ordered
            if y == top_y:
                produced = [it for it in pair if it not in supplied_items]
                supplied = [it for it in pair if it in supplied_items]
                if len(produced) == 1 and len(supplied) == 1:
                    by_lane: list[str] = ["", ""]
                    by_lane[produced_output_lane("top")] = produced[0]
                    by_lane[supplied_terminal_lane("top")] = supplied[0]
                    return by_lane
            return sorted(pair)

        for y in sorted({v[0] for v in intervals.values()}):
            row_items = [(it, s, e) for it, (_yy, s, e) in intervals.items() if _yy == y]
            if not row_items:
                continue
            unvisited = list(row_items)
            components: list[list[tuple[str, int, int]]] = []
            while unvisited:
                comp = [unvisited.pop(0)]
                changed = True
                while changed:
                    changed = False
                    rest: list[tuple[str, int, int]] = []
                    for cand in unvisited:
                        if any(cand[1] <= c[2] and c[1] <= cand[2] for c in comp):
                            comp.append(cand)
                            changed = True
                        else:
                            rest.append(cand)
                    unvisited = rest
                components.append(comp)
            row_plan: list[tuple[str, int, int]] = []
            for comp in components:
                if len(comp) > 2:
                    raise RuntimeError(
                        f"lane multi-chain: more than two overlapping items on row {y}")
                lo = min(c[1] for c in comp)
                hi = max(c[2] for c in comp)
                if len(comp) == 2:
                    ordered = lane_order_for([c[0] for c in comp], y)
                    for lane, item in enumerate(ordered):
                        self._lane_info[item] = (y, lane, lo, hi)
                        self._lane_items[item] = ordered
                    for c in comp:
                        row_plan.append((c[0], lo, hi))
                else:
                    row_plan.append(comp[0])
            min_x = min(s for _, s, _ in row_plan)
            max_x = max(e for _, _, e in row_plan)
            for x in range(min_x, max_x + 1):
                active = sorted(it for it, s, e in row_plan if s <= x <= e)
                if not active:
                    continue
                if len(active) == 1:
                    self.add_belt(x, y, DIR_E, active[0], role="input_port")
                elif len(active) == 2:
                    ordered = lane_order_for(active, y)
                    self.add_belt(x, y, DIR_E, "", role="input_port", lanes=ordered)
                    ia, ib = sorted(ordered)
                    mixed_pairs.add((ia, ib))
                else:
                    raise RuntimeError(f"lane multi-chain: >2 items on row {y} at x={x}")
                for it in active:
                    item_tiles[it].add((x, y))
        self._turn_broken_ends()
        return item_tiles, mixed_pairs

    def build_general_chain(self) -> None:
        """Lay row buses for a generalized multi-stage line plan.

        Every item's physical row is read from its block ports, and its lane
        comes from the source side via ``belt_rules.produced_output_lane`` for
        produced items and ``belt_rules.supplied_terminal_lane`` for supplied
        items.
        """
        source_ports: dict[str, list[tuple[BlockInstance, Port]]] = defaultdict(list)
        sink_ports: dict[str, list[tuple[BlockInstance, Port]]] = defaultdict(list)
        item_ports: dict[str, list[Port]] = defaultdict(list)
        direct_product_ports: dict[str, list[tuple[BlockInstance, Port]]] = defaultdict(list)
        wrapped_producers: dict[str, tuple[BlockInstance, Port]] = {}
        wrapped_dest_row: dict[str, int] = {}
        for b in self.blocks:
            for p in b.ports:
                if p.kind != "item":
                    continue
                if p.role == "output" and p.direct:
                    direct_product_ports[p.item].append((b, p))
                    continue
                if p.wrapped and p.role == "output":
                    wrapped_producers[p.item] = (b, p)
                    source_ports[p.item].append((b, p))
                    continue
                if p.wrapped and p.role == "input":
                    if p.item in wrapped_dest_row and wrapped_dest_row[p.item] != p.y:
                        raise RuntimeError(
                            f"lane general: wrapped item {p.item} uses multiple rows")
                    wrapped_dest_row[p.item] = p.y
                    item_ports[p.item].append(p)
                    sink_ports[p.item].append((b, p))
                    continue
                item_ports[p.item].append(p)
                (source_ports if p.role == "output" else sink_ports)[p.item].append((b, p))
        item_row: dict[str, int] = {}
        item_lane: dict[str, int] = {}
        item_real: dict[str, str] = {}
        rows_by_item: dict[str, list[int]] = defaultdict(list)
        gids_by_item: dict[str, list[str]] = defaultdict(list)
        produced: set[str] = set()
        side_only_outputs: dict[str, list[Port]] = {}
        grid_mode = any(str(b.template).startswith("lane|grid") for b in self.blocks)
        for item, ports in item_ports.items():
            reg_ports = [p for p in ports if p.side in ("N", "S")]
            side_ports = [p for p in ports if p.side in ("E", "W")]
            if not reg_ports:
                if side_ports and all(p.role == "output" for p in side_ports):
                    side_only_outputs[item] = side_ports
                    continue
                raise RuntimeError(
                    f"lane general: item {item} has no N/S ports")
            row_ports: dict[int, list[Port]] = defaultdict(list)
            for p in reg_ports:
                row_ports[p.y].append(p)
            ys = sorted(row_ports)
            if len(ys) > 1 and not grid_mode:
                raise RuntimeError(
                    f"lane general: item {item} uses multiple rows {set(ys)}")
            for row_y in ys:
                rports = row_ports[row_y]
                gid = item if len(ys) == 1 else f"{item}@{row_y}"
                item_row[gid] = row_y
                item_real[gid] = item
                rows_by_item[item].append(row_y)
                gids_by_item[item].append(gid)
                row_outs = [p for p in rports if p.role == "output"]
                row_ins = [p for p in rports if p.role == "input"]
                if row_outs:
                    produced.add(gid)
                if grid_mode:
                    lanes = {p.lane for p in rports if p.lane in (0, 1)}
                    if len(lanes) == 1:
                        item_lane[gid] = next(iter(lanes))
                    elif row_outs:
                        sides = {p.side for p in row_outs}
                        if len(sides) != 1:
                            raise RuntimeError(
                                f"lane general: output ports for {item} differ in side")
                        item_lane[gid] = produced_output_lane(next(iter(sides)))
                    else:
                        sides = {p.side for p in row_ins}
                        if len(sides) != 1:
                            raise RuntimeError(
                                f"lane general: input ports for {item} differ in side")
                        item_lane[gid] = supplied_terminal_lane(next(iter(sides)))
                else:
                    if row_outs:
                        sides = {p.side for p in row_outs}
                        if len(sides) != 1:
                            raise RuntimeError(
                                f"lane general: output ports for {item} differ in side")
                        item_lane[gid] = produced_output_lane(next(iter(sides)))
                    else:
                        sides = {p.side for p in row_ins}
                        if len(sides) != 1:
                            raise RuntimeError(
                                f"lane general: input ports for {item} differ in side")
                        item_lane[gid] = supplied_terminal_lane(next(iter(sides)))
                    if any(p.side != ("N" if row_y == 0 else "S")
                           for p in rports):
                        raise RuntimeError(
                            f"lane general: port side/row mismatch for {item}")
        for item, row_y in wrapped_dest_row.items():
            if item not in item_row:
                raise RuntimeError(
                    f"lane general: wrapped item {item} has no destination row")
            gid = item if rows_by_item[item] == [row_y] else f"{item}@{row_y}"
            if gid not in item_row:
                raise RuntimeError(f"lane general: wrapped item {item} gid mismatch")
            produced.add(gid)
            item_lane[gid] = 0
        input_pickups, output_drops = self._arm_tiles()
        side_input_ports: list[tuple[str, str, Port, int]] = []
        for item, ports in item_ports.items():
            for p in ports:
                if p.side not in ("E", "W"):
                    continue
                if p.role == "input":
                    if item not in gids_by_item:
                        raise RuntimeError(
                            f"lane general: side input {item} has no row bus")
                    if len(gids_by_item[item]) != 1:
                        raise RuntimeError(
                            f"lane general: side input {item} has multiple rows")
                    gid = gids_by_item[item][0]
                    input_pickups[item].append((p.x, item_row[gid]))
                    side_input_ports.append(
                        (gid, item, p, item_row[gid]))
                elif item not in side_only_outputs:
                    raise RuntimeError(
                        f"lane general: side output {item} must feed a product terminal")
        product_items = {it for it in self.plan.products if it not in self.reg.fluids}
        all_items = sorted(set(item_row))
        raw: dict[str, tuple[int, int, int]] = {}
        for gid in all_items:
            real = item_real[gid]
            row = item_row[gid]
            valid_rows = set(rows_by_item[real])
            all_picks = input_pickups.get(real, [])
            all_drops = output_drops.get(real, [])
            if any(t[1] not in valid_rows for t in all_picks):
                raise RuntimeError(f"lane general: pickup row mismatch for {real}")
            picks = [t for t in all_picks if t[1] == row]
            if real in wrapped_producers:
                if not picks:
                    raise RuntimeError(
                        f"lane general: wrapped item {real} has no sinks")
                _wpb, _wpp = wrapped_producers[real]
                raw[gid] = (row, _wpp.x, max(t[0] for t in picks))
                continue
            if any(t[1] not in valid_rows for t in all_drops):
                raise RuntimeError(f"lane general: drop row mismatch for {real}")
            drops = [t for t in all_drops if t[1] == row]
            if gid in produced:
                if not drops:
                    raise RuntimeError(
                        f"lane general: produced item {real} has no output")
                start = min(t[0] for t in drops)
                end = max([t[0] for t in picks] + [t[0] for t in drops])
            else:
                if not picks:
                    raise RuntimeError(f"lane general: supplied item {real} unused")
                start, end = min(t[0] for t in picks), max(t[0] for t in picks)
            raw[gid] = (row, start, end)

        # Extend overlapping two-item row clusters to a common lane-shared span.
        extended: dict[str, tuple[int, int, int]] = {}
        components: list[list[str]] = []
        for row in sorted({v[0] for v in raw.values()}):
            row_items = [it for it in all_items if raw[it][0] == row]
            unvisited = set(row_items)
            while unvisited:
                seed = sorted(unvisited)[0]
                comp = [seed]
                unvisited.remove(seed)
                changed = True
                while changed:
                    changed = False
                    lo = min(raw[it][1] for it in comp)
                    hi = max(raw[it][2] for it in comp)
                    for cand in sorted(unvisited):
                        if raw[cand][1] <= hi and lo <= raw[cand][2]:
                            comp.append(cand)
                            unvisited.remove(cand)
                            changed = True
                components.append(comp)
                lo = min(raw[it][1] for it in comp)
                hi = max(raw[it][2] for it in comp)
                for it in comp:
                    extended[it] = (row, lo, hi)
        item_tiles: dict[str, set[tuple[int, int]]] = defaultdict(set)
        mixed_pairs: set[tuple[str, str]] = set()
        group_mixed: dict[str, set[str]] = defaultdict(set)
        lane_lists: dict[str, list[str]] = {}
        for comp in sorted(components, key=lambda c: (raw[c[0]][0], min(raw[it][1] for it in c))):
            row, lo, hi = extended[comp[0]]
            if len(comp) == 2:
                if item_lane[comp[0]] == item_lane[comp[1]]:
                    raise RuntimeError(f"lane general: lane collision on row {row}: {comp}")
                ordered = sorted(
                    comp, key=lambda it: (item_lane[it], item_real[it], it))
                ordered_real = [item_real[it] for it in ordered]
                for it in ordered:
                    lane_lists[it] = ordered_real
                for x in range(lo, hi + 1):
                    self.add_belt(x, row, DIR_E, "", role="input_port",
                                  lanes=list(ordered_real))
                    for it in ordered:
                        item_tiles[it].add((x, row))
                for it in ordered:
                    group_mixed[it].update(
                        r for r in ordered_real if r != item_real[it])
                ia, ib = sorted(ordered_real)
                mixed_pairs.add((ia, ib))
            elif len(comp) == 1:
                it = comp[0]
                for x in range(lo, hi + 1):
                    self.add_belt(x, row, DIR_E, item_real[it], role="input_port")
                    item_tiles[it].add((x, row))
            else:
                for x in range(lo, hi + 1):
                    active = sorted(
                        (it for it in comp
                         if raw[it][1] <= x <= raw[it][2]),
                        key=lambda it: (item_lane[it], item_real[it], it))
                    if len(active) > 2:
                        raise RuntimeError(
                            f"lane general: >2 items on row {row} at x={x}: {active}")
                    tile_lanes = ["", ""]
                    for it in active:
                        lane = item_lane[it]
                        if tile_lanes[lane]:
                            raise RuntimeError(
                                f"lane general: lane collision on row {row} at x={x}: "
                                f"{tile_lanes[lane]} and {it}")
                        tile_lanes[lane] = item_real[it]
                    if not active:
                        continue
                    self.add_belt(x, row, DIR_E, "", role="input_port",
                                  lanes=tile_lanes)
                    for it in active:
                        item_tiles[it].add((x, row))
                    for i, ia in enumerate(active):
                        for ib in active[i + 1:]:
                            ra, rb = item_real[ia], item_real[ib]
                            group_mixed[ia].add(rb)
                            group_mixed[ib].add(ra)
                            mixed_pair = (ra, rb) if ra <= rb else (rb, ra)
                            mixed_pairs.add(mixed_pair)
        for item, (_pb, port) in sorted(wrapped_producers.items()):
            row_y = wrapped_dest_row[item]
            gid = item if item in item_tiles else f"{item}@{row_y}"
            if gid not in item_tiles:
                gids = gids_by_item.get(item, [])
                gid = gids[0] if gids else gid
            if port.y != row_y - 1:
                raise RuntimeError(
                    f"lane general: wrapped item {item} needs a one-tile "
                    f"connector from row {port.y} to row {row_y}")
            self.add_belt(
                port.x, port.y, DIR_S, "", role="wrap_connector",
                lanes=[item, ""])
            item_tiles[gid].add((port.x, port.y))
        # Insert compact lane switches on single-item produced lines whose
        # flow exceeds one lane but fits the full belt.  The three-tile detour
        # above the belt (E, E, S) turns upstream lane1 flow onto lane0 and
        # side-loads into the main row from the north; a straight centre belt
        # fills the main row between the north turn and the side-load receiver.
        # Downstream arms keep dropping onto lane1, so both lanes carry the item.
        _ic_bonus = self.cfg.tiers.inserter_capacity_bonus
        _bulk_bonus = self.cfg.tiers.bulk_inserter_capacity_bonus
        for comp in components:
            if len(comp) != 1:
                continue
            gid = comp[0]
            if gid not in produced:
                continue
            real = item_real[gid]
            row, lo, hi = extended[gid]
            sources = [pair for pair in source_ports.get(real, [])
                       if pair[1].y == row]
            if not sources:
                continue
            rate = round(sum(p.flow for _, p in sources), 9)
            if not (self.lane_cap + 1e-6 < rate
                    <= self.belt_cap + 1e-6):
                continue
            arms_on_row: list[tuple[int, float]] = []
            for arm in self.entities:
                if arm.kind != "inserter":
                    continue
                if (arm.extra or {}).get("role") != "output":
                    continue
                arm_item = arm.item or (arm.extra or {}).get("item")
                if arm_item != real:
                    continue
                ddir = (arm.drop_direction
                        if arm.drop_direction is not None else arm.direction)
                ddx, ddy = DIRS[int(ddir)]
                ddist = max(1, int(arm.drop_distance))
                drop = (arm.x + ddx * ddist, arm.y + ddy * ddist)
                if drop[1] != row:
                    continue
                arm_rate = inserter_rate(
                    self.reg, arm.name, _ic_bonus, _bulk_bonus)
                if arm_rate > 0:
                    arms_on_row.append((drop[0], arm_rate))
            if not arms_on_row:
                continue
            drop_cols = {x for x, _r in arms_on_row}
            forbid = drop_cols
            best: tuple[tuple[float, float, int], int] | None = None
            for x in range(lo, hi - 1):
                if x in forbid or x + 1 in forbid or x + 2 in forbid:
                    continue
                t1 = (x, row - 1)
                t2 = (x + 1, row - 1)
                t3 = (x + 2, row - 1)
                if any(t in self.occupied or t in self.belt_tiles
                       for t in (t1, t2, t3)):
                    continue
                if ((x + 1, row) not in self.belt_tiles
                        or (x + 2, row) not in self.belt_tiles):
                    continue
                upcap = sum(r for dx, r in arms_on_row if dx < x)
                downcap = sum(r for dx, r in arms_on_row if dx > x + 2)
                if upcap <= 1e-9 or downcap <= 1e-9:
                    continue
                up = min(self.lane_cap, upcap)
                down = min(self.lane_cap, downcap)
                if rate > up + down + 1e-6:
                    continue
                score = (0.0, 0.0, -x)
                if best is None or score < best[0]:
                    best = (score, x)
            if best is None:
                raise RuntimeError(
                    f"lane general: no lane-switch slot for {real} on row {row}")
            sw_x = best[1]
            turn = next(
                (e for e in self.new_entities
                 if e.kind == "belt" and e.x == sw_x and e.y == row),
                None)
            if turn is None:
                raise RuntimeError(
                    f"lane general: lane-switch tile missing for {real}")
            turn.direction = DIR_N
            self.add_belt(sw_x, row - 1, DIR_E, real, role="lane_switch")
            self.add_belt(sw_x + 1, row - 1, DIR_E, real, role="lane_switch")
            self.add_belt(sw_x + 2, row - 1, DIR_S, real, role="lane_switch")
            item_tiles[gid].add((sw_x, row - 1))
            item_tiles[gid].add((sw_x + 1, row - 1))
            item_tiles[gid].add((sw_x + 2, row - 1))
        for gid, item, p, row_y in side_input_ports:
            sx, sy = p.x, p.y
            turn = next(
                (e for e in self.new_entities
                 if e.kind == "belt" and e.x == sx and e.y == row_y), None)
            if turn is None:
                raise RuntimeError(
                    f"lane general: side input {item} bus has no endpoint at {(sx, row_y)}")
            step = -1 if sy < row_y else 1
            col_dir = DIR_N if step < 0 else DIR_S
            turn.direction = col_dir
            end_dir = DIR_W if p.side == "E" else DIR_E
            for yy in range(row_y + step, sy + step, step):
                tile = (sx, yy)
                if tile in self.occupied:
                    raise RuntimeError(
                        f"lane general: side input {item} column collides at {tile}")
                self.add_belt(
                    sx, yy, end_dir if yy == sy else col_dir,
                    item, role="side_column")
                item_tiles[gid].add(tile)
        self._turn_broken_ends()

        for item in sorted(self.plan.supplied):
            if item in self.reg.fluids:
                continue
            if item not in extended:
                raise RuntimeError(f"lane general: missing supplied interval {item}")
            row, lo, hi = extended[item]
            lane = item_lane[item]
            terminal_id = f"terminal:supplied:{item}"
            sinks = sorted(sink_ports.get(item, []),
                           key=lambda pair: (pair[1].x, pair[1].y, pair[0].block_id))
            if not sinks:
                raise RuntimeError(f"lane general: supplied item {item} has no sinks")
            total_sink_rate = sum(p.flow for _, p in sinks)
            split_cap = self.lane_cap if grid_mode else self.belt_cap
            split_groups: list[list[tuple]] = []
            if total_sink_rate > split_cap + 1e-6:
                ranked = sorted(
                    sinks,
                    key=lambda pair: (-pair[1].flow, pair[1].x, pair[1].y,
                                      pair[0].block_id))
                bins: list[list[tuple]] = []
                loads: list[float] = []
                for pair in ranked:
                    flow = pair[1].flow
                    placed = False
                    for bi, load in enumerate(loads):
                        if load + flow <= split_cap + 1e-8:
                            bins[bi].append(pair)
                            loads[bi] += flow
                            placed = True
                            break
                    if not placed:
                        if flow > split_cap + 1e-6:
                            raise RuntimeError(
                                f"lane general: supplied port flow {flow} exceeds belt capacity")
                        bins.append([pair])
                        loads.append(flow)
                split_groups = [
                    sorted(b, key=lambda pair: (
                        pair[1].x, pair[1].y, pair[0].block_id))
                    for b in bins]
            if not split_groups:
                split_groups = [sinks]
            logical_id = f"terminal:supplied:{item}"
            nominal = self.plan.supplied.get(item, total_sink_rate)
            offers = [round(sum(p.flow for _, p in grp), 9)
                      for grp in split_groups]
            if len(offers) > 1:
                offers[-1] = round(nominal - sum(offers[:-1]), 9)
            row_lanes_declared = grid_mode and any(
                e.kind == "belt" and e.x == lo and e.y == row
                and len(e.lanes) == 2
                for e in self.new_entities)
            for gi, grp in enumerate(split_groups):
                g_id = (terminal_id if gi == 0
                        else f"{terminal_id}:outlet:{gi + 1}")
                sink_x = min(p.x for _, p in grp)
                tx, ty = self.place_row_terminal(
                    item, "producer", g_id, row, lo, hi, sink_x, item_tiles,
                    lane=lane, lanes=lane_lists.get(item),
                    any_side=item not in lane_lists and not row_lanes_declared,
                    require_side_load=True, dense_rows=grid_mode)
                if len(split_groups) > 1:
                    for term in self.terminals:
                        if term.entity_id == g_id:
                            term.extra["logical_terminal"] = logical_id
                            term.extra["supply_rate"] = offers[gi]
                            break
                refs = [_port_ref(b.block_id, p) for b, p in grp]
                rate = round(sum(p.flow for _, p in grp), 9)
                net_tiles = (set(item_tiles[item]) | {(tx, ty)}
                             | {(p.x, p.y) for _, p in grp})
                mixed = ([] if len(split_groups) > 1
                         else sorted(group_mixed.get(item, set())))
                self.add_net(
                    item, rate, _terminal_ref(g_id, tx, ty), refs,
                    [[x, y] for x, y in sorted(net_tiles)],
                    mixed_with=mixed, deficit=0.0,
                )
        self._turn_broken_ends()
        produced_reals = sorted(
            {item_real[gid] for gid in produced} - product_items)
        for item in produced_reals:
            for gid in sorted(gids_by_item[item]):
                row = item_row[gid]
                if item in wrapped_producers:
                    sources = [wrapped_producers[item]]
                else:
                    sources = sorted(
                        (pair for pair in source_ports.get(item, [])
                         if pair[1].y == row),
                        key=lambda pair: (pair[1].x, pair[1].y, pair[0].block_id))
                sinks = sorted(
                    (pair for pair in sink_ports.get(item, [])
                     if pair[1].y == row),
                    key=lambda pair: (pair[1].x, pair[1].y, pair[0].block_id))
                if not sources or not sinks:
                    raise RuntimeError(f"lane general: incomplete net for {item}")
                sb, sp = sources[0]
                rate = round(max(sum(p.flow for _, p in sources),
                                 sum(p.flow for _, p in sinks)), 9)
                net_tiles = set(item_tiles.get(gid, set()))
                net_tiles.update((p.x, p.y) for _, p in sources)
                net_tiles.update((p.x, p.y) for _, p in sinks)
                refs = [_port_ref(b.block_id, p) for b, p in sinks]
                self.add_net(
                    item, rate, _port_ref(sb.block_id, sp), refs,
                    [[x, y] for x, y in sorted(net_tiles)],
                    mixed_with=sorted(group_mixed.get(gid, set())),
                )
        if not product_items:
            raise RuntimeError("lane general: missing product output port")
        reserved_fluid_adj: set[tuple[int, int]] = set()
        for _fb in self.blocks:
            for _fp in _fb.ports:
                if _fp.kind == "fluid":
                    for _dx, _dy in ((0, -1), (0, 1), (1, 0), (-1, 0)):
                        reserved_fluid_adj.add((_fp.x + _dx, _fp.y + _dy))
        for product_item in sorted(product_items):
            if product_item in direct_product_ports:
                sources = sorted(
                    direct_product_ports[product_item],
                    key=lambda pair: (pair[1].x, pair[1].y, pair[0].block_id))
                pb, port = sources[0]
                terminal_id = f"terminal:product:{product_item}"
                tx, ty = self.place_terminal(
                    (port.x, port.y), product_item, "consumer",
                    terminal_id, [(0, 0)])
                rate = round(max(
                    port.flow, self.plan.products.get(product_item, 0.0)), 9)
                self.add_net(
                    product_item, rate, _port_ref(pb.block_id, port),
                    [_terminal_ref(terminal_id, tx, ty)], [],
                    mixed_with=[], policy="chest_sink")
                continue
            if product_item not in source_ports:
                raise RuntimeError(
                    f"lane general: missing product output port for {product_item}")
            product_gid = (product_item if product_item in item_row
                           else (gids_by_item.get(product_item) or [product_item])[0])
            if product_item in side_only_outputs:
                sources = sorted(source_ports[product_item],
                                 key=lambda pair: (pair[1].x, pair[1].y,
                                                   pair[0].block_id))
                pb, port = sources[0]
                terminal_id = f"terminal:product:{product_item}"
                side_placed: tuple[int, int] | None = None
                for pdir, (dx, dy) in (
                        (DIR_N, (0, -1)), (DIR_S, (0, 1)),
                        (DIR_E, (1, 0)), (DIR_W, (-1, 0))):
                    tile = (port.x + dx, port.y + dy)
                    if tile in self.occupied or tile in self.terminal_tiles:
                        continue
                    if (port.x, port.y) in self.occupied:
                        continue
                    self.add_belt(port.x, port.y, pdir, product_item,
                                  role="output_stub")
                    tx, ty = self.place_terminal(
                        (port.x, port.y), product_item, "consumer",
                        terminal_id, [(dx, dy)])
                    side_placed = (tx, ty)
                    break
                if side_placed is None:
                    raise RuntimeError(
                        f"lane chain: no side terminal slot for {product_item}")
                tx, ty = side_placed
                rate = round(max(
                    port.flow, self.plan.products.get(product_item, 0.0)), 9)
                self.add_net(
                    product_item, rate, _port_ref(pb.block_id, port),
                    [_terminal_ref(terminal_id, tx, ty)],
                    [[port.x, port.y], [tx, ty]], mixed_with=[])
                continue
            sources = sorted(source_ports[product_item],
                             key=lambda pair: (pair[1].x, pair[1].y, pair[0].block_id))
            pb, port = sources[0]
            terminal_id = f"terminal:product:{product_item}"
            product_y = wrapped_dest_row.get(product_item, port.y)
            product_row_xs = [x for x, y in item_tiles.get(product_gid, set())
                              if y == product_y]
            end_x = max(product_row_xs) if product_row_xs else port.x
            found_tile: tuple[int, int] | None = None
            candidates_x = sorted(set(product_row_xs), reverse=True) or [port.x]
            for avoid_fluid in (True, False):
                for cand_x in candidates_x:
                    for dx, dy in ((1, 0), (0, -1), (0, 1), (-1, 0)):
                        tile = (cand_x + dx, product_y + dy)
                        if avoid_fluid and tile in reserved_fluid_adj:
                            continue
                        try:
                            found_tile = self.place_terminal(
                                (cand_x, product_y), product_item, "consumer",
                                terminal_id, [(dx, dy)])
                            end_x = cand_x
                            break
                        except RuntimeError:
                            continue
                    if found_tile is not None:
                        break
                if found_tile is not None:
                    break
            if found_tile is None:
                raise RuntimeError(
                    f"lane chain: no compact terminal slot near ({end_x}, {product_y}) "
                    f"for {product_item}")
            tx, ty = found_tile
            rate = round(max(port.flow, self.plan.products.get(product_item, 0.0)), 9)
            net_tiles = set(item_tiles.get(product_gid, set()))
            net_tiles.update((p.x, p.y) for _, p in sources)
            net_tiles.add((tx, ty))
            self.add_net(
                product_item, rate, _port_ref(pb.block_id, port),
                [_terminal_ref(terminal_id, tx, ty)],
                [[x, y] for x, y in sorted(net_tiles)],
                mixed_with=sorted(group_mixed.get(product_gid, set())),
            )

    def build_fluids(self) -> None:
        """Connect block fluid ports and supplied/product terminals via pipes."""
        if not any(p.kind == "fluid" for b in self.blocks for p in b.ports):
            return
        base_entities = list(self.entities) + list(self.new_entities) + list(self.terminals)
        occ: set[tuple[int, int]] = set()
        for e in base_entities:
            if e.virtual:
                continue
            if e.kind in ("machine", "inserter", "belt", "splitter", "pipe", "pole"):
                _stamp_occupied(occ, e)
        for t in self.terminals:
            occ.add((t.x, t.y))

        def free_adjacent(
            port_x: int, port_y: int, side: str,
            used_terms: set[tuple[int, int]],
        ) -> tuple[int, int]:
            outward = {"N": (0, -1), "S": (0, 1), "E": (1, 0), "W": (-1, 0)}.get(side, (0, 1))
            cands = [outward, (1, 0), (-1, 0), (0, 1), (0, -1)]
            for dx, dy in cands:
                x, y = port_x + dx, port_y + dy
                if (x, y) in occ or (x, y) in self.terminal_tiles:
                    continue
                if (x, y) in used_terms:
                    continue
                return x, y
            raise RuntimeError(
                f"lane chain: no free fluid terminal tile beside port {(port_x, port_y)}")

        sink_ports: dict[str, list[tuple[BlockInstance, Port]]] = defaultdict(list)
        for b in self.blocks:
            for p in b.ports:
                if p.kind == "fluid" and p.role == "input":
                    sink_ports[p.item].append((b, p))
        for sinks in sink_ports.values():
            sinks.sort(key=lambda pair: (pair[0].block_id, pair[1].port_id))

        def build_terms(per_port: bool
                        ) -> tuple[list[Terminal], list[Entity], set[tuple[int, int]]]:
            terms: list[Terminal] = []
            entities: list[Entity] = []
            used_terms: set[tuple[int, int]] = set()
            for fluid in sorted(self.plan.supplied):
                if fluid not in self.reg.fluids:
                    continue
                sinks = sink_ports.get(fluid, [])
                if not sinks:
                    continue
                chosen = sinks if per_port else sinks[:1]
                for idx, (_sb, sp) in enumerate(chosen):
                    tx, ty = free_adjacent(sp.x, sp.y, sp.side, used_terms)
                    tid = f"terminal:fluid-supplied:{fluid}"
                    if idx:
                        tid += f":port:{idx + 1}"
                    terms.append(Terminal(
                        item=fluid, x=tx, y=ty, role="producer", kind="fluid",
                        name="fluid-terminal", entity_id=tid))
                    entities.append(
                        _terminal_entity(fluid, "producer", "fluid", tx, ty, tid))
                    used_terms.add((tx, ty))
            for fluid in sorted(self.plan.products):
                if fluid not in self.reg.fluids:
                    continue
                sources = sorted(
                    [(b, p) for b in self.blocks for p in b.ports
                     if p.kind == "fluid" and p.role == "output" and p.item == fluid],
                    key=lambda pair: (pair[0].block_id, pair[1].port_id))
                if not sources:
                    continue
                _sb, sp = sources[0]
                tx, ty = free_adjacent(sp.x, sp.y, sp.side, used_terms)
                tid = f"terminal:fluid-product:{fluid}"
                terms.append(Terminal(
                    item=fluid, x=tx, y=ty, role="consumer", kind="fluid",
                    name="fluid-terminal", entity_id=tid))
                entities.append(
                    _terminal_entity(fluid, "consumer", "fluid", tx, ty, tid))
                used_terms.add((tx, ty))
            return terms, entities, used_terms

        fluid_terms, term_entities, term_tiles = build_terms(False)
        pipe_entities, pipe_nets, pipe_warn, flow_report = route_fluid_nets(
            base_entities, self.blocks, self.plan, self.reg, self.cfg,
            fluid_terms, occ)
        if any(w.get("code") == "fluid_port_unreachable" for w in pipe_warn):
            # Dense compact grids can isolate a fluid stub between continuous
            # belt rows.  In that case attach a dedicated supplied terminal to
            # every port so the fluid network stays directly connected.
            fluid_terms, term_entities, term_tiles = build_terms(True)
            pipe_entities, pipe_nets, pipe_warn, flow_report = route_fluid_nets(
                base_entities, self.blocks, self.plan, self.reg, self.cfg,
                fluid_terms, occ)
        for entity in term_entities:
            self.terminals.append(entity)
        self.terminal_tiles.update(term_tiles)
        for e in self.entities:
            if e.kind == "pipe" and e.fluid:
                e.net_id = f"netfluid:{e.fluid}"
        for e in pipe_entities:
            if e.kind == "pipe" and e.fluid:
                e.net_id = f"netfluid:{e.fluid}"
        self.new_entities.extend(pipe_entities)
        self.nets.extend(pipe_nets)
        self.pipe_warnings.extend(pipe_warn)
        self.fluid_flow = flow_report

    def build_multichain(self) -> None:
        """Lay compact top/bottom row buses for a multi-stage lane line."""
        consumers = _consumer_rows(self.blocks)
        if len(consumers) != 1:
            raise RuntimeError("lane multi-chain: expected one consumer row")
        consumer = consumers[0]
        in_ports = sorted(
            [p for p in consumer.ports if p.kind == "item" and p.role == "input"],
            key=lambda p: p.lane)
        out_ports = [p for p in consumer.ports if p.kind == "item" and p.role == "output"]
        if len(in_ports) != 2 or len(out_ports) != 1:
            raise RuntimeError("lane multi-chain: unsupported consumer ports")
        bottom_y = in_ports[0].y
        top_y = out_ports[0].y
        consumer_lane_order = [p.item for p in in_ports]
        consumer_input_items = set(consumer_lane_order)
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
        crossings: dict[str, tuple[int, int, int, int, int]] = {}
        for item in sorted(set(source_ports) - {product_item}):
            drops = output_drops.get(item, [])
            picks = input_pickups.get(item, [])
            if not drops or not picks:
                continue
            drop_ys = {y for _x, y in drops}
            pick_ys = {y for _x, y in picks}
            if len(drop_ys) != 1 or len(pick_ys) != 1:
                continue
            drop_y = next(iter(drop_ys))
            pick_y = next(iter(pick_ys))
            if drop_y == pick_y:
                continue
            min_drop = min(x for x, _y in drops)
            max_drop = max(x for x, _y in drops)
            min_pick = min(x for x, _y in picks)
            max_pick = max(x for x, _y in picks)
            lo_y, hi_y = sorted((drop_y, pick_y))
            gap_x: int | None = None
            for x in range(max_drop + 1, min_pick):
                if all((x, y) not in self.occupied for y in range(lo_y, hi_y + 1)):
                    gap_x = x
                    break
            if gap_x is None:
                raise RuntimeError(f"lane multi-chain: no vertical gap for {item}")
            crossings[item] = (drop_y, pick_y, min_drop, max_pick, gap_x)
        intervals = self._multi_intervals(
            input_pickups, output_drops, source_ports, sink_ports, consumer,
            consumer_input_items, product_item, top_y, bottom_y,
            exclude=set(crossings))
        item_tiles, mixed_pairs = self._lay_multi_rows(
            intervals, output_drops, top_y, set(self.plan.supplied),
            consumer_lane_order)
        for item, (drop_y, pick_y, min_drop, max_pick, gap_x) in sorted(crossings.items()):
            for x in range(min_drop, gap_x):
                self.add_belt(x, drop_y, DIR_E, item, role="input_port")
                item_tiles[item].add((x, drop_y))
            for y in range(drop_y, pick_y):
                self.add_belt(gap_x, y, DIR_S, item, role="input_port")
                item_tiles[item].add((gap_x, y))
            for x in range(gap_x, max_pick + 1):
                self.add_belt(x, pick_y, DIR_E, item, role="input_port")
                item_tiles[item].add((x, pick_y))
        out_by_item = {item: pairs[0] for item, pairs in source_ports.items() if pairs}
        self._lay_consumer_shared(consumer, in_ports, out_by_item,
                                  item_tiles, mixed_pairs)
        self._turn_broken_ends()

        for item in sorted(self.plan.supplied):
            if item not in intervals:
                raise RuntimeError(f"lane multi-chain: missing supplied interval {item}")
            y, start, end = intervals[item]
            terminal_id = f"terminal:supplied:{item}"
            sinks = sorted(sink_ports.get(item, []),
                           key=lambda pair: (pair[1].x, pair[1].y, pair[0].block_id))
            if not sinks:
                raise RuntimeError(f"lane multi-chain: supplied item {item} has no sinks")
            sink_x = min(p.x for _, p in sinks)
            if item in self._lane_info:
                row_y, lane, lo, hi = self._lane_info[item]
                lanes = self._lane_items.get(item)
                tx, ty = self.place_row_terminal(
                    item, "producer", terminal_id, row_y, lo, hi, sink_x, item_tiles,
                    lane=lane, lanes=lanes, any_side=False)
                self.ensure_upstream_belt(
                    tx, row_y, lanes=lanes, item_tiles=item_tiles)
            else:
                tx, ty = self.place_row_terminal(
                    item, "producer", terminal_id, y, start, end, sink_x, item_tiles,
                    lane=None, lanes=None, any_side=True)
                self.ensure_upstream_belt(
                    tx, y, item=item, item_tiles=item_tiles)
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
                        cfg: Config, reg: Registry,
                        max_inside_poles: int = 2
                        ) -> tuple[list[Entity], list[Wire], dict] | None:
    """Cover electric entities with up to N poles minimizing the bbox area."""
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

    best: tuple[tuple[float, ...],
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
    content_area = (maxx - minx) * (maxy - miny)
    if max_inside_poles >= 3 and (best is None or best[0][0] > content_area):
        # Compact multi-row grids can need a third pole to stay inside the
        # content bbox.  Only search it when it can strictly shrink the bbox;
        # otherwise the historical 1/2-pole choice stays byte-identical.
        reach = pole.wire_reach
        inside: list[int] = [
            i for i, c in enumerate(cands)
            if minx <= c[0] and c[0] + pw <= maxx
            and miny <= c[1] and c[1] + ph <= maxy
        ]
        best3: tuple[tuple[float, ...], tuple[tuple[int, int], ...]] | None = None
        coverers: list[list[int]] = [[] for _ in elec]
        for pos_in_inside, cand_i in enumerate(inside):
            bits = masks[cand_i]
            while bits:
                lb = bits & -bits
                bit = lb.bit_length() - 1
                coverers[bit].append(pos_in_inside)
                bits ^= lb
        for ai in range(len(inside)):
            i = inside[ai]
            mi = masks[i]
            for bj in range(ai + 1, len(inside)):
                j = inside[bj]
                mj = masks[j]
                union2 = mi | mj
                if union2 == 0:
                    continue
                rem = full & ~union2
                if rem == 0:
                    continue
                # Pick an uncovered electric cell with the fewest candidate
                # pole positions; only those can complete the triple.
                best_bit = -1
                best_cov_len = 1 << 30
                bits = rem
                while bits:
                    lb = bits & -bits
                    bit = lb.bit_length() - 1
                    clen = len(coverers[bit])
                    if clen < best_cov_len:
                        best_cov_len = clen
                        best_bit = bit
                        if clen <= 1:
                            break
                    bits ^= lb
                for ck in coverers[best_bit]:
                    if ck <= bj:
                        continue
                    k = inside[ck]
                    if (union2 | masks[k]) != full:
                        continue
                    combo = tuple(sorted((cands[i], cands[j], cands[k])))
                    area = bbox_area(combo)
                    if best is not None and area >= best[0][0]:
                        continue
                    edges = []
                    for u in range(3):
                        for v in range(u + 1, 3):
                            d = math.dist(combo[u], combo[v])
                            if d <= reach + 1e-9:
                                edges.append((round(d, 4), combo[u], combo[v]))
                    if len(edges) < 2:
                        continue
                    # Kruskal over the three pole positions.
                    parent = [0, 1, 2]

                    def find(x: int, parent: list[int] = parent) -> int:
                        while parent[x] != x:
                            parent[x] = parent[parent[x]]
                            x = parent[x]
                        return x

                    mst_len = 0.0
                    used = 0
                    for d, u_pos, v_pos in sorted(edges):
                        ui = combo.index(u_pos)
                        vi = combo.index(v_pos)
                        ru, rv = find(ui), find(vi)
                        if ru == rv:
                            continue
                        parent[ru] = rv
                        mst_len += d
                        used += 1
                    if used != 2:
                        continue
                    key3 = (float(area), round(mst_len, 4), float(combo[0][0]),
                            float(combo[0][1]), float(combo[1][0]),
                            float(combo[1][1]), float(combo[2][0]),
                            float(combo[2][1]))
                    if best3 is None or key3 < best3[0]:
                        best3 = (key3, combo)
        if best3 is not None:
            best = (best3[0], best3[1])
    if best is None:
        return None
    chosen = sorted(best[1])
    wires: list[Wire] = []
    if len(chosen) == 2:
        d = math.dist(chosen[0], chosen[1])
        wires.append(Wire(wire_id="wire:0", a=[chosen[0][0], chosen[0][1]],
                          b=[chosen[1][0], chosen[1][1]], length=round(d, 4)))
    elif len(chosen) > 2:
        reach = pole.wire_reach
        candidates_edges = []
        for u in range(len(chosen)):
            for v in range(u + 1, len(chosen)):
                d = math.dist(chosen[u], chosen[v])
                if d <= reach + 1e-9:
                    candidates_edges.append((d, chosen[u], chosen[v]))
        parent = list(range(len(chosen)))

        def find_p(x: int) -> int:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for d, a, b in sorted(candidates_edges):
            ia, ib = chosen.index(a), chosen.index(b)
            ra, rb = find_p(ia), find_p(ib)
            if ra == rb:
                continue
            parent[ra] = rb
            wires.append(Wire(wire_id=f"wire:{len(wires)}",
                              a=[a[0], a[1]], b=[b[0], b[1]],
                              length=round(d, 4)))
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


def _repair_power_coverage(
        all_entities: list[Entity], occupied: set[tuple[int, int]],
        cfg: Config, reg: Registry, poles: list[Entity],
        *, cover_all: bool = False,
) -> tuple[list[Entity], list[Wire], dict] | None:
    """Greedy set-cover fallback when the periodic pole grid leaves gaps."""
    allowed = [p for p in (cfg.tiers.pole_types or []) if p in reg.poles]
    if not allowed and cfg.tiers.pole_max in reg.poles:
        allowed = [cfg.tiers.pole_max]
    if not allowed:
        return None
    pole_name = max(allowed, key=lambda n: (
        reg.poles[n].supply_area, reg.poles[n].wire_reach, n))
    pole = reg.poles[pole_name]
    radius = int(math.floor(pole.supply_area))
    reach = pole.wire_reach
    elec = [e for e in all_entities
            if e.electric and e.kind in ("machine", "inserter", "pump")]
    if not elec:
        return None

    def covers(px: int, py: int, e: Entity) -> bool:
        return (e.x - radius <= px < e.x + e.width + radius
                and e.y - radius <= py < e.y + e.height + radius)

    missing = list(elec) if cover_all else [
        e for e in elec
        if not any(covers(p.x, p.y, e) for p in poles)]
    if not missing:
        return None
    routed = [e for e in all_entities if not e.virtual]
    minx = min(e.x for e in routed)
    maxx = max(e.x + e.width for e in routed)
    miny = min(e.y for e in routed)
    maxy = max(e.y + e.height for e in routed)
    def build_cands(margin: int) -> list[tuple[int, int, int]]:
        out: list[tuple[int, int, int]] = []
        for py in range(miny - margin, maxy + margin):
            for px in range(minx - margin, maxx + margin):
                if (px, py) in occupied:
                    continue
                mask = 0
                for i, e in enumerate(elec):
                    if covers(px, py, e):
                        mask |= 1 << i
                if mask:
                    out.append((px, py, mask))
        return out

    def pick_poles(cand_list: list[tuple[int, int, int]]) -> tuple[
            list[tuple[int, int]], set[tuple[int, int]], int]:
        rem_ = (1 << len(elec)) - 1
        chosen_: list[tuple[int, int]] = []
        used_: set[tuple[int, int]] = set()
        while rem_:
            best = None
            for px, py, mask in cand_list:
                if (px, py) in used_:
                    continue
                gain = (mask & rem_).bit_count()
                if gain <= 0:
                    continue
                key = (-gain, abs(px * 2 - minx - maxx) + abs(py * 2 - miny - maxy),
                       py, px)
                if best is None or key < best[0]:
                    best = (key, px, py, mask)
            if best is None:
                break
            _key, px, py, mask = best
            chosen_.append((px, py))
            used_.add((px, py))
            rem_ &= ~mask
        return chosen_, used_, rem_

    cands = build_cands(0)
    if not cands:
        return None
    chosen, used_c, rem = pick_poles(cands)
    if rem and cover_all:
        expanded = build_cands(radius)
        chosen, used_c, rem = pick_poles(expanded)
        cands = expanded
    if rem:
        return None
    # Guarantee a connected wire graph by adding bridge poles when needed.
    def components(ps: list[tuple[int, int]]) -> list[list[int]]:
        par = list(range(len(ps)))

        def find(a: int) -> int:
            while par[a] != a:
                par[a] = par[par[a]]
                a = par[a]
            return a
        for i in range(len(ps)):
            for j in range(i + 1, len(ps)):
                if math.dist(ps[i], ps[j]) <= reach + 1e-9:
                    ri, rj = find(i), find(j)
                    if ri != rj:
                        par[ri] = rj
        groups: dict[int, list[int]] = defaultdict(list)
        for i in range(len(ps)):
            groups[find(i)].append(i)
        return list(groups.values())

    comps = components(chosen)
    guard = 0
    while len(comps) > 1 and guard < 64:
        guard += 1
        # pick closest pair of components and place a free bridge tile
        placed_bridge = False
        for ai in range(len(comps)):
            for bi in range(ai + 1, len(comps)):
                pts_a = [chosen[i] for i in comps[ai]]
                pts_b = [chosen[i] for i in comps[bi]]
                pair = min(((a, b) for a in pts_a for b in pts_b),
                           key=lambda ab: (math.dist(ab[0], ab[1]), ab))
                a, b = pair
                if math.dist(a, b) <= reach + 1e-9:
                    placed_bridge = True
                    break
                best_b: tuple[tuple[float, int, int], int, int] | None = None
                for px, py, _mask in cands:
                    if (px, py) in used_c:
                        continue
                    d1 = math.dist((px, py), a)
                    d2 = math.dist((px, py), b)
                    if d1 <= reach + 1e-9 and d2 <= reach + 1e-9:
                        bkey = (d1 + d2, py, px)
                        if best_b is None or bkey < best_b[0]:
                            best_b = (bkey, px, py)
                if best_b is not None:
                    chosen.append((best_b[1], best_b[2]))
                    used_c.add((best_b[1], best_b[2]))
                    placed_bridge = True
                    break
            if placed_bridge:
                break
        if not placed_bridge:
            break
        comps = components(chosen)
    if len(comps) != 1:
        return None
    # Prune redundant poles while keeping coverage and connectivity.
    changed = True
    while changed:
        changed = False
        for idx in range(len(chosen) - 1, -1, -1):
            trial = chosen[:idx] + chosen[idx + 1:]
            if not trial:
                continue
            if any(not any(covers(px, py, e) for px, py in trial)
                   for e in elec):
                continue
            if len(components(trial)) != 1:
                continue
            chosen = trial
            used_c.discard(chosen[idx] if idx < len(chosen) else (-1, -1))
            changed = True
            break
    chosen.sort()
    pole_entities = [
        Entity(entity_id=f"pole:{i}", name=pole_name, kind="pole",
               x=px, y=py, width=pole.width, height=pole.height,
               direction=0, layer="poles", electric=False)
        for i, (px, py) in enumerate(chosen)
    ]
    edges: list[tuple[float, int, int]] = []
    for i in range(len(chosen)):
        for j in range(i + 1, len(chosen)):
            d = math.dist(chosen[i], chosen[j])
            if d <= reach + 1e-9:
                edges.append((round(d, 4), i, j))
    edges.sort()
    par = list(range(len(chosen)))

    def find2(a: int) -> int:
        while par[a] != a:
            par[a] = par[par[a]]
            a = par[a]
        return a

    wires: list[Wire] = []
    for d, i, j in edges:
        ri, rj = find2(i), find2(j)
        if ri == rj:
            continue
        par[ri] = rj
        wires.append(Wire(
            wire_id=f"wire:{len(wires)}",
            a=[chosen[i][0], chosen[i][1]],
            b=[chosen[j][0], chosen[j][1]], length=round(d, 4)))
    report = {"pole_count": len(pole_entities), "coverage": 1.0,
              "uncovered": 0, "wire_count": len(wires),
              "wire_length": round(sum(w.length for w in wires), 4),
              "pole_type": pole_name}
    return pole_entities, wires, report


def build_lane_chain(entities: list[Entity], blocks: list[BlockInstance],
                     plan: Plan, reg: Registry, cfg: Config,
                     method: str = "sa") -> Layout:
    """Complete a lane-chain layout: buses, terminals, power and backpressure warnings."""
    builder = _Builder(list(entities), blocks, plan, reg, cfg)
    if any(str(b.template).startswith(("lane|gen|", "lane|grid"))
           for b in blocks):
        builder.build_general_chain()
    elif any(str(b.template).startswith(_LINE_PREFIX) for b in blocks):
        builder.build_multichain()
    else:
        builder.build_supply()
        builder.build_outputs()
    if any(str(b.template).startswith(("lane|grid", "lane|fluid|"))
           for b in blocks):
        builder.build_fluids()
    all_entities = list(builder.entities) + builder.new_entities + builder.terminals
    occupied: set[tuple[int, int]] = set()
    for e in all_entities:
        if e.kind in ("machine", "inserter", "belt", "splitter", "pipe", "pole"):
            _stamp_occupied(occupied, e)
        elif e.kind == "terminal":
            occupied.add((e.x, e.y))
    max_inside_poles = 3 if any(
        str(b.template).startswith("lane|grid") for b in blocks) else 2
    inside_power = _place_inside_power(
        all_entities, occupied, cfg, reg, max_inside_poles=max_inside_poles)
    if inside_power is not None:
        poles, wires, power = inside_power
    else:
        poles, wires, power = place_power(
            all_entities, cfg, reg, occupied, prefer_inside=bool(cfg.place.compact))
        repair = _repair_power_coverage(
            all_entities, occupied, cfg, reg, poles)
        if repair is not None:
            poles, wires, power = repair
        elif any(p.direct for b in blocks for p in b.ports):
            alt = _repair_power_coverage(
                all_entities, occupied, cfg, reg, poles, cover_all=True)
            if alt is not None:
                def _bounds(ps):
                    es = [e for e in all_entities if not e.virtual] + ps
                    if not es:
                        return (0, 0, 0)
                    w = max(e.x + e.width for e in es) - min(e.x for e in es)
                    h = max(e.y + e.height for e in es) - min(e.y for e in es)
                    return (w * h, w, h)
                if _bounds(alt[0]) < _bounds(poles):
                    poles, wires, power = alt
    all_entities.extend(poles)
    warnings: list[dict] = list(plan.warnings)
    warnings.extend(builder.pipe_warnings)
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
        meta={"seed": cfg.seed, "method": method, "power": power,
              "fluid_flow": builder.fluid_flow},
    )
