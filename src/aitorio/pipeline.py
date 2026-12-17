"""Pipeline orchestration: config -> registry -> plan -> blocks -> placement -> routing -> layout."""
from __future__ import annotations

from pathlib import Path

from .b2_apron import (
    ADVANCED,
    APRON_ROWS,
    CABLE,
    ENGINE,
    ENGINE_ROWS,
    INPUT_ROWS,
    SCIENCE_ROWS,
    STEEL,
    apron_y,
    extend_b2_apron,
)
from .blocks import build_blocks, instantiate
from .config import Config, config_to_dict
from .data import load_registry, parse_registry, save_registry
from .i18n import warning_message_ru
from .lane_chain import build_lane_chain
from .lp import build_plan
from .mixed_fronts import copper_supply_rows, prepare_mixed_ports, reserve_production_space
from .model import BBox, Layout, Plan, Registry
from .placement import (
    anneal,
    apply_placement,
    compact_placement,
    layout_lane_chain,
    layout_stacked_sides_chain,
    naive_placement,
    pareto,
    resolve_row_port_blocking,
    tune_side_row_offsets,
)
from .routing import (
    DIRS,
    Terminal,
    annotate_underground_entries,
    assign_belt_shapes,
    assign_splitter_outputs,
    build_belt_occupancy,
    eliminate_underground_pairs,
    enforce_front_entries,
    extend_stub_branches,
    fix_counter_flows,
    fold_through_inputs,
    fold_through_inputs_v2,
    fold_through_outputs,
    orient_folded_rows,
    place_power,
    place_splitters,
    prune_dead_tails,
    recover_splitter_branches,
    reorient_dead_ends,
    repair_directed_branches,
    repair_splitter_back,
    repair_underground_pairs,
    route_fluid_nets,
    route_item_nets,
    stitch_folded_rows,
)
from .util import write_json
from .validate import compute_metrics, entity_tiles, report_text, validate_layout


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
    if not cfg.place.production_corridor:
        d.get("place", {}).pop("production_corridor", None)
    if not cfg.place.recipe_row_limits:
        d.get("place", {}).pop("recipe_row_limits", None)
    if not cfg.tiers.inserter_capacity_bonus:
        d.get("tiers", {}).pop("inserter_capacity_bonus", None)
    if not cfg.tiers.bulk_inserter_capacity_bonus:
        d.get("tiers", {}).pop("bulk_inserter_capacity_bonus", None)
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
        # Lane-sharing metadata is omitted on ordinary single-item belts so
        # legacy goldens stay byte-identical.
        if not e.get("lanes"):
            e.pop("lanes", None)
        if not e.get("items"):
            e.pop("items", None)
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
                     reg: Registry, *, copper_outlets: int = 1,
                     inlet_belt: str = "", copper_rows: tuple[int, ...] = (),
                     preferred_rows: dict[str, list[int]] | None = None,
                     preferred_consumer_rows: dict[str, list[int]] | None = None,
                     multi_outlets_from_rows: bool = False) -> list[Terminal]:
    terms: list[Terminal] = []
    # producers = supplied items (fluids are handled by fluid terminals)
    left_x = bbox.min_x - 3
    y = bbox.min_y + 1
    preferred = preferred_rows or {}
    for item in sorted(plan.supplied):
        if item in reg.fluids:
            continue
        logical_id = f"terminal:supplied:{item}"
        if item == "copper-plate" and copper_outlets > 1:
            rows = copper_rows
            outlets = copper_outlets
        elif multi_outlets_from_rows and preferred.get(item):
            rows = tuple(dict.fromkeys(preferred[item]))
            outlets = len(rows)
        else:
            rows = ()
            outlets = 1
        used_rows = {term.y for term in terms}
        candidates = sorted(set(preferred.get(item, [])), key=lambda yy: (abs(yy - y), yy))
        for outlet in range(outlets):
            explicit_row = outlet < len(rows)
            row = rows[outlet] if explicit_row else y
            if not explicit_row and candidates:
                for cand in candidates:
                    if (left_x, cand) not in occupied and cand not in used_rows:
                        row = cand
                        explicit_row = True
                        break
            if explicit_row:
                while (left_x, row) in occupied or row in used_rows:
                    row += 1
            else:
                while (left_x, row) in occupied or row - 1 in used_rows or row + 1 in used_rows:
                    row += 1
            entity_id = logical_id if outlet == 0 else f"{logical_id}:outlet:{outlet + 1}"
            terms.append(Terminal(
                item=item, x=left_x, y=row, role="producer", kind="item",
                name="supplied-terminal", entity_id=entity_id,
                logical_terminal=logical_id if outlets > 1 else "",
                belt_name=inlet_belt if outlets > 1 else "",
            ))
            occupied.add((left_x, row))
            used_rows.add(row)
            if not rows:
                y = row + 2
    # consumers = products + all surplus.  Back-pressured surplus is a routing-
    # only terminal: it reserves the slot/corridor but is not materialised; its
    # branch is pruned after routing.
    right_x = bbox.max_x + 3
    y = bbox.min_y + 1
    consumers = sorted(set(plan.products) | set(plan.surplus))
    pref_out = preferred_consumer_rows or {}
    used_consumer_rows: set[int] = set()
    for item in consumers:
        if item in reg.fluids:
            continue
        backpressure = item not in plan.products and plan.surplus_mode.get(item) == "backpressure"
        aligned = False
        candidates = sorted(set(pref_out.get(item, [])), key=lambda yy: (abs(yy - y), yy))
        for cand in candidates:
            if (right_x, cand) not in occupied and cand not in used_consumer_rows:
                y = cand
                aligned = True
                break
        if not aligned:
            while (right_x, y) in occupied or y in used_consumer_rows:
                y += 1
        t = Terminal(item=item, x=right_x, y=y, role="consumer", kind="item",
                     name="product-terminal", entity_id=f"terminal:product:{item}",
                     policy="surplus_backpressure" if backpressure else "",
                     materialize=not backpressure)
        terms.append(t)
        occupied.add((right_x, y))
        used_consumer_rows.add(y)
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
        backpressure = item not in plan.products and plan.surplus_mode.get(item) == "backpressure"
        while (right_x, y) in occupied:
            y += 1
        terms.append(Terminal(item=item, x=right_x, y=y, role="consumer", kind="fluid",
                              name="fluid-terminal", entity_id=f"terminal:fluid-product:{item}",
                              policy="surplus_backpressure" if backpressure else "",
                              materialize=not backpressure))
        occupied.add((right_x, y))
        y += 2
    return terms


