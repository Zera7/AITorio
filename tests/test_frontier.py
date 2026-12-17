from __future__ import annotations

import pytest

from aitorio.config import Config, TierConfig
from aitorio.model import (
    BeltTier,
    Ingredient,
    InserterTier,
    Item,
    Machine,
    PipeTier,
    PoleTier,
    Recipe,
    Registry,
)
from aitorio.plan_api import PlanPayloadError, config_from_payload, frontier_payload


def _recipe(name, ings, results, energy=1.0, category="crafting"):
    return Recipe(
        name=name, category=category, categories=[category],
        ingredients=[Ingredient(type="item", name=n, amount=a) for n, a in ings],
        results=[Ingredient(type="item", name=n, amount=a) for n, a in results],
        energy=energy,
    )


def _registry(recipes, items=None, fluids=None):
    names = set(items or [])
    for r in recipes:
        for ing in r.ingredients + r.results:
            names.add(ing.name)
    items_d = {n: Item(name=n, minable=(n == "iron-ore")) for n in names}
    return Registry(
        items=items_d,
        fluids={n: fluids[n] for n in (fluids or {})},
        recipes={r.name: r for r in recipes},
        machines={
            "assembling-machine-3": Machine(name="assembling-machine-3", categories=["crafting"],
                                            crafting_speed=1.25, energy_usage=375000, width=3, height=3),
            "assembling-machine-1": Machine(name="assembling-machine-1", categories=["crafting"],
                                            crafting_speed=0.5, energy_usage=75000, width=3, height=3),
        },
        belts={"transport-belt": BeltTier(name="transport-belt")},
        inserters={"inserter": InserterTier(name="inserter")},
        pipes={"pipe": PipeTier(name="pipe")},
        poles={
            "small-electric-pole": PoleTier(name="small-electric-pole", supply_area=2.5, wire_reach=7.5),
            "medium-electric-pole": PoleTier(name="medium-electric-pole", supply_area=3.5, wire_reach=9),
            "big-electric-pole": PoleTier(name="big-electric-pole", supply_area=2, wire_reach=32, width=2, height=2),
            "substation": PoleTier(name="substation", supply_area=9, wire_reach=18, width=2, height=2),
        },
        display={},
    )


PROCESSING = [
    _recipe("processing-unit", [("electronic-circuit", 20), ("advanced-circuit", 2),
                               ("sulfuric-acid", 5)], [("processing-unit", 1)]),
    _recipe("electronic-circuit", [("copper-cable", 3), ("iron-plate", 1)],
            [("electronic-circuit", 1)], energy=0.5),
]


def test_frontier_processing_unit_direct_ingredients():
    reg = _registry(PROCESSING)
    fr = frontier_payload({"processing-unit": 1.0}, [], reg,
                          machines={"crafting": "assembling-machine-3"})
    ids = {n["id"] for n in fr["nodes"]}
    child_ids = set(fr["nodes"][0]["children"])
    assert child_ids == {"electronic-circuit", "advanced-circuit", "sulfuric-acid"}
    assert ids == {"processing-unit", "electronic-circuit", "advanced-circuit", "sulfuric-acid"}
    assert fr["produced"] == ["processing-unit"]
    assert set(fr["supplied"]) == {"electronic-circuit", "advanced-circuit", "sulfuric-acid"}
    rates = {n["id"]: n["rate"] for n in fr["nodes"]}
    assert rates["electronic-circuit"] == 20.0
    assert rates["advanced-circuit"] == 2.0
    assert rates["sulfuric-acid"] == 5.0
    root = fr["nodes"][0]
    assert root["machines"] == pytest.approx(1 * 1.0 / 1.25)
    assert root["machine"] == "assembling-machine-3"


def test_frontier_expand_electronic_circuit():
    reg = _registry(PROCESSING)
    fr = frontier_payload({"processing-unit": 1.0}, ["electronic-circuit"], reg,
                          machines={"crafting": "assembling-machine-3"})
    by_id = {n["id"]: n for n in fr["nodes"]}
    assert by_id["electronic-circuit"]["produced"] is True
    assert by_id["electronic-circuit"]["children"] == ["copper-cable", "iron-plate"]
    assert by_id["copper-cable"]["rate"] == pytest.approx(60.0)
    assert by_id["iron-plate"]["rate"] == pytest.approx(20.0)
    assert by_id["electronic-circuit"]["machines"] == pytest.approx(20 * 0.5 / 1.25)
    assert set(fr["produced"]) == {"processing-unit", "electronic-circuit"}
    assert set(fr["supplied"]) == {"advanced-circuit", "sulfuric-acid", "copper-cable", "iron-plate"}


