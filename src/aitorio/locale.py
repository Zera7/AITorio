"""Factorio locale parser and display-name resolution (Russian UI)."""
from __future__ import annotations

from pathlib import Path

# Later modules override earlier ones for the same (section, key).
LOCALE_MODULES = ["core", "base", "space-age", "quality", "recycler", "elevated-rails"]
SECTION_KIND = {
    "item-name": "item",
    "fluid-name": "fluid",
    "entity-name": "entity",
    "recipe-name": "recipe",
    "technology-name": "technology",
    "recipe-category-name": "category",
    "equipment-name": "equipment",
}


def parse_locale_file(path: str | Path) -> dict[str, dict[str, str]]:
    """Parse a Factorio .cfg locale file into {section: {key: value}}."""
    out: dict[str, dict[str, str]] = {}
    section: str | None = None
    p = Path(path)
    if not p.exists():
        return out
    text = p.read_text(encoding="utf-8-sig", errors="replace")
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(";") or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        if section is None or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if key:
            out.setdefault(section, {})[key] = val.strip()
    return out


def load_locale(data_dir: Path | None = None, lang: str = "ru") -> dict[str, dict[str, str]]:
    """Load and merge locale files in Factorio's module priority order."""
    if data_dir is None:
        from .data import find_installation

        data_dir = find_installation()
    merged: dict[str, dict[str, str]] = {}
    for mod in LOCALE_MODULES:
        parsed = parse_locale_file(data_dir / mod / "locale" / lang / f"{mod}.cfg")
        for section, entries in parsed.items():
            merged.setdefault(section, {}).update(entries)
    return merged


def build_display(locale: dict[str, dict[str, str]]) -> dict[str, str]:
    """Flatten locale sections into prefixed display keys: item:<id>, recipe:<id>, ..."""
    display: dict[str, str] = {}
    for section, kind in SECTION_KIND.items():
        for key, value in locale.get(section, {}).items():
            if value:
                display[f"{kind}:{key}"] = value
    return display


def load_display(data_dir: Path | None = None, lang: str = "ru") -> dict[str, str]:
    try:
        return build_display(load_locale(data_dir, lang))
    except Exception:
        return {}
