"""Production planning: LP (highspy) + integerization + production graph (W2)."""
from __future__ import annotations

import math
from dataclasses import dataclass

import highspy

from .config import Config, config_to_dict
from .inserter_rates import inserter_limited_speed, inserter_rate
from .inserter_select import (
    InserterSelectionError,
    is_multitype,
    max_far_rate,
    max_near_inserter,
)
from .model import Plan, PlanEdge, PlanNode, Recipe, Registry


class PlanError(Exception):
    pass


@dataclass
class MachineChoice:
    name: str
    speed: float
    tiles: int
    energy: float


def select_machine(recipe: Recipe, cfg: Config, reg: Registry) -> MachineChoice | None:
    """Pick the machine for a recipe category: explicit config, else fastest allowed."""
    explicit = cfg.machines.get(recipe.category)
    candidates = [m for m in reg.machines.values() if recipe.category in m.categories]
    if explicit and explicit in reg.machines:
        m = reg.machines[explicit]
        if recipe.category not in m.categories:
            raise PlanError(f"machine {explicit} cannot craft category '{recipe.category}' (recipe {recipe.name})")
        return MachineChoice(m.name, m.crafting_speed, m.width * m.height, m.energy_usage)
    if not candidates:
        return None
    m = max(candidates, key=lambda x: (x.crafting_speed, -x.width * x.height, x.name))
    return MachineChoice(m.name, m.crafting_speed, m.width * m.height, m.energy_usage)


def _allowed_recipes(cfg: Config, reg: Registry) -> list[str]:
    if cfg.allowed_recipes is None and not cfg.technologies:
        names = [r.name for r in reg.recipes.values() if select_machine(r, cfg, reg)]
    else:
        selected: set[str] = set()
        for name in (cfg.allowed_recipes or []):
            if name not in reg.recipes:
                raise PlanError(f"allowed_recipes: unknown recipe '{name}'")
            selected.add(name)
        for tech_name in cfg.technologies:
            tech = reg.technologies.get(tech_name)
            if tech is None:
                raise PlanError(f"technologies: unknown technology '{tech_name}'")
            selected |= {r for r in tech.unlocks if r in reg.recipes}
        names = sorted(selected)
    return sorted(set(names))


def _net_coeffs(recipe: Recipe) -> dict[str, float]:
    a: dict[str, float] = {}
    for r in recipe.results:
        a[r.name] = a.get(r.name, 0.0) + r.amount
    for i in recipe.ingredients:
        a[i.name] = a.get(i.name, 0.0) - i.amount
    return a


def _solve_lp(cfg: Config, reg: Registry, recipes: dict[str, Recipe], choices: dict[str, MachineChoice]):
    names = sorted(recipes)
    idx = {n: i for i, n in enumerate(names)}
    # items that need a balance constraint (non-supplied, produced or targeted)
    involved: set[str] = set()
    for n in names:
        involved |= set(_net_coeffs(recipes[n]).keys())
    involved |= set(cfg.targets)
    supplied = set(cfg.supplied)
    balanced = sorted(i for i in involved if i not in supplied)

    nvar = len(names) + len(balanced)
    inf = highspy.kHighsInf
    h = highspy.Highs()
    h.setOptionValue("output_flag", False)
    h.setOptionValue("presolve", "on")
    costs = []
    for n in names:
        eff = recipes[n].energy / choices[n].speed
        costs.append(eff * choices[n].tiles)
    eps = 1e-4
    col_cost = costs + [eps] * len(balanced)
    row_lower = [float(cfg.targets.get(item, 0.0)) for item in balanced]
    row_upper = [inf] * len(balanced)
    starts: list[int] = []
    indices: list[int] = []
    values: list[float] = []
    for row, item in enumerate(balanced):
        starts.append(len(indices))
        for n in names:
            a = _net_coeffs(recipes[n]).get(item, 0.0)
            if a != 0.0:
                indices.append(idx[n])
                values.append(float(a))
        indices.append(len(names) + row)
        values.append(-1.0)
    starts.append(len(indices))

    lp = highspy.HighsLp()
    lp.num_col_ = nvar
    lp.num_row_ = len(balanced)
    lp.col_cost_ = col_cost
    lp.col_lower_ = [0.0] * nvar
    lp.col_upper_ = [inf] * nvar
    lp.row_lower_ = row_lower
    lp.row_upper_ = row_upper
    lp.a_matrix_.format_ = highspy.MatrixFormat.kRowwise
    lp.a_matrix_.start_ = starts
    lp.a_matrix_.index_ = indices
    lp.a_matrix_.value_ = values
    lp.offset_ = 0.0
    lp.sense_ = highspy.ObjSense.kMinimize
    h.passModel(lp)
    h.run()
    status = h.getModelStatus()
    if status != highspy.HighsModelStatus.kOptimal:
        msg = {
            highspy.HighsModelStatus.kInfeasible: "infeasible production program",
            highspy.HighsModelStatus.kUnbounded: "unbounded production program",
        }.get(status, f"LP status {status}")
        raise PlanError(msg + " — check supplied/allowed_recipes/targets")
    sol = h.getSolution()
    x = {n: max(0.0, float(sol.col_value[idx[n]])) for n in names}
    duals = {}
    for row, item in enumerate(balanced):
        duals[item] = float(sol.row_dual[row])
    return x, duals


