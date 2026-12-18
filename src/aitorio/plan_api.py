"""Helpers for the plan-builder UI: options payload + validated config (WEB-09)."""
from __future__ import annotations

import re
from typing import Any

from .model import Registry

DEFAULT_WEIGHTS = {"alpha": 1.0, "beta": 1.0, "lambda_": 1.0}
SAFE_NAME = re.compile(r"[^A-Za-z0-9_-]+")


class PlanPayloadError(ValueError):
    pass


RAW_FLUIDS = {"water", "crude-oil", "steam"}


def is_raw(name: str, reg: Registry) -> bool:
    item = reg.items.get(name)
    if item is not None and item.minable:
        return True
    return name in RAW_FLUIDS and name not in reg.recipes


def recipes_for(item: str, reg: Registry) -> list[str]:
    return sorted(r.name for r in reg.recipes.values()
                  if any(res.name == item for res in r.results))


def canonical_recipe(item: str, reg: Registry, choice: str | None = None):
    names = recipes_for(item, reg)
    if not names:
        return None
    if choice and choice in names:
        return reg.recipes[choice]
    def key(name: str):
        r = reg.recipes[name]
        amount = max((res.amount for res in r.results if res.name == item), default=0.0)
        return (-amount, name)
    return reg.recipes[sorted(names, key=key)[0]]


def machine_for_recipe(recipe, machines: dict[str, str] | None, reg: Registry):
    if machines:
        chosen = machines.get(recipe.category)
        if chosen in reg.machines and recipe.category in reg.machines[chosen].categories:
            return reg.machines[chosen]
    candidates = [m for m in reg.machines.values() if recipe.category in m.categories]
    if not candidates:
        return None
    return max(candidates, key=lambda m: (m.crafting_speed, -m.width * m.height, m.name))


def _display(reg: Registry, name: str) -> str:
    return reg.display.get(f"item:{name}") or reg.display.get(f"fluid:{name}") or name


def _clean_targets(targets: dict[str, Any] | None, reg: Registry) -> dict[str, float]:
    clean_targets: dict[str, float] = {}
    for item, rate in (targets or {}).items():
        if item not in reg.items and item not in reg.fluids:
            raise PlanPayloadError(f"targets: unknown item/fluid '{item}'")
        try:
            value = float(rate)
        except (TypeError, ValueError) as exc:
            raise PlanPayloadError(f"targets.{item}: rate must be a number") from exc
        if value <= 0:
            raise PlanPayloadError(f"targets.{item}: rate must be > 0")
        clean_targets[item] = value
    if not clean_targets:
        raise PlanPayloadError("targets: at least one target product is required")
    return clean_targets


