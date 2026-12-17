"""Compact lane-sharing item chain: shared supply buses and dual-lane outputs.

This module builds the deterministic surface-only layout for the small
two-producer/one-consumer chain produced by the ``lane|`` block templates.
It creates:

* one producer terminal per supplied item and a planar splitter tree on the
  west side (no duplicated supply lines),
* a two-lane shared belt row carrying both intermediate items into the
  consumer row,
* one product line to the east terminal,
* power poles around the finished geometry.

No item, recipe, or coordinate from a particular plan is hard-coded: all
geometry is derived from the instantiated block ports and plan DAG.
"""
from __future__ import annotations

import math
from collections import defaultdict

from .config import Config
from .model import BBox, BlockInstance, Entity, Layout, Net, Plan, Port, PortRef, Registry, Wire
from .routing import place_power

DIR_N, DIR_E, DIR_S, DIR_W = 0, 4, 8, 12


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

    def add_belt(self, x: int, y: int, direction: int, item: str,
                 role: str | None = None, lanes: list[str] | None = None,
                 net_id: str | None = None) -> Entity:
        tile = (x, y)
        if tile in self.occupied:
            raise RuntimeError(f"lane chain: belt collision at {tile}")
        self.occupied.add(tile)
        if lanes:
            extra = {"role": role} if role else {}
            entity = Entity(
                entity_id=f"belt:lanes:{x}:{y}", name=self.belt_name, kind="belt",
                x=x, y=y, width=1, height=1, direction=direction, layer="belts",
                item=None, lanes=list(lanes), net_id=net_id, electric=False, extra=extra,
            )
        else:
            extra = {"role": role} if role else {}
            entity = Entity(
                entity_id=f"belt:{item}:{x}:{y}", name=self.belt_name, kind="belt",
                x=x, y=y, width=1, height=1, direction=direction, layer="belts",
                item=item, net_id=net_id or f"net:{item}", electric=False, extra=extra,
            )
        self.new_entities.append(entity)
        return entity

    def add_splitter(self, x: int, y: int, item: str) -> Entity:
        cells = [(x, y), (x, y + 1)]
        for cell in cells:
            if cell in self.occupied:
                raise RuntimeError(f"lane chain: splitter collision at {cell}")
            self.occupied.add(cell)
        entity = Entity(
            entity_id=f"splitter:net:{item}:{x}:{y}", name="splitter", kind="splitter",
            x=x, y=y, width=1, height=2, direction=DIR_E, layer="belts",
            item=item, net_id=f"net:{item}", electric=False,
            extra={"belt": self.belt_name},
        )
        self.new_entities.append(entity)
        return entity

    def _block_ports(self, role: str) -> dict[str, list[tuple[BlockInstance, Port]]]:
        out: dict[str, list[tuple[BlockInstance, Port]]] = defaultdict(list)
        for b in self.blocks:
            for p in b.ports:
                if p.kind == "item" and p.role == role:
                    out[p.item].append((b, p))
        return out

    def build_supply(self) -> None:
        producer_blocks = sorted(
            [b for b in self.blocks if str(b.template).startswith("lane|producer|")],
            key=lambda b: b.recipe)
        sink_ports = self._block_ports("input")
        for b in producer_blocks:
            for p in b.ports:
                if p.kind == "item" and p.role == "input":
                    self.occupied.add((p.x, p.y))
        items = sorted(self.plan.supplied)
        routes: dict[str, dict] = {}
        for item in items:
            sinks = sink_ports.get(item, [])
            if not sinks or len(sinks) > 2:
                raise RuntimeError(f"lane chain: unsupported supplied item {item}")
            rows = sorted(p.y for _, p in sinks)
            routes[item] = {"sinks": sinks, "rows": rows}
        # Multi-sink intervals must form a nested chain so the splitter trees
        # stay planar on the west side of the stacked producers.
        multi = sorted([it for it, r in routes.items() if len(r["rows"]) == 2],
                       key=lambda it: (routes[it]["rows"][0], -routes[it]["rows"][1]))
        for outer, inner in zip(multi, multi[1:], strict=False):
            olo, ohi = routes[outer]["rows"]
            ilo, ihi = routes[inner]["rows"]
            if not (olo < ilo and ihi < ohi):
                raise RuntimeError("lane chain: interleaved shared supply rows")
        item_tiles: dict[str, set[tuple[int, int]]] = defaultdict(set)
        item_splitters: dict[str, set[tuple[int, int]]] = defaultdict(set)
        terminals: dict[str, tuple[int, int]] = {}

        def belt(item: str, x: int, y: int, direction: int) -> None:
            self.add_belt(x, y, direction, item)
            item_tiles[item].add((x, y))

        def splitter(item: str, x: int, y: int) -> None:
            self.add_splitter(x, y, item)
            item_tiles[item].update({(x, y), (x, y + 1)})
            item_splitters[item].update({(x, y), (x, y + 1)})

        inner_min: int | None = None
        for item in reversed(multi):
            lo, hi = routes[item]["rows"]
            if inner_min is None:
                if hi == lo + 1:
                    # Innermost pair on adjacent rows: the splitter outputs
                    # directly onto the two project stubs.
                    splitter_x, term_x, term_y = -1, -2, lo
                    splitter(item, splitter_x, lo)
                    constructed_min = min(splitter_x, term_x)
                else:
                    splitter_x, term_x, term_y = -2, -3, lo
                    splitter(item, splitter_x, lo)
                    belt(item, -1, lo, DIR_E)
                    for y in range(lo + 1, hi):
                        belt(item, -1, y, DIR_S)
                    belt(item, -1, hi, DIR_E)
                    constructed_min = min(splitter_x, term_x, -1)
            else:
                branch_col = inner_min - 1
                splitter_x = branch_col - 1
                term_x, term_y = splitter_x - 1, lo
                splitter(item, splitter_x, lo)
                for x in range(branch_col, 0):
                    belt(item, x, lo, DIR_E)
                for y in range(lo + 1, hi):
                    belt(item, branch_col, y, DIR_S)
                belt(item, branch_col, hi, DIR_E)
                for x in range(branch_col + 1, 0):
                    belt(item, x, hi, DIR_E)
                constructed_min = min(splitter_x, term_x, branch_col)
            terminals[item] = (term_x, term_y)
            inner_min = constructed_min if inner_min is None else min(inner_min, constructed_min)
        for item in items:
            if len(routes[item]["rows"]) == 1:
                row = routes[item]["rows"][0]
                belt(item, -1, row, DIR_E)
                terminals[item] = (-2, row)
        for item in items:
            tx, ty = terminals[item]
            if (tx, ty) in self.occupied:
                raise RuntimeError(f"lane chain: terminal collision at {(tx, ty)}")
            self.occupied.add((tx, ty))
            entity_id = f"terminal:supplied:{item}"
            self.terminals.append(_terminal_entity(item, "producer", "item", tx, ty, entity_id))
            sinks = sorted(routes[item]["sinks"], key=lambda pair: pair[1].y)
            refs = [PortRef(block_id=b.block_id, port_id=p.port_id, x=p.x, y=p.y,
                            direction=p.direction) for b, p in sinks]
            rate = round(sum(p.flow for _, p in sinks), 9)
            tiles = set(item_tiles[item]) | {(tx, ty)}
            tiles.update((p.x, p.y) for _, p in sinks)
            self.nets.append(Net(
                net_id=f"net:{item}", kind="belt", item=item, rate=rate,
                capacity=self.belt_cap, util=round(rate / self.belt_cap, 6),
                source=PortRef(block_id=entity_id, port_id=entity_id, x=tx, y=ty,
                               direction=DIR_E),
                sinks=refs, tiles=[[x, y] for x, y in sorted(tiles)], deficit=0.0,
            ))

    def build_outputs(self) -> None:
        producers = sorted(
            [b for b in self.blocks if str(b.template).startswith("lane|producer|")],
            key=lambda b: b.recipe)
        consumers = [b for b in self.blocks if str(b.template).startswith("lane|row|")]
        if len(producers) != 2 or len(consumers) != 1:
            raise RuntimeError("lane chain: expected two producers and one consumer")
        consumer = consumers[0]
        out_ports: list[tuple[BlockInstance, Port, str]] = []
        for p in producers:
            port = next((q for q in p.ports if q.kind == "item" and q.role == "output"), None)
            if port is None or port.item is None:
                raise RuntimeError(f"lane chain: missing output port on {p.block_id}")
            out_ports.append((p, port, port.item))
        in_ports = [q for q in consumer.ports if q.kind == "item" and q.role == "input"]
        in_ports.sort(key=lambda q: q.lane)
        if len(in_ports) != 2:
            raise RuntimeError("lane chain: consumer needs two input ports")
        lane_items = [out_ports[0][2], out_ports[1][2]]
        if [q.item for q in in_ports] != lane_items:
            raise RuntimeError("lane chain: consumer lane order does not match producers")
        target_y = in_ports[0].y
        consumer_x = in_ports[0].x
        max_px = max(p.x + p.width for p in producers)
        col1 = max_px
        shared_x = consumer_x - 1
        if col1 != max_px or shared_x != max_px + 1:
            raise RuntimeError("lane chain: unexpected producer/consumer spacing")
        # Mark already occupied block tiles so route collisions are caught.
        for e in self.entities:
            if not e.virtual and e.kind in ("machine", "inserter", "belt", "splitter"):
                self.occupied.add((e.x, e.y))
                for dx in range(e.width):
                    for dy in range(e.height):
                        self.occupied.add((e.x + dx, e.y + dy))
        route_tiles: dict[str, set[tuple[int, int]]] = {it: set() for it in lane_items}

        def emit(item: str, x: int, y: int, direction: int) -> None:
            self.add_belt(x, y, direction, item)
            route_tiles[item].add((x, y))

        # Producer 1 (upper block) rises to the shared row in the first gap
        # column, enters straight from the west.
        p1, port1, item1 = out_ports[0]
        sy = port1.y
        if sy == target_y:
            emit(item1, col1, sy, DIR_E)
        else:
            step = -1 if target_y < sy else 1
            dirv = DIR_N if step < 0 else DIR_S
            y = sy
            emit(item1, col1, y, dirv)
            y += step
            while y != target_y:
                emit(item1, col1, y, dirv)
                y += step
            emit(item1, col1, target_y, DIR_E)
        # Producer 2 runs east then north/south in the second gap column and
        # side-loads onto its own lane of the shared tile.
        p2, port2, item2 = out_ports[1]
        sy2 = port2.y
        emit(item2, col1, sy2, DIR_E)
        if sy2 != target_y:
            step = -1 if target_y < sy2 else 1
            dirv = DIR_N if step < 0 else DIR_S
            y = sy2
            while y != target_y:
                emit(item2, shared_x, y, dirv)
                y += step
        else:
            emit(item2, shared_x, sy2, DIR_E)
        self.add_belt(shared_x, target_y, DIR_E, "", role="input_port",
                      lanes=list(lane_items))
        for idx, item in enumerate(lane_items):
            pb, port, _ = out_ports[idx]
            sink = in_ports[idx]
            other = lane_items[1 - idx]
            rate = round(max(port.flow, sink.flow), 9)
            tiles = set(route_tiles[item]) | {(shared_x, target_y),
                                              (port.x, port.y), (sink.x, sink.y)}
            self.nets.append(Net(
                net_id=f"net:{item}", kind="belt", item=item, rate=rate,
                capacity=self.belt_cap, util=round(rate / self.belt_cap, 6),
                source=PortRef(block_id=pb.block_id, port_id=port.port_id,
                               x=port.x, y=port.y, direction=port.direction),
                sinks=[PortRef(block_id=consumer.block_id, port_id=sink.port_id,
                               x=sink.x, y=sink.y, direction=sink.direction)],
                tiles=[[x, y] for x, y in sorted(tiles)], mixed_with=[other],
            ))
        # Consumer product line to one east terminal.
        product_port = next((q for q in consumer.ports
                             if q.kind == "item" and q.role == "output"), None)
        if product_port is None or product_port.item is None:
            raise RuntimeError("lane chain: consumer has no product port")
        item = product_port.item
        terminal_x = product_port.x + 4
        for x in range(product_port.x + 1, terminal_x):
            emit_product = self.add_belt(x, product_port.y, DIR_E, item)
            route_tiles.setdefault(item, set()).add((emit_product.x, emit_product.y))
        entity_id = f"terminal:product:{item}"
        self.terminals.append(_terminal_entity(item, "consumer", "item", terminal_x,
                                               product_port.y, entity_id))
        rate = round(max(product_port.flow, self.plan.products.get(item, 0.0)), 9)
        tiles = {(product_port.x, product_port.y), (terminal_x, product_port.y)}
        tiles |= route_tiles.get(item, set())
        self.nets.append(Net(
            net_id=f"net:{item}", kind="belt", item=item, rate=rate,
            capacity=self.belt_cap, util=round(rate / self.belt_cap, 6),
            source=PortRef(block_id=consumer.block_id, port_id=product_port.port_id,
                           x=product_port.x, y=product_port.y, direction=product_port.direction),
            sinks=[PortRef(block_id=entity_id, port_id=entity_id, x=terminal_x,
                           y=product_port.y, direction=DIR_E)],
            tiles=[[x, y] for x, y in sorted(tiles)],
        ))


