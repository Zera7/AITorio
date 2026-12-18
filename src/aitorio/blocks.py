"""Blocks and entity cells: recipe -> block instances -> entities (W3)."""
from __future__ import annotations

import itertools
from collections import Counter
from dataclasses import dataclass, field, replace
from typing import Any, cast

from .belt_rules import DIR_E, DIR_N, DIR_S, DIR_W, DIRS
from .compact_planner import (
    LONG_HANDED_INSERTER,
    CompactPlan,
    UnsupportedCompactPlanError,
    compact_plan_eligible,
    effective_per,
    plan_compact_chain,
    recipe_items,
    spread,
)
from .config import Config
from .inserter_rates import inserter_rate, required_inserters
from .inserter_select import (
    InserterSelectionError,
    is_multitype,
    max_far_inserter,
    max_far_rate,
    max_near_inserter,
    max_near_rate,
    validate_inserter_config,
)
from .lp import select_machine
from .model import BlockInstance, Entity, Plan, Port, Recipe, Registry


class BlockError(Exception):
    pass


SIDE_DIR = {"N": DIR_N, "E": DIR_E, "S": DIR_S, "W": DIR_W}
DIR_SIDE = {v: k for k, v in SIDE_DIR.items()}


@dataclass
class LocalEntity:
    key: str
    name: str
    kind: str
    x: int
    y: int
    width: int = 1
    height: int = 1
    direction: int = 0
    electric: bool = True
    extra: dict = field(default_factory=dict)


@dataclass
class LocalPort:
    port_id: str
    side: str
    x: int
    y: int
    direction: int
    kind: str
    item: str
    role: str
    lane: int = -1
    through: bool = False
    arms: int = 1
    key_item: str = ""
    flow_weight: float = 0.0
    direct: bool = False
    wrapped: bool = False


@dataclass
class BlockTemplate:
    key: str
    width: int
    height: int
    entities: list[LocalEntity]
    ports: list[LocalPort]
    machine_xy: tuple[int, int]
    machine_w: int
    machine_h: int


_TEMPLATE_CACHE: dict[str, BlockTemplate] = {}


def _fluid_sides(machine) -> tuple[list[str], list[str]]:
    ins, outs = [], []
    for fb in machine.fluid_boxes:
        side = DIR_SIDE[fb.connections[0]] if fb.connections else "N"
        if fb.production_type == "output":
            outs.append(side)
        else:
            ins.append(side)
    return ins, outs


def make_template(machine, recipe: Recipe, item_inputs: list[str], item_outputs: list[str],
                  fluid_inputs: list[str], fluid_outputs: list[str],
                  belt: str, inserter: str, pipe: str) -> BlockTemplate:
    key = "|".join([
        machine.name,
        ",".join(sorted(item_inputs)), ",".join(sorted(item_outputs)),
        ",".join(sorted(fluid_inputs)), ",".join(sorted(fluid_outputs)),
        belt, inserter, pipe,
    ])
    if key in _TEMPLATE_CACHE:
        return _TEMPLATE_CACHE[key]
    W, H = machine.width, machine.height
    mx, my = 2, 2
    width, height = W + 4, H + 4
    entities: list[LocalEntity] = []
    ports: list[LocalPort] = []

    entities.append(LocalEntity("machine", machine.name, "machine", mx, my, W, H, 0, True,
                                {"recipe": recipe.name}))

    # Fluid ports first: derive sides from the machine's fluid boxes, then avoid those
    # sides when placing item ports (prevents stub collisions).
    fin_sides, fout_sides = _fluid_sides(machine)
    reserved: set[str] = set()
    if fluid_inputs:
        reserved |= set(fin_sides)
    if fluid_outputs:
        reserved |= set(fout_sides)

    def side_prefs(pref: list[str]) -> list[str]:
        free = [s for s in pref if s not in reserved]
        used = [s for s in pref if s in reserved]
        return free + used

    # Item outputs
    output_sides = side_prefs(["E", "S", "N", "W"])
    ogroups: dict[str, list[str]] = {s: [] for s in output_sides}
    for i, item in enumerate(item_outputs):
        ogroups[output_sides[i % len(output_sides)]].append(item)
    counter = 100
    for side in output_sides:
        items = ogroups[side]
        if not items:
            continue
        span = H if side in ("E", "W") else W
        alongs = spread(len(items), span)
        for item, along in zip(items, alongs, strict=False):
            _add_item_port(entities, ports, side, along, mx, my, W, H, item, "output",
                           inserter, belt, counter)
            counter += 1
    out_used = {s for s in output_sides if ogroups[s]}

    # Item inputs: only W/N/S (E uses output geometry). Pack onto available sides when
    # fluids already reserve some sides.
    avail = [s for s in ["W", "N", "S"] if s not in reserved and s not in out_used]
    if not avail:
        avail = ["W"]
    groups: dict[str, list[str]] = {s: [] for s in avail}
    for i, item in enumerate(item_inputs):
        groups[avail[i % len(avail)]].append(item)
    counter = 0
    for side in avail:
        items = groups[side]
        if not items:
            continue
        span = H if side in ("W", "E") else W
        alongs = spread(len(items), span)
        for item, along in zip(items, alongs, strict=False):
            _add_item_port(entities, ports, side, along, mx, my, W, H, item, "input",
                           inserter, belt, counter)
            counter += 1

    _place_fluid_ports(entities, ports, machine, mx, my, W, H, fluid_inputs, fin_sides, "input", pipe)
    _place_fluid_ports(entities, ports, machine, mx, my, W, H, fluid_outputs, fout_sides, "output", pipe)

    tpl = BlockTemplate(key, width, height, entities, ports, (mx, my), W, H)
    _TEMPLATE_CACHE[key] = tpl
    return tpl


def _port_sides(n_inputs: int, n_outputs: int, span: int,
                split_input_sides: bool = False) -> list[str]:
    """Inputs on the N edge, outputs on the S edge (spill only when > span).

    With ``split_input_sides`` and two or more input items, inputs alternate
    N/S so different input nets occupy different edges (and thus different bus
    rows); outputs go to the currently less-loaded edge.
    """
    if split_input_sides and n_inputs >= 2:
        sides: list[str] = []
        nN = nS = 0
        for i in range(n_inputs):
            if i % 2 == 0:
                sides.append("N")
                nN += 1
            else:
                sides.append("S")
                nS += 1
        for _j in range(n_outputs):
            if nS <= nN:
                sides.append("S")
                nS += 1
            else:
                sides.append("N")
                nN += 1
        return sides
    sides = []
    for i in range(n_inputs):
        sides.append("N" if i < span else "S")
    free_s = span - max(0, n_inputs - span)
    for j in range(n_outputs):
        sides.append("S" if j < free_s else "N")
    return sides


def make_row_template(machine, recipe: Recipe, item_inputs: list[str], item_outputs: list[str],
                      belt: str, inserter: str, count: int,
                      split_input_sides: bool = False) -> BlockTemplate:
    """A compact row of ``count`` identical machines sharing N/S belt buses.

    Machines are adjacent (zero horizontal gap).  Every machine keeps its own
    inserter and one-tile belt stub on the block edge; global routing turns the
    aligned stubs into a shared bus.  Only item ports are supported here —
    fluid machines fall back to the single-machine template (documented).
    """
    key = "row|" + "|".join([
        machine.name, ",".join(sorted(item_inputs)), ",".join(sorted(item_outputs)),
        belt, inserter, str(count),
    ])
    if key in _TEMPLATE_CACHE:
        return _TEMPLATE_CACHE[key]
    W, H = machine.width, machine.height
    my = 2
    width = max(1, count * W)
    height = H + 4
    ports_spec: list[tuple[str, str]] = (
        [(i, "input") for i in item_inputs] + [(o, "output") for o in item_outputs]
    )
    sides = _port_sides(len(item_inputs), len(item_outputs), W, split_input_sides)
    # group ports per side once; the same slot layout repeats for every machine
    side_ports: dict[str, list[tuple[str, str]]] = {"N": [], "S": []}
    for (item, role), side in zip(ports_spec, sides, strict=False):
        side_ports[side].append((item, role))
    slots: dict[str, list[int]] = {
        side: spread(len(items), W) for side, items in side_ports.items()
    }
    entities: list[LocalEntity] = []
    ports: list[LocalPort] = []
    for k in range(count):
        mx = k * W
        entities.append(LocalEntity(f"machine_{k}", machine.name, "machine", mx, my, W, H, 0,
                                    True, {"recipe": recipe.name}))
        idx = 0
        for side in ("N", "S"):
            for along, (item, role) in zip(slots[side], side_ports[side], strict=False):
                x = mx + along
                if side == "N":
                    if role == "input":
                        ins_y, ins_dir = my - 1, DIR_S
                        stub_y, stub_dir = my - 2, DIR_S
                    else:
                        ins_y, ins_dir = my - 1, DIR_N
                        stub_y, stub_dir = my - 2, DIR_N
                else:
                    if role == "input":
                        ins_y, ins_dir = my + H, DIR_N
                        stub_y, stub_dir = my + H + 1, DIR_N
                    else:
                        ins_y, ins_dir = my + H, DIR_S
                        stub_y, stub_dir = my + H + 1, DIR_S
                tag = "in" if role == "input" else "out"
                opp = {0: 8, 8: 0, 4: 12, 12: 4}.get(ins_dir, 4)
                entities.append(LocalEntity(
                    f"{tag}_ins_{k}_{idx}", inserter, "inserter", x, ins_y, 1, 1, ins_dir,
                    True, {"role": role, "item": item,
                           "pickup_direction": opp, "drop_direction": ins_dir}))
                entities.append(LocalEntity(
                    f"{tag}_belt_{k}_{idx}", belt, "belt", x, stub_y, 1, 1, stub_dir, False,
                    {"role": f"{role}_stub", "item": item}))
                ports.append(LocalPort(f"{tag}_{item}_{k}_{idx}", side, x, stub_y, stub_dir,
                                       "item", item, role, -1))
                idx += 1
    tpl = BlockTemplate(key, width, height, entities, ports, (0, my), W, H)
    _TEMPLATE_CACHE[key] = tpl
    return tpl


