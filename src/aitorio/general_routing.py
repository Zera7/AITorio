"""General item-belt routing on a clean instantiated layout.

Uses the bounded directed network/search core from ``router_v2`` but derives
endpoints from logical block ports and terminals instead of relying on a
previous legacy route.  It is transactional: the caller only accepts the
result when the finished layout has fewer strict validation findings.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any

from .config import Config
from .model import Entity, Net, Plan, PortRef, Registry
from .router_v2 import (
    EPS,
    Endpoint,
    Network,
    RoutingFailure,
    check_materialized,
    distance,
    find_path,
    materialize,
    step,
)
from .routing import DIRS, OPP, annotate_underground_entries, assign_belt_shapes


@dataclass
class _NetSpec:
    item: str
    rate: float
    sources: list[Endpoint]
    sinks: list[Endpoint]
    source_refs: dict[str, PortRef]
    sink_refs: dict[str, PortRef]
    connectors: set[tuple[int, int]]


CONNECTOR_DEPTH = 4


def _connector_pair(tile: tuple[int, int], direction: int, source: bool) -> tuple[tuple[int, int], ...]:
    heading = direction if source else OPP[direction]
    return tuple(step(tile, heading, d) for d in range(1, CONNECTOR_DEPTH + 1))


def _endpoint_connectors(ep: Endpoint, source: bool) -> tuple[tuple[int, int], ...]:
    if ep.direction is None:
        return ()
    if source or ep.front:
        return _connector_pair(ep.tile, ep.direction, source)
    allowed = set(DIRS) - {OPP[ep.direction]}
    tiles: list[tuple[int, int]] = []
    for heading in sorted(allowed):
        for d in range(1, CONNECTOR_DEPTH + 1):
            tiles.append(step(ep.tile, OPP[heading], d))
    return tuple(dict.fromkeys(tiles))


def _port_direction(port, base_belts: dict[tuple[int, int], Entity]) -> int:
    entity = base_belts.get((port.x, port.y))
    if entity is not None and entity.kind == "belt":
        return int(entity.direction)
    return int(port.direction)


def _port_ref(block_id: str, port, direction: int) -> PortRef:
    return PortRef(block_id=block_id, port_id=port.port_id, x=port.x, y=port.y,
                   direction=direction)


def _terminal_ref(entity: Entity, direction: int = 4) -> PortRef:
    return PortRef(block_id=entity.entity_id, port_id=entity.entity_id,
                   x=entity.x, y=entity.y, direction=direction)


def _net_specs(entities: list[Entity], blocks, plan: Plan,
               terminals) -> dict[str, _NetSpec]:
    base_belts = {(e.x, e.y): e for e in entities if e.kind == "belt"}
    raw: dict[str, dict[str, Any]] = {}
    for block in blocks:
        for port in block.ports:
            if port.kind != "item":
                continue
            direction = _port_direction(port, base_belts)
            spec = raw.setdefault(port.item, {"sources": [], "sinks": [],
                                               "source_refs": {}, "sink_refs": {},
                                               "connectors": set()})
            endpoint_id = f"{block.block_id}:{port.port_id}"
            base_entity = base_belts.get((port.x, port.y))
            lane_port = bool(base_entity is not None and base_entity.extra.get("lane"))
            endpoint = Endpoint(
                endpoint_id, port.port_id, (port.x, port.y), direction,
                float(port.flow), float(port.flow), terminal=True,
                front=port.role == "input" and not lane_port,
            )
            ref = _port_ref(block.block_id, port, direction)
            if port.role == "output":
                spec["sources"].append(endpoint)
                spec["source_refs"][endpoint_id] = ref
                spec["connectors"].update(_endpoint_connectors(endpoint, True))
            else:
                spec["sinks"].append(endpoint)
                spec["sink_refs"][endpoint_id] = ref
                spec["connectors"].update(_endpoint_connectors(endpoint, False))

    producer_counts: Counter[str] = Counter()
    for t in terminals:
        if t.kind == "item" and t.role == "producer":
            producer_counts[t.item] += 1
    for t in terminals:
        if t.kind != "item":
            continue
        entity = next((e for e in entities
                       if e.kind == "terminal" and e.entity_id == t.entity_id), None)
        if entity is None:
            continue
        spec = raw.setdefault(t.item, {"sources": [], "sinks": [],
                                       "source_refs": {}, "sink_refs": {},
                                       "connectors": set()})
        if t.role == "producer":
            rate = max(0.0, plan.supplied.get(t.item, 0.0)) / max(1, producer_counts[t.item])
            endpoint_id = t.entity_id
            endpoint = Endpoint(endpoint_id, entity.entity_id, (t.x, t.y), 4,
                                rate, rate, terminal=True)
            spec["sources"].append(endpoint)
            spec["source_refs"][endpoint_id] = _terminal_ref(entity)
            spec["connectors"].update(_connector_pair((t.x, t.y), 4, True))
        elif t.materialize:
            rate = plan.products.get(t.item, 0.0)
            if plan.surplus_mode.get(t.item) != "backpressure":
                rate += plan.surplus.get(t.item, 0.0)
            endpoint_id = t.entity_id
            endpoint = Endpoint(endpoint_id, entity.entity_id, (t.x, t.y), 4,
                                rate, rate, terminal=True, front=True)
            spec["sinks"].append(endpoint)
            spec["sink_refs"][endpoint_id] = _terminal_ref(entity)
            spec["connectors"].update(_connector_pair((t.x, t.y), 4, False))

    specs: dict[str, _NetSpec] = {}
    for item, spec in sorted(raw.items()):
        sources: list[Endpoint] = sorted(
            spec["sources"],
            key=lambda ep: (not ep.entity_id.startswith("terminal:"), -ep.rate,
                            ep.tile, ep.entity_id))
        sinks: list[Endpoint] = sorted(spec["sinks"], key=lambda ep: (ep.tile, ep.entity_id))
        source_total = sum(ep.rate for ep in sources)
        sink_total = sum(ep.rate for ep in sinks)
        if not sources and not sinks:
            continue
        terminal_sources = [ep for ep in sources if ep.entity_id.startswith("terminal:")]
        if (sinks and terminal_sources and len(terminal_sources) == len(sources)
                and source_total > sink_total + EPS):
            factor = sink_total / source_total if source_total > 0 else 1.0
            sources = [Endpoint(ep.entity_id, ep.port_id, ep.tile, ep.direction,
                                ep.rate * factor, ep.capacity * factor,
                                terminal=ep.terminal, front=ep.front,
                                approach=ep.approach)
                       for ep in sources]
            source_total = sum(ep.rate for ep in sources)
        if not sinks:
            if plan.surplus_mode.get(item) != "backpressure" or item not in plan.surplus:
                raise RoutingFailure(f"net '{item}': no consumers and no backpressure policy")
        else:
            excess = source_total - sink_total
            backpressure = plan.surplus_mode.get(item) == "backpressure"
            tolerated = False
            if backpressure and excess > EPS:
                supplied = any(ep.entity_id.startswith("terminal:") for ep in sources)
                single_output = all(
                    set(node.outputs) == {item}
                    for node in plan.nodes if item in node.outputs
                )
                if not supplied and single_output:
                    tolerated = True
            if abs(excess) > 1e-4 and not tolerated:
                raise RoutingFailure(
                    f"net '{item}': planned supply {source_total:g}/s and demand "
                    f"{sink_total:g}/s differ"
                )
        rate = max(source_total, sink_total)
        specs[item] = _NetSpec(item, rate, sources, sinks,
                               spec["source_refs"], spec["sink_refs"], spec["connectors"])
    return specs


def _base_entity_tiles(entities: list[Entity]) -> set[tuple[int, int]]:
    tiles: set[tuple[int, int]] = set()
    for e in entities:
        for i in range(max(1, e.width)):
            for j in range(max(1, e.height)):
                tiles.add((e.x + i, e.y + j))
    return tiles



def _route_net(spec: _NetSpec, occupied: set[tuple[int, int]],
               interiors: set[tuple[int, int]], entries: set[tuple[int, int]],
               belt_name: str, belt_cap: float, gap: int, margin: int,
               counters: Counter[str],
               own_fixed: set[tuple[int, int]] | None = None) -> tuple[Network, list[Entity], Net]:
    net_id = f"net:{spec.item}"
    lines = max(1, int((spec.rate / max(belt_cap, 1e-9)) + 0.999999))
    capacity = belt_cap * lines
    net = Net(
        net_id=net_id, kind="belt", item=spec.item, rate=round(spec.rate, 6),
        capacity=capacity, util=round(min(1.0, spec.rate / capacity), 6) if capacity else 0.0,
        source=next(iter(spec.source_refs.values()), None),
        sinks=[spec.sink_refs[ep.entity_id] for ep in spec.sinks
               if ep.entity_id in spec.sink_refs],
        tiles=[], deficit=0.0,
    )

    def connectors(ep: Endpoint, source: bool) -> tuple[tuple[int, int], ...]:
        return _endpoint_connectors(ep, source)

    xs = [x for x, _ in occupied]
    ys = [y for _, y in occupied]
    if xs and ys:
        minx, maxx = min(xs), max(xs)
        miny, maxy = min(ys), max(ys)
        cx, cy = (minx + maxx) // 2, (miny + maxy) // 2
        hub_offset = 4
        hub_candidates: list[tuple[str, tuple[int, int], int]] = [
            ("top", (cx, miny - hub_offset), 0),
            ("bottom", (cx, maxy + hub_offset), 8),
            ("left", (minx - hub_offset, cy), 0),
            ("right", (maxx + hub_offset, cy), 0),
        ]
        hub_candidates = [c for c in hub_candidates if c[1] not in occupied]
    else:
        hub_candidates = []
    configs: list[tuple[int, str, tuple[str, tuple[int, int], int] | None]] = []
    for source_index in range(min(len(spec.sources), 2)):
        for order_name in ("nearest", "tile_rev"):
            configs.append((source_index, order_name, None))
    for source_index in range(min(len(spec.sources), 2)):
        for order_name in ("nearest", "tile_rev"):
            for hub_option in hub_candidates:
                configs.append((source_index, order_name, hub_option))

    last_error: RoutingFailure | None = None
    for source_index, order_name, hub in configs:
        reserved_counts: Counter[tuple[int, int]] = Counter()
        for ep in spec.sources:
            reserved_counts.update(connectors(ep, True))
        for ep in spec.sinks:
            reserved_counts.update(connectors(ep, False))
        base_interiors = set(interiors)
        own_reserved_interiors = set(reserved_counts)
        fake_sink = None
        fixed_sinks = list(spec.sinks)
        if hub is not None:
            _name, hub_tile, hub_dir = hub
            fake_sink = Endpoint(f"hub:{spec.item}", f"hub:{spec.item}",
                                 hub_tile, hub_dir, spec.rate, spec.rate,
                                 terminal=True)
            fixed_sinks.append(fake_sink)
        network = Network(occupied | set(reserved_counts),
                          base_interiors | own_reserved_interiors, entries,
                          spec.sources, fixed_sinks, {}, gap, margin, counters)
        network.allow_start_tunnel = True
        network.fork_penalty_enabled = True
        network.state_limit = 250_000
        network.same_net_extra = set(own_fixed or ())
        network.no_fork_after = {ep.tile for ep in spec.sources}
        network.avoid_entry_fork = True

        def release(tile: tuple[int, int], _counts=reserved_counts,
                    _own=own_reserved_interiors, _base=base_interiors,
                    _network=network, _occ=occupied) -> None:
            _counts[tile] -= 1
            if _counts[tile] <= 0:
                if tile not in _occ:
                    _network.occupied.discard(tile)
                _own.discard(tile)
                _network.interiors = _base | _own | _network.own_interiors

        def release_endpoint(ep: Endpoint, source: bool, _release=release) -> None:
            for tile in connectors(ep, source):
                _release(tile)

        primary = spec.sources[source_index]
        if order_name == "nearest":
            targets = sorted(spec.sinks, key=lambda ep: (
                distance(primary.tile, ep.tile), ep.tile, ep.entity_id))
        elif order_name == "farthest":
            targets = sorted(spec.sinks, key=lambda ep: (
                -distance(primary.tile, ep.tile), ep.tile, ep.entity_id))
        elif order_name == "tile":
            targets = sorted(spec.sinks, key=lambda ep: (ep.tile, ep.entity_id))
        else:
            targets = sorted(spec.sinks, key=lambda ep: (
                (-ep.tile[0], -ep.tile[1]), ep.entity_id))
        try:
            release_endpoint(primary, True)
            if fake_sink is not None:
                network.primary(primary, fake_sink)
                release_endpoint(targets[0], False)
                hub_tile = fake_sink.tile
                predecessors = list(network.graph.predecessors(hub_tile))
                arrival = (network.directions.get(predecessors[0], 0)
                           if predecessors else 0)
                starts = {(hub_tile, arrival, False): hub_tile}
                result = find_path(network.space(), starts, network.goal(targets[0]),
                                   counters, limit=network.state_limit)
                if result is None:
                    raise RoutingFailure(f"hub {hub_tile}: no path to first sink "
                                         f"{targets[0].tile}")
                network.add(result[0])
                split_targets = targets[1:]
            else:
                release_endpoint(targets[0], False)
                network.primary(primary, targets[0])
                split_targets = targets[1:]
            for sink in split_targets:
                release_endpoint(sink, False)
                network.split(sink)
            for source in spec.sources:
                if source is primary:
                    continue
                release_endpoint(source, True)
                network.merge(source, spec.sinks)
        except RoutingFailure as exc:
            last_error = exc
            continue
        routed, updated = materialize(network, net, belt_name, spec.sinks, spec.sources,
                                      [], {}, None)
        check_materialized(network, routed, spec.sources, spec.sinks, include_handoffs=True)
        return network, routed, updated
    assert last_error is not None
    raise last_error

def route_item_nets_general(entities: list[Entity], blocks, plan: Plan, reg: Registry,
                            cfg: Config, terminals, pipe_nets: list[Net]
                            ) -> tuple[list[Entity], list[Net], list[dict], dict[str, Any]]:
    """Route every item net from the clean block/terminal layout.

    ``entities`` is the pre-item-routing layout (block template belts, inserts,
    machines, pipes, poles and terminals).  Generated item belts are added on
    top; template belts stay untouched.
    """
    belt_name = cfg.tiers.belt_max or "transport-belt"
    tier = reg.belts.get(belt_name) or next(iter(reg.belts.values()))
    belt_cap = tier.items_per_s
    gap = tier.underground_max if cfg.route.allow_underground else 0
    specs = _net_specs(entities, blocks, plan, terminals)

    # Normalise template belts belonging to item nets.
    base: list[Entity] = []
    for e in entities:
        if e.kind == "belt" and e.item and not e.net_id:
            e = e.model_copy(update={"net_id": f"net:{e.item}"})
        base.append(e)
    base_belts = [e for e in base if e.kind == "belt" and e.net_id]

    base_occupied = _base_entity_tiles(base)
    item_port_tiles = {(p.x, p.y) for b in blocks for p in b.ports if p.kind == "item"}
    item_connectors = set().union(*(spec.connectors for spec in specs.values()))
    fluid_reserved: set[tuple[int, int]] = set()
    fluid_points = [(p.x, p.y) for b in blocks for p in b.ports if p.kind == "fluid"]
    fluid_points.extend((t.x, t.y) for t in terminals if t.kind == "fluid")
    for fx, fy in fluid_points:
        for dx in range(-2, 3):
            for dy in range(-2, 3):
                tile = (fx + dx, fy + dy)
                if tile in item_port_tiles or tile in item_connectors:
                    continue
                fluid_reserved.add(tile)
    base_occupied |= fluid_reserved
    items = sorted(specs)
    endpoint_counts = {item: len(specs[item].sources) + len(specs[item].sinks)
                       for item in items}
    orders: list[list[str]] = []

    def add_order(key) -> None:
        order = sorted(items, key=key)
        if order not in orders:
            orders.append(order)

    add_order(lambda item: item)
    add_order(lambda item: (-specs[item].rate, -endpoint_counts[item], item))
    add_order(lambda item: (endpoint_counts[item], -specs[item].rate, item))

    last_reason = "no routing order attempted"
    for order in orders:
        counters: Counter[str] = Counter()
        occupied = set(base_occupied)
        interiors: set[tuple[int, int]] = set()
        entries: set[tuple[int, int]] = set()
        new_entities: list[Entity] = []
        nets: list[Net] = []
        route_warnings: list[dict] = []
        pending = set(order)
        failure: str | None = None
        for margin in (12, 20, 32):
            occupied = set(base_occupied)
            interiors = set()
            entries = set()
            new_entities = []
            nets = []
            route_warnings = []
            pending = set(order)
            failure = None
            for item in order:
                spec = specs[item]
                if not spec.sinks:
                    net_id = f"net:{item}"
                    tiles: set[tuple[int, int]] = set()
                    for e in base_belts:
                        if e.net_id == net_id:
                            tiles.add((e.x, e.y))
                    nets.append(Net(
                        net_id=net_id, kind="belt", item=item,
                        rate=round(spec.rate, 6), capacity=belt_cap,
                        util=round(min(1.0, spec.rate / belt_cap), 6),
                        source=next(iter(spec.source_refs.values()), None),
                        sinks=[], tiles=[[x, y] for x, y in sorted(tiles)],
                        deficit=0.0, policy="surplus_backpressure",
                    ))
                    pending.discard(item)
                    continue
                reserved_other: set[tuple[int, int]] = set()
                for other in pending:
                    if other != item:
                        reserved_other |= specs[other].connectors
                reserved_other -= spec.connectors
                net_id = f"net:{item}"
                own_fixed = {c for e in base_belts if e.net_id == net_id
                             for c in _tiles_of(e)}
                try:
                    network, routed, updated = _route_net(
                        spec, occupied | reserved_other, interiors, entries,
                        belt_name, belt_cap, gap, margin, counters, own_fixed,
                    )
                except RoutingFailure as exc:
                    failure = f"{item}: {exc}"
                    break
                for e in routed:
                    new_entities.append(e)
                    for c in _tiles_of(e):
                        occupied.add(c)
                        if e.extra.get("underground") == "input":
                            entries.add(c)
                new_interiors, _ = _underground_interiors(routed)
                interiors |= new_interiors
                pending.discard(item)
                net_id = f"net:{item}"
                lines = max(1, int(spec.rate / max(belt_cap, 1e-9) + 0.999999))
                capacity = belt_cap * lines
                tiles = set(_net_tiles(updated))
                for e in base_belts:
                    if e.net_id == net_id:
                        tiles.add((e.x, e.y))
                for e in routed:
                    if e.net_id == net_id and e.kind in ("belt", "splitter"):
                        for c in _tiles_of(e):
                            tiles.add(c)
                nets.append(Net(
                    net_id=net_id, kind="belt", item=item, rate=round(spec.rate, 6),
                    capacity=capacity, util=round(min(1.0, spec.rate / capacity), 6),
                    source=next(iter(spec.source_refs.values()), None),
                    sinks=[spec.sink_refs[ep.entity_id] for ep in spec.sinks
                           if ep.entity_id in spec.sink_refs],
                    tiles=[[x, y] for x, y in sorted(tiles)], deficit=0.0,
                ))
                if lines > 1:
                    route_warnings.append({
                        "code": "parallel_belt_lines", "severity": "info",
                        "item": item, "rate": round(spec.rate, 6), "lines": lines,
                        "capacity": belt_cap,
                        "message": f"net '{item}' uses {lines} parallel belts for "
                                   f"{spec.rate:.1f}/s",
                    })
            if failure is None:
                break
            last_reason = failure
        if failure is not None:
            continue
        combined = base + new_entities
        combined.sort(key=lambda e: (e.layer, e.entity_id))
        annotate_underground_entries(combined, straight_outputs=True)
        assign_belt_shapes(combined)
        report = {
            "order": order,
            "nets": len(nets),
            "cells": dict(counters),
            "reason": "routed",
        }
        return combined, nets, route_warnings, report
    raise RoutingFailure(last_reason)


def _tiles_of(entity: Entity) -> list[tuple[int, int]]:
    return [(entity.x + i, entity.y + j)
            for i in range(max(1, entity.width))
            for j in range(max(1, entity.height))]


def _underground_interiors(entities: list[Entity]) -> tuple[set[tuple[int, int]], set[tuple[int, int]]]:
    pairs: dict[str, dict[str, Entity]] = {}
    for e in entities:
        if e.kind != "belt":
            continue
        pid = e.extra.get("pair_id")
        role = e.extra.get("underground")
        if pid and role in ("input", "output"):
            pairs.setdefault(str(pid), {})[str(role)] = e
    interior: set[tuple[int, int]] = set()
    endpoints: set[tuple[int, int]] = set()
    for roles in pairs.values():
        a, b = roles.get("input"), roles.get("output")
        if a is None or b is None or a.direction not in DIRS:
            continue
        tile = (a.x, a.y)
        dist = distance(tile, (b.x, b.y))
        if step(tile, a.direction, dist) != (b.x, b.y):
            continue
        endpoints.add(tile)
        endpoints.add((b.x, b.y))
        interior.update(step(tile, a.direction, d) for d in range(1, dist))
    return interior, endpoints


def _net_tiles(net: Net) -> list[tuple[int, int]]:
    return [(int(t[0]), int(t[1])) for t in net.tiles]