def _recipe_arm_slots(recipe: Recipe, reg: Registry, machine) -> int:
    """Arm slots available on a compact two-sided machine row block."""
    fluid_ports = sum(
        1 for ing in recipe.ingredients
        if ing.type == "fluid" or ing.name in reg.fluids)
    fluid_ports += sum(
        1 for res in recipe.results
        if res.type == "fluid" or res.name in reg.fluids)
    return max(0, 2 * machine.width + 2 * machine.height - fluid_ports)


def _recipe_side_arm_caps(recipe: Recipe, reg: Registry,
                          machine) -> tuple[int, int]:
    """Item-arm capacity of the north and south machine edges."""
    side_map = {0: "N", 4: "E", 8: "S", 12: "W"}
    in_sides = [
        side_map.get(box.connections[0] if box.connections else 0, "N")
        for box in machine.fluid_boxes if box.production_type != "output"]
    out_sides = [
        side_map.get(box.connections[0] if box.connections else 0, "S")
        for box in machine.fluid_boxes if box.production_type == "output"]
    fluid_in = sum(
        1 for ing in recipe.ingredients
        if ing.type == "fluid" or ing.name in reg.fluids)
    fluid_out = sum(
        1 for res in recipe.results
        if res.type == "fluid" or res.name in reg.fluids)
    counts = {"N": 0, "S": 0}
    for idx in range(fluid_in):
        side = in_sides[idx % len(in_sides)] if in_sides else "N"
        if side in counts:
            counts[side] += 1
    for idx in range(fluid_out):
        side = out_sides[idx % len(out_sides)] if out_sides else "S"
        if side in counts:
            counts[side] += 1
    return (max(0, machine.width - counts["N"]),
            max(0, machine.width - counts["S"]))


def _recipe_arms(recipe: Recipe, per_machine: float, reg: Registry,
                 arm_rate: float) -> int:
    """Minimum inserter arms per machine for one craft rate."""
    if per_machine <= 0 or arm_rate <= 0:
        return 0
    arms = 0
    for ing in recipe.ingredients:
        if ing.type == "item" and ing.name not in reg.fluids and ing.amount > 0:
            arms += max(1, math.ceil(per_machine * ing.amount / arm_rate - 1e-9))
    for res in recipe.results:
        if res.type == "item" and res.name not in reg.fluids and res.amount > 0:
            arms += max(1, math.ceil(per_machine * res.amount / arm_rate - 1e-9))
    return arms