def make_compact_row_template(machine, recipe: Recipe, item_inputs: list[str],
                              item_outputs: list[str], belt: str, inserter: str,
                              lh_inserter: str, count: int,
                              split_input_sides: bool = False) -> BlockTemplate:
    """Compact row (docs/03 IT-09/IT-10): margin 1, no stub.

    Machine at ``(1,1)``, bbox ``count*W+2 x H+2``.  Inserter sits on the bbox
    edge; its pickup/drop tile is the bus tile in the *gap* (``-1`` basic lane,
    ``-2`` long-handed lane).  Each flow on a side gets its own lane, so two
    input nets (or input+output) never share a row.
    """
    key = "compact|" + "|".join([
        machine.name, ",".join(sorted(item_inputs)), ",".join(sorted(item_outputs)),
        belt, inserter, lh_inserter, str(count), str(split_input_sides),
    ])
    if key in _TEMPLATE_CACHE:
        return _TEMPLATE_CACHE[key]
    W, H = machine.width, machine.height
    width = count * W + 2
    height = H + 2
    ports_spec: list[tuple[str, str]] = (
        [(i, "input") for i in item_inputs] + [(o, "output") for o in item_outputs]
    )
    sides = _port_sides(len(item_inputs), len(item_outputs), W, split_input_sides)
    side_ports: dict[str, list[tuple[str, str]]] = {"N": [], "S": []}
    for (item, role), side in zip(ports_spec, sides, strict=False):
        side_ports[side].append((item, role))
    entities: list[LocalEntity] = []
    ports: list[LocalPort] = []
    for k in range(count):
        mx = 1 + k * W
        entities.append(LocalEntity(f"machine_{k}", machine.name, "machine", mx, 1, W, H, 0,
                                    True, {"recipe": recipe.name}))
        idx = 0
        for side in ("N", "S"):
            items = side_ports[side]
            if not items:
                continue
            alongs = spread(len(items), W)
            for lane_i, (along, (item, role)) in enumerate(
                    zip(alongs, items, strict=False)):
                lane = 1 + min(lane_i, 1)  # 1 = basic, 2 = long-handed
                long_handed = lane == 2
                ins_name = lh_inserter if long_handed else inserter
                x = mx + along
                if side == "N":
                    ins_y = 0
                    if role == "input":
                        ins_dir = DIR_S
                        pickup_dir, drop_dir = DIR_N, DIR_S
                        port = (x, -lane)
                    else:
                        ins_dir = DIR_N
                        pickup_dir, drop_dir = DIR_S, DIR_N
                        port = (x, -lane)
                    pickup_d, drop_d = lane, lane
                else:
                    ins_y = H + 1
                    if role == "input":
                        ins_dir = DIR_N
                        pickup_dir, drop_dir = DIR_S, DIR_N
                        port = (x, H + 1 + lane)
                    else:
                        ins_dir = DIR_S
                        pickup_dir, drop_dir = DIR_N, DIR_S
                        port = (x, H + 1 + lane)
                    pickup_d, drop_d = lane, lane
                tag = "in" if role == "input" else "out"
                entities.append(LocalEntity(
                    f"{tag}_ins_{k}_{idx}", ins_name, "inserter", x, ins_y, 1, 1, ins_dir,
                    True, {"role": role, "item": item,
                           "pickup_direction": pickup_dir, "drop_direction": drop_dir,
                           "pickup_distance": pickup_d, "drop_distance": drop_d}))
                ports.append(LocalPort(f"{tag}_{item}_{k}_{idx}", side, port[0], port[1],
                                       ins_dir, "item", item, role, -1))
                idx += 1
    tpl = BlockTemplate(key, width, height, entities, ports, (1, 1), W, H)
    _TEMPLATE_CACHE[key] = tpl
    return tpl


def _edge_arm_dirs(side: str, role: str) -> tuple[int, int, int]:
    """Return (inserter, pickup, drop) directions for an N/S edge arm."""
    if side == "N":
        if role == "input":
            return DIR_S, DIR_N, DIR_S
        return DIR_N, DIR_S, DIR_N
    if role == "input":
        return DIR_N, DIR_S, DIR_N
    return DIR_S, DIR_N, DIR_S


def _edge_item_role(item: str, item_inputs: list[str], item_outputs: list[str]) -> str:
    return "input" if item in item_inputs and item not in item_outputs else "output"


def _lane_belt(eid: str, belt: str, x: int, y: int, direction: int,
               item: str, role: str) -> LocalEntity:
    return LocalEntity(eid, belt, "belt", x, y, 1, 1, direction, False,
                       {"item": item, "lane": True, "role": role})


def _add_item_port(entities, ports, side, along, mx, my, W, H, item, role, inserter, belt, idx):
    if side == "W":
        ins_x, ins_y = mx - 1, my + along
        stub_x, stub_y = mx - 2, my + along
        ins_dir = stub_dir = DIR_E if role == "input" else DIR_W
        port_side, port_dir = "W", stub_dir
    elif side == "E":
        ins_x, ins_y = mx + W, my + along
        stub_x, stub_y = mx + W + 1, my + along
        ins_dir = stub_dir = DIR_W if role == "input" else DIR_E
        port_side, port_dir = "E", stub_dir
    elif side == "N":
        ins_x = stub_x = mx + along
        if role == "input":
            ins_y, ins_dir = my - 1, DIR_S
            stub_y, stub_dir = my - 2, DIR_S
        else:
            ins_y, ins_dir = my - 1, DIR_N
            stub_y, stub_dir = my - 2, DIR_N
        port_side, port_dir = "N", stub_dir
    else:  # S
        ins_x = stub_x = mx + along
        if role == "input":
            ins_y, ins_dir = my + H, DIR_N
            stub_y, stub_dir = my + H + 1, DIR_N
        else:
            ins_y, ins_dir = my + H, DIR_S
            stub_y, stub_dir = my + H + 1, DIR_S
        port_side, port_dir = "S", stub_dir
    tag = "in" if role == "input" else "out"
    opp = {0: 8, 8: 0, 4: 12, 12: 4}.get(ins_dir, 4)
    entities.append(LocalEntity(f"{tag}_ins_{idx}", inserter, "inserter", ins_x, ins_y, 1, 1,
                                ins_dir, True, {"role": role, "item": item,
                                               "pickup_direction": opp, "drop_direction": ins_dir}))
    entities.append(LocalEntity(f"{tag}_belt_{idx}", belt, "belt", stub_x, stub_y, 1, 1,
                                ins_dir if side in ("W", "E") else stub_dir, False,
                                {"role": f"{role}_stub", "item": item}))
    ports.append(LocalPort(f"{tag}_{item}_{idx}", port_side, stub_x, stub_y, port_dir,
                           "item", item, role, -1))


def _place_fluid_ports(entities, ports, machine, mx, my, W, H, fluids, sides, role, pipe):
    if not fluids:
        return
    # group by side
    groups: dict[str, list[str]] = {}
    for i, f in enumerate(fluids):
        side = sides[i % len(sides)] if sides else ("N" if role == "input" else "S")
        groups.setdefault(side, []).append(f)
    for side, items in groups.items():
        alongs = spread(len(items), W if side in ("N", "S") else H)
        for j, fluid in enumerate(items):
            if side in ("N", "S"):
                x = mx + alongs[j]
                x = max(mx, min(mx + W - 1, x))
                y = my - 1 if side == "N" else my + H
            else:
                y = my + alongs[j]
                y = max(my, min(my + H - 1, y))
                x = mx - 1 if side == "W" else mx + W
            eid = f"pipe_{role}_{j}"
            entities.append(LocalEntity(eid, pipe, "pipe", x, y, 1, 1, 0, False,
                                        {"role": f"fluid_{role}", "fluid": fluid}))
            ports.append(LocalPort(f"{role}_{fluid}", side, x, y, SIDE_DIR[side], "fluid", fluid, role, -1))


def _parallel_template(machine, recipe: Recipe, inputs: list[str], outputs: list[str],
                       fluid_in: list[str], fluid_out: list[str], belt: str,
                       inserter: str, pipe: str) -> BlockTemplate:
    """Allocate distinct perimeter tiles when a recipe needs parallel arms."""
    width, height = machine.width, machine.height
    x = y = 2
    entities = [LocalEntity("machine", machine.name, "machine", x, y, width, height)]
    ports: list[LocalPort] = []
    fin, fout = _fluid_sides(machine)
    reserved = set(fin if fluid_in else []) | set(fout if fluid_out else [])
    spans = {"N": width, "S": width, "E": height, "W": height}
    slots: dict[str, list[tuple[str, str]]] = {side: [] for side in spans if side not in reserved}
    input_order = ("N", "W", "S", "E") if len(set(inputs)) == 1 else ("W", "N", "S", "E")
    for role, items, order in (("output", outputs, ("S", "E", "N", "W")),
                               ("input", inputs, input_order)):
        for item, count in sorted(Counter(items).items(), key=lambda pair: -pair[1]):
            usable = [side for side in order if side in slots]
            for side in sorted(usable, key=lambda side: bool(slots[side])):
                available = spans[side] - len(slots[side])
                take = min(count, available)
                slots[side].extend([(item, role)] * take)
                count -= take
                if not count:
                    break
            if count:
                raise BlockError(f"{recipe.name} on {machine.name}: {count} more {inserter} arm(s) "
                                 f"needed for {role} {item}; the available perimeter is full")
    # Clockwise order connects consecutive arms via a dedicated belt run. The
    # trunk only needs one inlet or outlet for the entire run.
    rim = ([(0, py) for py in range(height + 3, -1, -1)]
           + [(px, 0) for px in range(1, width + 4)]
           + [(width + 3, py) for py in range(1, height + 4)]
           + [(px, height + 3) for px in range(width + 2, 0, -1)])
    for side in ("W", "N", "E", "S"):
        assignments = slots.get(side, [])
        alongs = spread(len(assignments), spans[side])
        if side in ("W", "S"):
            alongs.reverse()
        for along, (item, role) in zip(alongs, assignments, strict=True):
            _add_item_port(entities, ports, side, along, x, y, width, height, item, role,
                           inserter, belt, len(ports))
    stub_entities = {(e.x, e.y): e for e in entities if e.kind == "belt"}
    groups: list[list[LocalPort]] = []
    for port in ports:
        if groups and (groups[-1][-1].item, groups[-1][-1].role) == (port.item, port.role):
            groups[-1].append(port)
        else:
            groups.append([port])
    ports = []
    for group in groups:
        first, last = group[0], group[-1]
        anchor = first if first.role == "input" else last
        anchor.arms = len(group)
        ports.append(anchor)
        if len(group) > 1:
            for p in group:
                stub_entities[p.x, p.y].extra["lane"] = True
        start = rim.index((first.x, first.y))
        end = rim.index((last.x, last.y))
        for tile, ahead in zip(rim[start:end], rim[start + 1:end + 1], strict=True):
            segment = stub_entities.get(tile)
            if segment is None:
                segment = LocalEntity(f"run_{tile[0]}_{tile[1]}", belt, "belt", tile[0], tile[1],
                                      electric=False, extra={"item": first.item})
                entities.append(segment)
            segment.direction = next(d for d, offset in DIRS.items()
                                     if offset == (ahead[0] - tile[0], ahead[1] - tile[1]))
            segment.extra["lane"] = True
    _place_fluid_ports(entities, ports, machine, x, y, width, height, fluid_in, fin, "input", pipe)
    _place_fluid_ports(entities, ports, machine, x, y, width, height, fluid_out, fout, "output", pipe)
    return BlockTemplate("parallel|" + machine.name, width + 4, height + 4, entities, ports,
                         (x, y), width, height)


def _parallel_items(items: list[str], flows: dict[str, float], rate: float) -> list[str]:
    return [item for item in dict.fromkeys(items)
            for _ in range(max(1, required_inserters(flows[item], rate)))]


def _slot_offsets(count: int, span: int, used: set[int] | None = None) -> list[int]:
    """Deterministic distinct tile offsets inside a machine edge."""
    taken = used or set()
    free = [i for i in range(span) if i not in taken]
    if count <= 0:
        return []
    if count >= len(free):
        return free[:count]
    raw = spread(count, span)
    out: list[int] = []
    for pos in raw:
        if pos in taken or pos in out:
            continue
        out.append(pos)
    for pos in free:
        if len(out) >= count:
            break
        if pos not in out:
            out.append(pos)
    return sorted(out[:count])


def flow_key(flows: dict[str, float]) -> str:
    return ";".join(f"{k}={flows[k]!r}" for k in sorted(flows))


