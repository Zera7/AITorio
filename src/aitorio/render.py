"""Rendering: sprite PNG composition and structural SVG (W9)."""
from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

from .data import find_installation
from .model import Entity, Layout, Registry

TILE = 32
ICON_VERSION = "0.9"  # cache-busting for /api/icons after the crop change
# Natural structure sizes (px at 32px/tile) for the base splitter PNGs served
# by /api/sprites/splitter.  Direction 0=N, 4=E, 8=S, 12=W.
_SPLITTER_NATURAL = {
    0: (80.0, 35.0),
    4: (45.0, 42.0),
    8: (82.0, 32.0),
    12: (45.0, 43.0),
}
_DIRS = {0: (0, -1), 4: (1, 0), 8: (0, 1), 12: (-1, 0)}
LAYER_ORDER = ["ground", "belts", "pipes", "machines", "inserters", "poles", "wires", "terminals"]
ITEM_COLORS = {
    "iron-plate": "#9fb4c7", "copper-plate": "#c87f4a", "copper-cable": "#d98b4a",
    "electronic-circuit": "#5fbf7a", "iron-gear-wheel": "#b0a58a",
    "transport-belt": "#c9b04a", "inserter": "#7a9fd0",
    "automation-science-pack": "#d64b4b", "logistic-science-pack": "#4bd08a",
    "chemical-science-pack": "#4b8ad6",
}
# Belt sprite rows in the 16x20 base sheet: east, west, north, south.
_BELT_ROWS = {0: 2, 4: 0, 8: 3, 12: 1}


class SpriteError(Exception):
    pass


def _install_root() -> Path | None:
    try:
        return find_installation()
    except Exception:
        return None


def resolve_sprite_path(filename: str, install: Path | None = None) -> Path | None:
    install = install or _install_root()
    if install is None or not filename:
        return None
    if filename.startswith("__"):
        parts = filename.split("/", 1)
        if len(parts) != 2:
            return None
        mod = parts[0].strip("_")
        p = install / mod / parts[1]
    else:
        p = install / filename
    return p if p.exists() else None


def _item_color(item: str | None) -> str:
    return ITEM_COLORS.get(item or "", "#888888")


def _lane_center(e: Entity, lane: int) -> tuple[float, float]:
    """Return the tile-centre anchor of one belt lane (E/W or N/S)."""
    if int(e.direction) in (4, 12):
        return e.x + 0.5, e.y + (0.25 if lane == 0 else 0.75)
    return e.x + (0.25 if lane == 0 else 0.75), e.y + 0.5


def _lane_attr_map(e: Entity) -> dict[str, str]:
    """Explicit lane->item attributes for machine-checkable SVG output."""
    if e.lanes:
        lanes = list(e.lanes)
    elif e.item:
        lanes = [e.item, e.item]
    else:
        lanes = []
    if not lanes:
        return {}
    pairs = [f"{idx}:{item}" for idx, item in enumerate(lanes)]
    out = {"data-lanes": ",".join(pairs)}
    for idx in range(2):
        out[f"data-lane-{idx}"] = lanes[idx] if idx < len(lanes) and lanes[idx] else ""
    return out


def icon_positions(layout: Layout) -> list[tuple[float, float, str]]:
    """Alt-mode icon anchors at object centres (machines, terminals, stubs)."""
    out: dict[tuple[int, int, str], tuple[float, float, str]] = {}
    for e in layout.entities:
        if e.kind == "machine" and e.product:
            key = (int(e.x), int(e.y), e.product)
            out[key] = (e.x + e.width / 2, e.y + e.height / 2, e.product)
        elif e.kind == "terminal" and e.item:
            key = (int(e.x), int(e.y), e.item)
            out[key] = (e.x + 0.5, e.y + 0.5, e.item)
        elif e.kind == "belt" and (e.extra or {}).get("role") in (
                "input_stub", "output_stub"):
            if e.lanes:
                for lane, item in enumerate(e.lanes):
                    cx, cy = _lane_center(e, lane)
                    key = (int(e.x), int(e.y), f"{item}@{lane}")
                    out[key] = (cx, cy, item)
            elif e.item:
                key = (int(e.x), int(e.y), e.item)
                out[key] = (e.x + 0.5, e.y + 0.5, e.item)
    return sorted(out.values(), key=lambda z: (z[1], z[0], z[2]))


def _fluid_color(reg: Registry, fluid: str | None) -> tuple[int, int, int]:
    if fluid and fluid in reg.fluids:
        c = reg.fluids[fluid].base_color
        return tuple(int(max(0, min(1, x)) * 255) for x in c[:3])  # type: ignore[return-value]
    return (120, 160, 200)


