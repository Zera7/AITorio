from __future__ import annotations

from aitorio.model import BeltTier, Entity, Layout, Net, Plan, PortRef, Registry
from aitorio.routing import Router, place_splitters
from aitorio.validate import validate_layout

DIR_E, DIR_W = 4, 12


def _underground_pair(direction: int = DIR_E, dist: int = 1, pid: str = "ug:test"):
    entry = Entity(entity_id="belt:in", name="transport-belt", kind="belt", x=1, y=0,
                   direction=direction, item="iron-plate", net_id="net:iron-plate",
                   extra={"underground": "input", "pair_id": pid, "pair_dist": dist})
    exit_ = Entity(entity_id="belt:out", name="transport-belt", kind="belt",
                   x=1 + dist + 1, y=0, direction=direction, item="iron-plate",
                   net_id="net:iron-plate",
                   extra={"underground": "output", "pair_id": pid, "pair_dist": dist})
    return entry, exit_


def _registry_with_belt() -> Registry:
    reg = Registry()
    reg.belts["transport-belt"] = BeltTier(name="transport-belt", underground_max=4)
    return reg


def test_router_creates_underground_pair():
    # a foreign belt tile at x=5 forces a one-tile tunnel; entry/exit are surface.
    # one-row corridor: the only path crosses the foreign tile at x=5
    router = Router(hard=set(), soft={(5, 0)}, bounds=(0, 0, 12, 0),
                    belt_items_per_s=15.0, belt_name="transport-belt", underground_max=4)
    res = router.route_item_net([(0, 0, DIR_E)], [(10, 0, DIR_E)])
    assert res.overflow == 0
    assert (5, 0) not in res.tile_set
    assert (5, 0) in res.removed
    roles = {tile: meta[0] for tile, meta in res.underground.items()}
    pairs = {meta[1] for meta in res.underground.values()}
    assert roles[(4, 0)] == "input"
    assert roles[(6, 0)] == "output"
    assert len(pairs) == 1
    assert res.underground[(4, 0)][2] == 1


def test_tunnel_cannot_replace_an_earlier_sink_feed():
    """A horizontal crossing is no substitute for the first sink's northbound apron."""
    router = Router(hard={(0, 2), (3, 1), (6, 1)}, soft={(4, 2), (4, 3)},
                    bounds=(0, 0, 12, 6), belt_items_per_s=15.0, belt_name="transport-belt")
    result = router.route_item_net([(0, 2, DIR_E)], [(3, 1, 0), (6, 1, DIR_E)])
    assert not getattr(result, "unreachable_targets", [])
    assert result.tiles[(3, 2)] == 0
    assert result.underground.get((3, 2), (None,))[0] != "input"
    assert result.tiles[(5, 1)] == DIR_E


def test_validation_accepts_underground_pair():
    entry, exit_ = _underground_pair()
    layout = Layout(entities=[entry, exit_],
                    nets=[Net(net_id="net:iron-plate", kind="belt", item="iron-plate")])
    report = validate_layout(layout, Plan(), [], _registry_with_belt())
    assert report.errors == 0, [i.message for i in report.issues if i.severity == "error"]


def test_validation_rejects_too_long_underground():
    entry, exit_ = _underground_pair(dist=9)
    for e in (entry, exit_):
        e.extra["pair_dist"] = 9
    layout = Layout(entities=[entry, exit_],
                    nets=[Net(net_id="net:iron-plate", kind="belt", item="iron-plate")])
    report = validate_layout(layout, Plan(), [], _registry_with_belt())
    codes = {i.code for i in report.issues if i.severity == "error"}
    assert "underground_distance" in codes


def test_validation_rejects_surface_belt_on_intermediate_tile():
    entry, exit_ = _underground_pair(dist=2)
    middle = Entity(entity_id="belt:mid", name="transport-belt", kind="belt", x=2, y=0,
                    direction=DIR_E, item="iron-plate", net_id="net:iron-plate")
    layout = Layout(entities=[entry, exit_, middle],
                    nets=[Net(net_id="net:iron-plate", kind="belt", item="iron-plate")])
    report = validate_layout(layout, Plan(), [], _registry_with_belt())
    codes = {i.code for i in report.issues if i.severity == "error"}
    assert "underground_intermediate_belt" in codes