def _line_arm_plan(W: int, H: int, item_in: list[str], item_out: list[str],
                   parallel_in: list[str], parallel_out: list[str],
                   flows_in: dict[str, float], flows_out: dict[str, float],
                   rate_fast: float, rate_lh: float) -> dict | None:
    """Pick a compact single-line arm layout for a multi-arm row.

    The east gap column carries one input item with fast inserters; its
    internal trunk branches through splitters in the free row above the
    machines.  The north edge holds at most one long-handed item (far lane)
    and the south edge holds a near fast lane plus a far long-handed lane.
    """
    counts_in = Counter(parallel_in)
    counts_out = Counter(parallel_out)
    if not counts_in and not counts_out:
        return None
    all_items = list(dict.fromkeys([*parallel_in, *parallel_out]))
    roles = {item: "input" for item in counts_in}
    roles.update({item: "output" for item in counts_out if item not in roles})
    best: tuple | None = None
    for e_item in item_in:
        if e_item not in counts_in:
            continue
        e_count = min(H, counts_in[e_item])
        for ec in range(e_count, 0, -1):
            if ec * rate_fast + 1e-9 < flows_in.get(e_item, 0.0) and ec < H:
                continue
            residual: dict[str, float] = {}
            for item in all_items:
                base = flows_in.get(item, 0.0) if roles[item] == "input" else flows_out.get(item, 0.0)
                cap = ec * rate_fast if item == e_item and roles[item] == "input" else 0.0
                rem = max(0.0, base - cap)
                if rem > 1e-9:
                    residual[item] = rem
            if len(residual) > 3:
                continue
            items = sorted(residual)
            for choices in itertools.product(("top", "near", "far"), repeat=len(items)):
                lanes: dict[str, str] = {}
                ok = True
                for item, lane in zip(items, choices, strict=True):
                    if lane in lanes.values():
                        ok = False
                        break
                    if item == e_item and residual.get(item, 0.0) > 1e-9 and lane != "far":
                        ok = False
                        break
                    lanes[item] = lane
                if not ok:
                    continue
                lane_n = {"top": 0, "near": 0, "far": 0}
                lane_item: dict[str, str | None] = {"top": None, "near": None, "far": None}
                for item, lane in lanes.items():
                    n_arms = required_inserters(residual[item],
                                                 rate_fast if lane == "near" else rate_lh)
                    if n_arms <= 0:
                        continue
                    lane_n[lane] = n_arms
                    lane_item[lane] = item
                if lane_n["top"] > W or lane_n["near"] > W or lane_n["far"] > W:
                    continue
                if lane_n["near"] + lane_n["far"] > W:
                    continue
                # Every lane must fit its residual flow with the chosen arms.
                for lane in ("top", "near", "far"):
                    lane_name = lane_item[lane]
                    if lane_name is None:
                        continue
                    rate = rate_fast if lane == "near" else rate_lh
                    if lane_n[lane] * rate + 1e-9 < residual[lane_name]:
                        ok = False
                        break
                if not ok:
                    continue
                # Prefer fewer arms; keep outputs on the near south lane.
                total_arms = ec + lane_n["top"] + lane_n["near"] + lane_n["far"]
                output_far = sum(1 for lane in ("top", "far")
                                 if lane_item[lane] is not None
                                 and roles[lane_item[lane] or ""] == "output")
                score = (total_arms, output_far, ec)
                cand = (score, e_item, ec, lane_item, lane_n, residual)
                if best is None or cand[0] < best[0]:
                    best = cand
    if best is None:
        return None
    _score, e_item, ec, lane_item, lane_n, residual = best
    return {
        "e_item": e_item, "e_count": ec, "lane_item": lane_item,
        "lane_n": lane_n, "residual": residual,
    }


def make_lane_producer_template(machine, recipe: Recipe, shared_items: list[str],
                                unique_items: list[str], output_item: str,
                                inserter: str, output_dist: int = 1,
                                output_off: int | None = None,
                                shared_inserters: list[str] | None = None,
                                unique_inserters: list[str] | None = None,
                                output_inserter: str | None = None) -> BlockTemplate:
    """Single-machine line template: shared inputs on top, unique left, output bottom."""
    W, H = machine.width, machine.height
    if output_off is None:
        output_off = W // 2
    key_parts = [
        machine.name, recipe.name, ",".join(shared_items), ",".join(unique_items),
        output_item, inserter, str(output_dist), str(output_off),
    ]
    if (shared_inserters is not None or unique_inserters is not None
            or output_inserter is not None):
        key_parts += [
            "I", ",".join(shared_inserters or []),
            ",".join(unique_inserters or []), output_inserter or "",
        ]
    key = "lane|producer|" + "|".join(key_parts)
    if key in _TEMPLATE_CACHE:
        return _TEMPLATE_CACHE[key]
    if len(shared_items) != 2 or len(shared_items) > W or len(unique_items) > H:
        raise BlockError(f"{recipe.name}: unsupported lane producer port geometry")
    width = W
    height = 4 + H
    entities: list[LocalEntity] = [
        LocalEntity("machine_0", machine.name, "machine", 0, 2, W, H, 0, True,
                    {"recipe": recipe.name}),
    ]
    ports: list[LocalPort] = []
    for idx, item in enumerate(shared_items):
        shared_ins = (shared_inserters[idx]
                      if shared_inserters is not None and idx < len(shared_inserters)
                      else inserter)
        entities.append(LocalEntity(
            f"in_shared_{idx}", shared_ins, "inserter", idx, 1, 1, 1, DIR_S, True, {
                "role": "input", "item": item, "pickup_direction": DIR_N,
                "drop_direction": DIR_S, "pickup_distance": 1, "drop_distance": 1}))
        ports.append(LocalPort(f"in_{item}_agg", "N", idx, 0, DIR_E, "item", item,
                               "input", idx, arms=1))
    start_row = 2 + (H - len(unique_items)) // 2
    for idx, item in enumerate(unique_items):
        row = start_row + idx
        unique_ins = (unique_inserters[idx]
                      if unique_inserters is not None and idx < len(unique_inserters)
                      else inserter)
        entities.append(LocalEntity(
            f"in_unique_{idx}", unique_ins, "inserter", -1, row, 1, 1, DIR_E, True, {
                "role": "input", "item": item, "pickup_direction": DIR_W,
                "drop_direction": DIR_E, "pickup_distance": 1, "drop_distance": 1}))
        ports.append(LocalPort(f"in_{item}_agg", "W", -2, row, DIR_E, "item", item,
                               "input", -1, arms=1))
    out_x = output_off
    out_y = 2 + H
    out_name = (output_inserter if output_inserter is not None
                else (inserter if output_dist == 1 else LONG_HANDED_INSERTER))
    entities.append(LocalEntity(
        "out_ins", out_name, "inserter", out_x, out_y, 1, 1, DIR_S, True, {
            "role": "output", "item": output_item, "pickup_direction": DIR_N,
            "drop_direction": DIR_S, "pickup_distance": output_dist,
            "drop_distance": output_dist}))
    ports.append(LocalPort(f"ou_{output_item}_agg", "S", out_x, out_y + output_dist, DIR_E,
                           "item", output_item, "output", -1, arms=1))
    tpl = BlockTemplate(key, width, height, entities, ports, (0, 2), W, H)
    _TEMPLATE_CACHE[key] = tpl
    return tpl


def make_lane_row_template(machine, recipe: Recipe, input_items: list[str],
                           output_item: str, inserter: str, belt: str,
                           count: int,
                           input_inserter: str | None = None,
                           output_inserter: str | None = None) -> BlockTemplate:
    """Machine row with shared input lanes on y=6 and output north on y=0."""
    W, H = machine.width, machine.height
    key_parts = [
        machine.name, recipe.name, ",".join(input_items), output_item,
        inserter, belt, str(count),
    ]
    if input_inserter is not None or output_inserter is not None:
        key_parts += ["I", input_inserter or "", output_inserter or ""]
    key = "lane|row|" + "|".join(key_parts)
    if key in _TEMPLATE_CACHE:
        return _TEMPLATE_CACHE[key]
    if len(input_items) != 2 or W < 2 or count < 2:
        raise BlockError(f"{recipe.name}: lane row needs two input items")
    width = count * W
    height = 4 + H
    in_ins_row = 2 + H
    in_row = 3 + H
    entities: list[LocalEntity] = []
    ports: list[LocalPort] = []
    for k in range(count):
        mx = k * W
        entities.append(LocalEntity(f"machine_{k}", machine.name, "machine", mx, 2,
                                    W, H, 0, True, {"recipe": recipe.name}))
        entities.append(LocalEntity(
            f"in_ins_{k}", input_inserter or inserter, "inserter",
            mx + W // 2, in_ins_row, 1, 1, DIR_N, True, {
                "role": "input", "items": list(input_items),
                "pickup_direction": DIR_S, "drop_direction": DIR_N,
                "pickup_distance": 1, "drop_distance": 1}))
        ox = mx + W // 2
        entities.append(LocalEntity(
            f"out_ins_{k}", output_inserter or inserter, "inserter",
            ox, 1, 1, 1, DIR_N, True, {
                "role": "output", "item": output_item, "pickup_direction": DIR_S,
                "drop_direction": DIR_N, "pickup_distance": 1, "drop_distance": 1}))
    max_in_x = (count - 1) * W + (len(input_items) - 1)
    for x in range(0, max_in_x + 1):
        entities.append(LocalEntity(
            f"in_row_{x}", belt, "belt", x, in_row, 1, 1, DIR_E, False, {
                "lanes": list(input_items), "role": "input_port"}))
    min_out_x = W // 2
    max_out_x = (count - 1) * W + W // 2
    for x in range(min_out_x, max_out_x + 1):
        entities.append(LocalEntity(
            f"out_row_{x}", belt, "belt", x, 0, 1, 1, DIR_E, False, {
                "item": output_item,
                "role": "output_stub" if x == max_out_x else "output_port"}))
    for idx, item in enumerate(input_items):
        ports.append(LocalPort(f"in_{item}_agg", "S", 0, in_row, DIR_E, "item", item,
                               "input", idx, arms=count))
    ports.append(LocalPort(f"ou_{output_item}_agg", "N", max_out_x, 0, DIR_E,
                           "item", output_item, "output", -1, arms=count))
    tpl = BlockTemplate(key, width, height, entities, ports, (0, 2), W, H)
    _TEMPLATE_CACHE[key] = tpl
    return tpl

def _parse_lane_spec(
        text: str,
) -> list[tuple[Any, ...]]:
    if not text:
        return []
    out: list[tuple[Any, ...]] = []
    for part in text.split(","):
        fields = part.split(":")
        off_s, role_s, item = fields[0], fields[1], fields[2]
        dist = int(fields[3]) if len(fields) > 3 else 1
        off: int | tuple[int, ...]
        if "/" in off_s:
            off = tuple(int(x) for x in off_s.split("/"))
        else:
            off = int(off_s)
        spec: tuple[Any, ...] = (
            off, "input" if role_s == "i" else "output", item, dist)
        if len(fields) > 4 and fields[4]:
            spec = (*spec, fields[4])
        out.append(spec)
    return out


