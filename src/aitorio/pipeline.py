"""Pipeline orchestration: config -> registry -> plan -> blocks -> placement -> routing -> layout."""
from __future__ import annotations

from pathlib import Path

from .blocks import build_blocks, instantiate
from .config import Config, config_to_dict
from .data import load_registry, parse_registry, save_registry
from .i18n import warning_message_ru
from .lp import build_plan
from .model import BBox, Layout, Plan, Registry
from .placement import anneal, apply_placement, compact_placement, naive_placement, pareto
from .routing import (
    Terminal,
    annotate_underground_entries,
    assign_belt_shapes,
    assign_splitter_outputs,
    build_belt_occupancy,
    enforce_front_entries,
    fix_counter_flows,
    fold_through_inputs,
    fold_through_inputs_v2,
    fold_through_outputs,
    orient_folded_rows,
    place_power,
    place_splitters,
    prune_dead_tails,
    reorient_dead_ends,
    repair_directed_branches,
    repair_splitter_back,
    repair_underground_pairs,
    route_fluid_nets,
    route_item_nets,
    stitch_folded_rows,
)
from .util import write_json
from .validate import compute_metrics, report_text, validate_layout


class PipelineError(Exception):
    pass


def ensure_registry(path: str | Path = "out/registry.json") -> Registry:
    p = Path(path)
    if p.exists():
        return load_registry(p)
    reg = parse_registry()
    save_registry(reg, p)
    return reg


def _bbox_of(entities, virtual_ids: set[str]) -> BBox:
    xs, ys, xe, ye = [], [], [], []
    for e in entities:
        if e.virtual:
            continue
        xs.append(e.x)
        ys.append(e.y)
        xe.append(e.x + e.width)
        ye.append(e.y + e.height)
    if not xs:
        return BBox()
    minx, miny, maxx, maxy = min(xs), min(ys), max(xe), max(ye)
    return BBox(min_x=minx, min_y=miny, max_x=maxx, max_y=maxy,
                width=maxx - minx, height=maxy - miny, area=(maxx - minx) * (maxy - miny))


def _feature_config(cfg: Config) -> dict:
    """Config dump that omits the through-output keys when the feature is off.

    Golden B0 must stay byte-identical to v0.10, so a disabled optional feature
    does not add schema keys to ``layout.json``/``metrics.json``.
    """
    d = config_to_dict(cfg)
    if cfg.place.through_outputs != "auto":
        d.get("place", {}).pop("through_outputs", None)
        d.get("route", {}).pop("output_side_load_max_util", None)
    if cfg.place.through_inputs != "auto":
        d.get("place", {}).pop("through_inputs", None)
    if not cfg.route.strict_feeds:
        d.get("route", {}).pop("strict_feeds", None)
    if not cfg.place.split_input_sides:
        d.get("place", {}).pop("split_input_sides", None)
    if not cfg.place.compact_ports:
        d.get("place", {}).pop("compact_ports", None)
    if not cfg.place.long_handed_ports:
        d.get("place", {}).pop("long_handed_ports", None)
    if not cfg.route.trunk_directed:
        d.get("route", {}).pop("trunk_directed", None)
    if not cfg.route.terminal_lanes:
        d.get("route", {}).pop("terminal_lanes", None)
    return d


def _feature_layout(layout: Layout, cfg: Config) -> dict:
    d = layout.model_dump()
    if cfg.place.through_outputs != "auto":
        for b in d.get("blocks", []):
            for p in b.get("ports", []):
                p.pop("through", None)
    # Distance fields are new on Entity (default 1).  Omit them from every
    # entity when at the default so legacy goldens (B0) stay byte-identical.
    for e in d.get("entities", []):
        if e.get("pickup_distance", 1) == 1:
            e.pop("pickup_distance", None)
        if e.get("drop_distance", 1) == 1:
            e.pop("drop_distance", None)
        # New pipe-to-ground fields are omitted at their defaults so the golden
        # B0/B1 layouts stay byte-identical.
        if e.get("pair_id") is None:
            e.pop("pair_id", None)
        if e.get("underground") is None:
            e.pop("underground", None)
        if e.get("pair_distance") is None:
            e.pop("pair_distance", None)
    return d


