from __future__ import annotations

from pathlib import Path

import pytest

from aitorio import pipeline
from aitorio.config import load_config
from aitorio.data import load_registry


@pytest.mark.integration
def test_b2_retries_oil_approaches_without_losing_power(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[2]
    config = load_config(root / "configs/B2.yaml")
    registry = load_registry(root / "out/registry.json")
    fluid_router = pipeline.route_fluid_nets
    unreachable_by_attempt = []

    def record_fluid_routes(*args):
        result = fluid_router(*args)
        unreachable_by_attempt.append({warning["fluid"]: len(warning["ports"])
                                       for warning in result[2] if warning["code"] == "fluid_port_unreachable"})
        return result

    monkeypatch.setattr(pipeline, "route_fluid_nets", record_fluid_routes)
    # Exercise the real B2 placement and fluid routing without the slow belt pass.
    monkeypatch.setattr(pipeline, "route_item_nets", lambda *args: ([], [], []))
    result = pipeline.build_layout(config, registry, tmp_path, pareto_enabled=False)

    assert unreachable_by_attempt == [{"crude-oil": 2}, {}]
    assert result["metrics"].power_coverage == 1.0
    issues = result["validation"].issues
    assert any(issue.code == "fluid_port_power_retry" for issue in issues)
    assert not any(issue.code in {"fluid_port_unreachable", "pipe_network_disconnected", "pipe_mixing",
                                 "fluid_mixing", "overlap", "power_uncovered", "power_disconnected"}
                   for issue in issues)
