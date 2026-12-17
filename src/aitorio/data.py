"""Data ingestion: locate Factorio, run ``--dump-data``, normalize the dump (W1)."""
from __future__ import annotations

import math
import os
import re
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .model import (
    BeltTier,
    Fluid,
    FluidBox,
    Ingredient,
    InserterTier,
    Item,
    Machine,
    PipeTier,
    PoleTier,
    Recipe,
    Registry,
    Technology,
)
from .util import read_json, sha256_file, write_json

MACHINE_TYPES = ("assembling-machine", "furnace")
# Space Age machine prototypes stay in the dump but are only used if explicitly allowed.
MACHINE_ALLOWLIST = {
    "assembling-machine-1", "assembling-machine-2", "assembling-machine-3",
    "stone-furnace", "steel-furnace", "electric-furnace",
    "chemical-plant", "oil-refinery", "centrifuge",
}
ELECTRIC_MACHINE_TYPES = {"assembling-machine", "furnace"}
DUMP_RELATIVE_PATH = Path("script-output/data-raw-dump.json")


class DataError(Exception):
    pass


def _windows_steam_roots() -> list[Path]:
    if sys.platform != "win32":
        return []
    import winreg

    roots: list[Path] = []
    for hive, key, value in (
        (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
    ):
        try:
            with winreg.OpenKey(hive, key) as handle:
                location, _ = winreg.QueryValueEx(handle, value)
            roots.append(Path(location))
        except OSError:
            continue
    for name in ("ProgramFiles(x86)", "ProgramFiles"):
        if folder := os.environ.get(name):
            roots.append(Path(folder) / "Steam")
    return roots


def _windows_installations():
    for steam in dict.fromkeys(_windows_steam_roots()):
        yield steam / "steamapps/common/Factorio"
        try:
            libraries = (steam / "steamapps/libraryfolders.vdf").read_text(encoding="utf-8-sig")
        except OSError:
            continue
        for folder in re.findall(r'"path"\s+"([^"]+)"', libraries):
            yield Path(folder.replace("\\\\", "\\")) / "steamapps/common/Factorio"
    if program_files := os.environ.get("ProgramFiles"):
        yield Path(program_files) / "Factorio"


def find_installation() -> Path:
    """Return the Factorio ``data`` directory, or raise with a helpful message."""
    if explicit := os.environ.get("AITORIO_FACTORIO_DATA"):
        data = Path(explicit).expanduser()
        if data.is_dir():
            return data
        raise DataError(f"AITORIO_FACTORIO_DATA is not a directory: {data}")
    candidates = [
        Path.home() / "Library/Application Support/Steam/steamapps/common/Factorio/factorio.app/Contents/data",
        Path("/Applications/factorio.app/Contents/data"),
        Path.home() / ".local/share/Steam/steamapps/common/Factorio/data",
    ]
    if sys.platform == "win32":
        candidates = [root / "data" for root in _windows_installations()]
        if binary := os.environ.get("AITORIO_FACTORIO_BIN"):
            candidates.insert(0, Path(binary).expanduser().parent.parent.parent / "data")
    for path in candidates:
        if path.is_dir():
            return path
    raise DataError(
        "Factorio data directory not found. Set AITORIO_FACTORIO_DATA to the install's 'data' folder."
    )


def find_binary() -> Path:
    if explicit := os.environ.get("AITORIO_FACTORIO_BIN"):
        binary = Path(explicit).expanduser()
        if binary.is_file():
            return binary
        raise DataError(f"AITORIO_FACTORIO_BIN is not a file: {binary}")
    candidates = [
        Path.home() / "Library/Application Support/Steam/steamapps/common/Factorio/factorio.app/Contents/MacOS/factorio",
        Path("/Applications/factorio.app/Contents/MacOS/factorio"),
    ]
    if sys.platform == "win32":
        candidates = [root / "bin/x64/factorio.exe" for root in _windows_installations()]
        if data := os.environ.get("AITORIO_FACTORIO_DATA"):
            candidates.insert(0, Path(data).expanduser().parent / "bin/x64/factorio.exe")
    for path in candidates:
        if path.is_file():
            return path
    raise DataError("Factorio binary not found. Set AITORIO_FACTORIO_BIN.")


def factorio_user_data() -> Path:
    if override := os.environ.get("AITORIO_FACTORIO_USER_DATA"):
        return Path(override).expanduser()
    if sys.platform == "win32":
        roaming = os.environ.get("APPDATA")
        return (Path(roaming) if roaming else Path.home() / "AppData/Roaming") / "Factorio"
    return Path.home() / "Library/Application Support/factorio"


def dump_data(out_dir: str | Path = "data/dump") -> dict[str, Any]:
    """Run ``factorio --dump-data`` and write a manifest. Returns manifest dict."""
    binary = find_binary().resolve()
    data_dir = find_installation().resolve()
    user_data = factorio_user_data().resolve()
    dump_path = user_data / DUMP_RELATIVE_PATH
    previous = dump_path.stat() if dump_path.is_file() else None
    with ExitStack() as cleanup:
        command = [str(binary), "--dump-data"]
        if os.environ.get("AITORIO_FACTORIO_USER_DATA") or os.environ.get("AITORIO_FACTORIO_DATA"):
            user_data.mkdir(parents=True, exist_ok=True)
            # Give the game's dump and the reader the same write-data directory.
            # Use a temporary config so the player's existing settings stay intact.
            config_dir = Path(cleanup.enter_context(TemporaryDirectory(dir=user_data)))
            config = config_dir / "config.ini"
            config.write_text(
                f"[path]\nread-data={data_dir.as_posix()}\nwrite-data={user_data.as_posix()}\n",
                encoding="utf-8",
            )
            command.extend(["--config", str(config)])
        try:
            proc = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace", timeout=600)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DataError(f"could not run factorio --dump-data: {exc}") from exc
    if proc.returncode != 0:
        tail = (proc.stderr.strip() or proc.stdout.strip())[-1200:]
        raise DataError(f"factorio --dump-data failed (exit {proc.returncode}): {tail}")
    if not dump_path.is_file():
        raise DataError(f"dump-data produced no file at {dump_path}; check AITORIO_FACTORIO_USER_DATA")
    stat = dump_path.stat()
    if previous is not None and previous.st_mtime_ns == stat.st_mtime_ns and previous.st_size == stat.st_size:
        raise DataError(f"factorio did not update the dump at {dump_path}; check AITORIO_FACTORIO_USER_DATA")
    base_info = read_json(data_dir / "base" / "info.json")
    manifest = {
        "game_version": base_info.get("version", "unknown"),
        "dump_path": str(dump_path),
        "dump_sha256": sha256_file(dump_path),
        "dump_size": stat.st_size,
        "data_dir": str(data_dir),
    }
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    write_json(out / "manifest.json", manifest)
    return manifest


def _dump_path(path: str | Path | None) -> Path:
    if path is None:
        manifest = Path("data/dump/manifest.json")
        if manifest.exists():
            path = read_json(manifest).get("dump_path")
        if not path:
            path = factorio_user_data() / DUMP_RELATIVE_PATH
    p = Path(path)
    if not p.is_file():
        raise DataError(f"dump not found at {p}; run `aitorio data dump`")
    return p


def load_dump(path: str | Path | None = None) -> dict[str, Any]:
    return read_json(_dump_path(path))


# ---------------------------------------------------------------------------
# value parsing
# ---------------------------------------------------------------------------
_UNITS = {"": 1.0, "w": 1.0, "kw": 1e3, "mw": 1e6, "gw": 1e9, "j": 1.0, "kj": 1e3, "mj": 1e6, "gj": 1e9}


def parse_number(val: Any) -> float:
    """Parse Factorio numeric strings like '75kW', '4MJ', '2kJ' (or numbers)."""
    if val is None:
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().lower().replace(" ", "")
    if not s:
        return 0.0
    num = ""
    for ch in s:
        if ch.isdigit() or ch in ".-+e":
            num += ch
        else:
            break
    unit = s[len(num):]
    try:
        return float(num) * _UNITS.get(unit, 1.0)
    except ValueError:
        return 0.0


def _collision_tiles(box: list[list[float]] | None, default: int = 1) -> tuple[int, int]:
    if not box or len(box) != 2:
        return default, default
    (x1, y1), (x2, y2) = box
    w = abs(x2 - x1)
    h = abs(y2 - y1)
    return max(1, math.ceil(w - 1e-6)), max(1, math.ceil(h - 1e-6))


# ---------------------------------------------------------------------------
# sprite extraction (DAT-07) — best effort, fallback friendly
# ---------------------------------------------------------------------------
def _walk_sprite_dicts(node: Any, acc: list[dict[str, Any]]) -> None:
    if isinstance(node, dict):
        if (
            isinstance(node.get("filename"), str)
            and isinstance(node.get("width"), (int, float))
            and isinstance(node.get("height"), (int, float))
        ):
            acc.append(node)
        for v in node.values():
            _walk_sprite_dicts(v, acc)
    elif isinstance(node, list):
        for v in node:
            _walk_sprite_dicts(v, acc)


def extract_sprite(proto: dict[str, Any], name: str) -> dict[str, Any] | None:
    acc: list[dict[str, Any]] = []
    _walk_sprite_dicts(proto, acc)
    if not acc:
        return None
    entity_dir = f"graphics/entity/{name}"
    best = None
    best_score = -1.0
    for s in acc:
        fn = s["filename"]
        w = float(s.get("width", 0))
        h = float(s.get("height", 0))
        score = w * h
        if entity_dir in fn or f"/{name}" in fn or f"/{name}." in fn:
            score *= 4.0
        if "graphics/entity" in fn:
            score *= 1.5
        if "frozen" in fn:
            score *= 0.03
        if "__space-age__" in fn:
            score *= 0.2
        if "__base__" in fn:
            score *= 1.3
        if s.get("draw_as_shadow"):
            score *= 0.4
        if score > best_score:
            best_score = score
            best = s
    if best is None:
        return None
    shift = best.get("shift") or [0, 0]
    return {
        "filename": best["filename"],
        "width": int(best.get("width", 0)),
        "height": int(best.get("height", 0)),
        "scale": float(best.get("scale", 1.0) or 1.0),
        "shift": [float(shift[0]), float(shift[1])],
        "frame_count": int(best.get("frame_count", 1) or 1),
        "line_length": int(best.get("line_length", 0) or 0),
        "draw_as_shadow": bool(best.get("draw_as_shadow", False)),
        "x": int(best.get("x", 0) or 0),
        "y": int(best.get("y", 0) or 0),
    }


# ---------------------------------------------------------------------------
# parsing
# ---------------------------------------------------------------------------
def _parse_items(dump: dict[str, Any]) -> tuple[dict[str, Item], dict[str, Fluid]]:
    items: dict[str, Item] = {}
    for name, p in dump.get("item", {}).items():
        hidden = "hidden" in (p.get("flags") or [])
        items[name] = Item(
            name=name,
            type=p.get("type", "item"),
            stack_size=int(p.get("stack_size", 1) or 1),
            fuel_value=parse_number(p.get("fuel_value")),
            flags=list(p.get("flags") or []),
            subgroup=p.get("subgroup"),
            order=p.get("order"),
            hidden=hidden,
            minable=False,
            icon=p.get("icon") if isinstance(p.get("icon"), str) else "",
        )
    fluids: dict[str, Fluid] = {}
    for name, p in dump.get("fluid", {}).items():
        fluids[name] = Fluid(
            name=name,
            type=p.get("type", "fluid"),
            base_color=[float(c) for c in (p.get("base_color") or [1, 1, 1])],
            flow_color=[float(c) for c in (p.get("flow_color") or [1, 1, 1])],
            default_temperature=float(p.get("default_temperature", 15) or 15),
            max_temperature=float(p.get("max_temperature", 15) or 15),
            subgroup=p.get("subgroup"),
            hidden="hidden" in (p.get("flags") or []),
            icon=p.get("icon") if isinstance(p.get("icon"), str) else "",
        )
    # mark minable items via resources
    minable = set()
    for _name, rp in dump.get("resource", {}).items():
        res = (rp.get("minable") or {}).get("result")
        if res:
            minable.add(res)
    # crude oil has no minable.result; it is a fluid
    for it in minable:
        if it in items:
            items[it].minable = True
    return items, fluids


def _parse_recipes(dump: dict[str, Any]) -> dict[str, Recipe]:
    out: dict[str, Recipe] = {}
    for name, p in dump.get("recipe", {}).items():
        if p.get("hidden") or "hidden" in (p.get("flags") or []):
            continue
        # abstract / parameterised recipes are not craftable production recipes
        if name.startswith("parameter-") or p.get("category") == "parameters" or "parameters" in (p.get("categories") or []):
            continue
        cats = p.get("categories") or ([p["category"]] if p.get("category") else ["crafting"])
        ings = [
            Ingredient(type=i.get("type", "item"), name=i.get("name", ""), amount=float(i.get("amount", 0)))
            for i in (p.get("ingredients") or [])
        ]
        results = p.get("results")
        if results is None:
            results = []
            if p.get("result"):
                results = [{"type": "item", "name": p["result"], "amount": p.get("result_count", 1)}]
        res = [
            Ingredient(type=r.get("type", "item"), name=r.get("name", ""), amount=float(r.get("amount", 0)))
            for r in results
            if float(r.get("probability", 1) or 1) >= 1.0
        ]
        out[name] = Recipe(
            name=name,
            category=cats[0],
            categories=list(cats),
            ingredients=ings,
            results=res,
            energy=float(p.get("energy_required", 0.5) or 0.5),
            hidden=False,
            enabled=bool(p.get("enabled", True)),
            allow_productivity=bool(p.get("allow_productivity", False)),
        )
    return out


def _parse_fluid_boxes(p: dict[str, Any]) -> list[FluidBox]:
    boxes: list[FluidBox] = []
    for fb in p.get("fluid_boxes") or []:
        ptype = fb.get("production_type", "input")
        conns = fb.get("pipe_connections") or []
        if not conns:
            boxes.append(FluidBox(x=0.0, y=0.0, production_type=ptype, connections=[]))
        for c in conns:
            pos = c.get("position") or [0, 0]
            boxes.append(
                FluidBox(
                    x=float(pos[0]),
                    y=float(pos[1]),
                    production_type=c.get("flow_direction", ptype),
                    connections=[int(c.get("direction", 0) or 0)],
                )
            )
    return boxes


def _parse_machines(dump: dict[str, Any]) -> dict[str, Machine]:
    out: dict[str, Machine] = {}
    for mtype in MACHINE_TYPES:
        for name, p in dump.get(mtype, {}).items():
            if name not in MACHINE_ALLOWLIST:
                continue
            w, h = _collision_tiles(p.get("collision_box"))
            es = p.get("energy_source") or {}
            cats = list(p.get("crafting_categories") or [])
            out[name] = Machine(
                name=name,
                type=mtype,
                width=w,
                height=h,
                collision_box=p.get("collision_box") or [],
                crafting_speed=float(p.get("crafting_speed", 1.0) or 1.0),
                energy_usage=parse_number(p.get("energy_usage")) if es.get("type", "electric") == "electric" else 0.0,
                energy_type=es.get("type", "electric"),
                categories=cats,
                fluid_boxes=_parse_fluid_boxes(p),
                hidden=False,
            )
    return out


def _parse_logistics(dump: dict[str, Any]):
    belts: dict[str, BeltTier] = {}
    ug = dump.get("underground-belt", {})
    for name, p in dump.get("transport-belt", {}).items():
        speed = float(p.get("speed", 0.03125) or 0.03125)
        # The dump keys underground belts by their own prototype name; the
        # transport belt points at it via ``related_underground_belt``.  A
        # missing link keeps the conservative yellow-belt gap.
        related = p.get("related_underground_belt")
        ub = ug.get(related, {}) if related else {}
        # ``max_distance`` is centre-to-centre; the number of tiles the tunnel
        # passes *under* (the pair gap) is one less.
        max_distance = int(ub.get("max_distance", 5) or 5)
        belts[name] = BeltTier(
            name=name,
            speed=speed,
            items_per_s=speed * 480.0,
            underground_max=max(1, max_distance - 1),
        )
    inserters: dict[str, InserterTier] = {}
    for name, p in dump.get("inserter", {}).items():
        rot = float(p.get("rotation_speed", 0.014) or 0.014)
        stack_size = int(p.get("stack_size", 0) or 0)
        if stack_size <= 0:
            bonus = int(p.get("stack_size_bonus", 0) or 0)
            stack_size = bonus if bonus > 0 else (4 if p.get("bulk") else 1)
        inserters[name] = InserterTier(
            name=name,
            rotation_speed=rot,
            items_per_s=rot * 60.0,
            reach=float(abs((p.get("pickup_position") or [0, -1])[1]) or 1.0),
            stack_size=max(1, stack_size),
        )
    pipes: dict[str, PipeTier] = {}
    pg_proto = (dump.get("pipe-to-ground", {}) or {}).get("pipe-to-ground") or {}
    # The real max distance lives on the underground pipe connection, not at the
    # prototype root.  Accept both (older dumps put it at the root).
    pg_max = 10
    for conn in (pg_proto.get("fluid_box") or {}).get("pipe_connections") or []:
        if conn.get("connection_type") == "underground" and conn.get("max_underground_distance"):
            pg_max = int(conn["max_underground_distance"])
            break
    else:
        pg_max = int(pg_proto.get("max_underground_distance", 10) or 10)
    for name in dump.get("pipe", {}).keys():
        pipes[name] = PipeTier(name=name, underground_max=0, capacity=100.0)
    for name in dump.get("pipe-to-ground", {}).keys():
        pipes[name] = PipeTier(name=name, underground_max=pg_max, capacity=100.0)
    for name in dump.get("pump", {}).keys():
        pipes[name] = PipeTier(name=name, underground_max=0, capacity=1000.0)
    poles: dict[str, PoleTier] = {}
    for name, p in dump.get("electric-pole", {}).items():
        w, h = _collision_tiles(p.get("collision_box"))
        poles[name] = PoleTier(
            name=name,
            supply_area=float(p.get("supply_area_distance", 2.5) or 2.5),
            wire_reach=float(p.get("maximum_wire_distance", 7.5) or 7.5),
            width=w,
            height=h,
        )
    return belts, inserters, pipes, poles


def _parse_sprites(dump: dict[str, Any], names: dict[str, str]) -> dict[str, dict[str, Any]]:
    """names: prototype name -> dump category."""
    sprites: dict[str, dict[str, Any]] = {}
    for name, cat in names.items():
        proto = dump.get(cat, {}).get(name)
        if not proto:
            continue
        if cat == "transport-belt":
            # belts use belt_animation_set.animation_set: one 128px frame per
            # (animation frame, direction); 16x20 grid in the base sprite sheet.
            bas = (proto.get("belt_animation_set") or {}).get("animation_set") or {}
            if bas.get("filename"):
                size = int(bas.get("size", 128) or 128)
                sprites[name] = {
                    "filename": bas.get("filename"),
                    "width": size,
                    "height": size,
                    "size": size,
                    "scale": float(bas.get("scale", 0.5) or 0.5),
                    "shift": [0.0, 0.0],
                    "frame_count": int(bas.get("frame_count", 1) or 1),
                    "direction_count": int(bas.get("direction_count", 20) or 20),
                    "line_length": int(bas.get("line_length", 0) or 0),
                    "draw_as_shadow": False,
                    "x": 0,
                    "y": 0,
                    "kind": "belt",
                }
                continue
        if cat == "inserter":
            # Keep the icon for schematic mode, plus platform/hand/positions for sprite mode.
            icon = proto.get("icon")
            platform = (proto.get("platform_picture") or {}).get("sheet") or {}
            hand = proto.get("hand_closed_picture") or {}
            spr: dict[str, Any] = {
                "filename": icon if isinstance(icon, str) else "",
                "width": 64,
                "height": 64,
                "size": 64,
                "scale": 1.0,
                "shift": [0.0, 0.0],
                "frame_count": 1,
                "direction_count": 1,
                "line_length": 0,
                "draw_as_shadow": False,
                "x": 0,
                "y": 0,
                "kind": "inserter",
                "icon": True,
            }
            if platform.get("filename"):
                spr["platform"] = {
                    "filename": platform["filename"],
                    "width": int(platform.get("width", 105) or 105),
                    "height": int(platform.get("height", 79) or 79),
                    "scale": float(platform.get("scale", 0.5) or 0.5),
                    "shift": [float(z) for z in (platform.get("shift") or [0, 0])],
                    "direction_count": 4,
                }
            if hand.get("filename"):
                spr["hand"] = {
                    "filename": hand["filename"],
                    "width": int(hand.get("width", 72) or 72),
                    "height": int(hand.get("height", 164) or 164),
                    "scale": float(hand.get("scale", 0.25) or 0.25),
                    "shift": [float(z) for z in (hand.get("shift") or [0, 0])],
                }
            spr["pickup_position"] = [float(z) for z in (proto.get("pickup_position") or [0, -1])]
            spr["insert_position"] = [float(z) for z in (proto.get("insert_position") or [0, 1])]
            sprites[name] = spr
            continue
        sprite = extract_sprite(proto, name)
        if sprite:
            sprite["kind"] = cat
            sprites[name] = sprite
    return sprites


def _parse_technologies(dump: dict[str, Any], recipes: dict[str, Recipe]) -> dict[str, Technology]:
    out: dict[str, Technology] = {}
    for name, p in dump.get("technology", {}).items():
        if p.get("hidden") or "hidden" in (p.get("flags") or []):
            continue
        unlocks: set[str] = set()
        for eff in p.get("effects") or []:
            if isinstance(eff, dict) and eff.get("type") == "unlock-recipe":
                r = eff.get("recipe")
                if isinstance(r, str) and r in recipes:
                    unlocks.add(r)
        unit = p.get("unit") or {}
        packs: list[str] = []
        for ing in (unit.get("ingredients") or []):
            if isinstance(ing, dict) and ing.get("name"):
                packs.append(str(ing["name"]))
            elif isinstance(ing, (list, tuple)) and ing:
                packs.append(str(ing[0]))
        tier = len(packs) if packs else 1
        out[name] = Technology(
            name=name,
            prerequisites=list(p.get("prerequisites") or []),
            unlocks=sorted(unlocks),
            science_packs=packs,
            unit_count=int(unit.get("count", 0) or 0),
            tier=tier,
        )
    return out


def _build_display_map(data_dir, items, fluids, recipes, machines, belts,
                       inserters, pipes, poles, technologies) -> dict[str, str]:
    from .i18n import CATEGORY_RU
    from .locale import build_display, load_locale

    try:
        all_display = build_display(load_locale(data_dir)) if data_dir is not None else {}
    except Exception:
        all_display = {}
    out: dict[str, str] = {}

    def put(kind: str, name: str) -> None:
        key = f"{kind}:{name}"
        out[key] = all_display.get(key, name)

    for name in items:
        key = f"item:{name}"
        value = (
            all_display.get(key)
            or all_display.get(f"entity:{name}")
            or all_display.get(f"equipment:{name}")
            or all_display.get(f"fluid:{name}")
            or name
        )
        if value == name and name.endswith("-barrel"):
            fluid = all_display.get(f"fluid:{name[:-7]}")
            if fluid:
                value = f"{fluid} (бочка)"
        if value == name:
            m = re.fullmatch(r"parameter-(\d+)", name)
            if m:
                value = f"Параметр {m.group(1)}"
        out[key] = value
    for name in fluids:
        put("fluid", name)
    for name, recipe in recipes.items():
        key = f"recipe:{name}"
        value = all_display.get(key)
        if not value:
            for res in sorted(recipe.results, key=lambda x: -x.amount):
                value = (
                    out.get(f"item:{res.name}")
                    or out.get(f"fluid:{res.name}")
                    or all_display.get(f"item:{res.name}")
                    or all_display.get(f"fluid:{res.name}")
                    or all_display.get(f"entity:{res.name}")
                    or all_display.get(f"equipment:{res.name}")
                )
                if value:
                    break
        out[key] = value or name
    for name in technologies:
        key = f"technology:{name}"
        value = all_display.get(key)
        if not value:
            m = re.fullmatch(r"(.+)-(\d+)", name)
            if m:
                base = all_display.get(f"technology:{m.group(1)}")
                if base:
                    value = f"{base} {m.group(2)}"
            if not value:
                for suffix in ("-1", "-2", "-3", "-4"):
                    base = all_display.get(f"technology:{name}{suffix}")
                    if base:
                        value = base
                        break
        out[key] = value or name
    for name in set(machines) | set(belts) | set(inserters) | set(pipes) | set(poles):
        put("entity", name)
    for category in {r.category for r in recipes.values()}:
        out[f"category:{category}"] = all_display.get(f"category:{category}") or CATEGORY_RU.get(category, category)
    return out


def parse_registry(dump_path: str | Path | None = None, data_dir: Path | None = None) -> Registry:
    path = _dump_path(dump_path)
    dump = read_json(path)
    items, fluids = _parse_items(dump)
    recipes = _parse_recipes(dump)
    machines = _parse_machines(dump)
    # Normalize to a craftable Nauvis registry (DAT-06): keep only recipes whose primary
    # category is served by an allowlisted machine and whose refs are known items/fluids.
    machine_cats: set[str] = set()
    for m in machines.values():
        machine_cats |= set(m.categories)
    known = set(items) | set(fluids)
    recipes = {
        n: r for n, r in recipes.items()
        if r.category in machine_cats and r.results
        and all(x.name in known for x in r.ingredients + r.results)
    }
    belts, inserters, pipes, poles = _parse_logistics(dump)

    names: dict[str, str] = {}
    names.update({n: "assembling-machine" for n in dump.get("assembling-machine", {})})
    names.update({n: "furnace" for n in dump.get("furnace", {})})
    names.update({n: "transport-belt" for n in dump.get("transport-belt", {})})
    names.update({n: "inserter" for n in dump.get("inserter", {})})
    names.update({n: "electric-pole" for n in dump.get("electric-pole", {})})
    names.update({n: "pipe" for n in dump.get("pipe", {})})
    names.update({n: "pipe-to-ground" for n in dump.get("pipe-to-ground", {})})
    names.update({n: "pump" for n in dump.get("pump", {})})
    # only resolve sprites for things we actually use
    used = {**{n: "assembling-machine" for n in machines if n in dump.get("assembling-machine", {})},
            **{n: "furnace" for n in machines if n in dump.get("furnace", {})},
            **{n: "transport-belt" for n in belts},
            **{n: "inserter" for n in inserters},
            **{n: "electric-pole" for n in poles},
            **{n: "pipe" for n in pipes if n in dump.get("pipe", {})}}
    sprites = _parse_sprites(dump, used)
    # Real splitter structures: one PNG per direction, frame 0 is static.
    for sname, sp in dump.get("splitter", {}).items():
        structure = sp.get("structure") or {}
        dirs: dict[str, dict[str, Any]] = {}
        for dname in ("north", "east", "south", "west"):
            sh = structure.get(dname) or {}
            if sh.get("filename"):
                dirs[dname] = {
                    "filename": sh["filename"],
                    "width": int(sh.get("width", 160) or 160),
                    "height": int(sh.get("height", 70) or 70),
                    "scale": float(sh.get("scale", 0.5) or 0.5),
                    "shift": [float(z) for z in (sh.get("shift") or [0, 0])],
                    "frame_count": int(sh.get("frame_count", 32) or 32),
                    "line_length": int(sh.get("line_length", 8) or 8),
                }
        if dirs:
            sprites[sname] = {"kind": "splitter", "directions": dirs,
                              "icon": sp.get("icon") if isinstance(sp.get("icon"), str) else ""}
    # Real underground structures: in/out (and side-loading) rows of 4 directions.
    for bname in belts:
        ug_name = bname.replace("transport-belt", "underground-belt")
        ug = dump.get("underground-belt", {}).get(ug_name)
        if not ug:
            continue
        structure = ug.get("structure") or {}
        states: dict[str, dict[str, Any]] = {}
        for state, key, default_y in (
            ("out", "direction_out", 0),
            ("in", "direction_in", 192),
            ("out_side", "direction_out_side_loading", 384),
            ("in_side", "direction_in_side_loading", 576),
        ):
            sheet = (structure.get(key) or {}).get("sheet") or {}
            if sheet.get("filename"):
                states[state] = {
                    "filename": sheet["filename"],
                    "size": int(sheet.get("width", 192) or 192),
                    "height": int(sheet.get("height", 192) or 192),
                    "y": int(sheet.get("y", default_y) or default_y),
                    "grid_width": int(sheet.get("width", 192) or 192),
                    "grid_height": int(sheet.get("height", 192) or 192),
                    "scale": float(sheet.get("scale", 0.5) or 0.5),
                }
        if states:
            sprites[f"underground:{bname}"] = {
                "kind": "underground", "states": states, "surface": bname,
                "icon": ug.get("icon") if isinstance(ug.get("icon"), str) else "",
            }
    # Pipe-to-ground: one directional picture per rotation (input/output share
    # the sprite; the role is carried by the model, not the art).
    pg_sprite = (dump.get("pipe-to-ground", {}) or {}).get("pipe-to-ground") or {}
    pg_pics = pg_sprite.get("pictures") or {}
    pg_dirs: dict[int, dict[str, Any]] = {}
    for name, direction in (("north", 0), ("east", 4), ("south", 8), ("west", 12)):
        pic = pg_pics.get(name)
        if not isinstance(pic, dict) or not pic.get("filename"):
            continue
        pg_dirs[direction] = {
            "filename": pic["filename"],
            "width": int(pic.get("width", 128) or 128),
            "height": int(pic.get("height", 128) or 128),
            "scale": float(pic.get("scale", 0.5) or 0.5),
            "shift": [float(z) for z in (pic.get("shift") or [0, 0])],
        }
    if pg_dirs:
        sprites["pipe-to-ground"] = {
            "kind": "pipe-to-ground", "directions": pg_dirs,
            "icon": pg_sprite.get("icon") if isinstance(pg_sprite.get("icon"), str) else "",
        }

    if data_dir is None:
        try:
            data_dir = find_installation()
        except DataError:
            data_dir = None
    game_version = ""
    mods: list[dict[str, Any]] = []
    if data_dir is not None:
        try:
            base = read_json(data_dir / "base" / "info.json")
            game_version = base.get("version", "")
        except Exception:
            pass
    # mods: from dump root keys are prototypes, version is best-effort
    dump_hash = sha256_file(path)

    technologies = _parse_technologies(dump, recipes)
    display = _build_display_map(data_dir, items, fluids, recipes, machines, belts,
                                 inserters, pipes, poles, technologies)
    return Registry(
        game_version=game_version,
        mods=mods,
        dump_hash=dump_hash,
        items=items,
        fluids=fluids,
        recipes=recipes,
        machines=machines,
        belts=belts,
        inserters=inserters,
        pipes=pipes,
        poles=poles,
        technologies=technologies,
        sprites=sprites,
        display=display,
    )


def save_registry(reg: Registry, path: str | Path = "out/registry.json") -> None:
    write_json(path, reg.model_dump())


def load_registry(path: str | Path = "out/registry.json") -> Registry:
    return Registry.model_validate(read_json(path))


def check_registry(reg: Registry) -> list[str]:
    """Referential integrity: recipe -> item/fluid -> machine categories."""
    problems: list[str] = []
    known = set(reg.items) | set(reg.fluids)
    for rname, r in reg.recipes.items():
        for ing in r.ingredients + r.results:
            if ing.name not in known:
                problems.append(f"recipe:{rname} references unknown {ing.type}:{ing.name}")
        if not any(r.category in m.categories for m in reg.machines.values()):
            problems.append(f"recipe:{rname} category '{r.category}' has no machine")
    return problems


def installation_root(data_dir: Path) -> Path:
    # data dir -> installation root that contains __base__/ etc.
    return data_dir.parent if data_dir.name == "data" else data_dir