def make_lane_line_template(machine, recipe: Recipe, count: int,
                            top_spec: list[tuple[Any, ...]],
                            bottom_spec: list[tuple[Any, ...]],
                            inserter: str, prefix: str = "lane|line|",
                            fluid_ports: list[tuple[str, str, str, int]] | None = None,
                            pipe: str = "pipe",
                            west_spec: list[tuple[Any, ...]] | None = None,
                            east_spec: list[tuple[Any, ...]] | None = None,
                            side_pads: tuple[int, int] | None = None,
                            port_splits: dict[str, int] | None = None,
                            direct_items: list[str] | None = None,
                            wrapped_items: list[str] | None = None) -> BlockTemplate:
    """Multi-machine single-recipe line block with compact near/far arm specs."""
    W, H = machine.width, machine.height
    west_spec = west_spec or []
    east_spec = east_spec or []
    port_splits = port_splits or {}
    direct_set = set(direct_items or [])
    wrapped_set = set(wrapped_items or [])

    def _real_item(token: str) -> str:
        return token.split("#", 1)[0]

    def _is_split_token(token: str) -> bool:
        return "#" in token

    def _token_weight(token: str) -> float:
        if "#" not in token:
            return 0.0
        if "~" in token:
            return float(token.split("~", 1)[1])
        return 1.0

    def _off_text(off: int | tuple[int, ...]) -> str:
        if isinstance(off, tuple):
            return "/".join(str(int(x)) for x in off)
        return str(int(off))

    if (west_spec or east_spec) and side_pads is None:
        side_pads = (2 if west_spec or east_spec else 0,
                     2 if west_spec or east_spec else 0)
    left_pad, right_pad = side_pads or (0, 0)
    def _arm_text(arm: tuple[Any, ...]) -> str:
        off, role, item, dist = arm[:4]
        text = f"{_off_text(off)}:{'i' if role == 'input' else 'o'}:{item}:{dist}"
        if len(arm) > 4 and arm[4]:
            text += f":{arm[4]}"
        return text

    top_s = ",".join(_arm_text(arm) for arm in top_spec)
    bottom_s = ",".join(_arm_text(arm) for arm in bottom_spec)
    def _side_s(spec):
        return ",".join(_arm_text(arm) for arm in spec)
    segs = [
        machine.name, recipe.name, str(count), top_s, bottom_s, inserter,
    ]
    if side_pads is not None:
        segs += ["S", f"{left_pad},{right_pad}",
                 _side_s(west_spec), _side_s(east_spec)]
    if port_splits:
        segs += ["P", ",".join(
            f"{item}:{count}" for item, count in sorted(port_splits.items()))]
    if fluid_ports:
        segs += ["F", ",".join(
            f"{side}:{role}:{fluid}:{off}"
            for side, role, fluid, off in fluid_ports)]
    if direct_set:
        segs += ["C", ",".join(sorted(direct_set))]
    if wrapped_set:
        segs += ["W", ",".join(sorted(wrapped_set))]
    key = prefix + "|".join(segs)
    if key in _TEMPLATE_CACHE:
        return _TEMPLATE_CACHE[key]
    if count < 1 or len(top_spec) > W or len(bottom_spec) > W:
        raise BlockError(f"{recipe.name}: unsupported lane line arm geometry")
    if (west_spec or east_spec) and count != 1:
        raise BlockError(
            f"{recipe.name}: side arms require a single-machine block")
    if len(west_spec) > H or len(east_spec) > H:
        raise BlockError(f"{recipe.name}: unsupported side arm geometry")
    width = count * W + left_pad + right_pad
    height = 4 + H
    bottom_ins_y = 2 + H
    entities: list[LocalEntity] = []
    for k in range(count):
        mx = left_pad + k * W
        entities.append(LocalEntity(f"machine_{k}", machine.name, "machine", mx, 2,
                                    W, H, 0, True, {"recipe": recipe.name}))
        for side, spec in (("top", top_spec), ("bottom", bottom_spec)):
            y = 1 if side == "top" else bottom_ins_y
            edge = "N" if side == "top" else "S"
            for idx, arm in enumerate(spec):
                off, role, item, dist = arm[:4]
                off_k = off[k] if isinstance(off, tuple) else off
                if off_k < 0:
                    continue
                direction, pickup, drop = _edge_arm_dirs(edge, role)
                arm_name = (arm[4] if len(arm) > 4 and arm[4]
                            else (inserter if dist == 1 else LONG_HANDED_INSERTER))
                entities.append(LocalEntity(
                    f"{side}_{k}_{idx}", arm_name, "inserter", mx + int(off_k), y,
                    1, 1, direction, True, {
                        "role": role, "item": _real_item(item),
                        "pickup_direction": pickup,
                        "drop_direction": drop, "pickup_distance": dist,
                        "drop_distance": dist}))
    for side_name, spec in (("W", west_spec), ("E", east_spec)):
        if not spec:
            continue
        arm_x = left_pad - 1 if side_name == "W" else left_pad + count * W
        col_x = 0 if side_name == "W" else width - 1
        for idx, arm in enumerate(spec):
            y_off, role, item, dist = arm[:4]
            if dist != 1:
                raise BlockError(f"{recipe.name}: side arms must use fast reach")
            if isinstance(y_off, tuple):
                raise BlockError(f"{recipe.name}: side arms must use scalar offsets")
            arm_y = 2 + y_off
            if side_name == "W":
                if role == "input":
                    ins_dir, pickup, drop = DIR_E, DIR_W, DIR_E
                else:
                    ins_dir, pickup, drop = DIR_W, DIR_E, DIR_W
            else:
                if role == "input":
                    ins_dir, pickup, drop = DIR_W, DIR_E, DIR_W
                else:
                    ins_dir, pickup, drop = DIR_E, DIR_W, DIR_E
            side_inserter = (arm[4] if len(arm) > 4 and arm[4]
                             else inserter)
            entities.append(LocalEntity(
                f"{side_name.lower()}_{idx}", side_inserter, "inserter",
                arm_x, arm_y, 1, 1, ins_dir, True, {
                    "role": role, "item": _real_item(item),
                    "pickup_direction": pickup, "drop_direction": drop,
                    "pickup_distance": 1, "drop_distance": 1,
                    "side_arm": True}))
    ports: list[LocalPort] = []
    for side, spec in (("top", top_spec), ("bottom", bottom_spec)):
        groups: dict[tuple[str, str, int],
                      list[int | tuple[int, ...]]] = {}
        for arm in spec:
            off, role, item, dist = arm[:4]
            groups.setdefault((role, item, dist), []).append(off)
        for (role, token, dist), offs in sorted(groups.items()):
            if side == "top":
                y = 0 if dist == 1 else -1
            else:
                y = 3 + H if dist == 1 else 4 + H
            all_cols = [
                k * W + (off[k] if isinstance(off, tuple) else off)
                for off in offs for k in range(count)
                if (off[k] if isinstance(off, tuple) else off) >= 0]
            min_col = min(all_cols)
            active_arms = len(all_cols)
            splits = port_splits.get(token, 1)
            if splits > 1:
                lo_x = left_pad + min_col
                xs = [lo_x] * splits
                for si, px in enumerate(xs):
                    ports.append(LocalPort(
                        f"{role[:2]}_{token}_{'n' if side == 'top' else 's'}"
                        f"_agg_p{si}",
                        "N" if side == "top" else "S", px, y,
                        DIR_E, "item", _real_item(token), role, -1,
                        arms=active_arms, key_item=token,
                        direct=(role == "output" and token in direct_set),
                        wrapped=(token in wrapped_set),
                        flow_weight=(_token_weight(token)
                                     if _is_split_token(token) else 1.0)))
            else:
                ports.append(LocalPort(
                    f"{role[:2]}_{token}_{'n' if side == 'top' else 's'}_agg",
                    "N" if side == "top" else "S", left_pad + min_col, y,
                    DIR_E, "item", _real_item(token), role, -1,
                    arms=active_arms, key_item=token,
                    direct=(role == "output" and token in direct_set),
                    wrapped=(token in wrapped_set),
                    flow_weight=(_token_weight(token)
                                 if _is_split_token(token) else 0.0)))
    for side_name, spec in (("W", west_spec), ("E", east_spec)):
        if not spec:
            continue
        col_x = 0 if side_name == "W" else width - 1
        groups2: dict[tuple[str, str], list[int]] = {}
        for y_off, role, item, _dist in spec:
            if isinstance(y_off, tuple):
                raise BlockError(f"{recipe.name}: side arms must use scalar offsets")
            groups2.setdefault((role, item), []).append(2 + y_off)
        for (role, token), ys in sorted(groups2.items()):
            ports.append(LocalPort(
                f"{role[:2]}_{token}_{side_name.lower()}_side", side_name,
                col_x, min(ys), DIR_N, "item", _real_item(token), role, -1,
                arms=len(ys), key_item=token,
                flow_weight=_token_weight(token)))
    for idx, (side, role, fluid, off) in enumerate(fluid_ports or []):
        y = 1 if side == "N" else bottom_ins_y
        for k in range(count):
            mx = left_pad + k * W
            entities.append(LocalEntity(
                f"fluid_{idx}_{k}", pipe, "pipe", mx + off, y, 1, 1, 0, False,
                {"role": f"fluid_{role}", "fluid": fluid}))
            port_id = (f"fluid_{role}_{fluid}_{k}" if count > 1
                       else f"fluid_{role}_{fluid}")
            ports.append(LocalPort(
                port_id, side, mx + off, y, SIDE_DIR[side], "fluid",
                fluid, role, -1))
    tpl = BlockTemplate(key, width, height, entities, ports, (0, 2), W, H)
    _TEMPLATE_CACHE[key] = tpl
    return tpl

