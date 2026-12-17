from __future__ import annotations

import pytest

from aitorio.inserter_rates import inserter_rate, required_inserters
from aitorio.validate import validate_layout


def test_basic_inserter_count_from_b0_recipe(registry):
    rate = inserter_rate(registry, "inserter")
    recipe = registry.recipes["electronic-circuit"]
    cable = next(line for line in recipe.ingredients if line.name == "copper-cable")
    assert rate == pytest.approx(0.84)
    assert cable.amount == 3
    assert required_inserters(cable.amount, rate) == 4
    assert required_inserters(1, rate) == 2


@pytest.mark.parametrize("cable_arms, expected", [(1, 0.28), (4, 1.0)])
def test_b0_transfer_capacity_with_the_same_connected_belts(b0_build, cable_arms, expected):
    layout = b0_build["layout"].model_copy(deep=True)
    arms = [e for e in layout.entities if e.block_id == "blk:electronic-circuit:0"
            and e.kind == "inserter" and e.item == "copper-cable"]
    assert len(arms) == 4
    surplus_arms = {e.entity_id for e in arms[:-cable_arms]} if cable_arms < len(arms) else set()
    layout.entities = [e for e in layout.entities if e.entity_id not in surplus_arms]
    report = validate_layout(layout, b0_build["plan"], layout.blocks, b0_build["registry"])
    throughput = next(check for check in report.checks if check["name"] == "inserter_throughput")
    assert throughput["target_fraction"] == pytest.approx(expected)
    assert not any(issue.code in {"belt_disconnected", "flow_unreachable_sink"} for issue in report.issues)
    if cable_arms == 1:
        issue = next(issue for issue in report.issues if issue.code == "inserter_throughput"
                     and "input copper-cable" in issue.message)
        assert issue.severity == "error"
        assert "requires 3/s, available 0.84/s" in issue.message
        assert issue.tile is not None
    else:
        assert report.errors == report.warnings == 0
