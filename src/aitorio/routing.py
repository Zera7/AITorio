"""Routing: belt nets (A*/Steiner forest), fluid pipes + max-flow, power grid (W5-W7)."""
from __future__ import annotations

import heapq
import math
import os
from collections import defaultdict, deque
from dataclasses import dataclass, field

from .config import Config
from .model import Entity, Net, Port, PortRef, Registry, Wire
from .validate import _pipe_allows

DIRS = {0: (0, -1), 4: (1, 0), 8: (0, 1), 12: (-1, 0)}
OPP = {0: 8, 8: 0, 4: 12, 12: 4}


def direction_between(a: tuple[int, int], b: tuple[int, int]) -> int:
    dx, dy = b[0] - a[0], b[1] - a[1]
    if dx == 1:
        return 4
    if dx == -1:
        return 12
    if dy == -1:
        return 0
    if dy == 1:
        return 8
    return 4


def footprint_cells(x, y, w, h):
    for i in range(w):
        for j in range(h):
            yield (x + i, y + j)


# --- belt sprite sheet rows (2.x: 20 directions) ---------------------------
SIDE_OF = {0: "N", 4: "E", 8: "S", 12: "W"}
DIR_OF_SIDE = {v: k for k, v in SIDE_OF.items()}
OPP_SIDE = {"N": "S", "S": "N", "E": "W", "W": "E"}
STRAIGHT_ROW = {4: 0, 12: 1, 0: 2, 8: 3}  # east, west, north, south
TURN_ROW = {
    ("E", "N"): 4, ("N", "E"): 5,
    ("W", "N"): 6, ("N", "W"): 7,
    ("S", "E"): 8, ("E", "S"): 9,
    ("S", "W"): 10, ("W", "S"): 11,
}
START_ROW = {"S": 12, "W": 14, "N": 16, "E": 18}
END_ROW = {"S": 17, "W": 19, "N": 13, "E": 15}
DIR_FROM_DELTA = {(0, -1): 0, (1, 0): 4, (0, 1): 8, (-1, 0): 12}

# Base splitter structure metadata (px at 32px/tile, shift in tiles) for the
# four directions.  Used when the build registry has no splitter prototype
# (e.g. the minimal test dump); the viewer always serves the base splitter PNG.
SPLITTER_SPRITE = {
    0: {"shift": [0.21875, 0.0], "size": [80.0, 35.0]},
    4: {"shift": [0.125, 0.40625], "size": [45.0, 42.0]},
    8: {"shift": [0.125, 0.0], "size": [82.0, 32.0]},
    12: {"shift": [0.1875, 0.375], "size": [45.0, 43.0]},
}


def belt_sprite_row(in_side: str | None, out_side: str, ambiguous: bool = False,
                    outgoing: bool = True) -> int:
    """Select a belt sprite row.

    ``in_side`` is the compass side the item enters from (None if none);
    ``out_side`` is the compass side it leaves through. Rows follow the base
    transport-belt sheet (0=east, 1=west, 2=north, 3=south, 4..11 turns,
    12..19 start/end variants).
    """
    out_dir = DIR_OF_SIDE[out_side]
    if ambiguous:
        return STRAIGHT_ROW[out_dir]
    if in_side is None:
        return START_ROW[out_side] if outgoing else STRAIGHT_ROW[out_dir]
    if not outgoing:
        return END_ROW[out_side]
    if in_side == OPP_SIDE[out_side]:
        return STRAIGHT_ROW[out_dir]
    return TURN_ROW.get((in_side, out_side), STRAIGHT_ROW[out_dir])


def assign_belt_shapes(entities: list[Entity]) -> None:
    """Compute sprite row + shape for every belt from same-net neighbours."""
    by_net: dict[str, dict[tuple[int, int], Entity]] = {}
    for e in entities:
        if e.kind == "belt" and e.net_id:
            by_net.setdefault(e.net_id, {}).setdefault((e.x, e.y), e)
        elif e.kind == "splitter" and e.net_id:
            for c in footprint_cells(e.x, e.y, e.width, e.height):
                by_net.setdefault(e.net_id, {}).setdefault(c, e)
    # A belt that points into a machine/terminal/splitter is not an open end:
    # those cells get a straight body, never a cap.
    nonbelt_targets: set[tuple[int, int]] = set()
    for e in entities:
        if e.kind in ("machine", "terminal", "splitter"):
            nonbelt_targets |= set(footprint_cells(e.x, e.y, e.width, e.height))
    for e in entities:
        if e.kind != "belt" or not e.net_id:
            continue
        nm = by_net.get(e.net_id, {})
        incoming: list[str] = []
        neighbors: list[tuple[int, int]] = []
        incoming_tiles: set[tuple[int, int]] = set()
        for delta, d in DIR_FROM_DELTA.items():
            n = (e.x + delta[0], e.y + delta[1])
            ne = nm.get(n)
            if ne is not None and ne.entity_id != e.entity_id:
                neighbors.append(n)
                if ne.direction == OPP[d]:
                    incoming.append(SIDE_OF[d])
                    incoming_tiles.add(n)
        odx, ody = DIRS[e.direction]
        out_tile = (e.x + odx, e.y + ody)
        out_ne = nm.get(out_tile)
        into_target = out_tile in nonbelt_targets
        outgoing = ((out_ne is not None and out_ne.entity_id != e.entity_id)
                    or into_target)
        extra = set(neighbors) - incoming_tiles - ({out_tile} if outgoing else set())
        ambiguous = len(incoming) > 1 or bool(extra)
        in_side = incoming[0] if len(incoming) == 1 else None
        out_side = SIDE_OF[e.direction]
        if into_target and not ambiguous and (
                in_side is None or in_side == OPP_SIDE[out_side]):
            # Feeding a machine/terminal/splitter is not an open belt end: keep
            # a full straight body and never draw an end/start cap here.
            e.sprite_row = STRAIGHT_ROW[e.direction]
            e.shape = "straight"
            continue
        e.sprite_row = belt_sprite_row(in_side, out_side, ambiguous=ambiguous, outgoing=outgoing)
        if ambiguous:
            e.shape = "junction"
        elif in_side is None and not outgoing:
            e.shape = "isolated"
        elif in_side is None:
            e.shape = "start"
        elif not outgoing:
            e.shape = "end"
        elif in_side == OPP_SIDE[out_side]:
            e.shape = "straight"
        else:
            e.shape = "curve"


@dataclass
class Terminal:
    item: str
    x: int
    y: int
    role: str  # producer | consumer
    kind: str = "item"  # item | fluid
    policy: str = ""
    materialize: bool = True
    name: str = "terminal"
    entity_id: str = ""
    logical_terminal: str = ""
    belt_name: str = ""


@dataclass
class RouteResult:
    tiles: dict[tuple[int, int], int]  # tile -> direction (belt only)
    tile_set: set[tuple[int, int]]
    deficit: float = 0.0
    crossings: set[tuple[int, int]] = field(default_factory=set)
    # tile -> (role, pair_id, distance in intermediate tiles)
    underground: dict[tuple[int, int], tuple[str, str, int]] = field(default_factory=dict)
    removed: set[tuple[int, int]] = field(default_factory=set)
    overflow: int = 0


class RoutingError(Exception):
    pass


class Router:
    def __init__(self, hard: set[tuple[int, int]], soft: set[tuple[int, int]],
                 bounds: tuple[int, int, int, int], belt_items_per_s: float, belt_name: str,
                 underground_max: int = 4, require_front: bool = True,
                 side_penalty: float = 200.0, blocked_penalty: float = 2000.0,
                 allow_side: bool = True, avoid_endpoint_interiors: bool = False,
                 avoid_exit_branches: bool = False, allow_underground: bool = True):
        self.hard = hard        # machines, inserters, poles, splitter cells, port stubs, terminals
        self.soft = soft        # foreign belts/pipes: may be crossed *under* by a belt tunnel
        self.occupied = hard    # backward-compat alias
        self.minx, self.miny, self.maxx, self.maxy = bounds
        self.belt_cap = max(belt_items_per_s, 1e-9)
        self.belt_name = belt_name
        self.underground_max = max(1, int(underground_max))
        # Global across all item nets of one build: a pair endpoint may only be
        # used once, and two tunnels may not share an interior tile.
        self.used_ep: set[tuple[int, int]] = set()
        self.used_ep_dir: dict[tuple[int, int], int] = {}
        self.tunnel_owner: set[tuple[int, int]] = set()
        self.no_attach: set[tuple[int, int]] = set()
        # Apron tiles must stay usable as tunnel exits / surface tiles for their
        # own net, so no tunnel may pass *under* them.
        self.keep_surface: set[tuple[int, int]] = set()
        # Tunnel exit cells can only be entered by the tunnel itself; a normal
        # surface move onto one would loop back into an output belt.
        self.no_enter: set[tuple[int, int]] = set()
        # Underground entry quality (front = full lane throughput).
        self.require_front = require_front
        self.side_penalty = max(0.0, side_penalty)
        self.blocked_penalty = max(0.0, blocked_penalty)
        self.allow_side = allow_side
        self.allow_underground = allow_underground
        # When on, an underground interior may never be placed on a tile that is
        # already a pair endpoint (input/output structure) of any net: two
        # tunnels then share a tile and one "cuts" the other.
        self.avoid_endpoint_interiors = avoid_endpoint_interiors
        # A tunnel exit cell has a fixed (tunnel) direction and cannot host a
        # branch/splitter.  Never seed a new branch from such a cell.
        self.avoid_exit_branches = avoid_exit_branches

    def _in_bounds(self, t):
        return self.minx <= t[0] <= self.maxx and self.miny <= t[1] <= self.maxy

    def entry_penalty(self, adir: int, md: int) -> float | None:
        """Cost of entering a tunnel in direction ``md`` when flow arrived via
        ``adir``.  ``None`` means the entry is disallowed (side entry off)."""
        if not self.require_front or adir == -1:
            return 0.0
        if adir == md:
            return 0.0
        if adir == OPP.get(md, md):
            return self.blocked_penalty
        if not self.allow_side:
            return None
        return self.side_penalty

    def _usable_surface(self, t, blocker) -> bool:
        # A surface belt may sit above another tunnel's interior: only the
        # hard/foreign/reserved classes block a surface tile.
        return (self._in_bounds(t) and t not in self.hard and t not in blocker
                and t not in self.soft)

    def route_item_net(self, sources: list[tuple[int, int, int]], sinks: list[tuple[int, int, int]],
                       extra_blockers: set[tuple[int, int]] | None = None,
                       through_sinks: frozenset[tuple[int, int]] = frozenset(),
                       through_sources: frozenset[tuple[int, int]] = frozenset(),
                       surface_goals: dict[tuple[int, int], int] | None = None) -> RouteResult:
        """Connect producer/consumer stubs with a directed, threaded belt bus.

        The search runs over the state space ``(tile, dir, run)`` where ``dir``/
        ``run`` describe an active tunnel through foreign belts/pipes.  Inside a
        tunnel the belt must go straight for at most ``underground_max`` tiles;
        entry/exit are ordinary surface tiles and become one atomic pair.  The
        interior carries no belt entity.  A multi-source Dijkstra from every
        source apron reaches each sink apron once; the union of the shortest
        paths is the bus.  Remaining producers/components are stitched with the
        same state space (a multi-root search only reaches each sink from the
        nearest root).  Junctions become splitters later (or side-loads).
        """
        blocker = extra_blockers or set()
        if not sources or not sinks:
            return RouteResult({}, set())

        def apron(x, y, d, role):
            dx, dy = DIRS[d]
            return (x + dx, y + dy) if role == "source" else (x - dx, y - dy)

        src_aprons = sorted({
            (x, y) if (x, y) in through_sources else apron(x, y, d, "source")
            for x, y, d in sources})
        sink_aprons = sorted({
            (x, y) if (x, y) in through_sinks else apron(x, y, d, "sink")
            for x, y, d in sinks})
        sink_directions = {apron(x, y, d, "sink"): d for x, y, d in sinks
                           if (x, y) not in through_sinks}
        want_dir = sink_directions | (surface_goals or {})
        roots = [a for a in src_aprons if self._usable_surface(a, blocker)]
        goals = [a for a in sink_aprons if self._usable_surface(a, blocker)]
        blocked = [a for a in (src_aprons + sink_aprons)
                   if a not in roots and a not in goals]
        unreachable_targets: list[tuple[int, int]] = list(dict.fromkeys(blocked))

        res = RouteResult({}, set())
        if not roots or not goals:
            if goals:
                unreachable_targets.extend(goals)
            if src_aprons and not roots:
                unreachable_targets.extend(src_aprons)
            res.unreachable = len(unreachable_targets)  # type: ignore[attr-defined]
            res.unreachable_targets = unreachable_targets  # type: ignore[attr-defined]
            res.crossings = set()
            return res

        # Deterministic budgets: no wall clock, only expansions/queue size.
        area = (self.maxx - self.minx + 1) * (self.maxy - self.miny + 1)
        base_expansions = max(120000, area * 80)
        max_queue = max(80000, area * 40)
        TUNNEL_STEP = 2.0
        INF = float("inf")
        DIR_ORDER = (0, 4, 8, 12)

        def state_search(seed_tiles: set[tuple[int, int]], targets: set[tuple[int, int]],
                         collect_all: bool, max_expansions: int):
            """Multi-source state-space Dijkstra from ``seed_tiles``.

            Returns ``(goal_state, dist, parent)``.  A target is accepted only in
            a surface state (``run == 0``); tunnel interiors may never be goals.
            """
            State = tuple[tuple[int, int], int, int, int, int]
            dist: dict[State, float] = {}
            parent: dict[State, tuple[State, int]] = {}
            pq: list[tuple[float, float, int, State]] = []
            counter = 0
            for t in sorted(seed_tiles):
                if ((through_sinks or through_sources or self.avoid_exit_branches)
                        and t in self.no_attach and len(seed_tiles) > 1):
                    continue
                st = (t, -1, 0, 0, tile_adir.get(t, -1))
                if st not in dist:
                    dist[st] = 0.0
                    heapq.heappush(pq, (0.0, 0.0, counter, st))
                    counter += 1
            goal_state: dict[tuple[int, int], State] = {}
            expansions = 0
            while pq and expansions < max_expansions and len(pq) < max_queue:
                _f, g, _c, st = heapq.heappop(pq)
                expansions += 1
                if g > dist.get(st, INF) + 1e-12:
                    continue
                tile, cdir, run, just_exited, adir = st
                # A lane apron must be reached as a *surface* tile (or as a
                # tunnel exit only when the exit direction already equals the
                # lane direction); otherwise the apron belt would point away
                # from its lane and the feeder is lost.
                exit_ok = True
                if just_exited and (tile in through_sinks or tile in through_sources):
                    exit_ok = False
                elif just_exited and tile in want_dir and adir != want_dir[tile]:
                    exit_ok = False
                if (run == 0 and tile in targets and tile not in goal_state and exit_ok):
                    # Compact lane anchors must be reached along a surface tile,
                    # never straight out of an underground exit: the exit belt
                    # direction is fixed by the tunnel and would fight the lane.
                    goal_state[tile] = st
                    if not collect_all or len(goal_state) == len(targets):
                        break
                for md in DIR_ORDER:
                    dx, dy = DIRS[md]
                    if (self.avoid_exit_branches and run == 0
                            and tile in self.no_attach
                            and md != self.used_ep_dir.get(tile, -1)):
                        # A tunnel endpoint may only continue along the tunnel
                        # axis; turning out of it would branch on a fixed cell.
                        continue
                    if (self.avoid_exit_branches and run == 0 and adir != -1
                            and md == OPP[adir]):
                        # A belt cannot run straight back into the belt that fed
                        # it.  Forbidding the immediate U-turn also closes the
                        # "exit a tunnel then step back onto the exit" loophole
                        # that let an apron goal be reached after a tunnel exit.
                        continue
                    n = (tile[0] + dx, tile[1] + dy)
                    if not self._in_bounds(n) or n in self.hard:
                        continue
                    surfaceable = n not in self.soft and n not in blocker
                    # Underground runs go under foreign belts/pipes and under
                    # empty tiles reserved for a not-yet-routed apron lane (the
                    # later net still gets its surface there).  General empty
                    # ground is not tunnelled: it would fragment the corridor.
                    tunnelable = ((n in self.soft or n in blocker) and n not in tree
                                  and n not in sink_directions
                                  and n not in self.tunnel_owner
                                  and n not in self.keep_surface
                                  and not (self.avoid_endpoint_interiors
                                           and n in self.used_ep))
                    options: list[tuple[int, int, int, int, float]] = []
                    if run == 0:
                        if just_exited:
                            # An underground output belt faces the tunnel
                            # direction; the model forbids turning in that first
                            # surface tile, so the next move must continue
                            # straight (or stop at a target).  This is what keeps
                            # an exit from dumping into a perpendicular foreign
                            # belt (F01/F03).
                            if md == adir and surfaceable:
                                options.append((-1, 0, 0, md, 1.0))
                            for ndir, nrun, ncd, nadir, step in options:
                                ns = (n, ndir, nrun, ncd, nadir)
                                nc = g + step
                                if nc < dist.get(ns, INF) - 1e-12:
                                    dist[ns] = nc
                                    parent[ns] = (st, md)
                                    counter += 1
                                    heapq.heappush(pq, (nc, nc, counter, ns))
                            continue
                        if surfaceable and n not in self.no_enter:
                            options.append((-1, 0, 0, md, 1.0))
                        behind = (tile[0] - dx, tile[1] - dy)
                        if (self.allow_underground and tunnelable and not just_exited
                                # A sink apron must point into its input stub.
                                and tile not in sink_directions
                                and tile not in self.used_ep
                                and tile not in self.tunnel_owner
                                # Do not start a tunnel right in front of a
                                # pair endpoint that faces the other way.
                                and self.used_ep_dir.get(behind, md) == md):
                            # Main-pass entries are post-processed
                            # (enforce_front_entries); the search itself stays
                            # cost-neutral so threading cannot starve a net.
                            options.append((md, 1, 0, -1, TUNNEL_STEP))
                    else:
                        if md == cdir and run < self.underground_max and tunnelable:
                            options.append((cdir, run + 1, 0, -1, TUNNEL_STEP))
                        if md == cdir and surfaceable and n not in self.tunnel_owner:
                            # Exiting onto another tunnel's interior would stack
                            # an underground output over it.
                            options.append((-1, 0, 1, md, 1.0))
                    for ndir, nrun, ncd, nadir, step in options:
                        ns = (n, ndir, nrun, ncd, nadir)
                        nc = g + step
                        if nc < dist.get(ns, INF) - 1e-12:
                            dist[ns] = nc
                            parent[ns] = (st, md)
                            counter += 1
                            heapq.heappush(pq, (nc, nc, counter, ns))
            return goal_state, dist, parent

        def reconstruct(parent, state):
            """Return (path, moves, runs).

            ``runs`` is derived from the run counter in every state, not from
            tile membership: an interior may be an empty tile, a foreign belt or
            a reserved apron lane.  Each run is
            ``(entry_idx, exit_idx, entry, exit, dir, interior_count)``.
            """
            edges = []
            cur = state
            while cur in parent:
                prev, md = parent[cur]
                edges.append((prev, md, cur))
                cur = prev
            edges.reverse()
            chain = [cur] + [e[2] for e in edges]
            path = [s[0] for s in chain]
            moves = [e[1] for e in edges]
            runs = []
            i = 0
            n = len(path)
            while i < n - 1:
                if chain[i + 1][2] > 0:
                    md = chain[i + 1][1]
                    j = i + 1
                    while j + 1 < n and chain[j + 1][2] > 0:
                        if chain[j + 1][1] != md:
                            return None, None, None
                        j += 1
                    if j + 1 >= n:
                        return None, None, None
                    runs.append((i, j + 1, path[i], path[j + 1], md, j - i))
                    i = j + 1
                else:
                    i += 1
            return path, moves, runs

        tree: set[tuple[int, int]] = {roots[0]}
        # Arrival direction per surface tile (direction of travel entering it).
        tile_adir: dict[tuple[int, int], int] = {
            ((x, y) if (x, y) in through_sources else apron(x, y, d, "source")): d
            for x, y, d in sources}
        dirs: dict[tuple[int, int], int] = {}
        pairs: dict[tuple[int, int], tuple[str, str, int]] = {}
        removed: set[tuple[int, int]] = set()
        links: list[tuple[tuple[int, int], tuple[int, int], int]] = []
        committed: dict[tuple[tuple[int, int], tuple[int, int]], str] = {}
        pair_adj: dict[str, tuple[tuple[int, int], tuple[int, int]]] = {}

        def apply_path(path, moves, runs) -> bool:
            if runs is None:
                return False
            local_eps: set[tuple[int, int]] = set()
            for _i, _j, entry, exit_, _md, pair_dist in runs:
                if pair_dist < 1 or pair_dist > self.underground_max or entry == exit_:
                    return False
                if entry in local_eps or exit_ in local_eps:
                    return False
                if (entry, exit_) not in committed:
                    if entry in self.used_ep or exit_ in self.used_ep:
                        return False
                    if entry in self.tunnel_owner or exit_ in self.tunnel_owner:
                        return False
                local_eps.add(entry)
                local_eps.add(exit_)
            interior: set[int] = set()
            for _i, _j, _entry, _exit, _md, _pd in runs:
                interior.update(range(_i + 1, _j))
            for idx, t in enumerate(path):
                if idx not in interior:
                    tree.add(t)
            for k, md in enumerate(moves):
                tile_adir[path[k + 1]] = md
            for i, j, entry, exit_, md, pair_dist in runs:
                if (entry, exit_) in committed:
                    continue
                pid = f"ug:{entry[0]}:{entry[1]}:{exit_[0]}:{exit_[1]}"
                committed[(entry, exit_)] = pid
                pair_adj[pid] = (entry, exit_)
                pairs[entry] = ("input", pid, pair_dist)
                pairs[exit_] = ("output", pid, pair_dist)
                links.append((entry, exit_, md))
                self.used_ep.add(entry)
                self.used_ep.add(exit_)
                self.used_ep_dir[entry] = md
                self.used_ep_dir[exit_] = md
                self.no_attach.add(exit_)
                if self.avoid_exit_branches:
                    # Neither tunnel endpoint can host a branch: the entry keeps
                    # the tunnel direction and the exit is fixed by it.  An exit
                    # is also not enterable by a normal surface move.
                    self.no_attach.add(entry)
                    self.no_enter.add(exit_)
                for k in range(i + 1, j):
                    self.tunnel_owner.add(path[k])
                    removed.add(path[k])
            return True

        # Connect aprons one at a time to the growing tree, always taking the
        # nearest apron (Prim-style Steiner growth).  This keeps the net a single
        # connected component regardless of how many producers it has, and each
        # search stops as soon as *any* pending apron is reached.
        pending = set(roots) | set(goals)
        while pending:
            goal_state, _d, par = state_search(tree, pending, collect_all=False,
                                               max_expansions=base_expansions)
            if not goal_state:
                unreachable_targets.extend(sorted(pending))
                break
            gt = next(iter(goal_state))
            path, moves, runs = reconstruct(par, goal_state[gt])
            if not apply_path(path, moves, runs):
                unreachable_targets.append(gt)
                pending.discard(gt)
                continue
            pending -= tree

        # --- orientation: distances from sources and to sinks over surface + pairs
        from collections import deque

        adj: dict[tuple[int, int], list[tuple[int, int]]] = {t: [] for t in tree}
        links_out: dict[tuple[int, int], list[tuple[int, int]]] = {}
        links_in: dict[tuple[int, int], list[tuple[int, int]]] = {}
        for t in tree:
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                n = (t[0] + dx, t[1] + dy)
                if n in tree:
                    adj[t].append(n)
        for entry, exit_, _md in links:
            links_out.setdefault(entry, []).append(exit_)
            links_in.setdefault(exit_, []).append(entry)

        def bfs(seeds, reverse: bool) -> dict[tuple[int, int], int]:
            dist_map: dict[tuple[int, int], int] = {}
            dq: deque[tuple[int, int]] = deque()
            for s in sorted(seeds):
                if s in tree and s not in dist_map:
                    dist_map[s] = 0
                    dq.append(s)
            while dq:
                t = dq.popleft()
                nd = dist_map[t] + 1
                nbs = adj.get(t, []) + (links_in.get(t, []) if reverse
                                        else links_out.get(t, []))
                for nb in nbs:
                    if nb not in dist_map:
                        dist_map[nb] = nd
                        dq.append(nb)
            return dist_map

        dsrc = bfs(set(src_aprons) & tree, reverse=False)
        dsink = bfs(set(sink_aprons) & tree, reverse=True)
        for t in sorted(tree):
            children = [nb for nb in adj.get(t, [])
                        if dsrc.get(nb, -1) == dsrc.get(t, -1) + 1]
            children += [nb for nb in links_out.get(t, [])
                         if dsrc.get(nb, -1) == dsrc.get(t, -1) + 1]
            if children:
                children.sort(key=lambda nb: (dsink.get(nb, 10 ** 9), nb))
                dirs[t] = direction_between(t, children[0])
        # A sink apron must feed its own stub.  A tunnel entry keeps its tunnel
        # direction instead (a perpendicular side-load still reaches the stub).
        tunnel_entries = {entry for entry, _exit, _md in links}
        for x, y, d in sinks:
            a = (x, y) if (x, y) in through_sinks else apron(x, y, d, "sink")
            if a in tree and a not in tunnel_entries and (x, y) not in through_sinks:
                dirs[a] = d
        # Force the tunnel direction on both endpoints: the validator requires
        # input.direction == output.direction and input->output collinear.
        for entry, exit_, md in links:
            dirs[entry] = md
            dirs[exit_] = md

        # A compact port tile *is* an ordinary lane belt: its direction must
        # follow the lane (orientation above), never point outward into the
        # gap.  Forcing the inserter direction here would turn every output
        # port into a dead end (S/N into empty ground) and every input port
        # away from its own bus.
        def arrival_dir(t: tuple[int, int]) -> int | None:
            for md, (dx, dy) in DIRS.items():
                nb = (t[0] - dx, t[1] - dy)
                if nb in tree and dirs.get(nb) == md:
                    return md
            return None

        tiles = set(tree)
        for x, y, d in sources:
            tiles.add((x, y))
            if (x, y) not in through_sources:
                dirs[(x, y)] = d
        for x, y, d in sinks:
            tiles.add((x, y))
            if (x, y) not in through_sinks:
                dirs[(x, y)] = d
            elif (x, y) not in dirs:
                # A compact input port is the last belt of its lane; point it
                # along the arriving lane so it is not a perpendicular turn.
                ad = arrival_dir((x, y))
                if ad is not None:
                    dirs[(x, y)] = ad

        if unreachable_targets:
            res.unreachable = len(unreachable_targets)  # type: ignore[attr-defined]
            res.unreachable_targets = unreachable_targets  # type: ignore[attr-defined]
        res.tiles = dirs
        res.tile_set = tiles
        res.crossings = set(removed)
        res.underground = pairs
        res.removed = removed
        res.overflow = 0
        res.overflow_tiles = []  # type: ignore[attr-defined]
        return res


def enforce_front_entries(entities: list[Entity],
                          protect_splitter_outputs: bool = False) -> None:
    """Point the belt upstream of every tunnel input along the tunnel.

    The main-pass orientation is an undirected arborescence; it may leave the
    tile behind an entry pointing backwards (a blocked entry) or sideways (half
    throughput).  Rotating that single belt to the tunnel direction makes the
    entry a front feed without changing connectivity.
    """
    belt_map: dict[tuple[int, int], Entity] = {
        (e.x, e.y): e for e in entities if e.kind == "belt"}
    endpoints = {(e.x, e.y) for e in entities
                 if e.kind == "belt" and e.extra.get("pair_id")}
    # A belt that is the *output cell* of a splitter is part of the junction
    # box: rotating it toward the tunnel would make the splitter drop one of its
    # outputs into a perpendicular belt.  Such an entry stays a side-load (half
    # throughput) instead of a broken front feed.
    splitter_outputs: set[tuple[int, int]] = set()
    if protect_splitter_outputs:
        for sp in entities:
            if sp.kind != "splitter":
                continue
            sdx, sdy = DIRS.get(int(sp.direction), (1, 0))
            for c in footprint_cells(sp.x, sp.y, sp.width, sp.height):
                splitter_outputs.add((c[0] + sdx, c[1] + sdy))
    for e in sorted(belt_map.values(), key=lambda z: z.entity_id):
        if e.extra.get("underground") != "input":
            continue
        d = int(e.direction)
        dx, dy = DIRS.get(d, (1, 0))
        u = (e.x - dx, e.y - dy)
        up = belt_map.get(u)
        if up is None or up.net_id != e.net_id or u in endpoints:
            continue
        if u in splitter_outputs:
            continue
        if int(up.direction) != d:
            up.direction = d


def annotate_underground_entries(entities: list[Entity], straight_outputs: bool = False) -> None:
    """Tag each underground pair endpoint with front/side/blocked/unfed state.

    Front means the feeding belt moves in the tunnel direction (full two-lane
    throughput).  Side means a perpendicular side-load (half throughput).
    Blocked means the feeding belt faces backwards.  Unfed means no belt feeds
    the entry at all.  A machine/inserter/terminal or a producer stub directly
    feeding the tunnel counts as front (no penalty).

    With ``straight_outputs`` an *output* is always a straight exit: it is
    ``front`` when a belt/entity continues in front of it and ``unfed``
    otherwise.  Side merges belong to the next tile, so an output is never
    tagged ``side``/``blocked`` (the renderer must not draw ``out_side``).
    """
    belt_map: dict[tuple[int, int], Entity] = {}
    ent_map: dict[tuple[int, int], Entity] = {}
    for e in entities:
        ent_map[(e.x, e.y)] = e
        if e.kind == "belt":
            belt_map[(e.x, e.y)] = e
    pairs: dict[str, dict[str, Entity]] = defaultdict(dict)
    for e in entities:
        if e.kind == "belt" and e.extra.get("pair_id"):
            role = str(e.extra.get("underground") or "")
            if role in ("input", "output"):
                pairs[str(e.extra["pair_id"])][role] = e
    for _pid, roles in sorted(pairs.items()):
        inp, outp = roles.get("input"), roles.get("output")
        if inp is None or outp is None:
            continue
        d = int(inp.direction)
        dx, dy = DIRS.get(d, (1, 0))

        def state_at(tile, feeding: bool, inp=inp, d=d, dx=dx, dy=dy) -> str:   # noqa: B023
            if feeding:
                # Every same-net belt adjacent to the tile that points *into*
                # it is a feed.  Front if one of them is directly behind.
                arrivals: set[int] = set()
                any_same_net = False
                for md2, (ex, ey) in DIRS.items():
                    n = (tile[0] - ex, tile[1] - ey)
                    belt = belt_map.get(n)
                    if belt is None or belt.net_id != inp.net_id:
                        continue
                    any_same_net = True
                    if str((belt.extra or {}).get("role") or "") == "output_stub":
                        return "front"
                    if int(belt.direction) == md2:
                        arrivals.add(md2)
                if arrivals:
                    return "front" if d in arrivals else "side"
                behind = ent_map.get((tile[0] - dx, tile[1] - dy))
                if behind is not None:
                    if behind.kind in ("machine", "inserter", "terminal"):
                        return "front"
                    if behind.kind == "belt" and behind.net_id == inp.net_id \
                            and int(behind.direction) == OPP.get(d, d):
                        return "blocked"
                # A neighbouring same-net belt that does not feed straight in is
                # a side-load, not an unconnected entry.
                return "side" if any_same_net else "unfed"
            belt = belt_map.get(tile)
            ent = ent_map.get(tile)
            if belt is not None and belt.net_id == inp.net_id:
                role = str((belt.extra or {}).get("role") or "")
                if role == "input_stub":
                    return "front"
                if int(belt.direction) == d:
                    return "front"
                if int(belt.direction) == OPP.get(d, d):
                    return "blocked"
                return "side"
            if ent is not None and ent.kind in ("machine", "inserter", "terminal"):
                return "front"
            return "unfed"

        inp.extra["entry_state"] = state_at((inp.x, inp.y), feeding=True)
        if straight_outputs:
            # An output structure is always a straight exit.  It is fed when a
            # same-net belt or an entity continues directly in front of it; a
            # perpendicular next belt is a merge of that tile, not an exit side.
            front = (outp.x + dx, outp.y + dy)
            ahead_belt = belt_map.get(front)
            ahead_ent = ent_map.get(front)
            if (ahead_belt is not None and ahead_belt.net_id == inp.net_id) or (
                    ahead_ent is not None and ahead_ent.kind in
                    ("machine", "inserter", "terminal")):
                outp.extra["exit_state"] = "front"
            else:
                outp.extra["exit_state"] = "unfed"
        else:
            outp.extra["exit_state"] = state_at((outp.x + dx, outp.y + dy), feeding=False)


