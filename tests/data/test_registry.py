from __future__ import annotations


def test_fixture_small(fixture_dump):
    assert fixture_dump.stat().st_size < 2_000_000


def test_registry_prototypes(registry):
    for name in ["iron-plate", "copper-plate", "electronic-circuit", "copper-cable"]:
        assert name in registry.items
    for name in ["electronic-circuit", "copper-cable", "automation-science-pack", "logistic-science-pack"]:
        assert name in registry.recipes
    known = set(registry.machines) | set(registry.belts) | set(registry.inserters) | set(registry.poles) | set(registry.pipes)
    for name in ["assembling-machine-1", "transport-belt", "inserter", "small-electric-pole", "pipe"]:
        assert name in known
    assert registry.belts["transport-belt"].items_per_s == 15.0
    assert registry.machines["assembling-machine-1"].width == 3
    assert registry.machines["assembling-machine-1"].height == 3
    assert registry.machines["stone-furnace"].width == 2


def test_registry_referential_integrity(registry):
    from aitorio.data import check_registry

    problems = check_registry(registry)
    assert problems == []


def test_recipe_fields(registry):
    r = registry.recipes["electronic-circuit"]
    assert r.energy == 0.5
    assert {i.name for i in r.ingredients} == {"iron-plate", "copper-cable"}
    assert r.results[0].amount == 1
    cable = registry.recipes["copper-cable"]
    assert cable.results[0].amount == 2


def test_manifest_or_dump_hash(registry):
    assert registry.schema_version.startswith("aitorio/")