def _integerize(cfg, reg, recipes, choices, x):
    """Round fractional machine counts up while keeping demand-sized craft rates.

    ``x`` is already a feasible production program: its craft rates satisfy
    every balance constraint at the requested targets.  Each active recipe
    gets enough whole machines to cover its fractional machine-equivalents,
    but its craft rate stays at the LP demand rate instead of being inflated
    to full machine capacity.  Inflating rates to full capacity cascades
    overproduction through the recipe graph (e.g. several machines for a
    0.02/s target).
    """
    names = sorted(recipes)
    machines: dict[str, int] = {}
    rate: dict[str, float] = {}
    for n in names:
        eff = recipes[n].energy / choices[n].speed
        me = x[n] * eff
        if x[n] > 1e-9:
            m = max(1, math.ceil(me - 1e-9))
        else:
            m = 0
        machines[n] = m
        rate[n] = x[n] if m else 0.0
    supplied = set(cfg.supplied)
    for _ in range(500):
        production: dict[str, float] = {}
        consumption: dict[str, float] = {}
        for n in names:
            if machines[n] == 0:
                continue
            for res in recipes[n].results:
                production[res.name] = production.get(res.name, 0.0) + res.amount * rate[n]
            for ing in recipes[n].ingredients:
                consumption[ing.name] = consumption.get(ing.name, 0.0) + ing.amount * rate[n]
        items = set(production) | set(consumption) | set(cfg.targets)
        deficit = False
        for item in sorted(items):
            if item in supplied:
                continue
            have = production.get(item, 0.0)
            need = consumption.get(item, 0.0) + cfg.targets.get(item, 0.0)
            if have + 1e-9 < need:
                producers = [n for n in names
                             if any(r.name == item and r.amount > 0 for r in recipes[n].results)]
                if not producers:
                    raise PlanError(f"cannot satisfy demand for '{item}': no allowed producer and not supplied")
                producers.sort(key=lambda n: (-max(r.amount for r in recipes[n].results if r.name == item), n))
                p = producers[0]
                eff = recipes[p].energy / choices[p].speed
                out_amount = max(r.amount for r in recipes[p].results if r.name == item)
                missing = need - have
                new_rate = rate[p] + missing / out_amount
                need_m = max(1, math.ceil(new_rate * eff - 1e-9))
                if need_m > machines[p]:
                    machines[p] = need_m
                rate[p] = new_rate
                deficit = True
                break
        if not deficit:
            break
    else:
        raise PlanError("integerization failed to converge")
    # final balance guard
    production: dict[str, float] = {}
    consumption: dict[str, float] = {}
    for n in names:
        for res in recipes[n].results:
            production[res.name] = production.get(res.name, 0.0) + res.amount * rate[n]
        for ing in recipes[n].ingredients:
            consumption[ing.name] = consumption.get(ing.name, 0.0) + ing.amount * rate[n]
    for item, need in cfg.targets.items():
        if production.get(item, 0.0) + 1e-9 < need:
            raise PlanError(f"target '{item}' not produced by allowed recipes")
    for item in production:
        if item in supplied:
            continue
        if production[item] + 1e-9 < consumption.get(item, 0.0):
            raise PlanError(f"mass balance deficit for '{item}' after integerization")
    # Ensure each multi-machine recipe can physically fit its inserter arms
    # into the two machine edges while keeping the total craft rate fixed.
    try:
        arm_inserter = max_near_inserter(cfg, reg)
    except InserterSelectionError as exc:
        raise PlanError(str(exc)) from exc
    arm_rate = inserter_rate(
        reg, arm_inserter, cfg.tiers.inserter_capacity_bonus,
        cfg.tiers.bulk_inserter_capacity_bonus)
    item_types: set[str] = {
        it for it in cfg.supplied if it not in reg.fluids}
    for n in names:
        recipe = recipes[n]
        for ing in recipe.ingredients:
            if ing.type == "item" and ing.name not in reg.fluids:
                item_types.add(ing.name)
        for res in recipe.results:
            if res.type == "item" and res.name not in reg.fluids:
                item_types.add(res.name)
    active_nodes = [n for n in names if machines[n] > 0]
    if arm_rate > 0 and len(active_nodes) > 1 and len(item_types) <= 16:
        for n in active_nodes:
            recipe = recipes[n]
            machine = reg.machines[choices[n].name]
            fluid_ports = sum(
                1 for ing in recipe.ingredients
                if ing.type == "fluid" or ing.name in reg.fluids)
            fluid_ports += sum(
                1 for res in recipe.results
                if res.type == "fluid" or res.name in reg.fluids)
            two_side_slots = max(0, 2 * machine.width - fluid_ports)
            if two_side_slots <= 0:
                continue
            m = machines[n]
            if _recipe_arms(recipe, rate[n] / m, reg, arm_rate) <= two_side_slots:
                continue
            new_m = m
            for _ in range(4096):
                new_m += 1
                if _recipe_arms(recipe, rate[n] / new_m, reg, arm_rate) <= two_side_slots:
                    machines[n] = new_m
                    break
            else:
                raise PlanError(f"cannot fit inserter arms for recipe '{n}'")
    if arm_rate > 0 and len(item_types) > 16:
        for n in names:
            m = machines[n]
            if m <= 0 or rate[n] <= 0:
                continue
            recipe = recipes[n]
            machine = reg.machines[choices[n].name]
            slots = _recipe_arm_slots(recipe, reg, machine)
            if slots <= 0:
                continue
            if _recipe_arms(recipe, rate[n] / m, reg, arm_rate) <= slots:
                continue
            new_m = m
            for _ in range(4096):
                new_m += 1
                if _recipe_arms(recipe, rate[n] / new_m, reg, arm_rate) <= slots:
                    machines[n] = new_m
                    break
            else:
                raise PlanError(f"cannot fit inserter arms for recipe '{n}'")
        # Large item DAGs use wide multi-row grids.  A recipe with several item
        # inputs can be forced onto an adjacent machine row where one input
        # rides the far (long-handed) belt row.  If that input alone would need
        # a full near edge and still overflow every machine edge at far range,
        # add whole machines for the recipe until the far arm demand fits one
        # edge; craft rate and material balance stay tied to the LP program.
        lh_rate = max_far_rate(cfg, reg)
        if lh_rate > 0 and len(item_types) > 16:
            for n in names:
                m = machines[n]
                if m <= 0 or rate[n] <= 0:
                    continue
                recipe = recipes[n]
                item_ins = [
                    ing for ing in recipe.ingredients
                    if ing.type == "item" and ing.name not in reg.fluids
                    and ing.amount > 0]
                if len(item_ins) < 2:
                    continue
                machine = reg.machines[choices[n].name]
                total_slots = _recipe_arm_slots(recipe, reg, machine)
                if m == 1 and _recipe_arms(
                        recipe, rate[n] / m, reg, lh_rate) <= total_slots:
                    continue
                top_cap, bottom_cap = _recipe_side_arm_caps(
                    recipe, reg, machine)
                max_cap = max(top_cap, bottom_cap)
                if max_cap <= 0:
                    continue
                for ing in item_ins:
                    total_flow = rate[n] * ing.amount
                    near_arms = max(
                        1, math.ceil(
                            total_flow / m / arm_rate - 1e-9))
                    far_arms = max(
                        1, math.ceil(
                            total_flow / m / lh_rate - 1e-9))
                    if near_arms >= max_cap and far_arms > max_cap:
                        new_m = m
                        while new_m < 4096:
                            new_m += 1
                            if max(1, math.ceil(
                                    total_flow / new_m / lh_rate - 1e-9)) <= max_cap:
                                machines[n] = new_m
                                break
                        else:
                            raise PlanError(
                                f"cannot fit far inserter arms for recipe '{n}'")
                        break
    if is_multitype(cfg):
        lh_rate = max_far_rate(cfg, reg)
        belt = reg.belts.get(cfg.tiers.belt_max or "transport-belt")
        lane_cap = belt.items_per_s * 0.5 if belt is not None else 7.5
        if lh_rate > 0 and lane_cap > 0:
            for n in names:
                m = machines[n]
                if m <= 0 or rate[n] <= 0:
                    continue
                recipe = recipes[n]
                machine = reg.machines[choices[n].name]
                top_cap, bottom_cap = _recipe_side_arm_caps(
                    recipe, reg, machine)
                max_cap = max(top_cap, bottom_cap)
                if max_cap <= 1:
                    continue
                for res in recipe.results:
                    if res.type != "item" or res.name in reg.fluids or res.amount <= 0:
                        continue
                    total_flow = rate[n] * res.amount
                    streams = max(1, math.ceil(total_flow / lane_cap - 1e-9))
                    while m < 4096 and max(
                            1, math.ceil(total_flow / (m * streams * lh_rate) - 1e-9)
                    ) >= max_cap:
                        m += 1
                    if m != machines[n]:
                        machines[n] = m
    return machines, rate


