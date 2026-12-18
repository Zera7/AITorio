"""Blocks and entity cells: recipe -> block instances -> entities (W3)."""
from __future__ import annotations

import itertools
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from typing import Any, cast

from .belt_rules import (
    DIR_E,
    DIR_N,
    DIR_S,
    DIR_W,
    DIRS,
    produced_output_lane,
    supplied_terminal_lane,
    terminal_side_dy,
)
from .config import Config
from .inserter_rates import inserter_rate, required_inserters
from .lp import select_machine
from .model import BlockInstance, Entity, Plan, Port, Recipe, Registry


class BlockError(Exception):
    pass


SIDE_DIR = {"N": DIR_N, "E": DIR_E, "S": DIR_S, "W": DIR_W}
DIR_SIDE = {v: k for k, v in SIDE_DIR.items()}
LONG_HANDED_INSERTER = "long-handed-inserter"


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
        alongs = _spread(len(items), span)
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
        alongs = _spread(len(items), span)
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
        side: _spread(len(items), W) for side, items in side_ports.items()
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
            alongs = _spread(len(items), W)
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


def _spread(k: int, span: int) -> list[int]:
    if k <= 0:
        return []
    if k == 1:
        return [span // 2]
    if k >= span:
        return list(range(span)) + [span - 1] * (k - span)
    return [round(i * (span - 1) / (k - 1)) for i in range(k)]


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
    from collections import defaultdict

    groups: dict[str, list[str]] = defaultdict(list)
    for i, f in enumerate(fluids):
        side = sides[i % len(sides)] if sides else ("N" if role == "input" else "S")
        groups[side].append(f)
    for side, items in groups.items():
        alongs = _spread(len(items), W if side in ("N", "S") else H)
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


def _recipe_items(recipe: Recipe, reg: Registry):
    item_inputs = [i.name for i in recipe.ingredients if i.type == "item" and i.name not in reg.fluids]
    item_outputs = [r.name for r in recipe.results if r.type == "item" and r.name not in reg.fluids]
    fluid_inputs = [i.name for i in recipe.ingredients if i.name in reg.fluids or i.type == "fluid"]
    fluid_outputs = [r.name for r in recipe.results if r.name in reg.fluids or r.type == "fluid"]
    return item_inputs, item_outputs, fluid_inputs, fluid_outputs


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
        alongs = _spread(len(assignments), spans[side])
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
    raw = _spread(count, span)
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


def _effective_per(plan: Plan, node, recipe: Recipe, *,
                   allow_intermediate: bool = False) -> float:
    """Per-machine craft rate after back-pressure throttling.

    A machine whose single result is back-pressured can only run at the demand
    that actually leaves the node.  The lane-chain compact path scales throttled
    intermediate nodes too; legacy plans keep their historical final-target
    behaviour so benchmark layouts stay byte-identical.
    """
    per = node.rate / node.machines if node.machines else 0.0
    if len(recipe.results) == 1 and node.machines:
        result = recipe.results[0]
        throttled = (result.name in plan.products
                     or (allow_intermediate and result.name in plan.surplus))
        backpressured = plan.surplus_mode.get(result.name) == "backpressure" and throttled
        if backpressured:
            delivered = sum(e.rate for e in plan.edges if e.source == node.node_id
                            and not e.sink.startswith("backpressure:"))
            if delivered > 0:
                per = min(per, delivered / result.amount / node.machines)
    return per


def _lane_plan_ready(plan: Plan, rate: float) -> bool:
    """Common preconditions for compact lane-chain plan recognition."""
    return (rate > 0 and len(plan.products) == 1
            and all(mode == "backpressure" for mode in plan.surplus_mode.values()))


def _lane_chain_plan(plan: Plan, reg: Registry, cfg: Config, rate: float) -> dict | None:
    """Recognize a compact two-producer -> one-consumer item chain.

    The line layout places all machines in one horizontal row: two
    single-machine producers left, one consumer row right, with shared inputs
    on one dual-lane supply row and outputs merged onto one dual-lane belt.
    """
    if len(plan.nodes) != 3 or not _lane_plan_ready(plan, rate):
        return None
    nodes = {n.node_id: n for n in plan.nodes}
    out_edges: dict[str, list[str]] = {}
    for e in plan.edges:
        if e.source in nodes and e.sink in nodes:
            out_edges.setdefault(e.source, []).append(e.sink)
    consumers = [n for n in plan.nodes if not out_edges.get(n.node_id)]
    if len(consumers) != 1:
        return None
    consumer = consumers[0]
    producers = sorted([n for n in plan.nodes if n.node_id != consumer.node_id
                        and consumer.node_id in out_edges.get(n.node_id, [])],
                       key=lambda n: n.recipe)
    if len(producers) != 2 or any(out_edges.get(p.node_id) != [consumer.node_id]
                                  for p in producers):
        return None
    if any(p.machines != 1 for p in producers):
        return None
    if consumer.machines <= 0 or consumer.machines > cfg.place.max_block_machines:
        return None
    recipes = {n.node_id: reg.recipes[n.recipe] for n in plan.nodes}
    item_io = {nid: _recipe_items(recipes[nid], reg) for nid in nodes}
    if any(fin or fout for _, _, fin, fout in item_io.values()):
        return None
    per = {nid: _effective_per(plan, nodes[nid], recipes[nid], allow_intermediate=True)
           for nid in nodes}
    flows: dict[str, tuple[dict[str, float], dict[str, float]]] = {}
    for nid in nodes:
        r = recipes[nid]
        ins = {i.name: i.amount * per[nid] for i in r.ingredients if i.type == "item"}
        outs = {o.name: o.amount * per[nid] for o in r.results if o.type == "item"}
        flows[nid] = (ins, outs)
    p_in: dict[str, list[str]] = {}
    p_out: dict[str, list[str]] = {}
    for p in producers:
        nid = p.node_id
        item_in, item_out, _, _ = item_io[nid]
        if len(item_in) > 3 or len(item_out) != 1:
            return None
        if any(flows[nid][0].get(it, 0.0) > rate + 1e-9 or
               flows[nid][1].get(it, 0.0) > rate + 1e-9 for it in set(item_in + item_out)):
            return None
        p_in[nid] = list(item_in)
        p_out[nid] = list(item_out)
    c_in, c_out, _, _ = item_io[consumer.node_id]
    if len(c_out) != 1 or len(c_in) != 2:
        return None
    if set(c_in) != {p_out[p.node_id][0] for p in producers}:
        return None
    if len({p_out[p.node_id][0] for p in producers}) != 2:
        return None
    if any(flows[consumer.node_id][0].get(it, 0.0) > rate + 1e-9 or
           flows[consumer.node_id][1].get(it, 0.0) > rate + 1e-9 for it in c_in + c_out):
        return None
    if any(p_in[p.node_id] and not set(p_in[p.node_id]) <= set(plan.supplied)
           for p in producers):
        return None
    p1, p2 = producers
    s1, s2 = set(p_in[p1.node_id]), set(p_in[p2.node_id])
    shared = sorted(s1 & s2)
    unique1, unique2 = sorted(s1 - s2), sorted(s2 - s1)
    # The producer with unique (single-producer) inputs sits leftmost so its
    # inputs can reach the west edge; the right producer has shared inputs only.
    if not unique1 and unique2:
        p1, p2 = p2, p1
        unique1, unique2 = unique2, unique1
    if len(shared) != 2 or unique2 or len(unique1) > 3:
        return None
    m1 = reg.machines[p1.machine]
    if m1.width < len(shared) or unique1 and len(unique1) > m1.height:
        return None
    lane_order = [p_out[p1.node_id][0], p_out[p2.node_id][0]]
    direct_item = lane_order[1]
    width = m1.width
    return {
        p1.node_id: {"kind": "producer", "shared": shared,
                     "unique": unique1, "output": p_out[p1.node_id][0],
                     "output_dist": 1,
                     "output_off": (width - 1 if p_out[p1.node_id][0] == direct_item
                                    else width // 2)},
        p2.node_id: {"kind": "producer", "shared": shared,
                     "unique": unique2, "output": p_out[p2.node_id][0],
                     "output_dist": 1,
                     "output_off": (width - 1 if p_out[p2.node_id][0] == direct_item
                                    else width // 2)},
        consumer.node_id: {"kind": "consumer", "inputs": lane_order,
                           "output": c_out[0]},
    }


def make_lane_producer_template(machine, recipe: Recipe, shared_items: list[str],
                                unique_items: list[str], output_item: str,
                                inserter: str, output_dist: int = 1,
                                output_off: int | None = None) -> BlockTemplate:
    """Single-machine line template: shared inputs on top, unique left, output bottom."""
    W, H = machine.width, machine.height
    if output_off is None:
        output_off = W // 2
    key = "lane|producer|" + "|".join([
        machine.name, recipe.name, ",".join(shared_items), ",".join(unique_items),
        output_item, inserter, str(output_dist), str(output_off),
    ])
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
        entities.append(LocalEntity(
            f"in_shared_{idx}", inserter, "inserter", idx, 1, 1, 1, DIR_S, True, {
                "role": "input", "item": item, "pickup_direction": DIR_N,
                "drop_direction": DIR_S, "pickup_distance": 1, "drop_distance": 1}))
        ports.append(LocalPort(f"in_{item}_agg", "N", idx, 0, DIR_E, "item", item,
                               "input", idx, arms=1))
    start_row = 2 + (H - len(unique_items)) // 2
    for idx, item in enumerate(unique_items):
        row = start_row + idx
        entities.append(LocalEntity(
            f"in_unique_{idx}", inserter, "inserter", -1, row, 1, 1, DIR_E, True, {
                "role": "input", "item": item, "pickup_direction": DIR_W,
                "drop_direction": DIR_E, "pickup_distance": 1, "drop_distance": 1}))
        ports.append(LocalPort(f"in_{item}_agg", "W", -2, row, DIR_E, "item", item,
                               "input", -1, arms=1))
    out_x = output_off
    out_y = 2 + H
    out_name = inserter if output_dist == 1 else LONG_HANDED_INSERTER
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
                           count: int) -> BlockTemplate:
    """Machine row with shared input lanes on y=6 and output north on y=0."""
    W, H = machine.width, machine.height
    key = "lane|row|" + "|".join([
        machine.name, recipe.name, ",".join(input_items), output_item,
        inserter, belt, str(count),
    ])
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
            f"in_ins_{k}", inserter, "inserter", mx + W // 2, in_ins_row, 1, 1,
            DIR_N, True, {
                "role": "input", "items": list(input_items),
                "pickup_direction": DIR_S, "drop_direction": DIR_N,
                "pickup_distance": 1, "drop_distance": 1}))
        ox = mx + W // 2
        entities.append(LocalEntity(
            f"out_ins_{k}", inserter, "inserter", ox, 1, 1, 1, DIR_N, True, {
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

def _line_topo_orders(nodes: dict, in_nodes: dict[str, set[str]],
                      consumer_id: str, preferred: list[str]):
    """Yield preferred line order first, then deterministic topological orders.

    The consumer row must stay rightmost.  Enumerating the remaining small
    topological space lets an earlier layout win whenever it fits the two-row
    (top/bottom) lane packing without extra belt rows.
    """
    yield preferred
    non_consumer = [nid for nid in nodes if nid != consumer_id]
    seen = {tuple(preferred)}

    def dfs(seq: list[str], placed: set[str]):
        if len(seq) == len(non_consumer):
            cand = [*seq, consumer_id]
            key = tuple(cand)
            if key not in seen:
                seen.add(key)
                yield cand
            return
        ready = sorted(
            [nid for nid in non_consumer
             if nid not in placed and in_nodes[nid] <= placed],
            key=lambda nid: (nodes[nid].recipe, nid))
        for nid in ready:
            placed.add(nid)
            seq.append(nid)
            yield from dfs(seq, placed)
            seq.pop()
            placed.remove(nid)

    yield from dfs([], set())


def _solve_lane_line_order(
    order: list[str],
    nodes: dict,
    W: int,
    prod_of_item: dict[str, str],
    consumers_of: dict[str, list[str]],
    all_items: list[str],
    fixed: dict[str, str],
    consumer_id: str,
    input_arms: dict[str, dict[str, int]],
    output_arms: dict[str, dict[str, int]],
    c_ins: list[str],
    c_product: str,
    supplied_items: set[str],
    side_item: str,
    per: dict[str, float],
    input_amounts: dict[str, dict[str, float]],
    output_flows: dict[str, dict[str, float]],
    rate_fast: float,
    rate_lh: float,
) -> dict[str, dict] | None:
    """Try one left-to-right block order for the two-row lane packing."""
    x_start: dict[str, int] = {}
    x_end: dict[str, int] = {}
    cursor = 0
    for nid in order:
        x_start[nid] = cursor
        x_end[nid] = cursor + nodes[nid].machines * W - 1
        cursor += nodes[nid].machines * W
    item_ranges: dict[str, tuple[int, int]] = {}
    for item in all_items:
        spans: list[tuple[int, int]] = []
        pn = prod_of_item.get(item)
        if pn is not None:
            spans.append((x_start[pn], x_end[pn]))
        for cn in consumers_of.get(item, []):
            spans.append((x_start[cn], x_end[cn]))
        if not spans:
            return None
        item_ranges[item] = (min(a for a, _ in spans), max(b for _, b in spans))
    row_counts: dict[str, Counter[int]] = {"top": Counter(), "bottom": Counter()}
    arm_counts = {nid: {"top": 0, "bottom": 0} for nid in nodes}
    arm_counts[consumer_id]["bottom"] += 1
    arm_counts[consumer_id]["top"] += output_arms[consumer_id][c_product]
    assignments: dict[str, str] = {}

    def apply_item(item: str, row: str) -> bool:
        lo, hi = item_ranges[item]
        for x in range(lo, hi + 1):
            if row_counts[row][x] >= 2:
                return False
        for x in range(lo, hi + 1):
            row_counts[row][x] += 1
        touched: list[tuple[str, int]] = []
        pn = prod_of_item.get(item)
        if pn is not None and pn != consumer_id:
            n = output_arms[pn][item]
            arm_counts[pn][row] += n
            touched.append((pn, n))
        for cn in consumers_of.get(item, []):
            if cn == consumer_id:
                continue
            n = input_arms[cn][item]
            arm_counts[cn][row] += n
            touched.append((cn, n))
        if any(arm_counts[nid]["top"] > W or arm_counts[nid]["bottom"] > W for nid in nodes):
            for nid, n in touched:
                arm_counts[nid][row] -= n
            for x in range(lo, hi + 1):
                row_counts[row][x] -= 1
            return False
        assignments[item] = row
        return True

    def undo_item(item: str, row: str) -> None:
        lo, hi = item_ranges[item]
        for x in range(lo, hi + 1):
            row_counts[row][x] -= 1
        pn = prod_of_item.get(item)
        if pn is not None and pn != consumer_id:
            arm_counts[pn][row] -= output_arms[pn][item]
        for cn in consumers_of.get(item, []):
            if cn == consumer_id:
                continue
            arm_counts[cn][row] -= input_arms[cn][item]
        assignments.pop(item, None)

    for item, row in fixed.items():
        if not apply_item(item, row):
            return None
    free_items = [it for it in all_items if it not in fixed]
    free_items.sort(key=lambda it: (-(item_ranges[it][1] - item_ranges[it][0]), it))

    def solve(i: int) -> bool:
        if i == len(free_items):
            return True
        item = free_items[i]
        for row in ("top", "bottom"):
            if apply_item(item, row):
                if solve(i + 1):
                    return True
                undo_item(item, row)
        return False

    if not solve(0):
        return None
    top_items = [it for it, row in assignments.items() if row == "top"]
    far_top: set[str] = set()
    produced_top = [it for it in top_items if it not in supplied_items]
    for s_item in top_items:
        if s_item not in supplied_items:
            continue
        s_lo, s_hi = item_ranges[s_item]
        for p_item in produced_top:
            p_lo, p_hi = item_ranges[p_item]
            if s_lo <= p_hi and p_lo <= s_hi and s_hi < p_hi:
                far_top.add(s_item)
                break
    # Prefer moving such a supplied item to the free bottom row with fast
    # arms instead of using a long-handed far top row, when the packing fits.
    for s_item in sorted(far_top):
        old_row = assignments[s_item]
        undo_item(s_item, old_row)
        if apply_item(s_item, "bottom"):
            far_top.discard(s_item)
        else:
            apply_item(s_item, old_row)
    info_nodes: dict[str, dict] = {}
    for nid in nodes:
        if nid == consumer_id:
            info_nodes[nid] = {"kind": "consumer", "inputs": c_ins, "output": c_product}
            continue
        top_spec: list[tuple[int, str, str, int]] = []
        bottom_spec: list[tuple[int, str, str, int]] = []
        for side, spec in (("top", top_spec), ("bottom", bottom_spec)):
            arms: list[tuple[str, str, int]] = []
            for item in sorted(input_arms[nid]):
                if assignments.get(item) == side:
                    dist = 2 if side == "top" and item in far_top else 1
                    arm_rate = rate_lh if dist == 2 else rate_fast
                    flow = per[nid] * input_amounts[nid][item]
                    n_arms = max(1, math.ceil(flow / arm_rate - 1e-9))
                    arms.extend([("input", item, dist)] * n_arms)
            for item in sorted(output_arms[nid]):
                if assignments.get(item) == side:
                    dist = 1
                    flow = output_flows[nid][item]
                    n_arms = max(1, math.ceil(flow / rate_fast - 1e-9))
                    arms.extend([("output", item, dist)] * n_arms)
            if len(arms) > W:
                return None
            direct_item = c_ins[1] if len(c_ins) == 2 else ""
            if (side == "bottom" and len(arms) == 1
                    and arms[0][0] == "output" and arms[0][1] == direct_item):
                offsets = [W - 1]
            elif side == "top" and len(arms) == 1 and arms[0][0] == "output":
                offsets = [max(0, W // 2)]
            else:
                offsets = list(range(len(arms)))
            for off, (role, item, dist) in zip(offsets, arms, strict=True):
                spec.append((off, role, item, dist))
        info_nodes[nid] = {"kind": "producer", "top_spec": top_spec,
                           "bottom_spec": bottom_spec}
    return info_nodes


def _line_audit_supplied_terminals(
    order: list[str],
    info_nodes: dict[str, dict],
    nodes: dict,
    W: int,
    H: int,
    supplied_items: set[str],
    consumer_lane_order: list[str],
    consumer_input_items: set[str],
    product_item: str,
    products: set[str],
) -> tuple[str | None, str | None]:
    """Return the first supplied item whose near-side terminal cannot fit."""
    x_start: dict[str, int] = {}
    cursor = 0
    for nid in order:
        x_start[nid] = cursor
        cursor += nodes[nid].machines * W
    picks: dict[str, list[tuple[str, int, int]]] = defaultdict(list)
    drops: dict[str, list[tuple[str, int, int]]] = defaultdict(list)
    arm_pos: dict[int, set[int]] = defaultdict(set)
    all_items: set[str] = set(supplied_items) | set(products)
    for nid in order:
        info = info_nodes.get(nid, {})
        if "top_spec" not in info:
            continue
        count = nodes[nid].machines
        for side, row_name, belt_y, arm_y in (
            ("top", "top", 0, 1),
            ("bottom", "bottom", 3 + H, 2 + H),
        ):
            for off, role, item, _dist in info[f"{side}_spec"]:
                all_items.add(item)
                for k in range(count):
                    x = x_start[nid] + k * W + off
                    arm_pos[arm_y].add(x)
                    (picks if role == "input" else drops)[item].append(
                        (row_name, belt_y, x))
    top_y = 0
    supplied_set = set(supplied_items)

    def lane_order_for(pair: list[str], y: int) -> list[str]:
        if set(pair) <= set(consumer_lane_order):
            ordered = [it for it in consumer_lane_order if it in pair]
            if len(ordered) == len(pair):
                return ordered
        if y == top_y:
            produced = [it for it in pair if it not in supplied_set]
            supplied = [it for it in pair if it in supplied_set]
            if len(produced) == 1 and len(supplied) == 1:
                by_lane: list[str] = ["", ""]
                by_lane[produced_output_lane("top")] = produced[0]
                by_lane[supplied_terminal_lane("top")] = supplied[0]
                return by_lane
        return sorted(pair)

    intervals: dict[str, tuple[int, int, int]] = {}
    for item in sorted(all_items):
        if item == product_item or item in consumer_input_items:
            continue
        item_picks = picks.get(item, [])
        item_drops = drops.get(item, [])
        if item in supplied_set:
            if not item_picks:
                return item, "top"
            ys = {entry[1] for entry in item_picks}
            if len(ys) != 1:
                return item, "top"
            y = next(iter(ys))
            start = min(entry[2] for entry in item_picks)
            end = max(entry[2] for entry in item_picks)
        else:
            if not item_drops:
                continue
            ys = {e[1] for e in item_drops} | {e[1] for e in item_picks}
            if len(ys) != 1:
                return item, "top"
            y = next(iter(ys))
            start = min(e[2] for e in item_drops)
            end = max([e[2] for e in item_picks] + [e[2] for e in item_drops])
        if end < start:
            return item, "top"
        intervals[item] = (y, start, end)

    row_ranges: dict[int, list[tuple[int, int, str]]] = defaultdict(list)
    comp_of: dict[str, tuple[int, int, int, list[str]]] = {}
    for y in sorted({entry[0] for entry in intervals.values()}):
        row_items = [it for it, (iy, _s, _e) in intervals.items() if iy == y]
        unvisited = list(row_items)
        while unvisited:
            comp = [unvisited.pop(0)]
            changed = True
            while changed:
                changed = False
                rest: list[str] = []
                for cand in unvisited:
                    cy = intervals[cand][0]
                    if cy != y:
                        rest.append(cand)
                        continue
                    cs, ce = intervals[cand][1], intervals[cand][2]
                    if any(cs <= intervals[c][2] and intervals[c][1] <= ce for c in comp):
                        comp.append(cand)
                        changed = True
                    else:
                        rest.append(cand)
                unvisited = rest
            if len(comp) > 2:
                return comp[0], "top"
            lo = min(intervals[c][1] for c in comp)
            hi = max(intervals[c][2] for c in comp)
            ordered = lane_order_for(sorted(comp), y)
            for it in ordered:
                comp_of[it] = (y, lo, hi, ordered)
            row_ranges[y].append((lo, hi, ordered[0]))
            if len(ordered) == 2 and len({it for it in ordered}) != 2:
                return ordered[0], "top"

    for item in sorted(supplied_items):
        if item == product_item or item in consumer_input_items:
            continue
        if item not in comp_of:
            return item, "top"
        row_y, lo, hi, ordered = comp_of[item]
        row_name = "top" if row_y == top_y else "bottom"
        if len(ordered) == 2:
            lane = ordered.index(item)
            sides = [row_y + terminal_side_dy(lane)]
        else:
            sides = [row_y - 1, row_y + 1]
        item_picks = picks.get(item, [])
        if not item_picks:
            return item, row_name
        sink_x = min(entry[2] for entry in item_picks)

        def free(x: int, side_y: int) -> bool:
            return x not in arm_pos.get(side_y, set())

        found = False
        upper = min(hi, sink_x)
        if upper >= lo:
            for x in range(lo, upper + 1):
                if any(free(x, sy) for sy in sides):
                    found = True
                    break
        if not found:
            x = lo - 1
            limit = lo - 64
            while x >= limit:
                occupied_belt = any(
                    rlo <= x <= rhi
                    for rlo, rhi, seed_item in row_ranges.get(row_y, [])
                    if not (seed_item == item and rlo == lo and rhi == hi)
                )
                if occupied_belt:
                    break
                if any(free(x, sy) for sy in sides):
                    found = True
                    break
                x -= 1
        if not found:
            return item, row_name
    return None, None


def _line_split_blocked_arms(
    order: list[str],
    info_nodes: dict[str, dict],
    nodes: dict,
    W: int,
    H: int,
    failed_item: str,
    failed_row: str,
) -> dict[str, dict] | None:
    """Free a near-side terminal slot by moving a blocking input item's arms."""
    x_start: dict[str, int] = {}
    cursor = 0
    for nid in order:
        x_start[nid] = cursor
        cursor += nodes[nid].machines * W
    best: tuple[int, str] | None = None
    for nid in order:
        info = info_nodes.get(nid, {})
        if f"{failed_row}_spec" not in info:
            continue
        spec = info[f"{failed_row}_spec"]
        count = nodes[nid].machines
        for off, role, item, _dist in spec:
            if role != "input" or item != failed_item:
                continue
            for k in range(count):
                x = x_start[nid] + k * W + off
                if best is None or x < best[0]:
                    best = (x, nid)
    if best is None:
        return None
    target = best[1]
    other_row = "bottom" if failed_row == "top" else "top"
    side_spec = info_nodes[target][f"{failed_row}_spec"]
    other_spec = info_nodes[target][f"{other_row}_spec"]
    counts = Counter(item for _off, role, item, _dist in side_spec
                     if role == "input" and item != failed_item)
    for cand_item, cand_count in sorted(counts.items(),
                                        key=lambda pair: (-pair[1], pair[0])):
        only_in_target = True
        for nid in order:
            if nid == target:
                continue
            info = info_nodes.get(nid, {})
            if f"{failed_row}_spec" not in info:
                continue
            if any(role == "input" and item == cand_item
                   for _off, role, item, _dist in info[f"{failed_row}_spec"]):
                only_in_target = False
                break
        if not only_in_target:
            continue
        if len(other_spec) + cand_count > W:
            continue
        if any(item == cand_item and role == "output"
               for side_key in ("top_spec", "bottom_spec")
               for _off, role, item, _dist in info_nodes[target].get(side_key, [])):
            continue
        keep_side = [arm for arm in side_spec
                     if not (arm[1] == "input" and arm[2] == cand_item)]
        moved = [arm for arm in side_spec
                 if arm[1] == "input" and arm[2] == cand_item]
        combined = list(other_spec) + [
            (off, role, item, dist) for off, role, item, dist in moved
        ]
        combined.sort(key=lambda arm: (0 if arm[1] == "input" else 1, arm[2], arm[3]))
        repacked = [(off, arm[1], arm[2], arm[3])
                    for off, arm in enumerate(combined)]
        out: dict[str, dict] = {}
        for nid, info in info_nodes.items():
            copied: dict = {}
            for key, val in info.items():
                if key in ("top_spec", "bottom_spec"):
                    copied[key] = list(val)
                elif isinstance(val, list):
                    copied[key] = list(val)
                else:
                    copied[key] = val
            out[nid] = copied
        out[target][f"{failed_row}_spec"] = keep_side
        out[target][f"{other_row}_spec"] = repacked
        return out
    return None


def _lane_line_plan(plan: Plan, reg: Registry, cfg: Config, rate: float) -> dict | None:
    """Plan a multi-stage line of single-machine producers and one consumer row."""
    if not (4 <= len(plan.nodes) <= 8) or not _lane_plan_ready(plan, rate):
        return None
    nodes = {n.node_id: n for n in plan.nodes}
    recipes = {nid: reg.recipes[n.recipe] for nid, n in nodes.items()}
    item_io = {nid: _recipe_items(recipes[nid], reg) for nid in nodes}
    if any(fin or fout for _, _, fin, fout in item_io.values()):
        return None
    if any(len(item_io[nid][1]) != 1 or not item_io[nid][0] for nid in nodes):
        return None
    machines = {nid: reg.machines[n.machine] for nid, n in nodes.items()}
    dims = {(m.width, m.height) for m in machines.values()}
    if len(dims) != 1:
        return None
    W, H = next(iter(dims))
    if any(n.machines <= 0 or n.machines > cfg.place.max_block_machines for n in plan.nodes):
        return None
    # Node graph and deterministic topological level order (producers left).
    prod_of_item: dict[str, str] = {item_io[nid][1][0]: nid for nid in nodes}
    if len(prod_of_item) != len(nodes):
        return None
    out_nodes: dict[str, set[str]] = {nid: set() for nid in nodes}
    in_nodes: dict[str, set[str]] = {nid: set() for nid in nodes}
    for edge in plan.edges:
        if edge.source in nodes and edge.sink in nodes:
            out_nodes[edge.source].add(edge.sink)
            in_nodes[edge.sink].add(edge.source)
    terminals = [nid for nid in nodes if not out_nodes[nid]]
    if len(terminals) != 1:
        return None
    consumer_id = terminals[0]
    consumer = nodes[consumer_id]
    if consumer.machines < 2:
        return None
    indeg = {nid: len(in_nodes[nid]) for nid in nodes}
    ready = sorted([nid for nid in nodes if indeg[nid] == 0],
                   key=lambda nid: nodes[nid].recipe)
    topo: list[str] = []
    while ready:
        nid = ready.pop(0)
        topo.append(nid)
        for nxt in sorted(out_nodes[nid], key=lambda n: nodes[n].recipe):
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                ready.append(nxt)
                ready.sort(key=lambda nid: nodes[nid].recipe)
    if len(topo) != len(nodes):
        return None
    level: dict[str, int] = {}
    for nid in topo:
        level[nid] = 0 if not in_nodes[nid] else 1 + max(level[p] for p in in_nodes[nid])
    preferred_order = sorted(nodes, key=lambda nid: (level[nid], nodes[nid].recipe, nid))
    total_width = sum(nodes[nid].machines * W for nid in nodes)
    if total_width > 12 * W:
        return None
    # Demand propagation: terminal drains its incoming planned edge rates; every
    # intermediate node then throttles to actual downstream consumption.
    per: dict[str, float] = {}
    c_recipe = recipes[consumer_id]
    c_result = c_recipe.results[0]
    delivered = sum(e.rate for e in plan.edges
                    if e.source == consumer_id and not e.sink.startswith("backpressure:"))
    if delivered <= 0:
        return None
    c_total = min(consumer.rate, delivered / c_result.amount)
    per[consumer_id] = c_total / consumer.machines
    demand: dict[str, float] = {}
    for edge in plan.edges:
        if edge.sink == consumer_id and edge.source in nodes:
            demand[edge.item] = demand.get(edge.item, 0.0) + edge.rate
    for nid in reversed(topo):
        if nid == consumer_id:
            continue
        node = nodes[nid]
        recipe = recipes[nid]
        result = recipe.results[0]
        need = demand.get(result.name, 0.0)
        if need <= 0:
            return None
        total = min(node.rate, need / result.amount)
        if total <= 0:
            return None
        per[nid] = total / node.machines
        for ing in recipe.ingredients:
            if ing.type != "item" or ing.name in reg.fluids:
                continue
            if ing.name in prod_of_item:
                demand[ing.name] = demand.get(ing.name, 0.0) + ing.amount * total
    lh_rate = inserter_rate(reg, LONG_HANDED_INSERTER,
                            cfg.tiers.inserter_capacity_bonus,
                            cfg.tiers.bulk_inserter_capacity_bonus)
    if lh_rate <= 0:
        return None
    # Arm counts per machine and per item.
    input_amounts: dict[str, dict[str, float]] = {}
    input_arms: dict[str, dict[str, int]] = {}
    output_arms: dict[str, dict[str, int]] = {}
    output_flows: dict[str, dict[str, float]] = {}
    for nid in nodes:
        recipe = recipes[nid]
        amt: dict[str, float] = {}
        for ing in recipe.ingredients:
            if ing.type == "item" and ing.name not in reg.fluids and ing.amount > 0:
                amt[ing.name] = amt.get(ing.name, 0.0) + ing.amount
        input_amounts[nid] = amt
        input_arms[nid] = {it: max(1, math.ceil(per[nid] * a / rate - 1e-9))
                           for it, a in amt.items()}
        res = recipe.results[0]
        output_arms[nid] = {res.name: max(1, math.ceil(per[nid] * res.amount / rate - 1e-9))}
        output_flows[nid] = {res.name: per[nid] * res.amount}
    sorted_ins = sorted(input_amounts[consumer_id])
    if len(sorted_ins) != 2:
        return None
    side_item = sorted_ins[-1]
    c_ins = sorted_ins
    c_in_flow = sum(a * per[consumer_id] for a in input_amounts[consumer_id].values())
    if c_in_flow > rate + 1e-9:
        return None
    if any(it not in prod_of_item for it in c_ins):
        return None
    c_product = item_io[consumer_id][1][0]
    if c_product not in plan.products:
        return None
    consumers_of: dict[str, list[str]] = {}
    for nid in nodes:
        for it in input_amounts[nid]:
            consumers_of.setdefault(it, []).append(nid)
    all_items = sorted(set(plan.supplied) | set(input_amounts[consumer_id]))
    for nid in nodes:
        all_items.extend(input_amounts[nid])
        all_items.extend(item_io[nid][1])
    all_items = sorted(set(all_items))
    fixed: dict[str, str] = {item: "bottom" for item in c_ins}
    fixed[c_product] = "top"

    for order in _line_topo_orders(nodes, in_nodes, consumer_id, preferred_order):
        info_nodes = _solve_lane_line_order(
            order, nodes, W, prod_of_item, consumers_of, all_items, fixed,
            consumer_id, input_arms, output_arms, c_ins, c_product,
            set(plan.supplied), side_item, per, input_amounts, output_flows,
            rate, lh_rate)
        if info_nodes is not None:
            failed_item, failed_row = _line_audit_supplied_terminals(
                order, info_nodes, nodes, W, H, set(plan.supplied), c_ins,
                set(c_ins), c_product, set(plan.products))
            if failed_item is not None and failed_row is not None:
                transformed = _line_split_blocked_arms(
                    order, info_nodes, nodes, W, H, failed_item, failed_row)
                if transformed is not None:
                    info_nodes = transformed
            return {"nodes": info_nodes, "per": per, "order": order}
    return None

def _lane_general_plan(plan: Plan, reg: Registry, cfg: Config,
                       rate: float) -> dict | None:
    """Generalized compact line plan for small item-only multi-stage DAGs.

    Every node becomes a horizontal block with fast single-row arms on top and
    bottom edges; items are assigned to four physical lanes (top/bottom x
    lane0/lane1) with true demand throttling from the final product backward.
    Lane choice follows ``belt_rules.produced_output_lane`` for produced items
    and ``belt_rules.supplied_terminal_lane`` for supplied items.
    """
    if len(plan.nodes) < 2 or not _lane_plan_ready(plan, rate):
        return None
    nodes = {n.node_id: n for n in plan.nodes}
    recipes = {nid: reg.recipes[n.recipe] for nid, n in nodes.items()}
    item_io = {nid: _recipe_items(recipes[nid], reg) for nid in nodes}
    if any(fin or fout for _, _, fin, fout in item_io.values()):
        return None
    if any(len(item_io[nid][1]) != 1 or not item_io[nid][0] for nid in nodes):
        return None
    machines = {nid: reg.machines[n.machine] for nid, n in nodes.items()}
    heights = {m.height for m in machines.values()}
    if len(heights) != 1:
        return None
    if any(n.machines <= 0 or n.machines > cfg.place.max_block_machines
           for n in plan.nodes):
        return None
    prod_of_item: dict[str, str] = {}
    for nid in nodes:
        out_item = item_io[nid][1][0]
        if out_item in prod_of_item:
            return None
        prod_of_item[out_item] = nid
    if len(prod_of_item) != len(nodes):
        return None
    out_nodes: dict[str, set[str]] = {nid: set() for nid in nodes}
    in_nodes: dict[str, set[str]] = {nid: set() for nid in nodes}
    for edge in plan.edges:
        if edge.source in nodes and edge.sink in nodes:
            out_nodes[edge.source].add(edge.sink)
            in_nodes[edge.sink].add(edge.source)
    terminals = [nid for nid in nodes if not out_nodes[nid]]
    if len(terminals) != 1:
        return None
    consumer_id = terminals[0]
    c_out_item = item_io[consumer_id][1][0]
    if c_out_item not in plan.products:
        return None
    # Multi-stage plans retain the legacy strict gap rules; two-node plans
    # allow tight single-item adjacency handled by turning broken ends.
    multi_stage = any(in_nodes[nid] and out_nodes[nid] and nid != consumer_id
                      for nid in nodes)
    relaxed_gap = not multi_stage
    # Topological ordering (level, recipe) with consumer last.
    indeg = {nid: len(in_nodes[nid]) for nid in nodes}
    ready = sorted([nid for nid in nodes if indeg[nid] == 0],
                   key=lambda nid: nodes[nid].recipe)
    topo: list[str] = []
    while ready:
        nid = ready.pop(0)
        topo.append(nid)
        for nxt in sorted(out_nodes[nid], key=lambda n: nodes[n].recipe):
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                ready.append(nxt)
                ready.sort(key=lambda nid: nodes[nid].recipe)
    if len(topo) != len(nodes):
        return None
    level: dict[str, int] = {}
    for nid in topo:
        level[nid] = 0 if not in_nodes[nid] else 1 + max(level[p] for p in in_nodes[nid])
    order = sorted(nodes, key=lambda nid: (level[nid], nodes[nid].recipe, nid))
    if order[-1] != consumer_id:
        order = [nid for nid in order if nid != consumer_id] + [consumer_id]
    # True demand propagation from the final product backward.
    delivered = sum(e.rate for e in plan.edges
                    if e.source == consumer_id and not e.sink.startswith("backpressure:"))
    if delivered <= 0:
        return None
    c_res = recipes[consumer_id].results[0]
    c_total = min(nodes[consumer_id].rate, delivered / c_res.amount)
    if c_total <= 0:
        return None
    crafts_total: dict[str, float] = {consumer_id: c_total}
    consumers_of_item: dict[str, list[tuple[str, float]]] = {}
    for nid in nodes:
        for ing in recipes[nid].ingredients:
            if ing.type == "item" and ing.name in prod_of_item and ing.amount > 0:
                consumers_of_item.setdefault(ing.name, []).append((nid, ing.amount))
    for nid in reversed(topo):
        if nid == consumer_id:
            continue
        out_item = item_io[nid][1][0]
        res = recipes[nid].results[0]
        need = sum(amount * crafts_total.get(cn, 0.0)
                   for cn, amount in consumers_of_item.get(out_item, []))
        if need <= 0:
            return None
        total = min(nodes[nid].rate, need / res.amount)
        if total <= 0:
            return None
        crafts_total[nid] = total
    per = {nid: crafts_total[nid] / nodes[nid].machines for nid in nodes}
    input_arms: dict[str, dict[str, int]] = {}
    output_arms: dict[str, dict[str, int]] = {}
    for nid in nodes:
        recipe = recipes[nid]
        amt: dict[str, float] = {}
        for ing in recipe.ingredients:
            if ing.type == "item" and ing.name not in reg.fluids and ing.amount > 0:
                amt[ing.name] = amt.get(ing.name, 0.0) + ing.amount
        input_arms[nid] = {it: max(1, math.ceil(per[nid] * a / rate - 1e-9))
                           for it, a in amt.items()}
        res = recipe.results[0]
        output_arms[nid] = {res.name: max(1, math.ceil(per[nid] * res.amount / rate - 1e-9))}
    produced_items = sorted(prod_of_item)
    supplied_items = sorted(set(plan.supplied)
                            | {it for nid in nodes for it in input_arms[nid]
                               if it not in prod_of_item})
    all_items = sorted(set(produced_items) | set(supplied_items))
    if len(all_items) > 10:
        return None
    # Each produced item picks top or bottom output lane; supplied items use
    # the outer terminal lanes, both defined in belt_rules.
    choices: dict[str, list[tuple[str, int]]] = {}
    for it in produced_items:
        choices[it] = [("top", produced_output_lane("top")),
                       ("bottom", produced_output_lane("bottom"))]
    for it in supplied_items:
        choices[it] = [("top", supplied_terminal_lane("top")),
                       ("bottom", supplied_terminal_lane("bottom"))]
    eval_order = produced_items + supplied_items

    best: tuple[tuple, dict, dict[str, tuple[str, int]]] | None = None

    H = next(iter(machines.values())).height
    template_height = 4 + H
    bottom_y = 3 + H

    def _offset_candidates(k: int, W: int) -> list[tuple[int, ...]]:
        spread = tuple(_spread(k, W))
        cands = [spread]
        if 0 < k < W:
            for extra in (tuple(range(k)), tuple(range(W - k, W))):
                if extra not in cands:
                    cands.append(extra)
        return cands

    def evaluate(assign: dict[str, tuple[str, int]]) -> tuple[int, int, tuple, dict] | None:
        block_x: dict[str, int] = {}
        cursor = 0
        for nid in order:
            block_x[nid] = cursor
            cursor += nodes[nid].machines * machines[nid].width
        side_arms: dict[str, dict[str, list[tuple[str, str]]]] = {}
        offset_axes: list[tuple[str, str, list[tuple[int, ...]]]] = []
        for nid in order:
            W = machines[nid].width
            sides: dict[str, list[tuple[str, str]]] = {"top": [], "bottom": []}
            for item in sorted(input_arms[nid]):
                row = assign[item][0]
                sides[row].extend([("input", item)] * input_arms[nid][item])
            out_item = item_io[nid][1][0]
            out_row = assign[out_item][0]
            sides[out_row].extend([("output", out_item)] * output_arms[nid][out_item])
            side_arms[nid] = {}
            for side in ("top", "bottom"):
                arms = sides[side]
                if len(arms) > W:
                    return None
                arms.sort(key=lambda pair: (0 if pair[0] == "input" else 1, pair[1]))
                side_arms[nid][side] = arms
                if arms:
                    offset_axes.append((nid, side, _offset_candidates(len(arms), W)))

        best_eval: tuple[tuple, dict] | None = None
        choice_lists = [axis[2] for axis in offset_axes]
        for combo in itertools.product(*choice_lists):
            offsets: dict[tuple[str, str], tuple[int, ...]] = {}
            for (nid, side, _cands), offs in zip(offset_axes, combo, strict=True):
                offsets[nid, side] = offs
            specs: dict[str, dict[str, list[tuple[int, str, str, int]]]] = {}
            for nid in order:
                W = machines[nid].width
                node_spec: dict[str, list[tuple[int, str, str, int]]] = {}
                for side in ("top", "bottom"):
                    arms = side_arms[nid][side]
                    if not arms:
                        node_spec[side] = []
                        continue
                    offs = offsets[nid, side]
                    node_spec[side] = [(off, role, item, 1)
                                       for off, (role, item) in zip(offs, arms, strict=True)]
                specs[nid] = node_spec
            drop_xs: dict[str, list[int]] = defaultdict(list)
            pick_xs: dict[str, list[int]] = defaultdict(list)
            arm_occ: dict[int, set[int]] = defaultdict(set)
            for nid in order:
                W = machines[nid].width
                count = nodes[nid].machines
                for side in ("top", "bottom"):
                    arm_y = 1 if side == "top" else 2 + H
                    for off, role, item, _dist in specs[nid][side]:
                        for k in range(count):
                            x = block_x[nid] + k * W + off
                            arm_occ[arm_y].add(x)
                            if role == "output":
                                drop_xs[item].append(x)
                            else:
                                pick_xs[item].append(x)
            intervals: dict[str, tuple[str, int, int]] = {}
            bad = False
            for item in all_items:
                row = assign[item][0]
                drops = drop_xs.get(item, [])
                picks = pick_xs.get(item, [])
                if item in prod_of_item:
                    if not drops:
                        bad = True
                        break
                    start = min(drops)
                    end = max(picks) if picks else max(drops)
                else:
                    if not picks:
                        bad = True
                        break
                    start, end = min(picks), max(picks)
                if end < start:
                    bad = True
                    break
                intervals[item] = (row, start, end)
            if bad:
                continue
            for i, a in enumerate(all_items):
                ra, sa, ea = intervals[a]
                la = assign[a][1]
                for b in all_items[i + 1:]:
                    rb, sb, eb = intervals[b]
                    if ra != rb:
                        continue
                    lb = assign[b][1]
                    overlap = sa <= eb and sb <= ea
                    if la == lb:
                        if overlap or (not relaxed_gap
                                       and not (ea <= sb - 2 or eb <= sa - 2)):
                            bad = True
                            break
                    elif (not relaxed_gap and not overlap
                          and not (ea <= sb - 2 or eb <= sa - 2)):
                        bad = True
                        break
                if bad:
                    break
            if bad:
                continue
            components: list[tuple[str, int, int, list[str]]] = []
            row_ranges: dict[str, list[tuple[int, int, str, bool]]] = {"top": [], "bottom": []}
            for row in ("top", "bottom"):
                row_items = [it for it in all_items if intervals[it][0] == row]
                unvisited = set(row_items)
                while unvisited:
                    seed = sorted(unvisited)[0]
                    comp = [seed]
                    unvisited.remove(seed)
                    changed = True
                    while changed:
                        changed = False
                        for cand in sorted(unvisited):
                            if any(intervals[cand][1] <= intervals[c][2]
                                   and intervals[c][1] <= intervals[cand][2] for c in comp):
                                comp.append(cand)
                                unvisited.remove(cand)
                                changed = True
                    if len(comp) > 2:
                        bad = True
                        break
                    lo = min(intervals[it][1] for it in comp)
                    hi = max(intervals[it][2] for it in comp)
                    ordered = sorted(comp, key=lambda it: assign[it][1])
                    if len(ordered) == 2 and assign[ordered[0]][1] == assign[ordered[1]][1]:
                        bad = True
                        break
                    components.append((row, lo, hi, ordered))
                    row_ranges[row].append((lo, hi, ordered[0], len(ordered) > 1))
                if bad:
                    break
            if bad:
                continue
            if relaxed_gap:
                for row in ("top", "bottom"):
                    row_comps = sorted(
                        (c for c in components if c[0] == row),
                        key=lambda c: c[1])
                    for left_comp, right_comp in zip(row_comps, row_comps[1:],
                                                     strict=False):
                        if (right_comp[1] == left_comp[2] + 1
                                and len(left_comp[3]) > 1):
                            bad = True
                            break
                    if bad:
                        break
            if bad:
                continue
            tiles = sum(hi - lo + 1 for _row, lo, hi, _ord in components)
            min_x = 0
            # Check that every supplied item has an accessible near-side terminal.
            comp_of: dict[str, tuple[str, int, int, list[str]]] = {}
            for comp_item in components:
                comp_row, comp_lo, comp_hi, comp_ordered = comp_item
                for it in comp_ordered:
                    comp_of[it] = comp_item
            for item in sorted(supplied_items):
                if item not in comp_of:
                    bad = True
                    break
                comp_row, comp_lo, comp_hi, comp_ordered = comp_of[item]
                row_y = 0 if comp_row == "top" else bottom_y
                lane = assign[item][1]
                preferred_side = row_y + terminal_side_dy(lane)
                if len(comp_ordered) == 2:
                    terminal_sides = [preferred_side]
                else:
                    other_side = row_y - terminal_side_dy(lane)
                    terminal_sides = [preferred_side, other_side]
                sinks_x = pick_xs.get(item, [])
                if not sinks_x:
                    bad = True
                    break
                sink_x = min(sinks_x)
                found_x: int | None = None
                found_on_start = False
                other_ranges = [
                    (rlo, rhi, rshared)
                    for rlo, rhi, seed_item, rshared in row_ranges[comp_row]
                    if not (seed_item == item and rlo == comp_lo and rhi == comp_hi)
                ]

                def left_ok(
                    new_left: int,
                    ranges: list[tuple[int, int, bool]] = other_ranges,
                ) -> bool:
                    for rlo, rhi, rshared in ranges:
                        if rlo <= new_left <= rhi:
                            return False
                        if rhi < new_left and new_left - rhi < 2:
                            if (relaxed_gap and new_left - rhi == 1
                                    and not rshared):
                                continue
                            return False
                    return True

                upper = min(comp_hi, sink_x)
                if upper >= comp_lo:
                    for x in range(comp_lo, upper + 1):
                        if x == comp_lo and not left_ok(comp_lo - 1):
                            continue
                        if any(x not in arm_occ.get(sy, set())
                               for sy in terminal_sides):
                            found_x = x
                            found_on_start = x == comp_lo
                            break
                if found_x is None:
                    x = comp_lo - 1
                    limit = comp_lo - 64
                    while x >= limit:
                        if any(rlo <= x <= rhi or rlo <= x - 1 <= rhi
                               for rlo, rhi, _rshared in other_ranges):
                            break
                        if not left_ok(x - 1):
                            break
                        if any(x not in arm_occ.get(sy, set())
                               for sy in terminal_sides):
                            found_x = x
                            break
                        x -= 1
                if found_x is None:
                    bad = True
                    break
                if found_x < comp_lo:
                    tiles += comp_lo - found_x + 1
                    min_x = min(min_x, found_x - 1)
                elif found_on_start:
                    tiles += 1
                    min_x = min(min_x, comp_lo - 1)
            if bad:
                continue
            bbox_penalty = max(0, -min_x) * template_height
            combo_key = tuple(
                cands.index(off) for (_nid, _side, cands), off in zip(offset_axes, combo, strict=True)
            )
            out_key = (bbox_penalty, tiles, combo_key)
            if best_eval is None or out_key < best_eval[0]:
                best_eval = (out_key, specs)
        if best_eval is None:
            return None
        key, specs = best_eval
        return key[0], key[1], key[2], specs

    def search(idx: int, assign: dict[str, tuple[str, int]]) -> None:
        nonlocal best
        if idx == len(eval_order):
            result = evaluate(assign)
            if result is None:
                return
            bbox_penalty, tiles, combo_key, specs = result
            key = (bbox_penalty, tiles, tuple(assign[it] for it in all_items), combo_key)
            if best is None or key < best[0]:
                best = (key, specs, dict(assign))
            return
        item = eval_order[idx]
        for choice in choices[item]:
            assign[item] = choice
            search(idx + 1, assign)
        assign.pop(item, None)

    search(0, {})
    if best is None:
        return None
    _key, specs, _assign = best
    info_nodes: dict[str, dict] = {}
    for nid in nodes:
        info_nodes[nid] = {"top_spec": specs[nid]["top"],
                           "bottom_spec": specs[nid]["bottom"]}
    return {"per": per, "nodes": info_nodes, "order": order}


def _parse_lane_spec(text: str) -> list[tuple[int, str, str, int]]:
    if not text:
        return []
    out: list[tuple[int, str, str, int]] = []
    for part in text.split(","):
        fields = part.split(":")
        off_s, role_s, item = fields[0], fields[1], fields[2]
        dist = int(fields[3]) if len(fields) > 3 else 1
        out.append((int(off_s), "input" if role_s == "i" else "output", item, dist))
    return out


def make_lane_line_template(machine, recipe: Recipe, count: int,
                            top_spec: list[tuple[int, str, str, int]],
                            bottom_spec: list[tuple[int, str, str, int]],
                            inserter: str, prefix: str = "lane|line|") -> BlockTemplate:
    """Multi-machine single-recipe line block with compact near/far arm specs."""
    W, H = machine.width, machine.height
    top_s = ",".join(f"{off}:{'i' if role == 'input' else 'o'}:{item}:{dist}"
                     for off, role, item, dist in top_spec)
    bottom_s = ",".join(f"{off}:{'i' if role == 'input' else 'o'}:{item}:{dist}"
                        for off, role, item, dist in bottom_spec)
    key = prefix + "|".join([
        machine.name, recipe.name, str(count), top_s, bottom_s, inserter,
    ])
    if key in _TEMPLATE_CACHE:
        return _TEMPLATE_CACHE[key]
    if count < 1 or len(top_spec) > W or len(bottom_spec) > W:
        raise BlockError(f"{recipe.name}: unsupported lane line arm geometry")
    width = count * W
    height = 4 + H
    bottom_ins_y = 2 + H
    entities: list[LocalEntity] = []
    for k in range(count):
        mx = k * W
        entities.append(LocalEntity(f"machine_{k}", machine.name, "machine", mx, 2,
                                    W, H, 0, True, {"recipe": recipe.name}))
        for side, spec in (("top", top_spec), ("bottom", bottom_spec)):
            y = 1 if side == "top" else bottom_ins_y
            edge = "N" if side == "top" else "S"
            for idx, (off, role, item, dist) in enumerate(spec):
                direction, pickup, drop = _edge_arm_dirs(edge, role)
                arm_name = inserter if dist == 1 else LONG_HANDED_INSERTER
                entities.append(LocalEntity(
                    f"{side}_{k}_{idx}", arm_name, "inserter", mx + off, y, 1, 1,
                    direction, True, {
                        "role": role, "item": item, "pickup_direction": pickup,
                        "drop_direction": drop, "pickup_distance": dist,
                        "drop_distance": dist}))
    ports: list[LocalPort] = []
    for side, spec in (("top", top_spec), ("bottom", bottom_spec)):
        groups: dict[tuple[str, str, int], list[int]] = {}
        for off, role, item, dist in spec:
            groups.setdefault((role, item, dist), []).append(off)
        for (role, item, dist), offs in sorted(groups.items()):
            if side == "top":
                y = 0 if dist == 1 else -1
            else:
                y = 3 + H if dist == 1 else 4 + H
            ports.append(LocalPort(
                f"{role[:2]}_{item}_{'n' if side == 'top' else 's'}_agg",
                "N" if side == "top" else "S", min(offs), y, DIR_E, "item", item,
                role, -1, arms=len(offs) * count))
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


def _select_bus_templates(
    machine, recipe: Recipe, item_in: list[str], item_out: list[str],
    parallel_in: list[str], parallel_out: list[str], inserter: str,
    lh_inserter: str, rate: float, lh_rate: float,
    inputs: dict[str, float], outputs: dict[str, float],
    max_count: int, machines: int, belt: str, pref_flip: bool,
) -> list[tuple[int, int, BlockTemplate]]:
    """Pick the first row-bus orientation that fits all machine chunks."""
    for flipped_opt in (pref_flip, not pref_flip):
        trial: list[tuple[int, int, BlockTemplate]] = []
        ok = True
        for start in range(0, machines, max_count):
            count = min(max_count, machines - start)
            bus_tpl = make_compact_bus_row_template(
                machine, recipe, item_in, item_out, parallel_in, parallel_out,
                inserter, lh_inserter, rate, lh_rate, inputs, outputs, count, belt,
                flipped=flipped_opt)
            if bus_tpl is None:
                ok = False
                break
            trial.append((start, count, bus_tpl))
        if ok and trial:
            return trial
    return []


def build_blocks(plan: Plan, reg: Registry, cfg: Config) -> list[BlockInstance]:
    """Group identical-recipe machines into compact rows (up to ``max_block_machines``).

    Machines of one recipe are placed adjacently inside a block; the block spans
    one row and exposes per-machine ports on its outer edges.  Fluid recipes
    keep the single-machine template because their pipe ports need the machine
    perimeter (documented fallback).
    """
    belt = cfg.tiers.belt_max or "transport-belt"
    inserter = cfg.tiers.inserter_max or "inserter"
    bonus = cfg.tiers.inserter_capacity_bonus
    bulk_bonus = cfg.tiers.bulk_inserter_capacity_bonus
    rate = inserter_rate(reg, inserter, bonus, bulk_bonus)
    pipe = cfg.tiers.pipe_max or "pipe"
    blocks: list[BlockInstance] = []
    item_only_nodes = all(not any(_recipe_items(reg.recipes[n.recipe], reg)[2:])
                          for n in plan.nodes)
    total_machines = sum(n.machines for n in plan.nodes)
    small_item_chain = (not cfg.place.compact_ports and cfg.place.gap >= 2
                        and len(plan.nodes) > 1 and total_machines <= 12
                        and item_only_nodes and LONG_HANDED_INSERTER in reg.inserters)
    lane_plan = _lane_chain_plan(plan, reg, cfg, rate) if small_item_chain else None
    line_plan = (_lane_line_plan(plan, reg, cfg, rate)
                 if small_item_chain and lane_plan is None else None)
    gen_plan = (_lane_general_plan(plan, reg, cfg, rate)
                if small_item_chain and lane_plan is None and line_plan is None else None)
    node_ids = {n.node_id for n in plan.nodes}
    consumers: dict[str, list[str]] = {}
    for edge in plan.edges:
        if edge.source in node_ids and edge.sink in node_ids:
            consumers.setdefault(edge.source, []).append(edge.sink)
    flip_cache: dict[str, bool] = {}

    def node_flipped(node_id: str, visiting: tuple[str, ...] = ()) -> bool:
        if node_id in flip_cache:
            return flip_cache[node_id]
        if node_id in visiting:
            return False
        kids = sorted(consumers.get(node_id, []))
        if not kids:
            val = False
        else:
            child_flips = [node_flipped(k, (*visiting, node_id)) for k in kids]
            match_flipped = sum(1 for v in child_flips if not v)
            match_normal = sum(1 for v in child_flips if v)
            val = match_flipped > match_normal
        flip_cache[node_id] = val
        return val

    for node in plan.nodes:
        recipe = reg.recipes[node.recipe]
        choice = select_machine(recipe, cfg, reg)
        if choice is None:
            raise BlockError(f"no machine for {node.recipe}")
        item_in, item_out, fluid_in, fluid_out = _recipe_items(recipe, reg)
        machine = reg.machines[node.machine]
        if line_plan and node.node_id in line_plan["nodes"]:
            per = line_plan["per"][node.node_id]
        elif gen_plan and node.node_id in gen_plan["nodes"]:
            per = gen_plan["per"][node.node_id]
        else:
            per = _effective_per(plan, node, recipe,
                                 allow_intermediate=bool(lane_plan and node.node_id in lane_plan))
        inputs = {i.name: round(i.amount * per, 9) for i in recipe.ingredients}
        outputs = {r.name: round(r.amount * per, 9) for r in recipe.results}
        if (item_in or item_out) and (rate <= 0 or inserter in cfg.tiers.inserter_deny):
            raise BlockError(f"{node.recipe}: no permitted inserter with a positive capacity ({inserter})")
        parallel_in = _parallel_items(item_in, inputs, rate)
        parallel_out = _parallel_items(item_out, outputs, rate)
        max_count = min(cfg.place.max_block_machines,
                        cfg.place.recipe_row_limits.get(node.recipe, cfg.place.max_block_machines))
        if lane_plan and node.node_id in lane_plan:
            info = lane_plan[node.node_id]
            if info["kind"] == "producer":
                lane_tpl = make_lane_producer_template(
                    machine, recipe, info["shared"], info["unique"], info["output"],
                    inserter, info.get("output_dist", 1), info.get("output_off"))
                blocks.append(_make_block(node, recipe, lane_tpl, 0, 1, inputs, outputs))
            else:
                lane_tpl = make_lane_row_template(
                    machine, recipe, info["inputs"], info["output"], inserter, belt,
                    node.machines)
                blocks.append(_make_block(node, recipe, lane_tpl, 0, node.machines,
                                          inputs, outputs))
            continue
        if line_plan and node.node_id in line_plan["nodes"]:
            info = line_plan["nodes"][node.node_id]
            if info["kind"] == "consumer":
                line_tpl = make_lane_row_template(
                    machine, recipe, info["inputs"], info["output"], inserter, belt,
                    node.machines)
            else:
                line_tpl = make_lane_line_template(
                    machine, recipe, node.machines, info["top_spec"],
                    info["bottom_spec"], inserter)
            blocks.append(_make_block(node, recipe, line_tpl, 0, node.machines,
                                      inputs, outputs))
            continue
        if gen_plan and node.node_id in gen_plan["nodes"]:
            info = gen_plan["nodes"][node.node_id]
            gen_tpl = make_lane_line_template(
                machine, recipe, node.machines, info["top_spec"],
                info["bottom_spec"], inserter, prefix="lane|gen|")
            blocks.append(_make_block(node, recipe, gen_tpl, 0, node.machines,
                                      inputs, outputs))
            continue
        if small_item_chain and not (fluid_in or fluid_out) and item_in and item_out:
            lh_inserter = LONG_HANDED_INSERTER
            lh_rate = inserter_rate(reg, lh_inserter, bonus, bulk_bonus)
            chosen = _select_bus_templates(
                machine, recipe, item_in, item_out, parallel_in, parallel_out,
                inserter, lh_inserter, rate, lh_rate, inputs, outputs,
                max_count, node.machines, belt, node_flipped(node.node_id))
            if chosen:
                for start, count, bus_tpl in chosen:
                    blocks.append(_make_block(node, recipe, bus_tpl, start, count, inputs, outputs))
                continue
            if node.machines == 1:
                sides_tpl = make_compact_sides_template(
                    machine, recipe, item_in, item_out, parallel_in, parallel_out,
                    inserter, rate, inputs, outputs, 1, belt)
                if sides_tpl is not None:
                    blocks.append(_make_block(node, recipe, sides_tpl, 0, 1, inputs, outputs))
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
                    and LONG_HANDED_INSERTER in reg.inserters):
                lh_inserter = LONG_HANDED_INSERTER
                lh_rate = inserter_rate(reg, lh_inserter, bonus, bulk_bonus)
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
                    tpl = make_compact_row_template(
                        machine, recipe, item_in, item_out, belt, inserter,
                        LONG_HANDED_INSERTER, count, cfg.place.split_input_sides)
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
                through_candidates: bool = False) -> BlockInstance:
    bid = f"blk:{node.recipe}:{start}"
    occurrences: Counter[tuple[str, str]] = Counter()
    for p in tpl.ports:
        occurrences[p.role, p.item] += p.arms
    ports = [
        Port(port_id=p.port_id, side=cast(Any, p.side), x=p.x, y=p.y, direction=p.direction,
             kind=cast(Any, p.kind), item=p.item, role=cast(Any, p.role), lane=p.lane,
             # A through-output candidate is an item output on the N/S edge of a
             # multi-machine row; the routing fold pass confirms it against the
             # real bus and clears the flag on fallback.
             through=(through_candidates and p.kind == "item" and p.role == "output"
                      and p.side in ("N", "S")),
             flow=round(count * p.arms * (inputs if p.role == "input" else outputs).get(p.item, 0.0)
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
    item_in, item_out, fluid_in, fluid_out = _recipe_items(recipe, reg)
    belt = cfg.tiers.belt_max or "transport-belt"
    inserter = cfg.tiers.inserter_max or "inserter"
    pipe = cfg.tiers.pipe_max or "pipe"
    if block.template.startswith("lane|"):
        parts = str(block.template).split("|")
        if parts[1] == "producer":
            return make_lane_producer_template(
                machine, recipe, parts[4].split(","),
                parts[5].split(",") if parts[5] else [],
                parts[6], parts[7], int(parts[8]) if len(parts) > 8 else 1,
                int(parts[9]) if len(parts) > 9 else None)
        if parts[1] == "row":
            return make_lane_row_template(
                machine, recipe, parts[4].split(","), parts[5], parts[6], parts[7],
                int(parts[8]))
        if parts[1] == "line":
            return make_lane_line_template(
                machine, recipe, int(parts[4]), _parse_lane_spec(parts[5]),
                _parse_lane_spec(parts[6]), parts[7])
        if parts[1] == "gen":
            return make_lane_line_template(
                machine, recipe, int(parts[4]), _parse_lane_spec(parts[5]),
                _parse_lane_spec(parts[6]), parts[7], prefix="lane|gen|")
    if block.template.startswith("parallel|"):
        bonus = cfg.tiers.inserter_capacity_bonus
        bulk_bonus = cfg.tiers.bulk_inserter_capacity_bonus
        rate = inserter_rate(reg, inserter, bonus, bulk_bonus)
        inputs = _parallel_items(item_in, block.inputs, rate)
        outputs = _parallel_items(item_out, block.outputs, rate)
        if block.template.startswith("parallel|rowbus|"):
            lh_inserter = LONG_HANDED_INSERTER
            flipped = block.template.rsplit("|", 1)[-1] == "flip"
            tpl = make_compact_bus_row_template(
                machine, recipe, item_in, item_out, inputs, outputs, inserter,
                lh_inserter, rate, inserter_rate(reg, lh_inserter, bonus, bulk_bonus),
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
            lh_inserter = LONG_HANDED_INSERTER
            tpl = make_parallel_multi_row_template(
                machine, recipe, item_in, item_out, inputs, outputs, inserter,
                lh_inserter, rate, inserter_rate(reg, lh_inserter, bonus, bulk_bonus),
                block.inputs, block.outputs, block.machines, belt)
            if tpl is not None:
                return tpl
        return _parallel_template(machine, recipe, inputs, outputs, fluid_in, fluid_out,
                                  belt, inserter, pipe)
    if block.template.startswith("compact|"):
        return make_compact_row_template(
            machine, recipe, item_in, item_out, belt, inserter,
            LONG_HANDED_INSERTER, block.machines, cfg.place.split_input_sides)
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
                 through=p.through, flow=p.flow)
            for p in block.ports
        ]
        nb = block.model_copy(update={"ports": abs_ports})
        out_blocks.append(nb)
    return entities, out_blocks