def build_belt_occupancy(entities: list[Entity]) -> tuple[set[tuple[int, int]], dict[tuple[int, int], Entity]]:
    occ: set[tuple[int, int]] = set()
    stub_map: dict[tuple[int, int], Entity] = {}
    for e in entities:
        if e.kind in ("machine", "inserter", "pole", "splitter"):
            for c in footprint_cells(e.x, e.y, e.width, e.height):
                occ.add(c)
        elif e.kind in ("belt", "pipe"):
            occ.add((e.x, e.y))
            if e.kind == "belt":
                stub_map[(e.x, e.y)] = e
    return occ, stub_map


@dataclass
class _Lane:
    lane_id: str
    item: str
    role: str  # input | output
    y: int
    lo: int
    hi: int
    direction: int  # 4 = E (lo -> hi), 12 = W (hi -> lo)
    ports: list[Port]
    # Free tile just outside the feeding/ejecting end of the lane.  The trunk
    # attaches here, so the lane is always fed (or drained) *from an end*.
    approach: tuple[int, int] | None = None
    # ``h``: lo..hi are x coordinates on row ``y``.  ``v``: lo..hi are y
    # coordinates on column ``y`` (the fixed coordinate).
    axis: str = "h"

    @property
    def anchor(self) -> tuple[int, int]:
        # The end the trunk connects to: the outlet of an output lane (flow
        # leaves there) and the inlet of an input lane (flow enters there).
        increasing = self.direction in (4, 8)
        if self.axis == "v":
            coord = (self.hi if increasing else self.lo) if self.role == "output" else (
                self.lo if increasing else self.hi)
            return (self.y, coord)
        coord = (self.hi if increasing else self.lo) if self.role == "output" else (
            self.lo if increasing else self.hi)
        return (coord, self.y)

    @property
    def anchor_port(self) -> Port | None:
        ax, ay = self.anchor
        for p in self.ports:
            if (p.y == ay if self.axis == "v" else p.x == ax):
                return p
        return None


