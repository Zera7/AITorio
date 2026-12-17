"""Compact one-line lane-sharing item chain.

All machines stand in one horizontal line.  The left producers share one
dual-lane supplied-input row above them and a vertical supplier feed on the
far left; their outputs merge onto one dual-lane belt below the machine row
that feeds the consumer row.  Every coordinate is derived from instantiated
block ports and the plan DAG (no recipe/item/coordinate hard-coding).
"""
from __future__ import annotations

import math
from collections import defaultdict

from .config import Config
from .model import BBox, BlockInstance, Entity, Layout, Net, Plan, Port, PortRef, Registry, Wire
from .routing import place_power

DIR_N, DIR_E, DIR_S, DIR_W = 0, 4, 8, 12


def _producer_line_key(b: BlockInstance) -> tuple[int, str]:
    """Leftmost producer is the one with west-edge unique inputs."""
    has_unique = any(p.kind == "item" and p.role == "input" and p.x < 0
                     for p in b.ports)
    return (0 if has_unique else 1, b.recipe)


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


def _terminal_entity(item: str, role: str, kind: str, x: int, y: int,
                     entity_id: str) -> Entity:
    return Entity(
        entity_id=entity_id, name="supplied-terminal" if role == "producer" else "product-terminal",
        kind="terminal", x=x, y=y, width=1, height=1, direction=0, layer="terminals",
        item=item, fluid=item if kind == "fluid" else None, virtual=True, electric=False,
        extra={"role": role, "kind": kind},
    )


class _Builder:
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
            for dx in range(e.width):
                for dy in range(e.height):
                    self.occupied.add((e.x + dx, e.y + dy))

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
        producers = sorted(
            [b for b in self.blocks if str(b.template).startswith("lane|producer|")],
            key=_producer_line_key)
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
            refs = [PortRef(block_id=b.block_id, port_id=p.port_id, x=p.x, y=p.y,
                            direction=p.direction) for b, p in sinks]
            tx, ty = shared_term_pos[item]
            rate = round(sum(p.flow for _, p in sinks), 9)
            tiles = set(shared_tiles) | {(tx, ty)} | {(p.x, p.y) for _, p in sinks}
            self.nets.append(Net(
                net_id=f"net:{item}", kind="belt", item=item, rate=rate,
                capacity=self.belt_cap, util=round(rate / self.belt_cap, 6),
                source=PortRef(block_id=f"terminal:supplied:{item}",
                               port_id=f"terminal:supplied:{item}", x=tx, y=ty,
                               direction=DIR_E),
                sinks=refs, tiles=[[x, y] for x, y in sorted(tiles)],
                mixed_with=[other for other in shared if other != item],
                deficit=0.0,
            ))
        for item in unique:
            sinks = inputs[item]
            if len(sinks) != 1:
                raise RuntimeError("lane chain: unique supplied input needs one sink")
            b, p = sinks[0]
            self.add_belt(p.x, p.y, DIR_E, item, role="input_port")
            tx, ty = self.place_terminal(
                (p.x, p.y), item, "producer", f"terminal:supplied:{item}",
                [(-1, 0), (0, -1), (0, 1), (1, 0)])
            rate = round(p.flow, 9)
            tiles = {(p.x, p.y), (tx, ty)}
            self.nets.append(Net(
                net_id=f"net:{item}", kind="belt", item=item, rate=rate,
                capacity=self.belt_cap, util=round(rate / self.belt_cap, 6),
                source=PortRef(block_id=f"terminal:supplied:{item}",
                               port_id=f"terminal:supplied:{item}", x=tx, y=ty,
                               direction=DIR_E),
                sinks=[PortRef(block_id=b.block_id, port_id=p.port_id, x=p.x, y=p.y,
                               direction=p.direction)],
                tiles=[[x, y] for x, y in sorted(tiles)], deficit=0.0,
            ))

    def build_outputs(self) -> None:
        producers = sorted(
            [b for b in self.blocks if str(b.template).startswith("lane|producer|")],
            key=_producer_line_key)
        consumers = [b for b in self.blocks if str(b.template).startswith("lane|row|")]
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
            self.nets.append(Net(
                net_id=f"net:{item}", kind="belt", item=item, rate=rate,
                capacity=self.belt_cap, util=round(rate / self.belt_cap, 6),
                source=PortRef(block_id=pb.block_id, port_id=port.port_id,
                               x=port.x, y=port.y, direction=port.direction),
                sinks=[PortRef(block_id=consumer.block_id, port_id=sink.port_id,
                               x=sink.x, y=sink.y, direction=sink.direction)],
                tiles=[[x, y] for x, y in sorted(tiles)], mixed_with=[other],
            ))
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
        self.nets.append(Net(
            net_id=f"net:{item}", kind="belt", item=item, rate=rate,
            capacity=self.belt_cap, util=round(rate / self.belt_cap, 6),
            source=PortRef(block_id=consumer.block_id, port_id=product_port.port_id,
                           x=product_port.x, y=product_port.y, direction=product_port.direction),
            sinks=[PortRef(block_id=entity_id, port_id=entity_id, x=tx, y=ty,
                           direction=DIR_E)],
            tiles=[[product_port.x, product_port.y], [tx, ty]],
        ))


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
    R = int(math.floor(pole.supply_area))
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
        return (e.x - R <= px < e.x + e.width + R
                and e.y - R <= py < e.y + e.height + R)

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
    reach = pole.wire_reach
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
    builder = _Builder(list(entities), blocks, plan, reg, cfg)
    builder.build_supply()
    builder.build_outputs()
    all_entities = list(builder.entities) + builder.new_entities + builder.terminals
    occupied: set[tuple[int, int]] = set()
    for e in all_entities:
        if e.kind in ("machine", "inserter", "belt", "splitter", "pipe", "pole"):
            for dx in range(e.width):
                for dy in range(e.height):
                    occupied.add((e.x + dx, e.y + dy))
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
    for item, surplus in sorted(plan.surplus.items()):
        if plan.surplus_mode.get(item) == "backpressure":
            warnings.append({
                "code": "surplus_backpressure", "severity": "info", "item": item,
                "rate": round(float(surplus), 6), "mode": "backpressure",
                "message": f"surplus {surplus:.3g}/s of {item} fills the belt; "
                           f"no terminal is routed",
            })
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