def test_svg_marks_underground_and_splitter(tmp_path):
    from aitorio.render import render_svg

    entry, exit_ = _underground_pair()
    splitter = Entity(entity_id="splitter:x", name="splitter", kind="splitter",
                      x=5, y=0, width=1, height=2, direction=DIR_E,
                      item="iron-plate", net_id="net:iron-plate")
    layout = Layout(
        entities=[entry, exit_, splitter],
        nets=[Net(net_id="net:iron-plate", kind="belt", item="iron-plate",
                  tiles=[[1, 0], [3, 0], [5, 0]])],
        bbox={"min_x": 0, "min_y": 0, "max_x": 6, "max_y": 2,
              "width": 6, "height": 2, "area": 12},
    )
    path = render_svg(layout, tmp_path / "u.svg")
    text = path.read_text(encoding="utf-8")
    assert 'data-underground="input"' in text
    assert 'data-underground="output"' in text
    assert 'data-pair-id="ug:test"' in text
    assert 'data-splitter="1"' in text
    assert 'data-pair-dist="1"' in text
    assert 'data-underground-sprite="in"' in text
    assert 'data-underground-sprite="out"' in text
    # underground structure is a 3-tile (96px) cell
    assert text.count('width="96"') >= 2
    assert 'data-splitter-sprite="1"' in text
    assert text.count('data-splitter-underlay="1"') == 2
    assert "/api/sprites/transport-belt?row=" in text
    assert "/api/sprites/underground:transport-belt" in text
    assert "/api/sprites/splitter" in text


def test_place_splitter_at_t_junction(b0_cfg):
    from aitorio.model import Item

    reg = _registry_with_belt()
    reg.items["splitter"] = Item(name="splitter")
    # E-W through-line with a north branch merging at (1,0)
    ents = [
        Entity(entity_id="b0", name="transport-belt", kind="belt", x=0, y=0, direction=DIR_E,
               item="iron-plate", net_id="net:iron-plate"),
        Entity(entity_id="b1", name="transport-belt", kind="belt", x=1, y=0, direction=DIR_E,
               item="iron-plate", net_id="net:iron-plate"),
        Entity(entity_id="b2", name="transport-belt", kind="belt", x=2, y=0, direction=DIR_E,
               item="iron-plate", net_id="net:iron-plate"),
        Entity(entity_id="branch", name="transport-belt", kind="belt", x=1, y=-1,
               direction=8, item="iron-plate", net_id="net:iron-plate"),
    ]
    splitters, warnings, removed = place_splitters(
        ents, [Net(net_id="net:iron-plate", kind="belt", item="iron-plate")], reg, b0_cfg)
    assert len(splitters) == 1
    sp = splitters[0]
    assert sp.kind == "splitter"
    assert sp.direction == DIR_E
    assert sp.width == 1 and sp.height == 2
    assert "b1" in removed and len(removed) >= 2
    assert sp.net_id == "net:iron-plate"

    remaining = [e for e in ents if e.entity_id not in removed] + splitters
    layout = Layout(entities=remaining,
                    nets=[Net(net_id="net:iron-plate", kind="belt", item="iron-plate",
                              tiles=[[0, 0], [2, 0]])])
    report = validate_layout(layout, Plan(), [], reg)
    codes = {i.code for i in report.issues if i.severity == "error"}
    assert not codes, codes


def test_place_splitter_follows_junction_flow_ns(b0_cfg):
    """A N/S-flow junction must get a 2x1 south-facing splitter, not a forced E."""
    from aitorio.model import Item

    reg = _registry_with_belt()
    reg.items["splitter"] = Item(name="splitter")
    ents = [
        Entity(entity_id="n0", name="transport-belt", kind="belt", x=1, y=0, direction=8,
               item="iron-plate", net_id="net:iron-plate"),
        Entity(entity_id="n1", name="transport-belt", kind="belt", x=1, y=1, direction=8,
               item="iron-plate", net_id="net:iron-plate"),
        Entity(entity_id="n2", name="transport-belt", kind="belt", x=1, y=2, direction=8,
               item="iron-plate", net_id="net:iron-plate"),
        Entity(entity_id="branch", name="transport-belt", kind="belt", x=2, y=1, direction=12,
               item="iron-plate", net_id="net:iron-plate"),
    ]
    splitters, warnings, removed = place_splitters(
        ents, [Net(net_id="net:iron-plate", kind="belt", item="iron-plate")], reg, b0_cfg)
    assert len(splitters) == 1
    sp = splitters[0]
    assert sp.direction == 8
    assert sp.width == 2 and sp.height == 1
    assert sp.extra["sprite_shift"] == [0.125, 0.0]
    assert sp.extra["sprite_size"] == [82.0, 32.0]
    assert "n1" in removed and len(removed) >= 2