def _feature_metrics(metrics, cfg: Config) -> dict:
    d = metrics.model_dump()
    if cfg.place.through_outputs != "auto":
        d.pop("output_direct_drops", None)
        d.pop("stub_belts", None)
    return d


def _sink_surplus(plan: Plan) -> set[str]:
    """Surplus items that still need a terminal (sink policy)."""
    return {item for item in plan.surplus
            if plan.surplus_mode.get(item, "sink") != "backpressure"}


def _place_terminals(entities, plan: Plan, bbox: BBox, occupied: set[tuple[int, int]],
                     reg: Registry) -> list[Terminal]:
    terms: list[Terminal] = []
    # producers = supplied items (fluids are handled by fluid terminals)
    left_x = bbox.min_x - 3
    y = bbox.min_y + 1
    for item in sorted(plan.supplied):
        if item in reg.fluids:
            continue
        # find a free tile on the left column
        while (left_x, y) in occupied:
            y += 1
        t = Terminal(item=item, x=left_x, y=y, role="producer", kind="item",
                     name="supplied-terminal", entity_id=f"terminal:supplied:{item}")
        terms.append(t)
        occupied.add((left_x, y))
        y += 2
    # consumers = products + all surplus.  Back-pressured surplus is a routing-
    # only terminal: it reserves the slot/corridor but is not materialised; its
    # branch is pruned after routing.
    right_x = bbox.max_x + 3
    y = bbox.min_y + 1
    consumers = sorted(set(plan.products) | set(plan.surplus))
    for item in consumers:
        if item in reg.fluids:
            continue
        backpressure = plan.surplus_mode.get(item) == "backpressure"
        while (right_x, y) in occupied:
            y += 1
        t = Terminal(item=item, x=right_x, y=y, role="consumer", kind="item",
                     name="product-terminal", entity_id=f"terminal:product:{item}",
                     policy="surplus_backpressure" if backpressure else "",
                     materialize=not backpressure)
        terms.append(t)
        occupied.add((right_x, y))
        y += 2
    return terms


def _fluid_terminals(plan: Plan, bbox: BBox, occupied: set[tuple[int, int]], reg: Registry) -> list[Terminal]:
    terms: list[Terminal] = []
    left_x = bbox.min_x - 3
    y = bbox.max_y + 2
    for item in sorted(plan.supplied):
        if item not in reg.fluids:
            continue
        while (left_x, y) in occupied:
            y += 1
        terms.append(Terminal(item=item, x=left_x, y=y, role="producer", kind="fluid",
                              name="fluid-terminal", entity_id=f"terminal:fluid-supplied:{item}"))
        occupied.add((left_x, y))
        y += 2
    right_x = bbox.max_x + 3
    y = bbox.max_y + 2
    fluid_products = [p for p in sorted(set(plan.products) | set(plan.surplus))
                      if p in reg.fluids]
    for item in fluid_products:
        backpressure = plan.surplus_mode.get(item) == "backpressure"
        while (right_x, y) in occupied:
            y += 1
        terms.append(Terminal(item=item, x=right_x, y=y, role="consumer", kind="fluid",
                              name="fluid-terminal", entity_id=f"terminal:fluid-product:{item}",
                              policy="surplus_backpressure" if backpressure else "",
                              materialize=not backpressure))
        occupied.add((right_x, y))
        y += 2
    return terms