def _median(values: list[int]) -> float:
    if not values:
        return 0.0
    vals = sorted(values)
    n = len(vals)
    return float(vals[n // 2]) if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2.0


def _lane_clusters(ports: list[Port], max_gap: int = 4) -> list[list[Port]]:
    """Split collinear ports into contiguous clusters (gap > max_gap)."""
    by_x = sorted({p.x: p for p in ports}.values(), key=lambda p: p.x)
    clusters: list[list[Port]] = []
    for p in by_x:
        if clusters and p.x - clusters[-1][-1].x <= max_gap:
            clusters[-1].append(p)
        else:
            clusters.append([p])
    return clusters


def _route_item_nets_compact(entities: list[Entity], blocks, plan, reg: Registry, cfg: Config,
                             terminals: list[Terminal]
                             ) -> tuple[list[Entity], list[Net], list[dict]]:
    """Lane-aware routing for compact ports (docs/03 IT-09/IT-10/IT-18).

    Every N/S compact port row is turned into a fixed straight E/W lane before
    the trunk router runs, so a port is never a branch tip: the lane passes
    through it and the *end* of the lane is the only tree anchor.  Trunks are
    routed between those anchors/terminals with the normal Steiner router, with
    lane tiles reserved (foreign nets may only tunnel under them).
    """
    terminals = [t for t in terminals if t.materialize]
    belt_name = cfg.tiers.belt_max or "transport-belt"
    belt_cap = reg.belts[belt_name].items_per_s
    new_entities: list[Entity] = []
    nets: list[Net] = []
    warnings: list[dict] = []

    # --- static occupancy (machines/inserters/terminals/pipe stubs) ---------
    hard: set[tuple[int, int]] = set()
    soft: set[tuple[int, int]] = set()
    for e in entities:
        kind = e.kind
        if kind in ("machine", "inserter", "pole", "splitter", "pump"):
            for c in footprint_cells(e.x, e.y, e.width, e.height):
                hard.add(c)
        elif kind == "terminal":
            hard.add((e.x, e.y))
        elif kind == "pipe":
            soft.add((e.x, e.y))
        elif kind == "belt":
            role = str((e.extra or {}).get("role") or "")
            if role.endswith("_stub") or e.extra.get("lane"):
                hard.add((e.x, e.y))
            else:
                soft.add((e.x, e.y))
    term_tiles = {(t.x, t.y) for t in terminals}
    hard |= term_tiles
    # Fixed stub belts (single-machine / fluid templates) are hard tiles.  They
    # still belong to their item's net: the validator matches a feeder by
    # ``net_id``, so remember them and stamp the net after its trunk is routed.
    stub_by_tile = {(e.x, e.y): e for e in entities
                    if e.kind == "belt" and str((e.extra or {}).get("role") or "").endswith("_stub")}
    side_normal = {"N": (0, -1), "S": (0, 1), "E": (1, 0), "W": (-1, 0)}
    for b in blocks:
        for p in b.ports:
            if p.kind == "fluid":
                dx, dy = side_normal.get(p.side, (0, 1))
                hard.add((p.x + dx, p.y + dy))

    xs = [e.x for e in entities] + [e.x + e.width for e in entities] + [t.x for t in terminals]
    ys = [e.y for e in entities] + [e.y + e.height for e in entities] + [t.y for t in terminals]
    m = cfg.place.margin
    bounds = (min(xs) - m, min(ys) - m, max(xs) + m, max(ys) + m)
    ug_max = reg.belts[belt_name].underground_max if belt_name in reg.belts else 4
    router = Router(hard, soft, bounds, belt_cap, belt_name, underground_max=ug_max,
                    require_front=cfg.route.require_underground_front,
                    side_penalty=cfg.route.underground_side_penalty,
                    blocked_penalty=cfg.route.underground_blocked_penalty,
                    allow_side=cfg.route.allow_side_entry,
                    avoid_endpoint_interiors=True,
                    avoid_exit_branches=True,
                    allow_underground=cfg.route.allow_underground)

    # --- collect compact item ports ----------------------------------------
    prod_ports: dict[str, list[tuple[int, int, int]]] = defaultdict(list)
    cons_ports: dict[str, list[tuple[int, int, int]]] = defaultdict(list)
    port_ref: dict[tuple[int, int], PortRef] = {}
    block_of: dict[tuple[int, int], str] = {}
    item_rates_prod: dict[str, float] = defaultdict(float)
    item_rates_cons: dict[str, float] = defaultdict(float)
    blocks_by_item_role: dict[tuple[str, str], list[Port]] = defaultdict(list)
    multi_port_tiles: set[tuple[int, int]] = set()
    for b in blocks:
        is_multi = str(b.template).startswith("parallel|multi|")
        for p in b.ports:
            if p.kind != "item":
                continue
            ref = PortRef(block_id=b.block_id, port_id=p.port_id,
                          x=p.x, y=p.y, direction=p.direction)
            port_ref[(p.x, p.y)] = ref
            block_of[(p.x, p.y)] = b.block_id
            blocks_by_item_role[(p.item, p.role)].append(p)
            if is_multi:
                multi_port_tiles.add((p.x, p.y))
            if p.role == "output":
                prod_ports[p.item].append((p.x, p.y, p.direction))
                item_rates_prod[p.item] += p.flow
            else:
                cons_ports[p.item].append((p.x, p.y, p.direction))
                item_rates_cons[p.item] += p.flow
    for t in terminals:
        if t.kind != "item":
            continue
        ref = PortRef(block_id=t.entity_id, port_id=t.entity_id, x=t.x, y=t.y, direction=4)
        port_ref.setdefault((t.x, t.y), ref)
        if t.role == "producer":
            prod_ports[t.item].append((t.x, t.y, 4))
        else:
            cons_ports[t.item].append((t.x, t.y, 4))
    all_items = sorted(set(prod_ports) | set(cons_ports))

    # --- assign lanes -------------------------------------------------------
    lanes: list[_Lane] = []
    lane_entity: dict[tuple[int, int], Entity] = {}
    lane_of_tile: dict[tuple[int, int], _Lane] = {}
    fallback_ports: dict[str, list[Port]] = defaultdict(list)
    # Tiles reserved as the single free approach of some lane.  No other lane
    # may cover them and no foreign trunk may surface on them.
    fixed_approach: dict[str, dict[tuple[int, int], int]] = defaultdict(dict)
    for (item, role), ports in blocks_by_item_role.items():
        for stub_port in ports:
            if (stub_port.x, stub_port.y) not in stub_by_tile:
                continue
            dx, dy = DIRS[stub_port.direction]
            step = 1 if role == "output" else -1
            fixed_approach[item][stub_port.x + step * dx, stub_port.y + step * dy] = stub_port.direction
    for term in terminals:
        if term.kind == "item" and term.role == "producer":
            fixed_approach[term.item][term.x + 1, term.y] = 4
    approach_reserved = {tile for approaches in fixed_approach.values() for tile in approaches}
    all_port_tiles = set(port_ref) | {(t.x, t.y) for t in terminals if t.kind == "item"}

    def _in_bounds(t: tuple[int, int]) -> bool:
        return bounds[0] <= t[0] <= bounds[2] and bounds[1] <= t[1] <= bounds[3]

    def _approach(role: str, lo: int, hi: int, fixed: int, direction: int,
                  axis: str = "h") -> tuple[int, int]:
        """Free tile just past the lane end that feeds/ejects the lane."""
        increasing = direction in (4, 8)
        coord = (hi if increasing else lo) if role == "output" else (
            lo if increasing else hi)
        dx, dy = DIRS[direction]
        anchor = (fixed, coord) if axis == "v" else (coord, fixed)
        if role == "output":
            return anchor[0] + dx, anchor[1] + dy
        return anchor[0] - dx, anchor[1] - dy

    # A consumer terminal is a one-tile dead end: its only apron is the tile
    # straight in front of it, and the first routed net to touch that column
    # (e.g. a copper-cable trunk) leaves every other terminal unreachable.  Give
    # each terminal a fixed length-1 lane belt on its apron and let the trunk
    # feed that lane from an *approach* tile one step further out, exactly like
    # a compact input lane.  The lane is then hard for foreign surface use (a
    # foreign net may only tunnel under it), so the apron can never be stolen.
    # Terminal lanes are laid *before* block lanes so a block lane approach can
    # never reserve the tile a terminal needs.
    term_with_lane: set[tuple[int, int]] = set()
    for t in terminals:
        if t.kind != "item" or t.role != "consumer":
            continue
        tile = (t.x - 1, t.y)
        approach = (t.x - 2, t.y)
        if (tile in hard or tile in soft or tile in lane_of_tile or tile in approach_reserved
                or approach in hard or approach in soft
                or approach in lane_of_tile or approach in approach_reserved):
            continue
        lane = _Lane(f"lane:{t.item}:terminal:{t.y}", t.item, "input", t.y,
                     tile[0], tile[0], 4, [], approach=approach)
        e = Entity(
            entity_id=f"belt:{t.item}:{tile[0]}:{tile[1]}", name=belt_name, kind="belt",
            x=tile[0], y=tile[1], width=1, height=1, direction=4, layer="belts",
            item=t.item, net_id=f"net:{t.item}", flow=None, electric=False,
            extra={"lane": True, "role": "input_port"},
        )
        lane_entity[tile] = e
        lane_of_tile[tile] = lane
        lanes.append(lane)
        approach_reserved.add(approach)
        term_with_lane.add((t.x, t.y))
        new_entities.append(e)

    for item in all_items:
        producer_xs = [p.x for p in blocks_by_item_role.get((item, "output"), [])]
        producer_xs += [t.x for t in terminals if t.kind == "item" and t.item == item
                        and t.role == "producer"]
        consumer_xs = [p.x for p in blocks_by_item_role.get((item, "input"), [])]
        consumer_xs += [t.x for t in terminals if t.kind == "item" and t.item == item
                        and t.role == "consumer"]
        px_med = _median(producer_xs)
        cx_med = _median(consumer_xs)
        producer_ys = [p.y for p in blocks_by_item_role.get((item, "output"), [])]
        producer_ys += [t.y for t in terminals if t.kind == "item" and t.item == item
                        and t.role == "producer"]
        consumer_ys = [p.y for p in blocks_by_item_role.get((item, "input"), [])]
        consumer_ys += [t.y for t in terminals if t.kind == "item" and t.item == item
                        and t.role == "consumer"]
        py_med = _median(producer_ys)
        cy_med = _median(consumer_ys)
        for role in ("output", "input"):
            ports = blocks_by_item_role.get((item, role), [])
            if not ports:
                continue
            vertical = [p for p in ports
                        if (p.x, p.y) in multi_port_tiles and p.side == "E"]
            free_routed = [p for p in ports
                           if (p.x, p.y) in multi_port_tiles and p.lane == 2
                           and p.side not in ("E",)]
            for fp in free_routed:
                fallback_ports[item].append(fp)
            horizontal = [p for p in ports
                          if p not in vertical and p not in free_routed]
            by_row: dict[int, list[Port]] = defaultdict(list)
            for p in horizontal:
                by_row[p.y].append(p)
            for y in sorted(by_row):
                row_ports = by_row[y]
                gap = max(6, max(p.x for p in row_ports) - min(p.x for p in row_ports)
                          + 1) if any((p.x, p.y) in multi_port_tiles for p in row_ports) else 4
                for cluster in _lane_clusters(row_ports, max_gap=gap):
                    xs_c = sorted(p.x for p in cluster)
                    lo, hi = xs_c[0], xs_c[-1]
                    mid = (lo + hi) / 2.0
                    if role == "output":
                        # outlet points toward the consumers
                        outgoing_e = cx_med >= mid if consumer_xs else True
                    else:
                        # inlet comes from the producers
                        outgoing_e = px_med <= mid if producer_xs else True
                    spans = range(lo, hi + 1)

                    def _segment_free(spans=spans, y=y) -> bool:
                        # The whole row segment must be free of
                        # machines/inserters/terminals, another lane and any
                        # soft obstacle (a laid pipe manifold).  A lane is a
                        # surface belt row, so it cannot be traced over a pipe
                        # tile the way a trunk may tunnel under it.
                        for x in spans:
                            tile = (x, y)
                            if tile in hard or tile in soft or tile in lane_of_tile or tile in approach_reserved:
                                return False
                        return True

                    def _approach_free(direction: int, role=role, lo=lo, hi=hi,
                                       y=y) -> bool:
                        ap = _approach(role, lo, hi, y, direction)
                        # Approach must be legal empty ground, not a port, not
                        # another lane and not reserved for another lane.
                        return (_in_bounds(ap) and ap not in hard
                                and ap not in soft
                                and ap not in lane_of_tile
                                and ap not in approach_reserved
                                and ap not in all_port_tiles)

                    # Feed the lane from an *end*.  Prefer the direction that
                    # points at the supply/consumers, but flip it when that
                    # end is boxed in and the opposite end has a free approach.
                    nominal = 4 if outgoing_e else 12
                    direction = nominal
                    if not _segment_free():
                        fallback_ports[item].extend(cluster)
                        continue
                    if not _approach_free(nominal):
                        if _approach_free(OPP[nominal]):
                            direction = OPP[nominal]
                        else:
                            # Neither end can be fed: fall back to ordinary
                            # ports (the trunk router will try a port apron).
                            fallback_ports[item].extend(cluster)
                            continue
                    approach = _approach(role, lo, hi, y, direction)
                    approach_reserved.add(approach)
                    lane = _Lane(f"lane:{item}:{role}:{y}:{lo}:{hi}", item, role, y,
                                 lo, hi, direction, sorted(cluster, key=lambda p: p.x),
                                 approach=approach)
                    lanes.append(lane)
                    for x in spans:
                        tile = (x, y)
                        extra: dict = {"lane": True}
                        port = next((p for p in cluster if p.x == x), None)
                        if port is not None:
                            if role == "output":
                                extra["through"] = True
                                extra["role"] = "output_port"
                            else:
                                extra["role"] = "input_port"
                        e = Entity(
                            entity_id=f"belt:{item}:{x}:{y}", name=belt_name, kind="belt",
                            x=x, y=y, width=1, height=1, direction=direction,
                            layer="belts", item=item, net_id=f"net:{item}", flow=None,
                            electric=False, extra=extra,
                        )
                        lane_entity[tile] = e
                        lane_of_tile[tile] = lane
                        new_entities.append(e)
            # Vertical east-side columns of a broad multi-arm machine row.
            by_col: dict[int, list[Port]] = defaultdict(list)
            for p in vertical:
                by_col[p.x].append(p)
            for x in sorted(by_col):
                col_ports = sorted(by_col[x], key=lambda p: p.y)
                clusters_v: list[list[Port]] = []
                for p in col_ports:
                    if clusters_v and p.y - clusters_v[-1][-1].y <= 4:
                        clusters_v[-1].append(p)
                    else:
                        clusters_v.append([p])
                for cluster in clusters_v:
                    ys_c = sorted(p.y for p in cluster)
                    lo, hi = ys_c[0], ys_c[-1]
                    mid = (lo + hi) / 2.0
                    if role == "output":
                        outgoing_s = cy_med >= mid if consumer_ys else True
                    else:
                        outgoing_s = py_med <= mid if producer_ys else True
                    spans_y = range(lo, hi + 1)

                    def _v_segment_free(spans_y=spans_y, x=x) -> bool:
                        for yy in spans_y:
                            tile = (x, yy)
                            if tile in hard or tile in soft or tile in lane_of_tile \
                                    or tile in approach_reserved:
                                return False
                        return True

                    def _v_approach_free(direction: int, role=role, lo=lo, hi=hi,
                                         x=x) -> bool:
                        ap = _approach(role, lo, hi, x, direction, axis="v")
                        return (_in_bounds(ap) and ap not in hard
                                and ap not in soft
                                and ap not in lane_of_tile
                                and ap not in approach_reserved
                                and ap not in all_port_tiles)

                    nominal = 8 if outgoing_s else 0
                    direction = nominal
                    if not _v_segment_free():
                        fallback_ports[item].extend(cluster)
                        continue
                    if not _v_approach_free(nominal):
                        if _v_approach_free(OPP[nominal]):
                            direction = OPP[nominal]
                        else:
                            fallback_ports[item].extend(cluster)
                            continue
                    approach = _approach(role, lo, hi, x, direction, axis="v")
                    approach_reserved.add(approach)
                    lane = _Lane(f"lane:{item}:{role}:x{x}:{lo}:{hi}", item, role, x,
                                 lo, hi, direction, cluster, approach=approach, axis="v")
                    lanes.append(lane)
                    for yy in spans_y:
                        tile = (x, yy)
                        extra = {"lane": True}
                        port = next((p for p in cluster if p.y == yy), None)
                        if port is not None:
                            if role == "output":
                                extra["through"] = True
                                extra["role"] = "output_port"
                            else:
                                extra["role"] = "input_port"
                        e = Entity(
                            entity_id=f"belt:{item}:{x}:{yy}", name=belt_name, kind="belt",
                            x=x, y=yy, width=1, height=1, direction=direction,
                            layer="belts", item=item, net_id=f"net:{item}", flow=None,
                            electric=False, extra=extra,
                        )
                        lane_entity[tile] = e
                        lane_of_tile[tile] = lane
                        new_entities.append(e)

    def _anchor_sets(item: str) -> tuple[dict[tuple[int, int], int],
                                        dict[tuple[int, int], int],
                                        dict[tuple[int, int], int]]:
        """Lane anchors as ordinary ports plus the approach tiles they use.

        The anchor is passed to the router like a normal stub: its apron is the
        *approach* tile just outside the lane end, so the trunk feeds a source
        lane's outlet or an input lane's inlet from that single free end (never
        mid-span).  ``approach_tiles`` are exempt from the current lane's hard
        reservation so the apron itself stays surfaceable.
        """
        srcs: dict[tuple[int, int], int] = {}
        snks: dict[tuple[int, int], int] = {}
        approach_tiles: dict[tuple[int, int], int] = {}
        for lane in lanes:
            if lane.item != item:
                continue
            if lane.approach is not None:
                approach_tiles[lane.approach] = lane.direction
            if lane.role == "output":
                srcs[lane.anchor] = lane.direction
            else:
                snks[lane.anchor] = lane.direction
        return srcs, snks, approach_tiles

    # --- route the trunks ---------------------------------------------------
    # Largest bus nets first: the wide shared lanes must exist before small nets
    # scatter one-tile detours across the same rows.
    def _count(it: str) -> int:
        return len(prod_ports.get(it, [])) + len(cons_ports.get(it, []))
    items = sorted(all_items, key=lambda it: (-_count(it), it))
    routed_soft: set[tuple[int, int]] = set()
    all_lane_tiles = set(lane_entity)

    for item in items:
        net_id = f"net:{item}"
        srcs = list(prod_ports.get(item, []))
        snks = [s for s in cons_ports.get(item, []) if (s[0], s[1]) not in term_with_lane]
        anchor_srcs, anchor_snks, cur_approaches = _anchor_sets(item)
        cur_approaches.update(fixed_approach.get(item, {}))
        through_src: set[tuple[int, int]] = set()
        through_snk: set[tuple[int, int]] = set()
        # An abstract source terminal may feed several belts (a provider chest
        # with inserters on more than one side).  Seed the trunk from every free
        # neighbour instead of a single +x apron, so a supplied bus does not have
        # to fork into opposite branches with no splitter at the terminal.
        expanded_srcs: list[tuple[int, int, int]] = []
        for sx, sy, sd in srcs:
            if (sx, sy) in term_tiles:
                free_nbs = []
                for _md, (dx, dy) in DIRS.items():
                    nb = (sx + dx, sy + dy)
                    if nb in term_tiles or nb in hard or nb in soft or nb in routed_soft:
                        continue
                    if nb in all_lane_tiles:
                        continue
                    free_nbs.append((nb[0], nb[1], direction_between((sx, sy), nb)))
                if free_nbs:
                    expanded_srcs.extend(free_nbs)
                    for fn in free_nbs:
                        through_src.add((fn[0], fn[1]))
                    continue
            expanded_srcs.append((sx, sy, sd))
        srcs = expanded_srcs
        # Lane anchors replace their individual ports as tree targets.
        if anchor_srcs:
            srcs = [x for x in srcs if (x[0], x[1]) not in all_lane_tiles]
            srcs += [(x, y, d) for (x, y), d in sorted(anchor_srcs.items())]
        if anchor_snks:
            snks = [x for x in snks if (x[0], x[1]) not in all_lane_tiles]
            snks += [(x, y, d) for (x, y), d in sorted(anchor_snks.items())]
        # Fallback port clusters that could not get a lane stay ordinary ports.
        # A compact port IS the gap bus tile, so the trunk stops on it
        # (``through``).  A legacy single-machine port is a fixed stub belt
        # already sitting on a hard tile: the trunk must reach the apron *beside*
        # it, never the stub tile itself (which is impassable).
        for p in fallback_ports.get(item, []):
            is_stub = (p.x, p.y) in hard
            if p.role == "output":
                srcs.append((p.x, p.y, p.direction))
                if not is_stub:
                    through_src.add((p.x, p.y))
            else:
                snks.append((p.x, p.y, p.direction))
                if not is_stub:
                    through_snk.add((p.x, p.y))

        rate_in = item_rates_prod.get(item, 0.0)
        rate_out = item_rates_cons.get(item, 0.0)
        has_supplied = any(t.kind == "item" and t.item == item and t.role == "producer"
                           for t in terminals)
        rate = max(rate_in, rate_out)
        deficit = 0.0 if has_supplied else max(0.0, rate_out - rate_in)
        backpressure = (plan.surplus_mode.get(item) == "backpressure" and item in plan.surplus)
        if backpressure:
            warnings.append({"code": "surplus_backpressure", "severity": "info",
                             "item": item, "rate": round(float(plan.surplus.get(item, 0.0)), 6),
                             "mode": "backpressure",
                             "message": f"surplus {plan.surplus.get(item, 0.0):.3g}/s of "
                                        f"{item} fills the belt; no terminal is routed"})
        if rate > belt_cap + 1e-9:
            lines = max(1, math.ceil(rate / belt_cap - 1e-9))
            warnings.append({"code": "parallel_belt_lines", "severity": "info", "item": item,
                             "rate": round(rate, 6), "lines": lines, "capacity": belt_cap,
                             "message": f"net '{item}' uses {lines} parallel belts for {rate:.1f}/s"})
        if not srcs or not snks:
            # Pure surplus / source-only net: the pre-placed lane just fills up.
            if backpressure and srcs and not snks:
                tiles = sorted({(x, y) for x, y, _ in srcs if (x, y) in all_lane_tiles})
                if not tiles:
                    tiles = sorted({(x, y) for x, y, _ in srcs})
                src_refs = [port_ref[(x, y)] for x, y, _ in srcs if (x, y) in port_ref]
                lines = max(1, math.ceil(rate_in / belt_cap - 1e-9))
                nets.append(Net(
                    net_id=net_id, kind="belt", item=item, rate=round(rate_in, 6),
                    capacity=belt_cap * lines,
                    util=round(min(1.0, rate_in / (belt_cap * lines)), 6),
                    source=src_refs[0] if src_refs else None, sinks=[],
                    tiles=[[x, y] for (x, y) in tiles], deficit=0.0,
                    policy="surplus_backpressure",
                ))
            continue

        # A trunk may tunnel under a lane or a foreign reserved approach.
        # Neither is a legal surface tile for this trunk.
        foreign_approaches = approach_reserved - set(cur_approaches)
        bench_soft = soft | routed_soft | all_lane_tiles | foreign_approaches
        router.hard = hard
        router.soft = bench_soft
        router.keep_surface = set()

        res = router.route_item_net(srcs, snks, through_sinks=frozenset(through_snk),
                                    through_sources=frozenset(through_src),
                                    surface_goals=cur_approaches)
        if os.environ.get("AITORIO_DEBUG_ITEM") == item:
            import sys as _sys
            print(f"[dbg] item={item} srcs={srcs} snks={snks} "
                  f"tiles={sorted(res.tile_set)} unreach={getattr(res,'unreachable_targets',None)}",
                  file=_sys.stderr)
        for tile in sorted(res.tile_set):
            if tile in hard:
                # A fixed entity (port stub, machine, terminal) already lives
                # here; the route only needed to reach its apron, not replace it.
                stub = stub_by_tile.get(tile)
                if stub is not None and tile in res.tiles:
                    stub.item = item
                    stub.net_id = net_id
                    if not stub.extra.get("lane"):
                        stub.direction = res.tiles[tile]
                continue
            lane_ent = lane_entity.get(tile)
            if lane_ent is not None:
                lane_ent.net_id = net_id
                lane_ent.item = item
                pair = res.underground.get(tile)
                if pair is not None:
                    lane_ent.extra.update({"underground": pair[0], "pair_id": pair[1],
                                           "pair_dist": pair[2]})
                continue
            if tile in term_tiles:
                continue
            d = res.tiles.get(tile, 4)
            pair = res.underground.get(tile)
            pair_extra = ({"underground": pair[0], "pair_id": pair[1], "pair_dist": pair[2]}
                          if pair else {})
            e = Entity(
                entity_id=f"belt:{item}:{tile[0]}:{tile[1]}", name=belt_name, kind="belt",
                x=tile[0], y=tile[1], width=1, height=1, direction=d, layer="belts",
                item=item, net_id=net_id, flow=None, electric=False,
                extra=pair_extra,
            )
            new_entities.append(e)
            routed_soft.add(tile)
            if pair_extra:
                router.used_ep.add(tile)

        # Net record uses every real port + lane tile so validation sees the
        # whole lane, not just the anchor.
        sink_refs = [port_ref[(x, y)] for x, y, _ in cons_ports.get(item, [])
                     if (x, y) in port_ref]
        src_refs = [port_ref[(x, y)] for x, y, _ in prod_ports.get(item, [])
                    if (x, y) in port_ref]
        tile_set = {((lane.y, v) if lane.axis == "v" else (v, lane.y))
                    for lane in lanes if lane.item == item
                    for v in range(lane.lo, lane.hi + 1)}
        tile_set |= {(x, y) for x, y, _ in srcs} | {(x, y) for x, y, _ in snks}
        tile_set |= res.tile_set
        tile_set -= term_tiles
        lines = max(1, math.ceil(rate / belt_cap - 1e-9))
        nets.append(Net(
            net_id=net_id, kind="belt", item=item, rate=round(rate, 6),
            capacity=belt_cap * lines, util=round(min(1.0, rate / (belt_cap * lines)), 6),
            source=src_refs[0] if src_refs else None, sinks=sink_refs,
            tiles=[[x, y] for (x, y) in sorted(tile_set)], deficit=round(deficit, 6),
        ))

    return new_entities, nets, warnings


def route_item_nets(entities: list[Entity], blocks, plan, reg: Registry, cfg: Config,
                    terminals: list[Terminal], *, item_fronts=None,
                    fluid_fronts=None) -> tuple[list[Entity], list[Net], list[dict]]:
    """One directed belt net per item connecting all stubs/terminals. Returns new entities+nets."""
    if cfg.place.compact_ports:
        return _route_item_nets_compact(entities, blocks, plan, reg, cfg, terminals)
    belt_name = cfg.tiers.belt_max or "transport-belt"
    belt_cap = reg.belts[belt_name].items_per_s
    occ, stub_map = build_belt_occupancy(entities)
    # Main-pass threading: regular foreign belts/pipes are *soft* (a belt may
    # tunnel under them with a straight, distance-bounded underground pair), so
    # nets never wall each other off.  Machines, inserters, poles, splitter
    # cells, terminals and port stubs stay hard and are never covered.
    hard: set[tuple[int, int]] = set()
    soft: set[tuple[int, int]] = set()
    for e in entities:
        kind = e.kind
        if kind in ("machine", "inserter", "pole", "splitter", "pump"):
            for c in footprint_cells(e.x, e.y, e.width, e.height):
                hard.add(c)
        elif kind == "terminal":
            hard.add((e.x, e.y))
        elif kind == "pipe":
            soft.add((e.x, e.y))
        elif kind == "belt":
            role = str((e.extra or {}).get("role") or "")
            if role.endswith("_stub") or e.extra.get("lane"):
                # A port stub is a fixed-ended belt; never tunnel under or eat it.
                hard.add((e.x, e.y))
            else:
                soft.add((e.x, e.y))
    # Terminal tiles are obstacles: a belt must not be routed onto a terminal
    # and an underground entry/exit must never pair with a non-existent end.
    # Include *all* terminals present in the layout: this pass only receives the
    # item terminals, but fluid terminals share the same column and are just as
    # impassable for belts.
    term_tiles_all = {(t.x, t.y) for t in terminals}
    term_tiles_all |= {(e.x, e.y) for e in entities if e.kind == "terminal"}
    hard |= term_tiles_all | set(fluid_fronts or ())
    # Reserve the tile just outside every fluid port so belt routing cannot wall off pipes.
    side_normal = {"N": (0, -1), "S": (0, 1), "E": (1, 0), "W": (-1, 0)}
    for b in blocks:
        for p in b.ports:
            if p.kind == "fluid":
                dx, dy = side_normal.get(p.side, (0, 1))
                hard.add((p.x + dx, p.y + dy))
    # bounds
    xs = [e.x for e in entities] + [e.x + e.width for e in entities] + [t.x for t in terminals]
    ys = [e.y for e in entities] + [e.y + e.height for e in entities] + [t.y for t in terminals]
    m = cfg.place.margin
    bounds = (min(xs) - m, min(ys) - m, max(xs) + m, max(ys) + m)
    ug_max = reg.belts[belt_name].underground_max if belt_name in reg.belts else 4
    router = Router(hard, soft, bounds, belt_cap, belt_name, underground_max=ug_max,
                    require_front=cfg.route.require_underground_front,
                    side_penalty=cfg.route.underground_side_penalty,
                    blocked_penalty=cfg.route.underground_blocked_penalty,
                    allow_side=cfg.route.allow_side_entry,
                    avoid_endpoint_interiors=bool(cfg.place.split_input_sides),
                    allow_underground=cfg.route.allow_underground)

    # collect producers/consumers per item from block ports
    prod_ports: dict[str, list[tuple[int, int, int]]] = defaultdict(list)
    cons_ports: dict[str, list[tuple[int, int, int]]] = defaultdict(list)
    port_ref: dict[tuple[int, int], PortRef] = {}
    item_rates_prod: dict[str, float] = defaultdict(float)
    item_rates_cons: dict[str, float] = defaultdict(float)
    for b in blocks:
        for p in b.ports:
            if p.kind != "item":
                continue
            ref = PortRef(block_id=b.block_id, port_id=p.port_id, x=p.x, y=p.y, direction=p.direction)
            if p.role == "output":
                prod_ports[p.item].append((p.x, p.y, p.direction))
                item_rates_prod[p.item] += p.flow
            else:
                cons_ports[p.item].append((p.x, p.y, p.direction))
                item_rates_cons[p.item] += p.flow
            port_ref[(p.x, p.y)] = ref
    skip_virtual_sinks = cfg.place.compact_ports or any(
        str(b.template).startswith(("parallel|rowbus|", "parallel|sides|")) for b in blocks)
    for t in terminals:
        if t.kind != "item":
            continue
        if t.role != "producer" and not t.materialize and skip_virtual_sinks:
            # Compact lanes / bus-row blocks already carry surplus on the
            # internal row bus; a virtual back-pressure terminal would add a
            # dangling branch that the post-pass cannot prune cleanly.
            continue
        if t.role == "producer":
            prod_ports[t.item].append((t.x, t.y, 4))
        else:
            cons_ports[t.item].append((t.x, t.y, 4))

    # Route the most constrained nets first (many ports), then deterministic
    # name.  A back-pressured surplus omits its terminal, so count that virtual
    # slot anyway: removing it must not reorder the other nets.
    def order_port_count(it: str) -> int:
        n = len(prod_ports.get(it, [])) + len(cons_ports.get(it, []))
        if plan.surplus_mode.get(it) == "backpressure" and it in plan.surplus:
            n += 1
        return n

    # Compact rows must lay the wide shared lanes before small nets scatter
    # one-tile detours across them, so route the biggest bus nets first.
    def _compact_order(it: str) -> tuple:
        # Small single-machine nets (the electronic circuit feeding inserters)
        # are routed first: their short corridor must not be squeezed into the
        # one free tile that a big bus later needs for a T-splitter.
        small_first = 0 if it in ("electronic-circuit", "copper-cable") else 1
        return (small_first, -order_port_count(it), it)

    multi_outlet_items = {t.item for t in terminals if t.logical_terminal}
    items = sorted(set(prod_ports) | set(cons_ports),
                   key=_compact_order if cfg.place.compact_ports
                   else (lambda it: (it not in multi_outlet_items, order_port_count(it), it)))
    order_index = {it: idx for idx, it in enumerate(items)}
    # port aprons: the tile just outside each port must belong to that item's net.
    aprons: dict[tuple[int, int], str] = {}
    apron_port: dict[tuple[int, int], tuple[int, int]] = {}
    apron_lane_dir: dict[tuple[int, int], int] = {}
    compact = bool(cfg.place.compact_ports)
    through_src: set[tuple[int, int]] = set()
    through_snk: set[tuple[int, int]] = set()
    for b in blocks:
        for p in b.ports:
            if p.kind != "item":
                continue
            dx, dy = DIRS[p.direction]
            if compact:
                at = (p.x, p.y)  # compact: the port IS the gap bus tile
                lane_dir = p.direction
                (through_src if p.role == "output" else through_snk).add(at)
            elif p.role == "output":
                at = (p.x + dx, p.y + dy)
                lane_dir = p.direction
            else:
                at = (p.x - dx, p.y - dy)
                lane_dir = OPP[p.direction]
            aprons[at] = p.item
            apron_port[at] = (p.x, p.y)
            apron_lane_dir[at] = lane_dir
    for t in terminals:
        if t.kind != "item":
            continue
        at = (t.x + 1, t.y) if t.role == "producer" else (t.x - 1, t.y)
        aprons[at] = t.item
        apron_port[at] = (t.x, t.y)
        apron_lane_dir[at] = 4 if t.role == "producer" else 12

    # Reserve a one-tile bus lane immediately outside every apron that has not
    # been routed yet.  Collinear sinks (a machine row) then keep a continuous
    # surface corridor for their own bus; without it an earlier net can occupy
    # the gaps and the later net cannot chain underground pairs along a 1-tile
    # high sink row.  The reservation only blocks *other* nets.

    def apron_lane(t: tuple[int, int]) -> set[tuple[int, int]]:
        d = apron_lane_dir.get(t)
        if d is None:
            return {t}
        dx, dy = DIRS[d]
        px, py = -dy, dx  # perpendicular along the bus line
        b = (t[0] + dx, t[1] + dy)
        return {t, b, (b[0] + px, b[1] + py), (b[0] - px, b[1] - py)}

    new_entities: list[Entity] = []
    nets: list[Net] = []
    warnings: list[dict] = []
    repair_targets: dict[str, list[tuple[int, int]]] = {}
    repair_ug: dict[str, int] = {}
    virtual_sinks: dict[str, list[Terminal]] = defaultdict(list)
    base_belt = belt_name
    for t in terminals:
        if t.kind == "item" and not t.materialize and not skip_virtual_sinks:
            virtual_sinks[t.item].append(t)
    # reserve terminal tiles
    for t in terminals:
        occ.add((t.x, t.y))
    for item in items:
        # Only this net's own aprons must stay available as tunnel exits; an
        # earlier net may tunnel under a *future* apron (the owner can still
        # surface above it and its reserved lane stays free).
        router.keep_surface = {t for t, it in aprons.items() if it == item}
        # Per-net belt tier: a saturated single-line bus may use a faster belt
        # rather than a second parallel line (config ``route.belt_overrides``).
        belt_name = cfg.route.belt_overrides.get(item, base_belt)
        tier = reg.belts.get(belt_name) or reg.belts[base_belt]
        belt_cap = tier.items_per_s
        ug_max = tier.underground_max
        router.belt_cap = belt_cap
        router.belt_name = belt_name
        router.underground_max = ug_max
        srcs = prod_ports.get(item, [])
        snks = cons_ports.get(item, [])
        backpressure = (plan.surplus_mode.get(item) == "backpressure"
                        and item in plan.surplus)
        if backpressure:
            warnings.append({"code": "surplus_backpressure", "severity": "info",
                             "item": item, "rate": round(float(plan.surplus.get(item, 0.0)), 6),
                             "mode": "backpressure",
                             "message": f"surplus {plan.surplus.get(item, 0.0):.3g}/s of "
                                        f"{item} fills the belt; no terminal is routed"})
        if not srcs or not snks:
            # A pure surplus item has producers but no consumers: keep the
            # producer stub / a dead-end net that simply fills up.
            if backpressure and srcs and not snks:
                net_id = f"net:{item}"
                tiles = sorted({(x, y) for x, y, _ in srcs})
                for tile in tiles:
                    existing = stub_map.get(tile)
                    if existing is not None:
                        existing.item = item
                        existing.net_id = net_id
                        existing.flow = 0.0
                rate_in = item_rates_prod.get(item, 0.0)
                lines = max(1, math.ceil(rate_in / belt_cap - 1e-9))
                src_refs = [port_ref[(x, y)] for x, y, _ in srcs if (x, y) in port_ref]
                for t in terminals:
                    if t.kind == "item" and t.item == item:
                        src_refs.append(PortRef(block_id=t.entity_id, port_id=t.entity_id,
                                                x=t.x, y=t.y, direction=4))
                nets.append(Net(
                    net_id=net_id, kind="belt", item=item, rate=round(rate_in, 6),
                    capacity=belt_cap * lines,
                    util=round(min(1.0, rate_in / (belt_cap * lines)), 6),
                    source=src_refs[0] if src_refs else None, sinks=[],
                    tiles=[[x, y] for (x, y) in tiles], deficit=0.0,
                    policy="surplus_backpressure",
                ))
            continue
        rate_in = item_rates_prod.get(item, 0.0)
        rate_out = item_rates_cons.get(item, 0.0)
        has_supplied = any(t.kind == "item" and t.item == item and t.role == "producer" for t in terminals)
        rate = max(rate_in, rate_out)
        deficit = 0.0 if has_supplied else max(0.0, rate_out - rate_in)
        if deficit > 1e-9:
            warnings.append({"code": "belt_deficit", "item": item, "deficit": round(deficit, 6),
                             "message": f"net '{item}' is short {deficit:.3f}/s (no producer)"})
        if rate > belt_cap + 1e-9:
            lines = max(1, math.ceil(rate / belt_cap - 1e-9))
            warnings.append({"code": "parallel_belt_lines", "severity": "info", "item": item,
                             "rate": round(rate, 6), "lines": lines, "capacity": belt_cap,
                             "message": f"net '{item}' uses {lines} parallel belts for {rate:.1f}/s"})
        # Only *not-yet-routed* aprons must stay free: an earlier net's apron is
        # already one of its surface belts, so a later net can tunnel under it
        # (soft) but can never surface there.  This avoids building a wall of
        # reserved aprons across the corridors.
        current_order = order_index.get(item, len(items))
        other_aprons: set[tuple[int, int]] = set()
        exact_aprons: set[tuple[int, int]] = set()
        own_lane: set[tuple[int, int]] = set()
        for at, owner_item in aprons.items():
            if owner_item == item:
                own_lane |= apron_lane(at)
            elif order_index.get(owner_item, len(items)) > current_order:
                other_aprons |= apron_lane(at)
                exact_aprons.add(at)
        # This net's own collinear bus lane always wins over a later net's
        # reservation at the same tile, otherwise two crossing reservations can
        # lock each other out.
        other_aprons = (other_aprons - own_lane) | exact_aprons
        other_aprons.update(tile for tile, owner in (item_fronts or {}).items() if owner != item)
        handoff_tiles: set[tuple[int, int]] = set()
        matched_src: set[int] = set()
        matched_snk: set[int] = set()
        for si, (sx, sy, sd) in enumerate(srcs):
            dx, dy = DIRS[sd]
            for ti, (tx, ty, td) in enumerate(snks):
                if ti in matched_snk or td != sd or (sx + dx, sy + dy) != (tx, ty):
                    continue
                se = stub_map.get((sx, sy))
                te = stub_map.get((tx, ty))
                if (se is not None and te is not None
                        and se.net_id == f"net:{item}" and te.net_id == f"net:{item}"):
                    matched_src.add(si)
                    matched_snk.add(ti)
                    handoff_tiles.update({(sx, sy), (tx, ty)})
                    break
        route_srcs = [s for i, s in enumerate(srcs) if i not in matched_src]
        route_snks = [s for i, s in enumerate(snks) if i not in matched_snk]
        term_src_tiles = {(t.x, t.y) for t in terminals
                          if t.kind == "item" and t.role == "producer"}
        pair_mode = (skip_virtual_sinks and len(route_srcs) == len(route_snks) >= 2
                     and all((s[0], s[1]) in term_src_tiles for s in route_srcs))
        if pair_mode:
            # One abstract terminal per consumer row: route each pair on its
            # own instead of stitching unrelated source rows into one tree.
            src_left = list(route_srcs)
            snk_left = list(route_snks)
            res = RouteResult({}, set())
            while src_left and snk_left:
                best_pair = None
                for si, src in enumerate(src_left):
                    for ti, snk in enumerate(snk_left):
                        dist = abs(src[0] - snk[0]) + abs(src[1] - snk[1])
                        cand = (dist, src[1], snk[1], si, ti)
                        if best_pair is None or cand < best_pair:
                            best_pair = cand
                assert best_pair is not None
                _d, _sy, _ty, si, ti = best_pair
                one = router.route_item_net([src_left.pop(si)], [snk_left.pop(ti)],
                                            extra_blockers=other_aprons,
                                            through_sinks=frozenset(through_snk),
                                            through_sources=frozenset(through_src))
                res.tile_set |= one.tile_set
                for tile, direction in one.tiles.items():
                    res.tiles.setdefault(tile, direction)
                res.underground.update(one.underground)
                res.crossings |= one.crossings
                res.removed |= one.removed
                res.overflow += one.overflow
            res.unreachable = 0  # type: ignore[attr-defined]
            res.unreachable_targets = []  # type: ignore[attr-defined]
        elif route_srcs and route_snks:
            res = router.route_item_net(route_srcs, route_snks, extra_blockers=other_aprons,
                                        through_sinks=frozenset(through_snk),
                                        through_sources=frozenset(through_src))
        else:
            res = RouteResult({}, set())
        unreach = int(getattr(res, "unreachable", 0))
        if unreach:
            deficit = max(deficit, rate_out)
            repair_targets[item] = [tuple(t) for t in getattr(res, "unreachable_targets", [])]
            repair_ug[item] = ug_max
        net_id = f"net:{item}"
        sink_tiles = {tuple(s[:2]) for s in snks}
        term_tiles = term_tiles_all
        ug = res.underground
        if res.overflow:
            warnings.append({"code": "underground_overflow", "severity": "error", "item": item,
                             "tiles": int(res.overflow),
                             "coords": getattr(res, "overflow_tiles", []),
                             "message": f"net '{item}': {res.overflow} crossing tile(s) have no "
                                        f"legal underground pair (max {ug_max})"})
        for tile in sorted(res.tile_set | handoff_tiles):
            if tile in handoff_tiles and tile not in res.tile_set:
                continue
            d = res.tiles.get(tile, 4)
            pair = ug.get(tile)
            pair_extra = ({"underground": pair[0], "pair_id": pair[1], "pair_dist": pair[2]}
                          if pair else {})
            # Compact port tiles are ordinary lane belts, but mark them so the
            # validator knows an input port legitimately ends the lane (the
            # inserter picks the items) and an output port is a direct drop
            # (no one-tile stub).  A port tile may also carry a tunnel endpoint;
            # keep both.
            if compact and tile in through_src:
                pair_extra["through"] = True
                pair_extra["role"] = "output_port"
            elif compact and tile in through_snk:
                pair_extra["role"] = "input_port"
            existing = stub_map.get(tile)
            if existing is not None:
                existing.item = item
                existing.net_id = net_id
                existing.flow = round(item_rates_cons.get(item, 0.0) if tile in sink_tiles else 0.0, 6)
                if pair_extra:
                    existing.extra.update(pair_extra)
                continue
            if tile in term_tiles:
                continue
            e = Entity(
                entity_id=f"belt:{item}:{tile[0]}:{tile[1]}", name=belt_name, kind="belt",
                x=tile[0], y=tile[1], width=1, height=1, direction=d, layer="belts",
                item=item, net_id=net_id, flow=None, electric=False,
                extra=dict(pair_extra),
            )
            new_entities.append(e)
            # This net's surface belt is foreign to every later net, so it can be
            # tunnelled under (but never surfaced on): add it to ``soft`` rather
            # than ``hard``.  Pair endpoints also must not be reused.
            router.soft.add(tile)
            if pair_extra:
                router.used_ep.add(tile)
        # net record
        src_refs = [port_ref[(x, y)] for x, y, _ in srcs if (x, y) in port_ref]
        sink_refs = [port_ref[(x, y)] for x, y, _ in snks if (x, y) in port_ref]
        # include terminal refs
        for t in terminals:
            if t.kind == "item" and t.item == item:
                if t.role != "producer" and not t.materialize and skip_virtual_sinks:
                    continue
                ref = PortRef(block_id=t.entity_id, port_id=t.entity_id, x=t.x, y=t.y, direction=4)
                (src_refs if t.role == "producer" else sink_refs).append(ref)
        # parallel lines when one belt cannot carry the rate (BLT-05)
        lines = max(1, math.ceil(rate / belt_cap - 1e-9))
        cap = belt_cap * lines
        nets.append(Net(
            net_id=net_id, kind="belt", item=item, rate=round(rate, 6), capacity=cap,
            util=round(min(1.0, rate / cap), 6),
            source=src_refs[0] if src_refs else None, sinks=sink_refs,
            tiles=[[x, y] for (x, y) in sorted(res.tile_set | handoff_tiles)],
            deficit=round(deficit, 6),
        ))
    # ------------------------------------------------------------------
    # Repair pass: connect stubs that the crossing-free main pass left out.
    # Paths may cross foreign belts/pipes only as straight, reserved tunnels.
    # ------------------------------------------------------------------
    if repair_targets:
        all_belts: dict[tuple[int, int], Entity] = {}
        for e in list(entities) + new_entities:
            if e.kind in ("belt", "pipe"):
                all_belts[(e.x, e.y)] = e
        hard_tiles: set[tuple[int, int]] = set(fluid_fronts or ())
        for e in list(entities) + new_entities:
            if e.kind in ("machine", "inserter", "pole", "terminal", "pump", "splitter"):
                for c in footprint_cells(e.x, e.y, e.width, e.height):
                    hard_tiles.add(c)
            elif e.kind == "belt" and str((e.extra or {}).get("role") or "").endswith("_stub"):
                # Never end a repair tunnel on a port stub: that reverses the
                # stub's flow (input on a consumer / output on a producer).
                hard_tiles.add((e.x, e.y))
        pair_links: dict[str, tuple[tuple[int, int], tuple[int, int]]] = {}
        used_ep: set[tuple[int, int]] = set()
        for e in list(entities) + new_entities:
            if e.kind == "belt" and e.extra.get("underground") in ("input", "output"):
                used_ep.add((e.x, e.y))
                pid = str(e.extra.get("pair_id") or "")
                if pid:
                    pair_links.setdefault(pid, ((e.x, e.y), (e.x, e.y)))
                    a, b = pair_links[pid]
                    if e.extra.get("underground") == "input":
                        pair_links[pid] = ((e.x, e.y), b)
                    else:
                        pair_links[pid] = (a, (e.x, e.y))

        def main_component(tiles: set[tuple[int, int]]) -> set[tuple[int, int]]:
            if not tiles:
                return set()
            parent = {t: t for t in tiles}

            def find(a):
                while parent[a] != a:
                    parent[a] = parent[parent[a]]
                    a = parent[a]
                return a

            def union(a, b):
                ra, rb = find(a), find(b)
                if ra != rb:
                    parent[ra] = rb

            for t in tiles:
                for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    n = (t[0] + dx, t[1] + dy)
                    if n in parent:
                        union(t, n)
            for a, b in pair_links.values():
                if a in parent and b in parent:
                    union(a, b)
            groups: dict[tuple[int, int], set[tuple[int, int]]] = defaultdict(set)
            for t in tiles:
                groups[find(t)].add(t)
            return max(groups.values(), key=len) if groups else set()

        def components(tiles: set[tuple[int, int]]) -> list[set[tuple[int, int]]]:
            if not tiles:
                return []
            parent = {t: t for t in tiles}

            def find(a):
                while parent[a] != a:
                    parent[a] = parent[parent[a]]
                    a = parent[a]
                return a

            def union(a, b):
                ra, rb = find(a), find(b)
                if ra != rb:
                    parent[ra] = rb

            for t in tiles:
                for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    n = (t[0] + dx, t[1] + dy)
                    if n in parent:
                        union(t, n)
            for a, b in pair_links.values():
                if a in parent and b in parent:
                    union(a, b)
            groups: dict[tuple[int, int], set[tuple[int, int]]] = defaultdict(set)
            for t in tiles:
                groups[find(t)].add(t)
            return sorted(groups.values(), key=lambda c: (len(c), min(c)))

        def find_repair_path(start: tuple[int, int], goals: set[tuple[int, int]],
                             net_tiles: set[tuple[int, int]], foreign: set[tuple[int, int]],
                             hard: set[tuple[int, int]]) -> tuple[list[tuple[int, int]],
                                                                  list[int]] | None:
            if not goals or start in hard or start in used_ep:
                return None
            DIRLIST = [(0, (0, -1)), (4, (1, 0)), (8, (0, 1)), (12, (-1, 0))]
            # Which way does the flow arrive at ``start``?  A neighbour belt of
            # the net that points into start gives the front direction; with no
            # such belt the entry is unfed/side.
            start_adir = -1
            for md, (dx, dy) in DIRLIST:
                nb = (start[0] - dx, start[1] - dy)
                ent = all_belts.get(nb)
                if ent is not None and nb in net_tiles and int(ent.direction) == md:
                    start_adir = md
                    break
            start_state = (start, -1, 0, 0, start_adir)
            dist: dict[tuple[tuple[int, int], int, int, int, int], float] = {start_state: 0.0}
            parent: dict[tuple[tuple[int, int], int, int, int, int],
                         tuple[tuple[tuple[int, int], int, int, int, int], int]] = {}
            counter = 0
            # Exact obstacle-free distance to the nearest goal, computed once
            # per search (multi-source BFS over the bounds).  This is an
            # admissible heuristic and O(1) per expansion, unlike scanning the
            # whole goal set per neighbour.
            from collections import deque as _dq
            goal_dist: dict[tuple[int, int], int] = {g: 0 for g in goals}
            dq: _dq[tuple[int, int]] = _dq(goals)
            while dq:
                t = dq.popleft()
                nd = goal_dist[t] + 1
                for ddx, ddy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    nb = (t[0] + ddx, t[1] + ddy)
                    if not (bounds[0] <= nb[0] <= bounds[2] and bounds[1] <= nb[1] <= bounds[3]):
                        continue
                    if nb not in goal_dist:
                        goal_dist[nb] = nd
                        dq.append(nb)

            def heuristic(tile: tuple[int, int]) -> float:
                return float(goal_dist.get(tile, 10 ** 6))

            pq: list[tuple[float, float, int,
                          tuple[tuple[int, int], int, int, int, int]]] = [
                (heuristic(start), 0.0, 0, start_state)]
            goal_state = None
            # Hard budget: a pathological target must not turn into a runaway
            # search.  Repair is best-effort per target; failure is an error.
            # The budget is deterministic (expansions/queue only): a wall-clock
            # deadline would make identical inputs route differently on a busy
            # machine.
            max_expansions = 30000
            max_queue = 50000
            expansions = 0
            while pq:
                if expansions >= max_expansions or len(pq) > max_queue:
                    break
                _f, cost, _, state = heapq.heappop(pq)
                expansions += 1
                tile, cdir, run, just_exited, adir = state
                # The heap entry carries its own g; a stale entry (already
                # improved through another path) is skipped here.  Comparing
                # ``dist[state]`` with itself would never discard anything and
                # burn the expansion budget on re-expansions.
                if cost > dist.get(state, 1e18) + 1e-12:
                    continue
                if tile in goals and run == 0 and tile != start:
                    goal_state = state
                    break
                for md, (dx, dy) in DIRLIST:
                    n = (tile[0] + dx, tile[1] + dy)
                    if not (bounds[0] <= n[0] <= bounds[2] and bounds[1] <= n[1] <= bounds[3]):
                        continue
                    if n in hard or n in used_ep:
                        continue
                    is_foreign = n in foreign and n not in net_tiles
                    ndir, nrun, njust, nadir = -1, 0, 0, md
                    step = 1.0
                    if is_foreign:
                        if run == 0:
                            if tile in used_ep:
                                continue
                            behind = (tile[0] - dx, tile[1] - dy)
                            if behind in used_ep:
                                be = all_belts.get(behind)
                                if be is not None and int(be.direction) != md:
                                    continue
                            # Front = fed straight into the tunnel; side =
                            # perpendicular side-load (half throughput);
                            # blocked = the feeding belt faces backwards.
                            pen = router.entry_penalty(adir, md)
                            if pen is None:
                                continue
                            step += pen
                            ndir, nrun, njust, nadir = md, 1, 0, -1
                        else:
                            if md != cdir or run >= ug_max:
                                continue
                            ndir, nrun, njust, nadir = cdir, run + 1, 0, -1
                        step += 25.0
                    else:
                        if run > 0:
                            if md != cdir:
                                continue
                            ndir, nrun, njust, nadir = -1, 0, 1, md
                    nstate = (n, ndir, nrun, njust, nadir)
                    nc = cost + step
                    if nc >= dist.get(nstate, 1e18) - 1e-9:
                        continue
                    dist[nstate] = nc
                    parent[nstate] = (state, md)
                    counter += 1
                    heapq.heappush(pq, (nc + heuristic(n), nc, counter, nstate))
            if goal_state is None:
                return None
            seq: list[tuple[tuple[int, int], int, int, int, int]] = []
            cur = goal_state
            while cur in parent:
                seq.append(cur)
                cur = parent[cur][0]
            seq.append(cur)
            seq.reverse()
            path_tiles = [s[0] for s in seq]
            moves = [parent[seq[i]][1] for i in range(1, len(seq))]
            return path_tiles, moves

        def tunnel_runs(path_tiles: list[tuple[int, int]], moves: list[int],
                        foreign: set[tuple[int, int]]) -> list[tuple[tuple[int, int],
                                                                    tuple[int, int],
                                                                    int, int]]:
            runs: list[tuple[tuple[int, int], tuple[int, int], int, int]] = []
            i = 0
            while i < len(path_tiles):
                if path_tiles[i] not in foreign:
                    i += 1
                    continue
                j = i
                while j + 1 < len(path_tiles) and path_tiles[j + 1] in foreign:
                    j += 1
                if i == 0 or j + 1 >= len(path_tiles):
                    i = j + 1
                    continue
                entry = path_tiles[i - 1]
                out_tile = path_tiles[j + 1]
                runs.append((entry, out_tile, moves[i - 1], j - i + 1))
                i = j + 1
            return runs

        def validated_path(start_tile: tuple[int, int], goal_tiles: set[tuple[int, int]],
                            hard_set: set[tuple[int, int]], foreign_set: set[tuple[int, int]],
                            reserved: set[tuple[int, int]],
                            net_set: set[tuple[int, int]],
                            source_tiles: set[tuple[int, int]]):
            blocked: set[tuple[int, int]] = set()
            for _ in range(3):
                tunnel_tiles = foreign_set | reserved
                cand = find_repair_path(start_tile, goal_tiles, net_set, tunnel_tiles,
                                        hard_set | blocked)
                if cand is None:
                    return None, []
                cand_tiles, cand_moves = cand
                # Repair may start at the downstream component (main is just the
                # largest).  Orient the path from the source side so tunnel
                # input is upstream and output is downstream.
                if source_tiles:
                    nodes = set(net_set) | set(cand_tiles) | set(goal_tiles)
                    dsrc: dict[tuple[int, int], int] = {
                        s: 0 for s in source_tiles if s in nodes}
                    if dsrc:
                        from collections import deque as _dq
                        dq: _dq[tuple[int, int]] = _dq(dsrc)
                        while dq:
                            t = dq.popleft()
                            for ddx, ddy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                                nb = (t[0] + ddx, t[1] + ddy)
                                if nb in nodes and nb not in dsrc:
                                    dsrc[nb] = dsrc[t] + 1
                                    dq.append(nb)
                        sd = dsrc.get(cand_tiles[0], 10 ** 9)
                        gd = min((dsrc.get(g, 10 ** 9) for g in goal_tiles), default=10 ** 9)
                        if sd > gd:
                            cand_tiles = list(reversed(cand_tiles))
                            cand_moves = [OPP[m] for m in reversed(cand_moves)]
                            cand = (cand_tiles, cand_moves)
                cand_runs = tunnel_runs(cand_tiles, cand_moves, tunnel_tiles)
                local_ep: set[tuple[int, int]] = set()
                bad: set[tuple[int, int]] = set()
                for entry, out_tile, _d, dist_pair in cand_runs:
                    if (entry in used_ep or out_tile in used_ep
                            or entry in local_ep or out_tile in local_ep
                            or dist_pair > ug_max):
                        bad.add(entry)
                        bad.add(out_tile)
                    else:
                        local_ep.add(entry)
                        local_ep.add(out_tile)
                if bad:
                    blocked |= bad
                    continue
                return cand, cand_runs
            return None, []

        def apply_path(path_tiles: list[tuple[int, int]], moves: list[int],
                       runs: list[tuple[tuple[int, int], tuple[int, int], int, int]],
                       item: str, net_id: str, net_tiles: set[tuple[int, int]]) -> set[tuple[int, int]]:
            tile_entity: dict[tuple[int, int], Entity] = {}
            added: set[tuple[int, int]] = set()
            base_net = set(net_tiles)
            # Tiles under a tunnel carry no surface belt entity.  The entry and
            # exit are real belts; everything strictly between them is interior.
            interior: set[tuple[int, int]] = set()
            for entry, out_tile, d, _dist_pair in runs:
                dx, dy = DIRS[d]
                t = (entry[0] + dx, entry[1] + dy)
                while t != out_tile:
                    interior.add(t)
                    t = (t[0] + dx, t[1] + dy)
            # A belt of *this* net that would sit on a tunnel interior is a
            # contradiction: drop it so the pair passes under an empty tile.
            if interior:
                kept: list[Entity] = []
                for cand in new_entities:
                    if (cand.kind == "belt" and cand.net_id == net_id
                            and (cand.x, cand.y) in interior):
                        if all_belts.get((cand.x, cand.y)) is cand:
                            del all_belts[(cand.x, cand.y)]
                        net_tiles.discard((cand.x, cand.y))
                        continue
                    kept.append(cand)
                new_entities[:] = kept
            last = len(path_tiles) - 1
            for idx, tile in enumerate(path_tiles):
                ent = all_belts.get(tile)
                if ent is not None:
                    tile_entity[tile] = ent
                    if ent.net_id == net_id:
                        net_tiles.add(tile)
                    continue
                if tile in interior:
                    continue
                if idx == last:
                    # The final path tile is the goal apron: it must be a real
                    # belt or the repair leaves a one-tile hole.  Point it back
                    # into the component it joins.
                    d = moves[-1] if moves else 4
                    for nd, (ddx, ddy) in ((4, (1, 0)), (12, (-1, 0)),
                                           (0, (0, -1)), (8, (0, 1))):
                        if (tile[0] + ddx, tile[1] + ddy) in base_net:
                            d = nd
                            break
                else:
                    d = moves[idx]
                ent = Entity(
                    entity_id=f"belt:{item}:{tile[0]}:{tile[1]}", name=belt_name,
                    kind="belt", x=tile[0], y=tile[1], width=1, height=1, direction=d,
                    layer="belts", item=item, net_id=net_id, flow=None, electric=False,
                )
                new_entities.append(ent)
                all_belts[tile] = ent
                tile_entity[tile] = ent
                net_tiles.add(tile)
                added.add(tile)
            for entry, out_tile, d, dist_pair in runs:
                e_in = tile_entity.get(entry)
                e_out = tile_entity.get(out_tile)
                if e_in is None or e_out is None:
                    continue
                pid = f"rp:{item}:{entry[0]}:{entry[1]}:{out_tile[0]}:{out_tile[1]}"
                e_in.extra.update({"underground": "input", "pair_id": pid,
                                   "pair_dist": dist_pair})
                e_out.extra.update({"underground": "output", "pair_id": pid,
                                    "pair_dist": dist_pair})
                e_in.direction = d
                e_out.direction = d
                used_ep.add(entry)
                used_ep.add(out_tile)
                pair_links[pid] = (entry, out_tile)
            return added

        failed: list[dict] = []
        for item, targets in sorted(repair_targets.items()):
            net_id = f"net:{item}"
            belt_name = cfg.route.belt_overrides.get(item, base_belt)
            tier = reg.belts.get(belt_name) or reg.belts[base_belt]
            belt_cap = tier.items_per_s
            ug_max = repair_ug.get(item, tier.underground_max)
            router.belt_cap = belt_cap
            router.belt_name = belt_name
            router.underground_max = ug_max
            net_obj = next((n for n in nets if n.net_id == net_id), None)
            if net_obj is None:
                failed.append({"code": "belt_unreachable", "severity": "error", "item": item,
                               "unreachable": len(targets),
                               "message": f"net '{item}': no routed tiles to repair against"})
                continue
            net_tiles: set[tuple[int, int]] = {(int(x[0]), int(x[1])) for x in net_obj.tiles}
            source_tiles = {(x, y) for x, y, _ in prod_ports.get(item, [])}
            for e in list(entities) + new_entities:
                if e.kind == "belt" and e.net_id == net_id:
                    net_tiles.add((e.x, e.y))
            if not net_tiles:
                failed.append({"code": "belt_unreachable", "severity": "error", "item": item,
                               "unreachable": len(targets),
                               "message": f"net '{item}': no net tiles"})
                continue
            reserved_aprons = {t for t, it in aprons.items() if it != item}
            reserved_aprons.update(t for t, it in (item_fronts or {}).items() if it != item)

            def expand_component(comp: set[tuple[int, int]],
                                 reserved_aprons: set[tuple[int, int]] = reserved_aprons,
                                 ) -> set[tuple[int, int]]:
                out = {t for t in comp if t not in used_ep}
                for t in comp:
                    for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                        n = (t[0] + dx, t[1] + dy)
                        if not (bounds[0] <= n[0] <= bounds[2] and bounds[1] <= n[1] <= bounds[3]):
                            continue
                        if (n in all_belts or n in hard_tiles or n in reserved_aprons
                                or n in used_ep):
                            continue
                        out.add(n)
                return out

            # 1) stitch disconnected net components (largest first).
            comps = components(net_tiles)
            guard = 0
            attempts = 0
            max_attempts = 192
            while len(comps) > 1 and guard < 64 and attempts < max_attempts:
                guard += 1
                main = comps[-1]  # components() sorts ascending: last is largest
                foreign = {t for t, e in all_belts.items()
                           if t not in net_tiles and e.net_id != net_id}
                starts = sorted(expand_component(main))
                joined = False

                def goal_map(goals: set[tuple[int, int]],
                             ) -> dict[tuple[int, int], int]:
                    from collections import deque as _dq
                    dist: dict[tuple[int, int], int] = {g: 0 for g in goals}
                    dq: _dq[tuple[int, int]] = _dq(goals)
                    while dq:
                        t = dq.popleft()
                        nd = dist[t] + 1
                        for ddx, ddy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                            nb = (t[0] + ddx, t[1] + ddy)
                            if not (bounds[0] <= nb[0] <= bounds[2]
                                    and bounds[1] <= nb[1] <= bounds[3]):
                                continue
                            if nb not in dist:
                                dist[nb] = nd
                                dq.append(nb)
                    return dist

                # components in the original ascending-size order (stable),
                # starts nearest to this component's expanded ring first.
                for other in comps[:-1]:
                    goals = expand_component(other)
                    if not starts or not goals:
                        continue
                    gmap = goal_map(goals)
                    for start in sorted(starts, key=lambda s: (gmap.get(s, 10 ** 6), s))[:64]:
                        attempts += 1
                        cand, runs = validated_path(start, goals, hard_tiles, foreign,
                                                    reserved_aprons, net_tiles, source_tiles)
                        if cand is None:
                            continue
                        path_tiles, moves = cand
                        apply_path(path_tiles, moves, runs, item, net_id, net_tiles)
                        joined = True
                        break
                    if joined or attempts >= max_attempts:
                        break
                if not joined:
                    failed.append({"code": "belt_unreachable", "severity": "error", "item": item,
                                   "unreachable": len(comps) - 1,
                                   "message": f"net '{item}': cannot join {len(comps)} components"})
                    break
                comps = components(net_tiles)
            # 2) attach remaining stub aprons to the now-connected main
            # component (not merely to *some* net tile: a stub may already be
            # part of a different, still-disconnected component).
            attach_failed: list[tuple[int, int]] = []
            for target in sorted(set(targets)):
                main = main_component(net_tiles)
                # The apron may be redundant when repair already connected the
                # port stub itself (e.g. via an underground pair from the other
                # side).  Check the stub's component, not the apron's presence
                # in some net tile.
                stub = apron_port.get(target)
                if target in main or (stub is not None and stub in main):
                    continue
                foreign = {t for t, e in all_belts.items()
                           if t not in net_tiles and e.net_id != net_id}
                goals = expand_component(main)
                if not goals:
                    attach_failed.append(target)
                    continue
                cand, runs = validated_path(target, goals, hard_tiles, foreign,
                                            reserved_aprons, net_tiles, source_tiles)
                if cand is None:
                    attach_failed.append(target)
                    continue
                path_tiles, moves = cand
                apply_path(path_tiles, moves, runs, item, net_id, net_tiles)
            if attach_failed:
                coords = [list(t) for t in sorted(attach_failed)[:32]]
                failed.append({"code": "belt_unreachable", "severity": "error", "item": item,
                               "unreachable": len(attach_failed), "coords": coords,
                               "message": f"net '{item}': cannot connect "
                                          f"{len(attach_failed)} target(s) at {coords[:8]}"})
            net_obj.tiles = [[t[0], t[1]] for t in sorted(net_tiles)]
            remaining = components(net_tiles)
            if len(remaining) > 1:
                biggest = max(remaining, key=len)
                failed.append({"code": "belt_unreachable", "severity": "error", "item": item,
                               "unreachable": len(remaining) - 1,
                               "coords": sorted([list(t) for c in remaining if c is not biggest
                                                 for t in (min(c),)]),
                               "message": f"net '{item}' is still split into "
                                          f"{len(remaining)} belt components"})
        if failed:
            warnings.extend(failed)

    # ------------------------------------------------------------------
    # Back-pressured surplus: the virtual terminal was used only to keep the
    # routing tree/corridors identical to sink mode.  Remove its terminal ref and
    # prune the leaf branch back to the first junction/stub; the remaining belt
    # simply fills up.  Pure-surplus nets become source-only and are marked with
    # policy="surplus_backpressure" so connectivity validation allows them.
    # ------------------------------------------------------------------
    if virtual_sinks:
        dirs4 = ((1, 0), (-1, 0), (0, 1), (0, -1))
        for n in nets:
            vts = virtual_sinks.get(n.item)
            if not vts:
                continue
            tile_entity: dict[tuple[int, int], Entity] = {}
            for e in list(entities) + new_entities:
                if e.kind == "belt" and e.net_id == n.net_id:
                    tile_entity[(e.x, e.y)] = e
            net_tiles = {(int(t[0]), int(t[1])) for t in n.tiles} | set(tile_entity)
            removable = {
                (e.x, e.y) for e in new_entities
                if e.kind == "belt" and e.net_id == n.net_id
                and not (e.extra or {}).get("underground")
                and not str((e.extra or {}).get("role", "")).endswith("_stub")
            }
            virtual_tiles = {(t.x, t.y) for t in vts}
            # Never prune a tile that is a real consumer/source port or that
            # lies on the only path to one: a back-pressured surplus tail may
            # share a straight lane with the real sink, and removing it would
            # strand the consumer (compact collinear rows hit this).
            protected: set[tuple[int, int]] = {
                (s.x, s.y) for s in n.sinks if (s.x, s.y) not in virtual_tiles}
            if n.source is not None:
                protected.add((n.source.x, n.source.y))
            removed: set[tuple[int, int]] = set()

            def neighbours(t: tuple[int, int], net_tiles: set[tuple[int, int]],
                           removed: set[tuple[int, int]],
                           vt_set: set[tuple[int, int]] = virtual_tiles,
                           ) -> list[tuple[int, int]]:
                out = []
                for dx, dy in dirs4:
                    nb = (t[0] + dx, t[1] + dy)
                    if nb in net_tiles and nb not in removed and nb not in vt_set:
                        out.append(nb)
                return out

            for vt in vts:
                net_tiles.discard((vt.x, vt.y))
                cur = (vt.x - 1, vt.y)  # consumer apron (terminal direction is E)
                while cur in removable and cur not in removed:
                    if cur in protected:
                        break
                    nb = neighbours(cur, net_tiles, removed)
                    if len(nb) != 1:
                        break
                    removed.add(cur)
                    net_tiles.discard(cur)
                    cur = nb[0]
            if removed:
                new_entities[:] = [
                    e for e in new_entities
                    if not (e.kind == "belt" and e.net_id == n.net_id
                            and (e.x, e.y) in removed)
                ]
            n.sinks = [s for s in n.sinks if (s.x, s.y) not in virtual_tiles]
            n.tiles = [[x, y] for (x, y) in sorted(net_tiles)]
            if not n.sinks:
                n.policy = "surplus_backpressure"

    # Drop half-pairs (e.g. an entry that landed on a terminal tile).  Leaving
    # a dangling exit with pair metadata would be worse than a plain belt.
    pair_roles: dict[str, dict[str, Entity]] = defaultdict(dict)
    for e in list(entities) + new_entities:
        if e.kind == "belt" and e.extra.get("pair_id"):
            role = str(e.extra.get("underground") or "")
            pair_roles[str(e.extra["pair_id"])][role] = e
    for pid, roles in sorted(pair_roles.items()):
        if set(roles) == {"input", "output"}:
            inp, outp = roles["input"], roles["output"]
            in_role = str((inp.extra or {}).get("role") or "")
            out_role = str((outp.extra or {}).get("role") or "")
            if in_role == "input_stub" and out_role != "input_stub":
                # The tunnel was built against flow: its input ended on a
                # consumer stub.  Swap the endpoint roles/direction.
                inp.extra["underground"] = "output"
                outp.extra["underground"] = "input"
                d = OPP.get(int(inp.direction), 4)
                inp.direction = d
                outp.direction = d
            continue
        for e in roles.values():
            e.extra.pop("underground", None)
            e.extra.pop("pair_id", None)
            e.extra.pop("pair_dist", None)
        warnings.append({"code": "underground_pair_dropped", "severity": "error",
                         "pair": pid,
                         "message": f"underground pair {pid} lost an endpoint; kept as plain belt"})
    enforce_front_entries(list(entities) + new_entities)
    annotate_underground_entries(list(entities) + new_entities)
    return new_entities, nets, warnings


def _belt_net_components(entities: list[Entity], net: Net,
                         remove: set[tuple[int, int]] | None = None,
                         add: set[tuple[int, int]] | None = None) -> int:
    """Component count of a belt net, optionally with tiles swapped out/in.

    Used as a pre-flight guard before a through-output fold: the fold must not
    turn a connected net into a split one.  Mirrors the validator's undirected
    union-find (belt/splitter footprint cells, underground pairs, net refs).
    """
    remove = remove or set()
    add = add or set()
    tiles: set[tuple[int, int]] = set()
    pairs: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for e in entities:
        if e.kind not in ("belt", "splitter") or e.net_id != net.net_id:
            continue
        cells = list(footprint_cells(e.x, e.y, e.width, e.height))
        if any(c in remove for c in cells):
            continue
        tiles.update(cells)
        if e.kind == "belt" and (e.extra or {}).get("pair_id"):
            pairs[str(e.extra["pair_id"])].append((e.x, e.y))
    tiles = (tiles - remove) | add
    refs: list[tuple[int, int]] = []
    if net.source is not None:
        refs.append((net.source.x, net.source.y))
    refs.extend((s.x, s.y) for s in net.sinks)
    nodes = tiles | set(refs)
    if not nodes:
        return 0
    parent: dict[tuple[int, int], tuple[int, int]] = {t: t for t in nodes}

    def find(a: tuple[int, int]) -> tuple[int, int]:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a: tuple[int, int], b: tuple[int, int]) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    for t in tiles:
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nb = (t[0] + dx, t[1] + dy)
            if nb in tiles:
                union(t, nb)
    for pts in pairs.values():
        if len(pts) == 2 and pts[0] in nodes and pts[1] in nodes:
            union(pts[0], pts[1])
    for r in refs:
        if r in tiles:
            continue
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nb = (r[0] + dx, r[1] + dy)
            if nb in tiles:
                union(r, nb)
    return len({find(t) for t in nodes})


def fold_through_inputs_v2(entities: list[Entity], nets: list[Net], blocks,
                           cfg: Config, reg: Registry
                           ) -> tuple[list[Entity], list[dict]]:
    """Fold a consumer row onto the port row using length-2 tunnels under the
    foreign flat belts that sit between the ports.

    Pattern (B1 y=0): ports ``p = 13,16,19,...`` on the row, a foreign flat belt
    at ``p-1`` (12,15,...).  Build ``p-2 -> p`` tunnels (interior ``p-1`` under
    the foreign belt), so the output lands exactly on the port tile and the
    inserter picks straight off the bus.  The bus is fed by the same-net belt at
    ``p0-3`` (the already-fed ``(10,0)``).
    """
    warnings: list[dict] = []
    if cfg.place.through_inputs != "auto":
        return entities, warnings
    net_by_id = {n.net_id: n for n in nets if n.kind == "belt"}
    belt_map: dict[tuple[int, int], Entity] = {
        (e.x, e.y): e for e in entities if e.kind == "belt"}
    ent_at = {(e.x, e.y): e for e in entities}
    # all pair endpoints + interiors of every net (cannot stack tunnels there)
    pair_tiles: set[tuple[int, int]] = set()
    by_pair: dict[str, dict[str, Entity]] = defaultdict(dict)
    for e in entities:
        pid = (e.extra or {}).get("pair_id")
        if pid and e.kind == "belt":
            role = (e.extra or {}).get("underground")
            if role in ("input", "output"):
                by_pair[str(pid)][str(role)] = e
                pair_tiles.add((e.x, e.y))
    for r in by_pair.values():
        inp, outp = r.get("input"), r.get("output")
        if inp is None or outp is None:
            continue
        dx, dy = DIRS.get(int(inp.direction), (0, 0))
        dist = max(abs(outp.x - inp.x), abs(outp.y - inp.y)) - 1
        for s in range(1, max(0, dist) + 1):
            pair_tiles.add((inp.x + dx * s, inp.y + dy * s))

    # group unfed N-side input stubs by (item, row)
    groups: dict[tuple[str, int], list[Entity]] = defaultdict(list)
    for e in belt_map.values():
        if str((e.extra or {}).get("role") or "") != "input_stub":
            continue
        if int(e.direction) != 8:
            continue
        feeder = belt_map.get((e.x, e.y - 1))
        if (feeder is not None and feeder.net_id == e.net_id
                and int(feeder.direction) == 8):
            continue
        groups[(e.item or "", e.y)].append(e)

    for key in sorted(groups):
        item, py = key
        net_id = f"net:{item}"
        net = net_by_id.get(net_id)
        if net is None:
            continue
        stubs = sorted(groups[key], key=lambda e: e.x)
        ports = [e.x for e in stubs]
        if len(ports) < 1:
            continue
        for flowd in (4, 12):
            step = 1 if flowd == 4 else -1
            ordered = ports if step == 1 else sorted(ports, reverse=True)
            if len(ordered) > 1 and any(
                    ordered[i + 1] - ordered[i] != 3 * step
                    for i in range(len(ordered) - 1)):
                continue
            feeder = belt_map.get((ordered[0] - 3 * step, py))
            if feeder is None or feeder.net_id != net_id:
                continue
            fx = feeder.extra or {}
            if fx.get("underground") or fx.get("pair_id"):
                continue
            ok = True
            for p in ordered:
                int_t = (p - step, py)
                in_t = (p - 2 * step, py)
                if int_t in pair_tiles:
                    ok = False
                    break
                ie = belt_map.get(int_t)
                if ie is not None and ie.net_id == net_id:
                    ok = False
                    break
                ie2 = ent_at.get(int_t)
                if ie2 is not None and ie2.kind != "belt":
                    ok = False
                    break
                if ent_at.get(in_t) is not None:
                    ok = False
                    break
            if not ok:
                continue
            before = _belt_net_components(entities, net)
            remove_ids = {e.entity_id for e in stubs}
            new_entities: list[Entity] = []
            for p in ordered:
                pid = f"ti2:{item}:{py}:{p}"
                new_entities.append(Entity(
                    entity_id=f"belt:{item}:{p - 2 * step}:{py}", name=feeder.name,
                    kind="belt", x=p - 2 * step, y=py, width=1, height=1,
                    direction=flowd, layer="belts", item=item, net_id=net_id,
                    electric=False,
                    extra={"underground": "input", "pair_id": pid, "pair_dist": 1,
                           "through_input": True}))
                new_entities.append(Entity(
                    entity_id=f"belt:{item}:{p}:{py}", name=feeder.name,
                    kind="belt", x=p, y=py, width=1, height=1,
                    direction=flowd, layer="belts", item=item, net_id=net_id,
                    electric=False,
                    extra={"underground": "output", "pair_id": pid, "pair_dist": 1,
                           "through_input": True}))
            # feeder becomes a plain bus belt heading into the first tunnel
            feeder.direction = flowd
            fxb = feeder.extra or {}
            if str(fxb.get("role") or "") == "input_stub":
                feeder.extra["role"] = "through_input"
                feeder.extra["through_input"] = True
            trial = [e for e in entities if e.entity_id not in remove_ids] + new_entities
            after = _belt_net_components(trial, net)
            if after > before:
                continue
            entities = trial
            warnings.append({
                "code": "through_input_v2", "severity": "info", "item": item,
                "ports": len(ordered), "row_y": py,
                "message": f"'{item}': {len(ordered)} port(s) fed by y={py} bus via "
                           f"length-2 tunnels (x {ordered[0]}..{ordered[-1]})"})
            break
    return entities, warnings


def fold_through_inputs(entities: list[Entity], nets: list[Net], blocks,
                        cfg: Config, reg: Registry
                        ) -> tuple[list[Entity], list[dict]]:
    """Fold a parallel input bus onto the port row ("through inputs").

    Consumer stubs on a machine row are not fed when the item bus runs one row
    away: the stub points into the machine while the bus moves along the row.
    For each group of *unfed* input stubs of one item on a N/S edge, if the
    one-row-away neighbour is a straight same-net bus (surface belts and
    underground pairs) the whole bus segment is shifted onto the port row and
    the stubs are removed; the inserter then picks straight off the bus.  The
    shift is a pure ``±1`` row translation: pair endpoints move together and
    their interiors land on the other net's stubs (a tunnel passing under a
    foreign belt is legal).  A connectivity guard rejects any shift that would
    split the net, leaving the stubs in place (deterministic fallback).
    """
    warnings: list[dict] = []
    if cfg.place.through_inputs != "auto":
        return entities, warnings
    net_by_id = {n.net_id: n for n in nets if n.kind == "belt"}

    # collect unfed input stubs, grouped by (item, port row, direction)
    ent_at0 = {(e.x, e.y): e for e in entities if e.kind == "belt"}
    groups: dict[tuple[str, int, int], list[tuple[int, Entity]]] = defaultdict(list)
    for b in blocks:
        for p in b.ports:
            if p.kind != "item" or p.role != "input" or p.side not in ("N", "S"):
                continue
            d = int(p.direction)
            if d not in (0, 8):
                continue
            e = ent_at0.get((p.x, p.y))
            if e is None or e.kind != "belt" or e.item != p.item:
                continue
            if e.net_id != f"net:{p.item}":
                continue
            if str((e.extra or {}).get("role") or "") != "input_stub":
                continue
            dx, dy = DIRS[d]
            feeder = ent_at0.get((p.x - dx, p.y - dy))
            if (feeder is not None and feeder.net_id == e.net_id
                    and int(feeder.direction) == d):
                continue  # already front-fed
            groups[(p.item, p.y, d)].append((p.x, e))

    folded_nets: set[str] = set()

    def fallback(item: str, py: int, reason: str, span=None) -> None:
        w: dict = {"code": "through_input_fallback", "severity": "info",
                   "item": item, "row_y": py, "reason": reason,
                   "message": f"'{item}': through input kept as a stub "
                              f"(row y={py}): {reason}"}
        if span is not None:
            w["row"] = [span[0], py, span[1]]
        warnings.append(w)

    for key in sorted(groups):
        item, py, d = key
        net_id = f"net:{item}"
        net = net_by_id.get(net_id)
        if net is None:
            fallback(item, py, "no belt net", (min(x for x, _ in groups[key]),
                                                    max(x for x, _ in groups[key])))
            continue
        dx, dy = DIRS[d]
        bus_y = py - dy
        row_ents = sorted(
            [e for e in entities if e.kind == "belt" and e.net_id == net_id
             and e.y == bus_y and int(e.direction) in (4, 12)], key=lambda e: e.x)
        dirs_present = {int(e.direction) for e in row_ents}
        if len(dirs_present) != 1:
            fallback(item, py, f"bus row y={bus_y} is not a straight E/W run")
            continue
        row_dir = next(iter(dirs_present))
        row_by_x = {e.x: e for e in row_ents}
        # pair endpoints on the bus row
        pid_map: dict[str, list[Entity]] = defaultdict(list)
        for e in row_ents:
            if e.extra.get("underground") in ("input", "output") and e.extra.get("pair_id"):
                pid_map[str(e.extra["pair_id"])].append(e)
        pairs: list[tuple[int, int]] = []
        for _pid, es in pid_map.items():
            xs2 = sorted(e.x for e in es)
            if len(xs2) == 2:
                pairs.append((xs2[0], xs2[1]))
        interior_x: set[int] = set()
        for a, b in pairs:
            interior_x.update(range(a + 1, b))
        uxs = [x for x, _ in groups[key]]
        lo, hi = min(uxs), max(uxs)
        covered = set(row_by_x) | interior_x
        for x in range(lo, hi + 1):
            if x not in covered:
                break
        else:
            while lo - 1 in covered:
                lo -= 1
            while hi + 1 in covered:
                hi += 1
        gap = next((x for x in range(min(uxs), max(uxs) + 1)
                    if x not in covered), None)
        if gap is not None:
            fallback(item, py, f"bus row y={bus_y} has a gap at x={gap}", (lo, hi))
            continue
        if not set(uxs) <= set(row_by_x):
            fallback(item, py, "an unfed port has no bus tile directly above", (lo, hi))
            continue

        ent_at = {(e.x, e.y): e for e in entities}
        shift_ents = [row_by_x[x] for x in sorted(row_by_x) if lo <= x <= hi]
        remove_ids = {e.entity_id for x, e in groups[key] if lo <= x <= hi}
        bad = ""
        for e in shift_ents:
            tgt = ent_at.get((e.x, py))
            if tgt is not None and tgt.entity_id not in remove_ids:
                bad = f"port-row tile {(e.x, py)} occupied by {tgt.kind}"
                break
        if not bad:
            for a, b in pairs:
                if a >= lo and b <= hi:
                    for x in range(a + 1, b):
                        tgt = ent_at.get((x, py))
                        if (tgt is not None and tgt.kind == "belt"
                                and tgt.net_id == net_id
                                and tgt.entity_id not in remove_ids):
                            bad = f"same-net belt at shifted tunnel interior {(x, py)}"
                            break
                if bad:
                    break
        if bad:
            fallback(item, py, bad, (lo, hi))
            continue

        # An underground interior may not sit on another pair's endpoint (two
        # tunnel structures would share a tile).
        endpoint_tiles = {(e.x, e.y) for e in entities
                          if e.kind == "belt" and e.extra.get("pair_id")}
        for a, b in pairs:
            if not (a >= lo and b <= hi):
                continue
            for x in range(a + 1, b):
                if (x, py) in endpoint_tiles and (x, py) not in {(e.x, e.y) for e in shift_ents}:
                    bad = f"shifted tunnel would cross a foreign tunnel endpoint at {(x, py)}"
                    break
            if bad:
                break
        if bad:
            fallback(item, py, bad, (lo, hi))
            continue

        # A plain bus tile fed from a perpendicular (off-row) same-net belt is
        # an inlet: keep it as a turn into the shifted row instead of moving it.
        inlets: list[Entity] = []
        for e in shift_ents:
            if e.extra.get("underground") or e.extra.get("pair_id"):
                continue
            for nd in (0, 8):
                ndx, ndy = DIRS[nd]
                nb = ent_at.get((e.x - ndx, e.y - ndy))
                if (nb is not None and nb.kind == "belt" and nb.net_id == net_id
                        and int(nb.direction) == nd):
                    inlets.append(e)
                    break
        if any(e.x not in (lo, hi) for e in inlets):
            fallback(item, py, "inlet inside the bus row", (lo, hi))
            continue
        inlet_ids = {e.entity_id for e in inlets}

        moved: list[Entity] = []
        for e in shift_ents:
            if e.entity_id in inlet_ids:
                continue
            nextra = dict(e.extra)
            moved.append(Entity(
                entity_id=f"belt:{item}:{e.x}:{py}", name=e.name, kind="belt",
                x=e.x, y=py, width=1, height=1, direction=row_dir, layer="belts",
                item=item, net_id=net_id, flow=e.flow, electric=False, extra=nextra))
        for e in inlets:
            moved.append(Entity(
                entity_id=f"belt:{item}:{e.x}:{py}", name=e.name, kind="belt",
                x=e.x, y=py, width=1, height=1, direction=row_dir, layer="belts",
                item=item, net_id=net_id, flow=None, electric=False,
                extra={"through_input": True, "role": "through_input"}))
        for m in moved:
            if not m.extra.get("underground") and not m.extra.get("pair_id"):
                m.extra.setdefault("through_input", True)
                if not m.extra.get("role"):
                    m.extra["role"] = "through_input"

        remove_ids |= {e.entity_id for e in shift_ents if e.entity_id not in inlet_ids}
        new_entities = [e for e in entities if e.entity_id not in remove_ids]
        for e in new_entities:
            if e.entity_id in inlet_ids:
                e.direction = d  # turn the inlet down/up into the shifted row
        new_entities.extend(moved)

        before = _belt_net_components(entities, net)
        after = _belt_net_components(new_entities, net)
        if after > before:
            fallback(item, py, f"fold would split net {item} "
                               f"({before}->{after} components)", (lo, hi))
            continue

        entities = new_entities
        folded_nets.add(net_id)
        warnings.append({
            "code": "through_input", "severity": "info", "item": item,
            "ports": len(groups[key]), "row": [lo, py, hi], "row_y": py,
            "message": f"'{item}': {len(groups[key])} input(s) pick directly from "
                       f"the bus at y={py} (x {lo}..{hi})",
        })

    if folded_nets:
        for n in nets:
            if n.net_id not in folded_nets:
                continue
            tiles = sorted({(e.x, e.y) for e in entities
                            if e.kind == "belt" and e.net_id == n.net_id})
            n.tiles = [[x, y] for x, y in tiles]
    return entities, warnings


def fold_through_outputs(entities: list[Entity], nets: list[Net], blocks,
                         cfg: Config, reg: Registry
                         ) -> tuple[list[Entity], list[dict]]:
    """Fold one-tile output stubs into a parallel transit row.

    A group of output ports of one item on the same N/S edge is folded when the
    main belt run one row beyond the port row is a straight, continuous,
    same-net run in the row direction, the port row has no foreign entities
    between the ports, and the run does not continue straight past the group
    (a perpendicular end turn may instead lead into the port row).  The stub is
    then removed and the bus is shifted onto the port row; the inserter
    side-loads directly onto the transit belt.  Everything else keeps the old
    stub (deterministic fallback, no errors).
    """
    warnings: list[dict] = []
    if cfg.place.through_outputs != "auto":
        return entities, warnings
    net_by_id = {n.net_id: n for n in nets if n.kind == "belt"}
    max_util = float(cfg.route.output_side_load_max_util)
    ent_at0: dict[tuple[int, int], Entity] = {(e.x, e.y): e for e in entities}
    # Blocks mark structural candidates; only a successful fold keeps the flag.
    for b in blocks:
        for p in b.ports:
            if p.kind == "item" and p.role == "output" and p.side in ("N", "S"):
                p.through = False

    def fallback(item: str, py: int, reason: str, span: tuple[int, int] | None = None) -> dict:
        w: dict = {"code": "through_output_fallback", "severity": "info",
                   "item": item, "row_y": py, "reason": reason,
                   "message": f"'{item}': through output kept as a stub "
                              f"(row y={py}): {reason}"}
        if span is not None:
            w["row"] = [span[0], py, span[1]]
        return w

    # Group output ports by (item, port row, drop direction).  Only N/S output
    # rows are folded: they are the geometry where the transit bus is a
    # parallel one-row neighbour.
    groups: dict[tuple[str, int, int], list[tuple[int, Port]]] = defaultdict(list)
    for b in blocks:
        for p in b.ports:
            if p.kind != "item" or p.role != "output":
                continue
            if p.side not in ("N", "S") or p.direction not in (0, 8):
                continue
            e = ent_at0.get((p.x, p.y))
            if e is None or e.kind != "belt":
                continue
            if str((e.extra or {}).get("role") or "") != "output_stub":
                continue
            if e.item != p.item:
                continue
            groups[(p.item, p.y, p.direction)].append((p.x, p))

    folded_nets: set[str] = set()
    for key in sorted(groups):
        item, py, drop_dir = key
        entries = sorted(groups[key], key=lambda t: t[0])
        net_id = f"net:{item}"
        net = net_by_id.get(net_id)
        if net is None:
            for x, _p in entries:
                warnings.append(fallback(item, py, "no belt net", (x, x)))
            continue

        ent_at: dict[tuple[int, int], Entity] = {(e.x, e.y): e for e in entities}
        port_map = {x: p for x, p in entries}
        xs = sorted(port_map)
        step_y = 1 if drop_dir == 8 else -1
        bus_y = py + step_y

        # A side-load only fits on a belt that is not already nearly full.
        bus_sample = next((ent_at.get((x, bus_y)) for x in xs
                           if ent_at.get((x, bus_y)) is not None), None)
        tier = reg.belts.get(bus_sample.name if bus_sample is not None else "")
        line_cap = tier.items_per_s if tier is not None else 0.0
        if line_cap > 0 and net.rate > max_util * line_cap + 1e-9:
            warnings.append({
                "code": "through_output_rate_exceeded", "severity": "warning",
                "item": item, "row": [xs[0], py, xs[-1]],
                "rate": round(net.rate, 6), "capacity": round(line_cap, 6),
                "message": f"'{item}': transit belt at {net.rate:.1f}/s is above "
                           f"{max_util:.2f}x{line_cap:.1f}/s; output stub kept",
            })
            continue

        def clean_dir(x: int, *, ent_at=ent_at, bus_y=bus_y,
                      net_id=net_id, item=item) -> int | None:
            e = ent_at.get((x, bus_y))
            if e is None or e.kind != "belt":
                return None
            if e.net_id != net_id or e.item != item:
                return None
            extra = e.extra or {}
            if extra.get("underground") or extra.get("pair_id"):
                return None
            if int(e.direction) not in (4, 12):
                return None
            return int(e.direction)

        # Maximal straight same-net runs of the transit row, extended to the
        # clean boundaries around the group's ports.  Each run folds as one
        # independent sub-segment.
        lo, hi = xs[0], xs[-1]
        while clean_dir(lo - 1) is not None:
            lo -= 1
        while clean_dir(hi + 1) is not None:
            hi += 1
        runs: list[tuple[int, int, int]] = []
        x = lo
        while x <= hi:
            d = clean_dir(x)
            if d is None:
                x += 1
                continue
            a = x
            while x + 1 <= hi and clean_dir(x + 1) == d:
                x += 1
            runs.append((a, x, d))
            x += 1

        covered: set[int] = set()
        for a, b, row_dir in runs:
            ports_in = [x for x in xs if a <= x <= b]
            if not ports_in:
                continue
            covered.update(ports_in)
            # A previous run may have added a port-row connector.
            ent_at = {(e.x, e.y): e for e in entities}
            reason = ""

            # 1) every port in the sub-run is still this group's output stub,
            # and every non-port tile of the port row is free.
            stubs: dict[int, Entity] = {}
            for x in range(a, b + 1):
                e = ent_at.get((x, py))
                if x in port_map:
                    if (e is None or e.kind != "belt" or e.item != item
                            or e.net_id != net_id
                            or str((e.extra or {}).get("role") or "") != "output_stub"):
                        reason = f"no output stub at {(x, py)}"
                        break
                    stubs[x] = e
                elif e is not None:
                    reason = f"port row tile {(x, py)} is occupied ({e.kind})"
                    break
            if reason:
                warnings.append(fallback(item, py, reason, (a, b)))
                continue

            # 2) no perpendicular same-net feed from the far row into the run
            for x in range(a, b + 1):
                e = ent_at.get((x, bus_y + step_y))
                if (e is not None and e.kind in ("belt", "splitter")
                        and e.net_id == net_id and int(e.direction) == OPP[drop_dir]):
                    reason = f"perpendicular feed into the run at {(x, bus_y + step_y)}"
                    break
            if reason:
                warnings.append(fallback(item, py, reason, (a, b)))
                continue

            # 3) both ends: a straight continuation is a hard stop, a
            # perpendicular turn into the row is bypassed, and a perpendicular
            # branch leaving the row gets a side-load connector on the free
            # port-row tile (downstream only).
            down = b + 1 if row_dir == 4 else a - 1
            connectors: list[tuple[int, int, int]] = []
            turns: list[tuple[int, int]] = []
            for bnd in (a - 1, b + 1):
                moved_end = (a if bnd < a else b, py)
                new = ent_at.get((bnd, py))
                if new is not None:
                    if new.kind in ("machine", "inserter", "splitter", "terminal"):
                        reason = f"port row neighbour {(bnd, py)} blocks the shifted row"
                        break
                    if new.kind == "belt":
                        if new.net_id == net_id and new.item == item:
                            if int(new.direction) == OPP[row_dir]:
                                reason = (f"port row neighbour {(bnd, py)} faces the "
                                          f"shifted row")
                                break
                        else:
                            dxn, dyn = DIRS[int(new.direction)]
                            if (bnd + dxn, py + dyn) == moved_end:
                                reason = (f"port row neighbour {(bnd, py)} feeds into "
                                          f"the shifted row")
                                break
                old = ent_at.get((bnd, bus_y))
                if old is None:
                    continue
                if old.kind == "splitter":
                    reason = f"splitter at {(bnd, bus_y)}"
                    break
                if not (old.kind == "belt" and old.net_id == net_id and old.item == item):
                    continue
                oextra = old.extra or {}
                if oextra.get("underground") or oextra.get("pair_id"):
                    reason = f"underground endpoint at {(bnd, bus_y)}"
                    break
                od = int(old.direction)
                if od == row_dir:
                    reason = f"transit row continues beyond the run at {(bnd, bus_y)}"
                    break
                if od == OPP[row_dir]:
                    reason = f"head-on transit belt at {(bnd, bus_y)}"
                    break
                if od == drop_dir:
                    # Perpendicular branch leaving the row.  Downstream it was
                    # fed only by this run: drop the connector into the free
                    # port-row tile.  Upstream leave it untouched.
                    if bnd == down:
                        if new is None:
                            connectors.append((bnd, py, drop_dir))
                        else:
                            reason = f"no free tile for the end turn at {(bnd, py)}"
                            break
                    continue
                # od == OPP[drop_dir]: a turn into the port row.  Delete it only
                # downstream, where the shifted run reaches the same
                # continuation tile directly.
                if bnd != down:
                    continue
                if (new is None or new.kind != "belt" or new.net_id != net_id
                        or str((new.extra or {}).get("role") or "").endswith("_stub")):
                    reason = (f"end turn at {(bnd, bus_y)} has no same-net "
                              f"transit belt in the row")
                    break
                neighbours = [
                    ent_at.get(n) for n in ((bnd + 1, bus_y), (bnd - 1, bus_y),
                                            (bnd, bus_y + 1), (bnd, bus_y - 1))
                ]
                if sum(1 for q in neighbours
                       if q is not None and q.kind in ("belt", "splitter")
                       and q.net_id == net_id) != 2:
                    reason = f"boundary tile {(bnd, bus_y)} is a junction"
                    break
                turns.append((bnd, bus_y))
            if reason:
                warnings.append(fallback(item, py, reason, (a, b)))
                continue

            # Connectivity guard: a fold must not split the net.  In particular
            # a straight run can be the only undirected bridge between two
            # consumer groups; the shifted row + end connector would then leave
            # the upstream group isolated.
            remove_tiles = {(x, py) for x in stubs}
            remove_tiles |= {(x, bus_y) for x in range(a, b + 1)}
            remove_tiles |= set(turns)
            add_tiles = {(x, py) for x in range(a, b + 1)}
            add_tiles |= {(cx, cy) for cx, cy, _d in connectors}
            before = _belt_net_components(entities, net)
            after = _belt_net_components(entities, net, remove_tiles, add_tiles)
            if after > before:
                reason = (f"fold would split net {item} "
                          f"({before}->{after} components)")
                warnings.append(fallback(item, py, reason, (a, b)))
                continue

            # 4) apply: drop the stubs, move the straight run onto the port row
            # and add/remove the end tiles.
            remove_ids = {stubs[x].entity_id for x in stubs}
            belt_name = ent_at[(a, bus_y)].name
            moved: list[Entity] = []
            for x in range(a, b + 1):
                old = ent_at[(x, bus_y)]
                remove_ids.add(old.entity_id)
                extra: dict = ({"through": True, "role": "through_output"}
                               if x in stubs else {})
                moved.append(Entity(
                    entity_id=f"belt:{item}:{x}:{py}", name=old.name, kind="belt",
                    x=x, y=py, width=1, height=1, direction=row_dir, layer="belts",
                    item=item, net_id=net_id, flow=old.flow, electric=False,
                    extra=extra,
                ))
            for cx, cy, cdir in connectors:
                moved.append(Entity(
                    entity_id=f"belt:{item}:{cx}:{cy}", name=belt_name, kind="belt",
                    x=cx, y=cy, width=1, height=1, direction=cdir, layer="belts",
                    item=item, net_id=net_id, electric=False, extra={},
                ))
            for tx, ty in turns:
                e = ent_at.get((tx, ty))
                if e is not None:
                    remove_ids.add(e.entity_id)
            entities = [e for e in entities if e.entity_id not in remove_ids]
            entities.extend(moved)
            for x in ports_in:
                port_map[x].through = True
            folded_nets.add(net_id)
            warnings.append({
                "code": "through_output", "severity": "info", "item": item,
                "ports": len(ports_in), "row": [a, py, b], "row_y": py,
                "message": f"'{item}': {len(ports_in)} output(s) drop directly onto "
                           f"the transit belt at y={py} (x {a}..{b})",
            })

        # Ports whose apron is not part of a straight sub-run keep their stub.
        for x in xs:
            if x not in covered:
                warnings.append(fallback(
                    item, py, "apron is not a straight same-net run", (x, x)))

    if folded_nets:
        for n in nets:
            if n.net_id not in folded_nets:
                continue
            tiles = sorted({(e.x, e.y) for e in entities
                            if e.kind == "belt" and e.net_id == n.net_id})
            n.tiles = [[x, y] for x, y in tiles]
    return entities, warnings


def repair_directed_branches(entities: list[Entity], nets: list[Net], reg: Registry,
                             prefer_reserved_boxes: bool = False
                             ) -> tuple[list[Entity], list[dict]]:
    """Insert a splitter at the *parent* of a fork (splitter-at-parent).

    A belt tile cannot branch.  When the oriented tree has a node ``n`` with two
    children ``n+d`` (straight) and ``n+perp`` (perpendicular), we place a
    straight splitter one tile upstream, on the parent ``p = n-d``, with
    footprint ``p`` + ``p+perp`` (dir ``d``).  Its two front outputs are exactly
    ``p+d = n`` (trunk continues) and ``p+d+perp = n+perp`` (the branch), so the
    split is geometrically valid and the branch is fed without a side-load.
    """
    warnings: list[dict] = []
    belt_by_tile: dict[tuple[int, int], Entity] = {}
    splitter_cells: dict[tuple[int, int], Entity] = {}
    occupied: set[tuple[int, int]] = set()
    for e in entities:
        if e.kind == "belt":
            belt_by_tile[(e.x, e.y)] = e
            occupied.add((e.x, e.y))
        elif e.kind == "splitter":
            for c in footprint_cells(e.x, e.y, e.width, e.height):
                splitter_cells[c] = e
                occupied.add(c)
        elif e.kind in ("machine", "inserter", "pipe", "pole", "terminal", "pump"):
            for c in footprint_cells(e.x, e.y, e.width, e.height):
                occupied.add(c)
    net_by_id = {n.net_id: n for n in nets if n.kind == "belt"}

    def fixed_lane(belt: Entity) -> bool:
        # The compact router already plans shared junction boxes. In the
        # general router, preserve block-local runs that serve parallel arms.
        return bool(not prefer_reserved_boxes and belt.block_id and belt.extra.get("lane"))

    def undirected_adj(net_id: str):
        tiles: set[tuple[int, int]] = set()
        adj: dict[tuple[int, int], set[tuple[int, int]]] = defaultdict(set)
        pair_pts: dict[str, list[tuple[int, int]]] = defaultdict(list)
        for t, e in belt_by_tile.items():
            if e.net_id != net_id:
                continue
            tiles.add(t)
            ex = e.extra or {}
            if ex.get("pair_id"):
                pair_pts[str(ex["pair_id"])].append(t)
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nb = (t[0] + dx, t[1] + dy)
                if nb in belt_by_tile and belt_by_tile[nb].net_id == net_id:
                    adj[t].add(nb)
        for pts in pair_pts.values():
            if len(pts) == 2:
                a, b = pts
                adj[a].add(b)
                adj[b].add(a)
        return tiles, adj

    for net_id, net in sorted(net_by_id.items()):
        tiles, adj = undirected_adj(net_id)
        if not tiles:
            continue
        seeds: set[tuple[int, int]] = set()
        if net.source is not None:
            s = (net.source.x, net.source.y)
            if s in tiles:
                seeds.add(s)
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                if (s[0] + dx, s[1] + dy) in tiles:
                    seeds.add((s[0] + dx, s[1] + dy))
        for t, e in belt_by_tile.items():
            if e.net_id != net_id:
                continue
            ex = e.extra or {}
            if str(ex.get("role") or "").endswith("output_stub") or ex.get("through"):
                seeds.add(t)
        if not seeds:
            continue
        dist: dict[tuple[int, int], int] = {s: 0 for s in seeds}
        parent: dict[tuple[int, int], tuple[int, int] | None] = {s: None for s in seeds}
        dq = deque(sorted(seeds))
        while dq:
            t = dq.popleft()
            for nb in sorted(adj.get(t, ())):
                if nb not in dist:
                    dist[nb] = dist[t] + 1
                    parent[nb] = t
                    dq.append(nb)
        children: dict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)
        for t, par in parent.items():
            if par is not None:
                children[par].append(t)
        for n in sorted(children):
            kids = sorted(children[n])
            if len(kids) != 2 or n in splitter_cells:
                continue
            par = parent.get(n)
            ne = belt_by_tile.get(n)
            if ne is None or (ne.extra or {}).get("underground") or (ne.extra or {}).get("pair_id"):
                continue
            bp = belt_by_tile.get(par) if par is not None else None
            d = direction_between(par, n) if par is not None else int(ne.direction)
            parent_ok = False
            if bp is not None and par not in splitter_cells:
                bex = bp.extra or {}
                if not (bex.get("underground") or bex.get("pair_id")
                        or str(bex.get("role") or "").endswith("_stub")
                        or bex.get("through") or fixed_lane(bp)):
                    parent_ok = True
            dx, dy = DIRS[d]
            straight = (n[0] + dx, n[1] + dy)
            perp_dirs = [4 if d in (0, 8) else 0, 12 if d in (0, 8) else 8]
            placed = False

            def _splitter_entity(ox, oy, w, h, dd, item_name,
                                 net_id=net_id, n=n, ne=ne,
                                 parent_ok=parent_ok):
                sp = Entity(
                    entity_id=f"splitter:{net_id}:{n[0]}:{n[1]}", name="splitter",
                    kind="splitter", x=ox, y=oy, width=w, height=h, direction=dd,
                    item=item_name, net_id=net_id, layer="belts",
                    extra={"belt": ne.name, "splitter_at_node": not parent_ok})
                smeta = reg.sprites.get("splitter") or {}
                sd = (smeta.get("directions") or {}).get(
                    {0: "north", 4: "east", 8: "south", 12: "west"}[dd])
                if sd:
                    sc = float(sd.get("scale", 0.5) or 0.5)
                    sp.extra["sprite_shift"] = [float(v) for v in (sd.get("shift") or [0, 0])]
                    sp.extra["sprite_size"] = [
                        float(sd.get("width", 160) or 160) * sc,
                        float(sd.get("height", 70) or 70) * sc]
                elif dd in SPLITTER_SPRITE:
                    fb = SPLITTER_SPRITE[dd]
                    sp.extra["sprite_shift"] = list(fb["shift"])
                    sp.extra["sprite_size"] = list(fb["size"])
                return sp

            kids_set = {tuple(k) for k in kids}
            if parent_ok and prefer_reserved_boxes and par is not None:
                # Pre-planned junction box: the parent box (par, par+perp)
                # works only if par+perp is already a belt; otherwise a later
                # row-gapfill would place a belt on the splitter cell (overlap).
                # Prefer the node box {n, n+perp} when its two cells are real
                # belts and both back inputs are real belts.
                for pd in perp_dirs:
                    px, py = DIRS[pd]
                    branch = (n[0] + px, n[1] + py)
                    if branch not in kids_set or straight not in kids_set:
                        continue
                    f = (par[0] + px, par[1] + py)
                    if f in belt_by_tile:
                        continue  # parent box uses real belts: keep it
                    # Only an *internal* gap on the row can be filled later by
                    # orient_folded_rows (which would overlap the splitter).
                    # A free tile at the row end is safe.
                    rax, ray = (1, 0) if d in (4, 12) else (0, 1)
                    lft = (f[0] - rax, f[1] - ray)
                    rgt = (f[0] + rax, f[1] + ray)
                    def _net_tile(q: tuple[int, int], net_id: str = net_id) -> bool:
                        qe = belt_by_tile.get(q)
                        if qe is not None:
                            return qe.net_id == net_id
                        se = splitter_cells.get(q)
                        return se is not None and se.net_id == net_id
                    if not (_net_tile(lft) and _net_tile(rgt)):
                        continue
                    if n not in belt_by_tile or branch not in belt_by_tile:
                        continue
                    bn = belt_by_tile[branch]
                    bex = bn.extra or {}
                    if (bex.get("underground") or bex.get("pair_id")
                            or str(bex.get("role") or "").endswith("_stub")
                            or bex.get("through")):
                        continue
                    b2 = (branch[0] + dx, branch[1] + dy)
                    e2 = belt_by_tile.get(b2)
                    if (e2 is None or e2.net_id != net_id
                            or (e2.extra or {}).get("underground")
                            or (e2.extra or {}).get("pair_id")):
                        continue
                    if straight not in belt_by_tile:
                        continue
                    back1 = (n[0] - dx, n[1] - dy)
                    back2 = (branch[0] - dx, branch[1] - dy)
                    b1e = belt_by_tile.get(back1)
                    if b1e is None or b1e.net_id != net_id:
                        continue
                    # One back lane may be empty (a splitter accepts a single
                    # input lane); a later row gapfill can still feed the other
                    # lane.  Only a solid (non-belt) tile there is a conflict.
                    if back2 in occupied and back2 not in belt_by_tile:
                        continue
                    if d in (4, 12):
                        ox, oy = (n[0], min(n[1], branch[1]))
                        w, h = 1, 2
                    else:
                        ox, oy = (min(n[0], branch[0]), n[1])
                        w, h = 2, 1
                    cells = set(footprint_cells(ox, oy, w, h))
                    if any(c in occupied and c not in (n, branch) for c in cells):
                        continue
                    sp = _splitter_entity(ox, oy, w, h, d, ne.item or "")
                    sp.extra["splitter_at_node"] = True
                    entities = [e for e in entities if e is not ne and e is not bn]
                    entities.append(sp)
                    del belt_by_tile[n]
                    del belt_by_tile[branch]
                    occupied.discard(n)
                    occupied.discard(branch)
                    for c in cells:
                        occupied.add(c)
                        splitter_cells[c] = sp
                    e2.direction = direction_between(branch, b2)
                    placed = True
                    warnings.append({
                        "code": "splitter_node_box", "severity": "info",
                        "net": net_id, "tile": [n[0], n[1]],
                        "message": f"reserved node-box splitter at {n} for fork -> "
                                   f"{straight}/{b2}"})
                    break
                if placed:
                    continue

            if not parent_ok:
                nex = ne.extra or {}
                if (str(nex.get("role") or "").endswith("_stub")
                        or nex.get("through") or fixed_lane(ne)):
                    # A producer stub / through port is a source belt: covering
                    # it with a splitter would leave the inserter with no belt.
                    continue
                # Node box: the parent is a through lane anchor / tunnel endpoint
                # and cannot hold a splitter.  Put the 2×2 junction box on the
                # fork node itself, footprint {n, n+perp}; its outputs are
                # n+d (trunk) and n+perp+d (the branch, shifted one tile).
                for pd in perp_dirs:
                    px, py = DIRS[pd]
                    branch = (n[0] + px, n[1] + py)
                    if branch not in [tuple(k) for k in kids]:
                        continue
                    if straight not in [tuple(k) for k in kids]:
                        continue
                    bf = belt_by_tile.get(branch)
                    if bf is None or bf.net_id != net_id:
                        continue
                    bex = bf.extra or {}
                    if bex.get("underground") or bex.get("pair_id") or fixed_lane(bf):
                        continue
                    b2 = (branch[0] + dx, branch[1] + dy)
                    e2 = belt_by_tile.get(b2)
                    if e2 is None or e2.net_id != net_id \
                            or (e2.extra or {}).get("underground") \
                            or (e2.extra or {}).get("pair_id"):
                        continue
                    if d in (4, 12):
                        ox, oy = (n[0], min(n[1], branch[1]))
                        w, h = 1, 2
                    else:
                        ox, oy = (min(n[0], branch[0]), n[1])
                        w, h = 2, 1
                    for c in footprint_cells(ox, oy, w, h):
                        if c in occupied and c not in (n, branch):
                            break
                    else:
                        sp = _splitter_entity(ox, oy, w, h, d, ne.item or "")
                        entities = [e for e in entities if e is not ne and e is not bf]
                        entities.append(sp)
                        del belt_by_tile[n]
                        del belt_by_tile[branch]
                        occupied.discard(n)
                        occupied.discard(branch)
                        for c in footprint_cells(ox, oy, w, h):
                            occupied.add(c)
                            splitter_cells[c] = sp
                        # The branch resumes on the splitter's outer output.
                        e2.direction = direction_between(branch, b2)
                        placed = True
                        warnings.append({
                            "code": "splitter_node_box", "severity": "info",
                            "net": net_id, "tile": [n[0], n[1]],
                            "message": f"node-box splitter at {n} for fork -> "
                                       f"{straight}/{b2}"})
                        break
                if placed:
                    continue
                # No valid node box; the parent-based path needs a real belt
                # parent, so a through/tunnel parent cannot host it.
                continue
            if par is None or bp is None:
                continue
            for pd in perp_dirs:
                px, py = DIRS[pd]
                branch = (n[0] + px, n[1] + py)
                if branch not in [tuple(k) for k in kids]:
                    continue
                if straight not in [tuple(k) for k in kids]:
                    continue
                f = (par[0] + px, par[1] + py)
                if f in occupied:
                    continue  # keep the other splitter lane free (no overlap)
                # the trunk must feed par from behind
                if (par[0] - dx, par[1] - dy) not in belt_by_tile:
                    continue
                # both splitter outputs must land on same-net belts (straight/branch)
                if straight not in belt_by_tile or branch not in belt_by_tile:
                    continue
                if (belt_by_tile[straight].net_id != net_id
                        or belt_by_tile[branch].net_id != net_id):
                    continue
                if d in (4, 12):
                    ox, oy = (par[0], min(par[1], f[1]))
                    w, h = 1, 2
                else:
                    ox, oy = (min(par[0], f[0]), par[1])
                    w, h = 2, 1
                sp = Entity(
                    entity_id=f"splitter:{net_id}:{par[0]}:{par[1]}", name="splitter",
                    kind="splitter", x=ox, y=oy, width=w, height=h, direction=d,
                    item=bp.item, net_id=net_id, layer="belts",
                    extra={"belt": bp.name, "splitter_at_parent": True})
                smeta = reg.sprites.get("splitter") or {}
                sd = (smeta.get("directions") or {}).get(
                    {0: "north", 4: "east", 8: "south", 12: "west"}[d])
                if sd:
                    sc = float(sd.get("scale", 0.5) or 0.5)
                    sp.extra["sprite_shift"] = [float(v) for v in (sd.get("shift") or [0, 0])]
                    sp.extra["sprite_size"] = [
                        float(sd.get("width", 160) or 160) * sc,
                        float(sd.get("height", 70) or 70) * sc]
                elif d in SPLITTER_SPRITE:
                    fb = SPLITTER_SPRITE[d]
                    sp.extra["sprite_shift"] = list(fb["shift"])
                    sp.extra["sprite_size"] = list(fb["size"])
                entities = [e for e in entities if e is not bp]
                entities.append(sp)
                # trunk tile n continues straight
                ne.direction = d
                # The branch child is now fed by the splitter, so a former
                # front-fed input_stub role no longer applies.
                if branch in belt_by_tile:
                    be = belt_by_tile[branch]
                    if str((be.extra or {}).get("role") or "") == "input_stub":
                        be.extra["role"] = "through_input"
                        be.extra["through_input"] = True
                for c in footprint_cells(ox, oy, w, h):
                    occupied.add(c)
                    splitter_cells[c] = sp
                del belt_by_tile[par]
                occupied.discard(par)
                placed = True
                warnings.append({
                    "code": "splitter_at_parent", "severity": "info", "net": net_id,
                    "tile": [par[0], par[1]],
                    "message": f"splitter at parent {par} for fork {n} -> "
                               f"{straight}/{branch}"})
                break
            if placed:
                continue
    return entities, warnings


