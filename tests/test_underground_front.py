from __future__ import annotations

import tempfile

import pytest

from aitorio.model import BeltTier, Entity, Layout, Net, Plan, Registry
from aitorio.routing import (
    DIRS,
    Router,
    annotate_underground_entries,
    enforce_front_entries,
)
from aitorio.validate import validate_layout

DIR_N, DIR_E, DIR_S, DIR_W = 0, 4, 8, 12


def _pair(entry_dir: int = DIR_E) -> tuple[Entity, Entity]:
    entry = Entity(entity_id="belt:in", name="transport-belt", kind="belt", x=2, y=2,
                   direction=entry_dir, item="iron-plate", net_id="net:iron-plate",
                   extra={"underground": "input", "pair_id": "ug:test", "pair_dist": 1})
    dx, dy = DIRS[entry_dir]
    exit_ = Entity(entity_id="belt:out", name="transport-belt", kind="belt",
                   x=2 + 2 * dx, y=2 + 2 * dy, direction=entry_dir,
                   item="iron-plate", net_id="net:iron-plate",
                   extra={"underground": "output", "pair_id": "ug:test", "pair_dist": 1})
    return entry, exit_


def _registry() -> Registry:
    reg = Registry()
    reg.belts["transport-belt"] = BeltTier(name="transport-belt", underground_max=4)
    return reg


def _feeder(x: int, y: int, d: int) -> Entity:
    return Entity(entity_id=f"belt:f:{x}:{y}", name="transport-belt", kind="belt",
                  x=x, y=y, direction=d, item="iron-plate", net_id="net:iron-plate")


def _report(entities: list[Entity], net: Net | None = None) -> object:
    if net is None:
        net = Net(net_id="net:iron-plate", kind="belt", item="iron-plate")
    layout = Layout(entities=entities, nets=[net])
    return validate_layout(layout, Plan(), [], _registry())


def test_front_entry_is_clean():
    entry, exit_ = _pair(DIR_E)
    up = _feeder(1, 2, DIR_E)  # behind the entry, moving into it
    annotate_underground_entries([entry, exit_, up])
    assert entry.extra["entry_state"] == "front"
    rep = _report([entry, exit_, up])
    codes = {i.code for i in rep.issues}
    assert "underground_front_blocked" not in codes
    assert "underground_entry_unfed" not in codes
    assert "underground_side_entry" not in codes


def test_side_entry_is_info_below_capacity():
    entry, exit_ = _pair(DIR_E)
    side = _feeder(2, 3, DIR_N)  # perpendicular side feed
    net = Net(net_id="net:iron-plate", kind="belt", item="iron-plate",
              rate=1.0, capacity=15.0)
    rep = _report([entry, exit_, side], net)
    side_issues = [i for i in rep.issues if i.code == "underground_side_entry"]
    assert side_issues and all(i.severity == "info" for i in side_issues)


def test_side_entry_warns_near_capacity():
    entry, exit_ = _pair(DIR_E)
    side = _feeder(2, 3, DIR_N)
    net = Net(net_id="net:iron-plate", kind="belt", item="iron-plate",
              rate=9.0, capacity=15.0)
    rep = _report([entry, exit_, side], net)
    warn = [i for i in rep.issues
            if i.code == "underground_side_entry" and i.severity == "warning"]
    assert warn


def test_blocked_entry_is_error():
    entry, exit_ = _pair(DIR_E)
    back = _feeder(1, 2, DIR_W)  # behind the entry but facing away
    rep = _report([entry, exit_, back])
    assert any(i.code == "underground_front_blocked" and i.severity == "error"
               for i in rep.issues)


def test_unfed_entry_is_warning():
    entry, exit_ = _pair(DIR_E)
    rep = _report([entry, exit_])
    assert any(i.code == "underground_entry_unfed" and i.severity == "warning"
               for i in rep.issues)


def test_enforce_front_rotates_upstream_belt():
    entry, exit_ = _pair(DIR_E)
    up = _feeder(1, 2, DIR_W)  # currently faces away
    enforce_front_entries([entry, exit_, up])
    assert up.direction == DIR_E
    annotate_underground_entries([entry, exit_, up])
    assert entry.extra["entry_state"] == "front"


