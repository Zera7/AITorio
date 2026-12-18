"""Validation and metrics (W8): geometry, flows, mixing, power, cross-stage + report."""
from __future__ import annotations

import math
from collections import defaultdict, deque

import highspy
import networkx as nx

from .belt_rules import (
    DIRS,
    REV,
    declared_lanes,
    inserter_drop_lane,
    lane_assignment,
    side_load_lane,
    terminal_feed_lane,
    upstream_tile,
)
from .i18n import SEVERITY, issue_message_ru
from .inserter_rates import inserter_rate
from .model import Entity, Issue, Layout, Metrics, Net, Plan, Registry, ValidationReport

TOL = 1e-6


def entity_tiles(e: Entity):
    for i in range(e.width):
        for j in range(e.height):
            yield (e.x + i, e.y + j)


def _active_entities(layout: Layout):
    return [e for e in layout.entities if not e.virtual]


def _lane_items(e: Entity) -> list[str]:
    """Items carried by a belt entity (shared lane tile or ordinary belt)."""
    if e.lanes:
        return [it for it in e.lanes if it]
    return [e.item] if e.item else []


def _entity_net_ids(e: Entity) -> set[str]:
    if e.lanes:
        return {f"net:{it}" for it in e.lanes if it}
    return {e.net_id} if e.net_id else set()


def _belt_carries(e: Entity, item: str | None) -> bool:
    if not item:
        return True
    if e.lanes:
        return item in e.lanes
    return e.net_id == f"net:{item}"


# ---------------------------------------------------------------------------
# Pipe-to-ground helpers (fluids)
# ---------------------------------------------------------------------------
OPP = REV


def _pipe_role(e: Entity) -> str | None:
    """Return 'input'/'output' for a pipe-to-ground endpoint, else None.

    New layouts store the role on the entity; legacy layouts used
    ``extra.underground`` (sometimes as a bare True).  Only string roles count.
    """
    if e.kind != "pipe":
        return None
    r = e.underground
    if r in ("input", "output"):
        return r
    x = (e.extra or {}).get("underground")
    if x in ("input", "output"):
        return x
    return None


def _pipe_pair(e: Entity) -> str | None:
    if e.kind != "pipe":
        return None
    pid = e.pair_id or (e.extra or {}).get("pair_id")
    return str(pid) if pid else None


def _pipe_claims_underground(e: Entity) -> bool:
    if e.kind != "pipe":
        return False
    return bool(e.underground or (e.extra or {}).get("underground"))


def _pipe_allows(e: Entity, ddir: int) -> bool:
    """Does this pipe expose a connection toward absolute direction ``ddir``?

    Normal pipes connect on all four sides. A pipe-to-ground has one surface
    connection opposite its underground connection. Both endpoints store the
    travel direction along the pair, so their ground connections face apart.
    """
    role = _pipe_role(e)
    if e.name == "overflow-valve":
        return ddir % 8 == e.direction % 8
    if role is None:
        return True
    facing = int(e.direction) % 16
    if role == "input":
        return ddir % 16 == REV.get(facing)
    return ddir % 16 == facing


def _pipe_pair_dist(a: Entity, b: Entity) -> int:
    return max(abs(b.x - a.x), abs(b.y - a.y)) - 1


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------
def compute_metrics(layout: Layout, plan: Plan, reg: Registry, values: dict[str, float]) -> Metrics:
    ents = _active_entities(layout)
    used: set[tuple[int, int]] = set()
    counts: dict[str, int] = defaultdict(int)
    belts_by_item: dict[str, dict[str, float]] = defaultdict(lambda: {"tiles": 0, "length_cost": 0.0})
    pipes_by_fluid: dict[str, dict[str, float]] = defaultdict(lambda: {"tiles": 0, "length_cost": 0.0})
    machines_by_recipe: dict[str, int] = defaultdict(int)
    energy = 0.0
    for e in ents:
        counts[e.kind] += 1
        for c in entity_tiles(e):
            used.add(c)
        if e.kind == "machine":
            machines_by_recipe[e.recipe or e.name] += 1
            energy += _machine_energy(e, reg)
    belt_items = [n for n in layout.nets if n.kind == "belt"]
    pipe_items = [n for n in layout.nets if n.kind == "pipe"]
    belt_cost = 0.0
    pipe_cost = 0.0
    for n in belt_items:
        w = values.get(n.item, 1.0)
        util = min(1.0, n.rate / max(n.capacity, 1e-9))
        c = w * len(n.tiles) * util
        belt_cost += c
        belts_by_item[n.item]["tiles"] += len(n.tiles)
        belts_by_item[n.item]["length_cost"] += c
    for n in pipe_items:
        w = values.get(n.item, 1.0)
        util = min(1.0, n.rate / max(n.capacity, 1e-9))
        c = w * len(n.tiles) * util
        pipe_cost += c
        pipes_by_fluid[n.item]["tiles"] += len(n.tiles)
        pipes_by_fluid[n.item]["length_cost"] += c
    alpha = layout.config.get("weights", {}).get("alpha", 1.0)
    beta = layout.config.get("weights", {}).get("beta", 1.0)
    transport = alpha * belt_cost + beta * pipe_cost
    power = layout.meta.get("power", {})
    flows: dict[str, float] = {}
    for n in layout.nets:
        flows[n.item] = round(flows.get(n.item, 0.0) + n.rate, 9)
    b = layout.bbox
    entry_counts = {"front": 0, "side": 0, "blocked": 0, "unfed": 0}
    side_nets: set[str] = set()
    for e in ents:
        if e.kind == "belt" and e.extra.get("underground") == "input":
            st = str(e.extra.get("entry_state") or "")
            if st in entry_counts:
                entry_counts[st] += 1
                if st == "side" and e.net_id:
                    side_nets.add(e.net_id)
    side_rate = sum(n.rate for n in layout.nets
                    if n.kind == "belt" and n.net_id in side_nets)
    output_direct_drops = sum(
        1 for e in ents
        if e.kind == "belt" and (e.extra or {}).get("through"))
    stub_belts = sum(
        1 for e in ents
        if e.kind == "belt" and str((e.extra or {}).get("role") or "").endswith("_stub"))
    return Metrics(
        area_bbox=b.area, area_used=len(used), bbox=b,
        belt_tiles=sum(1 for e in ents if e.kind == "belt"),
        pipe_tiles=sum(1 for e in ents if e.kind == "pipe"),
        pole_count=sum(1 for e in ents if e.kind == "pole"),
        wire_length=round(sum(w.length for w in layout.wires), 4),
        inserter_count=sum(1 for e in ents if e.kind == "inserter"),
        machine_count=sum(1 for e in ents if e.kind == "machine"),
        weighted_belt_cost=round(belt_cost, 6),
        weighted_pipe_cost=round(pipe_cost, 6),
        transport_cost=round(transport, 6),
        energy_total=round(energy, 3),
        belts_by_item={k: {kk: round(vv, 6) for kk, vv in v.items()} for k, v in sorted(belts_by_item.items())},
        pipes_by_fluid={k: {kk: round(vv, 6) for kk, vv in v.items()} for k, v in sorted(pipes_by_fluid.items())},
        machines_by_recipe=dict(sorted(machines_by_recipe.items())),
        flows={k: round(v, 6) for k, v in sorted(flows.items())},
        surplus=plan.surplus,
        warnings=len(layout.warnings),
        power_coverage=power.get("coverage", 1.0),
        counts=dict(sorted(counts.items())),
        underground_front_entries=entry_counts["front"],
        underground_side_entries=entry_counts["side"],
        underground_blocked_entries=entry_counts["blocked"],
        underground_unfed_entries=entry_counts["unfed"],
        underground_side_rate=round(side_rate, 6),
        output_direct_drops=output_direct_drops,
        stub_belts=stub_belts,
    )


def _machine_energy(e: Entity, reg: Registry) -> float:
    m = reg.machines.get(e.name)
    return m.energy_usage if m else 0.0


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------
class _CB:
    def __init__(self):
        self.issues: list[Issue] = []

    def add(self, sev, code, msg, entity_ids=None, tile=None, message_ru=None):
        self.issues.append(Issue(severity=sev, code=code, message=msg, message_ru=message_ru,
                                 entity_ids=entity_ids or [], tile=tile))


def _check_geometry(layout: Layout, cb: _CB):
    tiles: dict[tuple[int, int], list[Entity]] = defaultdict(list)
    for e in _active_entities(layout):
        if (e.x, e.y) != (int(e.x), int(e.y)):
            cb.add("error", "non_integer", f"{e.entity_id} has non-integer position", [e.entity_id])
        for c in entity_tiles(e):
            tiles[c].append(e)
    for tile, es in tiles.items():
        if len(es) < 2:
            continue
        # allowed: two belts where at least one is an underground crossing
        kinds = {e.kind for e in es}
        # poles are overhead: they may share a tile with belts/pipes (never with machines)
        if "pole" in kinds and kinds <= {"pole", "belt", "pipe"}:
            continue
        if kinds == {"belt"} and any(e.extra.get("underground") for e in es):
            continue
        if kinds <= {"belt", "pipe"} and any(e.extra.get("underground") for e in es):
            continue
        cb.add("error", "overlap", f"entities overlap at {tile}: " + ", ".join(e.entity_id for e in es),
               [e.entity_id for e in es], list(tile))


def _check_capacity(layout: Layout, cb: _CB,
                    lane_usage: dict[int, float] | None = None):
    for n in layout.nets:
        if n.kind == "belt":
            lane_factor = (lane_usage or {}).get(id(n), 1.0)
            cap = n.capacity * min(
                0.5 if n.mixed_with else 1.0, lane_factor)
            if n.rate > cap * (1 + 1e-6):
                cb.add("error", "belt_capacity",
                       f"net {n.net_id} rate {n.rate:.3f}/s > capacity {cap:.3f}/s "
                       f"(lane factor {min(0.5 if n.mixed_with else 1.0, lane_factor):.2f})",
                       [], None)
        else:
            if n.deficit > max(1e-6, 0.01 * max(n.rate, 1e-9)):
                cb.add("error", "fluid_deficit",
                       f"net {n.net_id} deficit {n.deficit:.3f}/s (rate {n.rate:.3f}/s)")
            elif n.deficit > 1e-6:
                cb.add("warning", "fluid_deficit_small",
                       f"net {n.net_id} small deficit {n.deficit:.4f}/s")


def _check_mixing(layout: Layout, cb: _CB):
    pipes = [e for e in _active_entities(layout) if e.kind == "pipe"]
    by_tile: dict[tuple[int, int], list[Entity]] = defaultdict(list)
    for e in pipes:
        by_tile[(e.x, e.y)].append(e)
    G = nx.Graph()
    for e in pipes:
        G.add_node(e.entity_id, fluid=e.fluid)
    for tile, es in by_tile.items():
        for i in range(len(es)):
            for j in range(i + 1, len(es)):
                # Two pipes stacked on one tile are separated only when a
                # pipe-to-ground passes under the other; different fluids on the
                # same tile are still a mixing error (reported by _check_pipe_pairs).
                if es[i].fluid != es[j].fluid:
                    continue
                G.add_edge(es[i].entity_id, es[j].entity_id)
        for ddir, (dx, dy) in DIRS.items():
            for e in es:
                for ne in by_tile.get((tile[0] + dx, tile[1] + dy), []):
                    # A connection needs both endpoints to expose that side.
                    if _pipe_allows(e, ddir) and _pipe_allows(ne, REV[ddir]):
                        G.add_edge(e.entity_id, ne.entity_id)
    for comp in nx.connected_components(G):
        fluids = {G.nodes[n]["fluid"] for n in comp}
        if len(fluids) > 1:
            cb.add("error", "fluid_mixing", f"pipe component mixes fluids {sorted(fluids)}")
    # Surface belts: one item per lane.  Different items may share a tile as
    # long as they stay on separate lanes (``Entity.lanes``); two items on the
    # same lane are a mixing error.  Every belt lane must have a concrete
    # assignment: no empty/ambiguous lane entries and no item/lanes conflict.
    lane_occ: dict[tuple[int, int, int], set[str]] = defaultdict(set)
    lane_entities: dict[tuple[int, int, int], set[str]] = defaultdict(set)
    for e in _active_entities(layout):
        if e.kind != "belt":
            continue
        if e.lanes:
            if len(e.lanes) != 2:
                cb.add("error", "lane_mixing",
                       f"belt tile {(e.x, e.y)} has invalid lane assignment {e.lanes}: "
                       f"expected exactly 2 lanes (lane 0 and lane 1)",
                       [e.entity_id], [e.x, e.y])
            if e.item:
                cb.add("error", "lane_mixing",
                       f"belt tile {(e.x, e.y)} has both item {e.item!r} and lane "
                       f"assignment {e.lanes!r}",
                       [e.entity_id], [e.x, e.y])
            optional = bool((e.extra or {}).get("lane_optional"))
            for lane, it in enumerate(e.lanes[:2]):
                if not it:
                    if not optional:
                        cb.add("error", "lane_mixing",
                               f"belt tile {(e.x, e.y)} lane {lane} has no item assignment",
                               [e.entity_id], [e.x, e.y])
                    continue
                lane_occ[(e.x, e.y, lane)].add(it)
                lane_entities[(e.x, e.y, lane)].add(e.entity_id)
            continue
        if e.item:
            for lane in (0, 1):
                lane_occ[(e.x, e.y, lane)].add(e.item)
                lane_entities[(e.x, e.y, lane)].add(e.entity_id)
        else:
            cb.add("error", "lane_mixing",
                   f"belt tile {(e.x, e.y)} has no item or lane assignment",
                   [e.entity_id], [e.x, e.y])
    for (x, y, lane), items in sorted(lane_occ.items()):
        if len(items) > 1:
            cb.add("error", "lane_mixing",
                   f"belt tile {(x, y)} lane {lane} carries multiple items {sorted(items)}",
                   sorted(lane_entities[(x, y, lane)]), [x, y])