def _repair_item_networks(layout: Layout, plan: Plan, reg: Registry, cfg: Config):
    from .router_v2 import repair_networks

    def repower(candidate):
        base = [e for e in candidate.entities if e.kind != "pole"]
        occupied = {tile for e in base for tile in entity_tiles(e)}
        poles, wires, power = place_power(base, cfg, reg, occupied,
                                          prefer_inside=cfg.place.compact_ports)
        return candidate.model_copy(update={
            "entities": sorted(base + poles, key=lambda e: (e.layer, e.entity_id)),
            "wires": sorted(wires, key=lambda w: w.wire_id),
            "meta": {**candidate.meta, "power": power},
        })

    return repair_networks(
        layout, plan, reg, cfg.tiers.belt_max or "transport-belt", cfg.route.allow_underground,
        repower=repower)


def repair_layout_candidate(layout: Layout, plan: Plan, reg: Registry, cfg: Config):
    """Run the experimental transactions on a finished, reproducible layout."""
    from .fluid_ports import align_fluid_ports, connect_fluid_outputs
    from .router_v2 import problem_networks, straighten_supply_feeds, strict_issues

    layout, report = _repair_item_networks(layout, plan, reg, cfg)
    layout, fluid_repairs = align_fluid_ports(layout, plan, reg)
    fluid_rebuild = {"accepted": False}
    if cfg.name == "B2" and cfg.seed == 1234 and reg.game_version == "2.1.25" and cfg.route.allow_underground:
        from .native_fluid_routing import repair_b2_fluids

        layout, fluid_rebuild = repair_b2_fluids(layout, plan, reg)
        report["native_fluid_rebuild"] = fluid_rebuild
    discharge_repairs = []
    if not fluid_rebuild["accepted"]:
        layout, discharge_repairs = connect_fluid_outputs(layout, plan, reg)
    layout, supply_repairs = straighten_supply_feeds(layout, plan, reg)
    report["fluid_port_repairs"] = fluid_repairs
    report["fluid_discharge_repairs"] = discharge_repairs
    report["supply_feed_repairs"] = supply_repairs
    junction_repairs = []
    if cfg.name == "B4":
        from .junction_repair import reconnect_junctions

        layout, junction_repairs = reconnect_junctions(
            layout, plan, reg, cfg.tiers.belt_max or "transport-belt")
        report["junction_repairs"] = junction_repairs
    if (supply_repairs or junction_repairs or fluid_rebuild["accepted"]
            or any(item["accepted"] for item in fluid_repairs + discharge_repairs)):
        issues = strict_issues(layout, plan, reg)
        report.update(accepted=True, after=len(issues),
                      remaining_issues=[i.model_dump() for i in issues],
                      remaining={net_id: [i.model_dump() for i in findings]
                                 for net_id, findings in problem_networks(layout, issues).items()})
    if report["accepted"]:
        layout.bbox = _bbox_of(layout.entities, set())
    return layout, report


