"""Bounded, opt-in repair of item routes on a finished layout."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, replace
from heapq import heapify, heappop, heappush
from itertools import count
from time import perf_counter
from typing import Any

import networkx as nx

from .inserter_rates import inserter_rate
from .model import Entity, Layout, Net, Plan, Registry
from .routing import DIRS, OPP, annotate_underground_entries, assign_belt_shapes, direction_between
from .validate import entity_tiles, validate_layout

Tile = tuple[int, int]
State = tuple[Tile, int, bool]  # tile, arrival heading, underground exit
Pair = tuple[Tile, Tile]
Transition = tuple[State, State]
EPS = 1e-6
STATE_LIMIT = 40_000
REPAIR_STATE_BUDGET = 6_000_000


class RoutingFailure(ValueError):
    def __init__(self, message, endpoint=None, approaches=()):
        super().__init__(message)
        self.endpoint = endpoint
        self.approaches = approaches


@dataclass(frozen=True)
class Endpoint:
    entity_id: str
    port_id: str
    tile: Tile
    direction: int | None
    rate: float
    capacity: float
    terminal: bool = False
    front: bool = False
    approach: int | None = None


def step(tile: Tile, heading: int, distance: int = 1) -> Tile:
    dx, dy = DIRS[heading]
    return tile[0] + dx * distance, tile[1] + dy * distance


def distance(a: Tile, b: Tile) -> int:
    return abs(a[0] - b[0]) + abs(a[1] - b[1])


def inserter_tile(arm: Entity, reg: Registry, role: str) -> Tile:
    heading = getattr(arm, f"{role}_direction")
    tier = reg.inserters.get(arm.name)
    reach = getattr(arm, f"{role}_distance")
    if tier is None or reach < 1 or reach > tier.reach or heading not in DIRS:
        raise RoutingFailure(f"{arm.entity_id}: invalid {role} geometry for {arm.name}")
    return step((arm.x, arm.y), heading, reach)


def endpoints(layout: Layout, net: Net, plan: Plan, reg: Registry):
    """Resolve physical endpoints and apportion each machine's flow to its arms."""
    tiles = {tile: entity for entity in layout.entities for tile in entity_tiles(entity)}
    blocks = {block.block_id: block for block in layout.blocks}
    node_by_recipe = {node.recipe: node for node in plan.nodes}
    refs = {(ref.x, ref.y): ref for ref in net.sinks}
    port_at = {(p.x, p.y): p for b in layout.blocks for p in b.ports
               if p.kind == "item" and p.item == net.item}
    machines = defaultdict(list)
    tiers_cfg = (layout.config or {}).get("tiers") or {}
    capacity_bonus = int(tiers_cfg.get("inserter_capacity_bonus", 0) or 0)
    bulk_capacity_bonus = int(tiers_cfg.get("bulk_inserter_capacity_bonus", 0) or 0)
    for arm in sorted(layout.entities, key=lambda e: e.entity_id):
        role = arm.extra.get("role")
        if arm.kind != "inserter" or arm.item != net.item or role not in ("input", "output"):
            continue
        machine_tile = inserter_tile(arm, reg, "drop" if role == "input" else "pickup")
        machine = tiles.get(machine_tile)
        if machine is None or machine.kind != "machine":
            raise RoutingFailure(f"{arm.entity_id}: no machine at {machine_tile}")
        tile = inserter_tile(arm, reg, "pickup" if role == "input" else "drop")
        machines[(machine.entity_id, arm.block_id, role)].append(
            (arm, tile, inserter_rate(reg, arm.name, capacity_bonus, bulk_capacity_bonus)))

    sources: list[Endpoint] = []
    sinks: list[Endpoint] = []
    for (_, block_id, role), arms in machines.items():
        block = blocks.get(block_id) if block_id is not None else None
        node = node_by_recipe.get(block.recipe) if block else None
        if node is None or not node.machines:
            raise RoutingFailure(f"{block_id}: missing planned machine rate")
        item_rates = node.inputs if role == "input" else node.outputs
        rate = item_rates.get(net.item, 0) / node.machines
        capacity = sum(cap for _, _, cap in arms)
        if not capacity or rate > capacity + EPS:
            raise RoutingFailure(f"{block_id}: {role} needs {rate:g}/s with {capacity:g}/s available")
        for arm, tile, cap in arms:
            belt = tiles.get(tile)
            port = port_at.get(tile)
            ref = refs.get(tile)
            if belt is None or belt.kind != "belt" or belt.net_id != net.net_id:
                raise RoutingFailure(f"{arm.entity_id}: missing selected-net {role} belt at {tile}")
            if role == "input" and ref is None and not belt.extra.get("lane"):
                raise RoutingFailure(f"{arm.entity_id}: pickup at {tile} has no Net.sinks reference")
            front = role == "input" and belt.extra.get("role") == "input_stub" and not belt.extra.get("lane")
            approach = (port.direction if role == "input" and port
                        and belt.extra.get("role") == "input_stub" else None)
            endpoint = Endpoint(arm.entity_id, port.port_id if port else arm.entity_id, tile,
                                belt.direction if role == "input" else None,
                                rate * cap / capacity, cap, front=front, approach=approach)
            (sinks if role == "input" else sources).append(endpoint)

    terminals = [e for e in layout.entities if e.kind == "terminal" and e.item == net.item]
    suppliers = sorted((e for e in terminals if e.extra.get("role") == "producer"), key=lambda e: e.entity_id)
    for e in suppliers:
        tile = (e.x, e.y)
        ref = net.source if net.source and (net.source.x, net.source.y) == tile else None
        rate = plan.supplied.get(net.item, 0) / len(suppliers)
        sources.append(Endpoint(e.entity_id, e.entity_id, tile, ref.direction if ref else 4,
                                rate, rate, terminal=True))
    for e in terminals:
        tile = (e.x, e.y)
        if tile in refs and e.extra.get("role") == "consumer":
            rate = plan.products.get(net.item, 0)
            if plan.surplus_mode.get(net.item) != "backpressure":
                rate += plan.surplus.get(net.item, 0)
            sinks.append(Endpoint(e.entity_id, refs[tile].port_id, tile, refs[tile].direction,
                                  rate, rate, terminal=True, front=True))
    missing = set(refs) - {ep.tile for ep in sinks}
    if missing or not sources or not sinks:
        raise RoutingFailure(f"unresolved source/sink endpoints; missing sink tiles {sorted(missing)}")
    excess = sum(e.rate for e in sources) - sum(e.rate for e in sinks)
    backpressure = plan.surplus_mode.get(net.item) == "backpressure"
    if backpressure and excess > EPS:
        # A full output may stop its assembler. Only grant spare production
        # capacity for recipes whose other outputs are unaffected.
        if (abs(excess - plan.surplus.get(net.item, 0)) <= 1e-4
                and not any(ep.terminal for ep in sources)
                and all(set(node.outputs) == {net.item} for node in plan.nodes
                        if net.item in node.outputs)):
            return sources, sinks
    if abs(excess) > 1e-4:
        raise RoutingFailure("planned supply and demand differ at resolved endpoints")
    return sources, sinks