def make_parallel_multi_row_template(machine, recipe: Recipe, item_inputs: list[str],
                                     item_outputs: list[str], parallel_in: list[str],
                                     parallel_out: list[str], inserter: str,
                                     lh_inserter: str, rate_fast: float, rate_lh: float,
                                     flows_in: dict[str, float], flows_out: dict[str, float],
                                     count: int, belt: str = "transport-belt") -> BlockTemplate | None:
    """Compact single-line row for recipes that need several arms per item.

    All machines stand adjacent in one line with a two-tile gap after each for
    an east-side vertical lane.  Inputs and outputs are wired inside the block:
    straight horizontal buses on the north and south edges, plus one internal
    splitter comb feeding the east columns.  The block exposes one aggregate
    stub per item/role, so the global router only lays three short connections
    instead of a web of per-arm belts.
    """
    W, H = machine.width, machine.height
    plan = _line_arm_plan(W, H, item_inputs, item_outputs, parallel_in,
                          parallel_out, flows_in, flows_out, rate_fast, rate_lh)
    if plan is None:
        return None
    e_item: str = plan["e_item"]
    e_count: int = plan["e_count"]
    lane_item: dict[str, str | None] = plan["lane_item"]
    lane_n: dict[str, int] = plan["lane_n"]
    key = "parallel|multi|" + "|".join([
        machine.name, ",".join(sorted(item_inputs)), ",".join(sorted(item_outputs)),
        ",".join(sorted(parallel_in)), ",".join(sorted(parallel_out)),
        inserter, lh_inserter, belt, repr(rate_fast), repr(rate_lh),
        flow_key(flows_in), flow_key(flows_out), str(count),
    ])
    if key in _TEMPLATE_CACHE:
        return _TEMPLATE_CACHE[key]
    my = 3
    top_row = my - 3
    trunk_row = my - 2
    branch_row = my - 1
    s_ins_row = my + H
    near_row = my + H + 1
    far_row = my + H + 2
    has_far = lane_item["far"] is not None
    left_margin = 3
    width = left_margin + count * (W + 2)
    height = my + H + (2 if has_far else 1) + 1
    port_cols = [left_margin + k * (W + 2) + W + 1 for k in range(count)]
    entities: list[LocalEntity] = []
    ports: list[LocalPort] = []
    exposed: dict[tuple[str, str], tuple[int, int, int, str]] = {}
    # aggregate arm counts per (role, item)
    arm_counts: Counter[tuple[str, str]] = Counter()
    for k in range(count):
        mx = 3 + k * (W + 2)
        entities.append(LocalEntity(f"machine_{k}", machine.name, "machine", mx, my, W, H, 0,
                                    True, {"recipe": recipe.name}))

    def add_arm(prefix: str, k: int, idx: int, name: str, x: int, y: int, direction: int,
                role: str, item: str, pickup_direction: int, dist: int,
                port: tuple[int, int] | None = None) -> None:
        entities.append(LocalEntity(
            f"{prefix}_{k}_{idx}", name, "inserter", x, y, 1, 1, direction, True, {
                "role": role, "item": item, "pickup_direction": pickup_direction,
                "drop_direction": direction, "pickup_distance": dist, "drop_distance": dist}))
        arm_counts[(role, item)] += 1

    def add_belt(eid: str, x: int, y: int, direction: int, item: str,
                 role: str = "") -> None:
        entities.append(_lane_belt(eid, belt, x, y, direction, item, role))

    def add_splitter(eid: str, x: int, y: int, item: str) -> None:
        entities.append(LocalEntity(
            eid, "splitter", "splitter", x, y, 1, 2, DIR_E, False,
            {"belt": belt, "item": item, "lane": True}))

    def horizontal_bus(item: str, role: str, y: int, xs: list[int], *,
                       exposed_at: str) -> tuple[int, int, int]:
        lo, hi = min(xs), max(xs)
        exposed_x = lo if exposed_at == "left" else hi
        for x in range(lo, hi + 1):
            if x == exposed_x:
                r = "input_stub" if role == "input" else "output_stub"
            else:
                r = "input_port" if role == "input" else "output_port"
            add_belt(f"bus_{item}_{role}_{x}_{y}", x, y, DIR_E, item, role=r)
        return exposed_x, y, DIR_E

    # --- north long-handed lane (single item) ---
    top_item = lane_item["top"]
    top_n = lane_n["top"]
    top_offsets = _slot_offsets(top_n, W) if top_item else []
    top_ports: list[tuple[int, int]] = []
    if top_item is not None:
        top_role = _edge_item_role(top_item, item_inputs, item_outputs)
        for k in range(count):
            mx = 3 + k * (W + 2)
            for idx, off in enumerate(top_offsets):
                x = mx + off
                if top_role == "input":
                    add_arm("top_in", k, idx, lh_inserter, x, my - 1, DIR_S,
                            "input", top_item, DIR_N, 2)
                else:
                    add_arm("top_out", k, idx, lh_inserter, x, my - 1, DIR_N,
                            "output", top_item, DIR_S, 2)
                top_ports.append((x, top_row))
        xs = [x for x, _ in top_ports]
        if top_role == "input":
            xs.append(0)
            ex_x, ex_y, ex_d = horizontal_bus(top_item, top_role, top_row, xs,
                                              exposed_at="left")
            exposed[("input", top_item)] = (ex_x, ex_y, ex_d, "W")
        else:
            ex_x, ex_y, ex_d = horizontal_bus(top_item, top_role, top_row, xs,
                                              exposed_at="right")
            exposed[("output", top_item)] = (ex_x, ex_y, ex_d, "E")

    # --- east columns + internal cable trunk ---
    e_offsets = _slot_offsets(e_count, H)
    last_port_row = my + max(e_offsets)
    for k, _port_col in enumerate(port_cols):
        mx = 3 + k * (W + 2)
        for idx, off in enumerate(e_offsets):
            x_ins = mx + W
            y_ins = my + off
            add_arm("e_in", k, idx, inserter, x_ins, y_ins, DIR_W,
                    "input", e_item, DIR_E, 1)
    # trunk row from x=0 to last port column
    last_col = port_cols[-1]
    far_item_pre = lane_item["far"]
    far_role_pre = ("" if far_item_pre is None
                    else _edge_item_role(far_item_pre, item_inputs, item_outputs))
    connect_far = (has_far and far_item_pre == e_item and far_role_pre == "input"
                   and plan["residual"].get(e_item, 0.0) > 1e-9)
    splitter_cols = {port_cols[k] - 1: k for k in range(count - 1)}
    if connect_far:
        add_splitter("split_far", 1, trunk_row, e_item)
        add_belt("far_drop", 2, branch_row, DIR_S, e_item, role="input_port")
        for y in range(branch_row + 1, far_row):
            add_belt(f"far_drop_{y}", 2, y, DIR_S, e_item, role="input_port")
    for x in range(0, last_col + 1):
        if x in splitter_cols:
            add_splitter(f"split_{splitter_cols[x]}", x, trunk_row, e_item)
            continue
        if connect_far and x == 1:
            continue
        direction = DIR_S if x == last_col else DIR_E
        role = "input_stub" if x == 0 else "input_port"
        add_belt(f"trunk_{x}_{trunk_row}", x, trunk_row, direction, e_item, role=role)
    for k, port_col in enumerate(port_cols):
        add_belt(f"branch_{k}", port_col, branch_row, DIR_S, e_item, role="input_port")
        max_row = last_port_row
        for y in range(my, max_row + 1):
            add_belt(f"col_{k}_{y}", port_col, y, DIR_S, e_item, role="input_port")
    # south far lane (may be the continuation of the east input network)
    far_item = lane_item["far"]
    far_n = lane_n["far"]
    far_offsets = _slot_offsets(far_n, W) if far_item else []
    if far_item is not None:
        far_role = _edge_item_role(far_item, item_inputs, item_outputs)
        far_ports = []
        for k in range(count):
            mx = 3 + k * (W + 2)
            for idx, off in enumerate(far_offsets):
                x = mx + off
                if far_role == "input":
                    add_arm("far_in", k, idx, lh_inserter, x, s_ins_row, DIR_N,
                            "input", far_item, DIR_S, 2)
                else:
                    add_arm("far_out", k, idx, lh_inserter, x, s_ins_row, DIR_S,
                            "output", far_item, DIR_N, 2)
                far_ports.append((x, far_row))
        xs_far = [x for x, _ in far_ports]
        if connect_far and far_item == e_item and far_role == "input":
            hi_far = max(xs_far)
            for x in range(2, hi_far + 1):
                add_belt(f"far_lane_{x}_{far_row}", x, far_row, DIR_E, e_item,
                         role="input_port")
        elif far_role == "input":
            xs_far.append(0)
            ex_x, ex_y, ex_d = horizontal_bus(far_item, far_role, far_row, xs_far,
                                              exposed_at="left")
            exposed[("input", far_item)] = (ex_x, ex_y, ex_d, "W")
        else:
            ex_x, ex_y, ex_d = horizontal_bus(far_item, far_role, far_row, xs_far,
                                              exposed_at="right")
            exposed[("output", far_item)] = (ex_x, ex_y, ex_d, "E")

    # --- south near fast lane ---
    near_item = lane_item["near"]
    near_n = lane_n["near"]
    near_offsets = _slot_offsets(near_n, W) if near_item else []
    if near_item is not None:
        near_role = _edge_item_role(near_item, item_inputs, item_outputs)
        near_ports = []
        for k in range(count):
            mx = 3 + k * (W + 2)
            for idx, off in enumerate(near_offsets):
                x = mx + off
                if near_role == "input":
                    add_arm("near_in", k, idx, inserter, x, s_ins_row, DIR_N,
                            "input", near_item, DIR_S, 1)
                else:
                    add_arm("near_out", k, idx, inserter, x, s_ins_row, DIR_S,
                            "output", near_item, DIR_N, 1)
                near_ports.append((x, near_row))
        xs_near = [x for x, _ in near_ports]
        if near_role == "input":
            xs_near.append(0)
            ex_x, ex_y, ex_d = horizontal_bus(near_item, near_role, near_row, xs_near,
                                              exposed_at="left")
            exposed[("input", near_item)] = (ex_x, ex_y, ex_d, "W")
        else:
            ex_x, ex_y, ex_d = horizontal_bus(near_item, near_role, near_row, xs_near,
                                              exposed_at="right")
            exposed[("output", near_item)] = (ex_x, ex_y, ex_d, "E")

    # ensure the east input always has an exposed aggregate port
    if ("input", e_item) not in exposed:
        exposed[("input", e_item)] = (0, trunk_row, DIR_E, "W")
    # remove duplicated east arm accounting from add_arm already done; ensure
    # every role/item pair (including fully served east item) has a port.
    for (role, item), (px, py, pd, side) in sorted(exposed.items()):
        arms_total = arm_counts[(role, item)]
        if arms_total <= 0:
            continue
        ports.append(LocalPort(
            f"{role[:2]}_{item}_agg", side, px, py, pd, "item", item, role, -1,
            arms=arms_total))
    tpl = BlockTemplate(key, width, height, entities, ports, (0, my), W, H)
    _TEMPLATE_CACHE[key] = tpl
    return tpl


def _ns_lane_plan(parallel_items: list[str], flows: dict[str, float],
                  rate_fast: float, rate_lh: float, W: int, H: int) -> dict | None:
    """Plan arms on one N/S edge: one fast near lane plus one LH far lane."""
    counts = Counter(parallel_items)
    if not counts:
        return {"near": None, "far": None}
    if sum(counts.values()) > W:
        return None
    items = sorted(counts)
    if len(items) == 1:
        item = items[0]
        n_arms = counts[item]
        if n_arms * rate_fast + 1e-9 < flows.get(item, 0.0):
            return None
        return {"near": (item, n_arms), "far": None}
    if len(items) == 2:
        if H < 2:
            return None
        for far_item in items:
            near_item = items[1] if far_item == items[0] else items[0]
            n_far, n_near = counts[far_item], counts[near_item]
            if n_far * rate_lh + 1e-9 < flows.get(far_item, 0.0):
                continue
            if n_near * rate_fast + 1e-9 < flows.get(near_item, 0.0):
                continue
            return {"near": (near_item, n_near), "far": (far_item, n_far)}
    return None


def make_compact_bus_row_template(machine, recipe: Recipe, item_inputs: list[str],
                                  item_outputs: list[str], parallel_in: list[str],
                                  parallel_out: list[str], inserter: str,
                                  lh_inserter: str, rate_fast: float, rate_lh: float,
                                  flows_in: dict[str, float], flows_out: dict[str, float],
                                  count: int, belt: str = "transport-belt",
                                  flipped: bool = False) -> BlockTemplate | None:
    """Compact N/S row with internal horizontal bus rows and aggregate stubs.

    Normal orientation: inputs on north lanes (near fast, far long-handed),
    outputs on south lanes.  ``flipped`` swaps the sides so an upstream block
    can drop its output straight onto the same northern row as the consumer's
    input.  Every item/role shares one continuous internal bus and exposes a
    single west/east stub, so the global router only draws short links.
    """
    if not item_inputs or not item_outputs:
        return None
    W, H = machine.width, machine.height
    in_plan = _ns_lane_plan(parallel_in, flows_in, rate_fast, rate_lh, W, H)
    out_plan = _ns_lane_plan(parallel_out, flows_out, rate_fast, rate_lh, W, H)
    if in_plan is None or out_plan is None:
        return None
    role_ver = "flip" if flipped else "norm"
    key = "parallel|rowbus|" + "|".join([
        machine.name, ",".join(sorted(item_inputs)), ",".join(sorted(item_outputs)),
        ",".join(sorted(parallel_in)), ",".join(sorted(parallel_out)),
        inserter, lh_inserter, belt, repr(rate_fast), repr(rate_lh),
        flow_key(flows_in), flow_key(flows_out), str(count), role_ver,
    ])
    if key in _TEMPLATE_CACHE:
        return _TEMPLATE_CACHE[key]
    n_plan = out_plan if flipped else in_plan
    s_plan = in_plan if flipped else out_plan
    n_role = "output" if flipped else "input"
    s_role = "input" if flipped else "output"
    max_lanes_n = 2 if n_plan["far"] is not None else 1
    max_lanes_s = 2 if s_plan["far"] is not None else 1
    my = 1 + max_lanes_n
    width = count * W
    height = my + H + max_lanes_s + 1
    n_ins_row = my - 1
    s_ins_row = my + H
    near_n_row = my - 2
    far_n_row = my - 3
    near_s_row = my + H + 1
    far_s_row = my + H + 2
    entities: list[LocalEntity] = []
    ports: list[LocalPort] = []
    arm_counts: Counter[tuple[str, str]] = Counter()
    exposed: dict[tuple[str, str], tuple[int, int, int, str]] = {}
    for k in range(count):
        mx = k * W
        entities.append(LocalEntity(f"machine_{k}", machine.name, "machine", mx, my, W, H, 0,
                                    True, {"recipe": recipe.name}))

    def add_arm(prefix: str, k: int, idx: int, name: str, x: int, y: int, direction: int,
                role: str, item: str, pickup_direction: int, dist: int) -> None:
        entities.append(LocalEntity(
            f"{prefix}_{k}_{idx}", name, "inserter", x, y, 1, 1, direction, True, {
                "role": role, "item": item, "pickup_direction": pickup_direction,
                "drop_direction": direction, "pickup_distance": dist, "drop_distance": dist}))
        arm_counts[(role, item)] += 1

    def add_belt(eid: str, x: int, y: int, direction: int, item: str, role: str) -> None:
        entities.append(_lane_belt(eid, belt, x, y, direction, item, role))

    def build_side(side: str, plan: dict, role: str) -> None:
        near = plan["near"]
        far = plan["far"]
        near_off = _slot_offsets(near[1], W) if near else []
        far_off = _slot_offsets(far[1], W, set(near_off)) if far else []
        port_xs: dict[str, list[int]] = {}
        ins_y = n_ins_row if side == "N" else s_ins_row
        direction, pickup, _drop = _edge_arm_dirs(side, role)
        for lane_i, entry in enumerate((near, far)):
            if entry is None:
                continue
            item, n_arms = entry
            offsets = near_off if lane_i == 0 else far_off
            dist = 1 if lane_i == 0 else 2
            prefix = ("n" if side == "N" else "s") + ("in" if role == "input" else "out")
            for k in range(count):
                mx = k * W
                for idx, off in enumerate(offsets):
                    x = mx + off
                    add_arm(prefix, k, idx, inserter if lane_i == 0 else lh_inserter,
                            x, ins_y, direction, role, item, pickup, dist)
                    port_xs.setdefault(item, []).append(x)
            row = (near_n_row if lane_i == 0 else far_n_row) if side == "N" else (
                near_s_row if lane_i == 0 else far_s_row)
            xs = port_xs[item]
            if role == "input":
                hi = max(xs)
                for x in range(0, hi + 1):
                    add_belt(f"b_{item}_{role}_{x}_{row}", x, row, DIR_E, item,
                             "input_stub" if x == 0 else "input_port")
                exposed[("input", item)] = (0, row, DIR_E, "W")
            else:
                lo = min(xs)
                hi = width - 1
                for x in range(lo, hi + 1):
                    add_belt(f"b_{item}_{role}_{x}_{row}", x, row, DIR_E, item,
                             "output_stub" if x == hi else "output_port")
                exposed[("output", item)] = (hi, row, DIR_E, "E")

    build_side("N", n_plan, n_role)
    build_side("S", s_plan, s_role)

    for (role, item), (px, py, pd, side) in sorted(exposed.items()):
        arms_total = arm_counts[(role, item)]
        if arms_total <= 0:
            continue
        ports.append(LocalPort(
            f"{role[:2]}_{item}_agg", side, px, py, pd, "item", item, role, -1,
            arms=arms_total))
    tpl = BlockTemplate(key, width, height, entities, ports, (0, my), W, H)
    _TEMPLATE_CACHE[key] = tpl
    return tpl