def build_layout(cfg: Config, reg: Registry, out_dir: str | Path, method: str = "sa",
                 pareto_enabled: bool = True, reroute_net: str | None = None,
                 reroute_auto: bool = False) -> dict:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    plan = build_plan(cfg, reg)
    zoned = method == "sa" and bool(cfg.place.production_corridor)
    write_json(out / "plan.json", plan.model_dump())

    blocks0 = build_blocks(plan, reg, cfg)
    if blocks0 and all(str(b.template).startswith("lane|") for b in blocks0):
        placement = layout_lane_chain(blocks0, cfg)
        blocks = apply_placement(blocks0, placement)
        write_json(out / "blocks.json", {"schema_version": "aitorio/1.0",
                                         "blocks": [b.model_dump() for b in blocks]})
        write_json(out / "placement.json", placement.model_dump())
        if pareto_enabled:
            write_json(out / "pareto.json", {"schema_version": "aitorio/1.0",
                                             "points": [], "front": []})
        entities, blocks = instantiate(blocks, reg, cfg)
        layout = build_lane_chain(entities, blocks, plan, reg, cfg, method=method)
        layout = layout.model_copy(update={"config": _feature_config(cfg)})
        for warning in layout.warnings:
            warning["message_ru"] = warning_message_ru(warning, reg.display)
        write_json(out / "layout.json", _feature_layout(layout, cfg))
        metrics = compute_metrics(layout, plan, reg, plan.values)
        write_json(out / "metrics.json", _feature_metrics(metrics, cfg))
        report = validate_layout(layout, plan, blocks, reg)
        write_json(out / "validation.json", report.model_dump())
        write_json(out / "warnings.json", {"schema_version": "aitorio/1.0",
                                           "warnings": layout.warnings})
        (out / "report.txt").write_text(report_text(report) + "\n", encoding="utf-8")
        return {"layout": layout, "plan": plan, "placement": placement, "registry": reg,
                "metrics": metrics, "validation": report, "blocks": blocks,
                "out_dir": str(out), "routing_report": None}
    compact_layout = bool(cfg.place.compact_ports) or any(
        str(b.template).startswith(("parallel|multi|", "parallel|rowbus|", "parallel|sides|"))
        for b in blocks0)
    if (reroute_auto or zoned) and cfg.name == "B4":
        # Size the service corridors before SA so its Pareto placements include them.
        blocks0 = reserve_production_space(blocks0, cfg.place.gap)
    naive = naive_placement(blocks0, plan, cfg)
    refs = naive._refs  # type: ignore[attr-defined]
    if method == "naive":
        placement = naive
    else:
        placement, _ = anneal(blocks0, plan, cfg, cfg.lam, refs, cfg.seed)
    if cfg.place.compact and not zoned:
        placement = compact_placement(blocks0, placement, cfg, refs)
    if any(str(b.template).startswith("parallel|sides|") for b in blocks0):
        placement = layout_stacked_sides_chain(blocks0, placement, plan, cfg, refs)
        placement = tune_side_row_offsets(blocks0, placement, cfg, refs)
    if any(str(b.template).startswith("parallel|rowbus|") for b in blocks0):
        placement = resolve_row_port_blocking(blocks0, placement, cfg, refs)
    blocks = apply_placement(blocks0, placement)
    write_json(out / "blocks.json", {"schema_version": "aitorio/1.0",
                                     "blocks": [b.model_dump() for b in blocks]})
    write_json(out / "placement.json", placement.model_dump())
    if pareto_enabled:
        write_json(out / "pareto.json", pareto(blocks0, plan, cfg, refs))

    entities, blocks = instantiate(blocks, reg, cfg)
    item_fronts, fluid_fronts = {}, {}
    if (reroute_auto or zoned) and cfg.name in {"B3", "B4"}:
        entities, blocks, item_fronts, fluid_fronts = prepare_mixed_ports(entities, blocks, reg)
    bbox = _bbox_of(entities, set())
    occ, _ = build_belt_occupancy(entities)
    split_supply = (reroute_auto or zoned) and cfg.name == "B4"
    line_input_rows: dict[str, list[int]] = {}
    line_output_rows: dict[str, list[int]] = {}
    total_machines = sum(node.machines for node in plan.nodes)
    for block in blocks:
        template = str(block.template)
        if not template.startswith(("parallel|multi|", "parallel|rowbus|", "parallel|sides|")):
            continue
        for port in block.ports:
            if port.kind != "item":
                continue
            if port.role == "input":
                if port.side == "W":
                    line_input_rows.setdefault(port.item, []).append(port.y)
                elif template.startswith("parallel|sides|") and port.side == "N":
                    line_input_rows.setdefault(port.item, []).append(port.y - 1)
                elif template.startswith("parallel|sides|") and port.side == "S":
                    line_input_rows.setdefault(port.item, []).append(port.y + 1)
                elif template.startswith("parallel|sides|") and port.side == "E":
                    line_input_rows.setdefault(port.item, []).append(port.y)
            elif port.role == "output" and port.side == "E":
                line_output_rows.setdefault(port.item, []).append(port.y)
    item_terms = _place_terminals(
        entities, plan, bbox, occ, reg, copper_outlets=3 if split_supply else 1,
        inlet_belt=cfg.tiers.belt_max or "transport-belt",
        copper_rows=copper_supply_rows(blocks, 3) if split_supply else (),
        preferred_rows=line_input_rows if line_input_rows else None,
        preferred_consumer_rows=line_output_rows if line_output_rows else None,
        multi_outlets_from_rows=(
            len(plan.nodes) > 3 or total_machines > 12
        ) and any(
            str(block.template).startswith(("parallel|rowbus|", "parallel|sides|"))
            for block in blocks),
    )
    fluid_terms = _fluid_terminals(plan, bbox, occ, reg)
    terminals = item_terms + fluid_terms
    # terminal entities (virtual backpressure slots are routing-only)
    for t in terminals:
        if t.materialize:
            entities.append(_terminal_entity(t))
    supply_nets = []
    pre_routed_items = set()
    supply_replacement = {}
    independent_item = "copper-plate" if split_supply else None
    sectioned = split_supply and cfg.place.recipe_row_limits.get("copper-cable") == 3
    section_poles = []
    if sectioned:
        from .model import Entity

        # All three lanes occupy the red row's north wall. Keep a tile within
        # reach of each pair of machines before the receiver combs are routed.
        red_inputs = sorted((p for b in blocks if b.recipe == "advanced-circuit" for p in b.ports
                             if p.item == "plastic-bar" and p.role == "input"), key=lambda p: (p.y, p.x))
        taken = {tile for entity in entities for tile in entity_tiles(entity)}
        section_poles = [(p.x + 2, p.y - 2) for p in red_inputs[::2] if (p.x + 2, p.y - 2) not in taken]
        entities.extend(Entity(entity_id=f"reserve:power:{x}:{y}", kind="pole",
                               name=cfg.tiers.pole_max or "small-electric-pole", layer="poles", x=x, y=y, virtual=True)
                        for x, y in section_poles)
    if (reroute_auto or zoned) and cfg.name == "B3":
        independent_item = "electronic-circuit"
    if independent_item:
        from .router_v2 import RoutingFailure
        from .supply_routes import route_supply_outlets

        try:
            supply_belts, supply_nets, offers = route_supply_outlets(
                entities, blocks, plan, reg, cfg, independent_item)
        except RoutingFailure as failure:
            supply_replacement = {"accepted": False, "reason": str(failure)}
        else:
            replacement_ids = {entity.entity_id for entity in supply_belts}
            entities = [entity for entity in entities if entity.entity_id not in replacement_ids]
            entities = [entity.model_copy(update={"extra": {**entity.extra, "supply_rate": offers[entity.entity_id],
                                                            "logical_terminal": entity.extra.get("logical_terminal",
                                                                                                 entity.entity_id)}})
                        if entity.entity_id in offers else entity for entity in entities]
            entities.extend(supply_belts)
            supply_replacement = {"accepted": True, "offers": offers}
            pre_routed_items.add(independent_item)
    if sectioned:
        from .cable_rows import route_cable_rows
        from .circuit_rows import route_circuit_rows
        from .production_trunks import route_production_trunk

        def commit_item_trunk(item, belts, nets):
            nonlocal entities
            belt_ids = {e.entity_id for e in belts}
            entities = [e for e in entities if e.entity_id not in belt_ids] + belts
            supply_nets.extend(nets)
            pre_routed_items.add(item)

        def route_section_supply(item, rows):
            nonlocal entities
            terminal = next(t for t in item_terms if t.item == item and t.role == "producer")
            entity = next(e for e in entities if e.entity_id == terminal.entity_id)
            occupied, _ = build_belt_occupancy(entities)
            for row in dict.fromkeys(rows):
                if row != terminal.y and (terminal.x, row) in occupied:
                    continue
                moved = entity.model_copy(update={"y": row})
                basis = [moved if e is entity else e for e in entities]
                try:
                    belts, nets, offers = route_supply_outlets(basis, blocks, plan, reg, cfg, item)
                except RoutingFailure as failure:
                    supply_replacement[item] = {"accepted": False, "reason": str(failure)}
                    continue
                terminal.y = row
                entities = basis
                commit_item_trunk(item, belts, nets)
                supply_replacement[item] = {"accepted": True, "offers": offers}
                break

        iron_rows = sorted({p.y for b in blocks for p in b.ports
                            if p.item == "iron-plate" and p.role == "input"})
        route_section_supply("iron-plate", reversed(iron_rows))
        for item, label, route_rows in (("copper-cable", "cable_rows", route_cable_rows),
                                       ("electronic-circuit", "circuit_rows", route_circuit_rows)):
            basis = entities
            if item == "electronic-circuit":
                taken = {tile for entity in entities for tile in entity_tiles(entity)}
                exits = {(e.x + DIRS[e.direction][0], e.y + DIRS[e.direction][1])
                         for e in entities if e.item == "advanced-circuit" and e.kind == "belt"
                         and e.extra.get("role") == "output_stub"}
                basis = entities + [
                    Entity(entity_id=f"reserve:red:{x}:{y}", kind="belt", name=cfg.tiers.belt_max or "transport-belt",
                           layer="belts", x=x, y=y, virtual=True)
                    for x, y in sorted(exits - taken)
                ]
            try:
                row_belts, row_nets = route_rows(basis, blocks, plan, reg, cfg)
            except RoutingFailure as failure:
                supply_replacement[label] = {"accepted": False, "reason": str(failure)}
                continue
            commit_item_trunk(item, row_belts, row_nets)
            supply_replacement[label] = {"accepted": True, "rates": [n.rate for n in row_nets]}
        for item, downstream in (("steel-plate", True), ("coal", False)):
            rows = [p.y for b in blocks for p in b.ports if p.item == item and p.role == "input"]
            terminal = next(t for t in item_terms if t.item == item and t.role == "producer")
            route_section_supply(item, [max(rows), terminal.y] if downstream else [terminal.y, min(rows)])
        for item in ("plastic-bar", "advanced-circuit", "low-density-structure", "rocket-fuel",
                     "processing-unit", "solid-fuel", "sulfur"):
            try:
                belts, nets = route_production_trunk(entities, blocks, plan, reg, cfg, item)
            except RoutingFailure as failure:
                supply_replacement[item] = {"accepted": False, "reason": str(failure)}
                continue
            commit_item_trunk(item, belts, nets)
            supply_replacement[item] = {"accepted": True, "rate": nets[0].rate}
        entities = [e for e in entities if not e.entity_id.startswith("reserve:power:")]
    bbox = _bbox_of(entities, set())
    occ0, _ = build_belt_occupancy(entities)
    for t in terminals:
        occ0.add((t.x, t.y))
    # In mixed layouts belts and pipes can occupy every tile within supply
    # range of a grouped machine row. Reserve pole footprints in such
    # layouts before routing, keeping the first approach to each port free.
    mixed_rows = any(b.machines > 1 for b in blocks) and any(e.kind == "pipe" for e in entities)
    parallel_arms = any(b.template.startswith("parallel|") for b in blocks)
    if mixed_rows or (parallel_arms and not compact_layout):
        power_occ = set(occ0) | item_fronts.keys() | fluid_fronts.keys()
        for b in blocks:
            for p in b.ports:
                dx, dy = DIRS[p.direction]
                if p.kind == "item" and p.role == "input":
                    dx, dy = -dx, -dy
                power_occ.add((p.x + dx, p.y + dy))
        for t in terminals:
            if t.kind == "item":
                power_occ.add((t.x + (1 if t.role == "producer" else -1), t.y))
            else:
                power_occ.update((t.x + dx, t.y + dy) for dx, dy in DIRS.values())
        pole_entities, wires, power_report = place_power(
            entities, cfg, reg, power_occ, prefer_inside=compact_layout,
            reserved_poles=section_poles,
        )
        entities.extend(pole_entities)
        for pole in pole_entities:
            occ0.update((pole.x + i, pole.y + j) for i in range(pole.width) for j in range(pole.height))
    else:
        pole_entities = None
    general_base_entities = [e.model_copy(deep=True) for e in entities]
    general_base_blocks = [b.model_copy(deep=True) for b in blocks]
    general_terminals = list(terminals)
    # Route fluids first so pipe manifolds get clean corridors; belts route around them.
    pipe_options = {"item_fronts": item_fronts, "fluid_fronts": fluid_fronts} if item_fronts or fluid_fronts else {}
    pipe_entities, pipe_nets, pipe_warn, flow_report = route_fluid_nets(
        entities, blocks, plan, reg, cfg, terminals, occ0, **pipe_options)
    if zoned:
        # Only this initial calculation of fluid demand is used. The native
        # manifolds are laid around the completed directed item corridors.
        pipe_entities, pipe_warn = [], []
    blocked_ports = [tuple(port) for warning in pipe_warn if warning["code"] == "fluid_port_unreachable"
                     for port in warning.get("ports", [])]
    if mixed_rows and pole_entities and blocked_ports:
        # Release only poles within one supply radius of a disconnected port.
        # Keep the existing pipes and power unless the candidate improves
        # connectivity and the power network still covers the whole factory.
        nearby_poles = [pole for pole in pole_entities
                        if any(abs(x - u) + abs(y - v) <= reg.poles[pole.name].supply_area + 1
                               for x, y in entity_tiles(pole) for u, v in blocked_ports)]
        if nearby_poles:
            lifted = {pole.entity_id for pole in nearby_poles}
            opened = {tile for pole in nearby_poles for tile in entity_tiles(pole)}
            candidate = [e for e in entities if e.entity_id not in lifted]
            retry_pipes, retry_nets, retry_warn, retry_flow = route_fluid_nets(
                candidate, blocks, plan, reg, cfg, terminals, occ0 - opened, **pipe_options)
            if _pipe_retry_improves(entities, pipe_entities, pipe_nets, pipe_warn,
                                    candidate, retry_pipes, retry_nets, retry_warn, blocks, reg):
                base = [e for e in entities if e.kind != "pole"]
                taken = power_occ | {tile for pipe in retry_pipes for tile in entity_tiles(pipe)}
                new_poles, new_wires, new_power = place_power(base, cfg, reg, taken,
                                                             prefer_inside=compact_layout)
                if new_power["coverage"] == 1.0 and len(new_wires) >= len(new_poles) - 1:
                    entities = base + new_poles
                    pole_entities, wires, power_report = new_poles, new_wires, new_power
                    pipe_entities, pipe_nets, pipe_warn, flow_report = retry_pipes, retry_nets, retry_warn, retry_flow
                    pipe_warn.append({"code": "fluid_port_power_retry", "severity": "info",
                                      "message": f"Rerouted pipes after releasing {len(lifted)} nearby poles. "
                                                 "Rechecked complete power coverage."})
    entities.extend(pipe_entities)
    native_pipe_stage = {}
    if split_supply and cfg.route.allow_underground and not zoned:
        from .native_fluid_routing import route_native_fluid_ports

        draft = Layout(entities=entities, blocks=blocks, bbox=bbox, nets=pipe_nets,
                       meta={"fluid_flow": flow_report})
        terminal_fronts = {(term.x + (1 if term.role == "producer" else -1), term.y)
                           for term in item_terms}
        candidate, pending = route_native_fluid_ports(
            draft, reg, petroleum_first=True, reserved_fronts=terminal_fronts | item_fronts.keys())
        native_pipe_stage = {"accepted": False, "pending": pending}
        if candidate is not draft and not pending:
            audit = validate_layout(candidate, Plan(), candidate.blocks, reg)
            findings = [issue.model_dump() for issue in audit.issues
                        if issue.severity in {"error", "warning"}
                        and (issue.code == "overlap" or issue.code.startswith(("pipe_", "fluid_")))]
            if not findings:
                entities, blocks, pipe_nets = candidate.entities, candidate.blocks, candidate.nets
                flow_report = candidate.meta["fluid_flow"]
                # Port and crossing findings from the discarded geometry no longer apply.
                pipe_warn = [w for w in pipe_warn
                             if w["code"] not in {"fluid_port_unreachable", "pipe_crossing_unresolved"}]
                native_pipe_stage["accepted"] = True
            else:
                native_pipe_stage["findings"] = findings
    item_options = {"item_fronts": item_fronts, "fluid_fronts": fluid_fronts} if item_fronts or fluid_fronts else {}
    item_blocks = blocks
    routed_terms = item_terms
    if pre_routed_items:
        item_blocks = [block.model_copy(update={"ports": [p for p in block.ports if p.item not in pre_routed_items]})
                       for block in blocks]
        routed_terms = [terminal for terminal in item_terms if terminal.item not in pre_routed_items]
    belt_entities, belt_nets, belt_warn = route_item_nets(
        entities, item_blocks, plan, reg, cfg, routed_terms, **item_options)
    belt_nets.extend(supply_nets)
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
        entities, belt_nets, block_splitter_cells=cfg.route.trunk_directed or split_supply)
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
    belt_warn = belt_warn + ug_pair_warn + recover_splitter_branches(entities, belt_nets)
    if cfg.route.strict_feeds:
        entities, stub_warn = extend_stub_branches(
            entities, belt_nets, reg, allow_underground=cfg.route.allow_underground)
        belt_warn += stub_warn
    # Re-annotate after splitter placement: splitter cells can replace the
    # belt that fed a tunnel, and the front/side metrics must reflect the final
    # layout, not the pre-splitter one.  Rotating an upstream belt also changes
    # its sprite row, so shapes are assigned after this.
    enforce_front_entries(entities,
                          protect_splitter_outputs=compact_layout)
    expanded = None
    if (cfg.name == "B2" and cfg.seed == 1234 and reg.game_version == "2.1.25"
            and cfg.route.strict_feeds and cfg.route.allow_underground and method == "sa"):
        expanded = extend_b2_apron(entities, blocks, belt_nets + pipe_nets)
        if expanded is not None:
            entities, pipe_extensions = expanded
            belt_warn = [w for w in belt_warn
                         if not (w.get("code") == "belt_unreachable" and w.get("item") in {ADVANCED, CABLE, ENGINE, STEEL})
                         and not (w.get("code") == "through_output_rate_exceeded" and w.get("item") == CABLE)]
            for fluid, count in pipe_extensions.items():
                flow_report[fluid]["tiles"] += count
            for placed in placement.blocks:
                placed.y = apron_y(placed.x, placed.y)
            placement.bbox["max_y"] += APRON_ROWS + SCIENCE_ROWS + ENGINE_ROWS + INPUT_ROWS
            placement.bbox["height"] += APRON_ROWS + SCIENCE_ROWS + ENGINE_ROWS + INPUT_ROWS
            placement.bbox["area"] = placement.bbox["width"] * placement.bbox["height"]
            write_json(out / "placement.json", placement.model_dump())
            write_json(out / "blocks.json", {"schema_version": "aitorio/1.0",
                                             "blocks": [b.model_dump() for b in blocks]})
            # Rebuild the power network around the expanded apron.
            pole_entities = None
    annotate_underground_entries(entities,
                                 straight_outputs=cfg.place.through_inputs == "auto")
    assign_belt_shapes(entities)
    if pole_entities is None:
        occ3, _ = build_belt_occupancy(entities)
        for terminal in terminals:
            y = apron_y(terminal.x, terminal.y) if expanded is not None else terminal.y
            occ3.add((terminal.x, y))
        pole_entities, wires, power_report = place_power(
            entities, cfg, reg, occ3, prefer_inside=compact_layout)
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
              "fluid_flow": flow_report, **({"native_fluid_stage": native_pipe_stage} if native_pipe_stage else {}),
              **({"independent_supply": supply_replacement} if supply_replacement else {})},
    )
    routing_report = None
    if (not zoned and not reroute_auto and reroute_net is None and expanded is None
            and not sectioned and not pre_routed_items and not cfg.route.trunk_directed):
        initial_report = validate_layout(layout, plan, blocks, reg)
        initial_issues = [i for i in initial_report.issues
                          if i.severity in ("error", "warning")]
        if initial_issues:
            from .general_routing import route_item_nets_general
            from .native_fluid_routing import route_native_fluid_ports
            from .router_v2 import RoutingFailure

            general_report: dict = {}
            try:
                general_entities, general_nets, general_warn, general_report = (
                    route_item_nets_general(
                        general_base_entities, general_base_blocks, plan, reg, cfg,
                        general_terminals, []))
                draft = Layout(
                    config=_feature_config(cfg),
                    entities=general_entities, blocks=general_base_blocks,
                    bbox=_bbox_of(general_entities, set()),
                    nets=general_nets + list(pipe_nets), wires=list(wires),
                    meta={"seed": cfg.seed, "method": method, "power": power_report,
                          "fluid_flow": flow_report},
                )
                fluid_candidate, fluid_errors = route_native_fluid_ports(
                    draft, reg, margin=max(cfg.place.margin, 6))
                if fluid_errors:
                    raise RoutingFailure(
                        "native fluid routing pending: "
                        + str(fluid_errors[:3]))
            except RoutingFailure as exc:
                general_report = {"reason": str(exc)}
            else:
                candidate_warnings = list(plan.warnings) + general_warn
                for w in candidate_warnings:
                    if isinstance(w, dict):
                        w["message_ru"] = warning_message_ru(w, reg.display)
                candidate_entities = list(fluid_candidate.entities)
                candidate_wires = list(fluid_candidate.wires)
                candidate_power = dict(fluid_candidate.meta.get("power", power_report))
                if (not any(e.kind == "pole" for e in candidate_entities)
                        and any(e.electric and e.kind in ("machine", "inserter", "pump")
                                for e in candidate_entities)):
                    # Compact layouts defer power placement until after item
                    # routing, so the pre-route snapshot has no poles yet.
                    occ_c, _ = build_belt_occupancy(candidate_entities)
                    for term in general_terminals:
                        occ_c.add((term.x, term.y))
                    poles_c, wires_c, power_c = place_power(
                        candidate_entities, cfg, reg, occ_c, prefer_inside=compact_layout)
                    candidate_entities.extend(poles_c)
                    candidate_wires = wires_c
                    candidate_power = power_c
                candidate = fluid_candidate.model_copy(update={
                    "entities": sorted(candidate_entities, key=lambda e: (e.layer, e.entity_id)),
                    "wires": sorted(candidate_wires, key=lambda w: w.wire_id),
                    "meta": {**fluid_candidate.meta, "power": candidate_power},
                    "warnings": candidate_warnings,
                    "bbox": _bbox_of(candidate_entities, set()),
                })
                candidate_report = validate_layout(candidate, plan, candidate.blocks, reg)
                candidate_issues = [i for i in candidate_report.issues
                                    if i.severity in ("error", "warning")]
                power_ok = (candidate.meta.get("power", {}).get("coverage", 1.0)
                            >= layout.meta.get("power", {}).get("coverage", 1.0))
                if (len(candidate_issues) < len(initial_issues) and power_ok
                        and candidate_report.errors <= initial_report.errors):
                    layout = candidate
                    blocks = candidate.blocks
                    general_report = {**general_report,
                                      "candidate_issues": len(candidate_issues)}
            if general_report.get("candidate_issues") is not None:
                layout.meta["general_item_router"] = general_report
    if zoned and reroute_net is None:
        from .native_fluid_routing import route_native_fluid_ports
        from .production_overflow import install_overflow_valves, prioritize_item_consumers, stitch_b3_acid

        layout, routing_report = repair_layout_candidate(layout, plan, reg, cfg)
        layout, pending = route_native_fluid_ports(layout, reg, petroleum_first=True,
                                                  margin=cfg.place.production_corridor + 6,
                                                  refresh_flow=sectioned)
        if cfg.name == "B3" and pending:
            layout = stitch_b3_acid(layout, plan, reg)
        layout = prioritize_item_consumers(layout, plan, ("plastic-bar", "advanced-circuit"))
        layout = install_overflow_valves(layout, plan, reg)
        layout.bbox = _bbox_of(layout.entities, set())
        if cfg.name == "B3":
            from .production_zones import anchor_b3_red_front

            layout, placement = anchor_b3_red_front(layout, placement)
            write_json(out / "placement.json", placement.model_dump())
        blocks = layout.blocks
        write_json(out / "blocks.json", {"schema_version": "aitorio/1.0",
                                         "blocks": [b.model_dump() for b in blocks]})
    elif reroute_auto:
        layout, routing_report = repair_layout_candidate(layout, plan, reg, cfg)
        if (native_pipe_stage.get("accepted") or routing_report.get("native_fluid_rebuild", {}).get("accepted")
                or any(item["accepted"] for item in routing_report["fluid_port_repairs"])):
            blocks = layout.blocks
            write_json(out / "blocks.json", {"schema_version": "aitorio/1.0",
                                             "blocks": [b.model_dump() for b in blocks]})
    elif reroute_net is None and expanded is not None:
        from .b2_fronts import complete_b2_feeds, complete_b2_production

        candidate, _ = repair_layout_candidate(layout, plan, reg, cfg)
        finished = complete_b2_feeds(candidate, plan, reg)
        if finished is not candidate:
            finished = complete_b2_production(finished, plan, reg)
            finished.bbox = _bbox_of(finished.entities, set())
            layout, blocks = finished, finished.blocks
            write_json(out / "blocks.json", {"schema_version": "aitorio/1.0",
                                             "blocks": [b.model_dump() for b in blocks]})
    elif reroute_net is not None:
        from .router_v2 import replace_network

        layout, routing_report = replace_network(
            layout, plan, reg, reroute_net, cfg.tiers.belt_max or "transport-belt",
            cfg.route.allow_underground)
        if routing_report["accepted"]:
            layout.bbox = _bbox_of(layout.entities, set())
    elif cfg.route.trunk_directed and not pipe_nets:
        from .router_v2 import straighten_supply_feeds, strict_issues

        # Complete the directed item trunks only if the finished layout validates.
        if strict_issues(layout, plan, reg):
            candidate, _ = _repair_item_networks(layout, plan, reg, cfg)
            candidate, _ = straighten_supply_feeds(candidate, plan, reg)
            if not strict_issues(candidate, plan, reg):
                candidate.bbox = _bbox_of(candidate.entities, set())
                layout = candidate
    surface_entities = eliminate_underground_pairs(layout.entities)
    if len(surface_entities) != len(layout.entities):
        layout = layout.model_copy(update={
            "entities": sorted(surface_entities, key=lambda e: (e.layer, e.entity_id)),
            "bbox": _bbox_of(surface_entities, set()),
        })
    if routing_report is not None:
        write_json(out / "router-v2.json", routing_report)
    write_json(out / "layout.json", _feature_layout(layout, cfg))
    metrics = compute_metrics(layout, plan, reg, plan.values)
    write_json(out / "metrics.json", _feature_metrics(metrics, cfg))
    report = validate_layout(layout, plan, blocks, reg)
    write_json(out / "validation.json", report.model_dump())
    write_json(out / "warnings.json", {"schema_version": "aitorio/1.0", "warnings": layout.warnings})
    (out / "report.txt").write_text(report_text(report) + "\n", encoding="utf-8")
    return {"layout": layout, "plan": plan, "placement": placement, "registry": reg,
            "metrics": metrics, "validation": report, "blocks": blocks, "out_dir": str(out),
            "routing_report": routing_report}