def pair_interiors(entities):
    pairs = defaultdict(dict)
    for e in entities:
        if e.kind == "belt" and e.extra.get("pair_id"):
            pairs[e.extra["pair_id"]][e.extra.get("underground")] = e
    interior, entries = set(), set()
    for ends in pairs.values():
        a, b = ends.get("input"), ends.get("output")
        if a is None or b is None or a.direction not in DIRS:
            continue
        tile = (a.x, a.y)
        gap = distance(tile, (b.x, b.y))
        if step(tile, a.direction, gap) != (b.x, b.y):
            continue
        entries.add(tile)
        interior.update(step(tile, a.direction, d) for d in range(1, gap))
    return interior, entries


@dataclass(frozen=True)
class SearchSpace:
    occupied: set[Tile]
    same_net: set[Tile]
    interiors: set[Tile]
    tunnel_entries: set[Tile]
    gap: int
    bounds: tuple[int, int, int, int]
    allow_start_tunnel: bool = False
    fork_penalty_enabled: bool = False

    def free(self, tile: Tile) -> bool:
        x, y = tile
        left, top, right, bottom = self.bounds
        return left <= x <= right and top <= y <= bottom and tile not in self.occupied


def search(space: SearchSpace, starts: dict[State, Tile], goals: dict[Tile, set[int]],
           counters: Counter, limit: int = STATE_LIMIT,
           excluded: set[Transition] | None = None) -> tuple[list[State], Tile] | None:
    """Find a directed path. Tunnel exits must continue straight on the surface."""
    if not starts or not goals:
        return None
    # Bounding rectangle is a lower bound even for multiple merge targets.
    left, right = min(x for x, _ in goals), max(x for x, _ in goals)
    top, bottom = min(y for _, y in goals), max(y for _, y in goals)

    def remaining(tile):
        x, y = tile
        return max(left-x, 0, x-right) + max(top-y, 0, y-bottom)

    serial = count()
    costs: dict[State, float] = {state: 0.0 for state in starts}
    previous: dict[State, State] = {}
    queue: list[tuple[float, float, int, State]] = [
        (float(remaining(state[0])), 0.0, next(serial), state) for state in starts]
    heapify(queue)
    expanded = 0
    while queue and expanded < limit:
        _, cost, _, state = heappop(queue)
        if cost != costs[state]:
            continue
        tile, incoming, exit_ = state
        expanded += 1
        if incoming in goals.get(tile, ()) and not exit_:
            path = [state]
            while state in previous:
                state = previous[state]
                path.append(state)
            counters["expanded"] += expanded
            return path[::-1], starts[state]
        if tile in goals:
            continue
        options: list[tuple[State, float]] = []
        headings = (incoming,) if exit_ else (incoming, (incoming + 4) % 16, (incoming + 12) % 16)
        for heading in headings:
            nxt = step(tile, heading)
            if space.free(nxt) or heading in goals.get(nxt, ()):
                weight = 1.0 + float(heading != incoming)
                if space.fork_penalty_enabled and space.free(nxt):
                    open_sides = 0
                    for side_heading in ((heading + 4) % 16, (heading + 12) % 16):
                        side = step(nxt, side_heading)
                        out = step(side, heading)
                        if space.free(side) and space.free(out):
                            open_sides += 1
                    if open_sides == 0:
                        weight += 3.0
                    elif open_sides == 1:
                        weight += 1.0
                options.append(((nxt, heading, False), weight))
        if (not exit_ and (space.allow_start_tunnel or state not in starts)
                and space.gap and tile not in space.interiors and tile not in space.same_net):
            for gap in range(1, space.gap + 1):
                under = step(tile, incoming, gap)
                if under in space.same_net or under in space.tunnel_entries or under in space.interiors:
                    break
                dst = step(tile, incoming, gap + 1)
                if space.free(dst) and dst not in goals and dst not in space.interiors:
                    options.append(((dst, incoming, True), float(gap + 3)))
        for next_state, weight in options:
            if excluded and (state, next_state) in excluded:
                continue
            new_cost = cost + weight
            if new_cost < costs.get(next_state, float("inf")):
                costs[next_state] = new_cost
                previous[next_state] = state
                heappush(queue, (new_cost + remaining(next_state[0]), new_cost,
                                 next(serial), next_state))
    counters["expanded"] += expanded
    if queue:
        counters["state_limit_hits"] += 1
    return None


def tunnel_cells(a: Tile, b: Tile, heading: int) -> set[Tile]:
    return {step(a, heading, d) for d in range(1, distance(a, b))}


