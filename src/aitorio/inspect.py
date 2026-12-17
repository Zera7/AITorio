"""`aitorio inspect`: read a layout without GUI or screenshots (VAL-08)."""
from __future__ import annotations

import math
from collections import Counter
from pathlib import Path

from .i18n import KINDS, SEVERITY
from .model import Layout, Metrics, ValidationReport
from .util import read_json

PRIORITY = {"machine": 5, "inserter": 4, "belt": 3, "pipe": 2, "pole": 1, "terminal": 0}
SYM = {"machine": "M", "inserter": "+", "belt": "=", "pipe": "~", "pole": "o", "terminal": "T"}


def summarize(layout: Layout, metrics: Metrics | None, validation: ValidationReport | None) -> dict:
    counts = Counter(e.kind for e in layout.entities)
    nets = []
    for n in layout.nets:
        nets.append({"net": n.net_id, "kind": n.kind, "item": n.item, "rate": n.rate,
                     "capacity": n.capacity, "util": n.util, "tiles": len(n.tiles),
                     "sinks": len(n.sinks), "deficit": n.deficit})
    return {
        "schema_version": layout.schema_version,
        "bbox": layout.bbox.model_dump(),
        "counts": dict(sorted(counts.items())),
        "entities": len(layout.entities),
        "nets": nets,
        "wires": len(layout.wires),
        "blocks": len(layout.blocks),
        "power": layout.meta.get("power", {}),
        "fluid_flow": layout.meta.get("fluid_flow", {}),
        "metrics": metrics.model_dump() if metrics else None,
        "validation": ({"status": validation.status, "errors": validation.errors,
                        "warnings": validation.warnings} if validation else None),
        "warnings": layout.warnings,
    }


def render_text(summary: dict, display: dict[str, str] | None = None) -> str:
    display = display or {}
    b = summary["bbox"]
    lines = []
    lines.append(f"AITorio — схема {summary['schema_version']}")
    lines.append(f"габарит: x[{b['min_x']}..{b['max_x']}] y[{b['min_y']}..{b['max_y']}] "
                 f"размер {b['width']}x{b['height']} площадь={b['area']}")
    lines.append("объекты: " + ", ".join(
        f"{KINDS.get(k, k)}={v}" for k, v in summary["counts"].items()))
    m = summary.get("metrics") or {}
    if m:
        lines.append(f"конвейеры={m.get('belt_tiles')} трубы={m.get('pipe_tiles')} "
                     f"столбы={m.get('pole_count')} провода={m.get('wire_length')}")
        lines.append(f"площадь(габарит)={m.get('area_bbox')} площадь(занято)={m.get('area_used')} "
                     f"транспортная_стоимость={m.get('transport_cost')} энергия={m.get('energy_total')}")
        lines.append(f"покрытие_ЛЭП={m.get('power_coverage')}")
    lines.append("сети:")
    for n in summary["nets"]:
        item = n.get("item") or ""
        name = display.get(f"item:{item}") or display.get(f"fluid:{item}") or n["net"]
        kind = "конвейер" if n["kind"] == "belt" else "труба"
        lines.append(f"  {name:34s} {kind:9s} поток={n['rate']:.3f} ёмкость={n['capacity']:.1f} "
                     f"загрузка={n['util']:.2f} тайлов={n['tiles']:4d} стоков={n['sinks']:2d} "
                     f"дефицит={n['deficit']:.3f}")
    if summary.get("validation"):
        v = summary["validation"]
        status = {"pass": "успешно", "fail": "ошибка"}.get(v["status"], v["status"])
        lines.append(f"валидация: {status} ошибок={v['errors']} предупреждений={v['warnings']}")
    if summary["warnings"]:
        lines.append("предупреждения:")
        for w in summary["warnings"]:
            sev = SEVERITY.get(w.get("severity", "warning"), w.get("severity", "warning"))
            msg = w.get("message_ru") or w.get("message")
            lines.append(f"  [{sev}] {w.get('code')}: {msg}")
    return "\n".join(lines)


def render_ascii(layout: Layout, max_w: int = 110, max_h: int = 46,
                 display: dict[str, str] | None = None) -> str:
    b = layout.bbox
    w = max(1, b.width)
    h = max(1, b.height)
    step = max(1, math.ceil(w / max_w), math.ceil(h / max_h))
    grid = [["." for _ in range(math.ceil(w / step))] for _ in range(math.ceil(h / step))]
    for e in sorted(layout.entities, key=lambda z: PRIORITY.get(z.kind, 0)):
        cx = (e.x - b.min_x) // step
        cy = (e.y - b.min_y) // step
        if 0 <= cy < len(grid) and 0 <= cx < len(grid[0]):
            ch = SYM.get(e.kind, "?")
            if e.kind == "machine":
                ch = "M"
            elif e.kind == "belt" and e.extra.get("underground"):
                ch = "x"
            grid[cy][cx] = ch
    lines = [f"ASCII-карта  габарит={w}x{h}  масштаб=1:{step}  "
             f"(легенда: M=машина +=манипулятор ==конвейер ~=труба o=столб ЛЭП "
             f"T=терминал x=подземный .=пусто)"]
    lines.append("+" + "-" * len(grid[0]) + "+")
    for row in grid:
        lines.append("|" + "".join(row) + "|")
    lines.append("+" + "-" * len(grid[0]) + "+")
    empty = all(c == "." for row in grid for c in row)
    lines.append(f"non_empty={not empty}  tiles_drawn={sum(1 for row in grid for c in row if c != '.')}")
    return "\n".join(lines)


def load_bundle(layout_path: str | Path):
    p = Path(layout_path)
    layout = Layout.model_validate(read_json(p))
    base = p.parent
    metrics = None
    validation = None
    if (base / "metrics.json").exists():
        metrics = Metrics.model_validate(read_json(base / "metrics.json"))
    if (base / "validation.json").exists():
        validation = ValidationReport.model_validate(read_json(base / "validation.json"))
    return layout, metrics, validation
