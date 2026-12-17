"""Connect cable rows at the full capacity of one occupied red-belt lane."""
from collections import Counter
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
    step,
)
from .supply_routes import _receiver_rows
from .validate import REV, entity_tiles

CABLE = "copper-cable"


def route_cable_rows(entities, blocks, plan, reg, cfg):
    belt = reg.belts[cfg.tiers.belt_max]
    capacity = belt.items_per_s
    lane = capacity / 2
    gap = belt.underground_max if cfg.route.allow_underground else 0
    ports = [(b, p) for b in blocks for p in b.ports if p.kind == "item" and p.item == CABLE]
    producers = sorted(((b, p) for b, p in ports if p.role == "output"), key=lambda pair: pair[1].y)
    green = sorted(((b, p) for b, p in ports if b.recipe == "electronic-circuit"),
                   key=lambda pair: (pair[1].y, pair[1].x))
    red = [(b, p) for b, p in ports if b.recipe == "advanced-circuit"]
    surplus = next((e for e in entities if e.kind == "terminal" and e.item == CABLE
                    and e.extra.get("role") == "consumer"), None)
    if len(producers) != 6 or len(green) != 10 or not red or surplus is None:
        raise RoutingFailure("cable rows require five pairs of green-circuit inputs and one red-circuit row")
    # The only partial cable row serves red circuits and the declared surplus.
    full_rows = [pair for pair in producers if isclose(pair[1].flow, lane, abs_tol=1e-7)]
    partial_rows = [pair for pair in producers if pair not in full_rows]
    if len(full_rows) != 5 or len(partial_rows) != 1:
        raise RoutingFailure("cable row output exceeds the available occupied lane")
    receivers = [green[i:i+2] for i in range(0, len(green), 2)] + [red]
    sources = full_rows + partial_rows
    geometry = {tile for entity in entities for tile in entity_tiles(entity)}
    anchors = {(e.x, e.y): e for e in entities if e.kind == "belt" and e.item == CABLE and e.block_id}
    item_fronts = {step((p.x, p.y), REV[p.direction]) for b in blocks for p in b.ports
                   if p.kind == "item" and p.role == "input"}
    item_fronts.update(step((e.x, e.y), 4 if e.extra.get("role") == "producer" else 12) for e in entities
                       if e.kind == "terminal" and e.extra.get("kind") == "item")
    emitted, nets = [], []
    for index, ((source_block, source_port), group) in enumerate(zip(sources, receivers, strict=True)):
        source_tile = source_port.x, source_port.y
        if source_tile not in anchors:
            raise RoutingFailure(f"{source_block.block_id}: cable collector belt missing")
        source = Endpoint(anchors[source_tile].entity_id, source_port.port_id, source_tile,
                          source_port.direction, source_port.flow, lane)
        sinks, refs = [], []
        for block, port in group:
            tile = port.x, port.y
            if tile not in anchors:
                raise RoutingFailure(f"{block.block_id}: cable pickup belt missing")
            sinks.append(Endpoint(anchors[tile].entity_id, port.port_id, tile, anchors[tile].direction,
                                  port.flow, lane, front=True, approach=port.direction))
            refs.append(PortRef(block_id=block.block_id, port_id=port.port_id, x=port.x, y=port.y,
                                direction=port.direction))
        if index == len(sources) - 1:
            tile = surplus.x, surplus.y
            sinks.append(Endpoint(surplus.entity_id, surplus.entity_id, tile, 4,
                                  plan.surplus[CABLE], lane, terminal=True, front=True))
            refs.append(PortRef(block_id=surplus.entity_id, port_id=surplus.entity_id,
                                x=surplus.x, y=surplus.y, direction=4))
        demand = sum(ep.rate for ep in sinks)
        if not isclose(demand, source.rate, abs_tol=1e-6):
            raise RoutingFailure(f"{source_block.block_id}: cable row offers {source.rate:g}/s for {demand:g}/s")
        own_anchors = {tile: anchors[tile] for tile in [source_tile, *(ep.tile for ep in sinks if not ep.terminal)]}
        approach = {step(ep.tile, REV[ep.approach if ep.approach is not None else ep.direction]) for ep in sinks}
        interiors, entries = pair_interiors(entities + emitted)
        network = Network(geometry | (item_fronts - approach), interiors, entries, [source], sinks,
                          own_anchors, gap, max(cfg.place.margin, cfg.place.production_corridor), Counter())
        targets, paths, forks = _receiver_rows(network, sinks)
        targets.sort(key=lambda target: (-distance(source_tile, target.tile), target.tile))
        network.primary(source, targets[0])
        for target in targets[1:]:
            network.split(target)
        for path in paths:
            network.add(path)
        for first, second, output in forks:
            network.forks[first] = second
            network.directions[second] = network.directions[first]
            network.graph.add_edges_from(((first, second), (second, output)))
        net = Net(net_id=f"net:{CABLE}:row:{index+1}", item=CABLE, rate=demand, capacity=lane,
                  util=demand/lane, sinks=refs,
                  source=PortRef(block_id=source_block.block_id, port_id=source_port.port_id,
                                 x=source_port.x, y=source_port.y, direction=source_port.direction))
        routed, net = materialize(network, net, belt.name, sinks, [source], entities, own_anchors, reg)
        check_materialized(network, routed, [source], sinks)
        flow_proof(network.graph, [source], sinks, lane)
        # Keep the collector and its receiver pickup lanes on the same physical trunk.
        used = {entity.entity_id for entity in routed}
        local_blocks = {source_block.block_id, *(b.block_id for b, _ in group)}
        routed.extend(e.model_copy(update={"net_id":net.net_id}) for e in entities
                      if e.item == CABLE and e.kind == "belt" and e.block_id in local_blocks
                      and e.entity_id not in used)
        geometry.update(tile for entity in routed for tile in entity_tiles(entity))
        emitted.extend(routed)
        nets.append(net)
    return emitted, nets