def path_conflict(path: list[State]) -> Transition | None:
    surface = {state[0] for state in path}
    seen = {path[0][0]}
    reserved: set[Tile] = set()
    for before, current in zip(path, path[1:], strict=False):
        tile, heading, exit_ = current
        if tile in seen:
            return before, current
        if exit_:
            interior = tunnel_cells(before[0], tile, heading)
            if interior & (surface | reserved):
                return before, current
            reserved.update(interior)
        seen.add(tile)
    return None


def find_path(space, starts, goals, counters, limit=STATE_LIMIT):
    excluded = set()
    for _ in range(4):
        result = search(space, starts, goals, counters, limit=limit, excluded=excluded)
        if result is None:
            return None
        conflict = path_conflict(result[0])
        if conflict is None:
            return result
        excluded.add(conflict)
        counters["path_retries"] += 1
    return None


class Network:
    def __init__(self, occupied: set[Tile], interiors: set[Tile], tunnel_entries: set[Tile],
                 sources: list[Endpoint], sinks: list[Endpoint], anchors: dict[Tile, Entity],
                 gap: int, margin: int, counters: Counter):
        self.occupied = occupied
        self.interiors = set(interiors)
        self.entries = set(tunnel_entries)
        self.own_interiors: set[Tile] = set()
        self.same_net_extra: set[Tile] = set()
        self.no_fork_after: set[Tile] = set()
        self.avoid_entry_fork = False
        self.anchors = anchors
        self.fixed = {e.tile for e in sources + sinks} | set(anchors)
        self.graph = nx.DiGraph()
        self.pairs: list[Pair] = []
        self.forks: dict[Tile, Tile] = {}
        self.directions: dict[Tile, int] = {}
        self.primary_tile: Tile | None = None
        self.allow_start_tunnel = False
        self.fork_penalty_enabled = False
        self.state_limit = STATE_LIMIT
        self.gap = gap
        self.counters = counters
        coords = occupied | self.fixed
        self.bounds = (min(x for x, _ in coords) - margin, min(y for _, y in coords) - margin,
                       max(x for x, _ in coords) + margin, max(y for _, y in coords) + margin)

    def space(self, extra=()):
        network = set(self.graph) | set(self.anchors)
        same_net = network | self.same_net_extra
        return SearchSpace(self.occupied | network | self.fixed | self.own_interiors | set(extra), same_net,
                           self.interiors, self.entries, self.gap, self.bounds,
                           allow_start_tunnel=self.allow_start_tunnel,
                           fork_penalty_enabled=self.fork_penalty_enabled)

    def add(self, path: list[State]):
        tiles = [state[0] for state in path]
        self.graph.add_nodes_from(tiles)
        self.graph.add_edges_from(zip(tiles, tiles[1:], strict=False))
        for (a, _, _), (b, heading, exit_) in zip(path, path[1:], strict=False):
            self.directions[a] = heading
            if exit_:
                inside = tunnel_cells(a, b, heading)
                self.pairs.append((a, b))
                self.own_interiors.update(inside)
                self.interiors.update(inside)
                self.entries.add(a)

    def source_start(self, ep: Endpoint):
        if ep.terminal:
            assert ep.direction is not None
            tile = step(ep.tile, ep.direction)
            if not self.space().free(tile):
                raise RoutingFailure(f"{ep.entity_id}: blocked terminal exit {tile}", ep, (tile,))
            return {(tile, ep.direction, False): ep.tile}
        return {(ep.tile, heading, False): ep.tile for heading in DIRS}

    def primary(self, source: Endpoint, sink: Endpoint):
        result = find_path(self.space(), self.source_start(source), self.goal(sink),
                           self.counters, limit=self.state_limit)
        if result is None:
            self.unreachable("primary path unavailable", sink, source)
        path, _ = result
        self.add(path)
        self.primary_tile = source.tile
        if source.terminal:
            self.graph.add_edge(source.tile, path[0][0])

    @staticmethod
    def goal(sink):
        if sink.approach is not None:
            return {sink.tile: {sink.approach}}
        if sink.front:
            return {sink.tile: {sink.direction}}
        return {sink.tile: set(DIRS) - {OPP[sink.direction]}}

    def unreachable(self, reason, endpoint, source=None):
        if source is None:
            detail = f"{endpoint.entity_id} / {endpoint.port_id} at {endpoint.tile}"
        else:
            detail = f"{source.entity_id} at {source.tile} -> {endpoint.port_id} at {endpoint.tile}"
        if endpoint.direction is None:
            approaches = [step(endpoint.tile, heading) for heading in DIRS]
        else:
            headings = self.goal(endpoint)[endpoint.tile]
            approaches = [step(endpoint.tile, OPP[h]) for h in sorted(headings)]
        if source:
            approaches.extend(tile for tile, _, _ in self.source_start(source))
            if not source.terminal:
                approaches.extend(step(source.tile, heading) for heading in DIRS)
        raise RoutingFailure(f"{detail}: {reason}", endpoint, tuple(dict.fromkeys(approaches)))

    def split(self, sink: Endpoint):
        space = self.space()
        blocked = self.fixed | {t for pair in self.pairs for t in pair} | set(self.forks) | set(self.forks.values())
        starts = {}
        fed = nx.descendants(self.graph, self.primary_tile) | {self.primary_tile}
        for main in self.graph:
            if main not in fed or main in blocked or self.graph.in_degree(main) != 1 or self.graph.out_degree(main) != 1:
                continue
            prev = next(self.graph.predecessors(main))
            nxt = next(self.graph.successors(main))
            heading = self.directions[main]
            if prev != step(main, OPP[heading]) or nxt != step(main, heading):
                continue
            if prev in self.forks or prev in self.forks.values():
                continue
            if prev in self.no_fork_after:
                continue
            if self.avoid_entry_fork and nxt in self.entries:
                continue
            for side_heading in ((heading + 4) % 16, (heading + 12) % 16):
                side = step(main, side_heading)
                out = step(side, heading)
                if (space.free(side) and space.free(out)
                        and side not in space.interiors and out != prev):
                    starts[(out, heading, False)] = main
        # A branch may not route back across its own splitter's second cell.
        space = replace(space, allow_start_tunnel=False)
        while starts:
            result = find_path(space, starts, self.goal(sink), self.counters,
                               limit=self.state_limit)
            if result is None:
                break
            path, main = result
            out, heading, _ = path[0]
            side = step(out, OPP[heading])
            if all(t != side for t, _, _ in path[1:]):
                if len(path) > 1 and not path[1][2]:
                    self.add(path)
                    self.forks[main] = side
                    self.directions[side] = heading
                    self.graph.add_edges_from([(main, side), (side, out)])
                    return
            del starts[path[0]]
            self.counters["junction_retries"] += 1
        self.unreachable(f"no reachable splitter branch ({len(starts)} candidate exits)", sink)

    def merge(self, source: Endpoint, sinks=()):
        # Side-load a straight belt with a single straight incoming feed. The
        # shared belt and the added input are each charged at one-lane capacity.
        blocked = self.fixed | {t for pair in self.pairs for t in pair} | set(self.forks) | set(self.forks.values())
        goals = {}
        for tile in self.graph:
            if tile in blocked or self.graph.in_degree(tile) != 1 or self.graph.out_degree(tile) != 1:
                continue
            d = self.directions[tile]
            if next(self.graph.predecessors(tile)) == step(tile, OPP[d]):
                goals[tile] = {(d + 4) % 16, (d + 12) % 16}
        starts = self.source_start(source)
        space = self.space()
        result = None
        if sinks and goals:
            receivers = {ep.tile for ep in sinks}
            counts = Counter(tile for sink in receivers for tile in nx.ancestors(self.graph, sink))
            coverage = {tile: counts[tile] for tile in goals}
            best = max(coverage.values())
            if best < len(receivers) or min(coverage.values()) < best:
                preferred = {tile: headings for tile, headings in goals.items() if coverage[tile] == best}
                if preferred != goals:
                    result = find_path(space, starts, preferred, self.counters,
                                       limit=self.state_limit)
        if result is None:
            result = find_path(space, starts, goals, self.counters,
                               limit=self.state_limit)
        if result is None:
            self.unreachable("no legal side-load merge", source)
        path, _ = result
        self.add(path)
        if source.terminal:
            self.graph.add_edge(source.tile, path[0][0])

    def local_lanes(self, endpoints_: list[Endpoint], lanes, *, producers: bool):
        """Keep directed compact lane segments between physical endpoints."""
        endpoint_at = {ep.tile: ep for ep in endpoints_}
        endpoint_tiles = set(endpoint_at)
        downstream = set()
        upstream = set()
        for tile in sorted(endpoint_tiles):
            e = lanes.get(tile)
            if e is None or not e.extra.get("lane") or e.extra.get("underground"):
                continue
            trail = [tile]
            while (e := lanes.get(trail[-1])) is not None:
                nxt = step(trail[-1], e.direction)
                ne = lanes.get(nxt)
                if (ne is None or not ne.extra.get("lane") or ne.extra.get("underground")
                        or nxt in trail or ne.direction == OPP[e.direction]):
                    break
                receiver = endpoint_at.get(nxt)
                if receiver is not None and not producers and e.direction not in self.goal(receiver)[nxt]:
                    break
                trail.append(nxt)
                if nxt in endpoint_tiles:
                    self.graph.add_edges_from(zip(trail, trail[1:], strict=False))
                    self.directions.update({a: direction_between(a, b)
                                            for a, b in zip(trail, trail[1:], strict=False)})
                    upstream.add(tile)
                    downstream.add(nxt)
                    break
        inactive = upstream if producers else downstream
        if inactive == endpoint_tiles:
            raise RoutingFailure("local endpoint lanes form a cycle")
        return [ep for ep in endpoints_ if ep.tile not in inactive]


