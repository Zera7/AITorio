"""Directed feed / underground-geometry validations (P0-P2).

These tests exercise the strict-feed checks introduced for B1: consumer stubs
must be front-fed, an underground output is always a straight exit, and a
tunnel input must not sit in (or under) another belt line.  The checks are
gated by ``route.strict_feeds`` so legacy benchmark artifacts stay identical.
"""
from __future__ import annotations

import tempfile
from pathlib import Path
from types import SimpleNamespace

from aitorio.model import BeltTier, Entity, Layout, Net, Plan, Port, PortRef, Registry
from aitorio.routing import fold_through_inputs
from aitorio.validate import validate_layout


def _reg() -> Registry:
    return Registry(belts={"transport-belt": BeltTier(
        name="transport-belt", speed=0.03125, items_per_s=15.0, underground_max=4)})


def _strict_layout(belts: list[Entity], strict: bool = True) -> Layout:
    return Layout(config={"route": {"strict_feeds": strict}}, entities=belts)


def _belt(x: int, y: int, d: int, item: str = "iron-plate",
          net: str = "net:iron-plate", **extra) -> Entity:
    return Entity(entity_id=f"belt:{net}:{x}:{y}", name="transport-belt", kind="belt",
                  x=x, y=y, direction=d, item=item, net_id=net, extra=extra)


def _codes(layout: Layout) -> list[tuple[str, str]]:
    rep = validate_layout(layout, Plan(), [], _reg())
    return [(i.severity, i.code) for i in rep.issues]


# ---------------------------------------------------------------------------
# stub_unfed
# ---------------------------------------------------------------------------
def test_stub_unfed_without_feeder():
    layout = _strict_layout([_belt(5, 5, 8, role="input_stub")])
    codes = _codes(layout)
    assert ("error", "stub_unfed") in codes


def test_stub_fed_front_along_axis_ok():
    # feeder at p - d pointing into the stub along the stub axis
    layout = _strict_layout([_belt(5, 4, 8), _belt(5, 5, 8, role="input_stub")])
    codes = _codes(layout)
    assert ("error", "stub_unfed") not in codes


def test_stub_with_perpendicular_bus_is_unfed():
    # a belt one row away moving E does not feed a S-facing stub
    layout = _strict_layout([_belt(5, 4, 4), _belt(5, 5, 8, role="input_stub")])
    assert ("error", "stub_unfed") in _codes(layout)


# ---------------------------------------------------------------------------
# underground_exit_not_straight / underground_output_side_load
# ---------------------------------------------------------------------------
def test_underground_exit_not_straight_on_rotation():
    inp = _belt(5, 5, 4, underground="input", pair_id="p", pair_dist=1)
    # output turned north instead of staying east
    outp = _belt(7, 5, 0, underground="output", pair_id="p", pair_dist=1)
    codes = _codes(_strict_layout([inp, outp]))
    assert ("error", "underground_exit_not_straight") in codes


def test_underground_output_side_load_is_info_only():
    inp = _belt(5, 5, 4, underground="input", pair_id="p", pair_dist=1)
    outp = _belt(7, 5, 4, underground="output", pair_id="p", pair_dist=1)
    # perpendicular belt right in front of the output: tile merge, not an exit side
    merge = _belt(8, 5, 0, item="copper-plate", net="net:copper-plate")
    codes = _codes(_strict_layout([inp, outp, merge]))
    assert ("info", "underground_output_side_load") in codes
    assert ("error", "underground_exit_not_straight") not in codes


# ---------------------------------------------------------------------------
# underground_entry_interrupts_belt
# ---------------------------------------------------------------------------
def test_entry_interrupts_same_net_line():
    # input at (5,5) facing S, perpendicular E line (4,5) -> (6,5) passes through
    inp = _belt(5, 5, 8, underground="input", pair_id="q", pair_dist=0)
    left = _belt(4, 5, 4)
    right = _belt(6, 5, 4)
    codes = _codes(_strict_layout([inp, left, right]))
    assert ("error", "underground_entry_interrupts_belt") in codes