def make_compact_sides_template(machine, recipe: Recipe, item_inputs: list[str],
                                item_outputs: list[str], parallel_in: list[str],
                                parallel_out: list[str], inserter: str,
                                rate_fast: float, flows_in: dict[str, float],
                                flows_out: dict[str, float], count: int,
                                belt: str = "transport-belt") -> BlockTemplate | None:
    """Compact single-machine block using straight buses on assigned sides.

    Each item/role gets its own side (N/S/E/W) with fast inserters along the
    lantern bus.  Sides are chosen by enumerating the small permutation space:
    minimum block area first, then prefer horizontal N/S stubs over vertical
    east/west ones so terminals and chained rows line up on rows.
    """
    if count != 1 or not item_inputs or not item_outputs:
        return None
    W, H = machine.width, machine.height
    entries: list[tuple[str, str, int, float]] = []
    for item, n in Counter(parallel_in).items():
        entries.append(("input", item, n, flows_in.get(item, 0.0)))
    for item, n in Counter(parallel_out).items():
        entries.append(("output", item, n, flows_out.get(item, 0.0)))
    if not entries or len(entries) > 4:
        return None
    for _role, _item, n, flow in entries:
        if n * rate_fast + 1e-9 < flow:
            return None
    sides = ("N", "S", "E", "W")
    side_rank = {"N": 0, "S": 1, "E": 2, "W": 3}
    best = None
    for perm in itertools.permutations(sides, len(entries)):
        ok = True
        for (_role, _item, n, _flow), side in zip(entries, perm, strict=True):
            span = W if side in ("N", "S") else H
            if n > span:
                ok = False
                break
        if not ok:
            continue
        use = set(perm)
        x_m = 2 if "W" in use else 0
        width = x_m + W + (2 if "E" in use else 0)
        y_m = 2 if "N" in use else 0
        height = y_m + H + (2 if "S" in use else 0)
        out_pref = {"E": 0, "N": 1, "S": 2, "W": 3}
        out_rank = min((out_pref[side] for (role, *_rest), side
                        in zip(entries, perm, strict=True) if role == "output"), default=0)
        in_east = sum(1 for (role, *_rest), side in zip(entries, perm, strict=True)
                      if role == "input" and side == "E")
        tie = tuple(side_rank[s] for s in perm)
        score = (width * height, out_rank, in_east, width, height, tie)
        if best is None or score < best[0]:
            best = (score, perm, x_m, width, y_m, height)
    if best is None:
        return None
    _score, perm, x_m, width, y_m, height = best
    assignment = {f"{role}:{item}": side for (role, item, _n, _f), side in zip(entries, perm, strict=True)}
    key = "parallel|sides|" + "|".join([
        machine.name, ",".join(sorted(item_inputs)), ",".join(sorted(item_outputs)),
        ",".join(sorted(parallel_in)), ",".join(sorted(parallel_out)),
        inserter, belt, repr(rate_fast), flow_key(flows_in), flow_key(flows_out),
        str(count), ",".join(f"{role}:{item}={assignment[f'{role}:{item}']}"
                             for role, item, _n, _f in entries),
    ])
    if key in _TEMPLATE_CACHE:
        return _TEMPLATE_CACHE[key]
    entities: list[LocalEntity] = [LocalEntity(
        "machine_0", machine.name, "machine", x_m, y_m, W, H, 0, True, {"recipe": recipe.name})]
    ports: list[LocalPort] = []
    exposed: dict[tuple[str, str], tuple[int, int, int, str]] = {}

    def add_belt(eid: str, x: int, y: int, direction: int, item: str, role: str) -> None:
        entities.append(_lane_belt(eid, belt, x, y, direction, item, role))

    def add_arm(eid: str, x: int, y: int, direction: int, role: str, item: str,
                pickup: int) -> None:
        entities.append(LocalEntity(
            eid, inserter, "inserter", x, y, 1, 1, direction, True, {
                "role": role, "item": item, "pickup_direction": pickup,
                "drop_direction": direction, "pickup_distance": 1, "drop_distance": 1}))

    for role, item, n_arms, _flow in entries:
        side = assignment[f"{role}:{item}"]
        if side in ("N", "S"):
            offsets = _slot_offsets(n_arms, W)
            ins_y = y_m - 1 if side == "N" else y_m + H
            row = y_m - 2 if side == "N" else y_m + H + 1
            direction, pickup, _drop = _edge_arm_dirs(side, role)
            xs = [x_m + off for off in offsets]
            for i, x in enumerate(xs):
                add_arm(f"s_{item}_{role}_{i}", x, ins_y, direction, role, item, pickup)
            if role == "input":
                hi = max(xs)
                for x in range(0, hi + 1):
                    add_belt(f"sb_{item}_{role}_{x}_{row}", x, row, DIR_E, item,
                             "input_stub" if x == 0 else "input_port")
                exposed[("input", item)] = (0, row, DIR_E, "W")
            else:
                lo = min(xs)
                for x in range(lo, width):
                    add_belt(f"sb_{item}_{role}_{x}_{row}", x, row, DIR_E, item,
                             "output_stub" if x == width - 1 else "output_port")
                exposed[("output", item)] = (width - 1, row, DIR_E, "E")
        else:
            offsets = _slot_offsets(n_arms, H)
            port_x = 0 if side == "W" else width - 1
            ins_x = 1 if side == "W" else width - 2
            ys = [y_m + off for off in offsets]
            for i, y in enumerate(ys):
                if role == "input":
                    direction = DIR_E if side == "W" else DIR_W
                    pickup = DIR_W if side == "W" else DIR_E
                else:
                    direction = DIR_W if side == "W" else DIR_E
                    pickup = DIR_E if side == "W" else DIR_W
                add_arm(f"s_{item}_{role}_{i}", ins_x, y, direction, role, item, pickup)
            lo_arm = min(ys)
            hi_arm = max(ys)
            # Vertical lanes expose horizontally at the top arm row: inputs
            # enter from the outside edge and flow down; outputs flow up and
            # leave outward, so left terminals and right consumers align on rows.
            stub_role = "input_stub" if role == "input" else "output_stub"
            port_role = "input_port" if role == "input" else "output_port"
            if role == "input":
                flow_dir = DIR_S
                expose_dir = DIR_E if side == "W" else DIR_W
                for y in range(lo_arm, hi_arm + 1):
                    add_belt(f"sb_{item}_{role}_{port_x}_{y}", port_x, y, flow_dir, item,
                             stub_role if y == lo_arm else port_role)
            else:
                expose_dir = DIR_W if side == "W" else DIR_E
                for y in range(lo_arm, hi_arm + 1):
                    if y == lo_arm:
                        direction = expose_dir
                    else:
                        direction = DIR_N
                    add_belt(f"sb_{item}_{role}_{port_x}_{y}", port_x, y, direction, item,
                             stub_role if y == lo_arm else port_role)
            exposed[(role, item)] = (port_x, lo_arm, expose_dir, side)
    for (role, item), (px, py, pd, side) in sorted(exposed.items()):
        n_arms = (Counter(parallel_in) if role == "input" else Counter(parallel_out))[item]
        ports.append(LocalPort(
            f"{role[:2]}_{item}_agg", side, px, py, pd, "item", item, role, -1,
            arms=n_arms))
    tpl = BlockTemplate(key, width, height, entities, ports, (x_m, y_m), W, H)
    _TEMPLATE_CACHE[key] = tpl
    return tpl


def _parallel_row_template(machine, recipe: Recipe, inputs: list[str], outputs: list[str],
                           belt: str, inserter: str, count: int, compact: bool) -> BlockTemplate:
    """One feed and one drain service a row of single-input, single-output machines."""
    base = make_row_template(machine, recipe, inputs, outputs, belt, inserter, count)
    if compact:
        return replace(base, key="parallel|" + base.key, width=base.width + 2, height=base.height - 2,
                       machine_xy=(1, 1),
                       entities=[replace(e, x=e.x + 1, y=e.y - 1) for e in base.entities if e.kind != "belt"],
                       ports=[replace(p, x=p.x + 1, y=p.y - 1) for p in base.ports])
    entities = [replace(e, extra=dict(e.extra)) for e in base.entities]
    stubs = {(e.x, e.y): e for e in entities if e.kind == "belt"}
    ports = []
    for role in ("input", "output"):
        row = sorted((p for p in base.ports if p.role == role), key=lambda p: p.x)
        first, last = row[0], row[-1]
        anchor = first if role == "input" else last
        ports.append(replace(anchor, arms=len(row)))
        for x in range(first.x, last.x + 1):
            tile = x, first.y
            segment = stubs.get(tile)
            if segment is None:
                segment = LocalEntity(f"run_{x}_{first.y}", belt, "belt", x, first.y,
                                      electric=False, extra={"item": first.item})
                entities.append(segment)
            segment.extra["lane"] = True
            if x < last.x:
                segment.direction = DIR_E
    return replace(base, key="parallel|" + base.key, entities=entities, ports=ports)