def frontier_payload(targets: dict[str, float], produced: list[str] | None, reg: Registry,
                     machines: dict[str, str] | None = None,
                     recipe_choices: dict[str, str] | None = None,
                     max_depth: int = 64, max_calls: int = 20000) -> dict[str, Any]:
    """Build a Helmod-like production frontier: flat unique nodes with rates and machines."""
    clean_targets = _clean_targets(targets, reg)

    produced_in = set(str(x) for x in (produced or []))
    for item in produced_in:
        if item not in reg.items and item not in reg.fluids:
            raise PlanPayloadError(f"produced: unknown item/fluid '{item}'")
    produced_set = produced_in | set(clean_targets)
    choices = recipe_choices or {}
    warnings: list[dict[str, Any]] = []

    agg: dict[str, dict[str, Any]] = {}
    order = 0
    calls = 0

    def node_for(item: str) -> dict[str, Any]:
        nonlocal order
        node = agg.get(item)
        if node is None:
            order += 1
            node = {
                "id": item, "display": _display(reg, item), "rate": 0.0, "depth": 0,
                "order": order, "produced": False, "import": True, "expandable": False,
                "recipe": None, "recipe_display": None, "recipes": [],
                "machine": None, "machine_display": None, "machines": 0.0,
                "crafts_per_s": 0.0, "parents": set(), "ancestors": set(),
                "children": [], "cycle": False, "raw": is_raw(item, reg),
            }
            canon = canonical_recipe(item, reg, choices.get(item))
            node["recipes"] = recipes_for(item, reg)
            if canon is not None:
                node["recipe"] = canon.name
                node["recipe_display"] = reg.display.get(f"recipe:{canon.name}", canon.name)
            agg[item] = node
        return node

    def walk(item: str, rate: float, depth: int, ancestors: set[str], parent: str | None) -> None:
        nonlocal calls
        calls += 1
        if calls > max_calls or depth > max_depth:
            return
        node = node_for(item)
        node["rate"] += rate
        if parent:
            node["parents"].add(parent)
        node["ancestors"] |= ancestors
        node["ancestors"].discard(item)
        # min depth
        if node["rate"] == rate:
            node["depth"] = depth
        else:
            node["depth"] = min(node["depth"], depth)

        in_cycle = item in ancestors
        can_produce = (not node["raw"]) and canonical_recipe(item, reg, choices.get(item)) is not None
        is_produced = item in produced_set and can_produce and not in_cycle
        node["cycle"] = node["cycle"] or in_cycle
        node["expandable"] = can_produce and not in_cycle
        if in_cycle and parent:
            warnings.append({"code": "cycle", "id": item,
                             "message": f"cycle detected at {item}"})
        if not is_produced:
            node["import"] = True
            if item in produced_set and not can_produce and not node["produced"]:
                code = "raw_forced_supplied" if node["raw"] else "no_recipe"
                warnings.append({"code": code, "id": item,
                                 "message": f"{item} forced to import ({code})"})
            return
        node["produced"] = True
        node["import"] = False
        recipe = canonical_recipe(item, reg, choices.get(item))
        assert recipe is not None
        node["recipe"] = recipe.name
        node["recipe_display"] = reg.display.get(f"recipe:{recipe.name}", recipe.name)
        node["recipes"] = recipes_for(item, reg)
        product_amount = max((res.amount for res in recipe.results if res.name == item), default=1.0) or 1.0
        crafts = rate / product_amount
        node["crafts_per_s"] = round(crafts, 6)
        machine = machine_for_recipe(recipe, machines, reg)
        if machine is not None:
            count = crafts * recipe.energy / machine.crafting_speed if machine.crafting_speed else 0.0
            node["machine"] = machine.name
            node["machine_display"] = reg.display.get(f"entity:{machine.name}", machine.name)
            node["machines"] = round(count, 3)
        children: set[str] = set()
        for ing in recipe.ingredients:
            child_rate = rate * ing.amount / product_amount
            children.add(ing.name)
            walk(ing.name, child_rate, depth + 1, ancestors | {item}, item)
        node["children"] = sorted(children)

    for target in sorted(clean_targets):
        walk(target, clean_targets[target], 0, set(), None)

    effective: set[str] = set()
    for item in produced_set:
        node = agg.get(item)
        if node and node["produced"] and not node["raw"]:
            effective.add(item)

    supplied = sorted(set(agg) - effective)
    allowed: set[str] = set()
    for item in effective:
        allowed |= set(recipes_for(item, reg))
        if len(recipes_for(item, reg)) > 1:
            warnings.append({"code": "multiple_recipes", "id": item,
                             "message": f"{item} has multiple recipes"})
    nodes = []
    for node in sorted(agg.values(), key=lambda z: z["order"]):
        nd = dict(node)
        nd["parents"] = sorted(nd["parents"])
        nd["ancestors"] = sorted(nd["ancestors"])
        nd["rate"] = round(nd["rate"], 6)
        nodes.append(nd)
    return {
        "nodes": nodes,
        "roots": sorted(clean_targets),
        "produced": sorted(effective),
        "supplied": supplied,
        "allowed_recipes": sorted(allowed),
        "warnings": warnings,
    }


def safe_name(name: str) -> str:
    n = SAFE_NAME.sub("_", (name or "plan").strip())
    n = n.strip("._-")
    return n[:48] or "plan"


def allowed_recipes_for(tech_names: list[str], manual: list[str], reg: Registry) -> list[str]:
    """Union of manual recipes and technology unlock-recipe effects, intersected with the registry."""
    selected: set[str] = set()
    for name in manual or []:
        if name not in reg.recipes:
            raise PlanPayloadError(f"unknown recipe '{name}'")
        selected.add(name)
    for tech_name in tech_names or []:
        tech = reg.technologies.get(tech_name)
        if tech is None:
            raise PlanPayloadError(f"unknown technology '{tech_name}'")
        selected |= {r for r in tech.unlocks if r in reg.recipes}
    return sorted(selected)