def flow_proof(graph, sources, sinks, lane_capacity):
    """Charge every shared cell (including curves and merges) one lane."""
    for ep in sources:
        if ep.tile not in graph or not any(nx.has_path(graph, ep.tile, s.tile) for s in sinks):
            raise RoutingFailure(f"{ep.entity_id}: drop {ep.tile} has no path to a receiver")
    capacities = nx.DiGraph()
    for tile in graph:
        capacities.add_edge((tile, "in"), (tile, "out"), capacity=lane_capacity)
    for a, b in graph.edges:
        capacities.add_edge((a, "out"), (b, "in"), capacity=lane_capacity)
    supply, demand = "supply", "demand"
    capacities.add_nodes_from((supply, demand))
    for endpoints_, is_source in ((sources, True), (sinks, False)):
        rates = defaultdict(float)
        for ep in endpoints_:
            rates[ep.tile] += ep.rate
        for tile, rate in rates.items():
            a, b = (supply, (tile, "in")) if is_source else ((tile, "out"), demand)
            capacities.add_edge(a, b, capacity=rate)
    delivered, flow = nx.maximum_flow(capacities, supply, demand, flow_func=nx.algorithms.flow.edmonds_karp)
    required = sum(ep.rate for ep in sinks)
    if delivered + 1e-4 < required:
        raise RoutingFailure(f"directed one-lane capacity delivered {delivered:g}/{required:g} items/s")
    paths = [{"source": src.entity_id, "sink": dst.port_id, "tiles": nx.shortest_path(graph, src.tile, dst.tile)}
             for dst in sinks for src in sources if nx.has_path(graph, src.tile, dst.tile)]
    remaining = nx.DiGraph()
    remaining.add_nodes_from((supply, demand))
    remaining.add_edges_from((a, b, {"load": load}) for a, outgoing in flow.items()
                             for b, load in outgoing.items() if load > EPS)
    deliveries = []
    while nx.has_path(remaining, supply, demand):
        nodes = nx.shortest_path(remaining, supply, demand)
        edges = list(zip(nodes, nodes[1:], strict=False))
        rate = min(remaining.edges[edge]["load"] for edge in edges)
        for edge in edges:
            balance = remaining.edges[edge]["load"] - rate
            if balance <= EPS:
                remaining.remove_edge(*edge)
            else:
                remaining.edges[edge]["load"] = balance
        deliveries.append({"source_tile": nodes[1][0], "sink_tile": nodes[-2][0],
                           "tiles": [tile for tile, side in nodes[1:-1] if side == "in"], "rate": rate})
    return {"delivered": delivered, "demand": required, "lane_capacity": lane_capacity,
            "deliveries": deliveries,
            "source_loads": [{"tile": tile, "load": load}
                             for (tile, _), load in flow[supply].items()],
            "receivers": [{"port": ep.port_id, "entity": ep.entity_id, "tile": ep.tile, "demand": ep.rate}
                          for ep in sinks],
            "paths": paths, "edges": [{"from": a, "to": b, "load": flow[a, "out"].get((b, "in"), 0)}
                                      for a, b in graph.edges]}