def test_router_entry_penalty_prefers_front():
    router = Router(set(), set(), (0, 0, 20, 20), 15.0, "transport-belt",
                    underground_max=4, require_front=True,
                    side_penalty=200.0, blocked_penalty=2000.0, allow_side=True)
    assert router.entry_penalty(DIR_E, DIR_E) == 0.0
    assert router.entry_penalty(DIR_N, DIR_E) == 200.0
    assert router.entry_penalty(DIR_W, DIR_E) == 2000.0
    assert router.entry_penalty(-1, DIR_E) == 0.0
    strict = Router(set(), set(), (0, 0, 20, 20), 15.0, "transport-belt",
                    underground_max=4, require_front=True, allow_side=False)
    assert strict.entry_penalty(DIR_N, DIR_E) is None


def test_threading_collinear_sinks_forms_pairs():
    """Tunnels cannot reuse the actual delivery aprons as their endpoints."""
    sinks = [(3 + 4 * k, 2, DIR_S) for k in range(9)]
    # The free tile on each side of the foreign belt holds a tunnel endpoint.
    soft = {(5 + 4 * k, 1) for k in range(8)}
    # walls above and below the apron row force the bus along y=1
    hard = {(x, 0) for x in range(2, 40)} | {(x, 2) for x in range(0, 40)}
    router = Router(hard, soft, (0, 0, 40, 6), 15.0, "transport-belt",
                    underground_max=4)
    res = router.route_item_net([(0, 0, DIR_E)], sinks)
    assert res.overflow == 0
    assert getattr(res, "unreachable", 0) == 0
    assert res.underground, "expected at least one underground pair"
    pairs: dict[str, list[tuple[int, int]]] = {}
    for tile, (_role, pid, dist) in res.underground.items():
        pairs.setdefault(pid, []).append(tile)
        assert 1 <= dist <= 4
    assert len(pairs) == 8
    for _pid, tiles in pairs.items():
        assert len(tiles) == 2
        (ax, ay), (bx, by) = sorted(tiles)
        assert ax == bx or ay == by  # collinear
    # Every apron is a surface tile and the interior is empty.
    for x, _y, _d in sinks:
        assert (x, 1) in res.tile_set
        assert (x, 1) not in res.underground
    for tile in soft:
        # A soft tile may be a tunnel interior, but never a surface belt.
        assert tile not in res.tile_set


def test_b1_uses_fast_belt_globally(b1_cfg):
    # B1 was raised to red belts globally; no per-item override is needed.
    assert b1_cfg.tiers.belt_max == "fast-transport-belt"
    assert b1_cfg.route.belt_overrides == {}


@pytest.mark.slow
def test_b1_front_metrics_and_no_side_bottleneck(b1_cfg, registry):
    """B1 stays clean: 0 errors, no blocked/unfed entries, side below baseline."""
    from aitorio.model import BeltTier
    from aitorio.pipeline import build_layout

    # The minimal test dump ships only transport-belt; B1 now uses red belts
    # globally, so the fast tier (same values as the real registry) is needed.
    if "fast-transport-belt" not in registry.belts:
        registry.belts["fast-transport-belt"] = BeltTier(
            name="fast-transport-belt", speed=0.0625, items_per_s=30.0,
            underground_max=6)

    result = build_layout(b1_cfg, registry, tempfile.mkdtemp(prefix="b1front_"),
                          method="sa", pareto_enabled=False)
    rep = result["validation"]
    met = result["metrics"]
    assert rep.errors == 0, [i.message for i in rep.issues if i.severity == "error"]
    assert rep.warnings == 0, [i.message for i in rep.issues if i.severity == "warning"]
    assert not any(i.code == "underground_sink_bus" for i in rep.issues)
    assert met.underground_blocked_entries == 0
    assert met.underground_unfed_entries == 0
    # Baseline before front-entry work: 21 side entries out of 43.
    assert met.underground_side_entries <= 21
    assert met.underground_front_entries > 0
    splitters = [e for e in result["layout"].entities if e.kind == "splitter"]
    assert len(splitters) <= 10, len(splitters)
    assert met.area_bbox <= 1760