def build_blocks(plan: Plan, reg: Registry, cfg: Config) -> list[BlockInstance]:
    """Group identical-recipe machines into compact rows (up to ``max_block_machines``).

    Machines of one recipe are placed adjacently inside a block; the block spans
    one row and exposes per-machine ports on its outer edges.  Fluid recipes
    keep the single-machine template because their pipe ports need the machine
    perimeter (documented fallback).
    """
    belt = cfg.tiers.belt_max or "transport-belt"
    bonus = cfg.tiers.inserter_capacity_bonus
    bulk_bonus = cfg.tiers.bulk_inserter_capacity_bonus
    try:
        if is_multitype(cfg):
            validate_inserter_config(cfg, reg)
            inserter = max_near_inserter(cfg, reg)
            rate = max_near_rate(cfg, reg)
            lh_inserter_opt: str | None = max_far_inserter(cfg, reg)
            lh_rate_opt = max_far_rate(cfg, reg)
        else:
            inserter = cfg.tiers.inserter_max or "inserter"
            rate = inserter_rate(reg, inserter, bonus, bulk_bonus)
            lh_inserter_opt = (
                LONG_HANDED_INSERTER
                if LONG_HANDED_INSERTER in reg.inserters else None)
            lh_rate_opt = (
                inserter_rate(reg, lh_inserter_opt, bonus, bulk_bonus)
                if lh_inserter_opt is not None else 0.0)
    except InserterSelectionError as exc:
        raise BlockError(str(exc)) from exc
    pipe = cfg.tiers.pipe_max or "pipe"
    blocks: list[BlockInstance] = []
    compact_eligible, _compact_reason = compact_plan_eligible(plan, reg, cfg, rate)
    has_fluids = any(
        any(i.type == "fluid" or i.name in reg.fluids for i in reg.recipes[n.recipe].ingredients)
        or any(r.type == "fluid" or r.name in reg.fluids for r in reg.recipes[n.recipe].results)
        for n in plan.nodes)
    compact_plan: CompactPlan | None = None
    if compact_eligible:
        if len(plan.nodes) == 1 or has_fluids:
            # Single-node plans use the compact solver when their arm counts fit;
            # high-throughput rows (e.g. 10 EC/s) still need legacy splitter rows.
            # Fluid DAGs fall back to the legacy templates when the compact
            # grid cannot express their geometry.
            try:
                compact_plan = plan_compact_chain(plan, reg, cfg, rate)
            except UnsupportedCompactPlanError:
                compact_plan = None
        else:
            compact_plan = plan_compact_chain(plan, reg, cfg, rate)

    for node in plan.nodes:
        recipe = reg.recipes[node.recipe]
        choice = select_machine(recipe, cfg, reg)
        if choice is None:
            raise BlockError(f"no machine for {node.recipe}")
        item_in, item_out, fluid_in, fluid_out = recipe_items(recipe, reg)
        machine = reg.machines[node.machine]
        if compact_plan and node.node_id in compact_plan.nodes:
            per = compact_plan.per[node.node_id]
        else:
            per = effective_per(plan, node, recipe, allow_intermediate=False)
        inputs = {i.name: round(i.amount * per, 9) for i in recipe.ingredients}
        outputs = {r.name: round(r.amount * per, 9) for r in recipe.results}
        if (item_in or item_out) and (
                rate <= 0 or (not is_multitype(cfg)
                              and inserter in cfg.tiers.inserter_deny)):
            raise BlockError(f"{node.recipe}: no permitted inserter with a positive capacity ({inserter})")
        parallel_in = _parallel_items(item_in, inputs, rate)
        parallel_out = _parallel_items(item_out, outputs, rate)
        max_count = min(cfg.place.max_block_machines,
                        cfg.place.recipe_row_limits.get(node.recipe, cfg.place.max_block_machines))
        if compact_plan and node.node_id in compact_plan.nodes:
            info = compact_plan.nodes[node.node_id]
            if compact_plan.kind == "chain":
                if info["kind"] == "producer":
                    tpl = make_lane_producer_template(
                        machine, recipe, info["shared"], info["unique"], info["output"],
                        inserter, info.get("output_dist", 1), info.get("output_off"),
                        shared_inserters=info.get("shared_inserters"),
                        unique_inserters=info.get("unique_inserters"),
                        output_inserter=info.get("output_inserter"))
                    blocks.append(_make_block(node, recipe, tpl, 0, 1, inputs, outputs))
                else:
                    tpl = make_lane_row_template(
                        machine, recipe, info["inputs"], info["output"], inserter, belt,
                        node.machines,
                        input_inserter=info.get("input_inserter"),
                        output_inserter=info.get("output_inserter"))
                    blocks.append(_make_block(node, recipe, tpl, 0, node.machines,
                                              inputs, outputs))
            elif compact_plan.kind == "line":
                if info["kind"] == "consumer":
                    tpl = make_lane_row_template(
                        machine, recipe, info["inputs"], info["output"], inserter, belt,
                        node.machines,
                        input_inserter=info.get("input_inserter"),
                        output_inserter=info.get("output_inserter"))
                else:
                    tpl = make_lane_line_template(
                        machine, recipe, node.machines, info["top_spec"],
                        info["bottom_spec"], inserter)
                blocks.append(_make_block(node, recipe, tpl, 0, node.machines,
                                          inputs, outputs))
            elif compact_plan.kind == "general":
                tpl = make_lane_line_template(
                    machine, recipe, node.machines, info["top_spec"],
                    info["bottom_spec"], inserter, prefix="lane|gen|")
                blocks.append(_make_block(node, recipe, tpl, 0, node.machines,
                                          inputs, outputs))
            elif compact_plan.kind == "grid":
                if info.get("kind") == "fluid_aux":
                    tpl = make_lane_line_template(
                        machine, recipe, node.machines, [], [],
                        inserter, prefix="lane|fluid|",
                        fluid_ports=info.get("fluid_ports"), pipe=pipe)
                else:
                    if "x" in info:
                        prefix = f"lane|grid{info['row']}_{info['y']}_{int(info['x'])}|"
                    else:
                        prefix = f"lane|grid{info['row']}_{info['y']}|"
                    tpl = make_lane_line_template(
                        machine, recipe, node.machines, info["top_spec"],
                        info["bottom_spec"], inserter, prefix=prefix,
                        fluid_ports=info.get("fluid_ports"), pipe=pipe,
                        west_spec=info.get("west_spec"),
                        east_spec=info.get("east_spec"),
                        side_pads=(tuple(info["side_pads"])
                                   if info.get("side_pads") is not None
                                   else None),
                        port_splits=info.get("port_splits"),
                        direct_items=info.get("direct_items"),
                        wrapped_items=info.get("wrapped_items"))
                blocks.append(_make_block(
                    node, recipe, tpl, 0, node.machines, inputs, outputs,
                    lanes=compact_plan.item_lanes))
            else:
                raise UnsupportedCompactPlanError(
                    f"unknown compact plan kind {compact_plan.kind!r}")
            continue
        if (item_in, item_out) != (parallel_in, parallel_out):
            if (len(item_in) == len(item_out) == 1 and not (fluid_in or fluid_out)
                    and max(len(parallel_in), len(parallel_out)) <= machine.width and node.machines > 1):
                for start in range(0, node.machines, max_count):
                    count = min(max_count, node.machines - start)
                    tpl = _parallel_row_template(machine, recipe, parallel_in, parallel_out, belt,
                                                 inserter, count, cfg.place.compact_ports)
                    blocks.append(_make_block(node, recipe, tpl, start, count, inputs, outputs))
                continue
            if (not (fluid_in or fluid_out) and node.machines > 1 and len(plan.nodes) == 1
                    and lh_inserter_opt is not None):
                lh_inserter = lh_inserter_opt
                lh_rate = lh_rate_opt
                for start in range(0, node.machines, max_count):
                    count = min(max_count, node.machines - start)
                    multi_tpl = make_parallel_multi_row_template(
                        machine, recipe, item_in, item_out, parallel_in, parallel_out,
                        inserter, lh_inserter, rate, lh_rate, inputs, outputs, count, belt)
                    if multi_tpl is None:
                        break
                    blocks.append(_make_block(node, recipe, multi_tpl, start, count, inputs, outputs))
                else:
                    continue
            tpl = _parallel_template(machine, recipe, parallel_in, parallel_out, fluid_in, fluid_out,
                                     belt, inserter, pipe)
            for k in range(node.machines):
                blocks.append(_make_block(node, recipe, tpl, k, 1, inputs, outputs))
            continue
        through_candidates = (cfg.place.through_outputs == "auto"
                              and not cfg.place.compact_ports)
        groupable = not (fluid_in or fluid_out) and len(item_in) + len(item_out) <= 2 * machine.width
        if groupable:
            for start in range(0, node.machines, max_count):
                count = min(max_count, node.machines - start)
                if cfg.place.compact_ports:
                    if is_multitype(cfg):
                        if lh_inserter_opt is None:
                            raise BlockError(
                                "tiers.inserter_types: no permitted reach-2 "
                                "(long-handed) inserter for compact far lane")
                        lh_compact = lh_inserter_opt
                    else:
                        lh_compact = LONG_HANDED_INSERTER
                    tpl = make_compact_row_template(
                        machine, recipe, item_in, item_out, belt, inserter,
                        lh_compact, count, cfg.place.split_input_sides)
                elif count > 1:
                    tpl = make_row_template(machine, recipe, item_in, item_out, belt, inserter, count,
                                            cfg.place.split_input_sides)
                else:
                    tpl = make_template(machine, recipe, item_in, item_out, fluid_in, fluid_out,
                                        belt, inserter, pipe)
                blocks.append(_make_block(node, recipe, tpl, start, count, inputs, outputs,
                                          through_candidates))
        else:
            tpl = make_template(machine, recipe, item_in, item_out, fluid_in, fluid_out,
                                belt, inserter, pipe)
            for k in range(node.machines):
                blocks.append(_make_block(node, recipe, tpl, k, 1, inputs, outputs,
                                          through_candidates))
    return blocks


def _make_block(node, recipe: Recipe, tpl: BlockTemplate, start: int, count: int,
                inputs: dict[str, float], outputs: dict[str, float],
                through_candidates: bool = False,
                lanes: dict[str, int] | None = None) -> BlockInstance:
    bid = f"blk:{node.recipe}:{start}"
    occurrences: dict[tuple[str, str], float] = {}
    for p in tpl.ports:
        weight = p.flow_weight if p.flow_weight else float(p.arms)
        key = (p.role, p.item)
        occurrences[key] = occurrences.get(key, 0.0) + weight
    ports = [
        Port(port_id=p.port_id, side=cast(Any, p.side), x=p.x, y=p.y, direction=p.direction,
             kind=cast(Any, p.kind), item=p.item, role=cast(Any, p.role),
             lane=((lanes.get(p.key_item, lanes.get(p.item, p.lane))
                    if p.key_item else lanes.get(p.item, p.lane))
                   if lanes is not None else p.lane),
             # A through-output candidate is an item output on the N/S edge of a
             # multi-machine row; the routing fold pass confirms it against the
             # real bus and clears the flag on fallback.
             through=(through_candidates and p.kind == "item" and p.role == "output"
                      and p.side in ("N", "S")),
             direct=p.direct,
             wrapped=p.wrapped,
             flow=round(count * (p.flow_weight if p.flow_weight else p.arms)
                        * (inputs if p.role == "input" else outputs).get(p.item, 0.0)
                        / occurrences[p.role, p.item], 9))
        for p in tpl.ports
    ]
    return BlockInstance(
        block_id=bid, recipe=node.recipe, machine=node.machine, template=tpl.key,
        x=0, y=0, width=tpl.width, height=tpl.height, machines=count,
        rate=round(node.rate / node.machines if node.machines else 0.0, 9),
        ports=ports, inputs=inputs, outputs=outputs, direction=0,
    )


