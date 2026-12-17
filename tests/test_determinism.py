from __future__ import annotations

from aitorio.pipeline import build_layout
from aitorio.util import sha256_file


def test_build_deterministic(tmp_path, b0_cfg, registry):
    a = tmp_path / "a"
    b = tmp_path / "b"
    build_layout(b0_cfg, registry, a, method="naive", pareto_enabled=False)
    build_layout(b0_cfg, registry, b, method="naive", pareto_enabled=False)
    assert sha256_file(a / "layout.json") == sha256_file(b / "layout.json")
    assert sha256_file(a / "validation.json") == sha256_file(b / "validation.json")
