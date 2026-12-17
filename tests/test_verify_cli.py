from __future__ import annotations

from aitorio.cli import main
from aitorio.data import save_registry
from aitorio.util import read_json, write_json


def test_verify_registry_precedence(tmp_path, monkeypatch, registry, b0_build, capsys):
    monkeypatch.chdir(tmp_path)
    run = tmp_path / "audit/B0"
    layout = str(run / "layout.json")
    write_json(layout, b0_build["layout"].model_dump())
    write_json(run / "plan.json", b0_build["plan"].model_dump())

    default = tmp_path / "out/registry.json"
    explicit = tmp_path / "audit/registry.json"
    without_inserters = registry.model_copy(update={"inserters": {}, "items": {}})
    save_registry(without_inserters, default)
    save_registry(registry, explicit)
    assert main(["--registry", str(explicit), "verify", layout, "--strict"]) == 0
    assert main(["verify", layout, "--strict"]) == 1
    assert any(i["code"] == "unknown_prototype"
               for i in read_json(run / "validation.json")["issues"])

    default.unlink()
    assert main(["verify", layout, "--strict"]) == 0
    assert main(["--registry", str(default), "verify", layout, "--strict"]) == 2
    default.write_text("not JSON", encoding="utf-8")
    assert main(["--registry", str(default), "verify", layout, "--strict"]) == 2

    (run / "plan.json").unlink()
    assert main(["--registry", str(explicit), "verify", layout, "--strict"]) == 0
    assert "no plan.json" in capsys.readouterr().err