def fix_counter_flows(entities: list[Entity], nets: list[Net]) -> list[dict]:
    """Resolve head-on belt pairs (A->B and B->A) by turning the farther-from-sink
    belt toward a neighbour that leads to a sink.  Directions change only."""
    warnings: list[dict] = []
    belt_map: dict[tuple[int, int], Entity] = {
        (e.x, e.y): e for e in entities if e.kind == "belt"}
    splitter_cells: dict[tuple[int, int], Entity] = {}
    tile_ent: dict[tuple[int, int], Entity] = dict(belt_map)
    for e in entities:
        if e.kind == "splitter":
            for c in footprint_cells(e.x, e.y, e.width, e.height):
                splitter_cells[c] = e
                tile_ent[c] = e
    pairs: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for t, e in belt_map.items():
        pid = (e.extra or {}).get("pair_id")
        if pid:
            pairs[str(pid)].append(t)
    adj: dict[tuple[int, int], set[tuple[int, int]]] = defaultdict(set)
    for t, e in tile_ent.items():
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nb = (t[0] + dx, t[1] + dy)
            if nb in tile_ent and tile_ent[nb].net_id == e.net_id:
                adj[t].add(nb)
    for pts in pairs.values():
        if len(pts) == 2:
            adj[pts[0]].add(pts[1])
            adj[pts[1]].add(pts[0])
    surplus = {n.net_id for n in nets if n.policy == "surplus_backpressure"}
    for net in nets:
        if net.kind != "belt" or net.net_id in surplus:
            continue
        sinks = [(s.x, s.y) for s in net.sinks]
        dist: dict[tuple[int, int], int] = {}
        dq: deque[tuple[int, int]] = deque()
        for s in sinks:
            if s in tile_ent:
                dist[s] = 0
                dq.append(s)
        while dq:
            t = dq.popleft()
            for nb in adj.get(t, ()):
                if nb not in dist:
                    dist[nb] = dist[t] + 1
                    dq.append(nb)
        if not dist:
            continue
        seen: set[tuple[int, int]] = set()
        for t in sorted(belt_map):
            e = belt_map[t]
            if e.net_id != net.net_id or t in seen:
                continue
            dx, dy = DIRS.get(int(e.direction) % 16, (0, 0))
            f = (t[0] + dx, t[1] + dy)
            fe = belt_map.get(f)
            if fe is None or fe.net_id != net.net_id:
                continue
            fdx, fdy = DIRS.get(int(fe.direction) % 16, (0, 0))
            if (f[0] + fdx, f[1] + fdy) != t:
                continue  # not head-on
            seen.add(t)
            seen.add(f)
            # flip the belt farther from a sink
            a, b = t, f
            if dist.get(a, 10 ** 9) < dist.get(b, 10 ** 9):
                a, b = b, a
            e2 = belt_map[b]
            best = None
            for nb in sorted(adj.get(b, ())):
                if nb == a or nb in splitter_cells:
                    continue
                if dist.get(nb, 10 ** 9) < (dist.get(best, 10 ** 9) if best else 10 ** 9):
                    ne = belt_map.get(nb)
                    if ne is None:
                        continue
                    ndx, ndy = DIRS.get(int(ne.direction) % 16, (0, 0))
                    if (nb[0] + ndx, nb[1] + ndy) == b:
                        continue  # would stay head-on
                    best = nb
            if best is not None:
                e2.direction = direction_between(b, best)
                warnings.append({
                    "code": "counter_flow_fixed", "severity": "info",
                    "net": e.net_id, "tile": [b[0], b[1]],
                    "message": f"counter-flow at {a}<->{b}: turned {b} toward {best}"})
    return warnings