def materialize(network: Network, net: Net, belt_name: str, sinks: list[Endpoint],
                sources: list[Endpoint], fixed: list[Entity], anchors: dict[Tile, Entity],
                reg: Registry | None = None):
    entities = []
    splitter_name = belt_name.replace("transport-belt", "splitter")
    if (splitter_name != "splitter" and reg is not None
            and splitter_name not in reg.items and splitter_name not in reg.sprites):
        splitter_name = "splitter"
    terminal_tiles = {ep.tile for ep in sources + sinks if ep.terminal}
    directions = dict(network.directions)
    for ep in sinks:
        if not ep.terminal and ep.direction is not None:
            directions[ep.tile] = ep.direction
    tunnel = {}
    for a, b in network.pairs:
        pair_id = f"v2:{net.net_id}:{a[0]}:{a[1]}"
        for tile, role in ((a, "input"), (b, "output")):
            tunnel[tile] = {"pair_id": pair_id, "underground": role, "pair_dist": distance(a, b) - 1}
    fork_cells = set(network.forks) | set(network.forks.values())
    for a, b in network.forks.items():
        entities.append(Entity(entity_id=f"v2:{net.net_id}:split:{a[0]}:{a[1]}",
                               name=splitter_name, kind="splitter",
                               x=min(a[0], b[0]), y=min(a[1], b[1]), width=1+abs(a[0]-b[0]),
                               height=1+abs(a[1]-b[1]), direction=directions[a], layer="belts",
                               item=net.item, net_id=net.net_id, capacity=net.capacity))
    for tile in sorted(set(network.graph) - terminal_tiles - fork_cells):
        x, y = tile
        existing = anchors.get(tile)
        extra = {k: v for k, v in existing.extra.items()
                 if k in ("role", "lane", "through")} if existing else {}
        extra.update(tunnel.get(tile, {}))
        entities.append(Entity(entity_id=existing.entity_id if existing else f"v2:{net.net_id}:{x}:{y}",
                               name=existing.name if existing else belt_name, kind="belt", x=x, y=y,
                               direction=directions[tile], layer=existing.layer if existing else "belts",
                               item=net.item, net_id=net.net_id, capacity=net.capacity,
                               block_id=existing.block_id if existing else None, extra=extra))
    annotate_underground_entries(entities + [e for e in fixed if e.kind in ("terminal", "inserter")],
                                 straight_outputs=True)
    assign_belt_shapes(entities + [e for e in fixed if e.kind == "terminal"])
    updated = net.model_copy(update={"tiles": [list(tile) for tile in sorted(set(network.graph) - terminal_tiles)],
                                     "deficit": 0.0})
    return entities, updated


def check_materialized(network: Network, routed: list[Entity], sources, sinks,
                       *, include_handoffs=False) -> None:
    """Cross-check every planned edge against the emitted belt and pair geometry."""
    by_tile = {tile: e for e in routed for tile in entity_tiles(e)}
    terminals = {ep.tile: ep for ep in sources + sinks if ep.terminal}
    expected_tiles = set(network.graph) - set(terminals)
    if set(by_tile) != expected_tiles:
        raise RoutingFailure("materialized footprint differs from the directed network")
    sink_at = {ep.tile: ep for ep in sinks}
    for a, b in network.graph.edges:
        entity = by_tile.get(a)
        target = by_tile.get(b)
        if entity is None:
            ep = terminals[a]
            if step(a, ep.direction) != b:
                raise RoutingFailure(f"{ep.entity_id}: terminal output does not face {b}")
            continue
        if entity is target and entity.kind == "splitter":
            continue  # internal transfer across the two cells
        role = entity.extra.get("underground")
        if role == "input":
            if (target is None or target.extra.get("underground") != "output"
                    or target.extra.get("pair_id") != entity.extra.get("pair_id")
                    or target.direction != entity.direction
                    or step(a, entity.direction, distance(a, b)) != b):
                raise RoutingFailure(f"{a} -> {b}: emitted underground pair differs")
            continue
        if step(a, entity.direction) != b:
            raise RoutingFailure(f"{a} -> {b}: emitted belt faces {entity.direction}")
        if target and (target.direction == OPP[entity.direction]
                       or target.extra.get("underground") == "output"
                       or target.kind == "splitter" and target.direction != entity.direction):
            raise RoutingFailure(f"{a} -> {b}: emitted destination cannot accept this heading")
        if b in sink_at and entity.direction not in Network.goal(sink_at[b])[b]:
            raise RoutingFailure(f"{a} -> {b}: receiver requires front feed")
    for tile, entity in by_tile.items():
        if entity.extra.get("underground") == "input":
            continue
        nxt = step(tile, entity.direction)
        target = by_tile.get(nxt)
        if (target and target.direction != OPP[entity.direction]
                and target.extra.get("underground") != "output"
                and (target.kind != "splitter" or target.direction == entity.direction)
                and not network.graph.has_edge(tile, nxt)):
            if (not include_handoffs or (nxt in sink_at and entity.direction not in Network.goal(sink_at[nxt])[nxt])):
                raise RoutingFailure(f"{tile} -> {nxt}: unexpected same-net surface hand-off")
            network.graph.add_edge(tile, nxt)