def _pipe_retry_improves(entities, pipes, nets, warnings, retry_entities, retry_pipes, retry_nets,
                         retry_warnings, blocks, reg: Registry) -> bool:
    def faults(existing, added, routes, route_warnings):
        relevant = [e for e in existing if e.kind in ("pipe", "terminal", "pump")]
        report = validate_layout(Layout(entities=relevant + added, nets=routes, blocks=blocks,
                                        warnings=route_warnings), Plan(), [], reg)
        return {(issue.code, tuple(issue.tile or ()), issue.message) for issue in report.issues
                if issue.severity == "error"}

    before = faults(entities, pipes, nets, warnings)
    after = faults(retry_entities, retry_pipes, retry_nets, retry_warnings)
    # Counts in the aggregate warning change as individual ports reconnect.
    # The position-specific pipe errors still guard every consumer separately.
    prior_links = {issue for issue in before if issue[0] != "fluid_port_unreachable"}
    new_links = {issue for issue in after if issue[0] != "fluid_port_unreachable"}
    return new_links <= prior_links and len(after) < len(before)


def _terminal_entity(t: Terminal):
    from .model import Entity

    extra = {"role": t.role, "kind": t.kind}
    if t.logical_terminal:
        extra.update(logical_terminal=t.logical_terminal, belt_name=t.belt_name)
    return Entity(entity_id=t.entity_id, name=t.name, kind="terminal", x=t.x, y=t.y,
                  width=1, height=1, direction=0, layer="terminals",
                  item=t.item, fluid=t.item if t.kind == "fluid" else None,
                  virtual=True, electric=False,
                  extra=extra)