# Backwards-compatible private aliases used by older callers/tests.
_lane_far_lane = inserter_drop_lane
_sideload_lane = side_load_lane


def _belt_lane_items(e: Entity) -> list[str]:
    if e.lanes and len(e.lanes) == 2 and (
            all(e.lanes) or (e.extra or {}).get("lane_optional")):
        return [it for it in e.lanes if it]
    return []


def _check_lane_purity(layout: Layout, cb: _CB):
    """Trace physical item flow into every belt lane.

    A belt tile lane may carry at most one item.  Explicit ``Entity.lanes``
    declarations are checked against actual sources: inserter drops, terminal
    feeds, straight continuations, side-loads and turns.  Single-item belts
    keep the lane on which their stream entered (a drop from north lands on
    lane 1 of an eastbound belt, etc.), so a single-lane stream entering a
    shared tile on the wrong lane is caught.  Any belt-to-belt continuation
    that would deliver a different item onto an ordinary belt is reported as
    ``belt_cross_item_merge`` without port-boundary exceptions.
    """
    active = _active_entities(layout)
    belts = [e for e in active if e.kind == "belt"]
    tile_entity: dict[tuple[int, int], Entity] = {}
    for e in belts:
        tile_entity.setdefault((e.x, e.y), e)
    inserters = [e for e in active if e.kind == "inserter"]
    terminals = [e for e in layout.entities if e.kind == "terminal" and e.item
                 and str((e.extra or {}).get("kind") or "") != "fluid"]
    incoming: dict[tuple[int, int], list[set[str]]] = {}
    errors_seen: set[tuple[str, tuple[int, int] | None, str]] = set()

    def ensure(tile: tuple[int, int]) -> list[set[str]]:
        if tile not in incoming:
            incoming[tile] = [set(), set()]
        return incoming[tile]

    def report(code: str, message: str, entity_ids: list[str],
               tile: tuple[int, int] | None) -> None:
        key = (code, tile, message)
        if key in errors_seen:
            return
        errors_seen.add(key)
        cb.add("error", code, message, sorted(set(entity_ids)),
               list(tile) if tile is not None else None)

    def actual_lanes(tile: tuple[int, int]) -> list[set[str]]:
        e = tile_entity[tile]
        declared = declared_lanes(e)
        if declared is not None:
            return [{it} if it else set() for it in declared]
        arr = ensure(tile)
        return [set(arr[0]), set(arr[1])]

    def arm_items(arm: Entity) -> list[str]:
        if arm.items:
            return list(arm.items)
        item = arm.item or (arm.extra or {}).get("item")
        return [str(item)] if item else []

    def arm_tiles(arm: Entity) -> tuple[tuple[int, int], tuple[int, int]]:
        pdir = arm.pickup_direction if arm.pickup_direction is not None else arm.direction
        ddir = arm.drop_direction if arm.drop_direction is not None else arm.direction
        pdx, pdy = DIRS.get(int(pdir), (0, 0))
        ddx, ddy = DIRS.get(int(ddir), (0, 0))
        pdist = max(1, int(arm.pickup_distance))
        ddist = max(1, int(arm.drop_distance))
        pickup = (arm.x + pdx * pdist, arm.y + pdy * pdist)
        drop = (arm.x + ddx * ddist, arm.y + ddy * ddist)
        return pickup, drop

    def add_contribution(tile: tuple[int, int], lane: int, item: str,
                         source_id: str) -> bool:
        e = tile_entity.get(tile)
        if e is None:
            return False
        declared = declared_lanes(e)
        arr = ensure(tile)
        if declared is not None:
            if not declared[lane]:
                return False
            if item != declared[lane]:
                report(
                    "lane_mixing",
                    f"belt tile {tile} lane {lane} is assigned {declared[lane]} but "
                    f"receives {item} from {source_id}",
                    [source_id, e.entity_id], tile)
                return False
            if item in arr[lane]:
                return False
            arr[lane].add(item)
            return True
        if e.item and item != e.item:
            report(
                "belt_cross_item_merge",
                f"belt tile {tile} carries {e.item} but receives {item} from "
                f"{source_id} on lane {lane}",
                [source_id, e.entity_id], tile)
        if item in arr[lane]:
            return False
        arr[lane].add(item)
        return True

    # 1. Terminal feeds.
    for term in terminals:
        role = str((term.extra or {}).get("role") or "")
        if role == "consumer":
            continue
        for dx, dy in DIRS.values():
            tile = (term.x + dx, term.y + dy)
            if tile not in tile_entity:
                continue
            e = tile_entity[tile]
            if declared_lanes(e) is None and e.item != term.item:
                continue
            td = int(e.direction) % 16
            near = terminal_feed_lane(td, (term.x - tile[0], term.y - tile[1]))
            lanes = (near,) if near is not None else (0, 1)
            for lane in lanes:
                add_contribution(tile, lane, str(term.item), term.entity_id)

    # 2. Inserter drops.
    for arm in inserters:
        items = sorted(set(arm_items(arm)))
        if not items:
            continue
        _pickup, drop = arm_tiles(arm)
        if drop not in tile_entity:
            continue
        e = tile_entity[drop]
        td = int(e.direction) % 16
        far = inserter_drop_lane(td, (arm.x - drop[0], arm.y - drop[1]))
        lanes = (far,) if far is not None else (0, 1)
        for lane in lanes:
            for item in items:
                add_contribution(drop, lane, item, arm.entity_id)

    # 3. Belt-to-belt physical lane propagation (fixed point).
    underground_pairs: dict[str, dict[str, tuple[tuple[int, int], Entity]]] = defaultdict(dict)
    for e in belts:
        ex = e.extra or {}
        ug_role = ex.get("underground") or e.underground
        pid = ex.get("pair_id") or e.pair_id
        if ug_role in ("input", "output") and pid:
            underground_pairs[str(pid)][str(ug_role)] = ((e.x, e.y), e)
    incoming_belts: dict[tuple[int, int], list[tuple[tuple[int, int], Entity]]] = defaultdict(list)
    for e in belts:
        sd = int(e.direction) % 16
        dx, dy = DIRS.get(sd, (0, 0))
        if dx or dy:
            nxt = (e.x + dx, e.y + dy)
            if nxt in tile_entity:
                incoming_belts[nxt].append(((e.x, e.y), e))
    # Bare belt starts without a modelled source carry their item on both lanes.
    # Explicitly empty/unfed belt tiles (for example the painted center tile of
    # a side-load hook) carry no phantom flow.
    for tile, e in tile_entity.items():
        if declared_lanes(e) is not None or (e.extra or {}).get("empty"):
            continue
        arr = ensure(tile)
        if tile not in incoming_belts and not arr[0] and not arr[1] and e.item:
            arr[0].add(e.item)
            arr[1].add(e.item)
    queue: deque[tuple[int, int]] = deque()
    queued: set[tuple[int, int]] = set()
    for tile in tile_entity:
        e = tile_entity[tile]
        arr = ensure(tile)
        if declared_lanes(e) is not None or arr[0] or arr[1]:
            queue.append(tile)
            queued.add(tile)
    while queue:
        src = queue.popleft()
        queued.discard(src)
        se = tile_entity[src]
        sd = int(se.direction) % 16
        src_lanes = actual_lanes(src)
        sex = se.extra or {}
        ug_role = sex.get("underground") or se.underground
        pid = sex.get("pair_id") or se.pair_id
        if ug_role == "input" and pid:
            pair = underground_pairs.get(str(pid))
            out = pair.get("output") if pair else None
            if out is None:
                continue
            out_tile, out_e = out
            changed = False
            for lane in (0, 1):
                for item in sorted(src_lanes[lane]):
                    if add_contribution(out_tile, lane, item, se.entity_id):
                        changed = True
            if changed and declared_lanes(out_e) is None and out_tile not in queued:
                queue.append(out_tile)
                queued.add(out_tile)
            continue
        dx, dy = DIRS.get(sd, (0, 0))
        nxt = (src[0] + dx, src[1] + dy)
        if nxt not in tile_entity:
            continue
        te = tile_entity[nxt]
        td = int(te.direction) % 16
        if sd == REV.get(td):
            continue
        if sd == td:
            mapping = [(0, 0), (1, 1)]
        else:
            side_lane = side_load_lane(td, (src[0] - nxt[0], src[1] - nxt[1]))
            if side_lane is None:
                side_lane = 0
            mapping = [(0, side_lane), (1, side_lane)]
        changed = False
        for src_lane, dst_lane in mapping:
            for item in sorted(src_lanes[src_lane]):
                if add_contribution(nxt, dst_lane, item, se.entity_id):
                    changed = True
        if changed and nxt not in queued:
            if declared_lanes(te) is None:
                queue.append(nxt)
                queued.add(nxt)

    # 4. Same lane must never accumulate multiple distinct items.
    for tile, arr in sorted(incoming.items()):
        e = tile_entity[tile]
        declared = declared_lanes(e)
        for lane in (0, 1):
            if declared is not None:
                continue
            if len(arr[lane]) > 1:
                report(
                    "lane_mixing",
                    f"belt tile {tile} lane {lane} carries multiple items "
                    f"{sorted(arr[lane])}",
                    [e.entity_id], tile)

    # 5. Inserter pickups must take items from lanes that actually carry them.
    for arm in inserters:
        items = arm_items(arm)
        if not items:
            continue
        pickup, _drop = arm_tiles(arm)
        e = tile_entity.get(pickup)
        if e is None:
            continue
        declared = declared_lanes(e)
        pickup_lanes = actual_lanes(pickup)
        available: set[str] = set()
        if declared is not None:
            available.update(it for it in declared if it)
        else:
            available.update(pickup_lanes[0] | pickup_lanes[1])
            if not available and e.item:
                available.add(e.item)
        for item in items:
            if item not in available:
                report(
                    "lane_mixing",
                    f"inserter {arm.entity_id} picks {item} from belt tile {pickup} "
                    f"whose lanes carry {sorted(available)}",
                    [arm.entity_id, e.entity_id], pickup)

    # Per-net lane occupancy: a net whose item is carried on both lanes of at
    # least one physical belt tile may use the full belt throughput; a net
    # confined to a single lane is limited to half of the belt throughput.
    # Trace only real sources (terminal feeds, inserter drops and explicit
    # lane declarations); bare unseeded belt starts are not allowed to invent
    # a phantom second lane for capacity accounting.
    real_in: dict[tuple[int, int], list[set[str]]] = defaultdict(
        lambda: [set(), set()])

    def real_add(tile: tuple[int, int], lane: int, item: str) -> bool:
        e = tile_entity.get(tile)
        if e is None:
            return False
        decl = declared_lanes(e)
        if decl is not None:
            if decl[lane] != item:
                return False
        elif e.item and e.item != item:
            return False
        if item in real_in[tile][lane]:
            return False
        real_in[tile][lane].add(item)
        return True

    for term in terminals:
        role = str((term.extra or {}).get("role") or "")
        if role == "consumer":
            continue
        for dx, dy in DIRS.values():
            tile = (term.x + dx, term.y + dy)
            if tile not in tile_entity:
                continue
            e = tile_entity[tile]
            if declared_lanes(e) is None and e.item != term.item:
                continue
            td = int(e.direction) % 16
            near = terminal_feed_lane(td, (term.x - tile[0], term.y - tile[1]))
            for lane in ((near,) if near is not None else (0, 1)):
                real_add(tile, lane, str(term.item))
    for arm in inserters:
        items = sorted(set(arm_items(arm)))
        if not items:
            continue
        _pickup, drop = arm_tiles(arm)
        if drop not in tile_entity:
            continue
        e = tile_entity[drop]
        td = int(e.direction) % 16
        far = inserter_drop_lane(td, (arm.x - drop[0], arm.y - drop[1]))
        for lane in ((far,) if far is not None else (0, 1)):
            for item in items:
                real_add(drop, lane, item)
    real_pairs: dict[str, dict[str, tuple[tuple[int, int], Entity]]] = defaultdict(dict)
    for e in belts:
        ex = e.extra or {}
        ug_role = ex.get("underground") or e.underground
        pid = ex.get("pair_id") or e.pair_id
        if ug_role in ("input", "output") and pid:
            real_pairs[str(pid)][str(ug_role)] = ((e.x, e.y), e)
    for tile, e in tile_entity.items():
        decl = declared_lanes(e)
        if decl is None:
            continue
        for lane in (0, 1):
            if decl[lane]:
                real_in[tile][lane].add(decl[lane])
    real_q: deque[tuple[int, int]] = deque(
        tile for tile, arr in real_in.items() if arr[0] or arr[1])
    real_queued = set(real_q)
    while real_q:
        src = real_q.popleft()
        real_queued.discard(src)
        se = tile_entity[src]
        sd = int(se.direction) % 16
        lanes_src = real_in[src]
        ex = se.extra or {}
        ug_role = ex.get("underground") or se.underground
        pid = ex.get("pair_id") or se.pair_id
        if ug_role == "input" and pid:
            pair = real_pairs.get(str(pid))
            out = pair.get("output") if pair else None
            if out is None:
                continue
            out_tile, _out_e = out
            changed = False
            for lane in (0, 1):
                for item in sorted(lanes_src[lane]):
                    if real_add(out_tile, lane, item):
                        changed = True
            if changed and out_tile not in real_queued:
                real_q.append(out_tile)
                real_queued.add(out_tile)
            continue
        dx, dy = DIRS.get(sd, (0, 0))
        nxt = (src[0] + dx, src[1] + dy)
        if nxt not in tile_entity:
            continue
        te = tile_entity[nxt]
        td = int(te.direction) % 16
        if sd == REV.get(td):
            continue
        if sd == td:
            mapping = [(0, 0), (1, 1)]
        else:
            side_lane = side_load_lane(td, (src[0] - nxt[0], src[1] - nxt[1]))
            if side_lane is None:
                side_lane = 0
            mapping = [(0, side_lane), (1, side_lane)]
        changed = False
        for src_lane, dst_lane in mapping:
            for item in sorted(lanes_src[src_lane]):
                if real_add(nxt, dst_lane, item):
                    changed = True
        if changed and nxt not in real_queued:
            real_q.append(nxt)
            real_queued.add(nxt)

    lane_usage: dict[int, float] = {}
    for n in layout.nets:
        if n.kind != "belt":
            continue
        carrier = [(int(x), int(y)) for x, y in n.tiles
                   if (int(x), int(y)) in tile_entity]
        if not carrier:
            continue
        both = False
        single = False
        for tile in carrier:
            real_arr = real_in.get(tile)
            if real_arr is None:
                continue
            used = sum(1 for lane in (0, 1) if n.item in real_arr[lane])
            if used >= 2:
                both = True
            elif used == 1:
                single = True
        if both:
            lane_usage[id(n)] = 1.0
        elif single:
            lane_usage[id(n)] = 0.5
    return lane_usage


