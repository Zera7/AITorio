from __future__ import annotations

import pytest

from aitorio.plan_api import PlanPayloadError, allowed_recipes_for


def test_technologies_parsed(registry):
    assert registry.technologies
    elec = registry.technologies["electronics"]
    assert "electronic-circuit" in elec.unlocks
    chem = registry.technologies["chemical-science-pack"]
    assert chem.tier >= 2
    assert "automation-science-pack" in chem.science_packs


def test_allowed_recipes_union(registry):
    techs = allowed_recipes_for(["electronics"], [], registry)
    assert "electronic-circuit" in techs and "copper-cable" in techs
    both = allowed_recipes_for(["electronics"], ["transport-belt"], registry)
    assert set(techs) <= set(both)
    assert "transport-belt" in both


def test_unknown_technology(registry):
    with pytest.raises(PlanPayloadError):
        allowed_recipes_for(["does-not-exist"], [], registry)
