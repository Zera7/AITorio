"""AITorio command-line interface."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__

DEFAULT_REGISTRY = "out/registry.json"


def _print(obj) -> None:
    print(json.dumps(obj, sort_keys=True, indent=2, ensure_ascii=False))


def cmd_data(args) -> int:
    from .data import (
        DataError,
        check_registry,
        dump_data,
        find_installation,
        load_registry,
        parse_registry,
        save_registry,
    )
    from .render import resolve_sprite_path
    from .util import write_json

    if args.action == "dump":
        try:
            man = dump_data()
        except DataError as exc:
            print(f"data dump failed: {exc}", file=sys.stderr)
            return 1
        _print(man)
        return 0
    if args.action == "check":
        reg = load_registry(args.registry)
        problems = check_registry(reg)
        if problems:
            for p in problems[:50]:
                print("PROBLEM:", p)
            print(f"{len(problems)} problems")
            return 1
        print(f"registry ok: items={len(reg.items)} fluids={len(reg.fluids)} recipes={len(reg.recipes)} "
              f"machines={len(reg.machines)} sprites={len(reg.sprites)}")
        return 0
    if args.action == "sprites":
        reg = load_registry(args.registry)
        try:
            install = find_installation()
        except Exception as exc:
            print(f"cannot locate installation: {exc}", file=sys.stderr)
            return 2
        resolved = 0
        missing: dict[str, str | None] = {}
        for name, meta in sorted(reg.sprites.items()):
            spr_path = resolve_sprite_path(meta.get("filename", ""), install)
            if spr_path is not None:
                resolved += 1
            else:
                missing[name] = meta.get("filename")
        write_json("out/fallback.json", {"missing": missing})
        print(f"sprites resolved={resolved} missing={len(missing)}")
        if args.smoke and resolved < 10:
            print("sprite smoke FAILED: fewer than 10 key prototypes resolved", file=sys.stderr)
            return 1
        return 0
    if args.action == "build":
        reg = parse_registry()
        save_registry(reg, args.registry)
        print(f"registry written to {args.registry}")
        return 0
    return 2


def cmd_plan(args) -> int:
    from .config import ConfigError, load_config
    from .data import load_registry
    from .lp import PlanError, build_plan

    try:
        cfg = load_config(args.config)
        reg = load_registry(args.registry)
        plan = build_plan(cfg, reg)
    except (ConfigError, PlanError, FileNotFoundError) as exc:
        print(f"plan error: {exc}", file=sys.stderr)
        return 1
    if args.format == "json":
        _print(plan.model_dump())
    else:
        disp = reg.display

        def ru(kind: str, name: str) -> str:
            return disp.get(f"{kind}:{name}", name)

        print(f"план {cfg.name}: энергия={plan.energy_total} статус={plan.status}")
        for n in plan.nodes:
            print(f"  {ru('recipe', n.recipe):28s} машин={n.machines:3d} темп={n.rate:.3f} "
                  f"выход={n.outputs}")
        print("  снабжается:", {ru("item", k) if k in reg.items else ru("fluid", k): v
                                 for k, v in plan.supplied.items()})
        print("  продукты:", {ru("item", k) if k in reg.items else ru("fluid", k): v
                               for k, v in plan.products.items()})
        if plan.surplus:
            print("  излишки:", {ru("item", k) if k in reg.items else ru("fluid", k): v
                                  for k, v in plan.surplus.items()})
    return 0


def cmd_blocks(args) -> int:
    from .model import BlockInstance
    from .util import read_json

    raw = read_json(args.blocks)
    blocks = raw["blocks"] if isinstance(raw, dict) else raw
    errs = []
    for b in blocks:
        bb = BlockInstance.model_validate(b)
        if bb.width <= 0 or bb.height <= 0:
            errs.append(f"{bb.block_id}: invalid size")
        ids = [p.port_id for p in bb.ports]
        if len(ids) != len(set(ids)):
            errs.append(f"{bb.block_id}: duplicate port ids")
        for p in bb.ports:
            on_edge = p.x in (0, bb.width - 1) or p.y in (0, bb.height - 1)
            if not on_edge:
                errs.append(f"{bb.block_id}: port {p.port_id} not on bbox edge ({p.x},{p.y})")
    for e in errs[:50]:
        print("PROBLEM:", e)
    print(f"blocks checked={len(blocks)} problems={len(errs)}")
    return 1 if errs else 0


def cmd_place(args) -> int:
    from .blocks import build_blocks
    from .config import ConfigError, load_config
    from .data import load_registry
    from .lp import build_plan
    from .placement import anneal, naive_placement
    from .util import sha256_obj

    try:
        cfg = load_config(args.config)
        reg = load_registry(args.registry)
        plan = build_plan(cfg, reg)
        blocks = build_blocks(plan, reg, cfg)
        naive = naive_placement(blocks, plan, cfg)
        refs = naive._refs  # type: ignore[attr-defined]
        p1, j1 = anneal(blocks, plan, cfg, cfg.lam, refs, cfg.seed)
    except (ConfigError, Exception) as exc:
        print(f"place error: {exc}", file=sys.stderr)
        return 2
    print(f"naive J={naive.cost:.4f}  sa J={j1:.4f}  improvement={(naive.cost - j1) / naive.cost * 100:.2f}%")
    print("breakdown:", {k: round(v, 4) for k, v in p1.cost_breakdown.items()})
    rc = 0
    if args.check_overlap:
        occ = {}
        bad = 0
        for pb in p1.blocks:
            for i in range(pb.width):
                for j in range(pb.height):
                    c = (pb.x + i, pb.y + j)
                    if c in occ:
                        bad += 1
                    occ[c] = pb.block_id
        print(f"overlap check: {bad} overlaps")
        if bad:
            rc = 1
    if args.check_determinism:
        p2, _ = anneal(blocks, plan, cfg, cfg.lam, refs, cfg.seed)
        h1 = sha256_obj([b.model_dump() for b in p1.blocks])
        h2 = sha256_obj([b.model_dump() for b in p2.blocks])
        print(f"determinism: {h1} vs {h2} -> {'ok' if h1 == h2 else 'MISMATCH'}")
        if h1 != h2:
            rc = 1
    return rc


def cmd_build(args) -> int:
    from .config import ConfigError, load_config
    from .data import DataError
    from .pipeline import PipelineError, build_layout, ensure_registry

    try:
        reg = ensure_registry(args.registry)
        cfg = load_config(args.config)
    except (ConfigError, DataError, FileNotFoundError) as exc:
        print(f"build error: {exc}", file=sys.stderr)
        return 2
    out = args.out or str(Path("out") / cfg.name)
    try:
        result = build_layout(cfg, reg, out, method=args.method, pareto_enabled=not args.no_pareto,
                              reroute_net=args.reroute_net, reroute_auto=args.reroute_auto)
    except (PipelineError, Exception) as exc:  # noqa: BLE001 - surface a staged error, not a traceback
        if args.verbose:
            raise
        print(f"сборка не удалась: {exc}", file=sys.stderr)
        return 1
    v = result["validation"]
    m = result["metrics"]
    print(f"[{cfg.name}] -> {out}")
    status = {"pass": "успешно", "fail": "ошибка"}.get(v.status, v.status)
    print(f"  объектов={len(result['layout'].entities)} сетей={len(result['layout'].nets)} "
          f"габарит={m.bbox.width}x{m.bbox.height} площадь={m.area_bbox}")
    print(f"  валидация: {status} ошибок={v.errors} предупреждений={v.warnings} инфо={v.infos}")
    print(f"  транспорт={m.transport_cost} покрытие_ЛЭП={m.power_coverage}")
    if route := result["routing_report"]:
        if args.reroute_auto:
            print(f"  router-v2 auto: strict findings {route['before']} -> {route['after']}")
        elif args.reroute_net:
            state = "accepted" if route["accepted"] else "kept original"
            print(f"  router-v2 {route['net']}: {state} ({route['reason']})")
        else:
            print(f"  router-v2 build: strict findings {route['before']} -> {v.errors}")
    return 0 if v.errors == 0 else 1


def _load_verify_bundle(layout_path: str, registry_path: str | None = None):
    from .data import load_registry
    from .model import Layout, Plan, Registry
    from .util import read_json

    p = Path(layout_path)
    layout = Layout.model_validate(read_json(p))
    base = p.parent
    plan = None
    if (base / "plan.json").exists():
        plan = Plan.model_validate(read_json(base / "plan.json"))
    reg: Registry | None
    if registry_path is not None:
        reg = load_registry(registry_path)
    else:
        reg_path = Path(DEFAULT_REGISTRY)
        if not reg_path.exists():
            reg_path = base.parent / "registry.json"
        reg = load_registry(reg_path) if reg_path.exists() else None
    return layout, plan, reg, base


def cmd_verify(args) -> int:
    from .util import write_json
    from .validate import report_text, validate_layout

    try:
        layout, plan, reg, base = _load_verify_bundle(args.layout, args.registry)
    except Exception as exc:  # noqa: BLE001
        print(f"verify: invalid input: {exc}", file=sys.stderr)
        return 2
    blocks = layout.blocks
    if reg is None:
        print("verify: registry not found (out/registry.json); run `aitorio data build`", file=sys.stderr)
        return 2
    if plan is None:
        # minimal synthetic plan for mass-balance-free checks
        from .model import Plan

        print("verify: no plan.json; skipped cross-checks against the production plan", file=sys.stderr)
        plan = Plan()
    report = validate_layout(layout, plan, blocks, reg)
    if args.strict:
        for it in report.issues:
            if it.severity == "warning":
                it.severity = "error"
        report.errors = sum(1 for i in report.issues if i.severity == "error")
        report.warnings = sum(1 for i in report.issues if i.severity == "warning")
        report.status = "fail" if report.errors else "pass"
    write_json(base / "validation.json", report.model_dump())
    if args.format == "json":
        _print(report.model_dump())
    else:
        print(report_text(report))
    return 0 if report.errors == 0 else 1


def cmd_inspect(args) -> int:
    from pathlib import Path

    from .data import load_registry
    from .inspect import load_bundle, render_ascii, render_text, summarize

    try:
        layout, metrics, validation = load_bundle(args.layout)
    except Exception as exc:  # noqa: BLE001
        print(f"inspect: invalid input: {exc}", file=sys.stderr)
        return 2
    display = {}
    reg_path = Path(getattr(args, "registry", "out/registry.json"))
    if reg_path.exists():
        try:
            display = load_registry(reg_path).display
        except Exception:
            display = {}
    summary = summarize(layout, metrics, validation)
    if args.format == "json":
        _print(summary)
    elif args.format == "ascii":
        print(render_text(summary, display))
        print()
        print(render_ascii(layout, display=display))
    else:
        print(render_text(summary, display))
    return 0


def cmd_render(args) -> int:
    from .data import load_registry
    from .inspect import load_bundle
    from .render import render_png, render_svg

    try:
        layout, _, _ = load_bundle(args.layout)
    except Exception as exc:  # noqa: BLE001
        print(f"render: invalid input: {exc}", file=sys.stderr)
        return 2
    rc = 0
    if args.svg:
        p = render_svg(layout, args.svg)
        print(f"svg -> {p}")
    if args.png:
        try:
            reg = load_registry(args.registry)
            p = render_png(layout, reg, args.png)
            print(f"png -> {p}")
        except Exception as exc:  # noqa: BLE001
            print(f"png render failed (fallback structure still available): {exc}", file=sys.stderr)
            rc = 0  # PNG is not acceptance-critical
    if not args.svg and not args.png:
        print("nothing to render; pass --svg and/or --png", file=sys.stderr)
        return 2
    return rc


def cmd_serve(args) -> int:
    from .web.server import create_app

    try:
        app = create_app(args.out, args.registry)
    except Exception as exc:  # noqa: BLE001
        print(f"serve: {exc}", file=sys.stderr)
        return 2
    if args.smoke:
        try:
            from fastapi.testclient import TestClient
        except Exception as exc:  # noqa: BLE001
            print(f"serve smoke skipped: no TestClient ({exc})", file=sys.stderr)
            return 2
        client = TestClient(app)
        for path in ("/api/layout", "/api/metrics", "/api/validation", "/api/health"):
            r = client.get(path)
            print(f"{path} -> {r.status_code}")
            if r.status_code != 200:
                return 1
        lay = client.get("/api/layout").json()
        print(f"smoke ok: entities={len(lay.get('entities', []))} nets={len(lay.get('nets', []))}")
        return 0
    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


def cmd_gate(args) -> int:
    from .gates import run_gate

    return run_gate(args.id, quick=args.quick)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="aitorio", description="AI factory planner for Factorio 2.1")
    p.add_argument("--version", action="version", version=f"aitorio {__version__}")
    p.add_argument("--registry", help=f"registry path (default: {DEFAULT_REGISTRY})")
    sub = p.add_subparsers(dest="cmd")

    d = sub.add_parser("data", help="data dump / registry / sprites")
    d.add_argument("action", choices=["dump", "check", "sprites", "build"])
    d.add_argument("--smoke", action="store_true")
    d.set_defaults(func=cmd_data)

    pl = sub.add_parser("plan", help="production plan")
    pl.add_argument("config")
    pl.add_argument("--format", choices=["text", "json"], default="text")
    pl.set_defaults(func=cmd_plan)

    bl = sub.add_parser("blocks", help="blocks checks")
    bl.add_argument("action", choices=["check"])
    bl.add_argument("--blocks", default="out/B0/blocks.json")
    bl.set_defaults(func=cmd_blocks)

    pc = sub.add_parser("place", help="placement")
    pc.add_argument("config")
    pc.add_argument("--check-overlap", action="store_true")
    pc.add_argument("--check-determinism", action="store_true")
    pc.set_defaults(func=cmd_place)

    b = sub.add_parser("build", help="run full pipeline")
    b.add_argument("config")
    b.add_argument("--out", default=None)
    b.add_argument("--method", choices=["sa", "naive"], default="sa")
    b.add_argument("--no-pareto", action="store_true")
    b.add_argument("--verbose", action="store_true")
    routing = b.add_mutually_exclusive_group()
    routing.add_argument("--reroute-net", metavar="NET_ID", help="experimentally replace one item network")
    routing.add_argument("--reroute-auto", action="store_true", help="experimentally repair problematic item networks")
    b.set_defaults(func=cmd_build)

    v = sub.add_parser("verify", help="validate a layout")
    v.add_argument("layout")
    v.add_argument("--strict", action="store_true")
    v.add_argument("--format", choices=["text", "json"], default="text")
    v.set_defaults(func=cmd_verify)

    ins = sub.add_parser("inspect", help="inspect a layout without GUI")
    ins.add_argument("layout")
    ins.add_argument("--format", choices=["text", "json", "ascii"], default="text")
    ins.set_defaults(func=cmd_inspect)

    r = sub.add_parser("render", help="render PNG and/or SVG")
    r.add_argument("layout")
    r.add_argument("--svg", default=None)
    r.add_argument("--png", default=None)
    r.set_defaults(func=cmd_render)

    s = sub.add_parser("serve", help="local viewer")
    s.add_argument("--out", default=None)
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--smoke", action="store_true")
    s.set_defaults(func=cmd_serve)

    g = sub.add_parser("gate", help="run a quality gate")
    g.add_argument("id", choices=[f"G{i}" for i in range(8)])
    g.add_argument("--quick", action="store_true")
    g.set_defaults(func=cmd_gate)
    return p


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "cmd", None) and not getattr(args, "version", None):
        parser.print_help()
        return 0
    if not hasattr(args, "func"):
        parser.print_help()
        return 0
    if args.registry is None and args.cmd != "verify":
        args.registry = DEFAULT_REGISTRY
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