# Backwards-compatible private alias for the shared lane assignment helper.
_lane_assignment = lane_assignment


def _check_side_load_upstream(layout: Layout, cb: _CB):
    """Terminal producer side feeds require a belt running behind the target.

    A producer terminal beside a belt tile cannot turn like a belt curve, so
    it must feed an already-running belt continuing straight from
    ``T - direction`` (ordinary belt / underground output / splitter carrying
    compatible lanes).  Without that upstream continuation the terminal feed
    is physically wrong.  Perpendicular belt-to-belt feeds are ordinary belt
    turns/curves and are intentionally not reported here.
    """
    active = _active_entities(layout)
    belts_at: dict[tuple[int, int], list[Entity]] = defaultdict(list)
    splitters_at: dict[tuple[int, int], list[Entity]] = defaultdict(list)
    for e in active:
        if e.kind == "belt":
            belts_at[(e.x, e.y)].append(e)
        elif e.kind == "splitter":
            for cell in entity_tiles(e):
                splitters_at[cell].append(e)

    targets: dict[str, Entity] = {}
    feeds: dict[str, list[tuple[str, str, int]]] = defaultdict(list)

    def add_feed(target: Entity, source_id: str, item: str, lane: int) -> None:
        targets[target.entity_id] = target
        entry = (source_id, item, lane)
        if entry not in feeds[target.entity_id]:
            feeds[target.entity_id].append(entry)

    # 1. Producer terminals feeding a belt tile from a perpendicular side.
    for term in layout.entities:
        if term.kind != "terminal" or not term.item:
            continue
        if str((term.extra or {}).get("kind") or "") == "fluid":
            continue
        role = str((term.extra or {}).get("role") or "")
        if role == "consumer":
            continue
        for dx, dy in sorted(set(DIRS.values())):
            tile = (term.x + dx, term.y + dy)
            for e in belts_at.get(tile, []):
                td = int(e.direction) % 16
                if td not in DIRS:
                    continue
                ox, oy = term.x - tile[0], term.y - tile[1]
                # Only perpendicular adjacency is a side feed; directly ahead
                # or behind is along the belt axis.
                if td in (4, 12):
                    if ox != 0 or oy == 0:
                        continue
                else:
                    if oy != 0 or ox == 0:
                        continue
                declared = declared_lanes(e)
                if declared is None and e.item != term.item:
                    continue
                lane = terminal_feed_lane(td, (ox, oy))
                if lane is None:
                    continue
                add_feed(e, term.entity_id, str(term.item), lane)

    def continuation_ok(prev: tuple[int, int], td: int, target: Entity,
                        target_feeds: list[tuple[str, str, int]]) -> bool:
        candidates: list[Entity] = []
        for e in belts_at.get(prev, []):
            if int(e.direction) % 16 != td:
                continue
            ex = e.extra or {}
            ug = ex.get("underground") or e.underground
            if ug == "input":
                continue
            candidates.append(e)
        for sp in splitters_at.get(prev, []):
            if int(sp.direction) % 16 != td:
                continue
            if td in (0, 8):
                if not (sp.width == 2 and sp.height == 1):
                    continue
            else:
                if not (sp.width == 1 and sp.height == 2):
                    continue
            candidates.append(sp)
        target_lanes = lane_assignment(target)
        for cand in candidates:
            up_lanes = lane_assignment(cand)
            if up_lanes is None:
                continue
            target_optional = bool((target.extra or {}).get("lane_optional"))
            if (target_lanes is not None and not target_optional
                    and up_lanes != target_lanes):
                continue
            if any(up_lanes[lane] not in (item, "") or
                   (target_lanes is not None and target_lanes[lane] != item)
                   for _sid, item, lane in target_feeds):
                continue
            return True
        return False

    for tid in sorted(feeds, key=lambda key: (targets[key].y, targets[key].x, key)):
        target = targets[tid]
        td = int(target.direction) % 16
        if td not in DIRS:
            continue
        prev = upstream_tile((target.x, target.y), td)
        target_feeds = feeds[tid]
        if continuation_ok(prev, td, target, target_feeds):
            continue
        src_ids = sorted({sid for sid, _item, _lane in target_feeds})
        ids = sorted(set(src_ids + [target.entity_id]))
        tile_coords = [target.x, target.y]
        cb.add(
            "error",
            "side_load_without_upstream",
            f"belt tile {(target.x, target.y)} receives a terminal side feed "
            f"from {src_ids} but has no compatible belt/splitter/underground "
            f"output at {prev} continuing in direction {td}; a terminal cannot "
            f"turn a belt, so side-loading requires an existing belt behind the tile",
            ids,
            tile_coords,
        )


def _check_power(layout: Layout, reg: Registry, cb: _CB):
    poles = [e for e in _active_entities(layout) if e.kind == "pole"]
    elec = [e for e in _active_entities(layout) if e.electric and e.kind in ("machine", "inserter", "pump")]
    if not elec:
        return
    if not poles:
        cb.add("error", "power_no_poles", "electric entities exist but no poles placed")
        return
    # coverage: recomputed independently of the router
    for e in elec:
        ok = False
        for p in poles:
            m = reg.poles.get(p.name)
            R = int(math.floor(m.supply_area)) if m else 2
            for c in entity_tiles(e):
                if max(abs(c[0] - p.x), abs(c[1] - p.y)) <= R:
                    ok = True
                    break
            if ok:
                break
        if not ok:
            cb.add("error", "power_uncovered", f"{e.entity_id} is not covered by any pole", [e.entity_id])
    # connectivity
    G = nx.Graph()
    pole_by_xy = {(p.x, p.y): p for p in poles}
    G.add_nodes_from(pole_by_xy)
    for w in layout.wires:
        a, b = tuple(w.a), tuple(w.b)
        if a in pole_by_xy and b in pole_by_xy:
            G.add_edge(a, b, weight=w.length)
    comps = list(nx.connected_components(G))
    if len(comps) > 1:
        cb.add("error", "power_disconnected", f"pole network has {len(comps)} components")


def _check_inserter_reach(layout: Layout, reg: Registry, cb: _CB):
    belts = {(e.x, e.y) for e in _active_entities(layout) if e.kind == "belt"}
    for e in _active_entities(layout):
        if e.kind == "splitter":
            belts |= set(entity_tiles(e))
    machines = [e for e in _active_entities(layout) if e.kind == "machine"]
    machine_tiles = {(c) for m in machines for c in entity_tiles(m)}
    consumer_terms = {
        (t.x, t.y): t for t in layout.entities
        if t.kind == "terminal" and str((t.extra or {}).get("role") or "") == "consumer"}
    for e in _active_entities(layout):
        if e.kind != "inserter":
            continue
        ins_tier = reg.inserters.get(e.name)
        reach = int(round(ins_tier.reach)) if ins_tier else 1
        touched_belt = False
        touched_machine = False
        drop_dir = (e.drop_direction if e.drop_direction is not None
                    else e.direction)
        ddx, ddy = DIRS.get(int(drop_dir), (0, 0))
        drop_tile = (e.x + ddx * max(1, int(e.drop_distance)),
                     e.y + ddy * max(1, int(e.drop_distance)))
        if (str((e.extra or {}).get("role") or "") == "output"
                and drop_tile in consumer_terms):
            touched_belt = True
        for d in range(1, max(1, reach) + 1):
            for dx, dy in ((0, -d), (d, 0), (0, d), (-d, 0)):
                t = (e.x + dx, e.y + dy)
                if t in belts:
                    touched_belt = True
                if t in machine_tiles:
                    touched_machine = True
        if not touched_belt:
            cb.add("error", "inserter_no_belt", f"{e.entity_id} cannot reach any belt", [e.entity_id])
        if not touched_machine:
            cb.add("error", "inserter_no_machine", f"{e.entity_id} cannot reach any machine", [e.entity_id])


def _check_inserter_types(layout: Layout, reg: Registry, cb: _CB) -> bool:
    """Validate that every inserter in a multitype layout is allowed."""
    tiers_cfg = (layout.config or {}).get("tiers") or {}
    raw = tiers_cfg.get("inserter_types")
    if raw is None:
        return False
    deny = set(tiers_cfg.get("inserter_deny") or [])
    allowed: list[str] = []
    for value in raw:
        name = str(value)
        if name not in deny and name not in allowed:
            allowed.append(name)
    if not allowed:
        cb.add("error", "inserter_types",
               "tiers.inserter_types leaves no permitted inserter types")
        return True
    for e in _active_entities(layout):
        if e.kind != "inserter":
            continue
        if e.name not in allowed:
            cb.add("error", "inserter_type_not_allowed",
                   f"inserter {e.name!r} is not in tiers.inserter_types "
                   f"{allowed}", [e.entity_id], [e.x, e.y])
    return True


def _check_inserter_throughput(layout: Layout, plan: Plan, reg: Registry, cb: _CB) -> dict | None:
    """Bound simultaneous targets with ideal transport between placed machines."""
    if not plan.products or not plan.nodes:
        return None

    planned = {(n.recipe, n.machine): n for n in plan.nodes}
    active = _active_entities(layout)
    occupied: dict[tuple[int, int], list[Entity]] = defaultdict(list)
    for entity in active:
        for tile in entity_tiles(entity):
            occupied[tile].append(entity)
    consumer_terms = {
        (e.x, e.y): e for e in layout.entities
        if e.kind == "terminal" and str((e.extra or {}).get("role") or "") == "consumer"}
    machines = [e for e in active if e.kind == "machine" and (e.recipe, e.name) in planned
                and e.recipe in reg.recipes and e.name in reg.machines
                and e.x == int(e.x) and e.y == int(e.y)]
    requirements: dict[str, dict[tuple[str, str], float]] = {}
    balances: dict[str, list] = defaultdict(list)
    flows: dict[tuple[str, str, str], list] = defaultdict(list)
    available: dict[tuple[str, str, str], float] = defaultdict(float)
    craft_rates: dict[str, highspy.highs.highs_var] = {}
    model = highspy.Highs()
    model.silent()
    fraction = model.addVariable(lb=0, ub=1)

    for machine in machines:
        recipe = reg.recipes[machine.recipe or ""]
        craft = model.addVariable(lb=0, ub=reg.machines[machine.name].crafting_speed / recipe.energy)
        craft_rates[machine.entity_id] = craft
        needs: dict[tuple[str, str], float] = defaultdict(float)
        for role, lines, sign in (("input", recipe.ingredients, -1), ("output", recipe.results, 1)):
            for line in lines:
                balances[line.name].append(sign * line.amount * craft)
                if line.type == "item" and line.name not in reg.fluids and line.amount > 0:
                    needs[role, line.name] += line.amount
        requirements[machine.entity_id] = needs

    net_items = {n.net_id: n.item for n in layout.nets if n.kind == "belt"}
    tiers_cfg = (layout.config or {}).get("tiers") or {}
    capacity_bonus = int(tiers_cfg.get("inserter_capacity_bonus", 0) or 0)
    bulk_capacity_bonus = int(tiers_cfg.get("bulk_inserter_capacity_bonus", 0) or 0)
    for arm in active:
        if arm.kind != "inserter" or len(occupied[arm.x, arm.y]) != 1:
            continue
        tier = reg.inserters.get(arm.name)
        rate = inserter_rate(reg, arm.name, capacity_bonus, bulk_capacity_bonus)
        if tier is None or rate <= 0:
            continue
        if not arm.pickup_distance == arm.drop_distance == round(tier.reach):
            continue
        pick_dir = arm.pickup_direction if arm.pickup_direction is not None else REV.get(arm.direction)
        drop_dir = arm.drop_direction if arm.drop_direction is not None else arm.direction
        if pick_dir not in DIRS or drop_dir not in DIRS:
            continue
        pdx, pdy = DIRS[pick_dir]
        ddx, ddy = DIRS[drop_dir]
        pickup_tile = (arm.x + pdx * arm.pickup_distance,
                       arm.y + pdy * arm.pickup_distance)
        drop_tile = (arm.x + ddx * arm.drop_distance,
                     arm.y + ddy * arm.drop_distance)
        pickup = occupied.get(pickup_tile, [])
        drop = occupied.get(drop_tile, [])
        if len(drop) != 1 and drop_tile in consumer_terms:
            drop = [consumer_terms[drop_tile]]
        if len(pickup) != 1 or len(drop) != 1:
            continue
        variables = []
        for role, machine, target in (("input", drop[0], pickup[0]),
                                      ("output", pickup[0], drop[0])):
            if machine.entity_id not in requirements:
                continue
            sink_term = (role == "output" and target.kind == "terminal"
                         and str((target.extra or {}).get("role") or "") == "consumer")
            if not sink_term and target.kind not in ("belt", "splitter"):
                continue
            belt_item = (target.item if sink_term
                         else (target.item or net_items.get(target.net_id or "")))
            for needs_role, item in requirements[machine.entity_id]:
                if sink_term:
                    belt_ok = target.item == item
                elif target.lanes:
                    belt_ok = item in target.lanes
                else:
                    belt_ok = not belt_item or belt_item == item
                if arm.items:
                    arm_ok = item in arm.items
                else:
                    arm_ok = not arm.item or arm.item == item
                if role != needs_role or not belt_ok or not arm_ok:
                    continue
                key = machine.entity_id, role, item
                variable = model.addVariable(lb=0, ub=rate)
                variables.append(variable)
                flows[key].append(variable)
                available[key] += rate
        if len(variables) > 1:
            model.addConstr(model.qsum(variables) <= rate)

    for mid, needs in requirements.items():
        for (role, item), amount in needs.items():
            model.addConstr(amount * craft_rates[mid] <= model.qsum(flows[mid, role, item]))
    for item in sorted(set(balances) | set(plan.products)):
        model.addConstr(model.qsum(balances[item]) + plan.supplied.get(item, 0)
                        >= plan.products.get(item, 0) * fraction)
    model.maximize(fraction)
    if model.getModelStatus() != highspy.HighsModelStatus.kOptimal:
        cb.add("error", "inserter_capacity_model", f"Inserter capacity calculation failed: {model.getModelStatus()}")
        return {"name": "inserter_throughput", "status": "error"}
    bound = float(model.val(fraction))
    if bound < 1 - TOL:
        for item, demand in plan.products.items():
            terminal = next((e for e in layout.entities if e.entity_id == f"terminal:product:{item}"), None)
            cb.add("error", "inserter_target_shortfall",
                   f"{item}: requires {demand:.6g}/s, simultaneous targets limited to {bound * demand:.6g}/s",
                   [terminal.entity_id] if terminal else [], [terminal.x, terminal.y] if terminal else None)
        for machine in machines:
            mid = machine.entity_id
            node = planned[machine.recipe, machine.name]
            craft = model.val(craft_rates[mid])
            intended = node.rate / max(node.machines, 1)
            for (role, item), amount in requirements[mid].items():
                capacity = available[mid, role, item]
                required = intended * amount
                if required > capacity + TOL and craft * amount >= capacity - TOL:
                    cb.add("error", "inserter_throughput",
                           f"{mid} {role} {item}: requires {required:.6g}/s, available {capacity:.6g}/s",
                           [mid], [machine.x, machine.y])
    return {"name": "inserter_throughput", "target_fraction": round(bound, 9),
            "products": {item: round(bound * demand, 9) for item, demand in plan.products.items()}}