def strict_issues(layout, plan, reg):
    return [i for i in validate_layout(layout, plan, layout.blocks, reg).issues
            if i.severity in ("error", "warning")]


def issue_key(issue):
    return issue.code, tuple(sorted(issue.entity_ids)), tuple(issue.tile or ()), issue.message


def issue_details(issues, net, layout):
    by_id = {e.entity_id: e.net_id for e in layout.entities}
    selected_tiles = {tuple(tile) for tile in net.tiles}
    return [dict(issue.model_dump(), selected_net=(
        any(by_id.get(eid) == net.net_id for eid in issue.entity_ids)
        or f"net {net.net_id}:" in issue.message
        or f"net {net.net_id} " in issue.message
        or tuple(issue.tile or ()) in selected_tiles
    )) for issue in issues]


def replace_network(layout: Layout, plan: Plan, reg: Registry, net_id: str,
                    belt_name: str, allow_underground: bool, *,
                    clearing=(), reserved=(), baseline=None, defer_validation=False, retry_ports=False):
    report: dict[str, Any] = {
        "net": net_id, "accepted": False, "integration": "after legacy belt repairs, apron and power",
        "capacity_model": "one lane per physical cell including turns and side-load merges",
        "attempts": [], "seconds": {}}
    started = perf_counter()
    try:
        net = next((n for n in layout.nets if n.net_id == net_id and n.kind == "belt"), None)
        if net is None or net.policy or net.mixed_with or belt_name not in reg.belts:
            raise RoutingFailure("requires a known, unmixed belt net with receivers and a registered belt tier")
        sources, sinks = endpoints(layout, net, plan, reg)
        report.update(sources=[asdict(ep) for ep in sources], sinks=[asdict(ep) for ep in sinks])
        removed = [e for e in layout.entities
                   if e.net_id == net_id and e.kind in ("belt", "splitter")]
        fixed = [e for e in layout.entities if e.net_id != net_id or e.kind not in ("belt", "splitter")]
        cleared_items = {n.item for n in layout.nets if n.net_id in clearing}
        physical_tiles = {inserter_tile(e, reg, "pickup" if e.extra["role"] == "input" else "drop")
                          for e in layout.entities
                          if e.kind == "inserter" and e.item in cleared_items
                          and e.extra.get("role") in ("input", "output")}
        obstacles = [e for e in fixed if e.net_id not in clearing or e.block_id
                     or e.extra.get("lane") or (e.x, e.y) in physical_tiles
                     or e.kind not in ("belt", "splitter")]
        by_tile = {tile: e for e in obstacles for tile in entity_tiles(e)}
        occupied = set(by_tile) | set(reserved)
        old_belts = {(e.x, e.y): e for e in removed if e.kind == "belt"}
        anchors = {tile: e for tile, e in old_belts.items() if e.block_id}
        for ep in sources + sinks:
            if not ep.terminal and ep.tile not in anchors:
                anchors[ep.tile] = old_belts[ep.tile]
        lane_belts = {tile: e for tile, e in old_belts.items() if e.extra.get("lane")}
        interiors, entries = pair_interiors(obstacles)
        tier = reg.belts[belt_name]
        gap = tier.underground_max if allow_underground else 0
        report.update(occupied_cells=len(occupied), underground_max=gap, state_limit_per_search=STATE_LIMIT)
        report["seconds"]["prepare"] = perf_counter() - started
        started = perf_counter()
        before = baseline if baseline is not None else strict_issues(layout, plan, reg)
        report["seconds"]["baseline_validation"] = perf_counter() - started
        report["before"] = issue_details(before, net, layout)
        before_keys = Counter(map(issue_key, before))
    except RoutingFailure as exc:
        report["reason"] = str(exc)
        return layout, report

    ref = (net.source.x, net.source.y) if net.source else sources[0].tile
    ordered_sources = sorted(sources, key=lambda ep: (distance(ep.tile, ref), ep.tile, ep.entity_id))
    orders = [(4, "nearest", None), (8, "farthest", None), (12, "terminal_first", None),
              (16, "reverse", None), (12, "constrained", None)]
    tried_ports: set[Endpoint] = set()
    for margin, order, priority in orders:
        start = perf_counter()
        counters: Counter[str] = Counter()
        attempt: dict[str, Any] = {"margin": margin, "order": order, "seconds": {}}
        report["attempts"].append(attempt)
        try:
            network = Network(occupied, interiors, entries, sources, sinks, anchors, gap, margin, counters)
            active = network.local_lanes(ordered_sources, lane_belts, producers=True)
            targets = network.local_lanes(sinks, lane_belts, producers=False)
            # A prebuilt receiver row head still needs a real feed.
            network.anchors = anchors | {tile: lane_belts[tile] for tile in network.graph if tile in lane_belts}
            if order == "constrained":
                active.sort(key=lambda ep: sum(network.space().free(step(ep.tile, h)) for h in DIRS))
            primary = active[-1] if order == "reverse" else active[0]
            targets = sorted(targets, key=lambda ep: (
                ep != priority if priority else False,
                not ep.terminal if order == "terminal_first" else False,
                distance(primary.tile, ep.tile) * (-1 if order == "farthest" else 1), ep.tile, ep.entity_id))
            network.primary(primary, targets[0])
            for sink in targets[1:]:
                network.split(sink)
            others = [ep for ep in active if ep != primary]
            for src in others:
                network.merge(src, sinks)
            attempt["seconds"]["search"] = perf_counter() - start
            attempt["network_cells"] = len(network.graph)
            attempt["underground_pairs"] = len(network.pairs)
            attempt["splitters"] = len(network.forks)
            start = perf_counter()
            routed, updated = materialize(network, net, belt_name, sinks, sources, fixed, network.anchors,
                                          reg)
            check_materialized(network, routed, sources, sinks, include_handoffs=True)
            candidate = layout.model_copy(update={
                "entities": sorted(fixed + routed, key=lambda e: (e.layer, e.entity_id)),
                "nets": [updated if n.net_id == net_id else n for n in layout.nets],
                "warnings": [w for w in layout.warnings
                             if not (w.get("item") == net.item and w.get("code") == "belt_unreachable")],
            })
            attempt["seconds"]["materialize"] = perf_counter() - start
            start = perf_counter()
            proof = flow_proof(network.graph, sources, sinks, tier.items_per_s / 2)
            attempt["seconds"]["proof"] = perf_counter() - start
            if defer_validation:
                report.update(accepted=True, reason="materialized for transaction validation", proof=proof)
                return candidate, report
            start = perf_counter()
            after = strict_issues(candidate, plan, reg)
            attempt["seconds"]["validation"] = perf_counter() - start
            difference = Counter(map(issue_key, after)) - before_keys
            if difference:
                attempt["new_issues"] = issue_details(
                    [i for i in after if issue_key(i) in difference], updated, candidate)
                raise RoutingFailure(f"candidate adds {sum(difference.values())} strict validation issue(s)")
            attempt["reason"] = "accepted"
            report.update(accepted=True, reason="directed delivery and strict validation passed comparison",
                          proof=proof, after=issue_details(after, updated, candidate),
                          removed_issues=sum((before_keys - Counter(map(issue_key, after))).values()))
            return candidate, report
        except RoutingFailure as exc:
            attempt["reason"] = str(exc)
            if exc.endpoint:
                attempt["endpoint"] = asdict(exc.endpoint)
                attempt["approaches"] = [
                    {"tile": tile, "entity": blocker.entity_id if blocker else None,
                     "kind": blocker.kind if blocker else None,
                     "net": blocker.net_id if blocker else None, "reserved": tile in reserved}
                    for tile in exc.approaches for blocker in (by_tile.get(tile),)]
                if retry_ports and exc.endpoint in sinks and exc.endpoint not in tried_ports and len(tried_ports) < 3:
                    tried_ports.add(exc.endpoint)
                    orders.append((16, "blocked_receiver_first", exc.endpoint))
        finally:
            attempt["counters"] = dict(counters)
            if "search" not in attempt["seconds"]:
                attempt["seconds"]["search"] = perf_counter() - start
    report["reason"] = report["attempts"][-1]["reason"]
    return layout, report