def _compute_values(cfg, reg, recipes, choices, x, duals, produced_items):
    """Transport weights w(i): recursive machine-tile-seconds per unit, normalized.

    Raw/supplied inputs get the cheapest weight so they are not treated as free.
    Overrides from config are applied last. Deterministic between runs.
    """
    supplied = set(cfg.supplied)
    EPS = 1e-6
    unit: dict[str, float] = {}
    for item in produced_items:
        unit[item] = EPS if item in supplied else 1e12
    active = [n for n in sorted(recipes) if x.get(n, 0) > 1e-12]
    for _ in range(200):
        changed = False
        for n in active:
            r = recipes[n]
            cost = (r.energy / choices[n].speed) * choices[n].tiles
            for ing in r.ingredients:
                cost += unit.get(ing.name, 0.0) * ing.amount
            total_out = sum(res.amount for res in r.results)
            if total_out <= 0:
                continue
            for res in r.results:
                cand = cost * (res.amount / total_out) / max(res.amount, 1e-9)
                if cand < unit.get(res.name, 1e12):
                    unit[res.name] = cand
                    changed = True
        if not changed:
            break
    produced_pos = [v for k, v in unit.items() if k not in supplied and v > 1e-9 and v < 1e11]
    floor = min(produced_pos) if produced_pos else 1.0
    for item in unit:
        if item in supplied:
            unit[item] = floor
    positives = [v for v in unit.values() if v > 1e-12]
    base = min(positives) if positives else 1.0
    vals = {k: round(v / base, 6) for k, v in unit.items() if v < 1e11}
    for item, v in cfg.values_overrides.items():
        vals[item] = v
    return dict(sorted(vals.items()))


