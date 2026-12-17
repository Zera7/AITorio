"""FastAPI backend for the local viewer + plan builder (W10)."""
from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

import yaml
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from ..data import find_installation
from ..i18n import i18n_payload
from ..model import Registry
from ..plan_api import PlanPayloadError, config_from_payload, frontier_payload, options_payload
from ..render import resolve_sprite_path

STATIC = Path(__file__).parent / "static"
ROOT = Path(__file__).resolve().parents[3]
OUT_ROOT = ROOT / "out"


def _icon_square(im):
    """Return the 64x64 base icon from a (possibly mipmap-strip) Factorio icon.

    Icon files often pack a 64px base icon plus 32/16/8 mipmaps in one strip
    (``iron-gear-wheel.png`` is 120x64).  The base is the top-left square whose
    side is ``min(width, height)``; using ``max`` includes several smaller
    icons and draws a cluster instead of one gear.
    """
    from PIL import Image

    base = min(im.width, im.height)
    return im.crop((0, 0, base, base)).resize((64, 64), Image.Resampling.LANCZOS), base



class RunSelect(BaseModel):
    run: str


def _pick_run(out_dir: str | Path | None) -> Path:
    if out_dir:
        p = Path(out_dir)
        if not p.is_absolute():
            p = (ROOT / p) if (ROOT / p).exists() else (OUT_ROOT / p)
        if (p / "layout.json").exists():
            return p
        if (p / "B0" / "layout.json").exists():
            return p / "B0"
        raise FileNotFoundError(f"no layout.json under {p}")
    if (OUT_ROOT / "B0" / "layout.json").exists():
        return OUT_ROOT / "B0"
    for cand in sorted(OUT_ROOT.glob("*/layout.json")):
        return cand.parent
    raise FileNotFoundError("no run found under out/; run `aitorio build configs/B0.yaml`")


def _resolve_run(value: str) -> Path:
    raw = Path(value)
    p = raw if raw.is_absolute() else ((ROOT / raw) if (ROOT / raw).exists() else (OUT_ROOT / raw))
    p = p.resolve()
    try:
        p.relative_to(OUT_ROOT.resolve())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="run must be inside out/") from exc
    if not (p / "layout.json").exists():
        raise HTTPException(status_code=404, detail=f"no layout.json in {p}")
    return p