# ---------------------------------------------------------------------------
# SVG (structural, machine-checkable)
# ---------------------------------------------------------------------------
def render_svg(layout: Layout, path: str | Path) -> Path:
    b = layout.bbox
    margin = 4
    x0, y0 = b.min_x - margin, b.min_y - margin
    w = max(1, b.width + 2 * margin)
    h = max(1, b.height + 2 * margin)
    root = ET.Element("svg", {
        "xmlns": "http://www.w3.org/2000/svg",
        "version": "1.1",
        "width": str(w * TILE),
        "height": str(h * TILE),
        "viewBox": f"{x0 * TILE} {y0 * TILE} {w * TILE} {h * TILE}",
        "data-schema": layout.schema_version,
        "data-bbox": f"{b.min_x},{b.min_y},{b.max_x},{b.max_y}",
    })
    defs = ET.SubElement(root, "defs")
    ET.SubElement(defs, "style").text = (
        ".belt{stroke:#5a4a12;stroke-width:0.06}.pipe{stroke:#245;stroke-width:0.08}"
        ".machine{stroke:#111;stroke-width:0.12}.t{opacity:0.55}"
    )
    # nets first (below machines)
    nets_g = ET.SubElement(root, "g", {"data-layer": "nets"})
    for net in sorted(layout.nets, key=lambda n: n.net_id):
        pts = " ".join(f"{(x + 0.5) * TILE},{(y + 0.5) * TILE}" for x, y in net.tiles)
        if not pts:
            continue
        col = _item_color(net.item) if net.kind == "belt" else "#3b6ea5"
        ET.SubElement(nets_g, "polyline", {
            "points": pts, "fill": "none", "stroke": col, "stroke-width": "0.25",
            "opacity": "0.5", "data-net": net.net_id, "data-item": net.item,
            "data-kind": net.kind, "data-rate": str(net.rate),
        })
    # entities by layer
    for layer in LAYER_ORDER:
        g = ET.SubElement(root, "g", {"data-layer": layer})
        ents = [e for e in layout.entities if e.layer == layer]
        if layer == "machines":
            ents.sort(key=lambda e: (e.y + e.height, e.x))
        else:
            ents.sort(key=lambda e: e.entity_id)
        for e in ents:
            if e.kind == "terminal":
                fill = "#222" if (e.extra or {}).get("role") == "consumer" else "#111"
                attrib = {
                    "x": str(e.x * TILE), "y": str(e.y * TILE), "width": str(TILE * 1.2),
                    "height": str(TILE * 1.2), "fill": fill, "opacity": "0.85",
                    "data-id": e.entity_id, "data-name": e.name, "data-kind": e.kind,
                    "data-x": str(e.x), "data-y": str(e.y), "data-direction": str(e.direction),
                    "data-item": e.item or "",
                }
                if layer == "terminals":
                    ET.SubElement(g, "rect", attrib)
                continue
            if e.kind == "belt":
                ug = e.extra.get("underground")
                fill = _item_color(e.item)
                if ug in ("input", "output"):
                    entry_state = str((e.extra or {}).get(
                        "entry_state" if ug == "input" else "exit_state") or "")
                    # real underground structure sprite over the belt surface
                    ET.SubElement(g, "rect", {
                        "x": str(e.x * TILE), "y": str(e.y * TILE),
                        "width": str(TILE), "height": str(TILE),
                        "fill": fill, "class": "belt",
                        "data-id": e.entity_id, "data-name": e.name, "data-kind": "belt",
                        "data-x": str(e.x), "data-y": str(e.y), "data-direction": str(e.direction),
                        "data-net": e.net_id or "", "data-item": e.item or "",
                        "data-underground": str(ug), "data-pair-id": str(e.extra.get("pair_id", "")),
                        "data-pair-dist": str(e.extra.get("pair_dist", "")),
                        "data-entry": entry_state,
                        "data-shape": "underground_" + str(ug),
                        **_lane_attr_map(e),
                    })
                    side = entry_state == "side"
                    # An underground output is always a straight exit; a side
                    # merge belongs to the next tile, so never draw out_side.
                    st = ("in_side" if side else "in") if ug == "input" else "out"
                    ET.SubElement(g, "image", {
                        "href": f"/api/sprites/underground:{e.name}?state={st}"
                                f"&direction={e.direction}&frame=0",
                        "x": str((e.x - 1) * TILE), "y": str((e.y - 1) * TILE),
                        "width": str(TILE * 3), "height": str(TILE * 3),
                        "preserveAspectRatio": "xMidYMid meet",
                        "data-underground-sprite": st,
                        "data-entity-id": e.entity_id,
                    })
                    continue
                ET.SubElement(g, "rect", {
                    "x": str(e.x * TILE), "y": str(e.y * TILE), "width": str(TILE), "height": str(TILE),
                    "fill": "none", "class": "belt",
                    "data-id": e.entity_id, "data-name": e.name, "data-kind": "belt",
                    "data-x": str(e.x), "data-y": str(e.y), "data-direction": str(e.direction),
                    "data-net": e.net_id or "", "data-item": e.item or "",
                    "data-underground": "0",
                    "data-shape": e.shape or "",
                    "data-through": "1" if (e.extra or {}).get("through") else "",
                    "data-sprite-row": str(e.sprite_row if e.sprite_row is not None else ""),
                    **_lane_attr_map(e),
                })
                if e.lanes:
                    horizontal = int(e.direction) in (4, 12)
                    for lane, item in enumerate(e.lanes):
                        lx = e.x if horizontal else e.x + lane * 0.5
                        ly = e.y + lane * 0.5 if horizontal else e.y
                        lw = 1.0 if horizontal else 0.5
                        lh = 0.5 if horizontal else 1.0
                        ET.SubElement(g, "rect", {
                            "x": str(lx * TILE), "y": str(ly * TILE),
                            "width": str(lw * TILE), "height": str(lh * TILE),
                            "fill": _item_color(item), "opacity": "0.85",
                            "class": "belt-lane", "data-id": e.entity_id,
                            "data-kind": "belt", "data-lane": str(lane),
                            "data-item": item,
                            "data-x": str(e.x), "data-y": str(e.y),
                            "data-direction": str(e.direction),
                            "data-net": f"net:{item}",
                        })
                body_row = _BELT_ROWS.get(int(e.direction) % 16, 0)
                row = int(e.sprite_row) if e.sprite_row is not None else body_row
                ET.SubElement(g, "image", {
                    "href": f"/api/sprites/{e.name}?row={body_row}&frame=0",
                    "x": str((e.x - 0.5) * TILE), "y": str((e.y - 0.5) * TILE),
                    "width": str(2 * TILE), "height": str(2 * TILE),
                    "preserveAspectRatio": "xMidYMid meet",
                    "data-belt-body": "1", "data-entity-id": e.entity_id,
                })
                if row >= 12:
                    ET.SubElement(g, "image", {
                        "href": f"/api/sprites/{e.name}?row={row}&frame=0",
                        "x": str((e.x - 0.5) * TILE), "y": str((e.y - 0.5) * TILE),
                        "width": str(2 * TILE), "height": str(2 * TILE),
                        "preserveAspectRatio": "xMidYMid meet",
                        "data-belt-cap": "1", "data-entity-id": e.entity_id,
                    })
            elif e.kind == "splitter":
                extra = e.extra or {}
                ET.SubElement(g, "rect", {
                    "x": str(e.x * TILE), "y": str(e.y * TILE),
                    "width": str(e.width * TILE), "height": str(e.height * TILE),
                    "fill": "none", "class": "machine", "rx": "2",
                    "data-id": e.entity_id, "data-name": e.name, "data-kind": "splitter",
                    "data-x": str(e.x), "data-y": str(e.y),
                    "data-direction": str(e.direction), "data-net": e.net_id or "",
                    "data-item": e.item or "", "data-splitter": "1",
                })
                # Belt surface under every footprint cell, then the structure.
                belt_name = str(extra.get("belt") or "transport-belt")
                belt_row = _BELT_ROWS.get(int(e.direction) % 16, 0)
                for i in range(e.width):
                    for j in range(e.height):
                        ET.SubElement(g, "image", {
                            "href": f"/api/sprites/{belt_name}?row={belt_row}&frame=0",
                            "x": str((e.x + i - 0.5) * TILE),
                            "y": str((e.y + j - 0.5) * TILE),
                            "width": str(2 * TILE), "height": str(2 * TILE),
                            "preserveAspectRatio": "xMidYMid meet",
                            "data-splitter-underlay": "1", "data-entity-id": e.entity_id,
                        })
                # Natural structure size (server PNG is already 32px/tile and
                # direction-specific); never stretch it to footprint + 1 tile.
                shift = extra.get("sprite_shift") or [0, 0]
                size = extra.get("sprite_size")
                if isinstance(size, list) and len(size) == 2:
                    sw, sh = float(size[0]), float(size[1])
                else:
                    sw, sh = _SPLITTER_NATURAL.get(e.direction,
                                                   (e.width * TILE, e.height * TILE))
                cx = (e.x + e.width / 2 + float(shift[0])) * TILE
                cy = (e.y + e.height / 2 + float(shift[1])) * TILE
                ET.SubElement(g, "image", {
                    "href": f"/api/sprites/{e.name}?direction={e.direction}&frame=0",
                    "x": str(cx - sw / 2), "y": str(cy - sh / 2),
                    "width": str(sw), "height": str(sh),
                    "preserveAspectRatio": "xMidYMid meet",
                    "data-splitter-sprite": "1", "data-entity-id": e.entity_id,
                })
            elif e.kind == "pipe":
                fcol = _fluid_color(reg_of(layout), e.fluid)
                ET.SubElement(g, "rect", {
                    "x": str(e.x * TILE + TILE * 0.25), "y": str(e.y * TILE + TILE * 0.25),
                    "width": str(TILE * 0.5), "height": str(TILE * 0.5),
                    "fill": f"rgb({fcol[0]},{fcol[1]},{fcol[2]})", "class": "pipe",
                    "data-id": e.entity_id, "data-name": e.name, "data-kind": "pipe",
                    "data-x": str(e.x), "data-y": str(e.y), "data-direction": str(e.direction),
                    "data-net": e.net_id or "", "data-fluid": e.fluid or "",
                })
            elif e.kind == "pole":
                cx, cy = (e.x + 0.5) * TILE, (e.y + 0.5) * TILE
                ET.SubElement(g, "circle", {
                    "cx": str(cx), "cy": str(cy), "r": str(TILE * 0.35), "fill": "#b8892a",
                    "data-id": e.entity_id, "data-name": e.name, "data-kind": "pole",
                    "data-x": str(e.x), "data-y": str(e.y), "data-direction": str(e.direction),
                })
            elif e.kind == "inserter":
                role = (e.extra or {}).get("role")
                color = "#4a90d9" if role == "input" else "#4caf50"
                pickup = e.pickup_direction if e.pickup_direction is not None else e.direction
                drop = e.drop_direction if e.drop_direction is not None else e.direction
                pdx, pdy = _DIRS.get(pickup, (0, 0))
                ddx, ddy = _DIRS.get(drop, (0, 0))
                pdist = max(1, int(e.pickup_distance))
                ddist = max(1, int(e.drop_distance))
                pxc, pyc = (e.x + 0.5 + pdx * pdist) * TILE, (e.y + 0.5 + pdy * pdist) * TILE
                dxc, dyc = (e.x + 0.5 + ddx * ddist) * TILE, (e.y + 0.5 + ddy * ddist) * TILE
                ET.SubElement(g, "rect", {
                    "x": str(e.x * TILE + TILE * 0.15), "y": str(e.y * TILE + TILE * 0.15),
                    "width": str(TILE * 0.7), "height": str(TILE * 0.7),
                    "fill": "#8fb0d8", "class": "machine", "rx": "3",
                    "data-id": e.entity_id, "data-name": e.name, "data-kind": "inserter",
                    "data-x": str(e.x), "data-y": str(e.y), "data-direction": str(e.direction),
                    "data-pickup-direction": str(pickup), "data-drop-direction": str(drop),
                    "data-role": role or "", "data-item": e.item or "",
                    **({"data-items": ",".join(e.items)} if e.items else {}),
                })
                if (ddx, ddy) != (0, 0):
                    hx, hy = dxc, dyc
                    bx, by = hx - ddx * 9, hy - ddy * 9
                    ET.SubElement(g, "line", {
                        "x1": str(pxc), "y1": str(pyc), "x2": str(bx), "y2": str(by),
                        "stroke": color, "stroke-width": str(TILE * 0.12),
                        "data-arrow": "inserter",
                    })
                    ET.SubElement(g, "polygon", {
                        "points": f"{hx},{hy} {bx - ddy * 5},{by + ddx * 5} {bx + ddy * 5},{by - ddx * 5}",
                        "fill": color, "data-arrow": "head",
                    })
                    ET.SubElement(g, "circle", {
                        "cx": str(pxc), "cy": str(pyc), "r": str(TILE * 0.16),
                        "fill": color, "data-pickup": "1",
                    })
            else:
                fill = "#6c7a89"
                ET.SubElement(g, "rect", {
                    "x": str(e.x * TILE), "y": str(e.y * TILE),
                    "width": str(e.width * TILE), "height": str(e.height * TILE),
                    "fill": fill, "class": "machine", "rx": "2",
                    "data-id": e.entity_id, "data-name": e.name, "data-kind": e.kind,
                    "data-x": str(e.x), "data-y": str(e.y), "data-direction": str(e.direction),
                    "data-recipe": e.recipe or "", "data-block": e.block_id or "",
                })
    # alt-mode resource icons (machines, terminals, port stubs, net ends)
    ig = ET.SubElement(root, "g", {"data-layer": "icons"})
    for fx, fy, item in icon_positions(layout):
        ET.SubElement(ig, "image", {
            "href": f"/api/icons/{item}?v={ICON_VERSION}", "x": str((fx - 0.35) * TILE),
            "y": str((fy - 0.35) * TILE), "width": str(TILE * 0.7), "height": str(TILE * 0.7),
            "data-icon": item, "data-kind": "resource-icon",
        })
    # wires on top
    wg = ET.SubElement(root, "g", {"data-layer": "wires"})
    for wire in sorted(layout.wires, key=lambda w: w.wire_id):
        ax, ay = (wire.a[0] + 0.5) * TILE, (wire.a[1] + 0.5) * TILE
        bx, by = (wire.b[0] + 0.5) * TILE, (wire.b[1] + 0.5) * TILE
        ET.SubElement(wg, "line", {
            "x1": str(ax), "y1": str(ay), "x2": str(bx), "y2": str(by),
            "stroke": "#c9a227", "stroke-width": "0.08", "data-wire": wire.wire_id,
            "data-a": f"{wire.a[0]},{wire.a[1]}", "data-b": f"{wire.b[0]},{wire.b[1]}",
        })
    tree = ET.ElementTree(root)
    ET.indent(tree, space="  ")
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tree.write(p, encoding="utf-8", xml_declaration=True)
    return p


