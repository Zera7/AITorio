from __future__ import annotations

from aitorio.model import Entity
from aitorio.routing import assign_belt_shapes, belt_sprite_row


def test_straight_rows():
    assert belt_sprite_row("W", "E") == 0   # east
    assert belt_sprite_row("E", "W") == 1   # west
    assert belt_sprite_row("S", "N") == 2   # north
    assert belt_sprite_row("N", "S") == 3   # south


def test_all_eight_turns():
    expected = {
        ("E", "N"): 4, ("N", "E"): 5,
        ("W", "N"): 6, ("N", "W"): 7,
        ("S", "E"): 8, ("E", "S"): 9,
        ("S", "W"): 10, ("W", "S"): 11,
    }
    for (in_side, out_side), row in expected.items():
        assert belt_sprite_row(in_side, out_side) == row


def test_start_and_end_rows():
    # cap row keyed by the output side (starting_* at the back edge)
    assert belt_sprite_row(None, "S", outgoing=True) == 12   # starting_south
    assert belt_sprite_row(None, "W", outgoing=True) == 14   # starting_west
    assert belt_sprite_row(None, "N", outgoing=True) == 16   # starting_north
    assert belt_sprite_row(None, "E", outgoing=True) == 18   # starting_east
    # ending_* at the front edge
    assert belt_sprite_row("N", "S", outgoing=False) == 17   # ending_south
    assert belt_sprite_row("E", "W", outgoing=False) == 19   # ending_west
    assert belt_sprite_row("S", "N", outgoing=False) == 13   # ending_north
    assert belt_sprite_row("W", "E", outgoing=False) == 15   # ending_east


def test_ambiguous_falls_back_to_straight():
    assert belt_sprite_row("W", "N", ambiguous=True) == 2
    assert belt_sprite_row("E", "S", ambiguous=True) == 3


def _belt(x, y, direction, net="n", eid=None):
    return Entity(entity_id=eid or f"b{x}_{y}", name="transport-belt", kind="belt",
                  x=x, y=y, direction=direction, net_id=net)


def test_assign_corner_and_start():
    a = _belt(0, 0, 4)   # out east, no incoming -> start
    b = _belt(1, 0, 0)   # comes from west, out north -> west_to_north (6)
    c = _belt(1, -1, 0)  # outgoing neighbour for b (so b is a real curve)
    ents = [a, b, c]
    assign_belt_shapes(ents)
    assert a.sprite_row == 18 and a.shape == "start"
    assert b.sprite_row == 6 and b.shape == "curve"


def test_assign_end_and_straight():
    a = _belt(0, 0, 4)
    b = _belt(1, 0, 4)
    c = _belt(2, 0, 4)   # has incoming from west but no outgoing -> end
    assign_belt_shapes([a, b, c])
    assert b.sprite_row == 0 and b.shape == "straight"
    assert c.sprite_row == 15 and c.shape == "end"


def test_assign_t_junction_falls_back():
    center = _belt(1, 1, 4)       # out east
    west = _belt(0, 1, 4)         # incoming from west
    south = _belt(1, 2, 0)        # points north into center (extra branch)
    assign_belt_shapes([center, west, south])
    assert center.shape == "junction"
    assert center.sprite_row == 0  # straight east fallback


def test_belt_into_machine_is_straight_without_cap():
    from aitorio.model import Entity

    belt = _belt(0, 0, 4)
    machine = Entity(entity_id="m", name="assembling-machine-1", kind="machine",
                     x=1, y=0, width=1, height=1, electric=True)
    assign_belt_shapes([belt, machine])
    assert belt.shape == "straight"
    assert belt.sprite_row == 0  # body row, not a 12..19 cap


def test_svg_belt_body_and_cap(b0_build, tmp_path):
    from aitorio.render import render_svg

    path = render_svg(b0_build["layout"], tmp_path / "belts.svg")
    text = path.read_text(encoding="utf-8")
    belts = [e for e in b0_build["layout"].entities if e.kind == "belt"
             and not (e.extra or {}).get("underground")]
    caps = [e for e in belts if (e.sprite_row or 0) >= 12]
    assert text.count('data-belt-body="1"') == len(belts)
    assert caps and text.count('data-belt-cap="1"') == len(caps)