def create_app(out_dir: str | Path | None = None, registry_path: str | Path = "out/registry.json") -> FastAPI:
    state = {"run": _pick_run(out_dir)}
    reg_file = Path(registry_path)
    if not reg_file.is_absolute():
        reg_file = ROOT / reg_file
    app = FastAPI(title="AITorio Viewer", version="0.1.0")

    def registry() -> Registry:
        if not reg_file.exists():
            raise HTTPException(status_code=503, detail="registry not found; run `aitorio data build`")
        return Registry.model_validate(json.loads(reg_file.read_text(encoding="utf-8")))

    def load(name: str, run: Path | None = None):
        p = (run or state["run"]) / name
        if not p.exists():
            raise HTTPException(status_code=404, detail=f"{name} not found in {p.parent}")
        return json.loads(p.read_text(encoding="utf-8"))

    @app.get("/api/layout")
    def api_layout():
        return JSONResponse(load("layout.json"))

    @app.get("/api/metrics")
    def api_metrics():
        return JSONResponse(load("metrics.json"))

    @app.get("/api/validation")
    def api_validation():
        return JSONResponse(load("validation.json"))

    @app.get("/api/health")
    def api_health():
        return {"status": "ok", "run": _rel(state["run"])}

    @app.get("/api/run")
    def api_run():
        return {"run": _rel(state["run"])}

    @app.post("/api/run/select")
    def api_run_select(body: RunSelect):
        state["run"] = _resolve_run(body.run)
        return {"status": "ok", "run": _rel(state["run"])}

    @app.get("/api/sprites/{name}")
    def api_sprite(name: str, row: int | None = Query(default=None),
                   frame: int = Query(default=0), direction: int | None = Query(default=None),
                   state: str = Query(default="in")):
        reg = registry()
        meta = reg.sprites.get(name)
        if not meta:
            raise HTTPException(status_code=404, detail="unknown sprite")
        try:
            install = find_installation()
        except Exception as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        kind = meta.get("kind")
        if kind == "underground":
            states = meta.get("states") or {}
            st = states.get(state) or states.get("in") or next(iter(states.values()), None)
            if st is None:
                raise HTTPException(status_code=404, detail="underground structure missing")
            p = resolve_sprite_path(st.get("filename", ""), install)
            if p is None:
                raise HTTPException(status_code=404, detail="sprite file missing")
            from PIL import Image

            size = int(st.get("size", 192) or 192)
            y0 = int(st.get("y", 0) or 0)
            idx = int((direction if direction is not None else 0) // 4) % 4
            try:
                im = Image.open(p).convert("RGBA")
                im = im.crop((idx * size, y0, (idx + 1) * size, y0 + size))
                scale = float(st.get("scale", 0.5) or 0.5)
                im = im.resize((max(1, int(round(size * scale))),
                                max(1, int(round(size * scale)))), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                im.save(buf, format="PNG")
                return Response(content=buf.getvalue(), media_type="image/png",
                                headers={"X-Aitorio-State": str(state),
                                         "X-Aitorio-Direction": str(direction)})
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(status_code=500, detail=f"underground crop failed: {exc}") from exc
        if kind == "splitter":
            dirs = meta.get("directions") or {}
            dname = {0: "north", 4: "east", 8: "south", 12: "west"}.get(
                direction if direction is not None else 0, "north")
            d = dirs.get(dname) or dirs.get("north")
            if d is None:
                raise HTTPException(status_code=404, detail="splitter structure missing")
            p = resolve_sprite_path(d.get("filename", ""), install)
            if p is None:
                raise HTTPException(status_code=404, detail="sprite file missing")
            from PIL import Image

            try:
                im = Image.open(p).convert("RGBA")
                w = int(d.get("width", 160) or 160)
                h = int(d.get("height", 70) or 70)
                im = im.crop((0, 0, w, h))
                scale = float(d.get("scale", 0.5) or 0.5)
                im = im.resize((max(1, int(round(w * scale))),
                                max(1, int(round(h * scale)))), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                im.save(buf, format="PNG")
                return Response(content=buf.getvalue(), media_type="image/png",
                                headers={"X-Aitorio-Direction": dname})
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(status_code=500, detail=f"splitter crop failed: {exc}") from exc
        p = resolve_sprite_path(meta.get("filename", ""), install)
        if p is None:
            raise HTTPException(status_code=404, detail="sprite file missing")
        if meta.get("kind") != "belt":
            if meta.get("kind") == "inserter" and meta.get("icon"):
                from PIL import Image

                try:
                    im = Image.open(p).convert("RGBA").crop((0, 0, 64, 64))
                    buf = io.BytesIO()
                    im.save(buf, format="PNG")
                    return Response(content=buf.getvalue(), media_type="image/png")
                except Exception as exc:  # noqa: BLE001
                    raise HTTPException(status_code=500, detail=f"sprite crop failed: {exc}") from exc
            return FileResponse(p, media_type="image/png")
        # crop a single belt frame: x = frame*size, y = row*size
        from PIL import Image

        size = int(meta.get("size", meta.get("width", 128)) or 128)
        rows = int(meta.get("direction_count", 20) or 20)
        frames = int(meta.get("frame_count", 1) or 1)
        if row is None:
            # straight rows for a bare direction (0=N,4=E,8=S,12=W)
            row = {0: 2, 4: 0, 8: 3, 12: 1}.get(direction if direction is not None else 4, 0)
        row = max(0, min(rows - 1, int(row)))
        frame = max(0, min(frames - 1, int(frame)))
        try:
            im = Image.open(p).convert("RGBA")
            box = (frame * size, row * size, (frame + 1) * size, (row + 1) * size)
            im = im.crop(box)
            scale = float(meta.get("scale", 0.5) or 0.5)
            if scale != 1.0:
                im = im.resize((max(1, int(round(size * scale))), max(1, int(round(size * scale)))),
                               Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            return Response(content=buf.getvalue(), media_type="image/png",
                            headers={"X-Aitorio-Row": str(row), "X-Aitorio-Frame": str(frame)})
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"sprite crop failed: {exc}") from exc

    @app.get("/api/icons/{item_id}")
    def api_icon(item_id: str):
        """Game icon for an item/fluid; deterministic coloured square as fallback."""
        reg = registry()
        proto = reg.items.get(item_id) or reg.fluids.get(item_id)
        icon_path = getattr(proto, "icon", "") if proto is not None else ""
        if icon_path:
            try:
                install = find_installation()
            except Exception:
                install = None
            p = resolve_sprite_path(icon_path, install) if install is not None else None
            if p is not None:
                try:
                    from PIL import Image

                    im = Image.open(p).convert("RGBA")
                    # Base icon of a mipmap strip (see _icon_square).
                    im, base = _icon_square(im)
                    buf = io.BytesIO()
                    im.save(buf, format="PNG")
                    return Response(content=buf.getvalue(), media_type="image/png",
                                    headers={"Cache-Control": "no-store",
                                             "X-Aitorio-Icon-Base": str(base)})
                except Exception:
                    pass
        import hashlib

        from PIL import Image, ImageDraw

        digest = hashlib.sha256((item_id or "?").encode("utf-8")).digest()
        color = (60 + digest[0] % 170, 60 + digest[1] % 170, 60 + digest[2] % 170)
        im = Image.new("RGBA", (64, 64), color + (255,))
        draw = ImageDraw.Draw(im)
        draw.rectangle([0, 0, 63, 63], outline=(24, 28, 24), width=4)
        letter = (item_id or "?")[:1].upper()
        draw.text((22, 22), letter, fill=(245, 245, 245))
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        return Response(content=buf.getvalue(), media_type="image/png",
                        headers={"X-Aitorio-Icon": "fallback",
                                 "Cache-Control": "no-store"})

    @app.get("/api/plan/options")
    def api_plan_options():
        reg = registry()
        current = {}
        try:
            current = load("layout.json").get("config", {})
        except HTTPException:
            current = {}
        return JSONResponse(options_payload(reg, current))

    @app.get("/api/i18n")
    def api_i18n():
        return JSONResponse(i18n_payload(registry().display))

    @app.post("/api/plan/frontier")
    def api_plan_frontier(payload: dict):
        try:
            return JSONResponse(frontier_payload(
                payload.get("targets") or {},
                payload.get("produced") or [],
                registry(),
                machines=payload.get("machines") or {},
                recipe_choices=payload.get("recipe_choices") or {},
            ))
        except PlanPayloadError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/plan/build")
    def api_plan_build(payload: dict):
        reg = registry()
        try:
            cfg = config_from_payload(payload, reg)
        except PlanPayloadError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        name = cfg["name"]
        out = OUT_ROOT / "ui" / name
        out.mkdir(parents=True, exist_ok=True)
        cfg_path = out / "config.yaml"
        cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
        try:
            proc = subprocess.run(
                [sys.executable, "-X", "utf8", "-m", "aitorio.cli", "--registry", str(reg_file),
                 "build", str(cfg_path), "--out", str(out)],
                cwd=ROOT, capture_output=True, encoding="utf-8", timeout=900,
            )
        except subprocess.TimeoutExpired:
            return JSONResponse({"status": "fail", "run": _rel(out), "out": str(out),
                                 "exit_code": -1, "message": "build timed out"}, status_code=200)
        errors = warnings = 0
        if (out / "validation.json").exists():
            v = json.loads((out / "validation.json").read_text(encoding="utf-8"))
            errors, warnings = v.get("errors", 0), v.get("warnings", 0)
        status = "ok" if proc.returncode == 0 and errors == 0 else "fail"
        if (out / "validation.json").exists():
            # The artifact was produced; switch to it so the viewer can show the
            # layout together with its honest validation errors.
            state["run"] = out
        return JSONResponse({
            "status": status, "run": _rel(out), "out": str(out),
            "exit_code": proc.returncode, "errors": errors, "warnings": warnings,
            "message": (proc.stdout or "").strip()[-2000:],
            "stderr_tail": (proc.stderr or "").strip()[-3000:],
        })

    @app.get("/", response_class=HTMLResponse)
    def index():
        return HTMLResponse((STATIC / "index.html").read_text(encoding="utf-8"))

    if STATIC.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")
    return app


def _rel(p: Path) -> str:
    try:
        return p.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return str(p)
