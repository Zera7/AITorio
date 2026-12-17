"""Experimental physical fluid routing around frozen item and power geometry."""
from collections import Counter, defaultdict
from functools import cache
from heapq import heappop, heappush

from aitorio.fluid_ports import native_connectors
from aitorio.model import Entity
from aitorio.router_v2 import step, strict_issues, issue_key
from aitorio.validate import DIRS, REV, entity_tiles, _pipe_allows


def _find_route(start, facing, targets, occupied, used_tunnels, bounds, reach, fluid, reserved):
    def exposes(tile, direction):
        entity = occupied.get(tile)
        return (entity is not None
                and (entity.kind == "pipe" or entity.kind == "terminal"
                     and entity.extra.get("kind") == "fluid")
                and (entity.fluid or entity.item) != fluid
                and _pipe_allows(entity, direction))

    @cache
    def free(tile, directions):
        return (bounds[0] <= tile[0] <= bounds[2] and bounds[1] <= tile[1] <= bounds[3]
                and tile not in occupied and tile not in reserved
                and (directions != tuple(DIRS) or used_tunnels.get(tile) != fluid)
                and not any(exposes(step(tile, d), REV[d]) for d in directions))

    source = start, -1
    queue = [(0, source)]
    paths = {source: (0, None, None)}

    def offer(tile, heading, cost, previous, tunnel=None):
        state = tile, heading
        if state not in paths or cost < paths[state][0]:
            paths[state] = cost, previous, tunnel
            heappush(queue, (cost, state))

    while queue:
        cost, state = heappop(queue)
        if cost != paths[state][0]:
            continue
        tile, heading = state
        if tile in targets:
            surface, tunnels = set(), []
            while state != source:
                _, previous, tunnel = paths[state]
                if tunnel:
                    tunnels.append(tunnel)
                elif state[0] not in targets:
                    surface.add(state[0])
                state = previous
            ends = [end for a, b, _ in tunnels for end in (a, b)]
            if len(set(ends)) != len(ends) or surface.intersection(ends):
                return None
            return surface, tunnels
        for d in DIRS if heading == -1 else (heading,):
            adjacent = step(tile, d)
            if adjacent in targets and _pipe_allows(occupied[adjacent], REV[d]):
                offer(adjacent, -1, cost + 1, state)
            if free(adjacent, tuple(DIRS)):
                offer(adjacent, -1, cost + 1, state)
            entrances = []
            if free(adjacent, (REV[d],)):
                entrances.append(adjacent)
            if state == source and d == facing:
                entrances.append(start)
            for entrance in entrances:
                if entrance in used_tunnels:
                    continue
                for gap in range(1, reach + 1):
                    end = step(entrance, d, gap)
                    entity = occupied.get(end)
                    if (end in used_tunnels or entity and entity.kind == "pipe"
                            and (entity.fluid == fluid or entity.underground)):
                        break
                    if gap >= 2 and free(end, (d,)):
                        offer(end, d, cost + 4 + gap, state, (entrance, end, d))
    return None


