"""B1 regression for the through-input feed fix (gear block / copper row)."""
from __future__ import annotations

import tempfile

import pytest

from aitorio.config import load_config
from aitorio.pipeline import build_layout


def _build(registry, strict: bool):
    cfg = load_config("configs/B1.yaml")
    cfg.route.strict_feeds = strict
    return build_layout(cfg, registry, tempfile.mkdtemp(prefix="b1feeds_"),
                        method="sa", pareto_enabled=False)


@pytest.mark.slow
def test_b1_through_inputs_clean_in_gear_block(registry):
    result = _build(registry, strict=True)
    lay, rep, met = result["layout"], result["validation"], result["metrics"]

    # The documented user-visible region: the copper row + gear consumers.
    def in_region(tile) -> bool:
        return tile is not None and 7 <= tile[0] <= 22 and 13 <= tile[1] <= 22

    region_errors = [i for i in rep.issues
                     if i.severity == "error" and in_region(i.tile)]
    assert not region_errors, [(i.code, i.tile) for i in region_errors]

    # Copper row folded: no unfed copper stubs anywhere, and no straight exit
    # violations at all (all pairs are collinear with their direction).
    assert not [i for i in rep.issues
                if i.code == "stub_unfed" and i.message.startswith("input stub")
                and "copper-plate" in i.message]
    assert not [i for i in rep.issues if i.code == "underground_exit_not_straight"]

    # The gear-row splitter keeps a valid input/output (no splitter_no_input).
    splitter = [e for e in lay.entities if e.kind == "splitter"]
    assert splitter, "B1 should keep its gear-row splitter"
    assert not [i for i in rep.issues if i.code == "splitter_no_input"]
    assert not [i for i in rep.issues if i.code == "splitter_no_output"]

    # B1 got smaller (548 -> 539 belt tiles) and its bbox is unchanged.
    assert met.belt_tiles <= 548
    assert met.area_bbox <= 1560

    # Honest backlog: the rows that still need a lane-aware re-route.  The
    # pre-traced trunk/junction router (compact lanes fed from their ends,
    # reserved boxes) fixed the whole list, so it must stay empty.
    stub = sorted(tuple(i.tile) for i in rep.issues if i.code == "stub_unfed")
    assert stub == []
    intr = sorted(tuple(i.tile) for i in rep.issues
                  if i.code == "underground_entry_interrupts_belt")
    assert intr == []


@pytest.mark.slow
def test_b1_default_layout_passes_strict_verify(registry):
    result = _build(registry, strict=False)
    rep, met = result["validation"], result["metrics"]
    assert rep.errors == 0
    assert rep.warnings == 0
    assert met.area_bbox <= 1560