def prune_dead_tails(entities: list[Entity], nets: list[Net]) -> tuple[list[Entity], list[dict]]:
    """Remove surplus transport tails that would run into empty ground.

    The router can overshoot the last sink (a plain belt or an underground pair
    ending in nothing).  Repeatedly drop such a pair and then walk the dead-end
    belt chain back until it joins a live belt.  Only cells that raise
    ``underground_exit_dead``/``dead_end_belt`` are touched; sinks, stubs, lanes,
    through ports and splitters are protected.
    """
    warnings: list[dict] = []
    sink_tiles: set[tuple[int, int]] = set()
    for n in nets:
        if n.kind != "belt":
            continue
        for s in n.sinks:
            sink_tiles.add((s.x, s.y))

    changed = True
    while changed:
        changed = False
        by_tile = {(e.x, e.y): e for e in entities if e.kind == "belt"}
        solid: set[tuple[int, int]] = set()
        protected: set[tuple[int, int]] = set(sink_tiles)
        pairs: dict[str, list[Entity]] = defaultdict(list)
        for e in entities:
            if e.kind in ("machine", "terminal", "splitter", "inserter"):
                solid |= set(footprint_cells(e.x, e.y, e.width, e.height))
            ex = e.extra or {}
            role = str(ex.get("role") or "")
            if (e.kind in ("pipe", "pole") or role.endswith("_stub")
                    or role == "input_port" or ex.get("through") or ex.get("lane")):
                protected.add((e.x, e.y))
            if (e.kind == "belt" and ex.get("pair_id")
                    and ex.get("underground") in ("input", "output")):
                pairs[str(ex["pair_id"])].append(e)

        # 1) an underground output whose front is empty is a dead tail.
        remove: set[str] = set()
        for _pid, ends in sorted(pairs.items()):
            outs = [e for e in ends if (e.extra or {}).get("underground") == "output"]
            ins = [e for e in ends if (e.extra or {}).get("underground") == "input"]
            if len(outs) != 1 or len(ins) != 1:
                continue
            out = outs[0]
            dx, dy = DIRS.get(int(out.direction), (1, 0))
            front = (out.x + dx, out.y + dy)
            if front in solid or front in by_tile or (out.x, out.y) in sink_tiles:
                continue
            remove.update({out.entity_id, ins[0].entity_id})
            warnings.append({
                "code": "prune_dead_underground", "severity": "info",
                "net": out.net_id, "pair": [list((ins[0].x, ins[0].y)), [out.x, out.y]],
                "message": f"{out.net_id}: pruned dead underground pair at "
                           f"({out.x},{out.y})"})
        if remove:
            entities = [e for e in entities if e.entity_id not in remove]
            changed = True
            continue

        # 2) a plain belt whose forward cell is empty (or a pipe/pole) is a
        #    dead-end tail; remove the longest such chain end.
        for t in sorted(by_tile):
            e = by_tile[t]
            if t in protected:
                continue
            ex = e.extra or {}
            role = str(ex.get("role") or "")
            if (role.endswith("_stub") or role == "input_port" or ex.get("through")
                    or ex.get("underground") or ex.get("pair_id")):
                continue
            dx, dy = DIRS.get(int(e.direction), (1, 0))
            front = (t[0] + dx, t[1] + dy)
            if front in by_tile or front in solid or front in sink_tiles:
                continue
            entities = [e2 for e2 in entities if e2.entity_id != e.entity_id]
            warnings.append({
                "code": "prune_dead_chain", "severity": "info",
                "tile": [t[0], t[1]],
                "message": f"pruned dead-end belt at {t}"})
            changed = True
            break
    return entities, warnings


def recover_splitter_branches(entities: list[Entity], nets: list[Net]) -> list[dict]:
    """Use space released by pruning to feed a stranded parallel consumer branch."""
    occupied = {t: e for e in entities for t in footprint_cells(e.x, e.y, e.width, e.height)}
    sinks_by_net = {n.net_id: {(s.x, s.y) for s in n.sinks} for n in nets if n.kind == "belt"}
    warnings: list[dict] = []

    def branch_sink(cell: tuple[int, int], heading: int, net_id: str,
                    sinks: set[tuple[int, int]], *, front_feed: bool = False
                    ) -> tuple[int, int] | None:
        # Only shift between surface branches terminating at actual consumer stubs.
        # A tunnel entrance cannot send items to the next surface tile.
        seen: set[tuple[int, int]] = set()
        while cell not in seen:
            belt = occupied.get(cell)
            if (belt is None or belt.kind != "belt" or belt.net_id != net_id
                    or belt.extra.get("underground") or belt.direction == OPP[heading]):
                break
            if cell in sinks and belt.extra.get("role") == "input_stub":
                return cell if not front_feed or belt.direction == heading else None
            seen.add(cell)
            heading = belt.direction
            dx, dy = DIRS[heading]
            cell = (cell[0] + dx, cell[1] + dy)
        return None

    for sp in sorted((e for e in entities if e.kind == "splitter"), key=lambda e: e.entity_id):
        net_id = sp.net_id
        sinks = sinks_by_net.get(net_id) if net_id is not None else None
        cells = list(footprint_cells(sp.x, sp.y, sp.width, sp.height))
        if not sinks or net_id is None or len(cells) != 2:
            continue
        d = sp.direction
        dx, dy = DIRS[d]
        current = [branch_sink((x + dx, y + dy), d, net_id, sinks) for x, y in cells]
        if current[0] is None or current[0] != current[1]:
            continue
        for keep, drop in (cells, cells[::-1]):
            feeder = occupied.get((keep[0] - dx, keep[1] - dy))
            if (feeder is None or feeder.kind != "belt" or feeder.net_id != sp.net_id
                    or feeder.direction != d or feeder.extra.get("underground") == "input"):
                continue
            added = (2 * keep[0] - drop[0], 2 * keep[1] - drop[1])
            if added in occupied or added in sinks:
                continue
            # Keep the only incoming lane and avoid accepting a new rear feed.
            if any((back := occupied.get((x - dx, y - dy))) is not None
                   and back.kind in ("belt", "splitter") and back.direction == d
                   and back.extra.get("underground") != "input" for x, y in (drop, added)):
                continue
            kept_exit = (keep[0] + dx, keep[1] + dy)
            if branch_sink(kept_exit, d, net_id, sinks, front_feed=True) != current[0]:
                continue
            exit_tile = (added[0] + dx, added[1] + dy)
            other = branch_sink(exit_tile, d, net_id, sinks, front_feed=True)
            if other is None or other == current[0]:
                continue
            del occupied[drop]
            occupied[added] = sp
            sp.x = min(keep[0], added[0])
            sp.y = min(keep[1], added[1])
            warnings.append({
                "code": "splitter_branch_recovered", "severity": "info", "net": sp.net_id,
                "tile": list(added),
                "message": f"{sp.net_id}: splitter exit {added} -> {exit_tile} feeds {other}",
            })
            break
    return warnings



