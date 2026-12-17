"""Generate a reduced dump fixture (<2MB) covering B0-B1 (DAT-08)."""
from __future__ import annotations

import json
from pathlib import Path

FULL = Path.home() / "Library/Application Support/factorio/script-output/data-raw-dump.json"
OUT = Path("tests/fixtures/dump-min.json")

ITEMS = {
    "iron-ore", "copper-ore", "coal", "stone", "iron-plate", "copper-plate",
    "steel-plate", "iron-gear-wheel", "copper-cable", "electronic-circuit",
    "transport-belt", "inserter", "automation-science-pack", "logistic-science-pack",
}
FLUIDS = {"water", "crude-oil", "petroleum-gas", "heavy-oil", "light-oil", "sulfuric-acid", "lubricant"}
RECIPES = {
    "iron-plate", "copper-plate", "steel-plate", "iron-gear-wheel", "copper-cable",
    "electronic-circuit", "transport-belt", "inserter", "automation-science-pack",
    "logistic-science-pack",
}
TECHNOLOGIES = {
    "electronics", "automation-science-pack", "logistic-science-pack",
    "chemical-science-pack", "oil-processing", "processing-unit",
    "advanced-electronics", "automation", "logistics",
}


def main() -> None:
    d = json.loads(FULL.read_text())
    out = {
        "item": {k: v for k, v in d["item"].items() if k in ITEMS},
        "fluid": {k: v for k, v in d["fluid"].items() if k in FLUIDS},
        "recipe": {k: v for k, v in d["recipe"].items() if k in RECIPES},
        "assembling-machine": {k: v for k, v in d["assembling-machine"].items()
                               if k in {"assembling-machine-1", "assembling-machine-2", "chemical-plant"}},
        "furnace": {k: v for k, v in d["furnace"].items() if k in {"stone-furnace", "electric-furnace"}},
        "resource": {k: v for k, v in d["resource"].items()
                     if k in {"iron-ore", "copper-ore", "coal", "stone", "crude-oil"}},
        "transport-belt": {k: v for k, v in d["transport-belt"].items() if k == "transport-belt"},
        "underground-belt": {k: v for k, v in d["underground-belt"].items() if k == "underground-belt"},
        "inserter": {k: v for k, v in d["inserter"].items() if k in {"inserter", "fast-inserter"}},
        "electric-pole": {k: v for k, v in d["electric-pole"].items()
                          if k in {"small-electric-pole", "medium-electric-pole"}},
        "pipe": {k: v for k, v in d["pipe"].items() if k == "pipe"},
        "pipe-to-ground": {k: v for k, v in d["pipe-to-ground"].items() if k == "pipe-to-ground"},
        "pump": {k: v for k, v in d["pump"].items() if k == "pump"},
        "technology": {k: v for k, v in d.get("technology", {}).items() if k in TECHNOLOGIES},
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(out, separators=(",", ":")))
    size = OUT.stat().st_size
    print(f"wrote {OUT} ({size/1e6:.2f} MB)")


if __name__ == "__main__":
    main()