def _check_mass_balance(layout: Layout, plan: Plan, blocks, cb: _CB):
    # layout consumption / production from block ports
    cons: dict[str, float] = defaultdict(float)
    prod: dict[str, float] = defaultdict(float)
    inputs = {}
    outputs = {}
    for b in blocks:
        for p in b.ports:
            if p.kind == "item":
                (prod if p.role == "output" else cons)[p.item] += p.flow
                if p.role == "input":
                    inputs[b.block_id, p.port_id] = p
                else:
                    outputs[b.block_id, p.port_id] = p
    outlets = {e.entity_id: e for e in layout.entities if e.kind == "terminal"
               and e.extra.get("logical_terminal") and e.extra.get("role") == "producer"}
    for item in sorted(set(prod) | set(cons)):
        # layout net must exist and carry at least the consumed amount
        nets = [n for n in layout.nets if n.item == item and n.kind == "belt"]
        if cons[item] > 1e-9 and not nets:
            cb.add("error", "net_missing", f"consumed item '{item}' has no belt net")
            continue
        if not nets or cons[item] <= 0:
            continue
        rate = nets[0].rate
        if len(nets) > 1 and all(n.source and n.source.block_id in outlets for n in nets):
            outlet_ids = {n.source.block_id for n in nets if n.source is not None}
            logical_ids = {outlets[oid].extra["logical_terminal"] for oid in outlet_ids}
            received: set[tuple[str, str]] = set()
            if len(outlet_ids) != len(nets) or len(logical_ids) != 1:
                cb.add("error", "mass_balance", f"net '{item}' reuses or mixes independent supply outlets")
            else:
                rate = 0.0
                offered = 0.0
                for n in nets:
                    source = n.source
                    if source is None:
                        continue
                    outlet = outlets[source.block_id]
                    refs = {(p.block_id, p.port_id) for p in n.sinks}
                    if (len(refs) != len(n.sinks) or received.intersection(refs)
                            or any(ref not in inputs or inputs[ref].item != item for ref in refs)):
                        cb.add("error", "mass_balance", f"net {n.net_id} has duplicate or undeclared receivers")
                        continue
                    demand = sum(inputs[ref].flow for ref in refs)
                    offer = outlet.extra.get("supply_rate", 0)
                    if (outlet.item != item or (outlet.x, outlet.y) != (source.x, source.y)
                            or not isinstance(offer, (int, float)) or offer + 1e-6 < n.rate
                            or n.rate + 1e-6 < demand):
                        cb.add("error", "mass_balance", f"net {n.net_id} has insufficient independent supply")
                        continue
                    rate += min(demand, n.rate)
                    offered += offer
                    received.update(refs)
                nominal = plan.supplied.get(item)
                if nominal is not None and abs(offered - nominal) > 1e-6:
                    cb.add("error", "mass_balance", f"independent supplies for '{item}' total "
                           f"{offered:.3f}/s, expected {nominal:.3f}/s")
        elif len(nets) > 1 and all(n.source and (n.source.block_id, n.source.port_id) in outputs for n in nets):
            rate = 0.0
            destinations: set[tuple[str, str]] = set()
            origins: set[tuple[str, str]] = set()
            drains = {e.entity_id for e in layout.entities if e.kind == "terminal" and e.item == item
                      and e.extra.get("role") == "consumer"}
            for n in nets:
                source = n.source
                if source is None:
                    continue
                origin = (source.block_id, source.port_id)
                refs = {(p.block_id, p.port_id) for p in n.sinks}
                machine_refs = {ref for ref in refs if ref in inputs and inputs[ref].item == item}
                if (origin in origins or refs & destinations or len(refs) != len(n.sinks)
                        or any(block not in drains for block, _ in refs - machine_refs)):
                    cb.add("error", "mass_balance", f"net {n.net_id} reuses or omits a production port")
                    continue
                demand = sum(inputs[ref].flow for ref in machine_refs)
                output = outputs[origin]
                if (output.item != item or (output.x, output.y) != (source.x, source.y)
                        or not demand <= n.rate + 1e-6 or not n.rate <= output.flow + 1e-6):
                    cb.add("error", "mass_balance", f"net {n.net_id} has insufficient row capacity")
                    continue
                rate += demand
                destinations.update(refs)
                origins.add(origin)
        if rate + 1e-6 < cons[item] * 0.999:
            cb.add("error", "mass_balance",
                   f"net '{item}' rate {rate:.3f}/s < consumption {cons[item]:.3f}/s")
    for w in layout.warnings:
        sev = w.get("severity", "warning")
        cb.add(sev, w.get("code", "warning"), w.get("message", str(w)), [], None,
               message_ru=w.get("message_ru"))


def _check_cross_stage(layout: Layout, plan: Plan, blocks, reg: Registry, cb: _CB):
    # block machines vs plan machines
    plan_m: dict[str, int] = {n.recipe: n.machines for n in plan.nodes}
    block_m: dict[str, int] = defaultdict(int)
    for b in blocks:
        block_m[b.recipe] += b.machines
    for recipe, m in plan_m.items():
        if block_m.get(recipe, 0) != m:
            cb.add("error", "cross_machines",
                   f"recipe {recipe}: plan {m} machines vs blocks {block_m.get(recipe, 0)}")
    # terminals ↔ nets
    supplied = set(plan.supplied)
    products = set(plan.products)
    for item in supplied:
        if not any(n.item == item for n in layout.nets):
            cb.add("error", "cross_terminal", f"supplied item '{item}' has no net")
    for item in products:
        if not any(n.item == item for n in layout.nets):
            cb.add("error", "cross_terminal", f"product '{item}' has no net")
    # entities ↔ prototypes
    known = (set(reg.machines) | set(reg.belts) | set(reg.inserters) | set(reg.pipes)
             | set(reg.poles) | set(reg.items) | {"splitter"})
    for e in _active_entities(layout):
        if e.kind == "terminal":
            continue
        if e.name not in known:
            cb.add("warning", "unknown_prototype", f"{e.entity_id} name '{e.name}' not in registry", [e.entity_id])


def _check_underground(layout: Layout, reg: Registry, cb: _CB):
    """Underground belt pairs: exactly one input/exit, collinear, legal distance,
    no ordinary belt of the same net on intermediate tiles."""
    belts = [e for e in _active_entities(layout) if e.kind == "belt"]
    tile_belt = {(e.x, e.y): e for e in belts}
    by_pair: dict[str, list[Entity]] = defaultdict(list)
    for e in belts:
        role = e.extra.get("underground")
        pid = e.extra.get("pair_id")
        if pid:
            if role not in ("input", "output"):
                cb.add("error", "underground_role",
                       f"{e.entity_id} has pair_id but no input/output role", [e.entity_id])
                continue
            by_pair[pid].append(e)
    for pid, es in sorted(by_pair.items()):
        ins = [e for e in es if e.extra.get("underground") == "input"]
        outs = [e for e in es if e.extra.get("underground") == "output"]
        if len(ins) != 1 or len(outs) != 1:
            cb.add("error", "underground_pair",
                   f"pair {pid} has {len(ins)} entries / {len(outs)} exits",
                   [e.entity_id for e in es])
            continue
        a, b = ins[0], outs[0]
        if a.item != b.item or a.net_id != b.net_id:
            cb.add("error", "underground_item",
                   f"pair {pid} connects different items/nets ({a.item}/{b.item})",
                   [a.entity_id, b.entity_id])
        if a.direction != b.direction:
            cb.add("error", "underground_direction",
                   f"pair {pid} directions differ ({a.direction} vs {b.direction})",
                   [a.entity_id, b.entity_id])
        dx, dy = b.x - a.x, b.y - a.y
        if dx != 0 and dy != 0:
            cb.add("error", "underground_collinear",
                   f"pair {pid} is not straight ({a.x},{a.y})->({b.x},{b.y})",
                   [a.entity_id, b.entity_id])
            continue
        dist = max(abs(dx), abs(dy)) - 1
        vx = (1 if dx > 0 else -1) if dx else 0
        vy = (1 if dy > 0 else -1) if dy else 0
        ddx, ddy = {0: (0, -1), 4: (1, 0), 8: (0, 1), 12: (-1, 0)}.get(a.direction, (0, 1))
        if (ddx, ddy) != (vx, vy):
            cb.add("error", "underground_direction_vector",
                   f"pair {pid} input->output vector {(vx, vy)} != belt direction "
                   f"{(ddx, ddy)}", [a.entity_id, b.entity_id])
        a_role = str((a.extra or {}).get("role") or "")
        b_role = str((b.extra or {}).get("role") or "")
        if a_role == "input_stub" or b_role == "output_stub":
            # A tunnel may never swallow a port stub: it would reverse the
            # stub's flow (input on a consumer / output on a producer).  This is
            # an honest error, not an info-masked "sink bus".
            cb.add("error", "underground_role_reversed",
                   f"pair {pid} has input on a consumer stub or output on a producer stub",
                   [a.entity_id, b.entity_id])
        tier = reg.belts.get(a.name)
        ug_max = tier.underground_max if tier else 4
        if dist < 0 or dist > ug_max:
            cb.add("error", "underground_distance",
                   f"pair {pid} distance {dist} outside 0..{ug_max}", [a.entity_id, b.entity_id])
        stored = a.extra.get("pair_dist")
        if stored is not None and int(stored) != dist:
            cb.add("error", "underground_distance_meta",
                   f"pair {pid} metadata distance {stored} != geometric {dist}",
                   [a.entity_id, b.entity_id])
        # intermediate tiles must be free of this net's ordinary belts
        vx = (1 if dx > 0 else -1) if dx else 0
        vy = (1 if dy > 0 else -1) if dy else 0
        for step in range(1, dist + 1):
            tile = (a.x + vx * step, a.y + vy * step)
            other = tile_belt.get(tile)
            if other is None:
                continue
            if other.net_id == a.net_id and other.extra.get("underground") not in ("input", "output"):
                cb.add("error", "underground_intermediate_belt",
                       f"pair {pid} has a surface belt at intermediate tile {tile}",
                       [other.entity_id, a.entity_id, b.entity_id], list(tile))
    # a pair_id must never appear on non-belt entities
    for e in _active_entities(layout):
        if e.kind != "belt" and e.extra.get("pair_id"):
            cb.add("error", "underground_kind",
                   f"{e.entity_id} carries pair_id but is not a belt", [e.entity_id])


