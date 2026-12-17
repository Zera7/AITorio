"""Connect existing pipe manifolds to the actual machine connectors."""
from collections import Counter, defaultdict, deque
from math import floor

import networkx as nx

from .model import Entity
from .router_v2 import distance, issue_key, step, strict_issues
from .validate import DIRS, REV, _pipe_allows, _pipe_pair, entity_tiles


def connector_tile(machine, connection):
    x, y = connection.x, connection.y
    for _ in range(machine.direction // 4):
        x, y = -y, x
    direction = (connection.connections[0] + machine.direction) % 16
    inside = (floor(machine.x + machine.width / 2 + x),
              floor(machine.y + machine.height / 2 + y))
    return step(inside, direction), direction


def native_connectors(machine, recipe, prototype):
    connectors = {}
    for role, ingredients in (("input", recipe.ingredients), ("output", recipe.results)):
        names = [ingredient.name for ingredient in ingredients if ingredient.type == "fluid"]
        boxes = [box for box in prototype.fluid_boxes if box.production_type == role and box.connections]
        if 0 < len(names) <= len(boxes):
            connectors.update({(role, name): connector_tile(machine, box)
                               for name, box in zip(names, boxes[:len(names)], strict=True)})
    return connectors


def align_fluid_ports(layout, plan, reg):
    """Extend a manifold by one surface tile when its native connector is adjacent."""
    decisions = []
    baseline = Counter(map(issue_key, strict_issues(layout, plan, reg)))
    machines = defaultdict(list)
    for entity in layout.entities:
        if entity.kind == "machine":
            machines[entity.block_id].append(entity)
    occupied = {tile: e for e in layout.entities for tile in entity_tiles(e)}
    for block in layout.blocks:
        group = machines[block.block_id]
        if len(group) != 1 or not any(port.kind == "fluid" for port in block.ports):
            continue
        machine, = group
        native = native_connectors(machine, reg.recipes[block.recipe], reg.machines[machine.name])

        edits = {}
        added = {}
        updated = {}
        for port in block.ports:
            connector = native.get((port.role, port.item)) if port.kind == "fluid" else None
            if not connector or connector[0] == (port.x, port.y):
                continue
            tile, direction = connector
            old = (port.x, port.y)
            evidence = {"block": block.block_id, "port": port.port_id, "fluid": port.item,
                        "from": old, "to": tile, "accepted": False}
            decisions.append(evidence)
            stub = occupied.get(old)
            at_target = occupied.get(tile) or added.get(tile)
            if (not stub or stub.kind != "pipe" or stub.fluid != port.item or _pipe_pair(stub)
                    or sum(abs(a-b) for a, b in zip(old, tile, strict=True)) != 1):
                evidence["reason"] = "native connector requires more than an adjacent surface extension"
                continue
            if at_target and (at_target.kind != "pipe" or at_target.fluid != port.item or _pipe_pair(at_target)):
                evidence.update(reason="native connector occupied", blocker=at_target.entity_id)
                continue
            if not at_target:
                added[tile] = stub.model_copy(update={
                    "entity_id": f"native:{block.block_id}:{port.port_id}", "x": tile[0], "y": tile[1],
                    "net_id": f"netfluid:{port.item}",
                })
            updated[old] = stub.model_copy(update={"net_id": f"netfluid:{port.item}", "extra": {}})
            edits[port.port_id] = (port.model_copy(update={"x": tile[0], "y": tile[1],
                                                          "direction": direction}), evidence)
        if not edits:
            continue

        def move_ref(ref, block_id=block.block_id, changes=edits):
            if ref is None or ref.block_id != block_id or ref.port_id not in changes:
                return ref
            port, _ = changes[ref.port_id]
            return ref.model_copy(update={"x": port.x, "y": port.y, "direction": port.direction})

        block_update = block.model_copy(update={
            "ports": [edits[p.port_id][0] if p.port_id in edits else p for p in block.ports]})
        nets = []
        changed_fluids = {port.item for port, _ in edits.values()}
        for net in layout.nets:
            if net.kind == "pipe" and net.item in changed_fluids:
                tiles = {tuple(t) for t in net.tiles}
                tiles.update(tile for tile, entity in (updated | added).items() if entity.net_id == net.net_id)
                net = net.model_copy(update={"source": move_ref(net.source),
                                             "sinks": [move_ref(ref) for ref in net.sinks],
                                             "tiles": [list(t) for t in sorted(tiles)]})
            nets.append(net)
        by_id = {entity.entity_id: entity for entity in updated.values()}
        entities = [by_id.get(e.entity_id, e) for e in layout.entities] + list(added.values())
        flow = {name: dict(info) for name, info in layout.meta.get("fluid_flow", {}).items()}
        for entity in added.values():
            if entity.fluid in flow:
                flow[entity.fluid]["tiles"] += 1
        candidate = layout.model_copy(update={
            "entities": sorted(entities, key=lambda e: (e.layer, e.entity_id)),
            "blocks": [block_update if b.block_id == block.block_id else b for b in layout.blocks],
            "nets": nets,
            "meta": {**layout.meta, "fluid_flow": flow},
        })
        after = strict_issues(candidate, plan, reg)
        delta = Counter(map(issue_key, after)) - baseline
        if delta:
            issues = [issue.model_dump() for issue in after if issue_key(issue) in delta]
            for _, evidence in edits.values():
                evidence.update(reason="extension introduces strict findings", issues=issues)
            continue
        layout = candidate
        occupied.update(updated)
        occupied.update(added)
        baseline = Counter(map(issue_key, after))
        for _, evidence in edits.values():
            evidence["accepted"] = True
    return layout, decisions


def _fluid_graph(pipes):
    graph = nx.Graph()
    graph.add_nodes_from(pipes)
    pairs = defaultdict(list)
    for tile, pipe in pipes.items():
        if pair := _pipe_pair(pipe):
            pairs[pair].append(tile)
        for direction in DIRS:
            neighbor = step(tile, direction)
            other = pipes.get(neighbor)
            if other and _pipe_allows(pipe, direction) and _pipe_allows(other, REV[direction]):
                graph.add_edge(tile, neighbor)
    graph.add_edges_from(ends for ends in pairs.values() if len(ends) == 2)
    return graph


def _discharge_path(layout, occupied, pipes, graph, start, direction, targets, tier):
    """Find a surface path, or escape the connector with one straight tunnel."""
    bounds = layout.bbox
    fluid = pipes[start].fluid
    buried = set()
    pairs = defaultdict(list)
    for tile, pipe in occupied.items():
        if pair := _pipe_pair(pipe):
            pairs[pair].append(tile)
    for ends in pairs.values():
        if len(ends) != 2:
            continue
        a, b = ends
        reach = distance(a, b)
        for heading in DIRS:
            if step(a, heading, reach) == b:
                buried.update(step(a, heading, gap) for gap in range(1, reach))
                break
    foreign = {tile for tile, e in occupied.items()
               if (e.kind == "pipe" or e.kind == "terminal" and e.extra.get("kind") == "fluid")
               and (e.fluid or e.item) != fluid}

    def free(tile, facing=None):
        x, y = tile
        return (tile not in occupied and tile not in buried
                and bounds.min_x - 4 <= x <= bounds.max_x + 4
                and bounds.min_y - 4 <= y <= bounds.max_y + 4
                and all(step(tile, d) not in foreign for d in ((facing,) if facing is not None else DIRS)))

    # Trace outward from the existing drain component to find free tie-ins.
    parent = {}
    queue = deque()
    for tile in sorted(targets):
        for d in DIRS:
            adjacent = step(tile, d)
            if adjacent not in parent and _pipe_allows(pipes[tile], d) and free(adjacent):
                parent[adjacent] = tile
                queue.append(adjacent)
    while queue:
        tile = queue.popleft()
        for d in DIRS:
            adjacent = step(tile, d)
            if adjacent not in parent and free(adjacent):
                parent[adjacent] = tile
                queue.append(adjacent)

    def surface_path(tile):
        path = []
        while tile in parent:
            path.append(tile)
            tile = parent[tile]
        return path

    surface = [surface_path(step(start, d)) for d in DIRS if _pipe_allows(pipes[start], d)]
    candidates = [(len(path), None, path) for path in surface if path]
    if tier is not None and graph.degree[start] == 0 and not _pipe_pair(pipes[start]):
        for reach in range(2, tier.underground_max + 2):
            exit_tile = step(start, direction, reach)
            if any(t in buried or t in pipes or (t in occupied and _pipe_pair(occupied[t]))
                   for t in (step(start, direction, gap) for gap in range(1, reach))):
                break
            if not free(exit_tile, direction):
                continue
            ground = step(exit_tile, direction)
            path = surface_path(ground)
            if exit_tile in path:
                continue
            if path or ground in targets and _pipe_allows(pipes[ground], REV[direction]):
                candidates.append((len(path) + reach, exit_tile, path))
    return min(candidates, key=lambda c: c[0], default=None)


def connect_fluid_outputs(layout, plan, reg):
    """Connect physically placed output stubs to their declared drains."""
    drains = {e.item: (e.x, e.y) for e in layout.entities
              if e.kind == "terminal" and e.extra.get("kind") == "fluid"
              and e.extra.get("role") == "consumer"}
    if not drains:
        return layout, []
    decisions = []
    machines = defaultdict(list)
    for entity in layout.entities:
        if entity.kind == "machine":
            machines[entity.block_id].append(entity)
    baseline = Counter(map(issue_key, strict_issues(layout, plan, reg)))
    tier = reg.pipes.get("pipe-to-ground")
    for block in layout.blocks:
        group = machines[block.block_id]
        if len(group) != 1 or not any(p.kind == "fluid" and p.role == "output" for p in block.ports):
            continue
        machine, = group
        native = native_connectors(machine, reg.recipes[block.recipe], reg.machines[machine.name])
        for port in block.ports:
            fluid = port.item
            start = (port.x, port.y)
            connector = native.get((port.role, fluid))
            if port.kind != "fluid" or port.role != "output" or fluid not in drains:
                continue
            evidence = {"block": block.block_id, "port": port.port_id, "fluid": fluid,
                        "from": start, "to": drains[fluid], "accepted": False}
            if not connector or connector[0] != start:
                decisions.append({**evidence, "reason": "port is not at its native connector"})
                continue
            occupied = {tile: e for e in layout.entities
                        if not e.virtual or e.kind == "terminal" for tile in entity_tiles(e)}
            pipes = {tile: e for tile, e in occupied.items()
                     if (e.kind == "pipe" and e.fluid == fluid) or tile == drains[fluid]}
            if start not in pipes:
                decisions.append({**evidence, "reason": "missing pipe at native connector"})
                continue
            graph = _fluid_graph(pipes)
            targets = nx.node_connected_component(graph, drains[fluid])
            if start in targets:
                continue
            decisions.append(evidence)
            direction = connector[1]
            route = _discharge_path(layout, occupied, pipes, graph, start, direction, targets, tier)
            if route is None:
                evidence["reason"] = "no free discharge path"
                continue
            _, exit_tile, path = route
            net_id = f"netfluid:{fluid}"
            stub = pipes[start]
            base = {"fluid": fluid, "net_id": net_id, "layer": "pipes", "electric": False}
            new_pipes = [Entity(entity_id=f"drain:{fluid}:{x}:{y}", name=stub.name,
                                kind="pipe", x=x, y=y, **base) for x, y in path]
            replacement = stub.model_copy(update={"net_id": net_id})
            if exit_tile is not None:
                x, y = exit_tile
                fields = {"name": tier.name, "direction": direction,
                          "pair_distance": abs(start[0] - x) + abs(start[1] - y) - 1,
                          "pair_id": f"drain:{fluid}:{start[0]}:{start[1]}"}
                replacement = replacement.model_copy(update={**fields, "underground": "input"})
                new_pipes.append(Entity(entity_id=f"drain:{fluid}:{x}:{y}", kind="pipe", x=x, y=y,
                                        underground="output", **fields, **base))
            added = {(e.x, e.y) for e in new_pipes} | {start}
            nets = [
                net.model_copy(update={"tiles": [list(t) for t in sorted(added | set(map(tuple, net.tiles)))]})
                if net.net_id == net_id else net for net in layout.nets
            ]
            entities = [replacement if e is stub else e for e in layout.entities] + new_pipes
            flow = dict(layout.meta.get("fluid_flow", {}))
            if fluid in flow:
                flow[fluid] = {**flow[fluid], "tiles": len(next(n.tiles for n in nets if n.net_id == net_id))}
            candidate = layout.model_copy(update={
                "entities": sorted(entities, key=lambda e: (e.layer, e.entity_id)),
                "nets": nets,
                "meta": {**layout.meta, "fluid_flow": flow},
            })
            after = Counter(map(issue_key, strict_issues(candidate, plan, reg)))
            if after - baseline:
                evidence["reason"] = "discharge path introduces strict findings"
                continue
            layout, baseline = candidate, after
            evidence.update(accepted=True, exit=exit_tile, tiles=path)
    return layout, decisions