def options_payload(reg: Registry, current: dict[str, Any] | None = None) -> dict[str, Any]:
    disp = reg.display

    def d(kind: str, name: str) -> str:
        return disp.get(f"{kind}:{name}", name)

    items = [
        {"id": name, "name": name, "display": d("item", name), "type": "item",
         "minable": it.minable, "stack_size": it.stack_size,
         "icon": f"/api/icons/{name}"}
        for name, it in sorted(reg.items.items()) if not it.hidden
    ]
    fluids = [
        {"id": name, "name": name, "display": d("fluid", name), "type": "fluid",
         "icon": f"/api/icons/{name}"}
        for name, fl in sorted(reg.fluids.items()) if not fl.hidden
    ]
    recipes = []
    for name, r in sorted(reg.recipes.items()):
        machine_names = sorted(m.name for m in reg.machines.values() if r.category in m.categories)
        if not machine_names:
            continue
        recipes.append({"id": name, "name": name, "display": d("recipe", name),
                        "category": r.category, "machines": machine_names})
    technologies = []
    for name, t in sorted(reg.technologies.items()):
        if not t.unlocks:
            continue
        technologies.append({
            "id": name, "name": name, "display": d("technology", name),
            "prerequisites": t.prerequisites, "unlocks": t.unlocks,
            "science_packs": t.science_packs, "unit_count": t.unit_count, "tier": t.tier,
        })
    technologies.sort(key=lambda z: (z["tier"], z["name"]))
    machines = {
        name: {"id": name, "display": d("entity", name), "type": m.type,
               "width": m.width, "height": m.height,
               "categories": m.categories, "crafting_speed": m.crafting_speed,
               "energy_usage": m.energy_usage}
        for name, m in sorted(reg.machines.items())
    }
    categories: dict[str, set[str]] = {}
    for r in reg.recipes.values():
        for m in reg.machines.values():
            if r.category in m.categories:
                categories.setdefault(r.category, set()).add(m.name)
    inserter_choices = []
    for n in sorted(reg.inserters):
        tier = reg.inserters[n]
        inserter_choices.append({
            "id": n, "display": d("entity", n),
            "reach": tier.reach, "items_per_s": tier.items_per_s,
            "stack_size": tier.stack_size,
        })
    tiers = {
        "belts": [{"id": n, "display": d("entity", n)} for n in sorted(reg.belts)],
        "inserters": inserter_choices,
        "poles": [{"id": n, "display": d("entity", n)} for n in sorted(reg.poles)],
        "pipes": [{"id": n, "display": d("entity", n)} for n in sorted(reg.pipes)],
    }
    default_machines: dict[str, str] = {}
    for c, ms in categories.items():
        if not ms:
            continue
        if "assembling-machine-3" in ms:
            default_machines[c] = "assembling-machine-3"
        else:
            default_machines[c] = min(
                ms, key=lambda name: (
                    -reg.machines[name].crafting_speed,
                    reg.machines[name].width * reg.machines[name].height,
                    name,
                ))
    default_inserters: list[str] = []
    for name in ("fast-inserter", "long-handed-inserter", "stack-inserter"):
        if name in reg.inserters:
            default_inserters.append(name)
    if "stack-inserter" not in reg.inserters and "bulk-inserter" in reg.inserters:
        default_inserters.append("bulk-inserter")
    if not default_inserters:
        fallback = "fast-inserter" if "fast-inserter" in reg.inserters else (
            "inserter" if "inserter" in reg.inserters else (
                sorted(reg.inserters)[0] if reg.inserters else "inserter"))
        default_inserters = [fallback]
    produced_items: list[str] = []
    if current:
        supplied = set(current.get("supplied") or [])
        targets = set((current.get("targets") or {}).keys())
        for recipe_name in sorted(current.get("allowed_recipes") or []):
            recipe = reg.recipes.get(recipe_name)
            if recipe is None:
                continue
            for result in recipe.results:
                if (result.type == "item" and result.name in reg.items
                        and result.name not in supplied and result.name not in targets
                        and result.name not in produced_items):
                    produced_items.append(result.name)
    return {
        "items": items,
        "fluids": fluids,
        "recipes": recipes,
        "technologies": technologies,
        "machines": machines,
        "tiers": tiers,
        "categories": [{"id": c, "category": c, "display": d("category", c),
                        "machines": sorted(ms)} for c, ms in sorted(categories.items())],
        "current": current or {},
        "produced": sorted(produced_items),
        "defaults": {
            "seed": 1234,
            "weights": dict(DEFAULT_WEIGHTS),
            "machines": default_machines,
            "inserter_max": "fast-inserter" if "fast-inserter" in reg.inserters else "inserter",
            "inserter_types": list(default_inserters),
            "inserter_priority": [],
            "inserter_capacity_bonus": 0,
            "bulk_inserter_capacity_bonus": 0,
            "pole_max": "substation" if "substation" in reg.poles else "small-electric-pole",
            "pole_types": ["substation"] if "substation" in reg.poles else ["small-electric-pole"],
        },
    }