def test_place_splitter_skips_4way(b0_cfg):
    from aitorio.model import Item

    reg = _registry_with_belt()
    reg.items["splitter"] = Item(name="splitter")
    ents = [
        Entity(entity_id="c", name="transport-belt", kind="belt", x=1, y=1, direction=4,
               item="iron-plate", net_id="net:iron-plate"),
        Entity(entity_id="w", name="transport-belt", kind="belt", x=0, y=1, direction=4,
               item="iron-plate", net_id="net:iron-plate"),
        Entity(entity_id="e", name="transport-belt", kind="belt", x=2, y=1, direction=4,
               item="iron-plate", net_id="net:iron-plate"),
        Entity(entity_id="n", name="transport-belt", kind="belt", x=1, y=0, direction=8,
               item="iron-plate", net_id="net:iron-plate"),
        Entity(entity_id="s", name="transport-belt", kind="belt", x=1, y=2, direction=8,
               item="iron-plate", net_id="net:iron-plate"),
    ]
    splitters, warnings, removed = place_splitters(
        ents, [Net(net_id="net:iron-plate", kind="belt", item="iron-plate")], reg, b0_cfg)
    assert splitters == []
    assert removed == set()
    assert any(w.get("code") == "splitter_skipped_4way" for w in warnings)


def _merge_line():
    ents = [
        Entity(entity_id="b0", name="transport-belt", kind="belt", x=0, y=0, direction=DIR_E,
               item="iron-plate", net_id="net:iron-plate"),
        Entity(entity_id="b1", name="transport-belt", kind="belt", x=1, y=0, direction=DIR_E,
               item="iron-plate", net_id="net:iron-plate"),
        Entity(entity_id="b2", name="transport-belt", kind="belt", x=2, y=0, direction=DIR_E,
               item="iron-plate", net_id="net:iron-plate"),
        Entity(entity_id="branch", name="transport-belt", kind="belt", x=1, y=-1,
               direction=8, item="iron-plate", net_id="net:iron-plate"),
    ]
    return ents


def _split_line():
    ents = [
        Entity(entity_id="b0", name="transport-belt", kind="belt", x=0, y=0, direction=DIR_E,
               item="iron-plate", net_id="net:iron-plate"),
        Entity(entity_id="b1", name="transport-belt", kind="belt", x=1, y=0, direction=DIR_E,
               item="iron-plate", net_id="net:iron-plate"),
        Entity(entity_id="b2", name="transport-belt", kind="belt", x=2, y=0, direction=DIR_E,
               item="iron-plate", net_id="net:iron-plate"),
        Entity(entity_id="branch", name="transport-belt", kind="belt", x=1, y=-1,
               direction=0, item="iron-plate", net_id="net:iron-plate"),
    ]
    return ents


def test_low_rate_merge_skips_splitter(b0_cfg):
    """Four 0.1/s machines merging onto one belt must not get a splitter."""
    from aitorio.model import Item

    reg = _registry_with_belt()
    reg.items["splitter"] = Item(name="splitter")
    net = Net(net_id="net:iron-plate", kind="belt", item="iron-plate",
              rate=1.0, capacity=15.0)
    splitters, warnings, removed = place_splitters(_merge_line(), [net], reg, b0_cfg)
    assert splitters == []
    assert removed == set()
    assert any(w.get("code") == "splitter_skipped_sideload" for w in warnings)


def test_high_rate_merge_keeps_splitter(b0_cfg):
    from aitorio.model import Item

    reg = _registry_with_belt()
    reg.items["splitter"] = Item(name="splitter")
    net = Net(net_id="net:iron-plate", kind="belt", item="iron-plate",
              rate=12.0, capacity=15.0)
    splitters, warnings, removed = place_splitters(_merge_line(), [net], reg, b0_cfg)
    assert len(splitters) == 1
    assert not any(w.get("code") == "splitter_skipped_sideload" for w in warnings)


def test_low_rate_true_split_keeps_splitter(b0_cfg):
    """A true split whose branch feeds >=2 sinks keeps a splitter."""
    from aitorio.model import Item

    reg = _registry_with_belt()
    reg.items["splitter"] = Item(name="splitter")
    ents = _split_line() + [
        Entity(entity_id="b3", name="transport-belt", kind="belt", x=1, y=-2,
               direction=0, item="iron-plate", net_id="net:iron-plate"),
        Entity(entity_id="b4", name="transport-belt", kind="belt", x=1, y=-3,
               direction=0, item="iron-plate", net_id="net:iron-plate"),
    ]
    net = Net(net_id="net:iron-plate", kind="belt", item="iron-plate",
              rate=1.0, capacity=15.0,
              sinks=[PortRef(block_id="s1", port_id="s1", x=1, y=-2),
                     PortRef(block_id="s2", port_id="s2", x=1, y=-3)])
    splitters, warnings, removed = place_splitters(ents, [net], reg, b0_cfg)
    assert len(splitters) == 1
    assert not any(w.get("code") == "splitter_skipped_sidetap" for w in warnings)


