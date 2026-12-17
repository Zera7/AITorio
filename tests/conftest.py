from __future__ import annotations

from pathlib import Path

import pytest

from aitorio.config import load_config
from aitorio.data import parse_registry
from aitorio.model import BeltTier, InserterTier

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def fixture_dump() -> Path:
    p = ROOT / "tests" / "fixtures" / "dump-min.json"
    if not p.exists():
        pytest.skip("tests/fixtures/dump-min.json missing; run scripts/make_fixture.py")
    return p


@pytest.fixture(scope="session")
def registry(fixture_dump):
    reg = parse_registry(fixture_dump)
    # The minimal fixture dump ships one belt tier.  B1 now uses red belts
    # globally; give the fixture registry the same fast tier as the real one.
    if "fast-transport-belt" not in reg.belts:
        reg.belts["fast-transport-belt"] = BeltTier(
            name="fast-transport-belt", speed=0.0625, items_per_s=30.0,
            underground_max=6)
    # ... and only the basic/fast inserters.  The compact row template uses a
    # long-handed inserter for its second lane (IT-10), so the fixture must
    # carry the same prototype stats as the real registry.
    if "long-handed-inserter" not in reg.inserters:
        reg.inserters["long-handed-inserter"] = InserterTier(
            name="long-handed-inserter", rotation_speed=0.02, items_per_s=1.2,
            reach=2.0)
    return reg


@pytest.fixture(scope="session")
def b0_cfg():
    return load_config(ROOT / "configs" / "B0.yaml")


@pytest.fixture(scope="session")
def b1_cfg():
    return load_config(ROOT / "configs" / "B1.yaml")


@pytest.fixture(scope="session")
def b0_build(tmp_path_factory, registry, b0_cfg):
    from aitorio.pipeline import build_layout

    out = tmp_path_factory.mktemp("b0")
    return build_layout(b0_cfg, registry, out, method="sa", pareto_enabled=False)


@pytest.fixture(scope="session")
def b0_build_naive(tmp_path_factory, registry, b0_cfg):
    from aitorio.pipeline import build_layout

    out = tmp_path_factory.mktemp("b0n")
    return build_layout(b0_cfg, registry, out, method="naive", pareto_enabled=False)
