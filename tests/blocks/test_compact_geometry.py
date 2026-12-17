"""Compact port geometry (docs/03 IT-09): margin 1, no stub, port in the gap."""
from __future__ import annotations

from aitorio.blocks import make_compact_row_template
from aitorio.model import Machine, Recipe

RECIPE = Recipe(name="iron-gear-wheel", ingredients=[], results=[])
MACHINE = Machine(name="assembling-machine-1", width=3, height=3)


def _tpl(count=3, split=False):
    return make_compact_row_template(
        MACHINE, RECIPE, ["copper-plate", "iron-gear-wheel"], ["automation-science-pack"],
        "transport-belt", "inserter", "long-handed-inserter", count, split)


def test_compact_bbox_margin_one():
    tpl = _tpl(count=3)
    assert (tpl.width, tpl.height) == (3 * 3 + 2, 3 + 2)  # W*count+2, H+2
    machines = [e for e in tpl.entities if e.kind == "machine"]
    assert machines and (machines[0].x, machines[0].y) == (1, 1)


def test_compact_has_no_stub_belt():
    tpl = _tpl()
    assert not [e for e in tpl.entities
                if e.kind == "belt" and str(e.extra.get("role") or "").endswith("_stub")]


def test_compact_ports_in_gap():
    tpl = _tpl(count=1)
    # every port is outside the machine bbox (a gap tile), not a stub inside it
    assert tpl.ports
    for p in tpl.ports:
        inside = 1 <= p.x <= 1 + 3 - 1 and 1 <= p.y <= 1 + 3 - 1
        assert not inside, p


def test_compact_inserters_on_boundary():
    tpl = _tpl(count=3)
    for e in tpl.entities:
        if e.kind != "inserter":
            continue
        assert e.y in (0, 3 + 1), e  # N edge y=0 or S edge y=H+1


def test_long_handed_second_lane_distance_two():
    # two inputs on the same side without split -> second flow uses long-handed
    tpl = make_compact_row_template(
        MACHINE, RECIPE, ["copper-plate", "iron-gear-wheel"], [],
        "transport-belt", "inserter", "long-handed-inserter", 1, False)
    lh = [e for e in tpl.entities if e.name == "long-handed-inserter"]
    basic = [e for e in tpl.entities if e.name == "inserter"]
    assert lh and basic
    for e in lh:
        assert e.extra["pickup_distance"] == 2 or e.extra["drop_distance"] == 2
    for e in basic:
        assert e.extra["pickup_distance"] == 1 and e.extra["drop_distance"] == 1