def _underground_entry_state(inp: Entity, belt_map: dict, ent_map: dict) -> str:
    d = int(inp.direction)
    dx, dy = {0: (0, -1), 4: (1, 0), 8: (0, 1), 12: (-1, 0)}.get(d, (1, 0))
    arrivals: set[int] = set()
    any_same_net = False
    for md2, (ex, ey) in {0: (0, -1), 4: (1, 0), 8: (0, 1), 12: (-1, 0)}.items():
        n = (inp.x - ex, inp.y - ey)
        belt = belt_map.get(n)
        if belt is None or belt.net_id != inp.net_id:
            continue
        any_same_net = True
        if str((belt.extra or {}).get("role") or "") == "output_stub":
            return "front"  # a producer stub may feed a tunnel directly
        if int(belt.direction) == md2:
            arrivals.add(md2)
    if arrivals:
        return "front" if d in arrivals else "side"
    behind = ent_map.get((inp.x - dx, inp.y - dy))
    if behind is not None:
        if behind.kind in ("machine", "inserter", "terminal"):
            return "front"  # direct machine/inserter drop: no penalty
        if behind.kind == "belt" and behind.net_id == inp.net_id \
                and int(behind.direction) == {0: 8, 8: 0, 4: 12, 12: 4}.get(d, d):
            return "blocked"
    return "side" if any_same_net else "unfed"


def _check_underground_entries(layout: Layout, cb: _CB):
    """Front / side / blocked / unfed underground inputs.

    A front entry is fed straight along the tunnel (full two-lane throughput);
    a side entry side-loads (half throughput, info, or warning near capacity);
    a blocked entry faces its feeding belt (error); an unfed entry has no belt
    feeding it (warning).  Producer stubs and inserter drops are never penalised.
    """
    belts = [e for e in _active_entities(layout) if e.kind == "belt"]
    belt_map = {(e.x, e.y): e for e in belts}
    ent_map = {(e.x, e.y): e for e in _active_entities(layout)}
    nets = {n.net_id: n for n in layout.nets if n.kind == "belt"}
    seen: set[str] = set()
    for e in belts:
        if e.extra.get("underground") != "input":
            continue
        pid = str(e.extra.get("pair_id") or "")
        if pid and pid in seen:
            continue
        seen.add(pid)
        state = _underground_entry_state(e, belt_map, ent_map)
        e.extra["entry_state"] = state
        net = nets.get(e.net_id or "")
        role = str((e.extra or {}).get("role") or "")
        if role == "input_stub" or role == "output_stub":
            continue
        if state == "blocked":
            cb.add("error", "underground_front_blocked",
                   f"underground input {e.entity_id} faces its feeding belt "
                   f"(no flow into the tunnel)", [e.entity_id], [e.x, e.y])
        elif state == "unfed":
            cb.add("warning", "underground_entry_unfed",
                   f"underground input {e.entity_id} has no belt feeding it",
                   [e.entity_id], [e.x, e.y])
        elif state == "side":
            # A split branch may carry less than the aggregate net rate.
            rate = e.extra.get("segment_rate_limit", net.rate if net else 0.0)
            near_capacity = bool(net is not None and net.capacity > 0
                                 and rate > 0.5 * net.capacity)
            cb.add("warning" if near_capacity else "info", "underground_side_entry",
                   f"underground input {e.entity_id} is side-loaded (half throughput)"
                   + (f" at {rate:.2f}/{net.capacity:.1f}/s" if net else ""),
                   [e.entity_id], [e.x, e.y])


def _strict_feeds(layout: Layout) -> bool:
    """New feed/underground geometry checks are only active when the layout was
    built with ``route.strict_feeds``.  Older benchmark layouts (B0 golden,
    B2-B4 baseline) keep their historical issue sets byte-for-byte; when the
    flag is on the checks below are hard errors (never infos)."""
    return bool(layout.config.get("route", {}).get("strict_feeds"))


def _check_input_stubs(layout: Layout, cb: _CB):
    """Every ``input_stub`` must be front-fed along its own axis.

    A consumer stub at ``p`` moving in direction ``d`` needs a belt/splitter of
    the same net at ``p - d`` that points into ``p``.  A perpendicular bus one
    row away does *not* feed the stub (the inserter cannot pick from it), which
    is exactly the ``stub_unfed`` failure the through-input fold removes.
    """
    if not _strict_feeds(layout):
        return
    belt_map, _, tiles = _belt_splitter_maps(layout)
    for e in sorted(belt_map.values(), key=lambda z: z.entity_id):
        if str((e.extra or {}).get("role") or "") != "input_stub":
            continue
        d = int(e.direction)
        dx, dy = DIRS.get(d, (0, 1))
        p = (e.x, e.y)
        feeder = belt_map.get((e.x - dx, e.y - dy))
        items = _lane_items(e)
        if e.lanes:
            fed = feeder is not None and int(feeder.direction) == d and all(
                _belt_carries(feeder, item) for item in items)
        else:
            fed = (feeder is not None and feeder.net_id == e.net_id
                   and int(feeder.direction) == d)
        if not fed and not e.lanes:
            fe = tiles.get((e.x - dx, e.y - dy))
            if (fe is not None and fe.kind == "splitter" and fe.net_id == e.net_id
                    and int(fe.direction) == d):
                fed = True
        if e.extra.get("lane"):
            fed = any(
                (any(_belt_carries(nb, it) for it in items)
                 if e.lanes else nb.net_id == e.net_id)
                and _forward(tile, nb) == p and e.direction != REV[heading]
                for heading, (vx, vy) in DIRS.items()
                if (nb := tiles.get(tile := (e.x - vx, e.y - vy))) is not None
                and nb.extra.get("underground") != "input"
            )
        if not fed:
            where = (e.x - dx, e.y - dy)
            cb.add("error", "stub_unfed",
                   (f"input stub {e.entity_id} at {p} is not fed: no incoming {e.item} belt"
                    if e.extra.get("lane") else f"input stub {e.entity_id} at {p} is not fed: no {e.item} "
                    f"belt at {where} pointing into it"), [e.entity_id], list(p))


def _check_underground_exits(layout: Layout, cb: _CB):
    """An underground output is always a straight exit; never side-loaded.

    The tunnel direction must equal the output belt direction and the pair must
    be collinear (a non-collinear output cannot be an underground exit).  A
    perpendicular *next* belt is a plain merge belonging to that tile, so it is
    only reported as info (``underground_output_side_load``), never an error.
    """
    if not _strict_feeds(layout):
        return
    belts = [e for e in _active_entities(layout) if e.kind == "belt"]
    belt_map = {(e.x, e.y): e for e in belts}
    by_pair: dict[str, dict[str, Entity]] = defaultdict(dict)
    for e in belts:
        pid = e.extra.get("pair_id")
        role = e.extra.get("underground")
        if pid and role in ("input", "output"):
            by_pair[str(pid)][str(role)] = e
    for pid, roles in sorted(by_pair.items()):
        inp, outp = roles.get("input"), roles.get("output")
        if inp is None or outp is None:
            continue
        dx, dy = DIRS.get(int(inp.direction), (0, 1))
        if int(outp.direction) != int(inp.direction):
            cb.add("error", "underground_exit_not_straight",
                   f"pair {pid} output {outp.entity_id} direction {outp.direction} "
                   f"!= tunnel direction {inp.direction}",
                   [outp.entity_id, inp.entity_id], [outp.x, outp.y])
            continue
        if (outp.x - inp.x) != 0 and (outp.y - inp.y) != 0:
            cb.add("error", "underground_exit_not_straight",
                   f"pair {pid} output ({outp.x},{outp.y}) is not collinear with "
                   f"input ({inp.x},{inp.y})", [outp.entity_id, inp.entity_id],
                   [outp.x, outp.y])
            continue
        ahead = belt_map.get((outp.x + dx, outp.y + dy))
        if ahead is not None and int(ahead.direction) not in (int(outp.direction),
                                                              OPP.get(int(outp.direction), -1)):
            cb.add("info", "underground_output_side_load",
                   f"underground output {outp.entity_id} merges into a perpendicular "
                   f"belt at ({outp.x + dx},{outp.y + dy}) (tile merge, not an exit side)",
                   [outp.entity_id], [outp.x + dx, outp.y + dy])


def _check_underground_entry_interrupts(layout: Layout, cb: _CB):
    """A tunnel input must not sit in a belt line and cut it.

    Fails when either
      * a perpendicular belt of the same net points into the entry and the same
        net continues on the opposite side (the entry stands in a through-line);
      * the entry tile is the interior tile of another underground pair (the
        input is dropped into another tunnel's gap).
    """
    if not _strict_feeds(layout):
        return
    belts = [e for e in _active_entities(layout) if e.kind == "belt"]
    belt_map = {(e.x, e.y): e for e in belts}
    by_pair: dict[str, dict[str, Entity]] = defaultdict(dict)
    for e in belts:
        pid = e.extra.get("pair_id")
        role = e.extra.get("underground")
        if pid and role in ("input", "output"):
            by_pair[str(pid)][str(role)] = e
    interiors: dict[tuple[int, int], list[str]] = defaultdict(list)
    for pid, roles in by_pair.items():
        inp, outp = roles.get("input"), roles.get("output")
        if inp is None or outp is None:
            continue
        dx, dy = DIRS.get(int(inp.direction), (0, 1))
        dist = max(abs(outp.x - inp.x), abs(outp.y - inp.y)) - 1
        for step in range(1, max(0, dist) + 1):
            interiors[(inp.x + dx * step, inp.y + dy * step)].append(pid)
    for e in sorted(belts, key=lambda z: z.entity_id):
        if e.extra.get("underground") != "input":
            continue
        p = (e.x, e.y)
        pid = str(e.extra.get("pair_id") or "")
        for other in interiors.get(p, []):
            if other != pid:
                cb.add("error", "underground_entry_interrupts_belt",
                       f"underground input {e.entity_id} at {p} sits inside the "
                       f"tunnel of pair {other}", [e.entity_id], list(p))
                break
        else:
            for perp in (0, 4, 8, 12):
                if perp in (int(e.direction), OPP.get(int(e.direction), -1)):
                    continue
                px, py = DIRS[perp]
                side = belt_map.get((p[0] - px, p[1] - py))
                ahead = belt_map.get((p[0] + px, p[1] + py))
                if (side is not None and side.net_id == e.net_id
                        and int(side.direction) == perp
                        and ahead is not None and ahead.net_id == e.net_id):
                    cb.add("error", "underground_entry_interrupts_belt",
                           f"underground input {e.entity_id} at {p} interrupts the "
                           f"{e.item} line {perp}: ({(p[0] - px)},{p[1] - py}) -> "
                           f"({p[0] + px},{p[1] + py})", [e.entity_id], list(p))
                    break


def _belt_splitter_maps(layout: Layout):
    belts: dict[tuple[int, int], Entity] = {}
    cells: dict[tuple[int, int], Entity] = {}
    for e in _active_entities(layout):
        if e.kind == "belt":
            belts[(e.x, e.y)] = e
        elif e.kind == "splitter":
            for c in entity_tiles(e):
                cells[c] = e
    tile_ent: dict[tuple[int, int], Entity] = {}
    tile_ent.update(belts)
    tile_ent.update(cells)
    return belts, cells, tile_ent


def _forward(tile: tuple[int, int], e: Entity) -> tuple[int, int] | None:
    dx, dy = DIRS.get(int(e.direction) % 16, (0, 0))
    if (dx, dy) == (0, 0):
        return None
    return (tile[0] + dx, tile[1] + dy)


def _has_flow_context(layout: Layout) -> bool:
    return any(n.kind == "belt" and (n.source is not None or n.sinks)
               for n in layout.nets)