def problem_networks(layout, issues):
    """Group strict findings by the routed net identified by their evidence."""
    by_id = {e.entity_id: e.net_id for e in layout.entities}
    by_tile = {tile: e.net_id for e in layout.entities for tile in entity_tiles(e) if e.net_id}
    nets = {net.net_id: net for net in layout.nets}
    groups = defaultdict(list)
    for issue in issues:
        named = {net_id for net_id, net in nets.items() if
                 f"net {net_id} " in issue.message or f"net {net_id}:" in issue.message
                 or f"net '{net.item}'" in issue.message}
        involved = named or ({by_id.get(eid) for eid in issue.entity_ids}
                             | {by_tile.get(tuple(issue.tile or ()))})
        for net_id in sorted(involved & nets.keys()):
            groups[net_id].append(issue)
    return dict(sorted(groups.items(), key=lambda pair: (-len(pair[1]), pair[0])))


def _plain_belt(occupied, net_id, tile):
    e = occupied.get(tile)
    if e and e.kind == "belt" and e.net_id == net_id and not e.block_id and not e.extra:
        return e
    return None


def straighten_supply_feeds(layout, plan, reg):
    """Move an immediate double bend so a supply terminal can feed both lanes."""
    changes = []
    baseline = Counter(map(issue_key, strict_issues(layout, plan, reg)))
    for net in layout.nets:
        source = net.source
        if net.kind != "belt" or not source or source.direction not in DIRS or net.item not in plan.supplied:
            continue
        occupied = {tile: e for e in layout.entities for tile in entity_tiles(e)}
        origin = (source.x, source.y)
        terminal = occupied.get(origin)
        if terminal is None or terminal.kind != "terminal" or terminal.extra.get("role") != "producer":
            continue

        first = step(origin, source.direction)
        lead = _plain_belt(occupied, net.net_id, first)
        if lead is None or lead.direction in (source.direction, OPP[source.direction]):
            continue
        old_corner = step(first, lead.direction)
        new_corner = step(first, source.direction)
        corner = _plain_belt(occupied, net.net_id, old_corner)
        if corner is None or corner.direction != source.direction or new_corner in occupied:
            continue
        onward = occupied.get(step(old_corner, source.direction))
        if (onward is None or onward.kind != "belt" or onward.net_id != net.net_id
                or onward.direction != lead.direction or onward.extra.get("underground")):
            continue
        # The old approach can leave unused feeds into either bend. Remove
        # them only if the entire upstream chain consists of ordinary belts.
        abandoned = {old_corner}
        feeders = [first, old_corner]
        blocked = False
        for tile in feeders:
            for heading in DIRS:
                upstream = step(tile, OPP[heading])
                e = occupied.get(upstream)
                if upstream in abandoned or upstream in (origin, first) or not e:
                    continue
                if e.kind == "terminal" and e.item == net.item and e.extra.get("role") == "producer":
                    blocked = True
                elif e.kind in ("belt", "splitter") and e.direction == heading:
                    if _plain_belt(occupied, net.net_id, upstream):
                        abandoned.add(upstream)
                        feeders.append(upstream)
                    else:
                        blocked = True
        arm_targets = {
            step((e.x, e.y), heading, reach)
            for e in layout.entities if e.kind == "inserter"
            for heading, reach in ((e.pickup_direction, e.pickup_distance), (e.drop_direction, e.drop_distance))
            if heading in DIRS
        }
        if blocked or abandoned & (arm_targets | {(sink.x, sink.y) for sink in net.sinks}):
            continue
        entities = [e.model_copy() if e.kind == "belt" and e.net_id == net.net_id else e
                    for e in layout.entities if (e.x, e.y) not in abandoned]
        next(e for e in entities if e.entity_id == lead.entity_id).direction = source.direction
        entities.append(corner.model_copy(update={"x": new_corner[0], "y": new_corner[1],
                                                  "direction": lead.direction,
                                                  "entity_id": f"supply:{net.net_id}:{new_corner[0]}:{new_corner[1]}"}))
        candidate_net = net.model_copy(update={"tiles": [list(t) for t in sorted(
            set(map(tuple, net.tiles)) - abandoned | {new_corner})]})
        assign_belt_shapes([e for e in entities if e.net_id == net.net_id or e.kind == "terminal"])
        candidate = layout.model_copy(update={
            "entities": sorted(entities, key=lambda e: (e.layer, e.entity_id)),
            "nets": [candidate_net if n.net_id == net.net_id else n for n in layout.nets],
        })
        after = Counter(map(issue_key, strict_issues(candidate, plan, reg)))
        if after - baseline:
            continue
        layout, baseline = candidate, after
        changes.append({"net": net.net_id, "from": old_corner, "to": new_corner})
    return layout, changes


