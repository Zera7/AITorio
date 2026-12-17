from __future__ import annotations

from aitorio.model import Entity, Layout, Net, PipeTier, Plan, PortRef, Registry
from aitorio.routing import _resolve_pipe_crossings
from aitorio.validate import validate_layout


def _pipe(x, y, fluid):
    return Entity(entity_id=f"pipe:{fluid}:{x}:{y}", name="pipe", kind="pipe",
                  x=x, y=y, fluid=fluid, net_id=f"netfluid:{fluid}")


def _crossing(*, branch=False):
    reg = Registry(pipes={
        "pipe": PipeTier(name="pipe"),
        "pipe-to-ground": PipeTier(name="pipe-to-ground", underground_max=10),
    })
    water = [_pipe(x, 0, "water") for x in range(-2, 3)]
    if branch:
        water.append(_pipe(-1, -1, "water"))
    oil = [_pipe(0, y, "crude-oil") for y in range(-3, 4)]
    tiles = {(e.x, e.y) for e in water}
    links, warnings = _resolve_pipe_crossings(
        "water", tiles, water, oil, tiles | {(e.x, e.y) for e in oil},
        set(), set(), (-3, -2, 3, 2), reg,
    )
    return reg, water, oil, links, warnings


def _water_layout(water, oil, source, sink):
    return Layout(entities=water + oil, nets=[Net(
        net_id="netfluid:water", kind="pipe", item="water", capacity=100,
        source=PortRef(block_id="source", port_id="source", x=source[0], y=source[1], direction=4),
        sinks=[PortRef(block_id="sink", port_id="sink", x=sink[0], y=sink[1], direction=4)],
    )])


def test_straight_crossing_connects_only_the_outward_faces():
    reg, water, oil, links, warnings = _crossing()
    assert not warnings
    assert links == [((-1, 0), (1, 0))]
    report = validate_layout(_water_layout(water, oil, (-2, 0), (2, 0)), Plan(), [], reg)
    assert report.errors == 0

    # A parallel pipe or a fluid port alongside the endpoint cannot feed it.
    water = [e for e in water if (e.x, e.y) != (-2, 0)]
    layout = _water_layout(water + [_pipe(-1, -1, "water")], oil, (-1, -1), (2, 0))
    report = validate_layout(layout, Plan(), [], reg)
    assert any(i.code == "pipe_network_disconnected" for i in report.issues)
    report = validate_layout(_water_layout(water, oil, (-1, -1), (2, 0)), Plan(), [], reg)
    assert any(i.code == "pipe_network_disconnected" for i in report.issues)


def test_crossing_reports_failure_if_endpoint_would_cut_off_a_branch():
    # The foreign manifold reaches beyond the bounds, so the branch cannot
    # be preserved by detouring around it.
    _reg, water, oil, links, warnings = _crossing(branch=True)
    assert not links
    assert all(e.underground is None for e in water)
    assert [w["code"] for w in warnings] == ["pipe_crossing_unresolved"]
    assert not ({(e.x, e.y) for e in water} & {(e.x, e.y) for e in oil})
