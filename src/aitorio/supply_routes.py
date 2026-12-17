"""Route one independently supplied belt to each group of consumers."""
from collections import Counter, defaultdict
from copy import copy
from dataclasses import replace
from itertools import permutations
from math import isclose

from .model import Net, PortRef
from .router_v2 import (
    Endpoint,
    Network,
    RoutingFailure,
    check_materialized,
    distance,
    flow_proof,
    materialize,
    pair_interiors,
)
from .validate import DIRS, REV, entity_tiles


def _drop_path(drop, direction, blocked, network):
    """Keep the splitter hand-off and the last approach above ground."""
    path, interior = [], set()
    index = 0
    while index < len(drop):
        tile = drop[index]
        if tile in blocked:
            return None
        path.append((tile, direction, False))
        index += 1
        if index == len(drop) or drop[index] not in blocked:
            continue
        if len(path) < 2:
            return None
        entry = index - 1
        while index < len(drop) and drop[index] in blocked:
            index += 1
        if index >= len(drop) - 1 or index - entry - 1 > network.gap:
            return None
        under = set(drop[entry+1:index])
        if under & (network.entries | network.interiors) or drop[index] in network.interiors:
            return None
        interior.update(under)
        path.append((drop[index], direction, True))
        index += 1
    return path, interior


def _receiver_rows(network, sinks, *, include_columns=False):
    """Reserve a straight trunk and splitter drops for each aligned machine row."""
    rows = defaultdict(list)
    for sink in sinks:
        rows[sink.tile[1], sink.approach].append(sink)
    targets, paths, forks = [], [], []
    for (y, direction), row in sorted(rows.items(), key=lambda entry: (entry[0][0], entry[0][1] or 0)):
        row.sort(key=lambda ep: ep.tile)
        if (len(row) < 2 or direction not in {0, 8}
                or any(b.tile[0] - a.tile[0] < 3 for a, b in zip(row, row[1:], strict=False))):
            targets.extend(row)
            continue
        side = DIRS[direction][1]
        first, last = row[0].tile[0], row[-1].tile[0]
        blocked = network.occupied | (network.fixed - {ep.tile for ep in row}) | network.interiors
        for offset, allow_crossings in ((offset, crossing) for crossing in (False, True)
                                        for offset in range(3, 16 if crossing else 12)):
            bus_y = y - offset * side
            trunk = [(x, bus_y) for x in range(first - 2, last + 1)]
            drops = [[(ep.tile[0], i) for i in range(bus_y + side, y + side, side)] for ep in row]
            split_cells = [(ep.tile[0] - 1, bus_y + side) for ep in row[:-1]]
            surface = set(trunk) | set(split_cells)
            if surface & blocked:
                continue
            if allow_crossings:
                found = [_drop_path(drop, direction, blocked - {drop[-1]}, network) for drop in drops]
                if any(path is None for path in found):
                    continue
                paths_with_interiors = found
            else:
                if any(set(drop[:-1]) & blocked for drop in drops):
                    continue
                paths_with_interiors = [([(tile, direction, False) for tile in drop], set()) for drop in drops]
            surface.update(tile for path, _ in paths_with_interiors for tile, _, _ in path[:-1])
            interiors = set().union(*(under for _, under in paths_with_interiors))
            head = trunk[0]
            targets.append(Endpoint(row[0].entity_id, row[0].port_id, head, 4,
                                    sum(ep.rate for ep in row), row[0].capacity, front=True))
            network.fixed.update(surface)
            network.interiors.update(interiors)
            network.own_interiors.update(interiors)
            paths.append([(tile, 4, False) for tile in trunk] + paths_with_interiors[-1][0])
            for ep, cell, (drop, _) in zip(row[:-1], split_cells, paths_with_interiors[:-1], strict=True):
                start, _, _ = drop[0]
                forks.append(((ep.tile[0] - 1, bus_y), cell, start))
                paths.append([(start, 4, False)] + drop[1:])
            break
        else:
            targets.extend(row)
    if not include_columns:
        return targets, paths, forks

    columns = [ep for ep in targets if ep.approach in (4, 12)]
    if not columns:
        return targets, paths, forks
    direction_map = {0: 12, 4: 8, 8: 4, 12: 0, None: None}

    def transpose(tile):
        return tile[1], tile[0]

    def reflected(ep):
        return replace(ep, tile=transpose(ep.tile), direction=direction_map[ep.direction],
                       approach=direction_map[ep.approach])

    proxy = copy(network)
    for attr in ("fixed", "occupied", "interiors", "entries", "own_interiors"):
        setattr(proxy, attr, {transpose(tile) for tile in getattr(network, attr)})
    ends, routes, branches = _receiver_rows(proxy, [reflected(ep) for ep in columns])
    for attr in ("fixed", "interiors", "own_interiors"):
        getattr(network, attr).update(transpose(tile) for tile in getattr(proxy, attr))
    targets = [ep for ep in targets if ep not in columns] + [reflected(ep) for ep in ends]
    paths.extend([(transpose(tile), direction_map[direction], exit_)
                  for tile, direction, exit_ in route] for route in routes)
    forks.extend(tuple(transpose(tile) for tile in branch) for branch in branches)
    return targets, paths, forks