def _place_inside_power(entities: list[Entity], occupied: set[tuple[int, int]],
                        cfg: Config, reg: Registry
                        ) -> tuple[list[Entity], list[Wire], dict] | None:
    """Greedy pole cover restricted to the routed (non-margin) bbox."""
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
    cands: list[tuple[int, int]] = []
    for y in range(miny, maxy - pole.height + 1):
        for x in range(minx, maxx - pole.width + 1):
            if all((x + i, y + j) not in occupied
                   for i in range(pole.width) for j in range(pole.height)):
                cands.append((x, y))
    if not cands:
        return None

    def covers(px: int, py: int, e: Entity) -> bool:
        return (e.x - R <= px < e.x + e.width + R
                and e.y - R <= py < e.y + e.height + R)

    cover = {c: {i for i, e in enumerate(elec) if covers(c[0], c[1], e)} for c in cands}
    uncovered = set(range(len(elec)))
    chosen: list[tuple[int, int]] = []
    while uncovered:
        best = None
        for c in cands:
            if c in chosen:
                continue
            gain = len(cover[c] & uncovered)
            if gain <= 0:
                continue
            key = (-gain, c[1], c[0], c)
            if best is None or key < best[0]:
                best = (key, c)
        if best is None:
            return None
        chosen.append(best[1])
        uncovered -= cover[best[1]]
    chosen.sort()
    reach = pole.wire_reach
    wires: list[Wire] = []
    if len(chosen) > 1:
        edges = []
        for i in range(len(chosen)):
            for j in range(i + 1, len(chosen)):
                d = math.dist(chosen[i], chosen[j])
                if d <= reach + 1e-9:
                    edges.append((d, i, j))
        edges.sort()
        par = list(range(len(chosen)))

        def find(a: int) -> int:
            while par[a] != a:
                par[a] = par[par[a]]
                a = par[a]
            return a

        for d, i, j in edges:
            ri, rj = find(i), find(j)
            if ri != rj:
                par[ri] = rj
                wires.append(Wire(wire_id=f"wire:{len(wires)}",
                                  a=[chosen[i][0], chosen[i][1]],
                                  b=[chosen[j][0], chosen[j][1]],
                                  length=round(d, 4)))
        if len({find(i) for i in range(len(chosen))}) != 1:
            return None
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