def build_layout(cfg: Config, reg: Registry, out_dir: str | Path, method: str = "sa",
                 pareto_enabled: bool = True) -> dict:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    plan = build_plan(cfg, reg)
    write_json(out / "plan.json", plan.model_dump())

    blocks0 = build_blocks(plan, reg, cfg)
    naive = naive_placement(blocks0, plan, cfg)
    refs = naive._refs  # type: ignore[attr-defined]
    if method == "naive":
        placement = naive
    else:
        placement, _ = anneal(blocks0, plan, cfg, cfg.lam, refs, cfg.seed)
    if cfg.place.compact:
        placement = compact_placement(blocks0, placement, cfg, refs)
    blocks = apply_placement(blocks0, placement)
    write_json(out / "blocks.json", {"schema_version": "aitorio/1.0",
                                     "blocks": [b.model_dump() for b in blocks]})
    write_json(out / "placement.json", placement.model_dump())
    if pareto_enabled:
        write_json(out / "pareto.json", pareto(blocks0, plan, cfg, refs))

    entities, blocks = instantiate(blocks, reg, cfg)
    bbox = _bbox_of(entities, set())
    occ, _ = build_belt_occupancy(entities)
    item_terms = _place_terminals(entities, plan, bbox, occ, reg)
    fluid_terms = _fluid_terminals(plan, bbox, occ, reg)
    terminals = item_terms + fluid_terms
    # terminal entities (virtual backpressure slots are routing-only)
    for t in terminals:
        if t.materialize:
            entities.append(_terminal_entity(t))
    bbox = _bbox_of(entities, set())
    occ0, _ = build_belt_occupancy(entities)
    for t in terminals:
        occ0.add((t.x, t.y))
    # Route fluids first so pipe manifolds get clean corridors; belts route around them.
    pipe_entities, pipe_nets, pipe_warn, flow_report = route_fluid_nets(
        entities, blocks, plan, reg, cfg, terminals, occ0)
    entities.extend(pipe_entities)
    belt_entities, belt_nets, belt_warn = route_item_nets(entities, blocks, plan, reg, cfg, item_terms)
    entities.extend(belt_entities)
    entities, input_warn = fold_through_inputs(entities, belt_nets, blocks, cfg, reg)
    entities, input_warn2 = fold_through_inputs_v2(entities, belt_nets, blocks, cfg, reg)
    belt_warn = belt_warn + input_warn + input_warn2
    entities, fold_warn = fold_through_outputs(entities, belt_nets, blocks, cfg, reg)
    belt_warn = belt_warn + fold_warn
    def _trace(label):
        import os
        spec = os.environ.get("AITORIO_TRACE_TILES")
        if not spec:
            return
        tiles = {tuple(int(v) for v in p.split(",")) for p in spec.split(";")}
        have = {(e.x, e.y) for e in entities
                if e.kind == "belt" and (e.x, e.y) in tiles}
        print(f"[trace] {label}: {sorted(have)}", file=__import__("sys").stderr)
    _trace("after-fold")
    splitters, splitter_warn, splitter_removed = place_splitters(entities, belt_nets, reg, cfg)
    if splitter_removed:
        entities = [e for e in entities if e.entity_id not in splitter_removed]
    entities.extend(splitters)
    _trace("after-splitters")
    # Directed branch repair: a belt cannot fork, so insert a splitter at the
    # parent of each 2-child fork (splitter-at-parent).  This is what makes the
    # oriented tree actually directed (F02/F04).
    entities, branch_warn = repair_directed_branches(
        entities, belt_nets, reg, prefer_reserved_boxes=cfg.route.trunk_directed)
    _trace("after-branch")
    entities, split_warn = repair_splitter_back(entities, belt_nets, reg)
    _trace("after-branch+splitback")
    belt_warn = belt_warn + branch_warn + split_warn + reorient_dead_ends(
        entities, belt_nets, fix_inserter_dead_ends=cfg.route.trunk_directed)
    _trace("after-reorient1")
    entities, stitch_warn = stitch_folded_rows(entities, belt_nets, reg)
    entities, orient_warn = orient_folded_rows(
        entities, belt_nets, block_splitter_cells=cfg.route.trunk_directed)
    _trace("after-orient")
    assign_warn: list[dict] = []
    if cfg.route.trunk_directed:
        # Pre-planned junction boxes: assign each splitter's two outputs to
        # distinct downstream rows before the final repair passes, so a parallel
        # trunk row is fed from the end instead of being left as a dead layer.
        entities, assign_warn = assign_splitter_outputs(entities, belt_nets)
    belt_warn = belt_warn + stitch_warn + orient_warn + assign_warn + fix_counter_flows(
        entities, belt_nets)
    _trace("after-counterflow")
    # Row unification and counter-flow repair can leave a leftover leaf pointing
    # into empty ground (e.g. the feeder chain of a compact lane).  Re-run the
    # dead-end orientation as the final directed-flow pass.
    belt_warn = belt_warn + reorient_dead_ends(
        entities, belt_nets, fix_inserter_dead_ends=cfg.route.trunk_directed)
    entities, prune_warn = prune_dead_tails(entities, belt_nets)
    _trace("after-prune")
    # A later row pass may have rotated an underground output to feed a side
    # row; restore the collinear exit and reconnect it (a valid pair is a no-op).
    entities, ug_pair_warn = repair_underground_pairs(entities, belt_nets)
    belt_warn = belt_warn + ug_pair_warn
    # Re-annotate after splitter placement: splitter cells can replace the
    # belt that fed a tunnel, and the front/side metrics must reflect the final
    # layout, not the pre-splitter one.  Rotating an upstream belt also changes
    # its sprite row, so shapes are assigned after this.
    enforce_front_entries(entities,
                          protect_splitter_outputs=cfg.place.compact_ports)
    annotate_underground_entries(entities,
                                 straight_outputs=cfg.place.through_inputs == "auto")
    assign_belt_shapes(entities)
    occ3, _ = build_belt_occupancy(entities)
    for t in terminals:
        occ3.add((t.x, t.y))
    pole_entities, wires, power_report = place_power(
        entities, cfg, reg, occ3, prefer_inside=cfg.place.compact_ports)
    entities.extend(pole_entities)

    bbox = _bbox_of(entities, set())
    warnings = list(plan.warnings) + belt_warn + pipe_warn + splitter_warn
    for w in warnings:
        if isinstance(w, dict):
            w["message_ru"] = warning_message_ru(w, reg.display)
    layout = Layout(
        config=_feature_config(cfg), bbox=bbox,
        entities=sorted(entities, key=lambda e: (e.layer, e.entity_id)),
        nets=sorted(belt_nets + pipe_nets, key=lambda n: n.net_id),
        wires=sorted(wires, key=lambda w: w.wire_id),
        blocks=sorted(blocks, key=lambda b: b.block_id),
        warnings=warnings,
        meta={"seed": cfg.seed, "method": method, "power": power_report,
              "fluid_flow": flow_report},
    )
    write_json(out / "layout.json", _feature_layout(layout, cfg))
    metrics = compute_metrics(layout, plan, reg, plan.values)
    write_json(out / "metrics.json", _feature_metrics(metrics, cfg))
    report = validate_layout(layout, plan, blocks, reg)
    write_json(out / "validation.json", report.model_dump())
    write_json(out / "warnings.json", {"schema_version": "aitorio/1.0", "warnings": layout.warnings})
    (out / "report.txt").write_text(report_text(report) + "\n", encoding="utf-8")
    return {"layout": layout, "plan": plan, "placement": placement, "registry": reg,
            "metrics": metrics, "validation": report, "blocks": blocks, "out_dir": str(out)}


def _terminal_entity(t: Terminal):
    from .model import Entity

    return Entity(entity_id=t.entity_id, name=t.name, kind="terminal", x=t.x, y=t.y,
                  width=1, height=1, direction=0, layer="terminals",
                  item=t.item, fluid=t.item if t.kind == "fluid" else None,
                  virtual=True, electric=False,
                  extra={"role": t.role, "kind": t.kind})