def extend_stub_branches(entities: list[Entity], nets: list[Net], reg: Registry,
                         *, allow_underground: bool) -> tuple[list[Entity], list[dict]]:
    """Split a feeder at its last turn to serve a neighbouring front-fed stub."""
    occupied = {t: e for e in entities for t in footprint_cells(e.x, e.y, e.width, e.height)}
    pair_entries = {e.extra["pair_id"]: e for e in entities
                    if e.kind == "belt" and e.extra.get("underground") == "input"
                    and e.extra.get("pair_id")}
    tunnel_cells: set[tuple[int, int]] = set()
    for out in entities:
        if out.kind != "belt" or out.extra.get("underground") != "output":
            continue
        entry = pair_entries.get(out.extra.get("pair_id"))
        if entry is None:
            continue
        dx, dy = DIRS[entry.direction]
        distance = (out.x - entry.x) * dx + (out.y - entry.y) * dy
        tunnel_cells.update((entry.x + i * dx, entry.y + i * dy) for i in range(distance + 1))

    def step(tile, direction, distance=1):
        dx, dy = DIRS[direction]
        return tile[0] + distance * dx, tile[1] + distance * dy

    def feeder(tile, direction, net_id):
        belt = occupied.get(tile)
        if (belt is not None and belt.kind == "belt" and belt.net_id == net_id
                and belt.direction == direction and not any(
                    belt.extra.get(key) for key in ("role", "pair_id", "underground", "through", "lane"))):
            return belt
        return None

    def branch_path(corner, target, along, inward, belt_name):
        tier = reg.belts.get(belt_name)
        dx, dy = DIRS[along]
        distance = (target[0] - corner[0]) * dx + (target[1] - corner[1]) * dy
        row = [step(corner, along, i) for i in range(distance + 1)]
        blocked = [i for i, tile in enumerate(row[1:], 1) if tile in occupied]
        apron = step(target, inward, -1)
        pairs = {}
        if blocked:
            # The exit needs a straight run-out. Turn one column past the
            # target and return along the apron row to preserve the front feed.
            first, last = blocked[0], blocked[-1]
            if (not allow_underground or tier is None or last == distance
                    or last - first + 1 > tier.underground_max):
                return None
            span = row[first - 1:last + 2]
            if tunnel_cells.intersection(span):
                return None
            if any((e := occupied.get(tile)) is not None and e.kind not in ("pole", "pipe")
                   for tile in span[1:-1]):
                return None
            for tile in (step(span[0], along, -i) for i in range(1, tier.underground_max + 2)):
                e = occupied.get(tile)
                if e is not None and e.name == belt_name and e.direction == along and e.extra.get("pair_id"):
                    return None
            for tile in (step(span[-1], along, i) for i in range(1, tier.underground_max + 2)):
                e = occupied.get(tile)
                if e is not None and e.name == belt_name and e.direction == along and e.extra.get("pair_id"):
                    return None
            pair_id = f"ug:{span[0][0]}:{span[0][1]}:{span[-1][0]}:{span[-1][1]}"
            for tile, role in ((span[0], "input"), (span[-1], "output")):
                pairs[tile] = {"pair_id": pair_id, "pair_dist": len(span) - 2, "underground": role}
            row = row[:first] + row[last + 1:]
            row += [step(row[-1], along), step(apron, along)]
        path = row + [apron]
        if any(t in occupied for t in path[1:]):
            return None
        return path, pairs

    arrivals = defaultdict(list)
    for tile, e in occupied.items():
        if e.kind in ("belt", "splitter") and e.extra.get("underground") != "input":
            arrivals[step(tile, e.direction)].append(e)

    warnings = []
    for net in nets:
        if net.kind != "belt" or net.source is None:
            continue
        sinks = {(s.x, s.y): s for s in net.sinks}
        stubs = {tile: s for tile, s in sinks.items() if (cell := occupied.get(tile)) is not None
                 and cell.net_id == net.net_id and cell.extra.get("role") == "input_stub"
                 and cell.direction == s.direction}
        for target, sink in stubs.items():
            inward = sink.direction
            if step(target, inward, -1) in occupied:
                continue
            for along in ((4, 12) if inward in (0, 8) else (0, 8)):
                # Limit this repair to the nearest stub in the same block row.
                neighbours = [t for i in range(2, 7)
                              if (t := step(target, along, -i)) in stubs
                              and stubs[t].block_id == sink.block_id]
                if not neighbours:
                    continue
                kept = neighbours[0]
                next_belt = step(kept, inward, -1)
                corner = step(kept, inward, -2)
                parent = step(corner, along, -1)
                other_cell = step(parent, inward)
                old = feeder(parent, along, net.net_id)
                turn = feeder(corner, inward, net.net_id)
                if (old is None or turn is None or not feeder(next_belt, inward, net.net_id)
                        or parent in sinks or other_cell in occupied
                        or other_cell in sinks or corner in sinks):
                    continue
                if (not feeder(step(parent, along, -1), along, net.net_id)
                        or any(e.direction != along or e.net_id != net.net_id
                               for e in arrivals[parent]) or arrivals[other_cell]):
                    continue
                branch = branch_path(corner, target, along, inward, old.name)
                if branch is None:
                    continue
                path, pairs = branch
                if any(t in sinks or any(e.net_id != net.net_id for e in arrivals[t])
                       for t in path):
                    continue
                split = Entity(entity_id=f"splitter:{net.net_id}:{parent[0]}:{parent[1]}",
                               name="splitter", kind="splitter", item=net.item, net_id=net.net_id,
                               x=min(parent[0], other_cell[0]), y=min(parent[1], other_cell[1]),
                               width=1 if along in (4, 12) else 2,
                               height=2 if along in (4, 12) else 1,
                               direction=along, layer="belts", extra={"belt": old.name})
                additions = [split]
                for tile, nxt in zip(path, path[1:] + [target], strict=True):
                    x, y = tile
                    extra = pairs.get(tile, {})
                    direction = along if extra else direction_between(tile, nxt)
                    additions.append(Entity(
                        entity_id=turn.entity_id if tile == corner else f"belt:{net.net_id}:{x}:{y}",
                        name=old.name, kind="belt", item=net.item, net_id=net.net_id,
                        x=x, y=y, direction=direction, layer="belts", extra=extra))
                trial = [e for e in entities if e is not old and e is not turn] + additions
                missing, stranded = _net_bad_flow(entities, net)
                after_missing, after_stranded = _net_bad_flow(trial, net)
                if after_missing != missing - 1 or after_stranded > stranded:
                    continue
                entities = trial
                new_tiles = set(path) | {parent, other_cell}
                net.tiles = [list(t) for t in sorted({tuple(t) for t in net.tiles} | new_tiles)]
                for e in additions:
                    for tile in footprint_cells(e.x, e.y, e.width, e.height):
                        occupied[tile] = e
                if pairs:
                    first, last = pairs
                    tile = first
                    while tile != last:
                        tunnel_cells.add(tile)
                        tile = step(tile, along)
                    tunnel_cells.add(last)
                warnings.append({
                    "code": "stub_branch_extended", "severity": "info", "net": net.net_id,
                    "tile": list(target),
                    "message": f"{net.net_id}: split feeder at {parent} to front-feed {sink.port_id}",
                })
                break
            else:
                continue
            break
    return entities, warnings


def _net_bad_flow(entities: list[Entity], net: Net) -> tuple[int, int]:
    """(#unreachable sinks, #producers that cannot reach a sink) for one net."""
    belts = {(e.x, e.y): e for e in entities if e.kind == "belt"}
    tile_ent: dict[tuple[int, int], Entity] = dict(belts)
    for e in entities:
        if e.kind == "splitter":
            for c in footprint_cells(e.x, e.y, e.width, e.height):
                tile_ent[c] = e
    pairs: dict[str, dict[str, tuple[int, int]]] = defaultdict(dict)
    for t, e in belts.items():
        ex = e.extra or {}
        if ex.get("pair_id") and ex.get("underground") in ("input", "output"):
            pairs[str(ex["pair_id"])][str(ex["underground"])] = t
    tele = {r["input"]: r["output"] for r in pairs.values()
            if "input" in r and "output" in r}
    adj: dict[tuple[int, int], set[tuple[int, int]]] = defaultdict(set)
    radj: dict[tuple[int, int], set[tuple[int, int]]] = defaultdict(set)
    for t, e in tile_ent.items():
        nxt = tele.get(t)
        if nxt is None:
            dx, dy = DIRS.get(int(e.direction) % 16, (0, 0))
            nxt = (t[0] + dx, t[1] + dy)
            ne = tile_ent.get(nxt)
            if ne is None or ne.net_id != e.net_id:
                nxt = None
        if nxt is not None:
            adj[t].add(nxt)
            radj[nxt].add(t)
    for e in entities:
        if e.kind == "splitter" and e.net_id == net.net_id:
            cs = [c for c in footprint_cells(e.x, e.y, e.width, e.height) if c in tile_ent]
            for a in cs:
                for b in cs:
                    if a != b:
                        adj[a].add(b)
                        radj[b].add(a)
    net_tiles = {t for t, e in tile_ent.items() if e.net_id == net.net_id}
    sinks = [(s.x, s.y) for s in net.sinks]
    prod_tiles = set()
    prod_refs = []
    if net.source is not None:
        prod_refs.append((net.source.x, net.source.y))
    for t, e in tile_ent.items():
        if e.net_id != net.net_id:
            continue
        ex = e.extra or {}
        if str(ex.get("role") or "").endswith("output_stub") or ex.get("through"):
            prod_tiles.add(t)
            prod_refs.append(t)

    def near(p):
        out = set()
        if p in net_tiles:
            out.add(p)
        for dx, dy in DIRS.values():
            nb = (p[0] + dx, p[1] + dy)
            if nb in net_tiles:
                out.add(nb)
        return out

    seeds = set(prod_tiles)
    for p in prod_refs:
        seeds |= near(p)
    reach = set(seeds)
    dq = deque(sorted(seeds))
    while dq:
        t = dq.popleft()
        for nb in adj.get(t, ()):
            if nb not in reach:
                reach.add(nb)
                dq.append(nb)

    def fed(s):
        if s in reach:
            return True
        for dx, dy in DIRS.values():
            nb = (s[0] - dx, s[1] - dy)
            ne = tile_ent.get(nb)
            if ne is not None and nb in reach:
                edx, edy = DIRS.get(int(ne.direction) % 16, (0, 0))
                if (nb[0] + edx, nb[1] + edy) == s:
                    return True
        return False

    bad_s = sum(1 for s in sinks if not fed(s))
    to_sink = set()
    dq = deque()
    for s in sinks:
        for dx, dy in DIRS.values():
            nb = (s[0] - dx, s[1] - dy)
            ne = tile_ent.get(nb)
            if ne is not None:
                edx, edy = DIRS.get(int(ne.direction) % 16, (0, 0))
                if (nb[0] + edx, nb[1] + edy) == s and nb not in to_sink:
                    to_sink.add(nb)
                    dq.append(nb)
        if s in tile_ent and s not in to_sink:
            to_sink.add(s)
            dq.append(s)
    while dq:
        t = dq.popleft()
        for nb in radj.get(t, ()):
            if nb not in to_sink:
                to_sink.add(nb)
                dq.append(nb)
    bad_p = sum(1 for p in prod_tiles if p not in to_sink)
    for p in prod_refs:
        if p in prod_tiles:
            continue
        if not any(nb in to_sink for nb in near(p)):
            bad_p += 1
    return bad_s, bad_p


