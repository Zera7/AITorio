from __future__ import annotations

from aitorio.lp import build_plan


def test_b0_machine_counts(b0_cfg, registry):
    plan = build_plan(b0_cfg, registry)
    by_recipe = {n.recipe: n for n in plan.nodes}
    # 1 electronic-circuit/s with assembler-1: 1 circuit machine, 2 cable machines
    assert by_recipe["electronic-circuit"].machines == 1
    assert by_recipe["copper-cable"].machines == 2
    assert by_recipe["electronic-circuit"].rate >= 1.0 - 1e-9


def test_b0_mass_balance(b0_cfg, registry):
    plan = build_plan(b0_cfg, registry)
    prod = {}
    cons = {}
    for n in plan.nodes:
        for item, amt in n.outputs.items():
            prod[item] = prod.get(item, 0.0) + amt
        for item, amt in n.inputs.items():
            cons[item] = cons.get(item, 0.0) + amt
    for item in prod:
        if item in plan.supplied:
            continue
        assert prod[item] + 1e-6 >= cons.get(item, 0.0)
    assert plan.products["electronic-circuit"] == 1.0


def test_b0_values_present(b0_cfg, registry):
    plan = build_plan(b0_cfg, registry)
    for item in ["iron-plate", "copper-plate", "copper-cable", "electronic-circuit"]:
        assert item in plan.values
        assert plan.values[item] > 0


def test_b0_energy_positive(b0_cfg, registry):
    plan = build_plan(b0_cfg, registry)
    assert plan.energy_total > 0
