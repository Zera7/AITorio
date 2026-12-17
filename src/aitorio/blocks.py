"""Blocks and entity cells: recipe -> block instances -> entities (W3)."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field, replace
from typing import Any, cast

from .config import Config
from .inserter_rates import inserter_rate, required_inserters
from .lp import select_machine
from .model import BlockInstance, Entity, Plan, Port, Recipe, Registry


class BlockError(Exception):
    pass


DIR_N, DIR_E, DIR_S, DIR_W = 0, 4, 8, 12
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
            segment.direction = next(d for d, offset in ((DIR_N, (0, -1)), (DIR_E, (1, 0)),
                                                           (DIR_S, (0, 1)), (DIR_W, (-1, 0)))
                                     if offset == (ahead[0] - tile[0], ahead[1] - tile[1]))
            segment.extra["lane"] = True
    _place_fluid_ports(entities, ports, machine, x, y, width, height, fluid_in, fin, "input", pipe)
    _place_fluid_ports(entities, ports, machine, x, y, width, height, fluid_out, fout, "output", pipe)
    return BlockTemplate("parallel|" + machine.name, width + 4, height + 4, entities, ports,
                         (x, y), width, height)


def _parallel_items(items: list[str], flows: dict[str, float], rate: float) -> list[str]:
    return [item for item in dict.fromkeys(items)
            for _ in range(max(1, required_inserters(flows[item], rate)))]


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
    inserter = cfg.tiers.inserter_max or "inserter"
    rate = inserter_rate(reg, inserter)
    pipe = cfg.tiers.pipe_max or "pipe"
    blocks: list[BlockInstance] = []
    for node in plan.nodes:
        recipe = reg.recipes[node.recipe]
        choice = select_machine(recipe, cfg, reg)
        if choice is None:
            raise BlockError(f"no machine for {node.recipe}")
        item_in, item_out, fluid_in, fluid_out = _recipe_items(recipe, reg)
        machine = reg.machines[node.machine]
        per = node.rate / node.machines if node.machines else 0.0
        # A machine dedicated to a final target can slow down when its planned
        # rounding surplus backpressures. Its arms only need to serve demand.
        if len(recipe.results) == 1 and node.machines:
            result = recipe.results[0]
            if result.name in plan.products and plan.surplus_mode.get(result.name) == "backpressure":
                delivered = sum(e.rate for e in plan.edges if e.source == node.node_id
                                and not e.sink.startswith("backpressure:"))
                per = min(per, delivered / result.amount / node.machines)
        inputs = {i.name: round(i.amount * per, 9) for i in recipe.ingredients}
        outputs = {r.name: round(r.amount * per, 9) for r in recipe.results}
        if (item_in or item_out) and (rate <= 0 or inserter in cfg.tiers.inserter_deny):
            raise BlockError(f"{node.recipe}: no permitted inserter with a positive capacity ({inserter})")
        parallel_in = _parallel_items(item_in, inputs, rate)
        parallel_out = _parallel_items(item_out, outputs, rate)
        max_count = min(cfg.place.max_block_machines,
                        cfg.place.recipe_row_limits.get(node.recipe, cfg.place.max_block_machines))
        if (item_in, item_out) != (parallel_in, parallel_out):
            if (len(item_in) == len(item_out) == 1 and not (fluid_in or fluid_out)
                    and max(len(parallel_in), len(parallel_out)) <= machine.width and node.machines > 1):
                for start in range(0, node.machines, max_count):
                    count = min(max_count, node.machines - start)
                    tpl = _parallel_row_template(machine, recipe, parallel_in, parallel_out, belt,
                                                 inserter, count, cfg.place.compact_ports)
                    blocks.append(_make_block(node, recipe, tpl, start, count, inputs, outputs))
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
                        "long-handed-inserter", count, cfg.place.split_input_sides)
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
    if block.template.startswith("parallel|"):
        inserter = cfg.tiers.inserter_max or "inserter"
        rate = inserter_rate(reg, inserter)
        inputs = _parallel_items(item_in, block.inputs, rate)
        outputs = _parallel_items(item_out, block.outputs, rate)
        belt = cfg.tiers.belt_max or "transport-belt"
        if block.template.startswith("parallel|row|"):
            return _parallel_row_template(machine, recipe, inputs, outputs, belt, inserter,
                                          block.machines, cfg.place.compact_ports)
        return _parallel_template(machine, recipe, inputs, outputs, fluid_in, fluid_out,
                                  belt, inserter, cfg.tiers.pipe_max or "pipe")
    if block.template.startswith("compact|"):
        return make_compact_row_template(
            machine, recipe, item_in, item_out, cfg.tiers.belt_max or "transport-belt",
            cfg.tiers.inserter_max or "inserter", "long-handed-inserter",
            block.machines, cfg.place.split_input_sides)
    if block.template.startswith("row|"):
        return make_row_template(machine, recipe, item_in, item_out,
                                 cfg.tiers.belt_max or "transport-belt",
                                 cfg.tiers.inserter_max or "inserter", block.machines,
                                 cfg.place.split_input_sides)
    return make_template(machine, recipe, item_in, item_out, fluid_in, fluid_out,
                         cfg.tiers.belt_max or "transport-belt",
                         cfg.tiers.inserter_max or "inserter",
                         cfg.tiers.pipe_max or "pipe")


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
                           "pipe": "pipes", "pole": "poles"}.get(le.kind, "other"),
                    recipe=block.recipe if le.kind == "machine" else None,
                    product=product if le.kind == "machine" else None,
                    products=products if le.kind == "machine" else [],
                    item=le.extra.get("item"), fluid=le.extra.get("fluid"),
                    net_id=(f"net:{le.extra['item']}" if le.kind == "belt" and tpl.key.startswith("parallel|")
                            else None),
                    pickup_direction=le.extra.get("pickup_direction"),
                    drop_direction=le.extra.get("drop_direction"),
                    pickup_distance=le.extra.get("pickup_distance", 1),
                    drop_distance=le.extra.get("drop_distance", 1),
                    block_id=block.block_id, electric=le.electric,
                    extra={k: v for k, v in le.extra.items()
                           if k not in ("item", "fluid", "pickup_direction", "drop_direction")},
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