def _check_directed_flow(layout: Layout, cb: _CB):
    """Directed producer -> sink reachability over the real flow edges.

    Edges: belt ``t -> t+dir`` (same net or matching lane item), splitter cell
    ``c -> c+dir``, and an underground ``input -> output`` teleport.  Every
    sink must be reachable from a producer, and every producer must reach at
    least one sink (multi-producer nets included).
    """
    if not _has_flow_context(layout):
        return
    belts, cells, tile_ent = _belt_splitter_maps(layout)
    pairs: dict[str, dict[str, tuple[int, int]]] = defaultdict(dict)
    for t, e in belts.items():
        ex = e.extra or {}
        pid = ex.get("pair_id")
        role = ex.get("underground")
        if pid and role in ("input", "output"):
            pairs[str(pid)][str(role)] = t
    teleport: dict[tuple[int, int], tuple[int, int]] = {}
    for _pid, r in pairs.items():
        if "input" in r and "output" in r:
            teleport[r["input"]] = r["output"]
    tile_nets = {t: _entity_net_ids(e) for t, e in tile_ent.items()}

    def edge_allowed(t: tuple[int, int], e: Entity, nxt: tuple[int, int],
                     net_id: str) -> bool:
        dest = tile_ent.get(nxt)
        if dest is None or net_id not in tile_nets.get(nxt, set()):
            return False
        if dest.extra.get("underground") == "output":
            return False
        if dest.direction == REV.get(e.direction):
            return False
        if dest.kind == "splitter" and dest.direction != e.direction:
            return False
        return True

    def seed_from_ref(p: tuple[int, int], net_tiles: set[tuple[int, int]]) -> set[tuple[int, int]]:
        if p in net_tiles:
            return {p}
        out: set[tuple[int, int]] = set()
        for dx, dy in DIRS.values():
            nb = (p[0] + dx, p[1] + dy)
            if nb in net_tiles and tile_ent[nb].extra.get("underground") != "output":
                out.add(nb)
        return out

    for n in layout.nets:
        if n.kind != "belt":
            continue
        net_id = n.net_id
        net_tiles = {t for t, e in tile_ent.items() if net_id in tile_nets.get(t, set())}
        if not net_tiles:
            continue
        adj: dict[tuple[int, int], set[tuple[int, int]]] = defaultdict(set)
        radj: dict[tuple[int, int], set[tuple[int, int]]] = defaultdict(set)
        for t, e in tile_ent.items():
            if net_id not in tile_nets.get(t, set()):
                continue
            nxt: tuple[int, int] | None
            if t in teleport:
                nxt = teleport[t]
            else:
                if e.extra.get("underground") == "input":
                    continue
                nxt = _forward(t, e)
                if nxt is None or not edge_allowed(t, e, nxt, net_id):
                    continue
            adj[t].add(nxt)
            radj[nxt].add(t)
        for e in _active_entities(layout):
            if e.kind != "splitter" or e.net_id != net_id:
                continue
            cs = [c for c in entity_tiles(e) if c in tile_ent]
            for a in cs:
                for b in cs:
                    if a != b:
                        adj[a].add(b)
                        radj[b].add(a)
        producer_tiles: set[tuple[int, int]] = set()
        producer_refs: list[tuple[int, int]] = []
        if n.source is not None:
            producer_refs.append((n.source.x, n.source.y))
        src_bid = (str(n.source.block_id)
                   if n.source is not None and n.source.block_id else "")
        for te in layout.entities:
            if (te.kind == "terminal" and te.item == n.item
                    and str((te.extra or {}).get("role") or "") == "producer"):
                if src_bid.startswith("terminal:") and te.entity_id != src_bid:
                    continue
                producer_refs.append((te.x, te.y))
        for t, e in tile_ent.items():
            if net_id not in tile_nets.get(t, set()):
                continue
            ex = e.extra or {}
            role = str(ex.get("role") or "")
            if role.endswith("output_stub") or ex.get("through"):
                producer_tiles.add(t)
                producer_refs.append(t)
        sinks = [(s.x, s.y) for s in n.sinks]
        if not sinks:
            continue
        seeds: set[tuple[int, int]] = set(producer_tiles)
        for p in producer_refs:
            seeds |= seed_from_ref(p, net_tiles)
        reach: set[tuple[int, int]] = set(seeds)
        dq = deque(sorted(seeds))
        while dq:
            t = dq.popleft()
            for nb in adj.get(t, ()):
                if nb not in reach:
                    reach.add(nb)
                    dq.append(nb)

        def sink_fed(s: tuple[int, int], reach=reach, tile_ent=tile_ent,
                     net_id: str = net_id) -> bool:
            if s in tile_ent:
                return s in reach
            for dx, dy in DIRS.values():
                nb = (s[0] - dx, s[1] - dy)
                e = tile_ent.get(nb)
                if (e is not None and nb in reach and e.extra.get("underground") != "input"
                        and _forward(nb, e) == s):
                    return True
            for dx, dy in DIRS.values():
                nb = (s[0] - dx, s[1] - dy)
                e = tile_ent.get(nb)
                if (e is not None and e.kind == "belt"
                        and nb in reach and net_id in tile_nets.get(nb, set())
                        and e.extra.get("underground") != "input"):
                    return True
            return False

        bad_sinks = [s for s in sinks if not sink_fed(s)]
        if bad_sinks:
            cb.add("error", "flow_unreachable_sink",
                   f"net {n.net_id}: {len(bad_sinks)}/{len(sinks)} sink(s) not "
                   f"reachable by directed flow (first: {[list(s) for s in bad_sinks[:6]]})",
                   [], list(bad_sinks[0]))
        to_sink: set[tuple[int, int]] = set()
        dq = deque()
        for s in sinks:
            if s in net_tiles:
                to_sink.add(s)
                dq.append(s)
                continue
            for dx, dy in DIRS.values():
                nb = (s[0] - dx, s[1] - dy)
                e = tile_ent.get(nb)
                if (e is not None and net_id in tile_nets.get(nb, set())
                        and e.extra.get("underground") != "input"
                        and _forward(nb, e) == s and nb not in to_sink):
                    to_sink.add(nb)
                    dq.append(nb)
            for dx, dy in DIRS.values():
                nb = (s[0] - dx, s[1] - dy)
                e = tile_ent.get(nb)
                if (e is not None and e.kind == "belt"
                        and net_id in tile_nets.get(nb, set())
                        and e.extra.get("underground") != "input"
                        and nb not in to_sink):
                    to_sink.add(nb)
                    dq.append(nb)
        while dq:
            t = dq.popleft()
            for nb in radj.get(t, ()):
                if nb not in to_sink:
                    to_sink.add(nb)
                    dq.append(nb)
        bad_prod = [p for p in sorted(producer_tiles) if p not in to_sink]
        for p in producer_refs:
            if p in producer_tiles:
                continue
            if not any(nb in to_sink for nb in seed_from_ref(p, net_tiles)):
                bad_prod.append(p)
        if bad_prod:
            cb.add("error", "flow_unreachable_producer",
                   f"net {n.net_id}: {len(bad_prod)} producer(s) cannot reach any sink "
                   f"(first: {[list(s) for s in bad_prod[:6]]})", [], list(bad_prod[0]))


def _check_cross_net(layout: Layout, blocks, cb: _CB):
    """Belt / underground-output / splitter output must not hand items to a
    different item's net, and a splitter output must not drop into emptiness.

    An underground output that lands on a *consumer port* and finds empty
    ground is the deliberate end of a consumer bus (the inserter pulls the
    items); it is not a lost-item dead end.
    """
    if not _has_flow_context(layout):
        return
    belts, cells, tile_ent = _belt_splitter_maps(layout)
    ent_map = {(e.x, e.y): e for e in layout.entities}
    consumer_ports = {(p.x, p.y) for b in blocks for p in b.ports
                      if p.kind == "item" and p.role == "input"}
    for t, e in sorted(belts.items(), key=lambda kv: kv[1].entity_id):
        ex = e.extra or {}
        nxt = _forward(t, e)
        if nxt is None:
            continue
        ne = tile_ent.get(nxt)
        if ex.get("underground") == "input":
            # The input tunnels under its forward tile; the interior carries no
            # surface belt, so a belt entity there is not fed by this net.
            continue
        if ex.get("underground") == "output":
            if ne is not None:
                if ne.net_id != e.net_id:
                    cb.add("error", "splitter_output_net" if ne.kind == "splitter"
                           else "cross_net_output",
                           f"underground output {e.entity_id} at {t} exits into "
                           f"{ne.net_id} at {nxt}", [e.entity_id, ne.entity_id], list(nxt))
            else:
                ent = ent_map.get(nxt)
                if (ent is None or ent.kind not in ("machine", "terminal")) \
                        and t not in consumer_ports:
                    cb.add("error", "underground_exit_dead",
                           f"underground output {e.entity_id} at {t} exits into "
                           f"emptiness at {nxt}", [e.entity_id], list(nxt))
            continue
        if str(ex.get("role") or "") in ("input_port", "output_port"):
            # A compact lane port is a terminal for the belt: an input port is
            # picked by its inserter, an output port is an inserter drop.  A
            # neighbouring lane of another item is not a hand-off.
            continue
        if ne is None:
            continue
        e_items = set(_lane_items(e))
        ne_items = set(_lane_items(ne))
        if e_items and ne_items and not e_items <= ne_items:
            cb.add("error", "cross_net_output",
                   f"belt {e.entity_id} at {t} feeds {sorted(ne_items)} net "
                   f"{ne.net_id or sorted(_entity_net_ids(ne))} at {nxt}",
                   [e.entity_id, ne.entity_id], list(nxt))
    for t, e in sorted(cells.items(), key=lambda kv: kv[1].entity_id):
        nxt = _forward(t, e)
        if nxt is None:
            continue
        ne = tile_ent.get(nxt)
        if ne is not None:
            if ne.net_id != e.net_id:
                cb.add("error", "splitter_output_net",
                       f"splitter {e.entity_id} output cell {t} feeds {ne.net_id} at {nxt}",
                       [e.entity_id, ne.entity_id], list(nxt))
            continue
        ent = ent_map.get(nxt)
        if ent is None or ent.kind not in ("machine", "terminal", "inserter"):
            cb.add("error", "splitter_output_lost",
                   f"splitter {e.entity_id} output cell {t} drops into emptiness at {nxt}",
                   [e.entity_id], list(nxt))


def _check_counter_flow(layout: Layout, cb: _CB):
    """Two adjacent same-net belts facing each other collide; the line stalls."""
    belts, _cells, _tile = _belt_splitter_maps(layout)
    seen: set[tuple[int, int]] = set()
    for t, e in sorted(belts.items(), key=lambda kv: kv[1].entity_id):
        nxt = _forward(t, e)
        if nxt is None or nxt in seen:
            continue
        ne = belts.get(nxt)
        if ne is None or ne.net_id != e.net_id:
            continue
        if _forward(nxt, ne) == t:
            seen.add(t)
            seen.add(nxt)
            cb.add("error", "counter_flow",
                   f"belts {e.entity_id} {t} and {ne.entity_id} {nxt} point into each other",
                   [e.entity_id, ne.entity_id], list(t))


def _check_pole_on_belt(layout: Layout, cb: _CB):
    """A power pole occupies a full collision cell; it cannot stand on a belt."""
    occupied: dict[tuple[int, int], Entity] = {}
    for e in _active_entities(layout):
        if e.kind in ("belt", "pipe", "splitter"):
            for c in entity_tiles(e):
                occupied[c] = e
    for e in _active_entities(layout):
        if e.kind != "pole":
            continue
        for c in entity_tiles(e):
            other = occupied.get(c)
            if other is not None:
                cb.add("error", "pole_on_belt",
                       f"pole {e.entity_id} stands on {other.kind} {other.entity_id} at {c}",
                       [e.entity_id, other.entity_id], list(c))
                break


def _check_dead_ends(layout: Layout, cb: _CB):
    """A directed belt that runs into empty ground / a pipe / a pole loses items.
    Port stubs, surplus back-pressure nets, terminals and machines are valid
    ends; underground structures are handled by their own checks."""
    if not _has_flow_context(layout):
        return
    belts, cells, tile_ent = _belt_splitter_maps(layout)
    ent_map = {(e.x, e.y): e for e in layout.entities}
    surplus = {n.net_id for n in layout.nets if n.policy == "surplus_backpressure"}
    for t, e in sorted(belts.items(), key=lambda kv: kv[1].entity_id):
        if e.net_id in surplus:
            continue
        ex = e.extra or {}
        if ex.get("underground") in ("input", "output", "output_side"):
            continue
        role = str(ex.get("role") or "")
        if role.endswith("_stub") or role == "input_port" or ex.get("through"):
            continue
        nxt = _forward(t, e)
        if nxt is None:
            continue
        ne = tile_ent.get(nxt)
        if ne is not None:
            continue  # belt/splitter forward: connected
        ent = ent_map.get(nxt)
        if ent is None:
            cb.add("error", "dead_end_belt",
                   f"belt {e.entity_id} at {t} runs into empty ground at {nxt}",
                   [e.entity_id], list(nxt))
        elif ent.kind in ("pipe", "pole"):
            cb.add("error", "dead_end_belt",
                   f"belt {e.entity_id} at {t} runs into {ent.kind} {ent.entity_id} at {nxt}",
                   [e.entity_id, ent.entity_id], list(nxt))


def _check_same_tier_interior(layout: Layout, cb: _CB):
    """Two underground pairs may not share an interior tile (same or not)."""
    belts, _cells, _tile = _belt_splitter_maps(layout)
    by_pair: dict[str, dict[str, Entity]] = defaultdict(dict)
    for e in belts.values():
        pid = (e.extra or {}).get("pair_id")
        role = (e.extra or {}).get("underground")
        if pid and role in ("input", "output"):
            by_pair[str(pid)][str(role)] = e
    interior_owner: dict[tuple[int, int], str] = {}
    for pid, r in sorted(by_pair.items()):
        inp, outp = r.get("input"), r.get("output")
        if inp is None or outp is None:
            continue
        dx, dy = DIRS.get(int(inp.direction), (0, 0))
        dist = max(abs(outp.x - inp.x), abs(outp.y - inp.y)) - 1
        for s in range(1, max(0, dist) + 1):
            tile = (inp.x + dx * s, inp.y + dy * s)
            other = interior_owner.get(tile)
            if other is not None and other != pid:
                cb.add("error", "tunnel_interior_overlap",
                       f"pairs {pid} and {other} share tunnel interior {tile}",
                       [inp.entity_id, outp.entity_id], list(tile))
            else:
                interior_owner[tile] = pid