def route_supply_outlets(entities, blocks, plan, reg, cfg, item):
    """Return belt entities, physical nets and the offer for each logical outlet."""
    outlets = sorted((e for e in entities
                      if e.kind == "terminal" and e.item == item and e.extra.get("role") == "producer"),
                     key=lambda e: (e.y, e.x, e.entity_id))
    if not outlets or len({e.extra.get("logical_terminal", e.entity_id) for e in outlets}) != 1:
        raise RoutingFailure(f"{item}: requires physical outlets of one logical terminal")
    if item in plan.products or item in plan.surplus:
        raise RoutingFailure(f"{item}: an outlet route requires a supplied item without product terminals")

    belt_name = cfg.tiers.belt_max or "transport-belt"
    belt = reg.belts[belt_name]
    capacity = belt.items_per_s
    anchors = {(e.x, e.y): e for e in entities if e.kind == "belt" and e.item == item and e.block_id}
    groups = []
    for block in blocks:
        ports = [p for p in block.ports if p.kind == "item" and p.item == item]
        if not ports:
            continue
        if any(p.role != "input" or (p.x, p.y) not in anchors or p.flow <= 0 for p in ports):
            raise RoutingFailure(f"{block.block_id}: unsupported independently supplied port geometry")
        groups.append((sum(p.flow for p in ports), block, ports))
    if not isclose(sum(rate for rate, _, _ in groups), plan.supplied[item], abs_tol=1e-7):
        raise RoutingFailure(f"{item}: independently supplied ports must account for the planned offer")

    # A group keeps all pickup belts of a machine row on the same trunk.
    # Start with the largest rows and attach smaller rows to the nearest open trunk.
    assigned = [[] for _ in outlets]
    loads = [0.0 for _ in outlets]
    for rate, _block, ports in sorted(groups, key=lambda g: (-g[0], g[1].block_id)):
        choices = [i for i, total in enumerate(loads) if total + rate <= capacity + 1e-8]
        if not choices:
            raise RoutingFailure(f"{item}: the port groups do not fit in the declared belt outlets")
        index = min(choices, key=lambda i: (min(abs(p.y - outlets[i].y) for p in ports), loads[i], i))
        assigned[index].extend(ports)
        loads[index] += rate
    if any(not ports for ports in assigned):
        raise RoutingFailure(f"{item}: outlet assignment leaves an unused belt")

    fixed = [e for e in entities if e.kind not in {"belt", "splitter"} or e.item != item or e.block_id]
    occupied = {tile for entity in fixed for tile in entity_tiles(entity)}
    margin = max(cfg.place.margin, cfg.place.gap)
    gap = belt.underground_max if cfg.route.allow_underground else 0
    all_ports = [p for block in blocks for p in block.ports if p.kind == "item"]
    approaches = {
        (p.x, p.y): (p.x + DIRS[REV[p.direction]][0], p.y + DIRS[REV[p.direction]][1])
        for p in all_ports if p.role == "input"
    }
    reserved = set(approaches.values())
    last_failure = None
    for order in permutations(range(len(outlets))):
        if len(outlets) > 4 and order != tuple(range(len(outlets))):
            break
        emitted, nets = [], []
        geometry = set(occupied)
        try:
            for index in order:
                outlet, ports, rate = outlets[index], assigned[index], loads[index]
                source_tile = (outlet.x, outlet.y)
                source = Endpoint(outlet.entity_id, outlet.entity_id, source_tile, 4, rate, capacity, terminal=True)
                sinks = [Endpoint(anchors[p.x, p.y].entity_id, p.port_id, (p.x, p.y), anchors[p.x, p.y].direction,
                                  p.flow, capacity, front=True, approach=p.direction) for p in ports]
                own_anchors = {ep.tile: anchors[ep.tile] for ep in sinks}
                refs = [PortRef(block_id=own_anchors[p.x, p.y].block_id, port_id=p.port_id,
                                x=p.x, y=p.y, direction=p.direction) for p in ports]
                net = Net(net_id=f"net:{item}:outlet:{index + 1}", kind="belt", item=item,
                          capacity=capacity, rate=rate, util=rate / capacity,
                          source=PortRef(block_id=outlet.entity_id, port_id=outlet.entity_id,
                                         x=outlet.x, y=outlet.y, direction=4), sinks=refs)
                own_approaches = {approaches[ep.tile] for ep in sinks}
                interiors, entries = pair_interiors(fixed + emitted)
                foreign_outlet_fronts = {(other.x + 1, other.y) for other in outlets if other is not outlet}
                network = Network(geometry | (reserved - own_approaches) | foreign_outlet_fronts,
                                  interiors, entries, [source], sinks, own_anchors, gap,
                                  margin, Counter())
                targets, local_paths, forks = _receiver_rows(network, sinks,
                                                             include_columns=cfg.name == "B4")
                targets.sort(key=lambda ep: (-distance(source_tile, ep.tile), ep.tile))
                network.primary(source, targets[0])
                for target in targets[1:]:
                    network.split(target)
                for path in local_paths:
                    network.add(path)
                for main, side, output in forks:
                    network.forks[main] = side
                    network.directions[side] = network.directions[main]
                    network.graph.add_edges_from([(main, side), (side, output)])
                routed, net = materialize(network, net, belt_name, sinks, [source], fixed, own_anchors, reg)
                check_materialized(network, routed, [source], sinks)
                flow_proof(network.graph, [source], sinks, capacity)
                geometry.update(tile for entity in routed for tile in entity_tiles(entity))
                emitted.extend(routed)
                nets.append(net)
        except RoutingFailure as failure:
            last_failure = failure
            continue
        loads[-1] = plan.supplied[item] - sum(loads[:-1])
        offers = {outlet.entity_id: rate for outlet, rate in zip(outlets, loads, strict=True)}
        return emitted, nets, offers
    raise RoutingFailure(f"{item}: independent outlet paths unavailable: {last_failure}")