def build_plan(cfg: Config, reg: Registry) -> Plan:
    names = _allowed_recipes(cfg, reg)
    recipes = {n: reg.recipes[n] for n in names}
    choices: dict[str, MachineChoice] = {}
    try:
        inserter = max_near_inserter(cfg, reg)
    except InserterSelectionError as exc:
        raise PlanError(str(exc)) from exc
    has_inserter_stats = inserter_rate(
        reg, inserter, cfg.tiers.inserter_capacity_bonus,
        cfg.tiers.bulk_inserter_capacity_bonus) > 0
    for n in names:
        c = select_machine(recipes[n], cfg, reg)
        if c is None:
            raise PlanError(f"no machine can craft recipe '{n}' (category '{recipes[n].category}')")
        if has_inserter_stats:
            c.speed = inserter_limited_speed(
                reg.machines[c.name], recipes[n], reg, inserter,
                cfg.tiers.inserter_capacity_bonus,
                cfg.tiers.bulk_inserter_capacity_bonus)
            if c.speed <= 0:
                del recipes[n]
                continue
        choices[n] = c
    names = sorted(recipes)
    if not names:
        raise PlanError("the allowed inserter cannot serve any of the selected recipes")
    # validate supplied exist
    for i in cfg.supplied:
        if i not in reg.items and i not in reg.fluids:
            raise PlanError(f"supplied: unknown item/fluid '{i}'")
    for t in cfg.targets:
        if t not in reg.items and t not in reg.fluids:
            raise PlanError(f"targets: unknown item/fluid '{t}'")
        if cfg.allowed_recipes is not None and not any(
            rr.name == t for n in names for rr in recipes[n].results if rr.name == t
        ):
            pass  # target may be produced by a recipe; checked in integerize

    x, duals = _solve_lp(cfg, reg, recipes, choices)
    machines, rate = _integerize(cfg, reg, recipes, choices, x)

    # build nodes
    nodes: list[PlanNode] = []
    for n in names:
        if machines[n] == 0:
            continue
        r = recipes[n]
        outputs = {res.name: round(res.amount * rate[n], 9) for res in r.results}
        inputs = {ing.name: round(ing.amount * rate[n], 9) for ing in r.ingredients}
        nodes.append(
            PlanNode(
                node_id=f"node:{n}",
                recipe=n,
                machine=choices[n].name,
                machines=machines[n],
                machines_exact=round(x[n] * (r.energy / choices[n].speed), 6),
                rate=round(rate[n], 9),
                outputs=outputs,
                inputs=inputs,
                energy=round(machines[n] * choices[n].energy, 3),
                category=r.category,
            )
        )
    nodes.sort(key=lambda z: z.node_id)

    # production / consumption per item
    prod: dict[str, list[tuple[str, float]]] = {}
    cons: dict[str, list[tuple[str, float]]] = {}
    for node in nodes:
        for item, amt in node.outputs.items():
            prod.setdefault(item, []).append((node.node_id, amt))
        for item, amt in node.inputs.items():
            cons.setdefault(item, []).append((node.node_id, amt))

    supplied = set(cfg.supplied)
    edges: list[PlanEdge] = []
    surplus: dict[str, float] = {}
    surplus_kind: dict[str, str] = {}
    surplus_mode: dict[str, str] = {}
    primary_by_recipe: dict[str, set[str]] = {}
    for n in names:
        if recipes[n].results:
            primary = max(recipes[n].results, key=lambda r: r.amount)
            primary_by_recipe.setdefault(primary.name, set()).add(n)
    all_items = sorted(set(prod) | set(cons) | set(cfg.targets) | supplied)
    for item in all_items:
        sum(a for _, a in prod.get(item, []))
        sum(a for _, a in cons.get(item, []))
        target = cfg.targets.get(item, 0.0)
        kind = "fluid" if item in reg.fluids else "item"
        # consumers draw from producers first, then supplied
        available = list(prod.get(item, []))
        available.sort()
        for sink_id, need in sorted(cons.get(item, [])):
            remaining = need
            for k in range(len(available)):
                src, amt = available[k]
                if amt <= 1e-12 or remaining <= 1e-12:
                    continue
                take = min(amt, remaining)
                edges.append(PlanEdge(item=item, kind=kind, source=src, sink=sink_id, rate=round(take, 9)))
                available[k] = (src, amt - take)
                remaining -= take
            if remaining > 1e-9:
                if item in supplied:
                    edges.append(PlanEdge(item=item, kind=kind, source=f"supplied:{item}", sink=sink_id,
                                          rate=round(remaining, 9)))
                else:
                    raise PlanError(f"mass balance deficit for '{item}' at {sink_id}: {remaining:.6g}")
        # target product
        if target > 0:
            remaining = target
            for k in range(len(available)):
                src, amt = available[k]
                if amt <= 1e-12 or remaining <= 1e-12:
                    continue
                take = min(amt, remaining)
                edges.append(PlanEdge(item=item, kind=kind, source=src, sink=f"product:{item}", rate=round(take, 9)))
                available[k] = (src, amt - take)
                remaining -= take
            if remaining > 1e-9:
                if item in supplied:
                    edges.append(PlanEdge(item=item, kind=kind, source=f"supplied:{item}",
                                          sink=f"product:{item}", rate=round(remaining, 9)))
                else:
                    raise PlanError(f"cannot meet target '{item}': short {remaining:.6g}")
        # surplus = leftover produced (byproduct)
        leftover = sum(a for _, a in available)
        if leftover > 1e-9:
            is_primary = item in primary_by_recipe and item not in reg.fluids
            skind = "rounding_surplus" if is_primary else "byproduct_surplus"
            mode = (cfg.surplus_mode if is_primary
                    else cfg.effective_byproduct_surplus_mode)
            surplus[item] = round(leftover, 9)
            surplus_kind[item] = skind
            surplus_mode[item] = mode
            sink = (f"sink:surplus:{item}" if mode == "sink"
                    else f"backpressure:{item}")
            for src, amt in available:
                if amt > 1e-9:
                    edges.append(PlanEdge(item=item, kind=kind, source=src,
                                          sink=sink, rate=round(amt, 9)))

    energy_total = sum(n.energy for n in nodes)
    supply_rates: dict[str, float] = {}
    for e in edges:
        if e.source.startswith("supplied:"):
            supply_rates[e.item] = round(supply_rates.get(e.item, 0.0) + e.rate, 9)

    produced_items = set(prod) | set(cfg.targets) | supplied
    values = _compute_values(cfg, reg, recipes, choices, x, duals, produced_items)

    warnings = []
    for item, amt in surplus.items():
        skind = surplus_kind.get(item, "rounding_surplus")
        mode = surplus_mode.get(item, "backpressure")
        if mode == "sink":
            msg = f"surplus {amt:.3g}/s of {item} (abstract sink)"
        else:
            msg = f"surplus {amt:.3g}/s of {item} fills the belt (backpressure)"
        warnings.append({
            "code": skind,
            "severity": "info",
            "item": item, "rate": amt, "mode": mode,
            "message": msg,
        })

    return Plan(
        config=config_to_dict(cfg),
        nodes=nodes,
        edges=sorted(edges, key=lambda e: (e.item, e.source, e.sink)),
        supplied=dict(sorted(supply_rates.items())),
        products={k: v for k, v in sorted(cfg.targets.items())},
        surplus=dict(sorted(surplus.items())),
        surplus_kind=dict(sorted(surplus_kind.items())),
        surplus_mode=dict(sorted(surplus_mode.items())),
        energy_total=round(energy_total, 3),
        values=values,
        warnings=warnings,
        status="optimal",
    )
