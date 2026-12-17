"""Long-handed inserter distance (compact-port IT-10).

A long-handed inserter reaches exactly 2 tiles; basic/fast/bulk/stack reach 1.
The model carries pickup_distance/drop_distance and the validator must (a) find
the belt 2 tiles away for long-handed and (b) reject a distance that does not
match the prototype reach.
"""
from __future__ import annotations

from aitorio.model import BeltTier, Entity, InserterTier, Layout, Plan, Registry
from aitorio.validate import validate_layout

DIRS = {0: (0, -1), 4: (1, 0), 8: (0, 1), 12: (-1, 0)}


def _reg(inserter_reach: float) -> Registry:
    return Registry(
        belts={"transport-belt": BeltTier(name="transport-belt", underground_max=4)},
        inserters={"inserter": InserterTier(name="inserter", reach=1.0,
                                            items_per_s=0.84),
                   "long-handed-inserter": InserterTier(
                       name="long-handed-inserter", reach=inserter_reach,
                       items_per_s=1.2)},
    )


def _layout(entities: list[Entity]) -> Layout:
    return Layout(config={"route": {"strict_feeds": False}}, entities=entities)


def _belt(x: int, y: int) -> Entity:
    return Entity(entity_id=f"belt:{x}:{y}", name="transport-belt", kind="belt",
                  x=x, y=y, direction=4, item="iron-plate", net_id="net:iron-plate")


def _codes(rep):
    return {i.code for i in rep.issues if i.severity == "error"}


def test_long_handed_picks_two_tiles_all_sides():
    reg = _reg(2.0)
    for d, (dx, dy) in DIRS.items():
        ins = Entity(entity_id=f"lh:{d}", name="long-handed-inserter", kind="inserter",
                     x=5, y=5, direction=d, pickup_direction=d, drop_direction=d,
                     pickup_distance=2, drop_distance=2,
                     extra={"role": "input", "item": "iron-plate"})
        belt = _belt(5 + 2 * dx, 5 + 2 * dy)
        rep = validate_layout(_layout([ins, belt]), Plan(), [], reg)
        codes = _codes(rep)
        assert "inserter_belt_target" not in codes, (d, rep.issues)
        assert "inserter_distance_mismatch" not in codes


def test_basic_with_distance_two_is_rejected():
    reg = _reg(1.0)
    ins = Entity(entity_id="b", name="inserter", kind="inserter", x=5, y=5,
                 direction=0, pickup_direction=0, drop_direction=0,
                 pickup_distance=2, drop_distance=2,
                 extra={"role": "input", "item": "iron-plate"})
    rep = validate_layout(_layout([ins, _belt(5, 3)]), Plan(), [], reg)
    assert "inserter_distance_mismatch" in _codes(rep)


def test_long_handed_distance_one_is_rejected():
    reg = _reg(2.0)
    ins = Entity(entity_id="lh", name="long-handed-inserter", kind="inserter",
                 x=5, y=5, direction=0, pickup_direction=0, drop_direction=0,
                 pickup_distance=1, drop_distance=1,
                 extra={"role": "input", "item": "iron-plate"})
    rep = validate_layout(_layout([ins, _belt(5, 4)]), Plan(), [], reg)
    assert "inserter_distance_mismatch" in _codes(rep)
