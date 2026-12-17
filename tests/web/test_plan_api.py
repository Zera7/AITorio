from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _client(app):
    from fastapi.testclient import TestClient

    return TestClient(app)


def test_plan_options(b0_build):
    from aitorio.web.server import create_app

    if not (ROOT / "out" / "registry.json").exists():
        pytest.skip("out/registry.json missing")
    client = _client(create_app(b0_build["out_dir"]))
    r = client.get("/api/plan/options")
    assert r.status_code == 200
    data = r.json()
    assert data["items"] and data["recipes"] and data["technologies"]
    assert "belts" in data["tiers"] and data["tiers"]["belts"]
    tech = next(t for t in data["technologies"] if t["name"] == "electronics")
    assert "electronic-circuit" in tech["unlocks"]
    # every option carries id + Russian display
    for group in ("items", "fluids", "recipes", "technologies"):
        for opt in data[group][:10]:
            assert opt["id"] == opt["name"]
            assert "display" in opt and opt["display"]
    iron = next(i for i in data["items"] if i["name"] == "iron-plate")
    assert iron["display"] == "Железная плита"
    assert tech["display"] == "Электроника"
    assert data["tiers"]["belts"][0]["id"] and data["tiers"]["belts"][0]["display"]


def test_i18n_endpoint(b0_build):
    from aitorio.web.server import create_app

    if not (ROOT / "out" / "registry.json").exists():
        pytest.skip("out/registry.json missing")
    client = _client(create_app(b0_build["out_dir"]))
    r = client.get("/api/i18n")
    assert r.status_code == 200
    data = r.json()
    assert data["display"]["item:iron-plate"] == "Железная плита"
    assert data["layers"]["belts"] == "Конвейеры"
    assert data["metrics"]["area_bbox"] == "Площадь (габарит)"
    assert data["roles"]["input"] == "вход"


def test_plan_build_and_run_switch(b0_build):
    from aitorio.web.server import create_app

    if not (ROOT / "out" / "registry.json").exists():
        pytest.skip("out/registry.json missing")
    client = _client(create_app(b0_build["out_dir"]))
    payload = {
        "name": "ui_test",
        "targets": {"electronic-circuit": 0.5},
        "supplied": ["iron-plate", "copper-plate"],
        "technologies": ["electronics"],
        "allowed_recipes": [],
        "machines": {"crafting": "assembling-machine-1"},
        "tiers": {"belt_max": "transport-belt", "inserter_max": "inserter",
                  "pole_max": "small-electric-pole", "pipe_max": "pipe"},
        "weights": {"alpha": 1.0, "beta": 1.0, "lambda_": 1.0},
        "seed": 1234,
    }
    r = client.post("/api/plan/build", json=payload)
    assert r.status_code == 200
    data = r.json()
    assert data["status"] == "ok", data
    assert data["errors"] == 0
    assert data["run"].endswith("out/ui/ui_test")
    # current run switched and serves a non-empty layout
    lay = client.get("/api/layout").json()
    assert len(lay["entities"]) > 0
    assert lay["schema_version"].startswith("aitorio/")
    run = client.get("/api/run").json()
    assert run["run"].endswith("out/ui/ui_test")
    # select back
    r2 = client.post("/api/run/select", json={"run": "out/ui/ui_test"})
    assert r2.status_code == 200


def test_plan_frontier_endpoint(b0_build):
    from aitorio.web.server import create_app

    if not (ROOT / "out" / "registry.json").exists():
        pytest.skip("out/registry.json missing")
    client = _client(create_app(b0_build["out_dir"]))
    r = client.post("/api/plan/frontier", json={
        "targets": {"processing-unit": 1.0}, "produced": [],
        "machines": {"crafting-with-fluid": "assembling-machine-3"},
    })
    assert r.status_code == 200
    data = r.json()
    root = next(n for n in data["nodes"] if n["id"] == "processing-unit")
    assert set(root["children"]) == {"electronic-circuit", "advanced-circuit", "sulfuric-acid"}
    assert set(data["supplied"]) == {"electronic-circuit", "advanced-circuit", "sulfuric-acid"}
    assert root["machines"] > 0 and root["machine"]

    r2 = client.post("/api/plan/frontier", json={
        "targets": {"processing-unit": 1.0}, "produced": ["electronic-circuit"],
        "machines": {"crafting-with-fluid": "assembling-machine-3"},
    })
    d2 = r2.json()
    ec = next(n for n in d2["nodes"] if n["id"] == "electronic-circuit")
    assert ec["produced"] is True
    assert set(ec["children"]) == {"copper-cable", "iron-plate"}
    assert ec["machines"] == pytest.approx(20 * 0.5 / 1.25)
    assert {"copper-cable", "iron-plate"} <= set(d2["supplied"])