def repair_networks(layout, plan, reg, belt_name, allow_underground, repower=None):
    """Try individual and competing belt nets against the same committed layout."""
    baseline = strict_issues(layout, plan, reg)
    report = {"accepted": False, "before": len(baseline), "transactions": []}
    attempted = set()
    belt_ids = {net.net_id for net in layout.nets if net.kind == "belt"}
    expanded = 0

    def transaction(order, reserved=(), lifted=()):
        nonlocal expanded
        marker = (order, reserved, lifted)
        if marker in attempted or expanded >= REPAIR_STATE_BUDGET:
            return None, []
        attempted.add(marker)
        trial = {"nets": order, "reserved": reserved, "routes": [], "accepted": False}
        report["transactions"].append(trial)
        candidate = layout
        if lifted:
            trial["lifted_poles"] = lifted
            candidate = layout.model_copy(update={
                "entities": [e for e in layout.entities if e.entity_id not in lifted]})
        for index, net_id in enumerate(order):
            candidate, route = replace_network(
                candidate, plan, reg, net_id, belt_name, allow_underground,
                clearing=order[index + 1:], reserved=reserved if index == 0 else (),
                baseline=baseline, defer_validation=len(order) > 1 or bool(lifted), retry_ports=True)
            trial["routes"].append(route)
            expanded += sum(a["counters"].get("expanded", 0) for a in route.get("attempts", []) if "counters" in a)
            if not route["accepted"]:
                trial["reason"] = route["reason"]
                return None, trial["routes"]
        if lifted:
            candidate = repower(candidate)
        started = perf_counter()
        after = strict_issues(candidate, plan, reg)
        trial["validation_seconds"] = perf_counter() - started
        delta = Counter(map(issue_key, after)) - Counter(map(issue_key, baseline))
        if delta:
            trial.update(reason="transaction introduces strict findings",
                         new_issues=[issue.model_dump() for issue in after if issue_key(issue) in delta])
        elif len(after) < len(baseline):
            trial.update(accepted=True, before=len(baseline), after=len(after))
            return (candidate, after), trial["routes"]
        else:
            trial["reason"] = "strict findings did not decrease"
        return None, trial["routes"]

    while baseline:
        groups = problem_networks(layout, baseline)
        candidate = None
        blocked_approaches = {}
        for net_id in groups:
            if net_id not in belt_ids:
                continue
            candidate, routes = transaction((net_id,))
            if candidate:
                break
            if not routes:
                continue
            approaches = [approach for attempt in routes[0]["attempts"]
                          for approach in attempt.get("approaches", [])]
            blocked_approaches[net_id] = approaches
            if repower:
                poles = tuple(sorted({a["entity"] for a in approaches if a["kind"] == "pole"}))
                if poles:
                    candidate, _ = transaction((net_id,), lifted=poles)
                    if candidate:
                        break
        if candidate is None:
            for net_id, approaches in blocked_approaches.items():
                blockers = Counter(a["net"] for a in approaches if a["net"] in belt_ids - {net_id})
                for blocker, _ in sorted(blockers.items(), key=lambda item: (-item[1], item[0]))[:2]:
                    candidate, _ = transaction((net_id, blocker))
                    if candidate:
                        break
                    reservation = tuple(sorted({tuple(a["tile"]) for a in approaches if a["net"] == blocker}))
                    candidate, _ = transaction((blocker, net_id), reservation)
                    if candidate:
                        break
                if candidate:
                    break
        if candidate is None:
            break
        layout, baseline = candidate
        report["accepted"] = True
        attempted.clear()
    report["after"] = len(baseline)
    report["expanded_states"] = expanded
    report["state_budget_exhausted"] = expanded >= REPAIR_STATE_BUDGET
    groups = problem_networks(layout, baseline)
    report["remaining"] = {net: [issue.model_dump() for issue in issues]
                           for net, issues in groups.items()}
    report["remaining_issues"] = [issue.model_dump() for issue in baseline]
    return layout, report

