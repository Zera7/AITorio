"""Replay the repair phase from a baseline bundle and its original build config."""
import argparse
from pathlib import Path

from aitorio.config import load_config
from aitorio.data import load_registry
from aitorio.model import Layout, Plan
from aitorio.pipeline import _feature_layout, _feature_metrics, repair_layout_candidate
from aitorio.util import write_json
from aitorio.validate import compute_metrics, report_text, validate_layout


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--registry", type=Path, default=Path("out/registry.json"))
    args = parser.parse_args()
    cfg = load_config(args.config)
    reg = load_registry(args.registry)
    layout = Layout.model_validate_json((args.baseline / "layout.json").read_bytes())
    if layout.meta.get("seed") != cfg.seed:
        parser.error("baseline layout seed does not match config")
    plan_bytes = (args.baseline / "plan.json").read_bytes()
    plan = Plan.model_validate_json(plan_bytes)
    layout, report = repair_layout_candidate(layout, plan, reg, cfg)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "plan.json").write_bytes(plan_bytes)
    write_json(args.out / "layout.json", _feature_layout(layout, cfg))
    write_json(args.out / "router-v2.json", report)
    metrics = compute_metrics(layout, plan, reg, plan.values)
    write_json(args.out / "metrics.json", _feature_metrics(metrics, cfg))
    validation = validate_layout(layout, plan, layout.blocks, reg)
    write_json(args.out / "validation.build.json", validation.model_dump())
    print(report_text(validation))
    return bool(validation.errors)


if __name__ == "__main__":
    raise SystemExit(main())