def route_native_fluid_ports(layout, reg, margin=10, *, petroleum_first=False, reserved_fronts=(),
                             refresh_flow=False):
    retained = [e for e in layout.entities if e.kind != "pipe"]
    occupied = {t: e for e in retained for t in entity_tiles(e)}
    machines = defaultdict(list)
    terminals = defaultdict(list)
    for e in retained:
        if e.kind == "machine":
            machines[e.block_id].append(e)
        if e.kind == "terminal" and e.extra.get("kind") == "fluid":
            terminals[e.item].append((e.x, e.y))

    bbox = layout.bbox
    bounds = bbox.min_x - margin, bbox.min_y - margin, bbox.max_x + margin, bbox.max_y + margin
    tier = reg.pipes.get("pipe-to-ground")
    if tier is None:
        return layout, [{"reason": "pipe-to-ground tier missing"}]
    dirs = {}
    ports = defaultdict(list)
    producers = defaultdict(list)
    updated = {}
    rotations = {}
    errors = []
    def pipe(fluid, tile):
        return Entity(entity_id=f"native-pipe:{fluid}:{tile[0]}:{tile[1]}",
                      name="pipe", x=tile[0], y=tile[1], kind="pipe", layer="pipes",
                      fluid=fluid, net_id=f"netfluid:{fluid}")

    old_pipes = {(e.x, e.y): e for e in layout.entities if e.kind == "pipe"}
    reserved = set(reserved_fronts) | {
        step((port.x, port.y), REV[port.direction] if port.role == "input" else port.direction)
        for block in layout.blocks for port in block.ports if port.kind == "item"
    }
    for block in layout.blocks:
        group = machines[block.block_id]
        if len(group) != 1:
            continue
        machine, = group
        recipe, prototype = reg.recipes[block.recipe], reg.machines[machine.name]
        native = native_connectors(machine, recipe, prototype)
        if (machine.width == machine.height and len(native) == len(block.ports)
                and any(tile in occupied for tile, _ in native.values())):
            for offset in (8, 4, 12):
                turned = machine.model_copy(update={"direction": (machine.direction + offset) % 16})
                candidate = native_connectors(turned, recipe, prototype)
                if all(tile not in occupied and tile not in reserved for tile, _ in candidate.values()):
                    rotations[block.block_id] = turned
                    native = candidate
                    break
        for port in block.ports:
            if port.kind != "fluid":
                continue
            connector = native.get((port.role, port.item))
            if connector is None:
                return layout, [{"port": port.port_id, "block": block.block_id,
                                 "reason": "native port unavailable"}]
            (x, y), direction = connector
            tile = x, y
            if tile in occupied:
                return layout, [{"port": port.port_id, "block": block.block_id, "tile": tile,
                                 "entity": occupied[tile].entity_id, "reason": "native port occupied"}]
            stub = pipe(port.item, tile)
            if (old := old_pipes.get(tile)) and old.fluid == port.item:
                stub.entity_id = old.entity_id
            occupied[tile] = stub
            dirs[tile] = direction
            ports[port.item].append(tile)
            if port.role == "output":
                producers[port.item].append(tile)
            updated[block.block_id, port.port_id] = port.model_copy(
                update={"x": x, "y": y, "direction": direction, "side": "NESW"[direction // 4]})

    used_tunnels = {}
    # Connect the discharge and feed manifolds before the remaining outputs.
    priorities = {"heavy-oil": 0, "water": 1, "crude-oil": 2, "petroleum-gas": 3}
    if petroleum_first:
        priorities["petroleum-gas"] = -1
    for fluid in sorted(ports, key=lambda f: (priorities.get(f, len(priorities)), f)):
        protected = reserved | {step(tile, d) for tile, d in dirs.items()
                                if occupied[tile].fluid != fluid}
        pending = ports[fluid].copy()
        if petroleum_first and fluid == "petroleum-gas" and producers[fluid]:
            # Connect the last refinery branch before extending this manifold.
            lead = producers[fluid][-1]
            pending.remove(lead)
            pending.insert(0, lead)
        targets = set(terminals[fluid][:1] or pending[:1])
        pending = [p for p in pending + terminals[fluid][1:] if p not in targets]
        while pending:
            next_pending = []
            for start in pending:
                route = _find_route(start, dirs.get(start), targets, occupied, used_tunnels,
                                   bounds, tier.underground_max, fluid, protected)
                if route is None:
                    next_pending.append(start)
                    continue
                surface, tunnels = route
                for tile in sorted(surface):
                    occupied[tile] = pipe(fluid, tile)
                targets.update(surface | {start})
                for a, b, direction in tunnels:
                    length = abs(a[0] - b[0]) + abs(a[1] - b[1])
                    pair = f"native-pair:{fluid}:{a[0]}:{a[1]}"
                    for tile, role in ((a, "input"), (b, "output")):
                        e = occupied.get(tile) or pipe(fluid, tile)
                        occupied[tile] = e.model_copy(update={"name": tier.name, "underground": role,
                            "pair_id": pair, "pair_distance": length - 1, "direction": direction})
                        targets.add(tile)
                    used_tunnels.update({step(a, direction, gap): fluid
                                         for gap in range(length + 1)})
            if next_pending == pending:
                errors.extend({"reason": "no physical path", "fluid": fluid, "tile": p} for p in pending)
                break
            pending = next_pending

    def ref(p):
        port = updated.get((p.block_id, p.port_id)) if p else None
        return p.model_copy(update={"x": port.x, "y": port.y,
                                    "direction": port.direction}) if port else p

    tile_sets = defaultdict(list)
    for tile, e in sorted(occupied.items()):
        if e.kind == "pipe":
            tile_sets[e.fluid].append(list(tile))
    for fluid, terms in terminals.items():
        tile_sets[fluid].extend(map(list, terms))
        tile_sets[fluid].sort()
    nets = [n.model_copy(update={"source": ref(n.source), "sinks": [ref(p) for p in n.sinks],
                                 "tiles": tile_sets[n.item]}) if n.kind == "pipe" else n
            for n in layout.nets]
    blocks = [b.model_copy(update={"direction": rotations[b.block_id].direction
                                               if b.block_id in rotations else b.direction,
                                   "ports": [updated.get((b.block_id, p.port_id), p) for p in b.ports]})
              for b in layout.blocks]
    retained = [rotations.get(e.block_id, e) if e.kind == "machine" else e for e in retained]
    entities = sorted(retained + [e for e in occupied.values() if e.kind == "pipe"],
                      key=lambda e: (e.layer, e.entity_id))
    flow = {fluid: {**info, "tiles": len(tile_sets[fluid]) - len(terminals[fluid])}
            for fluid, info in layout.meta.get("fluid_flow", {}).items()}
    candidate = layout.model_copy(update={
        "entities": entities, "nets": nets, "blocks": blocks,
        "meta": {**layout.meta, "fluid_flow": flow},
    })
    if refresh_flow:
        candidate = _measure_manifolds(candidate)
    return candidate, errors


def _measure_manifolds(layout):
    """Evaluate actual native ports and pipe pairs after replacing the manifold."""
    from aitorio.routing import _maxflow

    previous = layout.meta.get("fluid_flow", {})
    rates = dict(previous)
    nets = []
    for net in layout.nets:
        if net.kind != "pipe":
            nets.append(net)
            continue
        pipes = {(e.x, e.y): e for e in layout.entities if e.kind == "pipe" and e.net_id == net.net_id}
        outlets = {(p.x, p.y) for b in layout.blocks for p in b.ports
                   if p.kind == "fluid" and p.role == "output" and p.item == net.item}
        outlets.update((e.x, e.y) for e in layout.entities
                       if e.kind == "terminal" and e.item == net.item and e.extra.get("role") == "producer")
        inlets = {(p.x, p.y) for p in net.sinks}
        pairs = defaultdict(list)
        for tile, pipe in pipes.items():
            if pipe.pair_id:
                pairs[pipe.pair_id].append(tile)
        links = [tuple(ends) for ends in pairs.values() if len(ends) == 2]
        maximum = _maxflow(set(pipes) | outlets | inlets, outlets, inlets, net.capacity,
                           links=links, manifold=pipes)
        demand = previous.get(net.item, {}).get("demand", net.rate)
        deficit = round(max(0.0, demand - maximum), 6)
        rates[net.item] = {"demand": demand, "max_flow": maximum, "capacity": net.capacity,
                           "deficit": deficit, "tiles": len(pipes)}
        nets.append(net.model_copy(update={"util": demand / net.capacity if net.capacity else 0.0,
                                           "deficit": deficit}))
    return layout.model_copy(update={"nets": nets, "meta": {**layout.meta, "fluid_flow": rates}})


def repair_b2_fluids(layout, plan, reg):
    """Keep the frozen item layout and reject new strict findings."""
    candidate, remaining = route_native_fluid_ports(layout, reg)
    report = {"accepted": False, "unreachable": remaining}
    if candidate is layout:
        return layout, report
    before = Counter(map(issue_key, strict_issues(layout, plan, reg)))
    after = Counter(map(issue_key, strict_issues(candidate, plan, reg)))
    if after - before:
        report["reason"] = "physical pipe network adds strict findings"
        return layout, report
    report["accepted"] = True
    return candidate, report