def _check_pipe_pairs(layout: Layout, reg: Registry, cb: _CB):
    """Pipe-to-ground is a paired structure in Factorio.

    A pipe that claims an underground role without a pair is a fake
    pass-through; a pair must be one input + one output, collinear along the
    direction, within the tier's max distance, carry one fluid, and may only
    pass under belts/machines/other fluids' pipes.  Two different fluids may
    never share a tile or a connected component.
    """
    pipes = [e for e in _active_entities(layout) if e.kind == "pipe"]
    if not pipes:
        return
    by_tile: dict[tuple[int, int], list[Entity]] = defaultdict(list)
    for e in pipes:
        by_tile[(e.x, e.y)].append(e)
    # same-tile mixing (two different fluids on one tile is never valid)
    for tile, es in sorted(by_tile.items()):
        fluids = {e.fluid for e in es if e.fluid}
        if len(fluids) > 1:
            cb.add("error", "pipe_mixing",
                   f"pipe tile {tile} carries fluids {sorted(fluids)}", [], list(tile))
    # a single fluid net must never carry two fluids
    net_fluids: dict[str, set[str]] = defaultdict(set)
    for e in pipes:
        if e.net_id and e.fluid:
            net_fluids[str(e.net_id)].add(e.fluid)
    for net_id, fl in sorted(net_fluids.items()):
        if len(fl) > 1:
            cb.add("error", "pipe_mixing",
                   f"pipe net {net_id} mixes fluids {sorted(fl)}")
    # group pairs; flag claimed-but-unpaired endpoints
    by_pair: dict[str, list[Entity]] = defaultdict(list)
    for e in pipes:
        pid = _pipe_pair(e)
        role = _pipe_role(e)
        if pid:
            if role is None:
                cb.add("error", "pipe_underground_role",
                       f"pipe {e.entity_id} at {(e.x, e.y)} has pair_id but no "
                       f"input/output role", [e.entity_id], [e.x, e.y])
                continue
            by_pair[pid].append(e)
        elif _pipe_claims_underground(e):
            cb.add("error", "pipe_underground_unpaired",
                   f"pipe {e.entity_id} at {(e.x, e.y)} is marked underground "
                   f"without a pair", [e.entity_id], [e.x, e.y])
    interior_owner: dict[tuple[int, int], str] = {}
    for pid, es in sorted(by_pair.items()):
        ins = [e for e in es if _pipe_role(e) == "input"]
        outs = [e for e in es if _pipe_role(e) == "output"]
        if len(ins) != 1 or len(outs) != 1:
            cb.add("error", "pipe_underground_pair",
                   f"pair {pid} has {len(ins)} inputs / {len(outs)} outputs",
                   [e.entity_id for e in es])
            continue
        a, b = ins[0], outs[0]
        if a.fluid != b.fluid:
            cb.add("error", "pipe_underground_fluid",
                   f"pair {pid} connects different fluids ({a.fluid} / {b.fluid})",
                   [a.entity_id, b.entity_id])
        if a.name != b.name:
            cb.add("error", "pipe_underground_tier",
                   f"pair {pid} uses different prototypes ({a.name} / {b.name})",
                   [a.entity_id, b.entity_id])
        if int(a.direction) != int(b.direction):
            cb.add("error", "pipe_underground_direction",
                   f"pair {pid} directions differ ({a.direction} vs {b.direction})",
                   [a.entity_id, b.entity_id])
        ddir = int(a.direction) % 16
        dx, dy = b.x - a.x, b.y - a.y
        dist = _pipe_pair_dist(a, b)
        step = DIRS.get(ddir, (0, 0))
        if (dx, dy) != (step[0] * (dist + 1), step[1] * (dist + 1)):
            cb.add("error", "pipe_underground_collinear",
                   f"pair {pid} is not straight along its direction "
                   f"({a.x},{a.y})->({b.x},{b.y}) dir {a.direction}",
                   [a.entity_id, b.entity_id])
            continue
        tier = reg.pipes.get(a.name)
        maxd = tier.underground_max if tier else 10
        if dist < 1 or dist > maxd:
            cb.add("error", "pipe_underground_distance",
                   f"pair {pid} distance {dist} outside 1..{maxd}",
                   [a.entity_id, b.entity_id])
        stored = a.pair_distance
        if stored is not None and int(stored) != dist:
            cb.add("error", "pipe_underground_distance_meta",
                   f"pair {pid} metadata distance {stored} != geometric {dist}",
                   [a.entity_id, b.entity_id])
        for s in range(1, max(0, dist) + 1):
            tile = (a.x + step[0] * s, a.y + step[1] * s)
            owner = interior_owner.get(tile)
            if owner is not None and owner != pid:
                cb.add("error", "pipe_underground_interior_overlap",
                       f"pairs {pid} and {owner} share tunnel interior {tile}",
                       [a.entity_id, b.entity_id], list(tile))
            else:
                interior_owner[tile] = pid
            for pe in by_tile.get(tile, []):
                if pe is a or pe is b:
                    continue
                if _pipe_role(pe) is not None or _pipe_pair(pe):
                    cb.add("error", "pipe_underground_interior_occupied",
                           f"pair {pid} interior tile {tile} holds another "
                           f"pipe-to-ground {pe.entity_id}",
                           [pe.entity_id, a.entity_id, b.entity_id], list(tile))
                elif pe.fluid == a.fluid:
                    cb.add("error", "pipe_underground_interior_pipe",
                           f"pair {pid} interior tile {tile} holds a surface pipe "
                           f"of the same fluid", [pe.entity_id, a.entity_id], list(tile))
    # pair metadata belongs on pipes only
    for e in _active_entities(layout):
        if e.kind != "pipe" and (e.pair_id is not None or e.underground is not None):
            cb.add("error", "pipe_underground_kind",
                   f"{e.entity_id} carries pipe-to-ground fields but is not a pipe",
                   [e.entity_id])


def _check_pipe_network(layout: Layout, cb: _CB):
    """Every pipe net's sources must reach every sink through real pipe
    connections (surface adjacency with directional endpoints + pair teleport).

    Terminal/sink coordinates are attached to an adjacent pipe of the same net.
    """
    nets = [n for n in layout.nets if n.kind == "pipe"]
    if not nets:
        return
    pipes = [e for e in _active_entities(layout) if e.kind == "pipe"]
    by_tile: dict[tuple[int, int], list[Entity]] = defaultdict(list)
    for e in pipes:
        by_tile[(e.x, e.y)].append(e)
    by_net: dict[str, list[Entity]] = defaultdict(list)
    for e in pipes:
        if e.net_id:
            by_net[e.net_id].append(e)
    for n in nets:
        if n.policy == "surplus_backpressure":
            continue
        sinks = [(s.x, s.y) for s in n.sinks]
        if not sinks:
            continue
        net_pipes = by_net.get(n.net_id, [])
        tile_set = {(e.x, e.y) for e in net_pipes}
        srcs: set[tuple[int, int]] = set()
        if n.source is not None:
            srcs.add((n.source.x, n.source.y))
        # Every producer of the fluid is a valid source: a manifold may be a
        # forest joined to different producer ports (only ``n.source`` stores
        # the first one, so seeding it alone produces false disconnections).
        for b in layout.blocks:
            for p in b.ports:
                if (p.kind == "fluid" and p.role == "output" and p.item == n.item):
                    srcs.add((p.x, p.y))
        for e in layout.entities:
            if (e.kind == "terminal" and e.item == n.item
                    and str((e.extra or {}).get("role") or "") == "producer"):
                srcs.add((e.x, e.y))
        for e in net_pipes:
            if str((e.extra or {}).get("role") or "") == "fluid_output":
                srcs.add((e.x, e.y))
        # graph over pipe entities + external coordinate nodes
        adj: dict[tuple[int, int], set[tuple[int, int]]] = defaultdict(set)

        def link(a: tuple[int, int], b: tuple[int, int], adj=adj):
            adj[a].add(b)
            adj[b].add(a)

        for e in net_pipes:
            t = (e.x, e.y)
            for ddir, (dx, dy) in DIRS.items():
                nb = (t[0] + dx, t[1] + dy)
                for ne in by_tile.get(nb, []):
                    if ne.net_id != e.net_id:
                        continue
                    if _pipe_allows(e, ddir) and _pipe_allows(ne, REV[ddir]):
                        link(t, (ne.x, ne.y))
        # pair teleports
        pair_ends: dict[str, list[tuple[int, int]]] = defaultdict(list)
        for e in net_pipes:
            pid = _pipe_pair(e)
            if pid:
                pair_ends[pid].append((e.x, e.y))
        for ends in pair_ends.values():
            for i in range(len(ends)):
                for j in range(i + 1, len(ends)):
                    link(ends[i], ends[j])
        # attach external source/sink coordinates to adjacent pipe tiles
        external = srcs | set(sinks)
        for c in external:
            if c in tile_set:
                continue
            for ddir, (dx, dy) in DIRS.items():
                nb = (c[0] + dx, c[1] + dy)
                if any(e.net_id == n.net_id and e.fluid == n.item and _pipe_allows(e, REV[ddir])
                       for e in by_tile.get(nb, ())):
                    link(c, nb)
        reach: set[tuple[int, int]] = set()
        stack = [s for s in srcs]
        reach.update(stack)
        while stack:
            cur = stack.pop()
            for nb in adj.get(cur, ()):
                if nb not in reach:
                    reach.add(nb)
                    stack.append(nb)
        if not srcs:
            cb.add("error", "pipe_network_disconnected",
                   f"pipe net {n.net_id} has no source")
            continue
        for s in sinks:
            if s not in reach:
                cb.add("error", "pipe_network_disconnected",
                       f"pipe net {n.net_id} ({n.item}) sink at {s} is not "
                       f"connected to any source", [], list(s))


def _check_through_inputs(layout: Layout, cb: _CB):
    """A ``through_input`` port must be a belt of its net fed from a same-net
    belt/splitter that points into it (or be a bus tile along the row).  This
    catches a fold that leaves a port perpendicular to the bus with no feed."""
    belts, cells, tile_ent = _belt_splitter_maps(layout)
    for e in sorted(belts.values(), key=lambda z: z.entity_id):
        ex = e.extra or {}
        if not (ex.get("through_input") or str(ex.get("role") or "") == "through_input"):
            continue
        t = (e.x, e.y)
        fed = False
        for dx, dy in DIRS.values():
            nb = (t[0] - dx, t[1] - dy)
            ne = tile_ent.get(nb)
            if ne is None or ne.net_id != e.net_id:
                continue
            ndx, ndy = DIRS.get(int(ne.direction) % 16, (0, 0))
            if (nb[0] + ndx, nb[1] + ndy) == t:
                fed = True
                break
        if not fed:
            cb.add("error", "through_input_unfed",
                   f"through-input port {e.entity_id} at {t} is not fed by a same-net "
                   f"belt/splitter pointing into it", [e.entity_id], list(t))


def _check_entity_on_terminal(layout: Layout, cb: _CB):
    """Belts, pipes or splitters must never occupy a terminal tile."""
    terms = {(e.x, e.y) for e in layout.entities if e.kind == "terminal"}
    if not terms:
        return
    for e in _active_entities(layout):
        if e.kind not in ("belt", "pipe", "splitter"):
            continue
        for c in entity_tiles(e):
            if c in terms:
                cb.add("error", "entity_on_terminal",
                       f"{e.kind} {e.entity_id} occupies terminal tile {c}",
                       [e.entity_id], list(c))
                break


def _check_net_connectivity(layout: Layout, cb: _CB):
    """Every belt net must be a single surface component.

    Nodes are real belt/splitter footprint tiles; underground pairs connect
    their two endpoints (the tunnel interior carries no entity).  Net source
    and sink port/terminal coordinates are attached to adjacent net tiles, so a
    stub that never met the net shows up as a separate component.
    """
    ents = _active_entities(layout)
    by_net: dict[str, list[Entity]] = defaultdict(list)
    pair_endpoints: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for e in ents:
        if e.kind in ("belt", "splitter"):
            for net_id in sorted(_entity_net_ids(e)):
                by_net[net_id].append(e)
            if e.kind == "belt" and e.extra.get("pair_id"):
                pair_endpoints[str(e.extra["pair_id"])].append((e.x, e.y))

    def find(parent: dict[tuple[int, int], tuple[int, int]], a: tuple[int, int]):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(parent, a, b):
        ra, rb = find(parent, a), find(parent, b)
        if ra != rb:
            parent[ra] = rb

    nets_by_id: dict[str, list[Net]] = defaultdict(list)
    for n in layout.nets:
        if n.kind == "belt":
            nets_by_id[n.net_id].append(n)
    for net_id, ns in sorted(nets_by_id.items()):
        if all(n.policy in ("surplus_backpressure", "chest_sink") for n in ns):
            # Dead-end fill nets and direct chest sinks have no belt surface.
            continue
        n = ns[0]
        es = by_net.get(net_id, [])
        tiles: set[tuple[int, int]] = set()
        for e in es:
            tiles |= set(entity_tiles(e))
        refs: list[tuple[int, int]] = []
        sources: set[tuple[int, int]] = set()
        for nn in ns:
            if nn.source is not None:
                src_pt = (nn.source.x, nn.source.y)
                refs.append(src_pt)
                sources.add(src_pt)
        providers: set[tuple[int, int]] = set()
        for te in layout.entities:
            if (te.kind == "terminal" and te.item == n.item
                    and str((te.extra or {}).get("role") or "") == "producer"):
                refs.append((te.x, te.y))
                providers.add((te.x, te.y))
        for nn in ns:
            refs.extend((s.x, s.y) for s in nn.sinks)
        nodes = set(tiles) | set(refs)
        if not nodes:
            continue
        parent = {t: t for t in nodes}
        for t in tiles:
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nb = (t[0] + dx, t[1] + dy)
                if nb in tiles:
                    union(parent, t, nb)
        for _pid, pts in pair_endpoints.items():
            if len(pts) == 2 and pts[0] in parent and pts[1] in parent:
                union(parent, pts[0], pts[1])
        for r in refs:
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nb = (r[0] + dx, r[1] + dy)
                if nb in tiles:
                    union(parent, r, nb)
        groups: dict[tuple[int, int], set[tuple[int, int]]] = defaultdict(set)
        for t in nodes:
            groups[find(parent, t)].add(t)
        if len(groups) <= 1:
            continue
        if len(sources) > 1 and all(
                any(src in grp for src in sources) for grp in groups.values()):
            # Independent split streams of the same produced item may feed
            # separate belt rows from distinct output ports/arms.
            continue
        if len(providers) >= 2:
            # Multiple abstract supply terminals may feed independent rows.
            bad_groups = [g for g in groups.values() if not (g & providers)]
            if not bad_groups:
                continue
            groups = {(i, i): g for i, g in enumerate(bad_groups)}
        src = (n.source.x, n.source.y) if n.source is not None else None
        if src is not None and src in parent:
            main = groups[find(parent, src)]
            src_linked = True
        else:
            main = max(groups.values(), key=len)
            src_linked = False
        isolated = sorted((sorted(g) for g in groups.values() if g is not main),
                          key=lambda g: g[0])
        sample = isolated[0][0]
        detail = ", ".join(str(g[0]) for g in isolated[:6])
        cb.add("error", "belt_disconnected",
               f"net {n.net_id} has {len(groups)} disconnected belt components "
               f"(source {'linked' if src_linked else 'isolated'}; first tiles: {detail})",
               [], list(sample))


