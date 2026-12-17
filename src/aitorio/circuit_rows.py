"""Pair each B4 green-circuit assembler with its own set of receivers."""
from collections import Counter
from functools import cache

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

GREEN = "electronic-circuit"


def route_circuit_rows(entities, blocks, plan, reg, cfg):
    belt = reg.belts[cfg.tiers.belt_max]
    lane = belt.items_per_s / 2
    gap = belt.underground_max if cfg.route.allow_underground else 0
    ports = [(b, p) for b in blocks for p in b.ports if p.kind == "item" and p.item == GREEN]
    sources = sorted(((b, p) for b, p in ports if p.role == "output"), key=lambda bp: (bp[1].y, bp[1].x))
    processors = sorted(((b,p) for b,p in ports if b.recipe == "processing-unit"),
                        key=lambda bp: (bp[1].y,bp[1].x))
    red = sorted(((b,p) for b,p in ports if b.recipe == "advanced-circuit"), key=lambda bp: bp[1].x)
    surplus = next((e for e in entities if e.kind == "terminal" and e.item == GREEN
                    and e.extra.get("role") == "consumer"), None)
    if len(sources) != 10 or len(processors) != 8 or len(red) != 10 or surplus is None:
        raise RoutingFailure("green-circuit rows require eight processing-unit inputs and two red-circuit groups")
    receivers = [[processor] for processor in processors] + [red[:6], red[6:]]
    weights = [[sum(distance((origin.x, origin.y), (port.x, port.y)) for _, port in group) / len(group)
                for group in receivers] for _, origin in sources]
    @cache
    def match(available):
        if not available:
            return 0, ()
        row = len(weights) - len(available)
        options = []
        for receiver in available:
            cost, rest = match(tuple(other for other in available if other != receiver))
            options.append((weights[row][receiver] + cost, (receiver, *rest)))
        return min(options)

    _, assignment = match(tuple(range(len(receivers))))
    matches = sorted(enumerate(assignment),
                     key=lambda pair: (pair[1] < 8, -weights[pair[0]][pair[1]], pair[0]))
    geometry = {tile for entity in entities for tile in entity_tiles(entity)}
    anchors = {(e.x,e.y): e for e in entities if e.kind == "belt" and e.item == GREEN and e.block_id}
    fronts = {step((p.x,p.y), REV[p.direction]) for b in blocks for p in b.ports
              if p.kind == "item" and p.role == "input"}
    emitted, nets = [], []
    for source_index, group_index in matches:
        source_block, port = sources[source_index]
        origin = port.x, port.y
        if origin not in anchors:
            raise RoutingFailure(f"{source_block.block_id}: the green output belt is missing")
        source = Endpoint(anchors[origin].entity_id, port.port_id, origin, port.direction, port.flow, lane)
        refs, sinks = [], []
        for block, p in receivers[group_index]:
            tile = p.x, p.y
            if tile not in anchors:
                raise RoutingFailure(f"{block.block_id}: the green pickup belt is missing")
            sinks.append(Endpoint(anchors[tile].entity_id, p.port_id, tile, anchors[tile].direction,
                                  p.flow, lane, front=True, approach=p.direction))
            refs.append(PortRef(block_id=block.block_id, port_id=p.port_id, x=p.x, y=p.y, direction=p.direction))
        if group_index == len(receivers) - 1:
            sinks.append(Endpoint(surplus.entity_id, surplus.entity_id, (surplus.x,surplus.y), 4,
                                  plan.surplus[GREEN], lane, terminal=True, front=True))
            refs.append(PortRef(block_id=surplus.entity_id, port_id=surplus.entity_id,
                                x=surplus.x, y=surplus.y, direction=4))
        demand = sum(ep.rate for ep in sinks)
        input_fronts = {step(ep.tile, REV[ep.approach if ep.approach is not None else ep.direction]) for ep in sinks}
        own = {tile: anchors[tile] for tile in [origin, *(ep.tile for ep in sinks if not ep.terminal)]}
        interiors, entries = pair_interiors(entities + emitted)
        network = Network(geometry | (fronts - input_fronts), interiors, entries, [source], sinks,
                          own, gap, max(cfg.place.margin, cfg.place.production_corridor), Counter())
        targets, paths, forks = _receiver_rows(network, sinks)
        targets.sort(key=lambda e: (-distance(origin,e.tile),e.tile))
        network.primary(source, targets[0])
        for target in targets[1:]:
            network.split(target)
        for path in paths:
            network.add(path)
        for a,b,dest in forks:
            network.forks[a] = b
            network.directions[b] = network.directions[a]
            network.graph.add_edges_from(((a,b),(b,dest)))
        net = Net(net_id=f"net:{GREEN}:row:{source_index+1}", item=GREEN, rate=float(demand), capacity=lane,
                  util=float(demand/lane), sinks=refs,
                  source=PortRef(block_id=source_block.block_id, port_id=port.port_id,
                                 x=port.x, y=port.y, direction=port.direction))
        routed, net = materialize(network, net, belt.name, sinks, [source], entities, own, reg)
        check_materialized(network, routed, [source], sinks)
        flow_proof(network.graph, [source], sinks, lane)
        routed_ids = {e.entity_id for e in routed}
        routed.extend(e.model_copy(update={"net_id":net.net_id}) for e in entities
                      if e.item == GREEN and e.kind == "belt" and e.block_id == source_block.block_id
                      and e.entity_id not in routed_ids)
        emitted.extend(routed)
        geometry.update(tile for e in routed for tile in entity_tiles(e))
        nets.append(net)
    return emitted, sorted(nets,key=lambda n:n.net_id)