def inserter_platform_frame(direction: int) -> int:
    """Sprite4Way frame index for a Factorio direction (0=N, 4=E, 8=S, 12=W)."""
    return (int(direction) // 4) % 4


def reg_of(layout: Layout) -> Registry:
    # lightweight fluid colours from layout entities are enough for SVG; use a stub registry
    from .model import Fluid

    reg = Registry()
    for e in layout.entities:
        if e.fluid and e.fluid not in reg.fluids:
            reg.fluids[e.fluid] = Fluid(name=e.fluid, base_color=[0.3, 0.5, 0.7])
    return reg


# ---------------------------------------------------------------------------
# PNG
# ---------------------------------------------------------------------------
def render_png(layout: Layout, reg: Registry, path: str | Path, tile_px: int = TILE) -> Path:
    from PIL import Image, ImageDraw

    b = layout.bbox
    margin = 4
    w = max(1, b.width + 2 * margin)
    h = max(1, b.height + 2 * margin)
    img = Image.new("RGB", (w * tile_px, h * tile_px), (46, 52, 43))
    draw = ImageDraw.Draw(img)

    def px(tx, ty):
        return ((tx - b.min_x + margin) * tile_px, (ty - b.min_y + margin) * tile_px)

    # ground grid
    for gx in range(0, w + 1, 1):
        x = gx * tile_px
        draw.line([(x, 0), (x, h * tile_px)], fill=(54, 60, 50))
    for gy in range(0, h + 1, 1):
        y = gy * tile_px
        draw.line([(0, y), (w * tile_px, y)], fill=(54, 60, 50))

    install = _install_root()
    sprite_cache: dict[str, object] = {}

    def get_sprite(name: str, direction: int = 0, row: int | None = None):
        key = f"{name}:{direction}:{row}"
        if key in sprite_cache:
            return sprite_cache[key]
        meta = reg.sprites.get(name)
        image = None
        if meta and meta.get("filename"):
            p = resolve_sprite_path(meta["filename"], install)
            if p is not None:
                try:
                    im = Image.open(p).convert("RGBA")
                    kind = meta.get("kind")
                    if kind == "belt":
                        size = int(meta.get("size", meta.get("width", 128)) or 128)
                        rows = int(meta.get("direction_count", 20) or 20)
                        r = row if row is not None else _BELT_ROWS.get(int(direction) % 16, 0)
                        r = min(max(0, int(r)), rows - 1)
                        im = im.crop((0, r * size, size, (r + 1) * size))
                        sc = float(meta.get("scale", 0.5) or 0.5)
                        pxs = max(1, int(round(size * sc)))
                        im = im.resize((pxs, pxs), Image.Resampling.LANCZOS)
                    elif kind == "inserter" and meta.get("icon"):
                        im = im.crop((0, 0, 64, 64))
                    else:
                        fw = int(meta.get("width", im.width))
                        fh = int(meta.get("height", im.height))
                        ox = int(meta.get("x", 0))
                        oy = int(meta.get("y", 0))
                        im = im.crop((ox, oy, ox + fw, oy + fh))
                        sc = float(meta.get("scale", 1.0)) or 1.0
                        nw = max(1, int(round(fw * sc)))
                        nh = max(1, int(round(fh * sc)))
                        im = im.resize((nw, nh), Image.Resampling.LANCZOS)
                    image = im
                except Exception:
                    image = None
        sprite_cache[key] = image
        return image

    def get_platform(name: str, direction: int):
        key = f"platform:{name}:{direction}"
        if key in sprite_cache:
            return sprite_cache[key]
        image = None
        meta = reg.sprites.get(name) or {}
        pm = meta.get("platform")
        if pm and pm.get("filename"):
            p = resolve_sprite_path(pm["filename"], install)
            if p is not None:
                try:
                    im = Image.open(p).convert("RGBA")
                    fw = int(pm.get("width", 105) or 105)
                    fh = int(pm.get("height", 79) or 79)
                    idx = inserter_platform_frame(direction)
                    im = im.crop((idx * fw, 0, (idx + 1) * fw, fh))
                    sc = float(pm.get("scale", 0.5) or 0.5)
                    im = im.resize((max(1, int(round(fw * sc))), max(1, int(round(fh * sc)))),
                                   Image.Resampling.LANCZOS)
                    image = im
                except Exception:
                    image = None
        sprite_cache[key] = image
        return image

    def get_underground(name: str, direction: int, state: str):
        key = f"ug:{name}:{direction}:{state}"
        if key in sprite_cache:
            return sprite_cache[key]
        image = None
        meta = reg.sprites.get(f"underground:{name}") or {}
        states = meta.get("states") or {}
        fallback = state[:-5] if state.endswith("_side") else "in"
        st = states.get(state) or states.get(fallback) or states.get("in")
        if st and st.get("filename"):
            p = resolve_sprite_path(st["filename"], install)
            if p is not None:
                try:
                    im = Image.open(p).convert("RGBA")
                    size = int(st.get("size", 192) or 192)
                    y0 = int(st.get("y", 0) or 0)
                    idx = int(direction) // 4 % 4
                    cell = im.crop((idx * size, y0, (idx + 1) * size, y0 + size))
                    sc = float(st.get("scale", 0.5) or 0.5)
                    cell = cell.resize((max(1, int(round(cell.width * sc))),
                                        max(1, int(round(cell.height * sc)))),
                                       Image.Resampling.LANCZOS)
                    image = cell
                except Exception:
                    image = None
        sprite_cache[key] = image
        return image

    def get_splitter(name: str, direction: int):
        key = f"split:{name}:{direction}"
        if key in sprite_cache:
            return sprite_cache[key]
        image = None
        meta = reg.sprites.get(name) or reg.sprites.get("splitter") or {}
        dirs = meta.get("directions") or {}
        dname = {0: "north", 4: "east", 8: "south", 12: "west"}.get(int(direction) % 16, "north")
        d = dirs.get(dname)
        if d and d.get("filename"):
            p = resolve_sprite_path(d["filename"], install)
            if p is not None:
                try:
                    im = Image.open(p).convert("RGBA")
                    w = int(d.get("width", 160) or 160)
                    h = int(d.get("height", 70) or 70)
                    cell = im.crop((0, 0, w, h))
                    bbox = cell.getbbox()
                    if bbox:
                        cell = cell.crop(bbox)
                    sc = float(d.get("scale", 0.5) or 0.5)
                    cell = cell.resize((max(1, int(round(cell.width * sc))),
                                        max(1, int(round(cell.height * sc)))),
                                       Image.Resampling.LANCZOS)
                    image = cell
                except Exception:
                    image = None
        sprite_cache[key] = image
        return image

    def get_icon(item: str | None):
        if not item:
            return None
        key = f"icon:{item}"
        if key in sprite_cache:
            return sprite_cache[key]
        image = None
        proto = reg.items.get(item) or reg.fluids.get(item)
        icon = getattr(proto, "icon", "") if proto is not None else ""
        if icon:
            p = resolve_sprite_path(icon, install)
            if p is not None:
                try:
                    im = Image.open(p).convert("RGBA")
                    side = max(im.width, im.height)
                    im = im.crop((0, 0, side, side)).resize(
                        (64, 64), Image.Resampling.LANCZOS)
                    image = im
                except Exception:
                    image = None
        sprite_cache[key] = image
        return image

    # belts, underground entries/exits & pipes
    for e in layout.entities:
        ug = e.extra.get("underground")
        if e.kind == "belt" and ug in ("input", "output"):
            x, y = px(e.x, e.y)
            # belt surface underneath, then the real underground structure
            surface_row = _BELT_ROWS.get(int(e.direction) % 16, 0)
            base = get_sprite(e.name, e.direction, surface_row)
            if base is not None:
                side = tile_px * 2
                tmp = base.resize((side, side), Image.Resampling.LANCZOS)
                img.paste(tmp, (x - tile_px // 2, y - tile_px // 2), tmp)
            else:
                draw.rectangle([x + 2, y + 2, x + tile_px - 2, y + tile_px - 2],
                               fill=_hex(_item_color(e.item)))
            entry_state = str((e.extra or {}).get(
                "entry_state" if ug == "input" else "exit_state") or "")
            side = entry_state == "side"
            # Underground outputs are always straight (`out`); only inputs can
            # use the side-loading sprite.
            state = ("in_side" if side else "in") if ug == "input" else "out"
            ug_spr = get_underground(e.name, e.direction, state)
            if ug_spr is not None:
                img.paste(ug_spr, (x + tile_px // 2 - ug_spr.width // 2,
                                   y + tile_px // 2 - ug_spr.height // 2), ug_spr)
        elif e.kind == "belt":
            x, y = px(e.x, e.y)
            body_row = _BELT_ROWS.get(int(e.direction) % 16, 0)
            row = int(e.sprite_row) if e.sprite_row is not None else body_row
            side = max(1, tile_px * 2)
            drawn = False
            if row >= 12:
                # cap rows are thin overlays: body first, then the cap
                body = get_sprite(e.name, e.direction, body_row)
                if body is not None:
                    body = body.resize((side, side), Image.Resampling.LANCZOS)
                    img.paste(body, (x - tile_px // 2, y - tile_px // 2), body)
                    drawn = True
                cap = get_sprite(e.name, e.direction, row)
                if cap is not None:
                    cap = cap.resize((side, side), Image.Resampling.LANCZOS)
                    img.paste(cap, (x - tile_px // 2, y - tile_px // 2), cap)
            else:
                spr = get_sprite(e.name, e.direction, row)
                if spr is not None:
                    spr = spr.resize((side, side), Image.Resampling.LANCZOS)
                    img.paste(spr, (x - tile_px // 2, y - tile_px // 2), spr)
                    drawn = True
            if not drawn:
                col = _hex(_item_color(e.item))
                draw.rectangle([x + 2, y + 2, x + tile_px - 2, y + tile_px - 2], fill=col)
            if e.lanes:
                horizontal = int(e.direction) in (4, 12)
                for lane, item in enumerate(e.lanes):
                    half = tile_px // 2
                    if horizontal:
                        box = [x + 3, y + lane * half + 2, x + tile_px - 3,
                               y + (lane + 1) * half - 2]
                    else:
                        box = [x + lane * half + 2, y + 3,
                               x + (lane + 1) * half - 2, y + tile_px - 3]
                    draw.rectangle(box, fill=_hex(_item_color(item)))
        elif e.kind == "pipe":
            x, y = px(e.x, e.y)
            col = _fluid_color(reg, e.fluid)
            draw.rectangle([x + 6, y + 6, x + tile_px - 6, y + tile_px - 6], fill=col)

    # splitters (2x1/1x2) — real game structure, fallback coloured rectangle
    for e in layout.entities:
        if e.kind != "splitter":
            continue
        x, y = px(e.x, e.y)
        wpx, hpx = e.width * tile_px, e.height * tile_px
        extra = e.extra or {}
        belt_name = extra.get("belt") or "transport-belt"
        belt_row = _BELT_ROWS.get(int(e.direction) % 16, 0)
        under = get_sprite(belt_name, e.direction, belt_row)
        if under is not None:
            side = tile_px * 2
            under = under.resize((side, side), Image.Resampling.LANCZOS)
            for i in range(e.width):
                for j in range(e.height):
                    img.paste(under, (x + i * tile_px - tile_px // 2,
                                     y + j * tile_px - tile_px // 2), under)
        spr = get_splitter(e.name, e.direction)
        if spr is not None:
            shift = extra.get("sprite_shift") or [0, 0]
            cx = x + wpx // 2 + int(round(float(shift[0]) * tile_px))
            cy = y + hpx // 2 + int(round(float(shift[1]) * tile_px))
            img.paste(spr, (cx - spr.width // 2, cy - spr.height // 2), spr)
        elif under is None:
            draw.rectangle([x + 3, y + 3, x + wpx - 3, y + hpx - 3],
                           fill=_hex(_item_color(e.item)), outline=(20, 20, 20), width=2)

    # machines y-sorted with real sprites
    machines = [e for e in layout.entities if e.kind == "machine"]
    machines.sort(key=lambda e: (e.y + e.height, e.x))
    for e in machines:
        x, y = px(e.x, e.y)
        spr = get_sprite(e.name)
        if spr is not None:
            sx = x
            sy = y
            img.paste(spr, (sx, sy), spr)
        else:
            draw.rectangle([x, y, x + e.width * tile_px, y + e.height * tile_px],
                           fill=(110, 122, 138), outline=(30, 30, 30))
            draw.text((x + 4, y + 4), (e.name or "?")[:6], fill=(255, 255, 255))

    # inserters: direction-specific platform + pickup→drop arrow
    for e in layout.entities:
        if e.kind == "inserter":
            x, y = px(e.x, e.y)
            role = (e.extra or {}).get("role")
            color = (74, 144, 217) if role == "input" else (76, 175, 80)
            plat = get_platform(e.name, e.direction)
            if plat is not None:
                img.paste(plat, (x + tile_px // 2 - plat.width // 2,
                                 y + tile_px // 2 - plat.height // 2), plat)
            else:
                draw.ellipse([x + 6, y + 6, x + tile_px - 6, y + tile_px - 6], fill=(120, 150, 190))
            pickup = e.pickup_direction if e.pickup_direction is not None else e.direction
            drop = e.drop_direction if e.drop_direction is not None else e.direction
            pdx, pdy = _DIRS.get(pickup, (0, 0))
            ddx, ddy = _DIRS.get(drop, (0, 0))
            pdist = max(1, int(e.pickup_distance))
            ddist = max(1, int(e.drop_distance))
            cx, cy = x + tile_px / 2, y + tile_px / 2
            sx, sy = cx + pdx * tile_px * pdist, cy + pdy * tile_px * pdist
            ex, ey = cx + ddx * tile_px * ddist, cy + ddy * tile_px * ddist
            if (ddx, ddy) != (0, 0):
                wdt = max(2, tile_px // 10)
                draw.line([(sx, sy), (ex - ddx * tile_px * 0.25, ey - ddy * tile_px * 0.25)],
                          fill=color, width=wdt)
                tip = (ex - ddx * tile_px * 0.15, ey - ddy * tile_px * 0.15)
                bxx, byy = tip[0] - ddx * 7, tip[1] - ddy * 7
                draw.polygon([tip, (bxx - ddy * 5, byy + ddx * 5), (bxx + ddy * 5, byy - ddx * 5)],
                             fill=color)
                draw.ellipse([sx - 4, sy - 4, sx + 4, sy + 4], fill=color)

    # alt-mode resource icons: machines, terminals, port stubs/net ends
    for fx, fy, item in icon_positions(layout):
        cx = (fx - b.min_x + margin) * tile_px
        cy = (fy - b.min_y + margin) * tile_px
        rad = int(tile_px * 0.36)
        draw.ellipse([cx - rad, cy - rad, cx + rad, cy + rad],
                     fill=(22, 26, 22), outline=(190, 200, 180))
        icon = get_icon(item)
        if icon is not None:
            side = max(8, int(tile_px * 0.72))
            tmp = icon.resize((side, side), Image.Resampling.LANCZOS)
            img.paste(tmp, (int(cx - side / 2), int(cy - side / 2)), tmp)

    # wires
    for wire in layout.wires:
        ax, ay = px(wire.a[0], wire.a[1])
        bx, by = px(wire.b[0], wire.b[1])
        draw.line([(ax + tile_px // 2, ay + tile_px // 2), (bx + tile_px // 2, by + tile_px // 2)],
                  fill=(201, 162, 39), width=2)
    # poles
    for e in layout.entities:
        if e.kind == "pole":
            x, y = px(e.x, e.y)
            draw.ellipse([x + 10, y + 10, x + tile_px - 10, y + tile_px - 10], fill=(184, 137, 42))
    # terminals
    for e in layout.entities:
        if e.kind == "terminal":
            x, y = px(e.x, e.y)
            role = (e.extra or {}).get("role")
            col = (30, 30, 30) if role == "consumer" else (0, 0, 0)
            draw.rectangle([x, y, x + tile_px, y + tile_px], outline=col, width=2)
            draw.text((x + 2, y + 2), (e.item or "?")[:4], fill=(240, 240, 240))

    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    img.save(p)
    return p


def _hex(c: str) -> tuple[int, int, int]:
    c = c.lstrip("#")
    return (int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16))