def test_entry_inside_other_tunnel_interior():
    outer_in = _belt(5, 4, 8, underground="input", pair_id="o", pair_dist=1)
    outer_out = _belt(5, 6, 8, underground="output", pair_id="o", pair_dist=1)
    inner = _belt(5, 5, 4, item="inserter", net="net:inserter",
                  underground="input", pair_id="i", pair_dist=0)
    codes = _codes(_strict_layout([outer_in, outer_out, inner]))
    assert ("error", "underground_entry_interrupts_belt") in codes


def test_terminating_side_feeder_is_not_interrupt():
    # perpendicular belt ends on the input: a side-load, not a through-line
    inp = _belt(5, 5, 8, underground="input", pair_id="q", pair_dist=0)
    left = _belt(4, 5, 4)
    codes = _codes(_strict_layout([inp, left]))
    assert ("error", "underground_entry_interrupts_belt") not in codes


# ---------------------------------------------------------------------------
# through_input fold
# ---------------------------------------------------------------------------
def _port(x: int, y: int, item: str, role: str, side: str, direction: int) -> Port:
    return Port(port_id=f"{role}_{item}_{x}", side=side, x=x, y=y, direction=direction,
                kind="item", item=item, role=role)


def test_through_input_fold_removes_stubs_and_feeds_row():
    entities = [_belt(x, 4, 4) for x in range(0, 6)]
    entities += [_belt(1, 5, 8, role="input_stub"), _belt(4, 5, 8, role="input_stub")]
    net = Net(net_id="net:iron-plate", kind="belt", item="iron-plate", rate=1.0,
              capacity=15.0, source=PortRef(block_id="b", port_id="s", x=0, y=4, direction=4),
              sinks=[PortRef(block_id="b", port_id="i", x=1, y=5, direction=8)])
    blocks = [SimpleNamespace(ports=[
        _port(1, 5, "iron-plate", "input", "N", 8),
        _port(4, 5, "iron-plate", "input", "N", 8),
    ])]
    cfg = SimpleNamespace(place=SimpleNamespace(through_inputs="auto"),
                          route=SimpleNamespace(belt_overrides={}),
                          tiers=SimpleNamespace(belt_max="transport-belt"))
    out, warnings = fold_through_inputs(entities, [net], blocks, cfg, _reg())
    assert any(w["code"] == "through_input" for w in warnings)
    assert not any((e.extra or {}).get("role") == "input_stub" for e in out)
    row = {(e.x, e.y) for e in out if e.kind == "belt" and e.net_id == "net:iron-plate"}
    assert (1, 5) in row and (4, 5) in row
    # the folded layout has no unfed input stub
    layout = Layout(config={"route": {"strict_feeds": True}}, entities=out, nets=[net])
    assert ("error", "stub_unfed") not in _codes(layout)


def test_through_input_off_leaves_stubs():
    entities = [_belt(x, 4, 4) for x in range(0, 6)]
    entities += [_belt(1, 5, 8, role="input_stub")]
    net = Net(net_id="net:iron-plate", kind="belt", item="iron-plate")
    cfg = SimpleNamespace(place=SimpleNamespace(through_inputs="off"),
                          route=SimpleNamespace(belt_overrides={}),
                          tiers=SimpleNamespace(belt_max="transport-belt"))
    out, _ = fold_through_inputs(entities, [net], [], cfg, _reg())
    assert any((e.extra or {}).get("role") == "input_stub" for e in out)


# ---------------------------------------------------------------------------
# render: an underground output is never drawn with the side sprite
# ---------------------------------------------------------------------------
def test_render_output_never_uses_out_side():
    from aitorio.render import render_svg

    inp = _belt(5, 5, 4, underground="input", pair_id="p", pair_dist=1)
    outp = _belt(7, 5, 4, underground="output", pair_id="p", pair_dist=1,
                 exit_state="side")
    layout = Layout(entities=[inp, outp])
    path = Path(tempfile.mkdtemp()) / "x.svg"
    render_svg(layout, path)
    svg = path.read_text(encoding="utf-8")
    assert "state=out_side" not in svg
    assert "state=out&" in svg or "state=out" in svg
