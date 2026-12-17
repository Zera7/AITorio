from __future__ import annotations

import pytest

from aitorio.lp import build_plan


def test_b1_plan(b1_cfg, registry):
    plan = build_plan(b1_cfg, registry)
    by = {n.recipe: n for n in plan.nodes}
    assert by["automation-science-pack"].machines >= 10
    assert by["logistic-science-pack"].machines >= 12
    assert plan.products["automation-science-pack"] == 1.0
    assert plan.products["logistic-science-pack"] == 1.0
    # supplied plates feed the chain
    assert "iron-plate" in plan.supplied and "copper-plate" in plan.supplied


@pytest.mark.slow
def test_b1_placement_improves(b1_cfg, registry):
    from aitorio.blocks import build_blocks
    from aitorio.placement import anneal, naive_placement

    plan = build_plan(b1_cfg, registry)
    blocks = build_blocks(plan, registry, b1_cfg)
    naive = naive_placement(blocks, plan, b1_cfg)
    refs = naive._refs  # type: ignore[attr-defined]
    _, j_sa = anneal(blocks, plan, b1_cfg, b1_cfg.lam, refs, b1_cfg.seed)
    improvement = (naive.cost - j_sa) / naive.cost
    assert improvement >= 0.20, f"SA improvement {improvement:.1%} < 20%"
