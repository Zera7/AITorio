from __future__ import annotations

OPP = {0: 8, 8: 0, 4: 12, 12: 4}


def test_inserter_pickup_drop_b0(b0_build):
    ins = [e for e in b0_build["layout"].entities if e.kind == "inserter"]
    assert ins
    roles = set()
    for e in ins:
        assert e.pickup_direction is not None and e.drop_direction is not None
        assert e.drop_direction == e.direction
        assert e.pickup_direction == OPP[e.direction]
        roles.add(e.extra.get("role"))
    assert roles == {"input", "output"}


def test_inserter_multiple_directions_b1(tmp_path, b1_cfg, registry):
    from aitorio.pipeline import build_layout

    res = build_layout(b1_cfg, registry, tmp_path, method="naive", pareto_enabled=False)
    ins = [e for e in res["layout"].entities if e.kind == "inserter"]
    dirs = {e.direction for e in ins}
    # The compact row template (IT-09/10) uses N/S port inserters only; the
    # legacy row template also exercises an E/W side.  The legacy branch keeps
    # the 3-direction render coverage when compact ports are off.
    expected_min = 2 if b1_cfg.place.compact_ports else 3
    assert len(dirs) >= expected_min, (
        f"expected at least {expected_min} inserter directions, got {dirs}")
    for e in ins:
        assert e.pickup_direction == OPP[e.direction]


def test_inserter_platform_frame():
    from aitorio.render import inserter_platform_frame

    assert [inserter_platform_frame(d) for d in (0, 4, 8, 12)] == [0, 1, 2, 3]
    assert inserter_platform_frame(16) == 0