def test_frontier_aggregates_rates_from_two_parents():
    reg = _registry([
        _recipe("a", [("x", 2)], [("a", 1)]),
        _recipe("c", [("x", 3)], [("c", 1)]),
    ])
    fr = frontier_payload({"a": 1.0, "c": 1.0}, ["a", "c"], reg)
    by_id = {n["id"]: n for n in fr["nodes"]}
    assert by_id["x"]["rate"] == pytest.approx(5.0)
    assert by_id["x"]["parents"] == ["a", "c"]


def test_frontier_cycle_terminates():
    reg = _registry([
        _recipe("a", [("b", 1)], [("a", 1)]),
        _recipe("b", [("a", 1)], [("b", 1)]),
    ])
    fr = frontier_payload({"a": 1.0}, ["a", "b"], reg)
    by_id = {n["id"]: n for n in fr["nodes"]}
    assert "a" in by_id and "b" in by_id
    assert by_id["a"]["cycle"] or by_id["b"]["cycle"]
    assert any(w["code"] == "cycle" for w in fr["warnings"])


def test_frontier_raw_is_always_supplied():
    reg = _registry([_recipe("plate", [("iron-ore", 1)], [("plate", 1)])])
    fr = frontier_payload({"plate": 1.0}, ["plate", "iron-ore"], reg)
    by_id = {n["id"]: n for n in fr["nodes"]}
    assert by_id["iron-ore"]["import"] is True
    assert by_id["iron-ore"]["expandable"] is False
    assert by_id["iron-ore"]["raw"] is True
    assert "iron-ore" in fr["supplied"]
    assert any(w["code"] in ("raw_forced_supplied", "no_recipe") for w in fr["warnings"])


def test_config_from_frontier():
    reg = _registry(PROCESSING)
    cfg = config_from_payload({
        "name": "front", "targets": {"processing-unit": 1.0},
        "produced": ["electronic-circuit"],
        "machines": {"crafting": "assembling-machine-3"},
        "tiers": {"belt_max": "transport-belt", "inserter_max": "inserter",
                  "pole_types": ["medium-electric-pole", "substation"]},
        "weights": {"alpha": 1, "beta": 1, "lambda_": 1}, "seed": 1234,
    }, reg)
    assert set(cfg["supplied"]) == {"advanced-circuit", "sulfuric-acid", "copper-cable", "iron-plate"}
    assert set(cfg["allowed_recipes"]) == {"processing-unit", "electronic-circuit"}
    assert cfg["tiers"]["pole_types"] == ["medium-electric-pole", "substation"]
    # pipe_max is optional and gets a default
    assert cfg["tiers"]["pipe_max"] == "pipe"


def test_config_target_raw_rejected():
    reg = _registry([_recipe("plate", [("iron-ore", 1)], [("plate", 1)])])
    with pytest.raises(PlanPayloadError):
        config_from_payload({"name": "raw", "targets": {"iron-ore": 1.0}, "produced": []}, reg)


def test_pole_types_selection_prefers_largest_area():
    from aitorio.model import Entity
    from aitorio.routing import place_power

    reg = _registry([_recipe("a", [("x", 1)], [("a", 1)])])
    cfg = Config(targets={"a": 1.0}, tiers=TierConfig(
        pole_types=["medium-electric-pole", "substation"]))
    machine = Entity(entity_id="m", name="assembling-machine-3", kind="machine", x=5, y=5,
                     width=3, height=3, electric=True)
    poles, _wires, _rep = place_power([machine], cfg, reg, set())
    assert poles and poles[0].name == "substation"


def test_legacy_config_still_works(b0_cfg, registry):
    from aitorio.lp import build_plan

    plan = build_plan(b0_cfg, registry)
    assert plan.nodes