def test_side_tap_with_one_sink_skips_splitter(b0_cfg):
    from aitorio.model import Item

    reg = _registry_with_belt()
    reg.items["splitter"] = Item(name="splitter")
    net = Net(net_id="net:iron-plate", kind="belt", item="iron-plate",
              rate=1.0, capacity=15.0,
              sinks=[PortRef(block_id="s1", port_id="s1", x=1, y=-1)])
    splitters, warnings, removed = place_splitters(_split_line(), [net], reg, b0_cfg)
    assert splitters == []
    assert any(w.get("code") == "splitter_skipped_sidetap" for w in warnings)


def test_place_splitter_never_covers_or_removes_stub(b0_cfg):
    """A port stub / inserter drop tile is hard: fallback, never delete it."""
    from aitorio.model import Item

    reg = _registry_with_belt()
    reg.items["splitter"] = Item(name="splitter")
    ents = _merge_line()
    ents[-1].extra["role"] = "output_stub"  # branch cell is a stub
    net = Net(net_id="net:iron-plate", kind="belt", item="iron-plate",
              rate=12.0, capacity=15.0)
    splitters, warnings, removed = place_splitters(ents, [net], reg, b0_cfg)
    assert "branch" not in removed
    assert all(sp.kind == "splitter" for sp in splitters)
    if not splitters:
        assert any(w.get("code") == "splitter_fallback" for w in warnings)
    # no splitter footprint may cover the stub tile
    for sp in splitters:
        cells = {(sp.x + i, sp.y + j) for i in range(sp.width) for j in range(sp.height)}
        assert (1, -1) not in cells


def test_splitter_requires_input_belt(b0_cfg):
    reg = _registry_with_belt()
    splitter = Entity(entity_id="sp", name="splitter", kind="splitter", x=1, y=0,
                      width=1, height=2, direction=4, item="iron-plate",
                      net_id="net:iron-plate", extra={"belt": "transport-belt"})
    out = Entity(entity_id="out", name="transport-belt", kind="belt", x=2, y=0,
                 direction=4, item="iron-plate", net_id="net:iron-plate")
    layout = Layout(entities=[splitter, out],
                    nets=[Net(net_id="net:iron-plate", kind="belt", item="iron-plate",
                              tiles=[[1, 0], [1, 1], [2, 0]])])
    report = validate_layout(layout, Plan(), [], reg)
    codes = {i.code for i in report.issues if i.severity == "error"}
    assert "splitter_no_input" in codes, codes


def test_underground_direction_vector_mismatch_detected():
    entry, exit_ = _underground_pair()
    # make the pair point east but reverse the belts to west
    entry.direction = 12
    exit_.direction = 12
    layout = Layout(entities=[entry, exit_],
                    nets=[Net(net_id="net:iron-plate", kind="belt", item="iron-plate")])
    report = validate_layout(layout, Plan(), [], _registry_with_belt())
    codes = {i.code for i in report.issues if i.severity == "error"}
    assert "underground_direction_vector" in codes, codes


def test_underground_input_on_consumer_stub_detected():
    entry, exit_ = _underground_pair()
    entry.extra["role"] = "input_stub"
    layout = Layout(entities=[entry, exit_],
                    nets=[Net(net_id="net:iron-plate", kind="belt", item="iron-plate")])
    report = validate_layout(layout, Plan(), [], _registry_with_belt())
    codes = {i.code for i in report.issues if i.severity == "error"}
    assert "underground_role_reversed" in codes, codes


def test_underground_sink_bus_is_error():
    """Two consumer stubs joined by a tunnel are a real flow reversal.

    The old info code ``underground_sink_bus`` masked it; threading must never
    create such a pair, so the validator reports an honest error.
    """
    entry, exit_ = _underground_pair()
    entry.extra["role"] = "input_stub"
    exit_.extra["role"] = "input_stub"
    layout = Layout(entities=[entry, exit_],
                    nets=[Net(net_id="net:iron-plate", kind="belt", item="iron-plate")])
    report = validate_layout(layout, Plan(), [], _registry_with_belt())
    assert any(i.code == "underground_role_reversed"
               for i in report.issues if i.severity == "error")
    assert not any(i.code == "underground_sink_bus" for i in report.issues)