def orient_folded_rows(entities: list[Entity], nets: list[Net],
                       block_splitter_cells: bool = False
                       ) -> tuple[list[Entity], list[dict]]:
    """Unify every folded output row to one direction toward the sink.

    A through-output fold can leave alternating E/W segments on the port row
    (head-on).  For each net row with >=3 horizontal same-net belts, try all
    four horizontal targets; keep the orientation that strictly reduces the
    net's directed unreachability.  Strictly-improving only, so already-clean
    nets (B0) are never touched.
    """
    warnings: list[dict] = []
    for net in nets:
        if net.kind != "belt" or not net.sinks:
            continue
        before_s, before_p = _net_bad_flow(entities, net)
        if before_s == 0 and before_p == 0:
            continue
        belts = [(e, (e.x, e.y)) for e in entities
                 if e.kind == "belt" and e.net_id == net.net_id]
        rows: dict[int, list[Entity]] = defaultdict(list)
        for e, _t in belts:
            if int(e.direction) in (4, 12) and not (e.extra or {}).get("underground"):
                rows[e.y].append(e)
        improved = False
        for y in sorted(rows):
            row = sorted(rows[y], key=lambda e: e.x)
            if len(row) < 3:
                continue
            sx = sorted(s.x for s in net.sinks)[len(net.sinks) // 2]
            xs = [e.x for e in row]
            target = 4 if sx >= (min(xs) + max(xs)) / 2 else 12
            old = [(e, int(e.direction)) for e in row]
            for e in row:
                e.direction = target
            # fill free internal gaps between row segments (surface), so a row
            # fragmented by a missing tile reconnects.
            all_ent = {(e.x, e.y) for e in entities}
            blocked = set()
            for e in entities:
                if e.kind in ("machine", "inserter", "pipe", "pole", "terminal",
                              "pump", "splitter"):
                    if block_splitter_cells:
                        blocked |= set(footprint_cells(e.x, e.y, e.width, e.height))
                    else:
                        blocked.add((e.x, e.y))
            fills: list[Entity] = []
            sx_sorted = sorted(e.x for e in row)
            for a, b in zip(sx_sorted, sx_sorted[1:], strict=False):
                gap = [(x, y) for x in range(a + 1, b)]
                if not gap or len(gap) > 8:
                    continue
                if any(g in all_ent or g in blocked for g in gap):
                    continue
                for gx, gy in gap:
                    fills.append(Entity(
                        entity_id=f"belt:{net.net_id}:{gx}:{gy}", name=row[0].name,
                        kind="belt", x=gx, y=gy, width=1, height=1, direction=target,
                        layer="belts", item=net.item, net_id=net.net_id,
                        electric=False, extra={"gapfill": True}))
            trial = entities + fills
            after_s, after_p = _net_bad_flow(trial, net)
            if after_s + after_p < before_s + before_p:
                entities = trial
                before_s, before_p = after_s, after_p
                warnings.append({
                    "code": "orient_row", "severity": "info", "net": net.net_id,
                    "row_y": y, "direction": target, "fills": len(fills),
                    "message": f"{net.net_id} row y={y} unified to dir {target} "
                               f"({len(row)} tiles, +{len(fills)} gapfill)"})
                improved = True
            else:
                for e, d in old:
                    e.direction = d
        if not improved:
            continue
    return entities, warnings


def assign_splitter_outputs(entities: list[Entity],
                            nets: list[Net]) -> tuple[list[Entity], list[dict]]:
    """Assign a splitter's two front outputs to distinct downstream rows.

    A directed junction box is only useful if both front belts actually lead to
    sinks.  The oriented tree can leave the two outputs stacked onto the same
    row while a parallel same-net trunk row next to them is unreachable
    (the classic "bus fed from one side only").  For every net with bad directed
    flow and a splitter, try all direction combinations of its front output
    belts (adding a one-tile connector when the forward cell is free), and keep
    the deterministic combination that strictly reduces ``_net_bad_flow``.
    Only strictly improving moves are applied; a clean net is never touched.
    """
    warnings: list[dict] = []
    for net in sorted((n for n in nets if n.kind == "belt"), key=lambda n: n.net_id):
        if not net.sinks:
            continue
        for _round in range(8):
            before_s, before_p = _net_bad_flow(entities, net)
            before = before_s + before_p
            if before == 0:
                break
            belts = {(e.x, e.y): e for e in entities if e.kind == "belt"}
            splitcells: dict[tuple[int, int], Entity] = {}
            for e in entities:
                if e.kind == "splitter":
                    for c in footprint_cells(e.x, e.y, e.width, e.height):
                        splitcells[c] = e
            solid: set[tuple[int, int]] = set()
            for e in entities:
                if e.kind in ("machine", "inserter", "pole", "terminal", "pump"):
                    solid |= set(footprint_cells(e.x, e.y, e.width, e.height))
            tile_ent = dict(belts)
            tile_ent.update(splitcells)
            splitters = sorted((e for e in entities
                                if e.kind == "splitter" and e.net_id == net.net_id),
                               key=lambda e: (e.x, e.y, e.entity_id))
            best: tuple[tuple[int, int, tuple[int, ...]], Entity, list[tuple[int, int]],
                        list[tuple[tuple[int, int], int]], list[Entity]] | None = None
            for sp in splitters:
                cells = list(footprint_cells(sp.x, sp.y, sp.width, sp.height))
                sdx, sdy = DIRS[int(sp.direction)]
                outs = [(c[0] + sdx, c[1] + sdy) for c in cells]
                if len(outs) != 2:
                    continue
                options: list[list[tuple[int, list[tuple[int, int, int]], list[Entity]]]] = []
                for o in outs:
                    ob = belts.get(o)
                    if ob is None:
                        continue
                    opts: list[tuple[int, list[tuple[int, int, int]], list[Entity]]] = []
                    for nd, (ndx, ndy) in DIRS.items():
                        f = (o[0] + ndx, o[1] + ndy)
                        if f in splitcells and splitcells[f] is sp:
                            continue  # would run back into its own splitter
                        ne = tile_ent.get(f)
                        if ne is not None and ne.net_id == net.net_id:
                            opts.append((nd, [], []))
                            continue
                        if f in tile_ent or f in solid:
                            continue
                        nb = None
                        for qdx, qdy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                            q = (f[0] + qdx, f[1] + qdy)
                            qe = tile_ent.get(q)
                            if qe is not None and qe.net_id == net.net_id and q != o:
                                nb = q
                                break
                        if nb is not None:
                            conn = Entity(
                                entity_id=f"belt:{net.net_id}:{f[0]}:{f[1]}",
                                name=ob.name, kind="belt", x=f[0], y=f[1],
                                width=1, height=1, direction=direction_between(f, nb),
                                layer="belts", item=net.item, net_id=net.net_id,
                                electric=False, extra={"splitter_feed": True})
                            opts.append((nd, [(f[0], f[1], direction_between(f, nb))],
                                         [conn]))
                    if not opts:
                        break
                    options.append(opts)
                if len(options) != 2:
                    continue
                for nd0, _conn0, ent0 in options[0]:
                    for nd1, _conn1, ent1 in options[1]:
                        dirs = (int(nd0), int(nd1))
                        changes = sum(1 for o, nd in zip(outs, dirs, strict=True)
                                      if int(belts[o].direction) != nd)
                        trial = list(entities)
                        for o, nd in zip(outs, dirs, strict=True):
                            trial = [e.model_copy(update={"direction": nd})
                                     if e is belts[o] else e for e in trial]
                        trial.extend(ent0)
                        trial.extend(ent1)
                        after_s, after_p = _net_bad_flow(trial, net)
                        after = after_s + after_p
                        if after >= before:
                            continue
                        key = (after, changes, dirs)
                        if best is None or key < best[0]:
                            best = (key, sp, list(outs), list(zip(outs, dirs, strict=True)),
                                    list(ent0) + list(ent1))
                if best is not None and best[0][0] < before:
                    # An improving combination exists; apply the best one for
                    # this splitter and restart the net scan.
                    break
            if best is None or best[0][0] >= before:
                break
            _key, sp, outs, assign, conns = best
            for o, nd in assign:
                ob = belts.get(o)
                if ob is not None:
                    ob.direction = nd
            entities.extend(conns)
            warnings.append({
                "code": "splitter_output_assign", "severity": "info",
                "net": net.net_id, "tile": [sp.x, sp.y],
                "outputs": [[o[0], o[1], nd] for o, nd in assign],
                "connectors": [[c.x, c.y] for c in conns],
                "message": f"{net.net_id}: splitter at {(sp.x, sp.y)} outputs assigned "
                           f"to distinct rows",
            })
    return entities, warnings


def eliminate_underground_pairs(entities: list[Entity]) -> list[Entity]:
    """Replace short underground pairs with surface belt detours when possible.

    Keeps every existing entity; only pairs whose endpoints can be connected
    through free surface tiles are converted to plain belts.  This removes
    tunnel side-load turn artifacts on simple compact chains.
    """
    from collections import deque
    ents = list(entities)
    dirs4 = ((0, (0, -1)), (4, (1, 0)), (8, (0, 1)), (12, (-1, 0)))
    pairs: dict[str, dict[str, Entity]] = defaultdict(dict)
    for e in ents:
        if e.kind == "belt":
            pid = (e.extra or {}).get("pair_id")
            role = (e.extra or {}).get("underground")
            if pid and role in ("input", "output"):
                pairs[str(pid)][str(role)] = e
    all_pairs = list(pairs.items())
    pair_interior: dict[str, set[tuple[int, int]]] = {}
    for pid, roles in all_pairs:
        inp, outp = roles.get("input"), roles.get("output")
        if inp is None or outp is None:
            continue
        dx, dy = DIRS.get(int(inp.direction), (0, 0))
        steps = max(abs(outp.x - inp.x), abs(outp.y - inp.y))
        pair_interior[pid] = {(inp.x + dx * k, inp.y + dy * k) for k in range(1, steps)}
    for pid, roles in all_pairs:
        inp, outp = roles.get("input"), roles.get("output")
        if inp is None or outp is None or inp is outp:
            continue
        sx, sy, tx, ty = inp.x, inp.y, outp.x, outp.y
        occ: set[tuple[int, int]] = set()
        ent_map: dict[tuple[int, int], Entity] = {}
        for e in ents:
            if e.kind in ("belt", "splitter", "pipe"):
                occ.add((e.x, e.y))
                ent_map[(e.x, e.y)] = e
            elif e.kind in ("machine", "inserter", "pole", "terminal", "pump"):
                for i in range(e.width):
                    for j in range(e.height):
                        occ.add((e.x + i, e.y + j))
                        ent_map[(e.x + i, e.y + j)] = e
        start, goal = (sx, sy), (tx, ty)
        pair_interior.pop(pid, None)
        other_interiors: set[tuple[int, int]] = set().union(*pair_interior.values())
        minx = min(e.x for e in ents) - 8
        maxx = max(e.x + e.width for e in ents) + 8
        miny = min(e.y for e in ents) - 8
        maxy = max(e.y + e.height for e in ents) + 8

        def free(t: tuple[int, int], start=start, goal=goal, minx=minx, maxx=maxx,
                 miny=miny, maxy=maxy, occ=occ, other_interiors=other_interiors) -> bool:
            if t in (start, goal):
                return True
            if t in other_interiors:
                return False
            if not (minx <= t[0] <= maxx and miny <= t[1] <= maxy):
                return False
            return t not in occ

        q: deque[tuple[int, int]] = deque([start])
        parent: dict[tuple[int, int], tuple[int, int] | None] = {start: None}
        while q:
            cur = q.popleft()
            if cur == goal:
                break
            for _d, (dx, dy) in dirs4:
                nb = (cur[0] + dx, cur[1] + dy)
                if nb in parent or not free(nb):
                    continue
                parent[nb] = cur
                q.append(nb)
        if goal not in parent:
            continue
        path: list[tuple[int, int]] = []
        node: tuple[int, int] | None = goal
        while node is not None:
            path.append(node)
            node = parent.get(node)
        path.reverse()
        if len(path) < 2:
            continue
        # Remove the two tunnel endpoints and add plain belts along the path.
        remove_ids = {inp.entity_id, outp.entity_id}
        ents = [e for e in ents if e.entity_id not in remove_ids]
        path_dirs: dict[tuple[int, int], int] = {}
        for i, tile in enumerate(path[:-1]):
            nxt = path[i + 1]
            path_dirs[tile] = next(d for d, (dx, dy) in dirs4
                                   if (tile[0] + dx, tile[1] + dy) == nxt)
        path_dirs[path[-1]] = int(outp.direction)
        for tile in path:
            eid = (f"belt:{inp.item}:{tile[0]}:{tile[1]}"
                   if tile not in (start, goal) else f"belt:surface:{pid}:{tile[0]}:{tile[1]}")
            existing = next((e for e in ents if e.kind == "belt" and (e.x, e.y) == tile), None)
            if existing is not None:
                existing.direction = path_dirs[tile]
                existing.extra = {k: v for k, v in (existing.extra or {}).items()
                                  if k not in ("pair_id", "underground", "pair_dist")}
                continue
            ents.append(Entity(
                entity_id=eid, name=inp.name, kind="belt", x=tile[0], y=tile[1],
                width=1, height=1, direction=path_dirs[tile], layer="belts",
                item=inp.item, net_id=inp.net_id, electric=False, extra={}))
        # After conversion this pair is now surface; its old interior nodes are
        # no longer reserved.
    return ents


def repair_underground_pairs(entities: list[Entity],
                             nets: list[Net]) -> tuple[list[Entity], list[dict]]:
    """Keep both ends of an underground pair straight and fed.

    The validator requires ``input.direction == output.direction`` and the
    output to continue collinearly.  Later row/repair passes can rotate the
    output belt to feed a side row, leaving the exit pointing sideways (and its
    front belt pointing back into it).  For every broken pair this pass forces
    the output straight, then either reorients the front belt or drops a
    one-tile connector toward the nearest same-net belt.  Only pairs that are
    actually broken are touched (a valid pair is a no-op).
    """
    warnings: list[dict] = []
    net_by_id = {n.net_id: n for n in nets if n.kind == "belt"}
    processed: set[str] = set()
    for _guard in range(64):
        belts = {(e.x, e.y): e for e in entities if e.kind == "belt"}
        splitcells: dict[tuple[int, int], Entity] = {}
        for e in entities:
            if e.kind == "splitter":
                for c in footprint_cells(e.x, e.y, e.width, e.height):
                    splitcells[c] = e
        tile_ent = dict(belts)
        tile_ent.update(splitcells)
        pairs: dict[str, dict[str, Entity]] = defaultdict(dict)
        for e in belts.values():
            ex = e.extra or {}
            pid = ex.get("pair_id")
            if pid and ex.get("underground") in ("input", "output"):
                pairs[str(pid)][str(ex["underground"])] = e
        acted = False
        for pid in sorted(pairs):
            if pid in processed:
                continue
            roles = pairs[pid]
            inp, out = roles.get("input"), roles.get("output")
            if inp is None or out is None:
                continue
            d = int(inp.direction)
            dx, dy = DIRS.get(d, (1, 0))
            if int(out.direction) != d:
                out.direction = d
                warnings.append({"code": "underground_output_straightened",
                                 "severity": "info", "pair": pid,
                                 "tile": [out.x, out.y],
                                 "message": f"pair {pid}: output set straight {d}"})
            front = (out.x + dx, out.y + dy)
            fe = tile_ent.get(front)
            if fe is not None and fe.net_id == out.net_id:
                # A same-net belt in front is fine unless it points back into
                # the exit (a U-turn / dead loop).
                fdx, fdy = DIRS.get(int(fe.direction) % 16, (0, 0))
                if (front[0] + fdx, front[1] + fdy) != (out.x, out.y):
                    processed.add(pid)
                    continue
            if fe is not None and fe.kind != "belt":
                processed.add(pid)
                continue
            if fe is not None and (fe.net_id != out.net_id or fe.extra.get("underground")):
                processed.add(pid)
                continue
            net = net_by_id.get(out.net_id or "")
            if net is None:
                processed.add(pid)
                continue
            before_s, before_p = _net_bad_flow(entities, net)
            before = before_s + before_p
            # Candidate repairs: reorient the front belt (it is a same-net
            # belt) or add a connector on an empty front tile.
            solid: set[tuple[int, int]] = set()
            for e in entities:
                if e.kind in ("machine", "inserter", "pole", "terminal", "pump", "pipe"):
                    solid |= set(footprint_cells(e.x, e.y, e.width, e.height))
            if front in solid:
                processed.add(pid)
                continue
            best: tuple[int, int, int, int, list[Entity], list[Entity]] | None = None
            reorient = fe if (fe is not None and fe.kind == "belt"
                              and fe.net_id == out.net_id) else None

            def _try(cand_dir: int, base: Entity | None, *,
                     front=front, tile_ent=tile_ent, out=out, solid=solid,
                     net=net, before=before, entities=entities) -> None:
                nonlocal best
                cdx, cdy = DIRS[cand_dir]
                f2 = (front[0] + cdx, front[1] + cdy)
                ne = tile_ent.get(f2)
                new: list[Entity] = []
                if base is None:
                    new.append(Entity(
                        entity_id=f"belt:{out.net_id}:{front[0]}:{front[1]}",
                        name=out.name, kind="belt", x=front[0], y=front[1],
                        width=1, height=1, direction=cand_dir, layer="belts", item=out.item,
                        net_id=out.net_id, electric=False, extra={"underground_feed": True},
                    ))
                if ne is not None:
                    if ne.net_id != out.net_id:
                        return
                else:
                    if f2 in solid:
                        return
                    nb = None
                    for qdx, qdy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                        q = (f2[0] + qdx, f2[1] + qdy)
                        if q == front:
                            continue
                        qe = tile_ent.get(q)
                        if qe is not None and qe.net_id == out.net_id:
                            nb = q
                            break
                    if nb is None:
                        return
                    new.append(Entity(
                        entity_id=f"belt:{out.net_id}:{f2[0]}:{f2[1]}",
                        name=(base or out).name, kind="belt", x=f2[0], y=f2[1],
                        width=1, height=1, direction=direction_between(f2, nb),
                        layer="belts", item=out.item, net_id=out.net_id,
                        electric=False, extra={"underground_feed": True}))
                trial = list(entities)
                if base is not None:
                    trial = [e.model_copy(update={"direction": cand_dir})
                             if e is base else e for e in trial]
                trial.extend(new)
                as_, ap_ = _net_bad_flow(trial, net)
                after = as_ + ap_
                key = (after, len(new), 0 if base is None else 1, cand_dir)
                improves_flow = after < before or (base is not None and after == before)
                if improves_flow and (best is None or key < best[:4]):
                    best = (after, len(new), 0 if base is None else 1, cand_dir,
                            new, ([base] if base is not None else []))

            for nd in (0, 4, 8, 12):
                if nd == OPP.get(d, d):
                    continue
                _try(nd, reorient)
            if best is None:
                processed.add(pid)
                continue
            _after, _nnew, _reor, nd, new, bases = best
            if bases:
                bases[0].direction = nd
            entities.extend(new)
            acted = True
            processed.add(pid)
            warnings.append({
                "code": "underground_output_repair", "severity": "info",
                "pair": pid, "tile": [out.x, out.y],
                "connectors": [[e.x, e.y] for e in new],
                "message": f"pair {pid}: output reconnected to its row"})
            break
        if not acted:
            break
    return entities, warnings


def stitch_folded_rows(entities: list[Entity], nets: list[Net], reg: Registry) -> tuple[list[Entity], list[dict]]:
    """Unify a folded output row and stitch its end to the nearest same-net
    trunk (an L path of empty tiles), only when it strictly improves directed
    reachability and the merge is not head-on/front-of-an-underground-input."""
    warnings: list[dict] = []
    all_ent = {(e.x, e.y): e for e in entities}
    blocked = set()
    for e in entities:
        if e.kind in ("machine", "inserter", "pipe", "pole", "terminal", "pump", "splitter"):
            for c in footprint_cells(e.x, e.y, e.width, e.height):
                blocked.add(c)

    for net in nets:
        if net.kind != "belt" or not net.sinks:
            continue
        b = _net_bad_flow(entities, net)
        if b[0] + b[1] == 0:
            continue
        before = b[0] + b[1]
        belts = {t: e for t, e in ((tuple((e.x, e.y)), e) for e in entities
                                   if e.kind == "belt" and e.net_id == net.net_id)}
        rows: dict[int, list[Entity]] = defaultdict(list)
        for _t, e in belts.items():
            if int(e.direction) in (4, 12) and not (e.extra or {}).get("underground"):
                rows[e.y].append(e)
        sink_x = sorted(s.x for s in net.sinks)[len(net.sinks) // 2]
        for y in sorted(rows):
            row = sorted(rows[y], key=lambda e: e.x)
            if len(row) < 3:
                continue
            target = 4 if sink_x >= (row[0].x + row[-1].x) / 2 else 12
            step = 1 if target == 4 else -1
            snap = [(e, int(e.direction)) for e in row]
            for e in row:
                e.direction = target
            end = row[-1].x if step == 1 else row[0].x
            row_tiles = {(e.x, e.y) for e in row}
            # candidate trunks: same-net belt tiles outside this row
            cands = sorted(
                ((abs(t[0] - end) + abs(t[1] - y), t) for t in belts
                 if t[1] != y and t not in row_tiles),
                key=lambda z: (z[0], z[1]))
            applied = False
            for dist, T in cands:
                if dist > 14:
                    break
                if (T[0] - end) * step < 0:
                    continue
                ve = belts.get(T)
                if ve is None:
                    continue
                vy = 1 if T[1] > y else -1
                if T[1] == y:
                    vy = 0
                fills: list[tuple[int, int]] = []
                xs = range(end + step, T[0], step)
                for x in xs:
                    fills.append((x, y))
                if T[1] == y:
                    pass  # inline merge: T adjacent to last fill
                else:
                    fills.append((T[0], y))  # corner tile
                    ys = range(y + vy, T[1], vy)
                    for yy in ys:
                        fills.append((T[0], yy))
                if not fills:
                    continue
                pos = {(f[0], f[1]) for f in fills}
                if any(f in all_ent or f in blocked for f in pos):
                    continue
                # last fill points into T; front-of-underground-input guard
                last = fills[-1]
                ldx = T[0] - last[0]
                ldy = T[1] - last[1]
                # normalize to a direction
                if abs(ldx) >= abs(ldy):
                    ldir = 4 if ldx > 0 else 12
                else:
                    ldir = 8 if ldy > 0 else 0
                if ((T[0] - last[0], T[1] - last[1]) !=
                        DIRS.get(ldir)):
                    # last fill must be adjacent to T
                    if abs(T[0] - last[0]) + abs(T[1] - last[1]) != 1:
                        continue
                if (ve.extra or {}).get("underground") == "input" and \
                        (T[0] + DIRS[int(ve.direction)][0], T[1] + DIRS[int(ve.direction)][1]) == last:
                    continue
                name = row[0].name
                new = []
                for f in fills:
                    if f == last:
                        d = ldir
                    elif f[0] == T[0] and T[1] != y:
                        d = 8 if vy > 0 else 0
                    else:
                        d = target
                    new.append(Entity(
                        entity_id=f"belt:{net.net_id}:{f[0]}:{f[1]}", name=name,
                        kind="belt", x=f[0], y=f[1], width=1, height=1, direction=d,
                        layer="belts", item=net.item, net_id=net.net_id,
                        electric=False, extra={"stitch": True}))
                trial = entities + new
                after = _net_bad_flow(trial, net)
                if after[0] + after[1] < before:
                    entities = trial
                    all_ent.update({(e.x, e.y): e for e in new})
                    before = after[0] + after[1]
                    warnings.append({
                        "code": "stitch_row", "severity": "info", "net": net.net_id,
                        "row_y": y, "to": list(T), "tiles": [list(f) for f in fills],
                        "message": f"{net.net_id}: row y={y} stitched to trunk {T} "
                                   f"via {len(fills)} belt(s)"})
                    applied = True
                    break
            if not applied:
                # tunnel stitch: cross occupied tiles with a length-L pair, then a
                # short free L-path to a terminal sink.
                tier = reg.belts.get(row[0].name)
                ug_max = tier.underground_max if tier is not None else 4
                sink_tiles = [(s.x, s.y) for s in net.sinks if (s.x, s.y) not in belts]
                for L in range(2, ug_max + 2):
                    out = (end + L * step, y)
                    if out in all_ent or out in blocked:
                        continue
                    interior = [(end + step * k, y) for k in range(1, L)]
                    ok = True
                    for t in interior:
                        ie = all_ent.get(t)
                        if ie is None:
                            continue
                        iex = ie.extra or {}
                        if iex.get("pair_id"):
                            ok = False
                            break
                        if ie.kind == "belt" and ie.net_id == net.net_id:
                            ok = False
                            break
                    if not ok:
                        continue
                    for sx, sy in sorted(sink_tiles,
                                         key=lambda s: (abs(s[0] - out[0]) + abs(s[1] - out[1]), s)):
                        if abs(sx - out[0]) + abs(sy - out[1]) > 6:
                            break
                        for horiz_first in (True, False):
                            path: list[tuple[int, int]] = []
                            if horiz_first:
                                xx, yy = out[0], y
                                while xx != sx:
                                    xx += 1 if sx > xx else -1
                                    path.append((xx, yy))
                                while yy != sy:
                                    yy += 1 if sy > yy else -1
                                    path.append((sx, yy))
                            else:
                                xx, yy = out[0], y
                                while yy != sy:
                                    yy += 1 if sy > yy else -1
                                    path.append((xx, yy))
                                while xx != sx:
                                    xx += 1 if sx > xx else -1
                                    path.append((xx, sy))
                            if not path or path[-1] != (sx, sy):
                                continue
                            path = path[:-1]  # drop the terminal tile
                            if any((p in all_ent or p in blocked) for p in path):
                                continue
                            if any(p in path for p in interior):
                                continue
                            dirs = []
                            for i, p in enumerate(path):
                                nxt = path[i + 1] if i + 1 < len(path) else (sx, sy)
                                dirs.append(direction_between(p, nxt))
                            name = row[0].name
                            fdir = 4 if step > 0 else 12
                            old_end = all_ent.get((end, y))
                            pid = f"st:{net.net_id}:{end}:{y}"
                            new = [Entity(
                                entity_id=f"belt:{net.net_id}:{end}:{y}",
                                name=name, kind="belt", x=end, y=y, width=1, height=1,
                                direction=fdir, layer="belts", item=net.item,
                                net_id=net.net_id, electric=False,
                                extra={"underground": "input", "pair_id": pid,
                                       "pair_dist": L - 1, "stitch": True}),
                                   Entity(
                                entity_id=f"belt:{net.net_id}:{out[0]}:{out[1]}",
                                name=name, kind="belt", x=out[0], y=out[1], width=1, height=1,
                                direction=fdir, layer="belts", item=net.item,
                                net_id=net.net_id, electric=False,
                                extra={"underground": "output", "pair_id": pid,
                                       "pair_dist": L - 1, "stitch": True})]
                            for p, dd in zip(path, dirs, strict=False):
                                new.append(Entity(
                                    entity_id=f"belt:{net.net_id}:{p[0]}:{p[1]}", name=name,
                                    kind="belt", x=p[0], y=p[1], width=1, height=1,
                                    direction=dd, layer="belts", item=net.item,
                                    net_id=net.net_id, electric=False, extra={"stitch": True}))
                            base = [e for e in entities
                                    if old_end is None or e.entity_id != old_end.entity_id]
                            trial = base + new
                            after = _net_bad_flow(trial, net)
                            if after[0] + after[1] < before:
                                entities = trial
                                if old_end is not None:
                                    all_ent.pop((end, y), None)
                                all_ent.update({(e.x, e.y): e for e in new})
                                before = after[0] + after[1]
                                warnings.append({
                                    "code": "stitch_row_tunnel", "severity": "info",
                                    "net": net.net_id, "row_y": y,
                                    "pair": [[end, y], list(out)],
                                    "tiles": [list(p) for p in path],
                                    "message": f"{net.net_id}: row y={y} tunnel-stitched ({end},{y})->{out} (L={L}) + {len(path)} belt(s)"})
                                applied = True
                                break
                        if applied:
                            break
                    if applied:
                        break
            if not applied:
                for e, d in snap:
                    e.direction = d
    return entities, warnings


def reorient_dead_ends(entities: list[Entity], nets: list[Net],
                       fix_inserter_dead_ends: bool = False) -> list[dict]:
    """Turn a belt whose forward tile is empty toward the nearest sink.

    The oriented tree may leave a leftover leaf pointing into empty ground
    (the router defaults such tiles to E).  For every directed belt that runs
    into empty ground, point it at the neighbouring same-net tile that is
    closest (undirected BFS) to a sink of its net.  No entity is added/removed.

    With ``fix_inserter_dead_ends`` a belt that runs into an inserter which does
    not pick from that belt tile is treated the same way: the belt is feeding a
    tile nobody consumes, so it is re-pointed at the sink-leading neighbour
    (this is the "lane fed from its end" rule for compact rows).
    """
    warnings: list[dict] = []
    belt_map: dict[tuple[int, int], Entity] = {
        (e.x, e.y): e for e in entities if e.kind == "belt"}
    splitter_cells: dict[tuple[int, int], Entity] = {}
    ent_map: dict[tuple[int, int], Entity] = {}
    for e in entities:
        ent_map[(e.x, e.y)] = e
        if e.kind == "splitter":
            for c in footprint_cells(e.x, e.y, e.width, e.height):
                splitter_cells[c] = e
    tile_ent = dict(belt_map)
    tile_ent.update(splitter_cells)
    pairs: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for t, e in belt_map.items():
        pid = (e.extra or {}).get("pair_id")
        if pid:
            pairs[str(pid)].append(t)
    adj: dict[tuple[int, int], set[tuple[int, int]]] = defaultdict(set)
    for t, e in tile_ent.items():
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nb = (t[0] + dx, t[1] + dy)
            if nb in tile_ent and tile_ent[nb].net_id == e.net_id:
                adj[t].add(nb)
    for pts in pairs.values():
        if len(pts) == 2:
            adj[pts[0]].add(pts[1])
            adj[pts[1]].add(pts[0])
    surplus = {n.net_id for n in nets if n.policy == "surplus_backpressure"}
    for net in nets:
        if net.kind != "belt":
            continue
        sinks = [(s.x, s.y) for s in net.sinks]
        # multi-source BFS (undirected) from sink tiles
        dist: dict[tuple[int, int], int] = {}
        dq: deque[tuple[int, int]] = deque()
        for s in sinks:
            if s in tile_ent:
                dist[s] = 0
                dq.append(s)
        while dq:
            t = dq.popleft()
            for nb in adj.get(t, ()):
                if nb not in dist:
                    dist[nb] = dist[t] + 1
                    dq.append(nb)
        if not dist:
            continue
        for t in sorted(belt_map):
            e = belt_map[t]
            if e.net_id != net.net_id or e.net_id in surplus:
                continue
            ex = e.extra or {}
            if ex.get("underground") in ("input", "output") or ex.get("through"):
                continue
            if ex.get("lane"):
                # A compact lane end is an intended terminal (an inserter picks
                # there); never rotate it toward a random neighbour.
                continue
            if str(ex.get("role") or "").endswith("_stub"):
                continue
            dx, dy = DIRS.get(int(e.direction) % 16, (0, 0))
            f = (t[0] + dx, t[1] + dy)
            if f in tile_ent:
                continue  # forward is a belt/splitter: connected
            ent = ent_map.get(f)
            if ent is not None and ent.kind not in ("pipe", "pole"):
                if ent.kind == "inserter" and fix_inserter_dead_ends:
                    pdir = ent.pickup_direction if ent.pickup_direction is not None else ent.direction
                    pdx, pdy = DIRS.get(int(pdir) % 16, (0, 0))
                    pdist = max(1, int(ent.pickup_distance))
                    pickup = (ent.x + pdx * pdist, ent.y + pdy * pdist)
                    if pickup != t:
                        pass  # this inserter does not consume the belt: fall through
                    else:
                        continue
                else:
                    continue  # machine/inserter/terminal end is valid
            best = None
            for nb in sorted(adj.get(t, ())):
                nb_ent = tile_ent.get(nb)
                if nb_ent is None or nb_ent.kind == "splitter":
                    continue
                if nb == (t[0] - dx, t[1] - dy):
                    continue  # don't reverse into the feeder
                if dist.get(nb, 10 ** 9) < (dist.get(best, 10 ** 9) if best else 10 ** 9):
                    best = nb
            if best is not None:
                e.direction = direction_between(t, best)
                warnings.append({
                    "code": "reorient_dead_end", "severity": "info", "net": e.net_id,
                    "tile": [t[0], t[1]],
                    "message": f"reoriented dead-end belt {t} toward {best}"})
    return warnings


def repair_splitter_back(entities: list[Entity], nets: list[Net], reg: Registry
                         ) -> tuple[list[Entity], list[dict]]:
    """Rotate a splitter that is not back-fed into a front-fed orientation.

    A valid splitter has a belt/splitter on its back side pointing into it, and
    both front cells continue into same-net belts.  If a front cell is empty we
    add a short plain belt that merges into an adjacent same-net belt.  Applied
    only when the whole footprint is valid and connectivity is preserved.
    """
    warnings: list[dict] = []

    def build_maps():
        belts = {(e.x, e.y): e for e in entities if e.kind == "belt"}
        cells = {}
        blocked = set()
        for e in entities:
            if e.kind == "splitter":
                for c in footprint_cells(e.x, e.y, e.width, e.height):
                    cells[c] = e
                    blocked.add(c)
            elif e.kind in ("machine", "inserter", "pipe", "pole", "terminal", "pump"):
                for c in footprint_cells(e.x, e.y, e.width, e.height):
                    blocked.add(c)
        return belts, cells, blocked

    def back_fed(cells, d, belts):
        dx, dy = DIRS[d]
        for c in cells:
            b = (c[0] - dx, c[1] - dy)
            be = belts.get(b)
            if be is not None and be.net_id and int(be.direction) == direction_between(b, c):
                return True
        return False

    for sp in sorted([e for e in entities if e.kind == "splitter"],
                     key=lambda z: z.entity_id):
        belts, cells, blocked = build_maps()
        if sp.direction in (0, 4, 8, 12) and back_fed(
                list(footprint_cells(sp.x, sp.y, sp.width, sp.height)), sp.direction, belts):
            continue
        cur_cells = set(footprint_cells(sp.x, sp.y, sp.width, sp.height))
        applied = False
        for nd in (8, 0, 4, 12):
            if nd in (0, 8):
                w, h = 2, 1
            else:
                w, h = 1, 2
            for ox in range(sp.x - 2, sp.x + 3):
                for oy in range(sp.y - 2, sp.y + 3):
                    cand = set(footprint_cells(ox, oy, w, h))
                    if cand == cur_cells and nd == sp.direction:
                        continue
                    if any(c in blocked and c not in cur_cells for c in cand):
                        continue
                    # cells must be current splitter cells, same-net belts, or free
                    cover_belts: list[Entity] = []
                    ok = True
                    for c in cand:
                        be = belts.get(c)
                        if be is not None:
                            if be.net_id != sp.net_id or str((be.extra or {}).get("role") or "").endswith("_stub"):
                                ok = False
                                break
                            cover_belts.append(be)
                        # free cells allowed
                    if not ok:
                        continue
                    if not back_fed(list(cand), nd, belts):
                        continue
                    # front checks; may add a merge belt on an empty front cell
                    add: list[Entity] = []
                    dx, dy = DIRS[nd]
                    for c in cand:
                        f = (c[0] + dx, c[1] + dy)
                        fe = belts.get(f)
                        if fe is not None and fe.net_id == sp.net_id:
                            continue
                        if fe is not None or (f in blocked and f not in cur_cells):
                            ok = False
                            break
                        # empty front: find an adjacent same-net belt to merge into
                        nb = None
                        for mdx, mdy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                            q = (f[0] + mdx, f[1] + mdy)
                            qe = belts.get(q)
                            if (qe is not None and qe.net_id == sp.net_id
                                    and q != c and q not in cur_cells):
                                nb = q
                                break
                        if nb is None:
                            ok = False
                            break
                        add.append(Entity(
                            entity_id=f"belt:{sp.net_id}:{f[0]}:{f[1]}",
                            name=(cover_belts[0].name if cover_belts else "transport-belt"),
                            kind="belt", x=f[0], y=f[1], width=1, height=1,
                            direction=direction_between(f, nb), layer="belts",
                            item=sp.item, net_id=sp.net_id, electric=False,
                            extra={"merge": True}))
                    if not ok:
                        continue
                    # connectivity guard
                    net = next((n for n in nets if n.net_id == sp.net_id), None)
                    if net is not None:
                        before = _belt_net_components(entities, net)
                        removed = {e.entity_id for e in cover_belts} | {sp.entity_id}
                        trial = [e for e in entities if e.entity_id not in removed] + add
                        trial.append(Entity(
                            entity_id=sp.entity_id, name="splitter", kind="splitter",
                            x=ox, y=oy, width=w, height=h, direction=nd,
                            item=sp.item, net_id=sp.net_id, layer="belts",
                            extra={k: v for k, v in (sp.extra or {}).items()
                                   if k in ("belt", "sprite_shift", "sprite_size")}))
                        if _belt_net_components(trial, net) > before:
                            continue
                    # apply: drop old splitter + covered belts, add new splitter + merges
                    remove_ids = {e.entity_id for e in cover_belts} | {sp.entity_id}
                    entities = [e for e in entities if e.entity_id not in remove_ids]
                    new_sp = Entity(
                        entity_id=sp.entity_id, name="splitter", kind="splitter",
                        x=ox, y=oy, width=w, height=h, direction=nd,
                        item=sp.item, net_id=sp.net_id, layer="belts",
                        extra={k: v for k, v in (sp.extra or {}).items()
                               if k in ("belt", "sprite_shift", "sprite_size")})
                    smeta = reg.sprites.get("splitter") or {}
                    sd = (smeta.get("directions") or {}).get(
                        {0: "north", 4: "east", 8: "south", 12: "west"}[nd])
                    if sd:
                        sc = float(sd.get("scale", 0.5) or 0.5)
                        new_sp.extra["sprite_shift"] = [float(v) for v in (sd.get("shift") or [0, 0])]
                        new_sp.extra["sprite_size"] = [
                            float(sd.get("width", 160) or 160) * sc,
                            float(sd.get("height", 70) or 70) * sc]
                    elif nd in SPLITTER_SPRITE:
                        fb = SPLITTER_SPRITE[nd]
                        new_sp.extra["sprite_shift"] = list(fb["shift"])
                        new_sp.extra["sprite_size"] = list(fb["size"])
                    entities.append(new_sp)
                    entities.extend(add)
                    warnings.append({
                        "code": "splitter_reoriented", "severity": "info",
                        "net": sp.net_id, "tile": [ox, oy],
                        "message": f"splitter {sp.entity_id} reoriented to dir {nd} "
                                   f"at {_fmt_cells(ox, oy, w, h)}"})
                    applied = True
                    break
                if applied:
                    break
            if applied:
                break
    return entities, warnings


def _fmt_cells(ox, oy, w, h):
    return [list(c) for c in footprint_cells(ox, oy, w, h)]


def place_splitters(entities: list[Entity], nets: list[Net], reg: Registry,
                    cfg: Config) -> tuple[list[Entity], list[dict], set[str]]:
    """Replace deterministic belt T-junctions with 2x1 splitter entities.

    A splitter is placed on a junction tile and an adjacent real belt when the
    footprint follows the prototype axis (2x1 for N/S flow, 1x2 for E/W).  Every
    footprint cell must be an existing regular belt of the same net; port stubs
    and inserter pickup/drop tiles are hard and are never covered or removed.
    Low-rate merges stay as side-load belts (``splitter_skipped_sideload``) and
    degree-4 crossings stay as plain belts (``splitter_skipped_4way``); an
    impossible T-junction keeps a plain belt (``splitter_fallback``).  The
    entity carries ``extra.belt`` (belt surface under the structure) plus
    ``sprite_shift``/``sprite_size``.
    """
    # Underground entries/exits are surface belts and must not be covered.
    belt_ents = [e for e in entities if e.kind == "belt"]
    by_tile = {(e.x, e.y): e for e in belt_ents}
    hard: set[tuple[int, int]] = set()
    for e in entities:
        if e.kind in ("machine", "inserter", "pipe", "pole", "terminal", "pump", "splitter"):
            for c in footprint_cells(e.x, e.y, e.width, e.height):
                hard.add(c)
        elif e.kind == "belt" and str((e.extra or {}).get("role", "")).endswith("_stub"):
            # Port stubs must never be covered/deleted by a splitter.
            hard.add((e.x, e.y))
        if e.kind == "belt" and (e.extra or {}).get("lane"):
            # A compact lane is a fixed straight row; never cover it.
            hard.add((e.x, e.y))
        if e.kind == "belt" and (e.extra or {}).get("through"):
            # A through output drops onto this belt: never replace it with a
            # splitter (the inserter needs a real belt surface).
            hard.add((e.x, e.y))
        if e.kind == "inserter":
            for d in (e.pickup_direction, e.drop_direction):
                if d is not None:
                    dx, dy = DIRS[d]
                    hard.add((e.x + dx, e.y + dy))
    splitter_name = "splitter"

    def sprite_extra(name: str, direction: int) -> dict:
        """Natural sprite size and prototype shift for the splitter PNG."""
        meta = reg.sprites.get(name) or reg.sprites.get("splitter") or {}
        dirs_meta = meta.get("directions") or {}
        dname = {0: "north", 4: "east", 8: "south", 12: "west"}.get(direction)
        d = dirs_meta.get(dname) if dname else None
        if not d:
            fallback = SPLITTER_SPRITE.get(direction)
            if fallback:
                return {"sprite_shift": list(fallback["shift"]),
                        "sprite_size": list(fallback["size"])}
            return {}
        sc = float(d.get("scale", 0.5) or 0.5)
        return {
            "sprite_shift": [float(v) for v in (d.get("shift") or [0, 0])],
            "sprite_size": [float(d.get("width", 160) or 160) * sc,
                            float(d.get("height", 70) or 70) * sc],
        }

    splitters: list[Entity] = []
    warnings: list[dict] = []
    removed_ids: set[str] = set()
    covered: set[tuple[int, int]] = set()
    ug_tiles = {(e.x, e.y) for e in belt_ents
                if e.extra.get("underground") in ("input", "output")}
    # Splitter outputs are only legal when they land on a same-net belt or a
    # real belt endpoint (machine/terminal/inserter).  Compact lanes make the
    # junction neighbourhood very tight, and a splitter placed on a curve tile
    # would otherwise drop one output into empty ground (or, worse, into a
    # foreign net).  In compact mode we simply keep the plain belts in that
    # case (the junction stays connected through the belts/curves).
    end_tiles: set[tuple[int, int]] = set()
    if cfg.place.compact_ports:
        for ee in entities:
            if ee.kind in ("machine", "terminal", "inserter"):
                for c in footprint_cells(ee.x, ee.y, ee.width, ee.height):
                    end_tiles.add(c)
    net_by_id = {n.net_id: n for n in nets if n.kind == "belt"}
    # Footprint axis follows the prototype collision box: N/S flow is 2x1
    # (two parallel lanes side by side), E/W flow is 1x2.  The footprint is
    # never rotated to dirs[0].
    ORIENT_NS = (2, 1, (0, 8))
    ORIENT_EW = (1, 2, (4, 12))
    for tile in sorted(by_tile):
        e = by_tile[tile]
        if tile in covered or tile in hard or tile in ug_tiles:
            continue
        neigh = [
            ne for (dx, dy) in ((1, 0), (-1, 0), (0, 1), (0, -1))
            if (ne := by_tile.get((tile[0] + dx, tile[1] + dy))) is not None
            and ne.net_id == e.net_id and ne.entity_id != e.entity_id
        ]
        if len(neigh) < 3:
            continue
        if len(neigh) >= 4:
            warnings.append({"code": "splitter_skipped_4way", "severity": "info",
                             "net": e.net_id, "tile": [tile[0], tile[1]],
                             "message": f"4-way junction at {tile} left as plain belts"})
            continue
        # Directed classification: a neighbour whose belt points at the junction
        # feeds it (merge input); every other same-net neighbour takes flow away
        # (split output, including turns/side-loads).
        incoming = []
        outgoing = []
        for ne in neigh:
            n = (ne.x, ne.y)
            if ne.direction == direction_between(n, tile):
                incoming.append(ne)
            else:
                outgoing.append(ne)
        if len(incoming) + len(outgoing) < 3:
            continue
        if len(incoming) >= 2 and len(outgoing) >= 2:
            # A crossing cannot be represented by one 2x1 splitter; leave plain
            # belts and note it (two splitters/crossing is next).
            warnings.append({"code": "splitter_skipped_4way", "severity": "info",
                             "net": e.net_id, "tile": [tile[0], tile[1]],
                             "message": f"4-way junction at {tile} left as plain belts"})
            continue
        merge = len(incoming) >= 2
        split = len(incoming) <= 1 and len(outgoing) >= 2
        if not merge and not split:
            continue
        if merge:
            net = net_by_id.get(e.net_id or "")
            cap = net.capacity if net is not None else 0.0
            rate = net.rate if net is not None else 0.0
            # A side-loaded merge at low rate does not need a splitter: a belt
            # takes side input at up to ~half its capacity.  Only merges near
            # full belt capacity become a real splitter.
            if net is not None and cap > 0 and rate <= 0.5 * cap:
                warnings.append({"code": "splitter_skipped_sideload", "severity": "info",
                                 "net": e.net_id, "tile": [tile[0], tile[1]],
                                 "rate": round(rate, 6), "capacity": round(cap, 6),
                                 "message": f"low-rate merge at {tile} kept as a "
                                            f"side-load belt"})
                continue
        net_obj = net_by_id.get(e.net_id or "")
        if split and net_obj is not None:
            # A side-tap branch that feeds only one sink does not need a
            # splitter: the main line side-loads it.  Keep splitters only for
            # true splits (a branch with >=2 sinks).
            net_tiles = {t for t, ne in by_tile.items() if ne.net_id == e.net_id}
            sink_tiles = {(s.x, s.y) for s in net_obj.sinks}
            side = [ne for ne in outgoing
                    if direction_between(tile, (ne.x, ne.y)) not in
                    (e.direction, OPP[e.direction])]
            sidetap = False
            counts: dict[tuple[int, int], int] = {}
            for ne in outgoing:
                visited: set[tuple[int, int]] = set()
                stack = [(ne.x, ne.y)]
                seen_sinks = 0
                while stack:
                    t = stack.pop()
                    if t in visited or t == tile or t not in net_tiles:
                        continue
                    visited.add(t)
                    if t in sink_tiles:
                        seen_sinks += 1
                    ent = by_tile.get(t)
                    if ent is None:
                        continue
                    dx, dy = DIRS[ent.direction]
                    nt = (t[0] + dx, t[1] + dy)
                    if nt in net_tiles and nt != tile and nt not in visited:
                        stack.append(nt)
                counts[(ne.x, ne.y)] = seen_sinks
            for nb in side:
                if counts.get((nb.x, nb.y), 0) <= 1:
                    sidetap = True
                    break
            if sidetap:
                warnings.append({"code": "splitter_skipped_sidetap", "severity": "info",
                                 "net": e.net_id, "tile": [tile[0], tile[1]],
                                 "message": f"side-tap at {tile} feeds one sink; "
                                            f"kept as a side-load belt"})
                continue
        if e.direction in (4, 12):
            orientations: tuple[tuple[int, int, tuple[int, ...]], ...] = (ORIENT_EW,)
        elif e.direction in (0, 8):
            orientations = (ORIENT_NS,)
        else:
            orientations = (ORIENT_NS, ORIENT_EW)
        candidates: list[tuple[int, int, int, int, int, list[str], int]] = []
        for w, h, dirs in orientations:
            for ox, oy in ((tile[0], tile[1]), (tile[0] - (w - 1), tile[1] - (h - 1))):
                cells = [(ox + i, oy + j) for i in range(w) for j in range(h)]
                ok = True
                to_remove: list[str] = []
                for c in cells:
                    if c in covered or c in hard or c in ug_tiles:
                        ok = False
                        break
                    ne = by_tile.get(c)
                    if ne is None:
                        # Every splitter cell must already be a real belt; never
                        # cover an empty tile or an inserter drop target.
                        ok = False
                        break
                    if ne.entity_id == e.entity_id:
                        continue
                    if (ne.net_id != e.net_id
                            or str((ne.extra or {}).get("role", "")).endswith("_stub")):
                        ok = False
                        break
                    to_remove.append(ne.entity_id)
                if not ok:
                    continue
                d = e.direction if e.direction in dirs else dirs[0]
                if cfg.place.compact_ports:
                    sdx, sdy = DIRS[d]
                    output_ok = True
                    for c in cells:
                        out = (c[0] + sdx, c[1] + sdy)
                        ne2 = by_tile.get(out)
                        if ne2 is not None:
                            if ne2.net_id != e.net_id:
                                output_ok = False
                                break
                        elif out not in end_tiles:
                            output_ok = False
                            break
                    if not output_ok:
                        continue
                dir_penalty = 0 if d == e.direction else 1
                # prefer covering real same-net branch tiles, then keep the flow axis
                candidates.append((-len(to_remove), dir_penalty, w, ox, oy, to_remove, d))
        if not candidates:
            # The correct flow-axis footprint has no room; keeping a plain belt
            # is a cosmetic fallback (the junction is still connected).
            warnings.append({"code": "splitter_fallback", "severity": "info",
                             "net": e.net_id, "tile": [tile[0], tile[1]],
                             "message": f"junction at {tile} kept as a plain belt (no room for splitter)"})
            continue
        candidates.sort(key=lambda c: (c[0], c[1], c[2], c[3], c[4]))
        _pref, _pen, w, ox, oy, to_remove, d = candidates[0]
        # height is implied: horizontal 2x1, vertical 1x2
        h = 1 if w == 2 else 2
        cells_set = {(ox + i, oy + j) for i in range(w) for j in range(h)}
        covered |= cells_set
        hard |= cells_set
        removed_ids |= set(to_remove)
        removed_ids.add(e.entity_id)
        splitters.append(Entity(
            entity_id=f"splitter:{e.net_id}:{ox}:{oy}", name=splitter_name, kind="splitter",
            x=ox, y=oy, width=w, height=h, direction=d, layer="belts",
            item=e.item, net_id=e.net_id, flow=None, electric=False,
            extra={"schematic": True, "junctions": len(neigh), "belt": e.name,
                   **sprite_extra(splitter_name, d)},
        ))
    return splitters, warnings, removed_ids


# ---------------------------------------------------------------------------
# Fluids
# ---------------------------------------------------------------------------
_PIPE_STEP_DIR = {(0, -1): 0, (1, 0): 4, (0, 1): 8, (-1, 0): 12}
_PIPE_AXES = ((1, 0), (0, 1))
_PIPE_NEIGH = ((1, 0), (0, 1), (-1, 0), (0, -1))


def _pipe_ground_tier(reg: Registry) -> tuple[str, int]:
    """Name and max interior length of the pipe-to-ground tier."""
    name = "pipe-to-ground" if "pipe-to-ground" in reg.pipes else ""
    tier = reg.pipes.get(name) if name else None
    maxd = int(getattr(tier, "underground_max", 10) or 10) if tier is not None else 10
    return (name or "pipe"), max(1, maxd)


def _resolve_pipe_crossings(fluid: str, tiles: set[tuple[int, int]], new_entities: list[Entity],
                            entities: list[Entity], all_pipe_tiles: set[tuple[int, int]],
                            hard_occ: set[tuple[int, int]], terminals_all: set[tuple[int, int]],
                            bounds: tuple[int, int, int, int], reg: Registry,
                            surface_name: str = "pipe",
                            ) -> tuple[list[tuple[tuple[int, int], tuple[int, int]]], list[dict]]:
    """Replace a later manifold's same-tile crossings with real pipe-to-ground pairs.

    A fluid may cross *under* an earlier manifold: the crossing run disappears
    from the surface and becomes the interior of one input/output pair (the
    earlier fluid's surface pipe stays in the interior, which is legal).  A
    crossing at a bend cannot be tunnelled straight, so the crossing tile is
    removed and the two (or more) branches are reconnected through a free tile.
    Every endpoint pair is kept collinear and within the tier max distance.
    """
    pipe_name, maxd = _pipe_ground_tier(reg)
    links: list[tuple[tuple[int, int], tuple[int, int]]] = []
    warnings: list[dict] = []

    def pipes() -> list[Entity]:
        return [e for e in entities if e.kind == "pipe"] + \
               [e for e in new_entities if e.kind == "pipe"]

    def by_tile_map() -> dict[tuple[int, int], list[Entity]]:
        out: dict[tuple[int, int], list[Entity]] = {}
        for e in pipes():
            out.setdefault((e.x, e.y), []).append(e)
        return out

    def path_pipe(t: tuple[int, int]) -> Entity | None:
        for e in new_entities:
            if e.kind == "pipe" and e.fluid == fluid and (e.x, e.y) == t:
                return e
        return None

    def fluid_nbrs(t: tuple[int, int], by_tile) -> set[tuple[int, int]]:
        return {(t[0] + dx, t[1] + dy) for dx, dy in _PIPE_NEIGH
                if any(pe.fluid == fluid for pe in by_tile.get((t[0] + dx, t[1] + dy), ()))}

    def nbr_dirs(t: tuple[int, int], by_tile) -> set[tuple[int, int]]:
        return {(dx, dy) for dx, dy in _PIPE_NEIGH
                if any(pe.fluid == fluid for pe in by_tile.get((t[0] + dx, t[1] + dy), ()))}

    def is_dup(t: tuple[int, int], by_tile) -> bool:
        return any(pe.fluid != fluid for pe in by_tile.get(t, ()))

    def straight_run(t: tuple[int, int], by_tile):
        nd = nbr_dirs(t, by_tile)
        if len(nd) != 2:
            return None
        for step in _PIPE_AXES:
            back = (-step[0], -step[1])
            if step not in nd or back not in nd:
                continue
            run = [t]
            cur = t
            while True:
                nxt = (cur[0] + step[0], cur[1] + step[1])
                if nxt not in tiles or not is_dup(nxt, by_tile):
                    break
                if nbr_dirs(nxt, by_tile) != {step, back}:
                    break
                run.append(nxt)
                cur = nxt
            cur = t
            while True:
                prv = (cur[0] - step[0], cur[1] - step[1])
                if prv not in tiles or not is_dup(prv, by_tile):
                    break
                if nbr_dirs(prv, by_tile) != {step, back}:
                    break
                run.insert(0, prv)
                cur = prv
            return run, step
        return None

    def endpoint_ok(t: tuple[int, int], cross: tuple[int, int], by_tile) -> bool:
        if t in terminals_all:
            return False
        if path_pipe(t) is None:
            return False
        if not all(pe.fluid == fluid and pe.underground not in ("input", "output")
                   for pe in by_tile.get(t, ())):
            return False
        ground = (2 * t[0] - cross[0], 2 * t[1] - cross[1])
        # Replacing a surface pipe must keep its outward connection and every
        # branch. Only the underground side and the ground side can survive.
        neighbors = fluid_nbrs(t, by_tile) | {
            (t[0] + dx, t[1] + dy) for dx, dy in _PIPE_NEIGH
            if (t[0] + dx, t[1] + dy) in terminals_all
        }
        return (ground in neighbors and neighbors <= {ground, cross}
                and all(pe.fluid == fluid
                        and _pipe_allows(pe, direction_between(ground, t))
                        for pe in by_tile.get(ground, ())))

    def remove_path_pipe(t: tuple[int, int]) -> Entity | None:
        e = path_pipe(t)
        if e is None:
            return None
        new_entities.remove(e)
        tiles.discard(t)
        if not any((pe.x, pe.y) == t for pe in pipes()):
            all_pipe_tiles.discard(t)
        return e

    def detour(crossing: set[tuple[int, int]], by_tile) -> bool:
        """Reconnect the boundary of a crossing before committing a bypass."""
        if any(path_pipe(t) is None for t in crossing):
            return False
        nbrs = sorted({neighbor for t in crossing for neighbor in fluid_nbrs(t, by_tile)
                       if neighbor not in crossing and not is_dup(neighbor, by_tile)})
        if len(nbrs) < 2:
            return False
        # Free tiles: empty, inside bounds, not a hard obstacle/terminal.
        connected: set[tuple[int, int]] = {nbrs[0]}
        added: list[Entity] = []
        ok = True
        for target in nbrs[1:]:
            parents: dict[tuple[int, int], tuple[int, int] | None] = {}
            q = sorted(connected)
            for c in q:
                parents[c] = None
            head = 0
            found: tuple[int, int] | None = None
            while head < len(q):
                cur = q[head]
                head += 1
                if cur == target:
                    found = cur
                    break
                for dx, dy in _PIPE_NEIGH:
                    nb = (cur[0] + dx, cur[1] + dy)
                    if nb in parents or nb in crossing:
                        continue
                    d = _PIPE_STEP_DIR[(dx, dy)]
                    if any(pe.fluid == fluid and not _pipe_allows(pe, d)
                           for pe in by_tile.get(cur, ())):
                        continue
                    if any(
                        pe.fluid != fluid or not _pipe_allows(pe, OPP[d])
                        for pe in by_tile.get(nb, ())
                    ):
                        continue
                    if nb != target:
                        if nb in hard_occ or nb in terminals_all:
                            continue
                        if not (bounds[0] <= nb[0] <= bounds[2] and bounds[1] <= nb[1] <= bounds[3]):
                            continue
                    parents[nb] = cur
                    q.append(nb)
            if found is None:
                ok = False
                break
            path: list[tuple[int, int]] = []
            walk: tuple[int, int] | None = found
            while walk is not None and walk not in connected:
                path.append(walk)
                walk = parents.get(walk)
            path.reverse()
            new_tiles = [p for p in path if p not in by_tile]
            for p in new_tiles:
                e = Entity(entity_id=f"pipe:{fluid}:{p[0]}:{p[1]}", name=surface_name,
                           kind="pipe", x=p[0], y=p[1], width=1, height=1, direction=0,
                           layer="pipes", fluid=fluid, net_id=f"netfluid:{fluid}",
                           electric=False)
                added.append(e)
                tiles.add(p)
                all_pipe_tiles.add(p)
                by_tile.setdefault(p, []).append(e)
            connected.update(path)
        if not ok:
            for e in added:
                tiles.discard((e.x, e.y))
                all_pipe_tiles.discard((e.x, e.y))
            return False
        for t in sorted(crossing):
            remove_path_pipe(t)
        for e in added:
            new_entities.append(e)
        return True

    for _ in range(4096):
        by_tile = by_tile_map()
        dups = sorted(t for t in tiles if is_dup(t, by_tile))
        if not dups:
            break
        progressed = False
        for t in dups:
            run = straight_run(t, by_tile)
            if run is not None:
                run_tiles, step = run
                if len(run_tiles) > maxd:
                    run = None
                elif not all(path_pipe(rt) is not None for rt in run_tiles):
                    run = None
                elif any(pe.underground in ("input", "output")
                         for rt in run_tiles for pe in by_tile.get(rt, ())
                         if pe.fluid != fluid):
                    run = None
            if run is not None:
                run_tiles, step = run
                input_t = (run_tiles[0][0] - step[0], run_tiles[0][1] - step[1])
                output_t = (run_tiles[-1][0] + step[0], run_tiles[-1][1] + step[1])
                if not (endpoint_ok(input_t, run_tiles[0], by_tile)
                        and endpoint_ok(output_t, run_tiles[-1], by_tile)):
                    if detour({t}, by_tile):
                        progressed = True
                        break
                    continue
                for rt in run_tiles:
                    remove_path_pipe(rt)
                ein = path_pipe(input_t)
                eout = path_pipe(output_t)
                if ein is None or eout is None:  # pragma: no cover - guard
                    continue
                pid = (f"pp:{fluid}:{input_t[0]}:{input_t[1]}:"
                       f"{output_t[0]}:{output_t[1]}")
                d = _PIPE_STEP_DIR[step]
                ein.name = pipe_name
                ein.underground = "input"
                ein.pair_id = pid
                ein.pair_distance = len(run_tiles)
                ein.direction = d
                ein.extra.pop("underground", None)
                ein.extra.pop("pair_id", None)
                eout.name = pipe_name
                eout.underground = "output"
                eout.pair_id = pid
                eout.pair_distance = len(run_tiles)
                eout.direction = d
                eout.extra.pop("underground", None)
                eout.extra.pop("pair_id", None)
                links.append((input_t, output_t))
                progressed = True
                break
            # Non-straight crossing (bend/junction): reroute through a free tile.
            if detour({t}, by_tile):
                progressed = True
                break
        if not progressed:
            current = by_tile_map()
            remaining = sorted(t for t in tiles if is_dup(t, current))
            if len(remaining) > 1 and detour(set(remaining), current):
                continue
            if remaining:
                for t in remaining:
                    remove_path_pipe(t)
                # The rejected run may have left an exposed surface pipe
                # alongside the foreign manifold. Keep only separated pieces.
                current = by_tile_map()
                contaminated = set()
                for t in sorted(tiles - terminals_all):
                    pipe = path_pipe(t)
                    if pipe is None:
                        continue
                    for (dx, dy), direction in _PIPE_STEP_DIR.items():
                        if _pipe_allows(pipe, direction) and any(
                            other.fluid != fluid and _pipe_allows(other, OPP[direction])
                            for other in current.get((t[0] + dx, t[1] + dy), ())
                        ):
                            contaminated.add(t)
                for entry, exit_ in links[:]:
                    if entry in contaminated or exit_ in contaminated:
                        contaminated.update((entry, exit_))
                        links.remove((entry, exit_))
                for t in sorted(contaminated):
                    remove_path_pipe(t)
                warnings.append({
                    "code": "pipe_crossing_unresolved", "severity": "error",
                    "fluid": fluid, "tiles": [list(t) for t in remaining[:8]],
                    "message": f"{fluid}: {len(remaining)} same-tile crossing(s) could "
                               f"not be tunnelled or detoured; conflicting pipes were rejected"})
            break
    return links, warnings


def _pipe_step_cost(prev: tuple[int, int], n: tuple[int, int], din: int, dout: int,
                    terminals_all: set[tuple[int, int]], foreign_pipes: set[tuple[int, int]],
                    foreign_ug: set[tuple[int, int]], foreign_adj: set[tuple[int, int]],
                    other_ports: set[tuple[int, int]], other_ports_adj: set[tuple[int, int]],
                    other_ports_adj2: set[tuple[int, int]],
                    hard_occ: set[tuple[int, int]]) -> int | None:
    """Cost of moving a fluid pipe from ``prev`` to ``n`` (``None`` = forbidden).

    Different fluids may not touch on a side; crossing another manifold is only
    allowed straight (the crossing becomes a pipe-to-ground tunnel) and never
    through an existing pipe-to-ground endpoint.  A two-tile ring around every
    *other* fluid's port stays free so that port always has an approach.
    """
    if n in terminals_all:
        return 1
    if n in other_ports_adj2:
        return None
    if n in foreign_pipes:
        if n in foreign_ug:
            return None
        if prev in foreign_pipes and din != dout:
            return None
        return 30
    if prev in foreign_pipes:
        return 1
    if n in foreign_adj or n in other_ports or n in other_ports_adj or n in hard_occ:
        return None
    return 1


def _crossing_exit_clean(prev: tuple[int, int], n: tuple[int, int], dx: int, dy: int,
                         foreign_pipes: set[tuple[int, int]], foreign_ug: set[tuple[int, int]],
                         hard_occ: set[tuple[int, int]], other_ports: set[tuple[int, int]],
                         other_ports_adj2: set[tuple[int, int]],
                         bounds: tuple[int, int, int, int], maxd: int) -> bool:
    """A straight tunnel under a manifold needs clean endpoints.

    The approach tile (future input) and the exit tile (future output) may be
    adjacent only to the tunnel interior; any other foreign neighbour would
    still mix in game, so the crossing is rejected and routed around.
    """
    for ex, ey in _PIPE_NEIGH:
        if (ex, ey) == (dx, dy):
            continue
        if (prev[0] + ex, prev[1] + ey) in foreign_pipes:
            return False
    run = 1
    cur = n
    while True:
        nxt = (cur[0] + dx, cur[1] + dy)
        if nxt not in foreign_pipes:
            exit_t = nxt
            break
        if nxt in foreign_ug or run >= maxd:
            return False
        run += 1
        cur = nxt
    if not (bounds[0] <= exit_t[0] <= bounds[2] and bounds[1] <= exit_t[1] <= bounds[3]):
        return False
    if exit_t in hard_occ or exit_t in other_ports or exit_t in other_ports_adj2:
        return False
    for ex, ey in _PIPE_NEIGH:
        q = (exit_t[0] + ex, exit_t[1] + ey)
        if q == cur:
            continue
        if q in foreign_pipes:
            return False
    return True


def route_fluid_nets(entities: list[Entity], blocks, plan, reg: Registry, cfg: Config,
                     terminals: list[Terminal], occupied: set[tuple[int, int]], *,
                     item_fronts=None, fluid_fronts=None) -> tuple[list[Entity], list[Net], list[dict], dict]:
    pipe_name = cfg.tiers.pipe_max or "pipe"
    _, ug_max = _pipe_ground_tier(reg)
    cap = cfg.route.pipe_capacity
    xs = [e.x for e in entities] + [e.x + e.width for e in entities] + [t.x for t in terminals]
    ys = [e.y for e in entities] + [e.y + e.height for e in entities] + [t.y for t in terminals]
    if not xs:
        return [], [], [], {}
    m = cfg.place.margin
    bounds = (min(xs) - m, min(ys) - m, max(xs) + m, max(ys) + m)
    prod: dict[str, list[tuple[int, int]]] = defaultdict(list)
    cons: dict[str, list[tuple[int, int]]] = defaultdict(list)
    rates_prod: dict[str, float] = defaultdict(float)
    rates_cons: dict[str, float] = defaultdict(float)
    pref: dict[tuple[int, int], PortRef] = {}
    for b in blocks:
        for p in b.ports:
            if p.kind != "fluid":
                continue
            if p.role == "output":
                prod[p.item].append((p.x, p.y))
                rates_prod[p.item] += p.flow
            else:
                cons[p.item].append((p.x, p.y))
                rates_cons[p.item] += p.flow
            pref[(p.x, p.y)] = PortRef(block_id=b.block_id, port_id=p.port_id, x=p.x, y=p.y, direction=p.direction)
    for term in terminals:
        if term.kind != "fluid":
            continue
        (prod if term.role == "producer" else cons)[term.item].append((term.x, term.y))
        if term.role == "producer":
            rates_prod[term.item] += 0.0
    occ = set(occupied)
    for term in terminals:
        occ.add((term.x, term.y))
    all_pipe_tiles: set[tuple[int, int]] = {(e.x, e.y) for e in entities if e.kind == "pipe"}
    hard_occ = (set(occ) - all_pipe_tiles) | set(item_fronts or ())
    base_hard_occ = hard_occ
    # Reserve item-port aprons so fluids never occupy a belt approach tile.
    for b in blocks:
        for p in b.ports:
            if p.kind == "item":
                dx, dy = DIRS[p.direction]
                at = (p.x + dx, p.y + dy) if p.role == "output" else (p.x - dx, p.y - dy)
                hard_occ.add(at)
    # Item terminals also need a free approach tile for their belt.
    for term in terminals:
        if term.kind == "item":
            hard_occ.add((term.x + 1, term.y) if term.role == "producer"
                         else (term.x - 1, term.y))
    terminal_by_fluid: dict[str, set[tuple[int, int]]] = {}
    for term in terminals:
        if term.kind == "fluid":
            terminal_by_fluid.setdefault(term.item, set()).add((term.x, term.y))
    new_entities: list[Entity] = []
    nets: list[Net] = []
    warnings: list[dict] = []
    flow_report: dict[str, dict] = {}
    fluid_pipes: dict[str, set[tuple[int, int]]] = {}
    fluids = sorted(set(prod) | set(cons))
    fluid_ports = {f: set(prod.get(f, [])) | set(cons.get(f, [])) for f in fluids}
    # Route hardest (most ports) first so the most constrained fluid gets space.
    fluid_order = sorted(fluids, key=lambda f: (-len(fluid_ports[f]), f))
    routed_pipes: set[tuple[int, int]] = set()
    routed_ports: set[tuple[int, int]] = set()
    for fluid in fluid_order:
        hard_occ = base_hard_occ | {tile for tile, owner in (fluid_fronts or {}).items() if owner != fluid}
        srcs = prod.get(fluid, [])
        snks = cons.get(fluid, [])
        backpressure = (plan.surplus_mode.get(fluid) == "backpressure"
                        and fluid in plan.surplus)
        if backpressure:
            warnings.append({"code": "surplus_backpressure", "severity": "info",
                             "fluid": fluid, "item": fluid,
                             "rate": round(float(plan.surplus.get(fluid, 0.0)), 6),
                             "mode": "backpressure",
                             "message": f"surplus {plan.surplus.get(fluid, 0.0):.3g}/s of "
                                        f"{fluid} fills the pipe; no terminal is routed"})
        if not srcs or not snks:
            if backpressure and srcs and not snks:
                bp_tiles = sorted(set(srcs))
                src_refs = [pref[(x, y)] for x, y in srcs if (x, y) in pref]
                for term in terminals:
                    if term.kind == "fluid" and term.item == fluid:
                        src_refs.append(PortRef(block_id=term.entity_id,
                                                port_id=term.entity_id,
                                                x=term.x, y=term.y, direction=4))
                nets.append(Net(
                    net_id=f"netfluid:{fluid}", kind="pipe", item=fluid,
                    rate=round(max(rates_prod.get(fluid, 0.0), 0.0), 6),
                    capacity=cap, util=0.0,
                    source=src_refs[0] if src_refs else None, sinks=[],
                    tiles=[[x, y] for (x, y) in bp_tiles], deficit=0.0,
                    policy="surplus_backpressure",
                ))
            continue
        terminals_all = set(srcs) | set(snks)
        other_ports: set[tuple[int, int]] = set()
        for f2 in fluids:
            if f2 != fluid:
                other_ports |= fluid_ports[f2] | terminal_by_fluid.get(f2, set())
        # A pipe may not touch a different fluid on a side (Factorio would mix
        # them).  Keep one empty tile between manifolds, and allow a *straight*
        # crossing that our pipe-to-ground pass turns into a real tunnel.
        foreign_pipes: set[tuple[int, int]] = {
            (e.x, e.y) for e in entities
            if e.kind == "pipe" and e.fluid != fluid}
        foreign_pipes |= {(e.x, e.y) for e in new_entities
                          if e.kind == "pipe" and e.fluid != fluid}
        foreign_ug: set[tuple[int, int]] = {
            (e.x, e.y) for e in [*entities, *new_entities]
            if e.kind == "pipe" and e.fluid != fluid
            and e.underground in ("input", "output")}
        foreign_adj: set[tuple[int, int]] = {
            (t[0] + dx, t[1] + dy) for t in foreign_pipes for dx, dy in _PIPE_NEIGH}
        foreign_adj -= foreign_pipes
        # Reserve the ring around every *other* fluid's port so this manifold
        # never walls off a port it will have to connect to later.
        other_ports_adj: set[tuple[int, int]] = {
            (t[0] + dx, t[1] + dy) for t in other_ports for dx, dy in _PIPE_NEIGH}
        other_ports_adj -= other_ports
        other_ports_adj2: set[tuple[int, int]] = {
            (t[0] + dx, t[1] + dy) for t in other_ports_adj for dx, dy in _PIPE_NEIGH}
        other_ports_adj2 -= other_ports | other_ports_adj

        # multi-source Dijkstra seeded at producers.  State carries the arrival
        # direction and a crossing phase: 0 = normal, 1 = approach tile that
        # *must* be followed by a straight tunnel under a manifold, 2 = under a
        # manifold (must keep going straight).  This makes a tile next to
        # another fluid exist only when a real pipe-to-ground pair follows.
        START = 4
        State = tuple[tuple[int, int], int, int]
        dist: dict[State, int] = {}
        parent: dict[State, State | None] = {}
        pq: list[tuple[int, State]] = []
        for s in sorted(srcs):
            st: State = (s, START, 0)
            dist[st] = 0
            parent[st] = None
            heapq.heappush(pq, (0, st))
        while pq:
            d, st = heapq.heappop(pq)
            if d > dist.get(st, 1e18):
                continue
            t, din, phase = st
            for di, (dx, dy) in enumerate(_PIPE_NEIGH):
                n = (t[0] + dx, t[1] + dy)
                if not (bounds[0] <= n[0] <= bounds[2] and bounds[1] <= n[1] <= bounds[3]):
                    continue
                ns: State
                nc: int
                if phase == 1:
                    if di != din or n not in foreign_pipes or n in foreign_ug:
                        continue
                    ns, nc = (n, di, 2), d + 30
                elif phase == 2:
                    if di != din:
                        continue
                    if n in foreign_pipes:
                        if n in foreign_ug:
                            continue
                        ns, nc = (n, di, 2), d + 30
                    else:
                        if (n in hard_occ or n in other_ports
                                or n in other_ports_adj or n in other_ports_adj2):
                            continue
                        if any((n[0] + ex, n[1] + ey) in foreign_pipes
                               for ex, ey in _PIPE_NEIGH
                               if (n[0] + ex, n[1] + ey) != t):
                            continue
                        ns, nc = (n, di, 0), d + 1
                elif n in foreign_pipes:
                    if n in foreign_ug:
                        continue
                    if not _crossing_exit_clean(
                            t, n, dx, dy, foreign_pipes, foreign_ug, hard_occ,
                            other_ports, other_ports_adj2, bounds, ug_max):
                        continue
                    ns, nc = (n, di, 2), d + 30
                elif n in foreign_adj:
                    ahead = (n[0] + dx, n[1] + dy)
                    if ahead not in foreign_pipes or ahead in foreign_ug:
                        continue
                    if not _crossing_exit_clean(
                            n, ahead, dx, dy, foreign_pipes, foreign_ug, hard_occ,
                            other_ports, other_ports_adj2, bounds, ug_max):
                        continue
                    ns, nc = (n, di, 1), d + 1
                else:
                    step = _pipe_step_cost(t, n, din, di, terminals_all, foreign_pipes,
                                           foreign_ug, foreign_adj, other_ports,
                                           other_ports_adj, other_ports_adj2, hard_occ)
                    if step is None:
                        continue
                    ns, nc = (n, di, 0), d + step
                if nc < dist.get(ns, 1e18):
                    dist[ns] = nc
                    parent[ns] = st
                    heapq.heappush(pq, (nc, ns))
        # union paths from sinks to nearest source
        tiles: set[tuple[int, int]] = set(terminals_all)
        unreachable: list[tuple[int, int]] = []
        for s in snks:
            best: State | None = None
            for di in range(5):
                for phase in range(3):
                    st = (s, di, phase)
                    if st in dist and (best is None or dist[st] < dist[best]):
                        best = st
            if best is None:
                unreachable.append(s)
                continue
            cur: State | None = best
            steps = 0
            while cur is not None and steps < 100000:
                tiles.add(cur[0])
                cur = parent.get(cur)
                steps += 1
        for tt in sorted(tiles):
            if tt in terminals_all:
                all_pipe_tiles.add(tt)
                continue
            if tt in hard_occ:
                if os.environ.get("AITORIO_FLUID_DEBUG"):
                    print(f"[fluid] {fluid}: skip hard_occ path tile {tt}")
                continue
            e = Entity(entity_id=f"pipe:{fluid}:{tt[0]}:{tt[1]}", name=pipe_name, kind="pipe",
                       x=tt[0], y=tt[1], width=1, height=1, direction=0, layer="pipes",
                       fluid=fluid, net_id=f"netfluid:{fluid}", electric=False)
            new_entities.append(e)
            all_pipe_tiles.add(tt)
        # A later manifold must never share a surface tile: cross under with a
        # real pipe-to-ground pair (or detour at a bend).  No fake flags.
        pair_links, pair_warnings = _resolve_pipe_crossings(
            fluid, tiles, new_entities, entities, all_pipe_tiles,
            hard_occ | foreign_adj | other_ports_adj | other_ports_adj2,
            terminals_all, bounds, reg, surface_name=pipe_name)
        if os.environ.get("AITORIO_FLUID_DEBUG"):
            my_pipes = {(e.x, e.y) for e in new_entities if e.kind == "pipe" and e.fluid == fluid}
            orphan = [s for s in snks
                      if not any((s[0] + dx, s[1] + dy) in my_pipes for dx, dy in _PIPE_NEIGH)]
            if orphan:
                print(f"[fluid] {fluid}: sinks with no adjacent pipe {sorted(orphan)}")
        if unreachable:
            warnings.append({
                "code": "fluid_port_unreachable", "severity": "error", "fluid": fluid,
                "ports": [list(t) for t in sorted(unreachable)],
                "message": f"{fluid}: {len(unreachable)} port(s) have no separated "
                           f"pipe path: {sorted(unreachable)[:8]}"})
        warnings.extend(pair_warnings)
        fluid_pipes[fluid] = tiles
        routed_pipes |= tiles
        routed_ports |= fluid_ports[fluid]
        for tt in terminals_all:
            occ.add(tt)
        # max-flow check on the pipe graph (tunnel pairs teleport)
        manifold = {(e.x, e.y): e for e in (*entities, *new_entities)
                    if e.kind == "pipe" and e.fluid == fluid}
        mf = _maxflow(set(manifold) | terminals_all, srcs, snks, cap, links=pair_links,
                      manifold=manifold)
        demand = rates_cons.get(fluid, 0.0)
        deficit = max(0.0, demand - mf)
        flow_report[fluid] = {"demand": round(demand, 6), "max_flow": round(mf, 6),
                              "capacity": cap, "deficit": round(deficit, 6),
                              "tiles": len(tiles)}
        if deficit > 1e-9:
            warnings.append({"code": "fluid_deficit", "fluid": fluid, "deficit": round(deficit, 6),
                             "message": f"pipe network for {fluid} cannot carry {demand:.3f}/s (max {mf:.3f}/s)"})
        src_refs = [pref[(x, y)] for x, y in srcs if (x, y) in pref]
        sink_refs = [pref[(x, y)] for x, y in snks if (x, y) in pref]
        for term in terminals:
            if term.kind == "fluid" and term.item == fluid:
                ref = PortRef(block_id=term.entity_id, port_id=term.entity_id, x=term.x, y=term.y, direction=4)
                (src_refs if term.role == "producer" else sink_refs).append(ref)
        nets.append(Net(net_id=f"netfluid:{fluid}", kind="pipe", item=fluid,
                        rate=round(max(demand, rates_prod.get(fluid, 0.0)), 6), capacity=cap,
                        util=round(min(1.0, demand / cap) if cap else 0.0, 6),
                        source=src_refs[0] if src_refs else None, sinks=sink_refs,
                        tiles=[[x, y] for (x, y) in sorted(tiles)], deficit=round(deficit, 6)))
    return new_entities, nets, warnings, flow_report


def _maxflow(tiles: set[tuple[int, int]], srcs, snks, cap,
             links: list[tuple[tuple[int, int], tuple[int, int]]] | None = None,
             manifold: dict[tuple[int, int], Entity] | None = None) -> float:
    """Simple Dinic max-flow on the pipe tile graph with a super-source/sink.

    ``links`` are pipe-to-ground teleports (input -> output); they bypass the
    surface tiles that the tunnel removed.
    """
    import networkx as nx

    G = nx.DiGraph()
    surface = manifold or {}
    for (x, y) in tiles:
        a = (x, y)
        for d, (dx, dy) in DIRS.items():
            n = (x + dx, y + dy)
            if (n in tiles and (a not in surface or _pipe_allows(surface[a], d))
                    and (n not in surface or _pipe_allows(surface[n], OPP[d]))):
                G.add_edge(a, n, capacity=cap)
    for a, b in links or ():
        if a in tiles and b in tiles:
            G.add_edge(a, b, capacity=cap)
            G.add_edge(b, a, capacity=cap)
    ss, tt = ("SS", 0), ("TT", 0)
    for s in srcs:
        if s in tiles:
            G.add_edge(ss, s, capacity=1e9)
    for t in snks:
        if t in tiles:
            G.add_edge(t, tt, capacity=1e9)
    if ss not in G or tt not in G:
        return 0.0
    try:
        val, _ = nx.maximum_flow(G, ss, tt)
        return float(val)
    except Exception:
        return 0.0


# ---------------------------------------------------------------------------
# Power
# ---------------------------------------------------------------------------
def place_power(entities: list[Entity], cfg: Config, reg: Registry,
                occupied: set[tuple[int, int]], prefer_inside: bool = False,
                *, reserved_poles=(),
                ) -> tuple[list[Entity], list[Wire], dict]:
    allowed_poles = [p for p in (cfg.tiers.pole_types or []) if p in reg.poles]
    if not allowed_poles and cfg.tiers.pole_max in reg.poles:
        allowed_poles = [cfg.tiers.pole_max]  # type: ignore[list-item]
    if not allowed_poles:
        allowed_poles = sorted(reg.poles)[:1]
    # deterministic: prefer the type with the largest supply area, then wire reach, then name
    pole_name = max(allowed_poles, key=lambda n: (reg.poles[n].supply_area, reg.poles[n].wire_reach, n))
    pole = reg.poles[pole_name]
    R = int(math.floor(pole.supply_area))
    reach = pole.wire_reach
    step = max(1, 2 * R)
    # electric entities (machines + inserters + pumps) excluding poles
    elec = [e for e in entities if e.electric and e.kind in ("machine", "inserter", "pump")]
    if not elec:
        return [], [], {"pole_count": 0, "coverage": 1.0}
    xs = [e.x for e in entities] + [e.x + e.width for e in entities]
    ys = [e.y for e in entities] + [e.y + e.height for e in entities]
    minx, maxx = min(xs), max(xs)
    miny, maxy = min(ys), max(ys)
    occ = set(occupied)

    def cells(t):
        return [(t[0] + i, t[1] + j) for i in range(pole.width) for j in range(pole.height)]

    def free(t):
        return all(c not in occ for c in cells(t))

    def occupy(t):
        occ.update(cells(t))

    def coverage_ok(px, py, e):
        # A tile is in Chebyshev range iff the expanded footprint contains the pole.
        return (e.x - R <= px < e.x + e.width + R
                and e.y - R <= py < e.y + e.height + R)

    poles_xy: list[tuple[int, int]] = []
    for tile in reserved_poles:
        if free(tile):
            poles_xy.append(tile)
            occupy(tile)
    # grid nodes anchored at (minx, miny)
    gx0 = minx
    gy0 = miny
    for gy in range(gy0 - step, maxy + step + 1, step):
        for gx in range(gx0 - step, maxx + step + 1, step):
            if gx < minx - step or gy < miny - step:
                continue
            placed = None
            for shift in range(0, step):
                cand = (gx + shift, gy)
                if free(cand) and not any(max(abs(cand[0]-p[0]), abs(cand[1]-p[1])) == 0 for p in poles_xy):
                    placed = cand
                    break
            if placed is None:
                # try shift along column
                for shift in range(1, step):
                    cand = (gx, gy + shift)
                    if free(cand):
                        placed = cand
                        break
            if placed is not None:
                poles_xy.append(placed)
                occupy(placed)

    def covered_all(test_poles):
        positions = set(test_poles)
        return [
            e for e in elec if not any(
                (x, y) in positions
                for x in range(e.x - R, e.x + e.width + R)
                for y in range(e.y - R, e.y + e.height + R)
            )
        ]

    uncovered = covered_all(poles_xy)
    # Wires can pass overhead, but poles occupy their ground footprint.
    for e in sorted(uncovered, key=lambda z: z.entity_id):
        best_free = None
        for dx in range(-R, e.width + R):
            for dy in range(-R, e.height + R):
                cand = (e.x + dx, e.y + dy)
                if cand in poles_xy:
                    continue
                if not coverage_ok(cand[0], cand[1], e):
                    continue
                score = abs(dx) + abs(dy)
                if free(cand):
                    if best_free is None or score < best_free[0]:
                        best_free = (score, cand)
        if best_free:
            poles_xy.append(best_free[1])
            occupy(best_free[1])
    uncovered = covered_all(poles_xy)

    # prune redundant poles while keeping 100% coverage and a connected reach-graph
    def connected_graph(ps):
        if len(ps) <= 1:
            return True
        par = list(range(len(ps)))

        def f(a):
            while par[a] != a:
                par[a] = par[par[a]]
                a = par[a]
            return a

        cell = max(reach, 1e-9)
        grid: dict[tuple[int, int], list[int]] = {}
        for idx, (px, py) in enumerate(ps):
            key = (int(math.floor(px / cell)), int(math.floor(py / cell)))
            grid.setdefault(key, []).append(idx)
        for i, (px, py) in enumerate(ps):
            cx, cy = int(math.floor(px / cell)), int(math.floor(py / cell))
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for j in grid.get((cx + dx, cy + dy), ()):
                        if j <= i:
                            continue
                        if math.dist((px, py), ps[j]) <= reach + 1e-9:
                            ri, rj = f(i), f(j)
                            if ri != rj:
                                par[ri] = rj
        return len({f(i) for i in range(len(ps))}) == 1

    if len(poles_xy) > 1:
        for p in sorted(poles_xy):
            trial = [q for q in poles_xy if q != p]
            if not trial:
                break
            if not covered_all(trial) and connected_graph(trial):
                poles_xy = trial

    # Compact layouts must not let a pole on a far margin inflate the bbox:
    # drop a pole that lies outside the routed-entity box when coverage and the
    # pole reach-graph survive without it.  Gated so legacy goldens (B0) keep
    # their exact pole set.
    if prefer_inside and len(poles_xy) > 1:
        for p in sorted(poles_xy, reverse=True):
            trial = [q for q in poles_xy if q != p]
            if trial and not covered_all(trial) and connected_graph(trial):
                poles_xy = trial

    if prefer_inside and len(elec) > 1:
        # Compact layouts: greedily cover all electric entities with poles inside
        # the routed bounding box, avoiding far grid poles that inflate bbox.
        cands: list[tuple[int, int]] = []
        for y in range(miny, maxy - pole.height + 1):
            for x in range(minx, maxx - pole.width + 1):
                if free((x, y)):
                    cands.append((x, y))
        if cands:
            cover_sets = {
                c: {i for i, e in enumerate(elec) if coverage_ok(c[0], c[1], e)}
                for c in cands
            }
            uncovered = set(range(len(elec)))
            chosen: list[tuple[int, int]] = []
            while uncovered:
                best = None
                for c in cands:
                    if c in chosen:
                        continue
                    gain = len(cover_sets[c] & uncovered)
                    if gain <= 0:
                        continue
                    key = (-gain, c[1], c[0], c)
                    if best is None or key < best[0]:
                        best = (key, c)
                if best is None:
                    chosen = []
                    break
                c = best[1]
                chosen.append(c)
                uncovered -= cover_sets[c]
            if chosen and not covered_all(chosen) and connected_graph(chosen):
                old_box = max((q[0] + pole.width for q in poles_xy), default=0) - minx +                     max((q[1] + pole.height for q in poles_xy), default=0) - miny
                new_box = max(q[0] + pole.width for q in chosen) - minx +                     max(q[1] + pole.height for q in chosen) - miny
                if len(chosen) < len(poles_xy) or new_box < old_box:
                    poles_xy = chosen

    # connectivity: MST over poles with edges <= reach (Euclid), add wires
    wires: list[Wire] = []
    if len(poles_xy) > 1:
        edges = []
        for i in range(len(poles_xy)):
            for j in range(i + 1, len(poles_xy)):
                d = math.dist(poles_xy[i], poles_xy[j])
                if d <= reach + 1e-9:
                    edges.append((d, i, j))
        edges.sort()
        par = list(range(len(poles_xy)))

        def find(a):
            while par[a] != a:
                par[a] = par[par[a]]
                a = par[a]
            return a

        for d, i, j in edges:
            ri, rj = find(i), find(j)
            if ri != rj:
                par[ri] = rj
                a, b = poles_xy[i], poles_xy[j]
                wires.append(Wire(wire_id=f"wire:{len(wires)}", a=[a[0], a[1]], b=[b[0], b[1]],
                                  length=round(d, 4)))
    # if graph disconnected, connect remaining components by nearest pairs regardless (warn)
    pole_entities = []
    for i, (px, py) in enumerate(sorted(poles_xy)):
        pole_entities.append(Entity(entity_id=f"pole:{i}", name=pole_name, kind="pole",
                                    x=px, y=py, width=pole.width, height=pole.height,
                                    direction=0, layer="poles", electric=False))
    uncovered = covered_all(poles_xy)
    coverage = 1.0 - (len(uncovered) / max(1, len(elec)))
    report = {"pole_count": len(pole_entities), "coverage": round(coverage, 6),
              "uncovered": len(uncovered), "wire_count": len(wires),
              "wire_length": round(sum(w.length for w in wires), 4), "pole_type": pole_name, "step": step}
    return pole_entities, wires, report
