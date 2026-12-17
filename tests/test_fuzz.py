from __future__ import annotations

import pytest

from aitorio.cli import main
from aitorio.config import ConfigError, load_config
from aitorio.lp import PlanError, build_plan


def _write(tmp_path, text):
    p = tmp_path / "cfg.yaml"
    p.write_text(text)
    return p


def test_missing_targets(tmp_path):
    p = _write(tmp_path, "name: bad\nsupplied: [iron-plate]\n")
    with pytest.raises(ConfigError):
        load_config(p)


def test_negative_rate(tmp_path):
    p = _write(tmp_path, "targets:\n  electronic-circuit: -1\n")
    with pytest.raises(ConfigError):
        load_config(p)


def test_unknown_recipe(tmp_path, registry):
    p = _write(tmp_path, "targets:\n  electronic-circuit: 1\nallowed_recipes: [does-not-exist]\n")
    cfg = load_config(p)
    with pytest.raises(PlanError):
        build_plan(cfg, registry)


def test_unknown_supplied(tmp_path, registry):
    p = _write(tmp_path, "targets:\n  electronic-circuit: 1\nsupplied: [unobtanium]\n")
    cfg = load_config(p)
    with pytest.raises(PlanError):
        build_plan(cfg, registry)


def test_bad_layout_exit_2(tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text("not json at all")
    rc = main(["verify", str(bad), "--strict"])
    assert rc == 2


def test_missing_file_exit_2(tmp_path):
    rc = main(["verify", str(tmp_path / "nope.json")])
    assert rc == 2
