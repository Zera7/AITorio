from __future__ import annotations

import io
import xml.etree.ElementTree as ET

import pytest

from aitorio.cli import main

pytestmark = pytest.mark.slow


def test_verify_strict_b0(b0_build, capsys):
    rc = main(["verify", str(b0_build["out_dir"] + "/layout.json"), "--strict"])
    assert rc == 0


def test_inspect_ascii_nonempty(b0_build, capsys):
    rc = main(["inspect", str(b0_build["out_dir"] + "/layout.json"), "--format", "ascii"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "non_empty=True" in out or "non_empty=true" in out
    assert "M" in out


def test_svg_valid_and_counts(b0_build, tmp_path):
    svg = tmp_path / "b0.svg"
    rc = main(["render", str(b0_build["out_dir"] + "/layout.json"), "--svg", str(svg)])
    assert rc == 0
    root = ET.parse(svg).getroot()
    layout = b0_build["layout"]
    entities = [e for e in root.iter() if e.get("data-id")]
    assert len(entities) == len(layout.entities)
    assert {e.get("data-id") for e in entities} == {e.entity_id for e in layout.entities}
    assert all({"data-name", "data-x", "data-y", "data-direction"} <= e.attrib.keys() for e in entities)
    assert root.get("data-schema") == layout.schema_version and root.get("data-bbox")
    assert {e.get("data-net") for e in root.iter() if e.get("data-rate")} == {
        net.net_id for net in layout.nets if net.tiles
    }


def test_web_api_counts(b0_build):
    from fastapi.testclient import TestClient

    from aitorio.web.server import create_app

    app = create_app(b0_build["out_dir"])
    client = TestClient(app)
    lay = client.get("/api/layout").json()
    met = client.get("/api/metrics").json()
    val = client.get("/api/validation").json()
    assert len(lay["entities"]) == len(b0_build["layout"].entities)
    assert met["area_bbox"] == b0_build["metrics"].area_bbox
    assert val["status"] == "pass"


def test_sprite_endpoints_are_tile_images(b0_build):
    from fastapi.testclient import TestClient
    from PIL import Image

    from aitorio.web.server import create_app

    client = TestClient(create_app(b0_build["out_dir"]))
    for url in (
        "/api/sprites/transport-belt?direction=4",
        "/api/sprites/transport-belt?direction=0",
        "/api/sprites/inserter?direction=4",
    ):
        res = client.get(url)
        assert res.status_code == 200, url
        img = Image.open(io.BytesIO(res.content))
        assert img.size == (64, 64), (url, img.size)
