"""Route production trunks before the surrounding corridors fill."""
from collections import Counter
from dataclasses import replace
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


def route_production_trunk(entities, blocks, plan, reg, cfg, item, *, collect_first=False):
    belt = reg.belts[cfg.tiers.belt_max]
    lane = belt.items_per_s / 2
    gap = belt.underground_max if cfg.route.allow_underground else 0
    geometry = {tile for e in entities for tile in entity_tiles(e)}
    anchors = {(e.x, e.y): e for e in entities if e.kind == "belt" and e.item == item and e.block_id}
    branches = [(b, p) for b in blocks for p in b.ports if p.kind == "item" and p.item == item]
    sources, sinks, refs, origins = [], [], [], {}
    for block, port in branches:
        tile = port.x, port.y
        anchor = anchors.get(tile)
        if anchor is None:
            raise RoutingFailure(f"{block.block_id}: missing {item} anchor at {tile}")
        ref = PortRef(block_id=block.block_id, port_id=port.port_id, x=port.x, y=port.y,
                      direction=port.direction)
        if port.role == "output":
            sources.append(Endpoint(anchor.entity_id, port.port_id, tile, port.direction, port.flow, lane))
            origins[tile] = ref
        else:
            sinks.append(Endpoint(anchor.entity_id, port.port_id, tile, anchor.direction, port.flow,
                                  lane, front=True, approach=port.direction))
            refs.append(ref)
    terminal = next((e for e in entities if e.kind == "terminal" and e.item == item
                     and e.extra.get("role") == "consumer"), None)
    if terminal is not None:
        rate = plan.products.get(item, 0) + plan.surplus.get(item, 0)
        sinks.append(Endpoint(terminal.entity_id, terminal.entity_id, (terminal.x, terminal.y),
                              4, rate, lane, terminal=True, front=True))
        refs.append(PortRef(block_id=terminal.entity_id, port_id=terminal.entity_id, x=terminal.x,
                            y=terminal.y, direction=4))
    demand = sum(ep.rate for ep in sinks)
    if not sources or demand > lane or not isclose(demand, sum(ep.rate for ep in sources), abs_tol=1e-7):
        raise RoutingFailure(f"{item}: the production trunk does not balance within one lane")
    fronts = {step((p.x, p.y), REV[p.direction]) for b in blocks for p in b.ports
              if p.kind == "item" and p.role == "input"}
    own_fronts = {step(ep.tile, REV[ep.approach if ep.approach is not None else ep.direction]) for ep in sinks}
    own = {ep.tile: anchors[ep.tile] for ep in sources + sinks if not ep.terminal}
    interiors, entries = pair_interiors(entities)
    last_failure = None
    for source in sources:
        network = Network(geometry | (fronts - own_fronts), interiors, entries, sources, sinks, own,
                          gap, max(cfg.place.margin, cfg.place.production_corridor), Counter())
        targets, paths, forks = _receiver_rows(network, sinks, include_columns=True)
        if item == "solid-fuel":
            # The rocket bank has several parallel receiver columns. Feed the
            # column heads from one transverse header before entering the bank.
            heads = [replace(ep, approach=ep.direction) if ep.approach is None and not ep.terminal
                     else ep for ep in targets]
            targets, header, branches = _receiver_rows(network, heads)
            paths.extend(header)
            forks.extend(branches)
        targets.sort(key=lambda sink: (sink.terminal, -distance(source.tile, sink.tile), sink.tile))
        try:
            network.primary(source, targets[0])
            feeders = [ep for ep in sources if ep != source]
            if collect_first:
                feeders.sort(key=lambda ep: (-distance(source.tile, ep.tile), ep.tile))
                for feeder in feeders:
                    network.merge(feeder)
            for target in targets[1:]:
                network.split(target)
            for path in paths:
                network.add(path)
            for main, side, output in forks:
                network.forks[main] = side
                network.directions[side] = network.directions[main]
                network.graph.add_edges_from(((main, side), (side, output)))
            if not collect_first:
                for feeder in feeders:
                    network.merge(feeder, sinks)
            net = Net(net_id=f"net:{item}", kind="belt", item=item, rate=demand, capacity=belt.items_per_s,
                      util=demand / belt.items_per_s, source=origins[source.tile], sinks=refs)
            result, net = materialize(network, net, belt.name, sinks, sources, entities, own, reg)
            check_materialized(network, result, sources, sinks)
            flow_proof(network.graph, sources, sinks, lane)
            return result, [net]
        except RoutingFailure as failure:
            last_failure = failure
    raise RoutingFailure(f"{item}: {last_failure}")