def template_for(block: BlockInstance, reg: Registry, cfg: Config) -> BlockTemplate:
    """Reconstruct the template (deterministic) for a block.

    The choice mirrors ``build_blocks`` exactly by reading the stored template
    key.  Fluid recipes and other non-groupable blocks keep the single-machine
    template even when compact ports are enabled; re-deriving from
    ``cfg.place.compact_ports`` alone would regenerate a compact row for a fluid
    block and misalign every inserter against the stored ports.
    """
    recipe = reg.recipes[block.recipe]
    machine = reg.machines[block.machine]
    item_in, item_out, fluid_in, fluid_out = recipe_items(recipe, reg)
    belt = cfg.tiers.belt_max or "transport-belt"
    try:
        if is_multitype(cfg):
            validate_inserter_config(cfg, reg)
            inserter = max_near_inserter(cfg, reg)
        else:
            inserter = cfg.tiers.inserter_max or "inserter"
    except InserterSelectionError as exc:
        raise BlockError(str(exc)) from exc
    pipe = cfg.tiers.pipe_max or "pipe"
    if block.template.startswith("lane|"):
        parts = str(block.template).split("|")
        if parts[1] == "producer":
            shared_ins = unique_ins = output_ins = None
            if len(parts) > 13 and parts[10] == "I":
                shared_ins = parts[11].split(",") if parts[11] else []
                unique_ins = parts[12].split(",") if parts[12] else []
                output_ins = parts[13] or None
            return make_lane_producer_template(
                machine, recipe, parts[4].split(","),
                parts[5].split(",") if parts[5] else [],
                parts[6], parts[7], int(parts[8]) if len(parts) > 8 else 1,
                int(parts[9]) if len(parts) > 9 else None,
                shared_inserters=shared_ins, unique_inserters=unique_ins,
                output_inserter=output_ins)
        if parts[1] == "row":
            input_ins = output_ins = None
            if len(parts) > 11 and parts[9] == "I":
                input_ins = parts[10] or None
                output_ins = parts[11] or None
            return make_lane_row_template(
                machine, recipe, parts[4].split(","), parts[5], parts[6], parts[7],
                int(parts[8]), input_inserter=input_ins,
                output_inserter=output_ins)
        if parts[1] == "line":
            return make_lane_line_template(
                machine, recipe, int(parts[4]), _parse_lane_spec(parts[5]),
                _parse_lane_spec(parts[6]), parts[7])
        LaneSpec = tuple[int | tuple[int, ...], str, str, int]

        def _lane_extra() -> tuple[
            list[tuple[str, str, str, int]],
            list[LaneSpec],
            list[LaneSpec],
            tuple[int, int] | None,
            dict[str, int],
            list[str],
            list[str],
        ]:
            fluids: list[tuple[str, str, str, int]] = []
            west: list[LaneSpec] = []
            east: list[LaneSpec] = []
            pads: tuple[int, int] | None = None
            splits: dict[str, int] = {}
            direct: list[str] = []
            wrapped: list[str] = []
            idx = 8
            while idx < len(parts):
                tag = parts[idx]
                if tag == "F" and idx + 1 < len(parts):
                    for token in parts[idx + 1].split(","):
                        if not token:
                            continue
                        side, role, fluid, off_s = token.split(":")
                        fluids.append((side, role, fluid, int(off_s)))
                    idx += 2
                elif tag == "S" and idx + 3 < len(parts):
                    lp, rp = (int(x) for x in parts[idx + 1].split(","))
                    pads = (lp, rp)
                    west = _parse_lane_spec(parts[idx + 2])
                    east = _parse_lane_spec(parts[idx + 3])
                    idx += 4
                elif tag == "P" and idx + 1 < len(parts):
                    for token in parts[idx + 1].split(","):
                        if not token:
                            continue
                        item, count_s = token.rsplit(":", 1)
                        splits[item] = int(count_s)
                    idx += 2
                elif tag == "C" and idx + 1 < len(parts):
                    direct = [tok for tok in parts[idx + 1].split(",") if tok]
                    idx += 2
                elif tag == "W" and idx + 1 < len(parts):
                    wrapped = [tok for tok in parts[idx + 1].split(",") if tok]
                    idx += 2
                else:
                    break
            return fluids, west, east, pads, splits, direct, wrapped
        _fl, _west, _east, _pads, _splits, _direct, _wrapped = _lane_extra()
        if parts[1] == "gen":
            return make_lane_line_template(
                machine, recipe, int(parts[4]), _parse_lane_spec(parts[5]),
                _parse_lane_spec(parts[6]), parts[7], prefix="lane|gen|",
                fluid_ports=_fl, pipe=pipe, west_spec=_west, east_spec=_east,
                side_pads=_pads, port_splits=_splits, direct_items=_direct,
                wrapped_items=_wrapped)
        if parts[1] == "fluid":
            return make_lane_line_template(
                machine, recipe, int(parts[4]), _parse_lane_spec(parts[5]),
                _parse_lane_spec(parts[6]), parts[7], prefix="lane|fluid|",
                fluid_ports=_fl, pipe=pipe, west_spec=_west, east_spec=_east,
                side_pads=_pads, port_splits=_splits, direct_items=_direct,
                wrapped_items=_wrapped)
        if parts[1].startswith("grid"):
            return make_lane_line_template(
                machine, recipe, int(parts[4]), _parse_lane_spec(parts[5]),
                _parse_lane_spec(parts[6]), parts[7], prefix=f"lane|{parts[1]}|",
                fluid_ports=_fl, pipe=pipe, west_spec=_west, east_spec=_east,
                side_pads=_pads, port_splits=_splits, direct_items=_direct,
                wrapped_items=_wrapped)
    if block.template.startswith("parallel|"):
        bonus = cfg.tiers.inserter_capacity_bonus
        bulk_bonus = cfg.tiers.bulk_inserter_capacity_bonus
        rate = inserter_rate(reg, inserter, bonus, bulk_bonus)
        inputs = _parallel_items(item_in, block.inputs, rate)
        outputs = _parallel_items(item_out, block.outputs, rate)
        if is_multitype(cfg):
            lh_inserter_opt = max_far_inserter(cfg, reg)
            lh_rate_opt = max_far_rate(cfg, reg)
        else:
            lh_inserter_opt = LONG_HANDED_INSERTER
            lh_rate_opt = inserter_rate(
                reg, LONG_HANDED_INSERTER, bonus, bulk_bonus)
        if block.template.startswith("parallel|rowbus|"):
            if is_multitype(cfg) and lh_inserter_opt is None:
                raise BlockError(
                    "tiers.inserter_types: no permitted reach-2 "
                    "(long-handed) inserter for compact rowbus template")
            lh_inserter = lh_inserter_opt or LONG_HANDED_INSERTER
            flipped = block.template.rsplit("|", 1)[-1] == "flip"
            tpl = make_compact_bus_row_template(
                machine, recipe, item_in, item_out, inputs, outputs, inserter,
                lh_inserter, rate, lh_rate_opt,
                block.inputs, block.outputs, block.machines, belt, flipped=flipped)
            if tpl is not None:
                return tpl
        if block.template.startswith("parallel|sides|"):
            tpl = make_compact_sides_template(
                machine, recipe, item_in, item_out, inputs, outputs, inserter,
                rate, block.inputs, block.outputs, block.machines, belt)
            if tpl is not None:
                return tpl
        if block.template.startswith("parallel|row|"):
            return _parallel_row_template(machine, recipe, inputs, outputs, belt, inserter,
                                          block.machines, cfg.place.compact_ports)
        if block.template.startswith("parallel|multi|"):
            if is_multitype(cfg) and lh_inserter_opt is None:
                raise BlockError(
                    "tiers.inserter_types: no permitted reach-2 "
                    "(long-handed) inserter for parallel multi-row template")
            lh_inserter = lh_inserter_opt or LONG_HANDED_INSERTER
            tpl = make_parallel_multi_row_template(
                machine, recipe, item_in, item_out, inputs, outputs, inserter,
                lh_inserter, rate, lh_rate_opt,
                block.inputs, block.outputs, block.machines, belt)
            if tpl is not None:
                return tpl
        return _parallel_template(machine, recipe, inputs, outputs, fluid_in, fluid_out,
                                  belt, inserter, pipe)
    if block.template.startswith("compact|"):
        if is_multitype(cfg):
            lh_compact_opt = max_far_inserter(cfg, reg)
            if lh_compact_opt is None:
                raise BlockError(
                    "tiers.inserter_types: no permitted reach-2 "
                    "(long-handed) inserter for compact template")
            lh_compact = lh_compact_opt
        else:
            lh_compact = LONG_HANDED_INSERTER
        return make_compact_row_template(
            machine, recipe, item_in, item_out, belt, inserter,
            lh_compact, block.machines, cfg.place.split_input_sides)
    if block.template.startswith("row|"):
        return make_row_template(machine, recipe, item_in, item_out,
                                 belt, inserter, block.machines,
                                 cfg.place.split_input_sides)
    return make_template(machine, recipe, item_in, item_out, fluid_in, fluid_out,
                         belt, inserter, pipe)


def instantiate(blocks: list[BlockInstance], reg: Registry, cfg: Config) -> tuple[list[Entity], list[BlockInstance]]:
    """Shift local entities/ports by block placement; returns entities and blocks with absolute ports."""
    entities: list[Entity] = []
    out_blocks: list[BlockInstance] = []
    for block in blocks:
        tpl = template_for(block, reg, cfg)
        bx, by = block.x, block.y
        recipe = reg.recipes.get(block.recipe)
        products = [r.name for r in (recipe.results if recipe else [])]
        product = None
        if recipe and recipe.results:
            product = max(recipe.results, key=lambda r: (r.amount, r.name)).name
        for le in tpl.entities:
            eid = f"{block.block_id}:{le.key}"
            entities.append(
                Entity(
                    entity_id=eid, name=le.name, kind=cast(Any, le.kind),
                    x=bx + le.x, y=by + le.y, width=le.width, height=le.height,
                    direction=le.direction,
                    layer={"machine": "machines", "inserter": "inserters", "belt": "belts",
                           "splitter": "belts", "pipe": "pipes", "pole": "poles"}.get(le.kind, "other"),
                    recipe=block.recipe if le.kind == "machine" else None,
                    product=product if le.kind == "machine" else None,
                    products=products if le.kind == "machine" else [],
                    item=le.extra.get("item"), fluid=le.extra.get("fluid"),
                    items=list(le.extra.get("items") or []),
                    lanes=list(le.extra.get("lanes") or []),
                    net_id=(f"net:{le.extra['item']}" if le.kind in ("belt", "splitter")
                            and tpl.key.startswith(("parallel|", "lane|"))
                            and le.extra.get("item") else None),
                    pickup_direction=le.extra.get("pickup_direction"),
                    drop_direction=le.extra.get("drop_direction"),
                    pickup_distance=le.extra.get("pickup_distance", 1),
                    drop_distance=le.extra.get("drop_distance", 1),
                    block_id=block.block_id, electric=le.electric,
                    extra={k: v for k, v in le.extra.items()
                           if k not in ("item", "items", "fluid", "lanes",
                                        "pickup_direction", "drop_direction")},
                )
            )
        abs_ports = [
            Port(port_id=p.port_id, side=cast(Any, p.side), x=bx + p.x, y=by + p.y, direction=p.direction,
                 kind=cast(Any, p.kind), item=p.item, role=cast(Any, p.role), lane=p.lane,
                 through=p.through, direct=p.direct, wrapped=p.wrapped, flow=p.flow)
            for p in block.ports
        ]
        nb = block.model_copy(update={"ports": abs_ports})
        out_blocks.append(nb)
    return entities, out_blocks