def config_from_payload(payload: dict[str, Any], reg: Registry) -> dict[str, Any]:
    name = safe_name(str(payload.get("name", "plan")))
    targets = payload.get("targets") or {}
    if not isinstance(targets, dict) or not targets:
        raise PlanPayloadError("targets: at least one target product is required")
    clean_targets = _clean_targets(targets, reg)

    machines: dict[str, str] = {}
    for category, machine in (payload.get("machines") or {}).items():
        if machine not in reg.machines:
            raise PlanPayloadError(f"machines.{category}: unknown machine '{machine}'")
        if category not in reg.machines[machine].categories:
            raise PlanPayloadError(f"machines.{category}: '{machine}' cannot craft category '{category}'")
        machines[str(category)] = str(machine)

    techs: list[str] = []
    if "produced" in payload or payload.get("mode") == "frontier":
        frontier = frontier_payload(
            clean_targets, [str(x) for x in (payload.get("produced") or [])], reg,
            machines=machines, recipe_choices=payload.get("recipe_choices") or {},
        )
        supplied = frontier["supplied"]
        allowed: list[str] | None = frontier["allowed_recipes"]
        if not allowed:
            raise PlanPayloadError("frontier: selected targets unlock no craftable recipes")
        bad_targets = sorted(set(clean_targets) & set(supplied))
        if bad_targets:
            raise PlanPayloadError(
                f"targets: {bad_targets} are raw/imported and cannot be produced")
    else:
        supplied = []
        for item in payload.get("supplied") or []:
            if item not in reg.items and item not in reg.fluids:
                raise PlanPayloadError(f"supplied: unknown item/fluid '{item}'")
            supplied.append(item)
        techs = [str(t) for t in (payload.get("technologies") or [])]
        manual = [str(r) for r in (payload.get("allowed_recipes") or [])]
        if techs or manual:
            allowed = allowed_recipes_for(techs, manual, reg)
            if not allowed:
                raise PlanPayloadError("selection unlocks no craftable recipes")
        else:
            allowed = None  # no manual/tech selection -> all craftable recipes (like CLI)

    tiers_in = payload.get("tiers") or {}
    raw_poles = tiers_in.get("pole_types")
    default_pole = "substation" if "substation" in reg.poles else "small-electric-pole"
    if raw_poles is None:
        pole_types = [str(tiers_in.get("pole_max") or default_pole)]
    else:
        pole_types = [str(x) for x in raw_poles]
        if not pole_types:
            pole_types = [str(tiers_in.get("pole_max") or default_pole)]
    for pole in pole_types:
        if pole not in reg.poles:
            raise PlanPayloadError(f"tiers.pole_types: unknown pole '{pole}'")
    pole_max = str(tiers_in.get("pole_max") or pole_types[0])
    if pole_max not in reg.poles:
        pole_max = pole_types[0]
    default_inserter = "fast-inserter" if "fast-inserter" in reg.inserters else "inserter"
    try:
        capacity_bonus = int(tiers_in.get("inserter_capacity_bonus") or 0)
        bulk_capacity_bonus = int(tiers_in.get("bulk_inserter_capacity_bonus") or 0)
    except (TypeError, ValueError) as exc:
        raise PlanPayloadError(
            "tiers.inserter_capacity_bonus / bulk_inserter_capacity_bonus: "
            "must be non-negative integers") from exc
    if capacity_bonus < 0 or bulk_capacity_bonus < 0:
        raise PlanPayloadError(
            "tiers.inserter_capacity_bonus / bulk_inserter_capacity_bonus: "
            "must be non-negative integers")
    tiers = {
        "belt_max": tiers_in.get("belt_max") or "transport-belt",
        "inserter_max": tiers_in.get("inserter_max") or default_inserter,
        "inserter_capacity_bonus": capacity_bonus,
        "bulk_inserter_capacity_bonus": bulk_capacity_bonus,
        "pole_max": pole_max,
        "pole_types": pole_types,
        "pipe_max": tiers_in.get("pipe_max") or "pipe",
    }
    raw_inserter_types = tiers_in.get("inserter_types")
    if raw_inserter_types is not None:
        if not isinstance(raw_inserter_types, list):
            raise PlanPayloadError("tiers.inserter_types: must be a list of inserter names")
        clean_types: list[str] = []
        for value in raw_inserter_types:
            name = str(value)
            if name not in reg.inserters:
                raise PlanPayloadError(
                    f"tiers.inserter_types: unknown inserter '{name}'")
            if name not in clean_types:
                clean_types.append(name)
        if not clean_types:
            raise PlanPayloadError(
                "tiers.inserter_types: at least one inserter type is required")
        tiers["inserter_types"] = clean_types
    raw_priority = tiers_in.get("inserter_priority")
    if raw_priority is not None:
        if not isinstance(raw_priority, list):
            raise PlanPayloadError(
                "tiers.inserter_priority: must be a list of inserter names")
        clean_priority: list[str] = []
        for value in raw_priority:
            name = str(value)
            if name not in reg.inserters:
                raise PlanPayloadError(
                    f"tiers.inserter_priority: unknown inserter '{name}'")
            if name not in clean_priority:
                clean_priority.append(name)
        tiers["inserter_priority"] = clean_priority
    if tiers["belt_max"] not in reg.belts:
        raise PlanPayloadError(f"tiers.belt_max: unknown belt '{tiers['belt_max']}'")
    if tiers["inserter_max"] not in reg.inserters:
        raise PlanPayloadError(f"tiers.inserter_max: unknown inserter '{tiers['inserter_max']}'")
    if tiers["pipe_max"] not in reg.pipes:
        raise PlanPayloadError(f"tiers.pipe_max: unknown pipe '{tiers['pipe_max']}'")

    weights = dict(DEFAULT_WEIGHTS)
    weights.update({k: float(v) for k, v in (payload.get("weights") or {}).items()
                    if k in DEFAULT_WEIGHTS})
    try:
        seed = int(payload.get("seed", 1234))
    except (TypeError, ValueError) as exc:
        raise PlanPayloadError("seed: must be an integer") from exc

    surplus_mode = str(payload.get("surplus_mode") or "backpressure")
    if surplus_mode not in ("backpressure", "sink"):
        raise PlanPayloadError("surplus_mode: must be 'backpressure' or 'sink'")
    byproduct_mode = str(payload.get("byproduct_surplus_mode") or "sink")
    if byproduct_mode not in ("backpressure", "sink"):
        raise PlanPayloadError("byproduct_surplus_mode: must be 'backpressure' or 'sink'")
    return {
        "name": name,
        "targets": clean_targets,
        "supplied": sorted(set(supplied)),
        "allowed_recipes": allowed,
        "technologies": techs,
        "machines": machines,
        "tiers": tiers,
        "weights": weights,
        "seed": seed,
        "allow_abstract_sink": bool(payload.get("allow_abstract_sink", True)),
        "surplus_mode": surplus_mode,
        "byproduct_surplus_mode": byproduct_mode,
        "place": {"gap": 3, "margin": 4, "sa_iterations": 4000, "sa_restarts": 1,
                  "max_block_machines": 10, "compact": True,
                  "pareto_lambdas": [0.1, 1.0, 4.0, 10.0]},
        "route": {"pipe_capacity": 1200.0, "pump_every": 20, "allow_underground": True},
    }