def _check_inserter_belt_target(layout: Layout, cb: _CB):
    """Every inserter output must drop onto a belt of its own net.

    Input inserters pick from a belt or from a splitter that carries a belt
    surface (``extra.belt``); output inserters require a real belt on the drop
    tile — a splitter structure alone is not a valid drop target.
    """
    belts: dict[tuple[int, int], Entity] = {}
    splitter_tiles: dict[tuple[int, int], Entity] = {}
    for e in _active_entities(layout):
        if e.kind == "belt":
            belts[(e.x, e.y)] = e
        elif e.kind == "splitter":
            for c in entity_tiles(e):
                splitter_tiles[c] = e
    consumer_terms = {
        (t.x, t.y): t for t in layout.entities
        if t.kind == "terminal" and str((t.extra or {}).get("role") or "") == "consumer"}
    for e in _active_entities(layout):
        if e.kind != "inserter":
            continue
        role = str((e.extra or {}).get("role") or "")
        item = e.item or (e.extra or {}).get("item")
        items = list(e.items) if e.items else ([item] if item else [])
        net_id = f"net:{item}" if len(items) == 1 and item else None
        pick_dir = e.pickup_direction if e.pickup_direction is not None else e.direction
        drop_dir = e.drop_direction if e.drop_direction is not None else e.direction
        pdist = max(1, int(e.pickup_distance))
        ddist = max(1, int(e.drop_distance))
        pdx, pdy = DIRS.get(int(pick_dir), (0, 0))
        ddx, ddy = DIRS.get(int(drop_dir), (0, 0))
        pickup = (e.x + pdx * pdist, e.y + pdy * pdist)
        drop = (e.x + ddx * ddist, e.y + ddy * ddist)
        if role == "output":
            belt = belts.get(drop)
            ok = belt is not None and (not items or all(_belt_carries(belt, it) for it in items))
            if not ok:
                term = consumer_terms.get(drop)
                ok = bool(term is not None
                          and (not items or term.item in items))
            if not ok:
                cb.add("error", "inserter_output_no_belt",
                       f"{e.entity_id} drops onto {drop} without its own belt",
                       [e.entity_id], list(drop))
        elif role == "input":
            belt = belts.get(pickup)
            sp = splitter_tiles.get(pickup)
            ok = belt is not None and (not items or all(_belt_carries(belt, it) for it in items))
            if not ok and len(items) <= 1:
                ok = bool(sp is not None and (sp.extra or {}).get("belt")
                          and (net_id is None or sp.net_id == net_id))
            if not ok:
                cb.add("error", "inserter_belt_target",
                       f"{e.entity_id} picks from {pickup} without a belt",
                       [e.entity_id], list(pickup))


def _check_inserter_distance(layout: Layout, reg: Registry, cb: _CB):
    """Inserter pickup/drop distance must match its prototype reach.

    A long-handed inserter reaches exactly 2 tiles; basic/fast/bulk/stack reach
    1.  This forbids the legacy distance-1 geometry for long-handed and a
    distance-2 pick for a basic inserter."""
    for e in _active_entities(layout):
        if e.kind != "inserter":
            continue
        tier = reg.inserters.get(e.name)
        reach = int(round(tier.reach)) if tier is not None else 1
        if e.pickup_distance != reach or e.drop_distance != reach:
            cb.add("error", "inserter_distance_mismatch",
                   f"{e.entity_id} ({e.name}) pickup/drop distances "
                   f"{e.pickup_distance}/{e.drop_distance} != reach {reach}",
                   [e.entity_id], [e.x, e.y])


def _check_through_outputs(layout: Layout, blocks, reg: Registry, cb: _CB):
    """Through outputs drop directly onto the transit row bus.

    ``Port.through`` ports must have a real belt of the same item/net on the
    port tile, running along the row (perpendicular to the inserter drop).  A
    belt that faces back into the machine/inserter, a foreign item or a missing
    belt are hard errors; a bus that is too full for a side-load is a warning.
    """
    belts: dict[tuple[int, int], Entity] = {
        (e.x, e.y): e for e in _active_entities(layout) if e.kind == "belt"}
    ent_map = {(e.x, e.y): e for e in _active_entities(layout)}
    nets = {n.net_id: n for n in layout.nets if n.kind == "belt"}
    opp = {0: 8, 8: 0, 4: 12, 12: 4}
    dirs = {0: (0, -1), 4: (1, 0), 8: (0, 1), 12: (-1, 0)}
    for b in blocks:
        for p in b.ports:
            if not p.through:
                continue
            net_id = f"net:{p.item}"
            belt = belts.get((p.x, p.y))
            if belt is None:
                cb.add("error", "through_output_no_belt",
                       f"through output {p.port_id} at {(p.x, p.y)} has no belt",
                       [], [p.x, p.y])
                continue
            if belt.item != p.item or belt.net_id != net_id:
                cb.add("error", "through_output_item_mix",
                       f"through output {p.port_id} belt carries {belt.item}/{belt.net_id}",
                       [belt.entity_id], [p.x, p.y])
                continue
            if int(belt.direction) in (p.direction, opp[int(p.direction)]):
                cb.add("error", "through_output_wrong_direction",
                       f"through output {p.port_id} belt at {(p.x, p.y)} points at the "
                       f"machine instead of along the row", [belt.entity_id], [p.x, p.y])
                continue
            dx, dy = dirs[int(belt.direction)]
            ahead = ent_map.get((p.x + dx, p.y + dy))
            if ahead is not None and ahead.kind in ("machine", "inserter", "splitter"):
                cb.add("error", "through_output_wrong_direction",
                       f"through output {p.port_id} belt runs into {ahead.kind} at "
                       f"{(p.x + dx, p.y + dy)}", [belt.entity_id], [p.x, p.y])
                continue
            net = nets.get(net_id)
            if net is not None and net.capacity > 0 and net.rate > 0.5 * net.capacity:
                cb.add("warning", "through_output_rate_exceeded",
                       f"through output {p.port_id}: net {p.item} at "
                       f"{net.rate:.2f}/{net.capacity:.1f}/s; side-load does not fit",
                       [belt.entity_id], [p.x, p.y])
            cb.add("info", "through_output",
                   f"through output {p.port_id} drops onto the transit belt at "
                   f"{(p.x, p.y)}", [belt.entity_id], [p.x, p.y])


def _check_splitters(layout: Layout, reg: Registry, cb: _CB):
    splitters = [e for e in _active_entities(layout) if e.kind == "splitter"]
    for e in splitters:
        if e.width * e.height != 2:
            cb.add("error", "splitter_size",
                   f"{e.entity_id} footprint {e.width}x{e.height} must be 2 tiles", [e.entity_id])
        if e.direction in (0, 8):
            ok = e.width == 2 and e.height == 1
        elif e.direction in (4, 12):
            ok = e.width == 1 and e.height == 2
        else:
            ok = False
        if not ok:
            cb.add("error", "splitter_shape",
                   f"{e.entity_id} direction {e.direction} does not match "
                   f"footprint {e.width}x{e.height}", [e.entity_id])
        if not any(n.net_id == e.net_id for n in layout.nets if n.kind == "belt"):
            cb.add("error", "splitter_net",
                   f"{e.entity_id} belongs to no belt net", [e.entity_id])
        # the splitter must connect to the same net on at least one side
        belt_tiles = set()
        for x in _active_entities(layout):
            if x.net_id != e.net_id or x.entity_id == e.entity_id:
                continue
            if x.kind == "belt":
                belt_tiles.add((x.x, x.y))
            elif x.kind == "splitter":
                belt_tiles |= set(entity_tiles(x))
        for x in layout.entities:
            if (x.kind == "terminal" and x.item == e.item
                    and str((x.extra or {}).get("role") or "") == "producer"
                    and e.net_id == f"net:{e.item}"):
                belt_tiles.add((x.x, x.y))
        neighbour = False
        for cell in entity_tiles(e):
            for ddx, ddy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                if (cell[0] + ddx, cell[1] + ddy) in belt_tiles:
                    neighbour = True
                    break
            if neighbour:
                break
        if not neighbour:
            cb.add("error", "splitter_isolated",
                   f"{e.entity_id} has no belt neighbour", [e.entity_id])
        cells = list(entity_tiles(e))
        opp = {0: 8, 8: 0, 4: 12, 12: 4}.get(int(e.direction), 4)
        idx, idy = {0: (0, -1), 4: (1, 0), 8: (0, 1), 12: (-1, 0)}[int(e.direction)]
        ox, oy = {0: (0, -1), 4: (1, 0), 8: (0, 1), 12: (-1, 0)}[opp]
        input_ok = any((c[0] + ox, c[1] + oy) in belt_tiles for c in cells)
        output_ok = any((c[0] + idx, c[1] + idy) in belt_tiles for c in cells)
        if not input_ok:
            cb.add("error", "splitter_no_input",
                   f"{e.entity_id} has no belt on its input side", [e.entity_id])
        if not output_ok:
            cb.add("error", "splitter_no_output",
                   f"{e.entity_id} has no belt on its output side", [e.entity_id])


def validate_layout(layout: Layout, plan: Plan, blocks, reg: Registry) -> ValidationReport:
    cb = _CB()
    _check_geometry(layout, cb)
    _check_mixing(layout, cb)
    lane_usage = _check_lane_purity(layout, cb)
    _check_capacity(layout, cb, lane_usage)
    _check_side_load_upstream(layout, cb)
    _check_power(layout, reg, cb)
    _check_inserter_reach(layout, reg, cb)
    _check_inserter_belt_target(layout, cb)
    _check_inserter_distance(layout, reg, cb)
    multitype_checked = _check_inserter_types(layout, reg, cb)
    throughput = _check_inserter_throughput(layout, plan, reg, cb)
    _check_through_outputs(layout, blocks, reg, cb)
    _check_mass_balance(layout, plan, blocks, cb)
    _check_cross_stage(layout, plan, blocks, reg, cb)
    _check_underground(layout, reg, cb)
    _check_underground_entries(layout, cb)
    _check_underground_exits(layout, cb)
    _check_underground_entry_interrupts(layout, cb)
    _check_input_stubs(layout, cb)
    _check_through_inputs(layout, cb)
    _check_directed_flow(layout, cb)
    _check_cross_net(layout, blocks, cb)
    _check_counter_flow(layout, cb)
    _check_pole_on_belt(layout, cb)
    _check_dead_ends(layout, cb)
    _check_same_tier_interior(layout, cb)
    _check_pipe_pairs(layout, reg, cb)
    _check_pipe_network(layout, cb)
    _check_net_connectivity(layout, cb)
    _check_entity_on_terminal(layout, cb)
    _check_splitters(layout, reg, cb)
    errors = sum(1 for i in cb.issues if i.severity == "error")
    warns = sum(1 for i in cb.issues if i.severity == "warning")
    infos = sum(1 for i in cb.issues if i.severity == "info")
    for issue in cb.issues:
        if not issue.message_ru:
            issue.message_ru = issue_message_ru(issue.code, issue.message, issue.tile, issue.entity_ids)
    checks = [{"name": "geometry"}, {"name": "capacity"}, {"name": "mixing"},
              {"name": "lane_purity"}, {"name": "side_load_upstream"},
              {"name": "power"}, {"name": "inserter_reach"}, {"name": "mass_balance"},
              {"name": "cross_stage"}, {"name": "underground"},
              {"name": "feeds"}, {"name": "directed_flow"}, {"name": "cross_net"},
              {"name": "counter_flow"}, {"name": "dead_ends"},
              {"name": "pipe_pairs"},
              {"name": "pipe_network"},
              {"name": "net_connectivity"}, {"name": "entity_on_terminal"},
              {"name": "inserter_belt_target"}]
    if multitype_checked:
        checks.append({"name": "inserter_types"})
    if any(p.through for b in blocks for p in b.ports):
        checks.append({"name": "through_outputs"})
    if _strict_feeds(layout):
        checks.append({"name": "underground_exits"})
    checks.append({"name": "splitters"})
    if throughput is not None:
        checks.append(throughput)
    return ValidationReport(
        status="fail" if errors else "pass",
        errors=errors, warnings=warns, infos=infos, issues=cb.issues,
        checks=checks,
    )


def report_text(rep: ValidationReport) -> str:
    sev_ru = SEVERITY
    lines = [f"статус: {rep.status}  ошибок={rep.errors} предупреждений={rep.warnings} "
             f"информации={rep.infos}"]
    for i in rep.issues:
        loc = f" @{i.tile}" if i.tile else ""
        ids = f" [{','.join(i.entity_ids[:3])}]" if i.entity_ids else ""
        msg = i.message_ru or i.message
        lines.append(f"  [{sev_ru.get(i.severity, i.severity)}] {i.code}: {msg}{loc}{ids}")
    return "\n".join(lines)