def test_plan_build_from_frontier(b0_build):
    from aitorio.web.server import create_app

    if not (ROOT / "out" / "registry.json").exists():
        pytest.skip("out/registry.json missing")
    client = _client(create_app(b0_build["out_dir"]))
    payload = {
        "name": "ui_frontier_test",
        "targets": {"processing-unit": 0.1},
        "produced": ["electronic-circuit"],
        "machines": {"crafting": "assembling-machine-3", "crafting-with-fluid": "assembling-machine-3"},
        "tiers": {"belt_max": "transport-belt", "inserter_max": "inserter",
                  "pole_types": ["medium-electric-pole", "substation"]},
        "weights": {"alpha": 1.0, "beta": 1.0, "lambda_": 1.0},
        "seed": 1234,
    }
    r = client.post("/api/plan/build", json=payload)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["status"] == "ok", data
    assert data["errors"] == 0
    import yaml

    cfg = yaml.safe_load((ROOT / "out" / "ui" / "ui_frontier_test" / "config.yaml").read_text())
    assert set(cfg["supplied"]) == {"advanced-circuit", "sulfuric-acid", "copper-cable", "iron-plate"}
    assert set(cfg["allowed_recipes"]) == {"processing-unit", "electronic-circuit"}
    assert cfg["tiers"]["pole_types"] == ["medium-electric-pole", "substation"]
    assert "technologies" not in payload


def test_plan_build_rejects_bad_payload(b0_build):
    from aitorio.web.server import create_app

    if not (ROOT / "out" / "registry.json").exists():
        pytest.skip("out/registry.json missing")
    client = _client(create_app(b0_build["out_dir"]))
    assert client.post("/api/plan/build", json={"targets": {}}).status_code == 400
    bad = {"targets": {"electronic-circuit": 1}, "technologies": ["nope"]}
    assert client.post("/api/plan/build", json=bad).status_code == 400
    assert client.post("/api/run/select", json={"run": "/etc"}).status_code in (400, 404)


def test_underground_and_splitter_sprites(b0_build):
    from aitorio.web.server import create_app

    if not (ROOT / "out" / "registry.json").exists():
        pytest.skip("out/registry.json missing")
    client = _client(create_app(b0_build["out_dir"]))
    urls = [
        "/api/sprites/underground:transport-belt?direction=4&state=in&frame=0",
        "/api/sprites/underground:transport-belt?direction=4&state=out&frame=0",
        "/api/sprites/splitter?direction=0&frame=0",
        "/api/sprites/splitter?direction=4&frame=0",
        "/api/sprites/splitter?direction=8&frame=0",
        "/api/sprites/splitter?direction=12&frame=0",
    ]
    payloads = []
    for url in urls:
        r = client.get(url)
        assert r.status_code == 200, (url, r.text)
        assert r.headers.get("content-type", "").startswith("image/png")
        assert len(r.content) > 100
        payloads.append(r.content)
    # each direction is a different real sprite file/frame
    import hashlib

    assert len({hashlib.sha256(p).digest() for p in payloads[2:]}) == 4
    # underground input and output are distinct structure frames
    assert payloads[0] != payloads[1]


def test_icon_endpoint(b0_build):
    from aitorio.web.server import create_app

    if not (ROOT / "out" / "registry.json").exists():
        pytest.skip("out/registry.json missing")
    client = _client(create_app(b0_build["out_dir"]))
    r = client.get("/api/icons/iron-plate")
    assert r.status_code == 200
    assert r.headers.get("content-type", "").startswith("image/png")
    assert len(r.content) > 100
    # mipmap-strip icon: base is min(w,h)=64, not max(w,h)=120
    r3 = client.get("/api/icons/iron-gear-wheel")
    assert r3.status_code == 200
    assert r3.headers.get("x-aitorio-icon-base") == "64"
    from io import BytesIO

    from PIL import Image

    img = Image.open(BytesIO(r3.content))
    assert img.size == (64, 64)
    # unknown id degrades to a deterministic coloured square, never a 500
    r2 = client.get("/api/icons/no-such-item")
    assert r2.status_code == 200
    assert r2.headers.get("x-aitorio-icon") == "fallback"
    assert len(r2.content) > 100


def test_sprites_belt_row(b0_build):
    from aitorio.web.server import create_app

    if not (ROOT / "out" / "registry.json").exists():
        pytest.skip("out/registry.json missing")
    client = _client(create_app(b0_build["out_dir"]))
    r = client.get("/api/sprites/transport-belt", params={"row": 4, "frame": 0})
    assert r.status_code == 200
    assert r.headers.get("content-type", "").startswith("image/png")
    assert r.headers.get("x-aitorio-row") == "4"
    assert len(r.content) > 100


def test_icon_square_uses_base_not_mipmap_strip():
    """Synthetic 120x64 strip: only the 64x64 base icon may survive."""
    from PIL import Image

    from aitorio.web.server import _icon_square

    im = Image.new("RGBA", (120, 64), (0, 0, 0, 0))
    base = Image.new("RGBA", (64, 64), (255, 0, 0, 255))  # base icon = red
    im.alpha_composite(base, (0, 0))
    # mipmaps: green/blue/white squares to the right of the base
    for x, side, color in ((64, 32, (0, 255, 0, 255)),
                           (96, 16, (0, 0, 255, 255)),
                           (112, 8, (255, 255, 255, 255))):
        tile = Image.new("RGBA", (side, side), color)
        im.alpha_composite(tile, (x, 0))
    out, base_size = _icon_square(im)
    assert base_size == 64
    assert out.size == (64, 64)
    # no mipmap colour may leak into the result
    px = out.load()
    colors = {px[x, y] for x in range(64) for y in range(64) if px[x, y][3] > 0}
    assert all(c[0] > 200 and c[1] < 50 and c[2] < 50 for c in colors), colors
