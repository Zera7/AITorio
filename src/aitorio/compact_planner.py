"""Unified compact lane-chain planner for small item/fluid DAGs.

This module owns eligibility checks and the deterministic chain -> line ->
general strategy cascade.  Blocks and templates stay in ``blocks.py``;
``lane_chain.py`` builds the physical belt/bus geometry from the planned specs.
It depends only on the domain model, config and shared belt rules, so it never
imports ``blocks`` (no cycles).
"""
from __future__ import annotations

import heapq
import itertools
import math
import random
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

from .belt_rules import (
    DIR_E,
    produced_output_lane,
    supplied_terminal_lane,
    terminal_side_dy,
    upstream_tile,
)
from .config import Config
from .inserter_rates import inserter_rate
from .inserter_select import (
    InserterSelectionError,
    is_multitype,
    max_far_rate,
    near_types,
    select_inserter,
    validate_inserter_config,
)
from .model import Plan, Recipe, Registry

LONG_HANDED_INSERTER = "long-handed-inserter"


class UnsupportedCompactPlanError(Exception):
    """A compact-eligible plan cannot be packed with the compact templates."""


@dataclass
class CompactPlan:
    """One chosen compact strategy for a small compact DAG.

    ``kind`` is ``"chain"``, ``"line"`` or ``"general"``.  ``nodes`` holds the
    per-node template specs consumed by ``build_blocks``; ``per`` is the
    throttled craft rate per machine used for block flows; ``order`` is the
    left-to-right block order when the strategy defines one.
    """

    kind: str
    per: dict[str, float]
    nodes: dict[str, dict]
    order: list[str] = field(default_factory=list)
    item_lanes: dict[str, int] = field(default_factory=dict)


def spread(k: int, span: int) -> list[int]:
    if k <= 0:
        return []
    if k == 1:
        return [span // 2]
    if k >= span:
        return list(range(span)) + [span - 1] * (k - span)
    return [round(i * (span - 1) / (k - 1)) for i in range(k)]


def recipe_items(recipe: Recipe, reg: Registry):
    item_inputs = [i.name for i in recipe.ingredients if i.type == "item" and i.name not in reg.fluids]
    item_outputs = [r.name for r in recipe.results if r.type == "item" and r.name not in reg.fluids]
    fluid_inputs = [i.name for i in recipe.ingredients if i.name in reg.fluids or i.type == "fluid"]
    fluid_outputs = [r.name for r in recipe.results if r.name in reg.fluids or r.type == "fluid"]
    return item_inputs, item_outputs, fluid_inputs, fluid_outputs


_FLUID_DIR_SIDE = {0: "N", 4: "E", 8: "S", 12: "W"}


def machine_fluid_sides(machine) -> tuple[list[str], list[str]]:
    """Return (input_sides, output_sides) derived from machine fluid boxes."""
    ins: list[str] = []
    outs: list[str] = []
    for box in machine.fluid_boxes:
        side = _FLUID_DIR_SIDE.get(box.connections[0] if box.connections else 0, "N")
        if box.production_type == "output":
            outs.append(side)
        else:
            ins.append(side)
    return ins, outs


def fluid_port_slots(recipe: Recipe, reg: Registry, machine) -> list[tuple[str, str, str]]:
    """Deterministic (side, role, fluid) slots for one machine's fluid boxes."""
    fin, fout = machine_fluid_sides(machine)
    slots: list[tuple[str, str, str]] = []
    fluid_in = [i.name for i in recipe.ingredients
                if i.type == "fluid" or i.name in reg.fluids]
    fluid_out = [r.name for r in recipe.results
                 if r.type == "fluid" or r.name in reg.fluids]
    for idx, fluid in enumerate(fluid_in):
        side = fin[idx % len(fin)] if fin else "N"
        slots.append((side, "input", fluid))
    for idx, fluid in enumerate(fluid_out):
        side = fout[idx % len(fout)] if fout else "S"
        slots.append((side, "output", fluid))
    return slots


def effective_per(plan: Plan, node, recipe: Recipe, *,
                   allow_intermediate: bool = False) -> float:
    """Per-machine craft rate after back-pressure throttling.

    A machine whose single result is back-pressured can only run at the demand
    that actually leaves the node.  The lane-chain compact path scales throttled
    intermediate nodes too; legacy plans keep their historical final-target
    behaviour so benchmark layouts stay byte-identical.
    """
    per = node.rate / node.machines if node.machines else 0.0
    if len(recipe.results) == 1 and node.machines:
        result = recipe.results[0]
        throttled = (result.name in plan.products
                     or (allow_intermediate and result.name in plan.surplus))
        backpressured = plan.surplus_mode.get(result.name) == "backpressure" and throttled
        if backpressured:
            delivered = sum(e.rate for e in plan.edges if e.source == node.node_id
                            and not e.sink.startswith("backpressure:"))
            if delivered > 0:
                per = min(per, delivered / result.amount / node.machines)
    return per


def _lane_plan_ready(plan: Plan, rate: float) -> bool:
    """Common preconditions for compact lane-chain plan recognition."""
    return (rate > 0 and len(plan.products) >= 1
            and all(mode == "backpressure" for mode in plan.surplus_mode.values()))


def _lane_chain_plan(
    plan: Plan, reg: Registry, cfg: Config, rate: float,
) -> tuple[dict[str, dict], dict[str, float], list[str]] | None:
    """Recognize a compact two-producer -> one-consumer item chain.

    The line layout places all machines in one horizontal row: two
    single-machine producers left, one consumer row right, with shared inputs
    on one dual-lane supply row and outputs merged onto one dual-lane belt.
    """
    if len(plan.nodes) != 3 or not _lane_plan_ready(plan, rate):
        return None
    nodes = {n.node_id: n for n in plan.nodes}
    out_edges: dict[str, list[str]] = {}
    for e in plan.edges:
        if e.source in nodes and e.sink in nodes:
            out_edges.setdefault(e.source, []).append(e.sink)
    consumers = [n for n in plan.nodes if not out_edges.get(n.node_id)]
    if len(consumers) != 1:
        return None
    consumer = consumers[0]
    producers = sorted([n for n in plan.nodes if n.node_id != consumer.node_id
                        and consumer.node_id in out_edges.get(n.node_id, [])],
                       key=lambda n: n.recipe)
    if len(producers) != 2 or any(out_edges.get(p.node_id) != [consumer.node_id]
                                  for p in producers):
        return None
    if any(p.machines != 1 for p in producers):
        return None
    if consumer.machines <= 0 or consumer.machines > cfg.place.max_block_machines:
        return None
    recipes = {n.node_id: reg.recipes[n.recipe] for n in plan.nodes}
    item_io = {nid: recipe_items(recipes[nid], reg) for nid in nodes}
    if any(fin or fout for _, _, fin, fout in item_io.values()):
        return None
    per = {nid: effective_per(plan, nodes[nid], recipes[nid], allow_intermediate=True)
           for nid in nodes}
    flows: dict[str, tuple[dict[str, float], dict[str, float]]] = {}
    for nid in nodes:
        r = recipes[nid]
        ins = {i.name: i.amount * per[nid] for i in r.ingredients if i.type == "item"}
        outs = {o.name: o.amount * per[nid] for o in r.results if o.type == "item"}
        flows[nid] = (ins, outs)
    p_in: dict[str, list[str]] = {}
    p_out: dict[str, list[str]] = {}
    for p in producers:
        nid = p.node_id
        item_in, item_out, _, _ = item_io[nid]
        if len(item_in) > 3 or len(item_out) != 1:
            return None
        if any(flows[nid][0].get(it, 0.0) > rate + 1e-9 or
               flows[nid][1].get(it, 0.0) > rate + 1e-9 for it in set(item_in + item_out)):
            return None
        p_in[nid] = list(item_in)
        p_out[nid] = list(item_out)
    c_in, c_out, _, _ = item_io[consumer.node_id]
    if len(c_out) != 1 or len(c_in) != 2:
        return None
    if set(c_in) != {p_out[p.node_id][0] for p in producers}:
        return None
    if len({p_out[p.node_id][0] for p in producers}) != 2:
        return None
    if any(flows[consumer.node_id][0].get(it, 0.0) > rate + 1e-9 or
           flows[consumer.node_id][1].get(it, 0.0) > rate + 1e-9 for it in c_in + c_out):
        return None
    if any(p_in[p.node_id] and not set(p_in[p.node_id]) <= set(plan.supplied)
           for p in producers):
        return None
    p1, p2 = producers
    s1, s2 = set(p_in[p1.node_id]), set(p_in[p2.node_id])
    shared = sorted(s1 & s2)
    unique1, unique2 = sorted(s1 - s2), sorted(s2 - s1)
    # The producer with unique (single-producer) inputs sits leftmost so its
    # inputs can reach the west edge; the right producer has shared inputs only.
    if not unique1 and unique2:
        p1, p2 = p2, p1
        unique1, unique2 = unique2, unique1
    if len(shared) != 2 or unique2 or len(unique1) > 3:
        return None
    m1 = reg.machines[p1.machine]
    if m1.width < len(shared) or unique1 and len(unique1) > m1.height:
        return None
    lane_order = [p_out[p1.node_id][0], p_out[p2.node_id][0]]
    direct_item = lane_order[1]
    width = m1.width
    info = {
        p1.node_id: {"kind": "producer", "shared": shared,
                     "unique": unique1, "output": p_out[p1.node_id][0],
                     "output_dist": 1,
                     "output_off": (width - 1 if p_out[p1.node_id][0] == direct_item
                                    else width // 2)},
        p2.node_id: {"kind": "producer", "shared": shared,
                     "unique": unique2, "output": p_out[p2.node_id][0],
                     "output_dist": 1,
                     "output_off": (width - 1 if p_out[p2.node_id][0] == direct_item
                                    else width // 2)},
        consumer.node_id: {"kind": "consumer", "inputs": lane_order,
                           "output": c_out[0]},
    }
    if is_multitype(cfg):
        try:
            for p in producers:
                nid = p.node_id
                info[nid]["shared_inserters"] = [
                    select_inserter(cfg, reg, flows[nid][0][it], 1)
                    for it in shared]
                info[nid]["unique_inserters"] = [
                    select_inserter(cfg, reg, flows[nid][0][it], 1)
                    for it in info[nid]["unique"]]
                info[nid]["output_inserter"] = select_inserter(
                    cfg, reg, flows[nid][1][info[nid]["output"]], 1)
            c_nid = consumer.node_id
            c_in_flow = max(
                0.0, sum(flows[c_nid][0].get(it, 0.0) for it in c_in))
            info[c_nid]["input_inserter"] = select_inserter(
                cfg, reg, c_in_flow, 1)
            info[c_nid]["output_inserter"] = select_inserter(
                cfg, reg, flows[c_nid][1].get(c_out[0], 0.0), 1)
        except InserterSelectionError:
            return None
    return info, per, [p1.node_id, p2.node_id, consumer.node_id]


def _line_topo_orders(nodes: dict, in_nodes: dict[str, set[str]],
                      consumer_id: str, preferred: list[str]):
    """Yield preferred line order first, then deterministic topological orders.

    The consumer row must stay rightmost.  Enumerating the remaining small
    topological space lets an earlier layout win whenever it fits the two-row
    (top/bottom) lane packing without extra belt rows.
    """
    yield preferred
    non_consumer = [nid for nid in nodes if nid != consumer_id]
    seen = {tuple(preferred)}

    def dfs(seq: list[str], placed: set[str]):
        if len(seq) == len(non_consumer):
            cand = [*seq, consumer_id]
            key = tuple(cand)
            if key not in seen:
                seen.add(key)
                yield cand
            return
        ready = sorted(
            [nid for nid in non_consumer
             if nid not in placed and in_nodes[nid] <= placed],
            key=lambda nid: (nodes[nid].recipe, nid))
        for nid in ready:
            placed.add(nid)
            seq.append(nid)
            yield from dfs(seq, placed)
            seq.pop()
            placed.remove(nid)

    yield from dfs([], set())


def _solve_lane_line_order(
    order: list[str],
    nodes: dict,
    W: int,
    prod_of_item: dict[str, str],
    consumers_of: dict[str, list[str]],
    all_items: list[str],
    fixed: dict[str, str],
    consumer_id: str,
    input_arms: dict[str, dict[str, int]],
    output_arms: dict[str, dict[str, int]],
    c_ins: list[str],
    c_product: str,
    supplied_items: set[str],
    side_item: str,
    per: dict[str, float],
    input_amounts: dict[str, dict[str, float]],
    output_flows: dict[str, dict[str, float]],
    rate_fast: float,
    rate_lh: float,
    cfg: Config,
    reg: Registry,
) -> dict[str, dict] | None:
    """Try one left-to-right block order for the two-row lane packing."""
    x_start: dict[str, int] = {}
    x_end: dict[str, int] = {}
    cursor = 0
    for nid in order:
        x_start[nid] = cursor
        x_end[nid] = cursor + nodes[nid].machines * W - 1
        cursor += nodes[nid].machines * W
    item_ranges: dict[str, tuple[int, int]] = {}
    for item in all_items:
        spans: list[tuple[int, int]] = []
        pn = prod_of_item.get(item)
        if pn is not None:
            spans.append((x_start[pn], x_end[pn]))
        for cn in consumers_of.get(item, []):
            spans.append((x_start[cn], x_end[cn]))
        if not spans:
            return None
        item_ranges[item] = (min(a for a, _ in spans), max(b for _, b in spans))
    row_counts: dict[str, Counter[int]] = {"top": Counter(), "bottom": Counter()}
    arm_counts = {nid: {"top": 0, "bottom": 0} for nid in nodes}
    arm_counts[consumer_id]["bottom"] += 1
    arm_counts[consumer_id]["top"] += output_arms[consumer_id][c_product]
    assignments: dict[str, str] = {}

    def apply_item(item: str, row: str) -> bool:
        lo, hi = item_ranges[item]
        for x in range(lo, hi + 1):
            if row_counts[row][x] >= 2:
                return False
        for x in range(lo, hi + 1):
            row_counts[row][x] += 1
        touched: list[tuple[str, int]] = []
        pn = prod_of_item.get(item)
        if pn is not None and pn != consumer_id:
            n = output_arms[pn][item]
            arm_counts[pn][row] += n
            touched.append((pn, n))
        for cn in consumers_of.get(item, []):
            if cn == consumer_id:
                continue
            n = input_arms[cn][item]
            arm_counts[cn][row] += n
            touched.append((cn, n))
        if any(arm_counts[nid]["top"] > W or arm_counts[nid]["bottom"] > W for nid in nodes):
            for nid, n in touched:
                arm_counts[nid][row] -= n
            for x in range(lo, hi + 1):
                row_counts[row][x] -= 1
            return False
        assignments[item] = row
        return True

    def undo_item(item: str, row: str) -> None:
        lo, hi = item_ranges[item]
        for x in range(lo, hi + 1):
            row_counts[row][x] -= 1
        pn = prod_of_item.get(item)
        if pn is not None and pn != consumer_id:
            arm_counts[pn][row] -= output_arms[pn][item]
        for cn in consumers_of.get(item, []):
            if cn == consumer_id:
                continue
            arm_counts[cn][row] -= input_arms[cn][item]
        assignments.pop(item, None)

    for item, row in fixed.items():
        if not apply_item(item, row):
            return None
    free_items = [it for it in all_items if it not in fixed]
    free_items.sort(key=lambda it: (-(item_ranges[it][1] - item_ranges[it][0]), it))

    def solve(i: int) -> bool:
        if i == len(free_items):
            return True
        item = free_items[i]
        for row in ("top", "bottom"):
            if apply_item(item, row):
                if solve(i + 1):
                    return True
                undo_item(item, row)
        return False

    if not solve(0):
        return None
    top_items = [it for it, row in assignments.items() if row == "top"]
    far_top: set[str] = set()
    produced_top = [it for it in top_items if it not in supplied_items]
    for s_item in top_items:
        if s_item not in supplied_items:
            continue
        s_lo, s_hi = item_ranges[s_item]
        for p_item in produced_top:
            p_lo, p_hi = item_ranges[p_item]
            if s_lo <= p_hi and p_lo <= s_hi and s_hi < p_hi:
                far_top.add(s_item)
                break
    # Prefer moving such a supplied item to the free bottom row with fast
    # arms instead of using a long-handed far top row, when the packing fits.
    for s_item in sorted(far_top):
        old_row = assignments[s_item]
        undo_item(s_item, old_row)
        if apply_item(s_item, "bottom"):
            far_top.discard(s_item)
        else:
            apply_item(s_item, old_row)
    info_nodes: dict[str, dict] = {}
    for nid in nodes:
        if nid == consumer_id:
            info_nodes[nid] = {"kind": "consumer", "inputs": c_ins,
                               "output": c_product}
            if is_multitype(cfg):
                try:
                    c_in_flow = sum(
                        per[nid] * input_amounts[nid].get(it, 0.0)
                        for it in c_ins)
                    info_nodes[nid]["input_inserter"] = select_inserter(
                        cfg, reg, c_in_flow, 1)
                    info_nodes[nid]["output_inserter"] = select_inserter(
                        cfg, reg, output_flows[nid].get(c_product, 0.0), 1)
                except InserterSelectionError:
                    return None
            continue
        top_spec: list[tuple[Any, ...]] = []
        bottom_spec: list[tuple[Any, ...]] = []
        multitype = is_multitype(cfg)
        for side, spec in (("top", top_spec), ("bottom", bottom_spec)):
            arms: list[tuple[str, str, int, str | None]] = []
            for item in sorted(input_arms[nid]):
                if assignments.get(item) == side:
                    dist = 2 if side == "top" and item in far_top else 1
                    if dist == 2 and rate_lh <= 0:
                        return None
                    arm_rate = rate_lh if dist == 2 else rate_fast
                    flow = per[nid] * input_amounts[nid][item]
                    n_arms = max(1, math.ceil(flow / arm_rate - 1e-9))
                    arm_type = (select_inserter(cfg, reg, flow / n_arms, dist)
                                if multitype else None)
                    arms.extend([("input", item, dist, arm_type)] * n_arms)
            for item in sorted(output_arms[nid]):
                if assignments.get(item) == side:
                    dist = 1
                    flow = output_flows[nid][item]
                    n_arms = max(1, math.ceil(flow / rate_fast - 1e-9))
                    arm_type = (select_inserter(cfg, reg, flow / n_arms, dist)
                                if multitype else None)
                    arms.extend([("output", item, dist, arm_type)] * n_arms)
            if len(arms) > W:
                return None
            direct_item = c_ins[1] if len(c_ins) == 2 else ""
            if (side == "bottom" and len(arms) == 1
                    and arms[0][0] == "output" and arms[0][1] == direct_item):
                offsets = [W - 1]
            elif side == "top" and len(arms) == 1 and arms[0][0] == "output":
                offsets = [max(0, W // 2)]
            else:
                offsets = list(range(len(arms)))
            for off, (role, item, dist, arm_type) in zip(
                    offsets, arms, strict=True):
                if multitype and arm_type is not None:
                    spec.append((off, role, item, dist, arm_type))
                else:
                    spec.append((off, role, item, dist))
        info_nodes[nid] = {"kind": "producer", "top_spec": top_spec,
                           "bottom_spec": bottom_spec}
    return info_nodes


def _line_audit_supplied_terminals(
    order: list[str],
    info_nodes: dict[str, dict],
    nodes: dict,
    W: int,
    H: int,
    supplied_items: set[str],
    consumer_lane_order: list[str],
    consumer_input_items: set[str],
    product_item: str,
    products: set[str],
) -> tuple[str | None, str | None]:
    """Return the first supplied item whose near-side terminal cannot fit."""
    x_start: dict[str, int] = {}
    cursor = 0
    for nid in order:
        x_start[nid] = cursor
        cursor += nodes[nid].machines * W
    picks: dict[str, list[tuple[str, int, int]]] = defaultdict(list)
    drops: dict[str, list[tuple[str, int, int]]] = defaultdict(list)
    arm_pos: dict[int, set[int]] = defaultdict(set)
    all_items: set[str] = set(supplied_items) | set(products)
    for nid in order:
        info = info_nodes.get(nid, {})
        if "top_spec" not in info:
            continue
        count = nodes[nid].machines
        for side, row_name, belt_y, arm_y in (
            ("top", "top", 0, 1),
            ("bottom", "bottom", 3 + H, 2 + H),
        ):
            for arm in info[f"{side}_spec"]:
                off, role, item, _dist = arm[:4]
                all_items.add(item)
                for k in range(count):
                    x = x_start[nid] + k * W + off
                    arm_pos[arm_y].add(x)
                    (picks if role == "input" else drops)[item].append(
                        (row_name, belt_y, x))
    top_y = 0
    supplied_set = set(supplied_items)

    def lane_order_for(pair: list[str], y: int) -> list[str]:
        if set(pair) <= set(consumer_lane_order):
            ordered = [it for it in consumer_lane_order if it in pair]
            if len(ordered) == len(pair):
                return ordered
        if y == top_y:
            produced = [it for it in pair if it not in supplied_set]
            supplied = [it for it in pair if it in supplied_set]
            if len(produced) == 1 and len(supplied) == 1:
                by_lane: list[str] = ["", ""]
                by_lane[produced_output_lane("top")] = produced[0]
                by_lane[supplied_terminal_lane("top")] = supplied[0]
                return by_lane
        return sorted(pair)

    intervals: dict[str, tuple[int, int, int]] = {}
    for item in sorted(all_items):
        if item == product_item or item in consumer_input_items:
            continue
        item_picks = picks.get(item, [])
        item_drops = drops.get(item, [])
        if item in supplied_set:
            if not item_picks:
                return item, "top"
            ys = {entry[1] for entry in item_picks}
            if len(ys) != 1:
                return item, "top"
            y = next(iter(ys))
            start = min(entry[2] for entry in item_picks)
            end = max(entry[2] for entry in item_picks)
        else:
            if not item_drops:
                continue
            ys = {e[1] for e in item_drops} | {e[1] for e in item_picks}
            if len(ys) != 1:
                return item, "top"
            y = next(iter(ys))
            start = min(e[2] for e in item_drops)
            end = max([e[2] for e in item_picks] + [e[2] for e in item_drops])
        if end < start:
            return item, "top"
        intervals[item] = (y, start, end)

    row_ranges: dict[int, list[tuple[int, int, str]]] = defaultdict(list)
    comp_of: dict[str, tuple[int, int, int, list[str]]] = {}
    for y in sorted({entry[0] for entry in intervals.values()}):
        row_items = [it for it, (iy, _s, _e) in intervals.items() if iy == y]
        unvisited = list(row_items)
        while unvisited:
            comp = [unvisited.pop(0)]
            changed = True
            while changed:
                changed = False
                rest: list[str] = []
                for cand in unvisited:
                    cy = intervals[cand][0]
                    if cy != y:
                        rest.append(cand)
                        continue
                    cs, ce = intervals[cand][1], intervals[cand][2]
                    if any(cs <= intervals[c][2] and intervals[c][1] <= ce for c in comp):
                        comp.append(cand)
                        changed = True
                    else:
                        rest.append(cand)
                unvisited = rest
            if len(comp) > 2:
                return comp[0], "top"
            lo = min(intervals[c][1] for c in comp)
            hi = max(intervals[c][2] for c in comp)
            ordered = lane_order_for(sorted(comp), y)
            for it in ordered:
                comp_of[it] = (y, lo, hi, ordered)
            row_ranges[y].append((lo, hi, ordered[0]))
            if len(ordered) == 2 and len({it for it in ordered}) != 2:
                return ordered[0], "top"

    for item in sorted(supplied_items):
        if item == product_item or item in consumer_input_items:
            continue
        if item not in comp_of:
            return item, "top"
        row_y, lo, hi, ordered = comp_of[item]
        row_name = "top" if row_y == top_y else "bottom"
        if len(ordered) == 2:
            lane = ordered.index(item)
            sides = [row_y + terminal_side_dy(lane)]
        else:
            sides = [row_y - 1, row_y + 1]
        item_picks = picks.get(item, [])
        if not item_picks:
            return item, row_name
        sink_x = min(entry[2] for entry in item_picks)

        def free(x: int, side_y: int) -> bool:
            return x not in arm_pos.get(side_y, set())

        found = False
        upper = min(hi, sink_x)
        if upper >= lo:
            for x in range(lo, upper + 1):
                if any(free(x, sy) for sy in sides):
                    found = True
                    break
        if not found:
            x = lo - 1
            limit = lo - 64
            while x >= limit:
                occupied_belt = any(
                    rlo <= x <= rhi
                    for rlo, rhi, seed_item in row_ranges.get(row_y, [])
                    if not (seed_item == item and rlo == lo and rhi == hi)
                )
                if occupied_belt:
                    break
                if any(free(x, sy) for sy in sides):
                    found = True
                    break
                x -= 1
        if not found:
            return item, row_name
    return None, None


def _line_split_blocked_arms(
    order: list[str],
    info_nodes: dict[str, dict],
    nodes: dict,
    W: int,
    H: int,
    failed_item: str,
    failed_row: str,
) -> dict[str, dict] | None:
    """Free a near-side terminal slot by moving a blocking input item's arms."""
    x_start: dict[str, int] = {}
    cursor = 0
    for nid in order:
        x_start[nid] = cursor
        cursor += nodes[nid].machines * W
    best: tuple[int, str] | None = None
    for nid in order:
        info = info_nodes.get(nid, {})
        if f"{failed_row}_spec" not in info:
            continue
        spec = info[f"{failed_row}_spec"]
        count = nodes[nid].machines
        for arm in spec:
            off, role, item, _dist = arm[:4]
            if role != "input" or item != failed_item:
                continue
            for k in range(count):
                x = x_start[nid] + k * W + off
                if best is None or x < best[0]:
                    best = (x, nid)
    if best is None:
        return None
    target = best[1]
    other_row = "bottom" if failed_row == "top" else "top"
    side_spec = info_nodes[target][f"{failed_row}_spec"]
    other_spec = info_nodes[target][f"{other_row}_spec"]
    counts = Counter(arm[2] for arm in side_spec
                     if arm[1] == "input" and arm[2] != failed_item)
    for cand_item, cand_count in sorted(counts.items(),
                                        key=lambda pair: (-pair[1], pair[0])):
        only_in_target = True
        for nid in order:
            if nid == target:
                continue
            info = info_nodes.get(nid, {})
            if f"{failed_row}_spec" not in info:
                continue
            if any(arm[1] == "input" and arm[2] == cand_item
                   for arm in info[f"{failed_row}_spec"]):
                only_in_target = False
                break
        if not only_in_target:
            continue
        if len(other_spec) + cand_count > W:
            continue
        if any(arm[2] == cand_item and arm[1] == "output"
               for side_key in ("top_spec", "bottom_spec")
               for arm in info_nodes[target].get(side_key, [])):
            continue
        keep_side = [arm for arm in side_spec
                     if not (arm[1] == "input" and arm[2] == cand_item)]
        moved = [arm for arm in side_spec
                 if arm[1] == "input" and arm[2] == cand_item]
        combined = list(other_spec) + list(moved)
        combined.sort(key=lambda arm: (0 if arm[1] == "input" else 1, arm[2], arm[3]))
        repacked = [(off, *arm[1:])
                    for off, arm in enumerate(combined)]
        out: dict[str, dict] = {}
        for nid, info in info_nodes.items():
            copied: dict = {}
            for key, val in info.items():
                if key in ("top_spec", "bottom_spec"):
                    copied[key] = list(val)
                elif isinstance(val, list):
                    copied[key] = list(val)
                else:
                    copied[key] = val
            out[nid] = copied
        out[target][f"{failed_row}_spec"] = keep_side
        out[target][f"{other_row}_spec"] = repacked
        return out
    return None


def _lane_line_plan(plan: Plan, reg: Registry, cfg: Config, rate: float) -> dict | None:
    """Plan a multi-stage line of single-machine producers and one consumer row."""
    if not (4 <= len(plan.nodes) <= 8) or not _lane_plan_ready(plan, rate):
        return None
    nodes = {n.node_id: n for n in plan.nodes}
    recipes = {nid: reg.recipes[n.recipe] for nid, n in nodes.items()}
    item_io = {nid: recipe_items(recipes[nid], reg) for nid in nodes}
    if any(fin or fout for _, _, fin, fout in item_io.values()):
        return None
    if any(len(item_io[nid][1]) != 1 or not item_io[nid][0] for nid in nodes):
        return None
    machines = {nid: reg.machines[n.machine] for nid, n in nodes.items()}
    dims = {(m.width, m.height) for m in machines.values()}
    if len(dims) != 1:
        return None
    W, H = next(iter(dims))
    if any(n.machines <= 0 or n.machines > cfg.place.max_block_machines for n in plan.nodes):
        return None
    # Node graph and deterministic topological level order (producers left).
    prod_of_item: dict[str, str] = {item_io[nid][1][0]: nid for nid in nodes}
    if len(prod_of_item) != len(nodes):
        return None
    out_nodes: dict[str, set[str]] = {nid: set() for nid in nodes}
    in_nodes: dict[str, set[str]] = {nid: set() for nid in nodes}
    for edge in plan.edges:
        if edge.source in nodes and edge.sink in nodes:
            out_nodes[edge.source].add(edge.sink)
            in_nodes[edge.sink].add(edge.source)
    terminals = [nid for nid in nodes if not out_nodes[nid]]
    if len(terminals) != 1:
        return None
    consumer_id = terminals[0]
    consumer = nodes[consumer_id]
    if consumer.machines < 2:
        return None
    indeg = {nid: len(in_nodes[nid]) for nid in nodes}
    ready = sorted([nid for nid in nodes if indeg[nid] == 0],
                   key=lambda nid: nodes[nid].recipe)
    topo: list[str] = []
    while ready:
        nid = ready.pop(0)
        topo.append(nid)
        for nxt in sorted(out_nodes[nid], key=lambda n: nodes[n].recipe):
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                ready.append(nxt)
                ready.sort(key=lambda nid: nodes[nid].recipe)
    if len(topo) != len(nodes):
        return None
    level: dict[str, int] = {}
    for nid in topo:
        level[nid] = 0 if not in_nodes[nid] else 1 + max(level[p] for p in in_nodes[nid])
    preferred_order = sorted(nodes, key=lambda nid: (level[nid], nodes[nid].recipe, nid))
    total_width = sum(nodes[nid].machines * W for nid in nodes)
    if total_width > 12 * W:
        return None
    # Demand propagation: terminal drains its incoming planned edge rates; every
    # intermediate node then throttles to actual downstream consumption.
    per: dict[str, float] = {}
    c_recipe = recipes[consumer_id]
    c_result = c_recipe.results[0]
    delivered = sum(e.rate for e in plan.edges
                    if e.source == consumer_id and not e.sink.startswith("backpressure:"))
    if delivered <= 0:
        return None
    c_total = min(consumer.rate, delivered / c_result.amount)
    per[consumer_id] = c_total / consumer.machines
    demand: dict[str, float] = {}
    for edge in plan.edges:
        if edge.sink == consumer_id and edge.source in nodes:
            demand[edge.item] = demand.get(edge.item, 0.0) + edge.rate
    for nid in reversed(topo):
        if nid == consumer_id:
            continue
        node = nodes[nid]
        recipe = recipes[nid]
        result = recipe.results[0]
        need = demand.get(result.name, 0.0)
        if need <= 0:
            return None
        total = min(node.rate, need / result.amount)
        if total <= 0:
            return None
        per[nid] = total / node.machines
        for ing in recipe.ingredients:
            if ing.type != "item" or ing.name in reg.fluids:
                continue
            if ing.name in prod_of_item:
                demand[ing.name] = demand.get(ing.name, 0.0) + ing.amount * total
    lh_rate = max_far_rate(cfg, reg)
    if lh_rate <= 0 and not is_multitype(cfg):
        return None
    # Arm counts per machine and per item.
    input_amounts: dict[str, dict[str, float]] = {}
    input_arms: dict[str, dict[str, int]] = {}
    output_arms: dict[str, dict[str, int]] = {}
    output_flows: dict[str, dict[str, float]] = {}
    for nid in nodes:
        recipe = recipes[nid]
        amt: dict[str, float] = {}
        for ing in recipe.ingredients:
            if ing.type == "item" and ing.name not in reg.fluids and ing.amount > 0:
                amt[ing.name] = amt.get(ing.name, 0.0) + ing.amount
        input_amounts[nid] = amt
        input_arms[nid] = {it: max(1, math.ceil(per[nid] * a / rate - 1e-9))
                           for it, a in amt.items()}
        res = recipe.results[0]
        output_arms[nid] = {res.name: max(1, math.ceil(per[nid] * res.amount / rate - 1e-9))}
        output_flows[nid] = {res.name: per[nid] * res.amount}
    sorted_ins = sorted(input_amounts[consumer_id])
    if len(sorted_ins) != 2:
        return None
    side_item = sorted_ins[-1]
    c_ins = sorted_ins
    c_in_flow = sum(a * per[consumer_id] for a in input_amounts[consumer_id].values())
    if c_in_flow > rate + 1e-9:
        return None
    if any(it not in prod_of_item for it in c_ins):
        return None
    c_product = item_io[consumer_id][1][0]
    if c_product not in plan.products:
        return None
    consumers_of: dict[str, list[str]] = {}
    for nid in nodes:
        for it in input_amounts[nid]:
            consumers_of.setdefault(it, []).append(nid)
    all_items = sorted(set(plan.supplied) | set(input_amounts[consumer_id]))
    for nid in nodes:
        all_items.extend(input_amounts[nid])
        all_items.extend(item_io[nid][1])
    all_items = sorted(set(all_items))
    fixed: dict[str, str] = {item: "bottom" for item in c_ins}
    fixed[c_product] = "top"

    for order in _line_topo_orders(nodes, in_nodes, consumer_id, preferred_order):
        info_nodes = _solve_lane_line_order(
            order, nodes, W, prod_of_item, consumers_of, all_items, fixed,
            consumer_id, input_arms, output_arms, c_ins, c_product,
            set(plan.supplied), side_item, per, input_amounts, output_flows,
            rate, lh_rate, cfg, reg)
        if info_nodes is not None:
            failed_item, failed_row = _line_audit_supplied_terminals(
                order, info_nodes, nodes, W, H, set(plan.supplied), c_ins,
                set(c_ins), c_product, set(plan.products))
            if failed_item is not None and failed_row is not None:
                transformed = _line_split_blocked_arms(
                    order, info_nodes, nodes, W, H, failed_item, failed_row)
                if transformed is not None:
                    info_nodes = transformed
            return {"nodes": info_nodes, "per": per, "order": order}
    return None

def _lane_general_plan(plan: Plan, reg: Registry, cfg: Config,
                       rate: float) -> CompactPlan:
    """Generalized compact line plan for small item-only DAGs.

    Every node becomes a horizontal block with fast single-row arms on top and
    bottom edges; items are assigned to four physical lanes (top/bottom x
    lane0/lane1) with true demand throttling from the final product backward.
    Lane choice follows ``belt_rules.produced_output_lane`` for produced items
    and ``belt_rules.supplied_terminal_lane`` for supplied items.
    """
    if len(plan.nodes) < 1:
        raise UnsupportedCompactPlanError(
            f"compact chain requires at least 1 node, got {len(plan.nodes)}")
    if not _lane_plan_ready(plan, rate):
        raise UnsupportedCompactPlanError(
            "compact lane chain requires positive inserter rate, at least one "
            "target product and backpressure surplus mode")
    nodes = {n.node_id: n for n in plan.nodes}
    recipes = {nid: reg.recipes[n.recipe] for nid, n in nodes.items()}
    item_io = {nid: recipe_items(recipes[nid], reg) for nid in nodes}
    fluid_recipes = sorted(
        nodes[nid].recipe for nid, (_i, _o, fin, fout) in item_io.items()
        if fin or fout)
    if fluid_recipes:
        raise UnsupportedCompactPlanError(
            f"compact lane chain supports item-only recipes; fluid recipe: {fluid_recipes[0]!r}")
    for nid in nodes:
        ins, outs, _fin, _fout = item_io[nid]
        if len(outs) != 1 or not ins:
            raise UnsupportedCompactPlanError(
                f"compact lane chain requires one item output and at least one "
                f"item input per node; unsupported recipe {nodes[nid].recipe!r}")
    machines = {nid: reg.machines[n.machine] for nid, n in nodes.items()}
    heights = {m.height for m in machines.values()}
    if len(heights) != 1:
        raise UnsupportedCompactPlanError(
            f"compact lane-chain blocks must share machine height, got {sorted(heights)}")
    if any(n.machines <= 0 or n.machines > cfg.place.max_block_machines
           for n in plan.nodes):
        raise UnsupportedCompactPlanError(
            f"block machine count must be within 1..{cfg.place.max_block_machines}")
    prod_of_item: dict[str, str] = {}
    for nid in nodes:
        out_item = item_io[nid][1][0]
        if out_item in prod_of_item:
            raise UnsupportedCompactPlanError(
                f"multiple nodes produce item {out_item!r}; compact chain needs unique products")
        prod_of_item[out_item] = nid
    if len(prod_of_item) != len(nodes):
        raise UnsupportedCompactPlanError(
            "compact lane chain requires exactly one distinct item output per node")
    out_nodes: dict[str, set[str]] = {nid: set() for nid in nodes}
    in_nodes: dict[str, set[str]] = {nid: set() for nid in nodes}
    for edge in plan.edges:
        if edge.source in nodes and edge.sink in nodes:
            out_nodes[edge.source].add(edge.sink)
            in_nodes[edge.sink].add(edge.source)
    terminals = sorted(nid for nid in nodes if not out_nodes[nid])
    if not terminals:
        raise UnsupportedCompactPlanError(
            "compact lane chain requires at least one terminal consumer node")
    terminal_set = set(terminals)
    terminal_items: dict[str, str] = {}
    for tid in terminals:
        out_item = item_io[tid][1][0]
        if out_item not in plan.products:
            raise UnsupportedCompactPlanError(
                f"terminal node output {out_item!r} is not a target product")
        terminal_items[tid] = out_item
    missing_products = sorted(set(plan.products) - set(terminal_items.values()))
    if missing_products:
        raise UnsupportedCompactPlanError(
            f"target product {missing_products[0]!r} is not produced by a terminal node")
    # Multi-stage plans retain the legacy strict gap rules; two-node plans
    # allow tight single-item adjacency handled by turning broken ends.
    multi_stage = any(in_nodes[nid] and out_nodes[nid] and nid not in terminal_set
                      for nid in nodes)
    relaxed_gap = not multi_stage
    # Topological ordering (level, recipe); keep the single-terminal legacy
    # consumer-last order exactly, allow multi-product terminals in level order.
    indeg = {nid: len(in_nodes[nid]) for nid in nodes}
    ready = sorted([nid for nid in nodes if indeg[nid] == 0],
                   key=lambda nid: nodes[nid].recipe)
    topo: list[str] = []
    while ready:
        nid = ready.pop(0)
        topo.append(nid)
        for nxt in sorted(out_nodes[nid], key=lambda n: nodes[n].recipe):
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                ready.append(nxt)
                ready.sort(key=lambda nid: nodes[nid].recipe)
    if len(topo) != len(nodes):
        raise UnsupportedCompactPlanError("compact lane chain requires an acyclic node graph")
    level: dict[str, int] = {}
    for nid in topo:
        level[nid] = 0 if not in_nodes[nid] else 1 + max(level[p] for p in in_nodes[nid])
    order = sorted(nodes, key=lambda nid: (level[nid], nodes[nid].recipe, nid))
    if len(terminals) == 1:
        consumer_id = terminals[0]
        if order[-1] != consumer_id:
            order = [nid for nid in order if nid != consumer_id] + [consumer_id]
    # True demand propagation from every terminal product backward.
    crafts_total: dict[str, float] = {}
    for tid in terminals:
        out_item = terminal_items[tid]
        delivered = sum(e.rate for e in plan.edges
                        if e.source == tid and not e.sink.startswith("backpressure:"))
        if delivered <= 0:
            raise UnsupportedCompactPlanError(
                f"target product {out_item!r} has no delivered demand edge")
        c_res = recipes[tid].results[0]
        c_total = min(nodes[tid].rate, delivered / c_res.amount)
        if c_total <= 0:
            raise UnsupportedCompactPlanError(
                f"target product {out_item!r} demand throttles to zero")
        crafts_total[tid] = c_total
    consumers_of_item: dict[str, list[tuple[str, float]]] = {}
    for nid in nodes:
        for ing in recipes[nid].ingredients:
            if ing.type == "item" and ing.name in prod_of_item and ing.amount > 0:
                consumers_of_item.setdefault(ing.name, []).append((nid, ing.amount))
    for nid in reversed(topo):
        if nid in terminal_set:
            continue
        out_item = item_io[nid][1][0]
        res = recipes[nid].results[0]
        need = sum(amount * crafts_total.get(cn, 0.0)
                   for cn, amount in consumers_of_item.get(out_item, []))
        if need <= 0:
            raise UnsupportedCompactPlanError(
                f"intermediate node {nodes[nid].recipe!r} has no downstream demand")
        total = min(nodes[nid].rate, need / res.amount)
        if total <= 0:
            raise UnsupportedCompactPlanError(
                f"intermediate node {nodes[nid].recipe!r} throttles to zero")
        crafts_total[nid] = total
    per = {nid: crafts_total[nid] / nodes[nid].machines for nid in nodes}
    input_arms: dict[str, dict[str, int]] = {}
    output_arms: dict[str, dict[str, int]] = {}
    input_flows: dict[str, dict[str, float]] = {}
    output_flows: dict[str, dict[str, float]] = {}
    for nid in nodes:
        recipe = recipes[nid]
        amt: dict[str, float] = {}
        for ing in recipe.ingredients:
            if ing.type == "item" and ing.name not in reg.fluids and ing.amount > 0:
                amt[ing.name] = amt.get(ing.name, 0.0) + ing.amount
        input_flows[nid] = {it: per[nid] * a for it, a in amt.items()}
        input_arms[nid] = {it: max(1, math.ceil(flow / rate - 1e-9))
                           for it, flow in input_flows[nid].items()}
        res = recipe.results[0]
        output_flows[nid] = {res.name: per[nid] * res.amount}
        output_arms[nid] = {
            item: max(1, math.ceil(flow / rate - 1e-9))
            for item, flow in output_flows[nid].items()}
    multitype = is_multitype(cfg)
    arm_types_by_node: dict[str, dict[tuple[str, str], str]] = {}
    if multitype:
        try:
            for nid in nodes:
                types: dict[tuple[str, str], str] = {}
                for item, n_arms in input_arms[nid].items():
                    types[("input", item)] = select_inserter(
                        cfg, reg, input_flows[nid][item] / max(1, n_arms), 1)
                for item, n_arms in output_arms[nid].items():
                    types[("output", item)] = select_inserter(
                        cfg, reg, output_flows[nid][item] / max(1, n_arms), 1)
                arm_types_by_node[nid] = types
        except InserterSelectionError as exc:
            raise UnsupportedCompactPlanError(str(exc)) from exc
    produced_items = sorted(prod_of_item)
    supplied_items = sorted(set(plan.supplied)
                            | {it for nid in nodes for it in input_arms[nid]
                               if it not in prod_of_item})
    all_items = sorted(set(produced_items) | set(supplied_items))
    if len(all_items) > 10:
        raise UnsupportedCompactPlanError(
            f"compact two-row packing supports at most 10 items, plan has "
            f"{len(all_items)}: {', '.join(all_items)}")
    # Each produced item picks top or bottom output lane; supplied items use
    # the outer terminal lanes, both defined in belt_rules.
    choices: dict[str, list[tuple[str, int]]] = {}
    for it in produced_items:
        choices[it] = [("top", produced_output_lane("top")),
                       ("bottom", produced_output_lane("bottom"))]
    for it in supplied_items:
        choices[it] = [("top", supplied_terminal_lane("top")),
                       ("bottom", supplied_terminal_lane("bottom"))]
    eval_order = produced_items + supplied_items

    best: tuple[tuple, dict, dict[str, tuple[str, int]]] | None = None

    H = next(iter(machines.values())).height
    template_height = 4 + H
    bottom_y = 3 + H

    failures: Counter[str] = Counter()

    def _record_failure(reason: str) -> None:
        failures[reason] += 1

    def _offset_candidates(k: int, W: int) -> list[tuple[int, ...]]:
        spread_offs = tuple(spread(k, W))
        cands = [spread_offs]
        if 0 < k < W:
            for extra in (tuple(range(k)), tuple(range(W - k, W))):
                if extra not in cands:
                    cands.append(extra)
        return cands

    def evaluate(assign: dict[str, tuple[str, int]]) -> tuple[int, int, tuple, dict] | None:
        block_x: dict[str, int] = {}
        cursor = 0
        for nid in order:
            block_x[nid] = cursor
            cursor += nodes[nid].machines * machines[nid].width
        side_arms: dict[str, dict[str, list[tuple[str, str]]]] = {}
        offset_axes: list[tuple[str, str, list[tuple[int, ...]]]] = []
        for nid in order:
            W = machines[nid].width
            sides: dict[str, list[tuple[str, str]]] = {"top": [], "bottom": []}
            for item in sorted(input_arms[nid]):
                row = assign[item][0]
                sides[row].extend([("input", item)] * input_arms[nid][item])
            out_item = item_io[nid][1][0]
            out_row = assign[out_item][0]
            sides[out_row].extend([("output", out_item)] * output_arms[nid][out_item])
            side_arms[nid] = {}
            for side in ("top", "bottom"):
                arms = sides[side]
                if len(arms) > W:
                    _record_failure(
                        f"node {nodes[nid].recipe!r} needs {len(arms)} arms on "
                        f"the {side} edge, exceeding machine width {W}")
                    return None
                arms.sort(key=lambda pair: (0 if pair[0] == "input" else 1, pair[1]))
                side_arms[nid][side] = arms
                if arms:
                    offset_axes.append((nid, side, _offset_candidates(len(arms), W)))

        best_eval: tuple[tuple, dict] | None = None
        choice_lists = [axis[2] for axis in offset_axes]
        for combo in itertools.product(*choice_lists):
            offsets: dict[tuple[str, str], tuple[int, ...]] = {}
            for (nid, side, _cands), offs in zip(offset_axes, combo, strict=True):
                offsets[nid, side] = offs
            specs: dict[str, dict[str, list[tuple[Any, ...]]]] = {}
            for nid in order:
                W = machines[nid].width
                node_spec: dict[str, list[tuple[Any, ...]]] = {}
                for side in ("top", "bottom"):
                    arms = side_arms[nid][side]
                    if not arms:
                        node_spec[side] = []
                        continue
                    offs = offsets[nid, side]
                    if multitype:
                        node_spec[side] = [
                            (off, role, item, 1,
                             arm_types_by_node[nid][(role, item)])
                            for off, (role, item) in zip(offs, arms, strict=True)]
                    else:
                        node_spec[side] = [
                            (off, role, item, 1)
                            for off, (role, item) in zip(offs, arms, strict=True)]
                specs[nid] = node_spec
            drop_xs: dict[str, list[int]] = defaultdict(list)
            pick_xs: dict[str, list[int]] = defaultdict(list)
            arm_occ: dict[int, set[int]] = defaultdict(set)
            for nid in order:
                W = machines[nid].width
                count = nodes[nid].machines
                for side in ("top", "bottom"):
                    arm_y = 1 if side == "top" else 2 + H
                    for arm in specs[nid][side]:
                        off, role, item = arm[:3]
                        for k in range(count):
                            x = block_x[nid] + k * W + off
                            arm_occ[arm_y].add(x)
                            if role == "output":
                                drop_xs[item].append(x)
                            else:
                                pick_xs[item].append(x)
            intervals: dict[str, tuple[str, int, int]] = {}
            bad = False
            bad_reason = ""
            for item in all_items:
                row = assign[item][0]
                drops = drop_xs.get(item, [])
                picks = pick_xs.get(item, [])
                if item in prod_of_item:
                    if not drops:
                        bad = True
                        bad_reason = f"produced item {item!r} has no output arm"
                        break
                    start = min(drops)
                    end = max(picks) if picks else max(drops)
                else:
                    if not picks:
                        bad = True
                        bad_reason = f"supplied item {item!r} has no input arm"
                        break
                    start, end = min(picks), max(picks)
                if end < start:
                    bad = True
                    bad_reason = f"item {item!r} has an empty arm interval"
                    break
                intervals[item] = (row, start, end)
            if bad:
                _record_failure(bad_reason or "invalid item arm interval")
                continue
            for i, a in enumerate(all_items):
                ra, sa, ea = intervals[a]
                la = assign[a][1]
                for b in all_items[i + 1:]:
                    rb, sb, eb = intervals[b]
                    if ra != rb:
                        continue
                    lb = assign[b][1]
                    overlap = sa <= eb and sb <= ea
                    if la == lb:
                        if overlap or (not relaxed_gap
                                       and not (ea <= sb - 2 or eb <= sa - 2)):
                            bad = True
                            bad_reason = (
                                f"items {a!r} and {b!r} collide on {ra} row lane {la}")
                            break
                    elif (not relaxed_gap and not overlap
                          and not (ea <= sb - 2 or eb <= sa - 2)):
                        bad = True
                        bad_reason = (
                            f"items {a!r} and {b!r} are too close on {ra} row")
                        break
                if bad:
                    break
            if bad:
                _record_failure(bad_reason or "item intervals conflict")
                continue
            components: list[tuple[str, int, int, list[str]]] = []
            row_ranges: dict[str, list[tuple[int, int, str, bool]]] = {"top": [], "bottom": []}
            for row in ("top", "bottom"):
                row_items = [it for it in all_items if intervals[it][0] == row]
                unvisited = set(row_items)
                while unvisited:
                    seed = sorted(unvisited)[0]
                    comp = [seed]
                    unvisited.remove(seed)
                    changed = True
                    while changed:
                        changed = False
                        for cand in sorted(unvisited):
                            if any(intervals[cand][1] <= intervals[c][2]
                                   and intervals[c][1] <= intervals[cand][2] for c in comp):
                                comp.append(cand)
                                unvisited.remove(cand)
                                changed = True
                    if len(comp) > 2:
                        bad = True
                        bad_reason = (
                            f"more than two items overlap on {row} row: "
                            f"{sorted(comp)}")
                        break
                    lo = min(intervals[it][1] for it in comp)
                    hi = max(intervals[it][2] for it in comp)
                    ordered = sorted(comp, key=lambda it: assign[it][1])
                    if len(ordered) == 2 and assign[ordered[0]][1] == assign[ordered[1]][1]:
                        bad = True
                        bad_reason = (
                            f"items {ordered[0]!r} and {ordered[1]!r} need the "
                            f"same lane on {row} row")
                        break
                    components.append((row, lo, hi, ordered))
                    row_ranges[row].append((lo, hi, ordered[0], len(ordered) > 1))
                if bad:
                    break
            if bad:
                _record_failure(bad_reason or "row packing conflict")
                continue
            if relaxed_gap:
                for row in ("top", "bottom"):
                    row_comps = sorted(
                        (c for c in components if c[0] == row),
                        key=lambda c: c[1])
                    for left_comp, right_comp in zip(row_comps, row_comps[1:],
                                                     strict=False):
                        if (right_comp[1] == left_comp[2] + 1
                                and len(left_comp[3]) > 1):
                            bad = True
                            bad_reason = (
                                "shared-lane component cannot end into an "
                                "adjacent different item belt")
                            break
                    if bad:
                        break
            if bad:
                _record_failure(bad_reason or "component adjacency conflict")
                continue
            tiles = sum(hi - lo + 1 for _row, lo, hi, _ord in components)
            min_x = 0
            # Check that every supplied item has an accessible near-side terminal.
            comp_of: dict[str, tuple[str, int, int, list[str]]] = {}
            for comp_item in components:
                comp_row, comp_lo, comp_hi, comp_ordered = comp_item
                for it in comp_ordered:
                    comp_of[it] = comp_item
            for item in sorted(supplied_items):
                if item not in comp_of:
                    bad = True
                    bad_reason = f"supplied item {item!r} has no row component"
                    break
                comp_row, comp_lo, comp_hi, comp_ordered = comp_of[item]
                row_y = 0 if comp_row == "top" else bottom_y
                lane = assign[item][1]
                preferred_side = row_y + terminal_side_dy(lane)
                upstream_start_x = upstream_tile((comp_lo, row_y), DIR_E)[0]
                if len(comp_ordered) == 2:
                    terminal_sides = [preferred_side]
                else:
                    other_side = row_y - terminal_side_dy(lane)
                    terminal_sides = [preferred_side, other_side]
                sinks_x = pick_xs.get(item, [])
                if not sinks_x:
                    bad = True
                    bad_reason = f"supplied item {item!r} has no sink arm"
                    break
                sink_x = min(sinks_x)
                found_x: int | None = None
                found_on_start = False
                other_ranges = [
                    (rlo, rhi, rshared)
                    for rlo, rhi, seed_item, rshared in row_ranges[comp_row]
                    if not (seed_item == item and rlo == comp_lo and rhi == comp_hi)
                ]

                def left_ok(
                    new_left: int,
                    ranges: list[tuple[int, int, bool]] = other_ranges,
                ) -> bool:
                    for rlo, rhi, rshared in ranges:
                        if rlo <= new_left <= rhi:
                            return False
                        if rhi < new_left and new_left - rhi < 2:
                            if (relaxed_gap and new_left - rhi == 1
                                    and not rshared):
                                continue
                            return False
                    return True

                upper = min(comp_hi, sink_x)
                if upper >= comp_lo:
                    for x in range(comp_lo, upper + 1):
                        if x == comp_lo and not left_ok(upstream_start_x):
                            continue
                        if any(x not in arm_occ.get(sy, set())
                               for sy in terminal_sides):
                            found_x = x
                            found_on_start = x == comp_lo
                            break
                if found_x is None:
                    x = comp_lo - 1
                    limit = comp_lo - 64
                    while x >= limit:
                        up_x = upstream_tile((x, row_y), DIR_E)[0]
                        if any(rlo <= x <= rhi or rlo <= up_x <= rhi
                               for rlo, rhi, _rshared in other_ranges):
                            break
                        if not left_ok(up_x):
                            break
                        if any(x not in arm_occ.get(sy, set())
                               for sy in terminal_sides):
                            found_x = x
                            break
                        x -= 1
                if found_x is None:
                    bad = True
                    bad_reason = (
                        f"no terminal/upstream belt slot for supplied item "
                        f"{item!r} on {comp_row} row")
                    break
                if found_x < comp_lo:
                    tiles += comp_lo - found_x + 1
                    min_x = min(min_x, upstream_tile((found_x, row_y), DIR_E)[0])
                elif found_on_start:
                    tiles += 1
                    min_x = min(min_x, upstream_start_x)
            if bad:
                _record_failure(bad_reason or "terminal placement conflict")
                continue
            bbox_penalty = max(0, -min_x) * template_height
            combo_key = tuple(
                cands.index(off) for (_nid, _side, cands), off in zip(offset_axes, combo, strict=True)
            )
            out_key = (bbox_penalty, tiles, combo_key)
            if best_eval is None or out_key < best_eval[0]:
                best_eval = (out_key, specs)
        if best_eval is None:
            _record_failure("no feasible arm-offset assignment")
            return None
        key, specs = best_eval
        return key[0], key[1], key[2], specs

    def search(idx: int, assign: dict[str, tuple[str, int]]) -> None:
        nonlocal best
        if idx == len(eval_order):
            result = evaluate(assign)
            if result is None:
                return
            bbox_penalty, tiles, combo_key, specs = result
            key = (bbox_penalty, tiles, tuple(assign[it] for it in all_items), combo_key)
            if best is None or key < best[0]:
                best = (key, specs, dict(assign))
            return
        item = eval_order[idx]
        for choice in choices[item]:
            assign[item] = choice
            search(idx + 1, assign)
        assign.pop(item, None)

    search(0, {})
    if best is None:
        details = "; ".join(
            f"{reason} ({count} candidate layouts rejected)"
            for reason, count in sorted(
                failures.items(), key=lambda item: (-item[1], item[0]))[:3]
        )
        if not details:
            details = "no layout satisfied arm, lane, terminal and upstream constraints"
        raise UnsupportedCompactPlanError(
            f"no feasible compact two-row packing for {len(nodes)}-node plan: {details}")
    _key, specs, _assign = best
    info_nodes: dict[str, dict] = {}
    for nid in nodes:
        info_nodes[nid] = {"top_spec": specs[nid]["top"],
                           "bottom_spec": specs[nid]["bottom"]}
    return CompactPlan(kind="general", per=per, nodes=info_nodes, order=order)


def _grid_preferred_offsets(k: int, W: int) -> tuple[int, ...]:
    """Deterministic compact arm offsets for grid blocks (outputs before inputs)."""
    if k <= 0:
        return ()
    if k >= W:
        return tuple(range(W))
    if k == 1:
        return (W - 1,)
    return tuple(spread(k, W))


def _lane_grid_plan(plan: Plan, reg: Registry, cfg: Config,
                    rate: float) -> CompactPlan:
    """Wrap a larger small DAG into stacked machine rows.

    Each machine row uses the shared horizontal service bands adjacent to it;
    a band may have one or two physical belt rows (fast / long-handed arms) and
    every physical row carries two item lanes.  The solver searches row
    partitions, band widths, produced/supplied lane assignments and per-side
    arm assignments deterministically, choosing the smallest bounding area and
    then the fewest long-handed arms.  Pure-fluid recipes become compact fluid
    annex blocks connected by the shared fluid router.
    """
    if len(plan.nodes) < 2:
        raise UnsupportedCompactPlanError(
            "grid compact layout requires at least 2 recipe nodes")
    if not _lane_plan_ready(plan, rate):
        raise UnsupportedCompactPlanError(
            "grid compact layout requires positive inserter rate, at least one "
            "target product and backpressure surplus mode")
    all_nodes = {n.node_id: n for n in plan.nodes}
    all_recipes = {nid: reg.recipes[n.recipe] for nid, n in all_nodes.items()}
    all_io = {nid: recipe_items(all_recipes[nid], reg) for nid in all_nodes}
    nodes = {nid: n for nid, n in all_nodes.items() if all_io[nid][1]}
    aux_nodes = {nid: n for nid, n in all_nodes.items() if not all_io[nid][1]}
    for nid in aux_nodes:
        ins, outs, _fin, fout = all_io[nid]
        if ins or outs:
            raise UnsupportedCompactPlanError(
                f"grid compact layout needs item output nodes; unsupported recipe "
                f"{all_recipes[nid].name!r}")
        if not fout:
            raise UnsupportedCompactPlanError(
                f"grid compact layout cannot place node {all_recipes[nid].name!r}")
        if aux_nodes[nid].machines != 1:
            raise UnsupportedCompactPlanError(
                "compact fluid annex supports single-machine recipes")
    if not nodes:
        raise UnsupportedCompactPlanError(
            "grid compact layout requires at least one item-producing node")
    recipes = {nid: all_recipes[nid] for nid in nodes}
    item_io = {nid: all_io[nid] for nid in nodes}
    machines = {nid: reg.machines[n.machine] for nid, n in nodes.items()}
    all_machines = {nid: reg.machines[n.machine] for nid, n in all_nodes.items()}
    for nid in nodes:
        ins, outs, _fin, _fout = item_io[nid]
        if len(outs) != 1 or not ins:
            raise UnsupportedCompactPlanError(
                f"grid compact layout requires one item output and at least one "
                f"item input per node; unsupported recipe {nodes[nid].recipe!r}")
    H_by_node = {nid: machines[nid].height for nid in nodes}
    H_default = next(iter(machines.values())).height
    height_values = sorted(set(H_by_node.values()))
    mixed_height = len(height_values) > 1
    early_items: set[str] = {
        it for it in plan.supplied if it not in reg.fluids}
    for nid in all_nodes:
        _ins, _outs, _fin, _fout = all_io[nid]
        early_items.update(_outs)
        early_items.update(it for it in _ins if it not in reg.fluids)
    large_block_mode = len(early_items) > 16
    max_block_machines = 96 if large_block_mode else cfg.place.max_block_machines
    for node in all_nodes.values():
        if node.machines <= 0 or node.machines > max_block_machines:
            raise UnsupportedCompactPlanError(
                f"block machine count must be within 1..{max_block_machines}")
    grid_fluid_slots: dict[str, list[tuple[str, str, str]]] = {}
    aux_fluid_slots: dict[str, list[tuple[str, str, str]]] = {}
    for nid in all_nodes:
        slots = fluid_port_slots(all_recipes[nid], reg, all_machines[nid])
        if any(side not in ("N", "S") for side, _role, _fluid in slots):
            raise UnsupportedCompactPlanError(
                f"compact grid requires north/south fluid boxes for "
                f"{all_recipes[nid].name!r}")
        if nid in nodes:
            grid_fluid_slots[nid] = slots
        else:
            aux_fluid_slots[nid] = slots
    prod_of_item: dict[str, str] = {}
    for nid in nodes:
        out_item = item_io[nid][1][0]
        if out_item in prod_of_item:
            raise UnsupportedCompactPlanError(
                f"multiple nodes produce item {out_item!r}; compact grid needs unique products")
        prod_of_item[out_item] = nid
    prod_of_out: dict[str, str] = dict(prod_of_item)
    for nid in aux_nodes:
        fluid_out = all_io[nid][3]
        for fluid in fluid_out:
            if fluid in prod_of_out:
                raise UnsupportedCompactPlanError(
                    f"multiple nodes produce {fluid!r}; compact grid needs unique products")
            prod_of_out[fluid] = nid
    out_nodes_all: dict[str, set[str]] = {nid: set() for nid in all_nodes}
    in_nodes_all: dict[str, set[str]] = {nid: set() for nid in all_nodes}
    for edge in plan.edges:
        if edge.source in all_nodes and edge.sink in all_nodes:
            out_nodes_all[edge.source].add(edge.sink)
            in_nodes_all[edge.sink].add(edge.source)
    out_nodes: dict[str, set[str]] = {nid: set() for nid in nodes}
    in_nodes: dict[str, set[str]] = {nid: set() for nid in nodes}
    for edge in plan.edges:
        if edge.source in nodes and edge.sink in nodes:
            out_nodes[edge.source].add(edge.sink)
            in_nodes[edge.sink].add(edge.source)
    # A target product may also feed downstream nodes (for example an
    # intermediate inserter that is requested as a final product too).  Every
    # product item is therefore produced by some node, but only nodes without
    # outgoing item edges are pure sinks.
    terminal_items: dict[str, str] = {}
    product_nodes: dict[str, str] = {}
    for nid in nodes:
        out_item = item_io[nid][1][0]
        if out_item in plan.products:
            terminal_items[nid] = out_item
            product_nodes[out_item] = nid
    if not terminal_items:
        raise UnsupportedCompactPlanError(
            "grid compact layout requires at least one product node")
    missing = sorted(set(plan.products) - set(terminal_items.values()))
    if missing:
        raise UnsupportedCompactPlanError(
            f"target product {missing[0]!r} is not produced by a terminal node")
    indeg = {nid: len(in_nodes_all[nid]) for nid in all_nodes}
    ready = sorted([nid for nid in all_nodes if indeg[nid] == 0],
                   key=lambda nid: all_nodes[nid].recipe)
    topo: list[str] = []
    while ready:
        nid = ready.pop(0)
        topo.append(nid)
        for nxt in sorted(out_nodes_all[nid], key=lambda n: all_nodes[n].recipe):
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                ready.append(nxt)
                ready.sort(key=lambda nid: all_nodes[nid].recipe)
    if len(topo) != len(all_nodes):
        raise UnsupportedCompactPlanError("grid compact layout requires an acyclic node graph")
    level: dict[str, int] = {}
    for nid in topo:
        level[nid] = 0 if not in_nodes_all[nid] else 1 + max(
            level[p] for p in in_nodes_all[nid])
    base_order = sorted(nodes, key=lambda nid: (level[nid], nodes[nid].recipe, nid))
    output_name: dict[str, str] = {}
    for nid in all_nodes:
        _ins, outs, _fin, fout = all_io[nid]
        if outs:
            output_name[nid] = outs[0]
        elif fout:
            output_name[nid] = fout[0]
        else:
            raise UnsupportedCompactPlanError(
                f"compact grid recipe {all_recipes[nid].name!r} has no output")
    crafts_total: dict[str, float] = {}
    product_demand: dict[str, float] = {}
    for nid, item in terminal_items.items():
        delivered = sum(e.rate for e in plan.edges
                        if e.source == nid and e.sink == f"product:{item}")
        if delivered <= 0:
            raise UnsupportedCompactPlanError(
                f"target product {item!r} has no delivered demand edge")
        product_demand[item] = delivered
    consumers_of_out: dict[str, list[tuple[str, float]]] = {}
    for nid in all_nodes:
        for ing in all_recipes[nid].ingredients:
            if ing.name in prod_of_out and ing.amount > 0:
                consumers_of_out.setdefault(ing.name, []).append((nid, ing.amount))
    for nid in reversed(topo):
        out_name = output_name[nid]
        res_amt = next((float(r.amount) for r in all_recipes[nid].results
                        if r.name == out_name), 1.0)
        need = product_demand.get(out_name, 0.0) + sum(
            amount * crafts_total.get(cn, 0.0)
            for cn, amount in consumers_of_out.get(out_name, []))
        if need <= 0:
            raise UnsupportedCompactPlanError(
                f"node {all_nodes[nid].recipe!r} has no downstream demand")
        total = min(all_nodes[nid].rate, need / res_amt)
        if total <= 0:
            raise UnsupportedCompactPlanError(
                f"node {all_nodes[nid].recipe!r} throttles to zero")
        crafts_total[nid] = total
    per = {nid: crafts_total[nid] / all_nodes[nid].machines for nid in all_nodes}
    consumers_of_item = consumers_of_out
    multitype = is_multitype(cfg)
    if multitype:
        try:
            validate_inserter_config(cfg, reg)
        except InserterSelectionError as exc:
            raise UnsupportedCompactPlanError(str(exc)) from exc
        lh_rate = max_far_rate(cfg, reg)
        if lh_rate <= 0:
            raise UnsupportedCompactPlanError(
                "grid compact layout requires a permitted reach-2 "
                "(long-handed) inserter for far service bands")
    else:
        lh_rate = inserter_rate(reg, LONG_HANDED_INSERTER,
                                cfg.tiers.inserter_capacity_bonus,
                                cfg.tiers.bulk_inserter_capacity_bonus)
        if lh_rate <= 0:
            raise UnsupportedCompactPlanError(
                "grid compact layout requires a positive long-handed inserter rate")
    input_flow: dict[str, dict[str, float]] = {}
    output_flow: dict[str, dict[str, float]] = {}
    input_arms: dict[str, dict[str, int]] = {}
    output_arms: dict[str, dict[str, int]] = {}
    for nid in nodes:
        recipe = recipes[nid]
        amt: dict[str, float] = {}
        for ing in recipe.ingredients:
            if ing.type == "item" and ing.name not in reg.fluids and ing.amount > 0:
                amt[ing.name] = amt.get(ing.name, 0.0) + ing.amount
        input_flow[nid] = {it: per[nid] * a for it, a in amt.items()}
        input_arms[nid] = {it: max(1, math.ceil(flow / rate - 1e-9))
                           for it, flow in input_flow[nid].items()}
        res = recipe.results[0]
        output_flow[nid] = {res.name: per[nid] * res.amount}
        output_arms[nid] = {item: max(1, math.ceil(flow / rate - 1e-9))
                            for item, flow in output_flow[nid].items()}

    def arm_count(flow: float, dist: int) -> int:
        """Per-machine arms needed when an item rides a near/far belt row."""
        op_rate = lh_rate if dist == 2 else rate
        return max(1, math.ceil(flow / op_rate - 1e-9))

    def single_switch_offsets(count: int) -> tuple[int, ...]:
        """Per-machine offsets for a one-arm W3 side with a 3-cell gap.

        Arms normally sit every 3 columns, leaving only two free cells between
        neighbours.  Shifting one arm left by two columns near the right third
        opens a four-column run that fits the three-tile detour + centre tile.
        """
        offs = [2] * count
        k = (2 * count) // 3
        if 0 < k < count:
            offs[k] = 0
        return tuple(offs)

    def pattern_entry_offsets(count: int) -> tuple[tuple[int, ...], tuple[int, ...]]:
        """Per-machine offsets for a two-arm W3 side leaving a switch gap.

        Each machine leaves one free column; every pair of machines keeps
        adjacent free cells usable for pole placement, while a shifted pair
        near the right third creates the lane-switch detour slot.  One
        secondary arm is omitted at the gap so three consecutive top cells
        are free for the three-tile detour and the centre tile.
        """
        free = [2 if m % 2 == 0 else 0 for m in range(count)]
        b = 2 * (count // 3)
        omit = -1
        if 2 <= b <= count - 2 and b % 2 == 0:
            free[b - 1] = 2
            free[b] = 0
            omit = b - 1
        e0 = tuple(0 if f == 2 else 1 for f in free)
        e1_list = [1 if f == 2 else 2 for f in free]
        if 0 <= omit < count:
            e1_list[omit] = -1
        return e0, tuple(e1_list)

    belt_name = cfg.tiers.belt_max or "transport-belt"
    belt_cap = (
        reg.belts[belt_name].items_per_s
        if belt_name in reg.belts else 60.0)
    lane_cap = belt_cap * 0.5
    real_produced_items = sorted(prod_of_item)
    real_supplied_items = sorted(
        {it for it in plan.supplied if it not in reg.fluids}
        | {it for nid in nodes for it in input_arms[nid]
           if it not in prod_of_item})

    def _switch_plan_ok(
            pn: str, item: str, shares: list[float],
            tokens: list[str], switch_token: str, total_rate: float,
    ) -> bool:
        """Check arm-row geometry and lane capacity for a lane-switch line.

        Output arms on the near row drop onto lane1.  A three-tile detour above
        the belt (E, E, S) side-loads into the main row from the north onto
        lane0, with a straight centre tile filling the main row between the
        north turn and the side-load receiver; downstream arms keep dropping
        lane1.  Both lane flows must fit lane_cap and every arm group must
        have enough inserter capacity.
        """
        if grid_fluid_slots.get(pn):
            return False
        flow_pm = output_flow[pn].get(item, 0.0)
        if flow_pm <= 0:
            return False
        mw = machines[pn].width
        count = nodes[pn].machines
        if mw < 3:
            return False
        # only output arms are modelled on the switch edge (inputs sit on
        # the opposite side for the grid producer layout)
        order = sorted(range(len(tokens)), key=lambda i: tokens[i])
        entries: list[tuple[str, int]] = []
        for i in order:
            frac = shares[i] / total_rate
            a = arm_count(flow_pm * frac, 1)
            for _ in range(a):
                entries.append((tokens[i], len(entries)))
        n_arms = len(entries)
        if n_arms <= 0 or n_arms >= mw:
            return False
        if mw == 3 and n_arms == 2:
            off_tuples = list(pattern_entry_offsets(count))
        elif mw == 3 and n_arms == 1:
            off_tuples = [single_switch_offsets(count)]
        else:
            base = _grid_preferred_offsets(n_arms, mw)
            if any(o is None for o in base):
                return False
            off_tuples = [tuple(o for _ in range(count)) for o in base]
        arm_cols: set[int] = set()
        switch_drops: list[int] = []
        for j, (tok, _idx) in enumerate(entries):
            offs = off_tuples[j]
            for k in range(count):
                off_k = offs[k]
                if off_k < 0:
                    continue
                col = k * mw + off_k
                arm_cols.add(col)
                if tok == switch_token:
                    switch_drops.append(col)
        if not switch_drops:
            return False
        sw_flow = sum(
            total_rate * shares[i] / total_rate
            for i, tok in enumerate(tokens) if tok == switch_token)
        arm_rate = rate
        for x in range(0, count * mw - 2):
            if x in arm_cols or x + 1 in arm_cols or x + 2 in arm_cols:
                continue
            up = sum(1 for c in switch_drops if c < x)
            down = sum(1 for c in switch_drops if c > x + 2)
            if up <= 0 or down <= 0:
                continue
            upcap = min(lane_cap, up * arm_rate)
            downcap = min(lane_cap, down * arm_rate)
            if sw_flow <= upcap + downcap + 1e-9:
                return True
        return False

    streams_by_real: dict[str, list[str]] = {}
    stream_real: dict[str, str] = {}
    stream_fraction: dict[str, float] = {}
    lane_switch_items: set[str] = set()
    for _it in real_produced_items:
        total_rate = sum(
            output_flow[nid][_it] * nodes[nid].machines
            for nid in nodes if _it in output_flow[nid])
        _pn = prod_of_item[_it]
        _chosen = False
        if total_rate > lane_cap + 1e-9:
            if total_rate <= belt_cap + 1e-9:
                # single-stream lane switch on the near output row
                _toks = [_it]
                _shares = [total_rate]
                if _switch_plan_ok(_pn, _it, _shares, _toks, _it, total_rate):
                    fracs = [1.0]
                    toks = _toks
                    lane_switch_items.add(_it)
                    _chosen = True
            else:
                # one switched stream plus single-lane remainder streams
                # (fill remainder lanes up to lane_cap so the switched stream
                # stays below the full-belt arm-count rounding boundary)
                leftover = max(0.0, total_rate - belt_cap)
                n_rest = (max(1, math.ceil(leftover / lane_cap - 1e-9))
                          if leftover > 1e-9 else 0)
                if n_rest <= 1:
                    rest_total = n_rest * lane_cap
                    sw_share = total_rate - rest_total
                    shares = [sw_share]
                    if n_rest == 1:
                        shares.append(rest_total)
                    toks = [
                        f"{_it}#{_si}~{shares[_si]:.9f}"
                        for _si in range(len(shares))]
                    if 0 < sw_share <= belt_cap + 1e-9 and _switch_plan_ok(
                            _pn, _it, shares, toks, toks[0], total_rate):
                        fracs = [sh / total_rate for sh in shares]
                        lane_switch_items.add(toks[0])
                        _chosen = True
        elif total_rate <= lane_cap + 1e-9:
            toks = [_it]
            fracs = [1.0]
            _chosen = True
        if not _chosen:
            _k = max(1, math.ceil(total_rate / lane_cap - 1e-9))
            _base = total_rate / _k
            shares = [_base] * (_k - 1) + [total_rate - _base * (_k - 1)]
            fracs = [sh / total_rate for sh in shares]
            toks = [
                f"{_it}#{_si}~{shares[_si]:.9f}" for _si in range(_k)]
        streams_by_real[_it] = toks
        for _tok, _frac in zip(toks, fracs, strict=True):
            stream_real[_tok] = _it
            stream_fraction[_tok] = _frac
    for _it in real_supplied_items:
        streams_by_real[_it] = [_it]
        stream_real[_it] = _it
        stream_fraction[_it] = 1.0
    produced_items = sorted(
        tok for _it in real_produced_items for tok in streams_by_real[_it])
    produced_item_set = set(produced_items)
    prod_of_stream = {
        tok: prod_of_item[stream_real[tok]] for tok in produced_items}
    supplied_items = sorted(real_supplied_items)
    supplied_item_set = set(supplied_items)
    all_items = sorted(set(produced_items) | set(supplied_items))
    input_stream_flow: dict[str, dict[str, float]] = {}
    output_stream_flow: dict[str, dict[str, float]] = {}
    for nid in nodes:
        isf: dict[str, float] = {}
        for _real, _flow in input_flow[nid].items():
            _toks = streams_by_real.get(_real, [_real])
            for _tok in _toks:
                isf[_tok] = _flow * stream_fraction[_tok]
        osf: dict[str, float] = {}
        for _real, _flow in output_flow[nid].items():
            _toks = streams_by_real.get(_real, [_real])
            for _tok in _toks:
                osf[_tok] = _flow * stream_fraction[_tok]
        input_stream_flow[nid] = isf
        output_stream_flow[nid] = osf
    split_produced = {
        _it: streams_by_real[_it] for _it in real_produced_items
        if len(streams_by_real[_it]) > 1}

    def port_split_count(nid: str, role: str, token: str) -> int:
        if token in produced_item_set:
            return 1
        real = stream_real.get(token, token)
        if role == "input" and real in supplied_item_set:
            total = input_flow[nid].get(real, 0.0) * nodes[nid].machines
            if total > lane_cap + 1e-9:
                return max(1, math.ceil(total / lane_cap - 1e-9))
        return 1

    def arm_count_for(nid: str, role: str, token: str, dist: int) -> int:
        if token in produced_item_set:
            flow = (output_stream_flow[nid] if role == "output"
                    else input_stream_flow[nid])[token]
            return arm_count(flow, dist)
        real = stream_real.get(token, token)
        splits = port_split_count(nid, role, token)
        if splits > 1:
            return arm_count(input_flow[nid][real], dist)
        flowmap = (output_stream_flow[nid] if role == "output"
                   else input_stream_flow[nid])
        return arm_count(flowmap.get(token, 0.0), dist)

    need_parallel = (bool(split_produced) or bool(lane_switch_items)
                     or any(
        port_split_count(nid, "input", tok) > 1
        for nid in nodes for tok in input_stream_flow[nid]))

    if len(all_items) > 32:
        raise UnsupportedCompactPlanError(
            f"compact grid supports at most 32 items, plan has {len(all_items)}: "
            f"{', '.join(all_items)}")
    large_grid_mode = len(all_items) > 16
    W_by_node = {nid: machines[nid].width for nid in nodes}
    fluid_side_counts = {
        nid: {
            "top": sum(1 for side, _r, _f in grid_fluid_slots.get(nid, [])
                       if side == "N"),
            "bottom": sum(1 for side, _r, _f in grid_fluid_slots.get(nid, [])
                          if side == "S"),
        }
        for nid in nodes
    }
    side_caps = {
        nid: {
            "top": W_by_node[nid] - fluid_side_counts[nid]["top"],
            "bottom": W_by_node[nid] - fluid_side_counts[nid]["bottom"],
        }
        for nid in nodes
    }
    total_arms = {nid: sum(input_arms[nid].values()) + sum(output_arms[nid].values())
                  for nid in nodes}
    side_capable: set[str] = set()
    side_input_needed: set[str] = set()
    for nid in nodes:
        h_n = H_by_node[nid]
        max_edge = max(side_caps[nid]["top"], side_caps[nid]["bottom"])
        ns_total = side_caps[nid]["top"] + side_caps[nid]["bottom"]
        max_item = max(
            list(input_arms[nid].values()) + list(output_arms[nid].values()),
            default=0)
        needs_side = (max_item > max_edge or total_arms[nid] > ns_total)
        if needs_side and nodes[nid].machines == 1:
            if (total_arms[nid] > ns_total + 2 * h_n
                    or max_item > max_edge + h_n):
                raise UnsupportedCompactPlanError(
                    f"node {nodes[nid].recipe!r} needs {total_arms[nid]} arms "
                    f"per machine, exceeding four-edge capacity "
                    f"{ns_total + 2 * h_n}")
            side_capable.add(nid)
            max_in = max(input_arms[nid].values(), default=0)
            in_total = sum(input_arms[nid].values())
            if max_in > max_edge or in_total > ns_total:
                side_input_needed.add(nid)
        else:
            if max_item > max_edge:
                raise UnsupportedCompactPlanError(
                    f"node {nodes[nid].recipe!r} needs more arms than machine width "
                    f"{max_edge} on one edge")
            if total_arms[nid] > ns_total:
                raise UnsupportedCompactPlanError(
                    f"node {nodes[nid].recipe!r} needs {total_arms[nid]} arms per "
                    f"machine, exceeding two edges capacity {ns_total}")
    side_pads = {
        nid: (2, 2 if nid in side_input_needed else 0)
        for nid in side_capable}
    arm_side_caps = {
        nid: {
            side: side_caps[nid][side]
            + (2 * H_by_node[nid] if nid in side_capable else 0)
            for side in ("top", "bottom")}
        for nid in nodes}

    def grid_fluid_ports(
        nid: str, used_offsets: dict[str, list[int]],
    ) -> list[tuple[str, str, str, int]] | None:
        """Assign free arm-row offsets to machine fluid boxes (N/S sides)."""
        slots = grid_fluid_slots.get(nid, [])
        if not slots:
            return []
        Wn = W_by_node[nid]
        result: list[tuple[str, str, str, int]] = []
        for side, role, fluid in slots:
            key = "top" if side == "N" else "bottom"
            free = [off for off in range(Wn) if off not in set(used_offsets[key])]
            if not free:
                return None
            free.sort(key=lambda off: (abs(off - Wn // 2), off))
            off = free[0]
            used_offsets[key].append(off)
            result.append((side, role, fluid, off))
        return result
    item_node_sets: dict[str, set[str]] = {it: set() for it in all_items}
    for nid in nodes:
        for real in input_arms[nid]:
            for it in streams_by_real.get(real, [real]):
                item_node_sets[it].add(nid)
        for real in output_arms[nid]:
            for it in streams_by_real.get(real, [real]):
                item_node_sets[it].add(nid)
    item_producers = {
        it: (prod_of_stream.get(it) if it in produced_item_set else None)
        for it in all_items}
    node_ids = list(nodes)
    left_pad_by_node = {nid: side_pads.get(nid, (0, 0))[0] for nid in node_ids}
    right_pad_by_node = {nid: side_pads.get(nid, (0, 0))[1] for nid in node_ids}
    width_by_node = {
        nid: nodes[nid].machines * W_by_node[nid]
        + left_pad_by_node[nid] + right_pad_by_node[nid]
        for nid in node_ids}
    terminal_only_items = {
        it for it in produced_items
        if not consumers_of_item.get(stream_real.get(it, it))}
    direct_chest_items = {
        it for it in terminal_only_items
        if (len(all_items) <= 16 and len(terminal_only_items) > 2
            and nodes[prod_of_stream[it]].machines == 1)}

    def _split_side_arms(
        nid: str, top_in: list[tuple[str, str, int]],
        bot_in: list[tuple[str, str, int]],
    ) -> tuple[
        list[tuple[str, str, int]], list[tuple[str, str, int]],
        dict[str, list[tuple[int, str, str, int]]]] | None:
        """Move overflow arms of a single-machine block to E/W side columns."""
        if nid not in side_capable:
            return list(top_in), list(bot_in), {}
        h_node = H_by_node[nid]
        cap_t = side_caps[nid]["top"]
        cap_b = side_caps[nid]["bottom"]
        top = sorted(top_in, key=lambda a: (
            0 if a[0] == "input" else 1, a[1], a[2]))
        bot = sorted(bot_in, key=lambda a: (
            0 if a[0] == "input" else 1, a[1], a[2]))
        moved: list[tuple[str, str, int]] = []

        def assign_groups(
            arms: list[tuple[str, str, int]],
        ) -> dict[str, tuple[tuple[str, str], int]] | None:
            cnt: dict[tuple[str, str], int] = {}
            for role, item, _dist in arms:
                cnt[(role, item)] = cnt.get((role, item), 0) + 1
            if any(v > h_node for v in cnt.values()):
                return None
            info = list(cnt.items())
            if len(info) > 2:
                return None
            outs = [g for g in info if g[0][0] == "output"]
            ins = [g for g in info if g[0][0] == "input"]
            if outs and ins:
                if len(outs) != 1 or len(ins) != 1:
                    return None
                return {"W": outs[0], "E": ins[0]}
            if outs:
                out = {"W": outs[0]}
                if len(outs) > 1:
                    out["E"] = outs[1]
                return out
            out = {}
            if ins:
                out["E"] = ins[0]
                if len(ins) > 1:
                    out["W"] = ins[1]
            return out

        guard = 0
        while (len(top) > cap_t or len(bot) > cap_b) and guard < 64:
            guard += 1
            src = top if len(top) > cap_t else bot
            cand = sorted(
                enumerate(src),
                key=lambda pair: (
                    0 if (pair[1][0] == "output"
                          and pair[1][1] in terminal_only_items) else 1,
                    0 if pair[1][2] == 2 else 1,
                    0 if pair[1][0] == "input" else 1,
                    pair[1][1], pair[0]),
            )
            applied = False
            for _idx, arm in cand:
                role, item, _dist = arm
                if role == "output" and item in terminal_only_items:
                    all_arms = [
                        a for a in top + bot
                        if a[0] == role and a[1] == item]
                    if not all_arms:
                        continue
                    trial = moved + all_arms
                    if assign_groups(trial) is None:
                        continue
                    for a in all_arms:
                        if a in top:
                            top.remove(a)
                        elif a in bot:
                            bot.remove(a)
                    moved = trial
                    applied = True
                    break
                trial = moved + [arm]
                if assign_groups(trial) is None:
                    continue
                try:
                    src.remove(arm)
                except ValueError:
                    continue
                moved = trial
                applied = True
                break
            if not applied:
                return None
        if len(top) > cap_t or len(bot) > cap_b:
            return None
        assigned = assign_groups(moved)
        if assigned is None:
            return None
        specs: dict[str, list[tuple[int, str, str, int]]] = {
            "W": [], "E": []}
        for side_name, ((role, item), count_arms) in assigned.items():
            for off in spread(count_arms, h_node):
                specs[side_name].append((int(off), role, item, 1))
        return top, bot, specs
    def grid_side_offsets(nid: str, side: str, k: int) -> tuple[int, ...]:
        """Item-arm offsets on one machine side, reserving fluid columns."""
        Wn = W_by_node[nid]
        fcount = fluid_side_counts[nid]["top" if side == "top" else "bottom"]
        if not fcount or not large_grid_mode:
            return _grid_preferred_offsets(k, Wn)
        if k <= 0:
            return ()
        excluded = set(range(max(0, Wn - fcount), Wn))
        avail = [off for off in range(Wn) if off not in excluded]
        if k >= len(avail):
            return tuple(avail[:k])
        if len(avail) == 1:
            return (avail[0],)
        return tuple(avail[i] for i in spread(k, len(avail)))

    def side_arm_offsets(nid: str, side: str, arms: list[tuple[str, str, int]]
                         ) -> list[int | tuple[int, ...]]:
        """Per-arm offsets: int (same for every machine) or a tuple per machine."""
        Wn = W_by_node[nid]
        count = nodes[nid].machines
        if Wn == 3:
            sw_out = [a for a in arms
                      if a[0] == "output" and a[1] in lane_switch_items]
            if len(arms) == 2 and sw_out:
                return list(pattern_entry_offsets(count))
            if len(arms) == 1 and sw_out:
                return [single_switch_offsets(count)]
        return list(grid_side_offsets(nid, side, len(arms)))

    forced_bottom = {
        nid: total_arms[nid] > side_caps[nid]["bottom"] for nid in node_ids
    }
    item_total_rate: dict[str, float] = {it: 0.0 for it in all_items}
    for nid in nodes:
        m_count = nodes[nid].machines
        for real, flow in input_flow[nid].items():
            toks = streams_by_real.get(real, [real])
            for it in toks:
                item_total_rate[it] = max(
                    item_total_rate.get(it, 0.0),
                    flow * m_count * stream_fraction[it])
        for real, flow in output_flow[nid].items():
            toks = streams_by_real.get(real, [real])
            for it in toks:
                item_total_rate[it] = max(
                    item_total_rate.get(it, 0.0),
                    flow * m_count * stream_fraction[it])
    fluid_sides_by_node: dict[str, set[str]] = {
        nid: {("top" if side == "N" else "bottom") for side, _r, _f in slots}
        for nid, slots in grid_fluid_slots.items()
    }
    aux_info: dict[str, dict] = {}
    for nid in aux_nodes:
        W_aux = all_machines[nid].width
        used_offsets: dict[str, list[int]] = {"top": [], "bottom": []}
        slots = aux_fluid_slots.get(nid, [])
        ports: list[tuple[str, str, str, int]] = []
        for side, role, fluid in slots:
            key = "top" if side == "N" else "bottom"
            free = [off for off in range(W_aux) if off not in set(used_offsets[key])]
            free.sort(key=lambda off: (abs(off - W_aux // 2), off))
            if not free:
                raise UnsupportedCompactPlanError(
                    f"fluid annex {all_nodes[nid].recipe!r} has no free pipe offset")
            off = free[0]
            used_offsets[key].append(off)
            ports.append((side, role, fluid, off))
        aux_info[nid] = {
            "kind": "fluid_aux",
            "fluid_ports": ports,
            "row": -1,
            "y": 0,
        }

    def layout_bands(
        rows: int, extra: tuple[int, ...],
        row_heights: tuple[int, ...] | None = None,
    ) -> tuple[list[int], list[list[int]]]:
        heights = tuple(row_heights or (H_default,) * rows)
        row_off: list[int] = []
        band_rows: list[list[int]] = []
        if rows == 1:
            h = heights[0]
            y = -2
            # Single-row grids expose both far/near service bands above
            # (y-1, y) and below (y+3+h, y+4+h) the machine line.
            return [y], [[y - 1, y, y + 3 + h, y + 4 + h]]
        cur = -2
        for r in range(rows):
            row_off.append(cur)
            h = heights[r]
            style = extra[r]
            near = cur + h + 3
            if r < rows - 1:
                if style == 2:
                    # Shared near row plus a far-only row for the lower row.
                    band_rows.append([near - 1, near])
                    cur = near
                elif style == 3:
                    # Shared near row plus a far-only row for the upper row.
                    band_rows.append([near, near + 1])
                    cur = near
                elif style == 1:
                    band_rows.append([near, near + 1])
                    cur = near + 1
                else:
                    band_rows.append([near])
                    cur = near
            else:
                if style in (1, 3):
                    band_rows.append([near, near + 1])
                else:
                    band_rows.append([near])
        return row_off, band_rows

    def topo_row_orders(row_of: dict[str, int], rows: int) -> list[list[list[str]]]:
        by_row: list[list[str]] = [[] for _ in range(rows)]
        for nid in base_order:
            by_row[row_of[nid]].append(nid)
        return [by_row]

    def evaluate_grid(
        row_of: dict[str, int],
        rows: int,
        row_orders: list[list[str]],
        row_off: list[int],
        band_rows: list[list[int]],
        assign: dict[str, tuple[int, int]],
        row_x: dict[int, int] | None = None,
        row_pad: int = 0,
        block_x_override: dict[str, int] | None = None,
        wrapped_item: str | None = None,
    ) -> tuple[tuple, CompactPlan] | None:
        block_x: dict[str, int] = (
            dict(block_x_override) if block_x_override is not None else {})
        block_y: dict[str, int] = {nid: row_off[row_of[nid]] for nid in nodes}
        row_widths: list[int] = []
        if block_x_override is None:
            for r in range(rows):
                cx = row_x.get(r, 0) if row_x is not None else 0
                start_cx = cx
                for nid in row_orders[r]:
                    block_x[nid] = cx
                    cx += width_by_node[nid] + row_pad
                row_widths.append(cx - start_cx)
        max_row_width = max(
            (block_x[nid] + width_by_node[nid] for nid in nodes), default=0)

        def item_edge(
            nid: str, band_y: int, item: str | None = None,
        ) -> tuple[str, int] | None:
            r = row_of[nid]
            yr = block_y[nid]
            h_node = H_by_node[nid]
            if item in direct_chest_items:
                if band_y == yr:
                    return "top", 1
                if band_y == yr + 3 + h_node:
                    return "bottom", 1
                return None
            if item is not None and item == wrapped_item:
                _wb = yr + 4 + h_node
                if nid == prod_of_stream.get(item):
                    if band_y == _wb:
                        return "bottom", 1
                    return None
                if band_y == _wb:
                    return "bottom", 2
                return None
            if band_y in band_rows[r]:
                dist = band_y - (yr + 2 + h_node)
                if dist in (1, 2):
                    return "bottom", dist
            top_bands = (band_rows[r - 1] if r > 0
                         else (band_rows[0] if rows == 1 else []))
            if band_y in top_bands:
                dist = (yr + 1) - band_y
                if dist in (1, 2):
                    return "top", dist
            return None

        specs: dict[str, dict[str, list[tuple[Any, ...]]]] = {}
        fluid_specs: dict[str, list[tuple[str, str, str, int]]] = {}
        side_specs_info: dict[str, dict[str, list[tuple[Any, ...]]]] = {}
        side_product_items: set[str] = set()
        side_input_coords: list[tuple[str, int]] = []
        long_hands = 0
        product_long_hands = 0
        arms_global: dict[int, set[int]] = defaultdict(set)
        drop_xs: dict[str, list[int]] = defaultdict(list)
        pick_xs: dict[str, list[int]] = defaultdict(list)
        direct_terms: list[tuple[str, int, int]] = []
        for nid in nodes:
            Wn = W_by_node[nid]
            count = nodes[nid].machines
            by_side: dict[str, list[tuple[str, str, int]]] = {"top": [], "bottom": []}
            arm_types: dict[tuple[str, str, int], str] = {}
            for item in sorted(input_stream_flow[nid]):
                band_y = assign[item][0]
                edge_info = item_edge(nid, band_y, item)
                if edge_info is None:
                    return None
                side, dist = edge_info
                n_arms = arm_count_for(nid, "input", item, dist)
                if multitype:
                    try:
                        arm_types[("input", item, dist)] = select_inserter(
                            cfg, reg, input_stream_flow[nid][item] / max(1, n_arms),
                            dist)
                    except InserterSelectionError:
                        return None
                by_side[side].extend([("input", item, dist)] * n_arms)
            out_real = item_io[nid][1][0]
            for out_item in streams_by_real.get(out_real, [out_real]):
                band_y = assign[out_item][0]
                edge_info = item_edge(nid, band_y, out_item)
                if edge_info is None:
                    return None
                side, dist = edge_info
                if out_item in direct_chest_items and dist != 1:
                    return None
                out_arms = 1 if out_item in direct_chest_items else arm_count_for(
                    nid, "output", out_item, dist)
                if multitype:
                    try:
                        arm_types[("output", out_item, dist)] = select_inserter(
                            cfg, reg,
                            output_stream_flow[nid].get(out_item, 0.0)
                            / max(1, out_arms), dist)
                    except InserterSelectionError:
                        return None
                by_side[side].extend([("output", out_item, dist)] * out_arms)
            split = _split_side_arms(
                nid, by_side["top"], by_side["bottom"])
            if split is None:
                return None
            kept_top, kept_bottom, side_specs = split
            by_side = {"top": kept_top, "bottom": kept_bottom}
            if multitype and side_specs:
                side_counts: Counter[tuple[str, str]] = Counter()
                for role, item, _dist in kept_top + kept_bottom:
                    side_counts[(role, item)] += 1
                for side_list in side_specs.values():
                    for arm in side_list:
                        side_counts[(arm[1], arm[2])] += 1
                typed_sides: dict[str, list[tuple[Any, ...]]] = {}
                for side_name, side_list in side_specs.items():
                    typed_list: list[tuple[Any, ...]] = []
                    for arm in side_list:
                        off_v, role_v, item_v, dist_v = arm[:4]
                        flow_v = (input_stream_flow[nid].get(item_v, 0.0)
                                  if role_v == "input"
                                  else output_stream_flow[nid].get(item_v, 0.0))
                        try:
                            type_v = select_inserter(
                                cfg, reg,
                                flow_v / max(1, side_counts[(role_v, item_v)]), 1)
                        except InserterSelectionError:
                            return None
                        typed_list.append((off_v, role_v, item_v, dist_v, type_v))
                    typed_sides[side_name] = typed_list
                side_specs = typed_sides
            if nid in side_capable:
                side_specs_info[nid] = side_specs
            lpad = left_pad_by_node[nid]
            node_spec: dict[str, list[tuple[Any, ...]]] = {}
            used_offsets: dict[str, list[int]] = {"top": [], "bottom": []}
            for side in ("top", "bottom"):
                arms = by_side[side]
                if len(arms) > side_caps[nid][side]:
                    return None
                arms.sort(key=lambda arm: (
                    0 if arm[0] == ("input" if large_grid_mode else "output")
                    else 1, arm[1], arm[2]))
                offs = side_arm_offsets(nid, side, arms)
                if multitype:
                    node_spec[side] = [
                        (off, role, item, dist,
                         arm_types[(role, item, dist)])
                        for off, (role, item, dist) in zip(offs, arms, strict=True)]
                else:
                    node_spec[side] = [
                        (off, role, item, dist)
                        for off, (role, item, dist) in zip(offs, arms, strict=True)]
                for off in offs:
                    if isinstance(off, tuple):
                        used_offsets[side].extend(v for v in off if v >= 0)
                    elif int(off) >= 0:
                        used_offsets[side].append(int(off))
                arm_y = block_y[nid] + (
                    1 if side == "top" else 2 + H_by_node[nid])
                for arm in node_spec[side]:
                    off, role, item, dist = arm[:4]
                    if dist == 2:
                        long_hands += count
                        if (role == "output"
                                and stream_real.get(item, item) in plan.products):
                            product_long_hands += count
                    for k in range(count):
                        off_k = off[k] if isinstance(off, tuple) else off
                        if off_k < 0:
                            continue
                        x = block_x[nid] + lpad + k * Wn + off_k
                        arms_global[arm_y].add(x)
                        if role == "output" and item in direct_chest_items:
                            ty = block_y[nid] + (
                                0 if side == "top" else 3 + H_by_node[nid])
                            direct_terms.append((item, x, ty))
                        else:
                            (drop_xs if role == "output" else pick_xs)[item].append(x)
            for side_name, side_list in side_specs.items():
                if not side_list:
                    continue
                arm_x = block_x[nid] + (
                    lpad - 1 if side_name == "W"
                    else lpad + count * Wn)
                col_x = block_x[nid] + (
                    0 if side_name == "W"
                    else lpad + count * Wn + 1)
                for arm in side_list:
                    y_off, role, item, _dist = arm[:4]
                    arms_global[block_y[nid] + 2 + y_off].add(arm_x)
                    if role == "input":
                        pick_xs[item].append(col_x)
                        side_input_coords.append((item, col_x))
                    elif item in terminal_only_items:
                        side_product_items.add(item)
                    else:
                        return None
            fports = grid_fluid_ports(nid, used_offsets)
            if fports is None:
                return None
            fluid_specs[nid] = fports
            specs[nid] = node_spec
        wrapped_connectors: list[tuple[str, int, int, int]] = []
        if wrapped_item is not None:
            pn = prod_of_stream.get(wrapped_item)
            if pn is None or pn not in specs:
                return None
            dest_row = assign[wrapped_item][0]
            yr0 = block_y[pn]
            h_pn = H_by_node[pn]
            if dest_row != yr0 + 4 + h_pn:
                return None
            for side in ("top", "bottom"):
                for arm in specs[pn][side]:
                    off, role, item, dist = arm[:4]
                    if role != "output" or item != wrapped_item:
                        continue
                    if side != "bottom" or dist != 1:
                        return None
                    for k in range(nodes[pn].machines):
                        off_k = off[k] if isinstance(off, tuple) else off
                        if off_k < 0:
                            continue
                        x = (block_x[pn] + left_pad_by_node[pn]
                             + k * W_by_node[pn] + off_k)
                        y_in = block_y[pn] + 3 + h_pn
                        y_out = dest_row
                        wrapped_connectors.append((wrapped_item, x, y_in, y_out))
        for _real_item, toks in split_produced.items():
            if len({assign[tok][0] for tok in toks}) != len(toks):
                return None
        for item, col_x in side_input_coords:
            others = drop_xs.get(item, []) + pick_xs.get(item, [])
            removed = False
            other_max = None
            for x in others:
                if not removed and x == col_x:
                    removed = True
                    continue
                other_max = x if other_max is None else max(other_max, x)
            if other_max is not None and col_x <= other_max:
                return None
        intervals: dict[str, tuple[int, int, int]] = {}
        belt_items = [it for it in all_items if it not in direct_chest_items]
        for item in belt_items:
            if item in side_product_items:
                continue
            band_y, _lane = assign[item]
            drops = drop_xs.get(item, [])
            picks = pick_xs.get(item, [])
            if item in produced_item_set:
                if not drops:
                    return None
                start = min(drops)
                if picks and min(picks) < start:
                    return None
                end = max(picks + drops)
            else:
                if not picks:
                    return None
                start, end = min(picks), max(picks)
            if end < start:
                return None
            intervals[item] = (band_y, start, end)
        for i, a in enumerate(belt_items):
            if a not in intervals:
                continue
            ra, sa, ea = intervals[a]
            la = assign[a][1]
            for b in belt_items[i + 1:]:
                if b not in intervals:
                    continue
                rb, sb, eb = intervals[b]
                if ra != rb:
                    continue
                lb = assign[b][1]
                if la == lb and sa <= eb and sb <= ea:
                    return None
        for row_y in sorted({v[0] for v in intervals.values()}):
            for lane_id in (0, 1):
                lane_ints = sorted(
                    (start, end) for item, (band_y, start, end)
                    in intervals.items()
                    if band_y == row_y and assign[item][1] == lane_id)
                for (_s1, e1), (s2, _e2) in zip(
                        lane_ints, lane_ints[1:], strict=False):
                    if s2 <= e1 + 1:
                        return None
        components: list[tuple[int, int, int, list[str]]] = []
        row_ranges: dict[int, list[tuple[int, int, str, bool]]] = defaultdict(list)
        for row_y in sorted({v[0] for v in intervals.values()}):
            row_items = [it for it in belt_items
                         if it in intervals and intervals[it][0] == row_y]
            unvisited = set(row_items)
            while unvisited:
                seed = sorted(unvisited)[0]
                comp = [seed]
                unvisited.remove(seed)
                changed = True
                while changed:
                    changed = False
                    for cand in sorted(unvisited):
                        if any(intervals[cand][1] <= intervals[c][2]
                               and intervals[c][1] <= intervals[cand][2] for c in comp):
                            comp.append(cand)
                            unvisited.remove(cand)
                            changed = True
                lo = min(intervals[it][1] for it in comp)
                hi = max(intervals[it][2] for it in comp)
                ordered = sorted(comp, key=lambda it: assign[it][1])
                components.append((row_y, lo, hi, ordered))
                row_ranges[row_y].append((lo, hi, ordered[0], len(ordered) > 1))
        # A terminal-only output may not share its lane with another item in
        # the same continuous belt component: different product outputs must
        # live on distinct lanes/rows or separate short plain-belt segments.
        for _row_y, _lo, _hi, _ordered in components:
            _lane_members: dict[int, set[str]] = {0: set(), 1: set()}
            _lane_items: dict[int, set[str]] = {0: set(), 1: set()}
            for _it in _ordered:
                _ln = assign[_it][1]
                _lane_items[_ln].add(_it)
                _lane_members[_ln].add(stream_real.get(_it, _it))
            for _ln in (0, 1):
                if (len(_lane_members[_ln]) > 1
                        and any(_it in terminal_only_items
                                for _it in _lane_items[_ln])):
                    return None
                # Small multi-product plans keep a lane exclusive to its
                # produced item as well, so dense optional rows never chain
                # different outputs through gaps on one lane.
                if (len(all_items) <= 16 and len(terminal_only_items) > 1
                        and len(_lane_members[_ln]) > 1
                        and any(_it in produced_item_set
                                for _it in _lane_items[_ln])):
                    return None
        for row_y in row_ranges:
            comps = sorted((c for c in components if c[0] == row_y), key=lambda c: c[1])
            for left_c, right_c in zip(comps, comps[1:], strict=False):
                # Different items on the same physical row need an empty gap
                # between their belt segments; adjacent belt tiles would merge.
                if right_c[1] <= left_c[2] + 1:
                    return None
        # Fluid stubs must have at least one free adjacent tile (other than the
        # machine side) so the fluid router can reach them through the grid.
        _blocked: set[tuple[int, int]] = set()
        for _arm_y, _xs in arms_global.items():
            for _x in _xs:
                _blocked.add((_x, _arm_y))
        for _row_y, _lo, _hi, _ord in components:
            _arm_xs = arms_global.get(_row_y)
            if _arm_xs and any(_lo <= _x <= _hi for _x in _arm_xs):
                return None
            for _x in range(_lo, _hi + 1):
                _blocked.add((_x, _row_y))
        for _nid in nodes:
            _bx0 = block_x[_nid] + left_pad_by_node[_nid]
            _by0 = block_y[_nid]
            _mw = nodes[_nid].machines * W_by_node[_nid]
            for _x in range(_bx0, _bx0 + _mw):
                for _yy in range(_by0 + 2, _by0 + 2 + H_by_node[_nid]):
                    _blocked.add((_x, _yy))
        for _nid in nodes:
            for _side, _role, _fluid, _off in fluid_specs.get(_nid, []):
                _by0 = block_y[_nid]
                _py = _by0 + (1 if _side == "N" else 2 + H_by_node[_nid])
                _outward = (0, -1) if _side == "N" else (0, 1)
                for _k in range(nodes[_nid].machines):
                    _px = (block_x[_nid] + left_pad_by_node[_nid]
                           + _k * W_by_node[_nid] + _off)
                    _free = False
                    for _dx, _dy in ((_outward), (1, 0), (-1, 0)):
                        _nx, _ny = _px + _dx, _py + _dy
                        if (_nx, _ny) in _blocked:
                            continue
                        if any(block_x[_o] + left_pad_by_node[_o] <= _nx
                               < block_x[_o] + left_pad_by_node[_o]
                               + nodes[_o].machines * W_by_node[_o]
                               and block_y[_o] + 2 <= _ny < block_y[_o] + 2 + H_by_node[_o]
                               for _o in nodes):
                            continue
                        _free = True
                        break
                    if not _free:
                        return None
        tiles = sum(hi - lo + 1 for _row, lo, hi, _ord in components)
        min_x = 0
        comp_of: dict[str, tuple[int, int, int, list[str]]] = {}
        for c in components:
            for it in c[3]:
                comp_of[it] = c
        terminal_tiles: set[tuple[int, int]] = set()
        extra_belt_tiles: dict[int, set[int]] = defaultdict(set)
        extra_tile_shared: dict[int, list[tuple[int, int, bool]]] = defaultdict(list)
        if wrapped_connectors:
            for _witem, _wx, _wy_in, _wy_out in wrapped_connectors:
                if _wy_out != _wy_in + 1:
                    return None
                _pt = (_wx, _wy_in)
                if _pt in _blocked or _pt in terminal_tiles:
                    return None
                terminal_tiles.add(_pt)
                _blocked.add(_pt)
        for _ditem, _dx, _dy in direct_terms:
            _dt = (_dx, _dy)
            if _dt in _blocked or _dt in terminal_tiles:
                return None
            terminal_tiles.add(_dt)
        for item in sorted(supplied_items):
            if item not in comp_of:
                return None
            comp_row, comp_lo, comp_hi, comp_ordered = comp_of[item]
            lane = assign[item][1]
            side_y = comp_row + terminal_side_dy(lane)
            picks = pick_xs.get(item, [])
            if not picks:
                return None
            sink_x = min(picks)
            self_shared = len(comp_ordered) > 1
            other_ranges = [
                (rlo, rhi, rshared)
                for rlo, rhi, seed_item, rshared in row_ranges[comp_row]
                if not (seed_item == item and rlo == comp_lo and rhi == comp_hi)
            ]
            for ex, ey, eshared in extra_tile_shared.get(comp_row, []):
                other_ranges.append((ex, ey, eshared))

            def left_ok(new_left: int,
                        ranges: list[tuple[int, int, bool]] = other_ranges) -> bool:
                for rlo, rhi, rshared in ranges:
                    if rlo <= new_left <= rhi:
                        return False
                    if rhi < new_left and new_left - rhi < 2:
                        if new_left - rhi == 1 and not rshared:
                            continue
                        return False
                return True

            def side_free(x: int, sy: int) -> bool:
                tile = (x, sy)
                if tile in terminal_tiles:
                    return False
                if x in arms_global.get(sy, set()):
                    return False
                for rlo, rhi, _si, _sh in row_ranges.get(sy, []):
                    if rlo <= x <= rhi:
                        return False
                if x in extra_belt_tiles.get(sy, set()):
                    return False
                return True

            def lane_slot_ok(
                x: int, _item: str = item, _row: int = comp_row,
                _lane: int = lane, _sink: int = sink_x,
                _lo: int = comp_lo,
            ) -> bool:
                """Dense lane checks: target/corridor/upstream must not mix."""
                for other, (oy, os_, oe_) in intervals.items():
                    if other == _item or oy != _row:
                        continue
                    if assign[other][1] != _lane:
                        continue
                    if os_ <= _sink and x <= oe_:
                        return False
                    if os_ <= x - 1 <= oe_:
                        return False
                if x - 1 < _lo and (x - 1, _row) in _blocked:
                    return False
                return True

            found_x: int | None = None
            found_on_start = False
            upstream_start = upstream_tile((comp_lo, comp_row), DIR_E)[0]
            upper = min(comp_hi, sink_x)
            if upper >= comp_lo:
                for x in range(comp_lo, upper + 1):
                    if x == comp_lo and not left_ok(upstream_start):
                        continue
                    if side_free(x, side_y) and lane_slot_ok(x):
                        found_x = x
                        found_on_start = x == comp_lo
                        break
            if found_x is None:
                x = comp_lo - 1
                limit = comp_lo - 64
                while x >= limit:
                    up_x = upstream_tile((x, comp_row), DIR_E)[0]
                    if any(rlo <= x <= rhi or rlo <= up_x <= rhi
                           for rlo, rhi, _rs in other_ranges):
                        break
                    if not left_ok(up_x):
                        break
                    if side_free(x, side_y) and lane_slot_ok(x):
                        found_x = x
                        break
                    x -= 1
            if found_x is None:
                return None
            terminal_tiles.add((found_x, side_y))
            if found_x < comp_lo:
                tiles += comp_lo - found_x + 1
                up_x = upstream_tile((found_x, comp_row), DIR_E)[0]
                min_x = min(min_x, up_x)
                for ax in range(up_x, comp_lo):
                    extra_belt_tiles[comp_row].add(ax)
                    extra_tile_shared[comp_row].append(
                        (ax, ax if row_x is not None else comp_row, self_shared))
            elif found_on_start:
                tiles += 1
                up_x = upstream_start
                min_x = min(min_x, up_x)
                extra_belt_tiles[comp_row].add(up_x)
                extra_tile_shared[comp_row].append(
                    (up_x, up_x if row_x is not None else comp_row, self_shared))
        for item in sorted(terminal_only_items):
            if (item in direct_chest_items or not need_parallel
                    or item in side_product_items or item not in assign):
                continue
            _row_prod = assign[item][0]
            _drops = drop_xs.get(item, [])
            if not _drops:
                continue
            _lo_p, _hi_p = min(_drops), max(_drops)
            _slot = False
            for _px in range(_lo_p, _hi_p + 1):
                for _dx, _dy in ((1, 0), (-1, 0), (0, -1), (0, 1)):
                    _nx, _ny = _px + _dx, _row_prod + _dy
                    if ((_nx, _ny) not in _blocked
                            and (_nx, _ny) not in terminal_tiles):
                        _slot = True
                        break
                if _slot:
                    break
            if not _slot:
                return None
        if direct_chest_items:
            # A dense direct-chest grid must still leave at least one free
            # tile within pole supply range of every machine and inserter.
            _allowed_poles = [
                pname for pname in (cfg.tiers.pole_types or [])
                if pname in reg.poles]
            if not _allowed_poles and cfg.tiers.pole_max in reg.poles:
                _allowed_poles = [cfg.tiers.pole_max]
            _pole_r = (int(math.floor(reg.poles[max(
                _allowed_poles, key=lambda pname: (
                    reg.poles[pname].supply_area,
                    reg.poles[pname].wire_reach, pname))].supply_area))
                if _allowed_poles else 2)
            _occ_power = set(_blocked) | set(terminal_tiles)
            for _row_y, _xs in extra_belt_tiles.items():
                for _x in _xs:
                    _occ_power.add((_x, _row_y))
            _power_rects: list[tuple[int, int, int, int]] = []
            for _nid in nodes:
                _bx0 = block_x[_nid] + left_pad_by_node[_nid]
                _by0 = block_y[_nid]
                for _k in range(nodes[_nid].machines):
                    _power_rects.append(
                        (_bx0 + _k * W_by_node[_nid], _by0 + 2,
                         W_by_node[_nid], H_by_node[_nid]))
            for _ay, _axs in arms_global.items():
                for _ax in _axs:
                    _power_rects.append((_ax, _ay, 1, 1))
            for _ex, _ey, _ew, _eh in _power_rects:
                _free_cover = False
                for _py in range(_ey - _pole_r, _ey + _eh + _pole_r):
                    for _px in range(_ex - _pole_r, _ex + _ew + _pole_r):
                        if (_px, _py) not in _occ_power:
                            _free_cover = True
                            break
                    if _free_cover:
                        break
                if not _free_cover:
                    return None
        # Actual entity bbox estimate (terminals are virtual and ignored).
        ys: list[int] = []
        for nid in nodes:
            yr = block_y[nid]
            h_n = H_by_node[nid]
            ys.extend([yr + 2, yr + 2 + h_n])
            if specs[nid]["top"]:
                ys.extend([yr + 1, yr + 2])
            if specs[nid]["bottom"]:
                ys.extend([yr + 2 + h_n, yr + 3 + h_n])
        for item in all_items:
            row_y = assign[item][0]
            ys.extend([row_y, row_y + 1])
        for _witem, _wx, _wy_in, _wy_out in wrapped_connectors:
            ys.extend([_wy_in, _wy_out])
        min_y = min(ys) if ys else 0
        max_y = max(ys) if ys else 0
        min_block_x = min((block_x[nid] for nid in nodes), default=0)
        width_bbox = max_row_width - min(min_x, min_block_x)
        height_bbox = max_y - min_y
        area_est = width_bbox * height_bbox
        info_nodes: dict[str, dict] = {}
        for nid in nodes:
            _direct_here = sorted(
                it for it in direct_chest_items
                if it in output_stream_flow[nid])
            info_nodes[nid] = {
                "top_spec": specs[nid]["top"],
                "bottom_spec": specs[nid]["bottom"],
                "row": row_of[nid],
                "y": block_y[nid],
                "fluid_ports": fluid_specs[nid],
            }
            if _direct_here:
                info_nodes[nid]["direct_items"] = _direct_here
            if wrapped_item is not None and any(
                    arm[2] == wrapped_item
                    for side in ("top", "bottom")
                    for arm in specs[nid][side]):
                info_nodes[nid]["wrapped_items"] = [wrapped_item]
            node_splits = {
                tok: splits for tok in input_stream_flow[nid]
                if (splits := port_split_count(nid, "input", tok))
                and splits > 1}
            if node_splits:
                info_nodes[nid]["port_splits"] = node_splits
            if nid in side_capable:
                info_nodes[nid]["west_spec"] = side_specs_info.get(
                    nid, {}).get("W", [])
                info_nodes[nid]["east_spec"] = side_specs_info.get(
                    nid, {}).get("E", [])
                info_nodes[nid]["side_pads"] = list(side_pads.get(nid, (0, 0)))
            if row_x is not None or rows == 1:
                info_nodes[nid]["x"] = block_x[nid]
        item_lanes = {it: assign[it][1] for it in all_items}
        key: tuple[object, ...]
        if direct_chest_items:
            key = (area_est, height_bbox, product_long_hands, long_hands,
                   width_bbox, tiles,
                   tuple((nid, row_of[nid]) for nid in sorted(nodes)),
                   tuple((it, assign[it]) for it in all_items),
                   tuple((nid, tuple(specs[nid]["top"]), tuple(specs[nid]["bottom"]))
                         for nid in sorted(nodes)))
        else:
            key = (area_est, long_hands, width_bbox, height_bbox, tiles,
                   tuple((nid, row_of[nid]) for nid in sorted(nodes)),
                   tuple((it, assign[it]) for it in all_items),
                   tuple((nid, tuple(specs[nid]["top"]), tuple(specs[nid]["bottom"]))
                         for nid in sorted(nodes)))
        return key, CompactPlan(
            kind="grid", per=per, nodes=info_nodes,
            order=[nid for r in range(rows) for nid in row_orders[r]],
            item_lanes=item_lanes)
    if len(all_items) > 16:
        # Larger DAGs use a deterministic row/band/lane search.  Row
        # partitions satisfy the per-item two-row bandwidth rule; horizontal
        # row offsets and per-row block padding keep every item flowing east
        # without belt-segment collisions.
        node_items: dict[str, list[str]] = {nid: [] for nid in nodes}
        for item in all_items:
            for nid in item_node_sets[item]:
                node_items[nid].append(item)
        total_width = sum(width_by_node.values())
        row_assignment_order = sorted(
            node_ids, key=lambda nid: (-len(node_items[nid]), nid))
        width_gcd = 0
        for w in width_by_node.values():
            width_gcd = math.gcd(width_gcd, w)
        width_gcd = max(1, width_gcd)

        # Items whose far-side arm demand alone exceeds every machine
        # edge must ride a near (distance-1) belt row at every node that
        # touches them.  Two such nodes can only share one physical belt
        # row when they sit on the same machine row, so merge them into
        # same-row groups before enumerating row partitions.
        row_group_of: dict[str, int] = {}
        row_groups: list[set[str]] = []
        max_side_cap = {
            nid: max(side_caps[nid]["top"], side_caps[nid]["bottom"])
            for nid in node_ids}
        for item in all_items:
            near_nodes: list[str] = []
            for nid in sorted(item_node_sets[item]):
                if item in produced_item_set:
                    if nid == prod_of_stream.get(item):
                        flow = output_stream_flow[nid].get(item, 0.0)
                    else:
                        flow = input_stream_flow[nid].get(item, 0.0)
                else:
                    flow = input_stream_flow[nid].get(item, 0.0)
                if flow <= 0:
                    continue
                if arm_count(flow, 2) > max_side_cap[nid]:
                    near_nodes.append(nid)
            if len(near_nodes) < 2:
                continue
            gids = {row_group_of[n] for n in near_nodes if n in row_group_of}
            if not gids:
                gid = len(row_groups)
                row_groups.append(set(near_nodes))
            else:
                gid = min(gids)
                row_groups[gid].update(near_nodes)
                for other in sorted(gids - {gid}):
                    row_groups[gid].update(row_groups[other])
                    for n in row_groups[other]:
                        row_group_of[n] = gid
                    row_groups[other] = set()
            for n in near_nodes:
                row_group_of[n] = gid
        def enumerate_row_candidates(
            active_rows: int, cap: int, limit: int,
        ) -> list[tuple[int, int, tuple[int, ...]]]:
            rows = active_rows + 1
            widths = [0] * rows
            row_h_assign = [0] * rows
            row_assign: dict[str, int] = {}
            item_range: dict[str, tuple[int, int]] = {}
            heap: list[tuple[int, int, tuple[int, ...]]] = []

            def at_leaf() -> None:
                if any(w == 0 for w in widths[1:]):
                    return
                max_w = max(widths[1:])
                sumsq = sum(w * w for w in widths[1:])
                rt = tuple(row_assign[nid] for nid in node_ids)
                entry = (-max_w, -sumsq, rt)
                if len(heap) < limit:
                    heapq.heappush(heap, entry)
                elif entry > heap[0]:
                    heapq.heapreplace(heap, entry)

            def rec(idx: int) -> None:
                if idx == len(row_assignment_order):
                    at_leaf()
                    return
                nid = row_assignment_order[idx]
                w = width_by_node[nid]
                gid = row_group_of.get(nid)
                group_row: int | None = None
                if gid is not None:
                    for member in row_groups[gid]:
                        if member in row_assign:
                            group_row = row_assign[member]
                            break
                h_n = H_by_node[nid]
                for r in range(1, rows):
                    if group_row is not None and r != group_row:
                        continue
                    if row_h_assign[r] not in (0, h_n):
                        continue
                    if widths[r] + w > cap:
                        continue
                    touched: list[tuple[str, tuple[int, int]]] = []
                    ok = True
                    for it in node_items[nid]:
                        old = item_range.get(it)
                        lo = r if old is None else min(old[0], r)
                        hi = r if old is None else max(old[1], r)
                        if hi - lo > 1:
                            ok = False
                            break
                        touched.append((it, (lo, hi)))
                    if not ok:
                        continue
                    old_ranges = {it: item_range.get(it) for it, _ in touched}
                    old_h = row_h_assign[r]
                    for it, rng in touched:
                        item_range[it] = rng
                    row_assign[nid] = r
                    row_h_assign[r] = h_n
                    widths[r] += w
                    rec(idx + 1)
                    widths[r] -= w
                    row_h_assign[r] = old_h
                    row_assign.pop(nid, None)
                    for it, old in old_ranges.items():
                        if old is None:
                            item_range.pop(it, None)
                        else:
                            item_range[it] = old

            rec(0)
            return sorted((-e[0], -e[1], e[2]) for e in heap)

        def candidate_row_partitions() -> list[tuple[int, tuple[int, ...]]]:
            out: list[tuple[int, tuple[int, ...]]] = []
            active_opts = [k for k in (4, 3) if 2 <= k < len(node_ids)]
            for active in active_opts:
                if active in (3,4):
                    found = enumerate_row_candidates(
                        active, total_width, 1200)
                    for _max_w, _sumsq, rt in found:
                        out.append((active, rt))
                else:
                    low_cap = max(max(width_by_node.values()),
                                  (total_width + active - 1) // active)
                    low_cap = ((low_cap + width_gcd - 1) // width_gcd) * width_gcd
                    limit = 80
                    found = []
                    for cap in range(low_cap, total_width + 1, width_gcd):
                        found = enumerate_row_candidates(active, cap, limit)
                        if len(found) >= limit or (
                                found and cap >= low_cap + 3 * width_gcd):
                            break
                    for _max_w, _sumsq, rt in found:
                        out.append((active, rt))
                if active == 4 and out:
                    break
            return out

        def prepare_row(
            active: int, row_tuple: tuple[int, ...],
            extra: tuple[int, ...] | None = None,
        ) -> dict | None:
            rows = active + 1
            row_of = {nid: row_tuple[i] for i, nid in enumerate(node_ids)}
            if extra is None:
                extra = (1,) * rows
            row_h: list[int] = [0] * rows
            for nid in node_ids:
                r = row_of[nid]
                h_n = H_by_node[nid]
                if row_h[r] not in (0, h_n):
                    return None
                row_h[r] = h_n
            row_heights = tuple(h or H_default for h in row_h)
            row_off, band_rows = layout_bands(rows, extra, row_heights)
            row_orders: list[list[str]] = [[] for _ in range(rows)]
            for nid in base_order:
                row_orders[row_of[nid]].append(nid)

            def item_side_dist(nid: str, band_y: int) -> tuple[str, int] | None:
                r = row_of[nid]
                yr = row_off[r]
                h_node = H_by_node[nid]
                if band_y in band_rows[r]:
                    dist = band_y - (yr + 2 + h_node)
                    if dist in (1, 2):
                        return "bottom", dist
                if r > 0 and band_y in band_rows[r - 1]:
                    dist = (yr + 1) - band_y
                    if dist in (1, 2):
                        return "top", dist
                return None

            item_options: dict[str, list[tuple[int, int]]] = {}
            for item in all_items:
                acc: set[int] | None = None
                for nid in item_node_sets[item]:
                    r = row_of[nid]
                    a = set(band_rows[r])
                    if r > 0:
                        a |= set(band_rows[r - 1])
                    acc = set(a) if acc is None else acc & a
                if not acc:
                    return None
                opts: list[tuple[int, int]] = []
                if item in produced_item_set:
                    pr = prod_of_stream[item]
                    pr_row = row_of[pr]
                    yr = row_off[pr_row]
                    h_pr = H_by_node[pr]
                    for band_y in sorted(acc):
                        if item in lane_switch_items:
                            if (band_y in band_rows[pr_row]
                                    and band_y - (yr + 2 + h_pr) == 1):
                                opts.append((band_y, 1))
                            continue
                        if band_y in band_rows[pr_row] and \
                                band_y - (yr + 2 + h_pr) in (1, 2):
                            opts.append((band_y, 1))
                        elif pr_row > 0 and band_y in band_rows[pr_row - 1] and \
                                (yr + 1) - band_y in (1, 2):
                            opts.append((band_y, 0))
                else:
                    for band_y in sorted(acc):
                        opts.extend([(band_y, 0), (band_y, 1)])
                if not opts:
                    return None
                item_options[item] = opts

            opt_edges: dict[
                str, list[list[tuple[str, str, str, str, int, int, int]]]] = {}
            opt_armsum: dict[
                str, list[tuple[tuple[str, str, int], ...]]] = {}
            for item in all_items:
                edge_list: list[
                    list[tuple[str, str, str, str, int, int, int]]] = []
                arm_list: list[tuple[tuple[str, str, int], ...]] = []
                kept_opts: list[tuple[int, int]] = []
                for opt in item_options[item]:
                    band_y, _lane = opt
                    entries: list[
                        tuple[str, str, str, str, int, int, int]] = []
                    sums: dict[tuple[str, str], int] = {}
                    valid_opt = True
                    for nid in item_node_sets[item]:
                        if nid == prod_of_stream.get(item):
                            role = "output"
                        elif item in input_stream_flow[nid]:
                            role = "input"
                        else:
                            continue
                        sd = item_side_dist(nid, band_y)
                        if sd is None:
                            valid_opt = False
                            break
                        side, dist = sd
                        if (role == "output"
                                and side in fluid_sides_by_node.get(nid, ())):
                            valid_opt = False
                            break
                        n_arms = arm_count_for(nid, role, item, dist)
                        entries.append((nid, side, role, item, dist,
                                        n_arms, nodes[nid].machines))
                        sums[(nid, side)] = sums.get((nid, side), 0) + n_arms
                    if not valid_opt:
                        continue
                    edge_list.append(entries)
                    arm_list.append(tuple(
                        (nid, side, arms)
                        for (nid, side), arms in sorted(sums.items())))
                    kept_opts.append(opt)
                if not edge_list:
                    return None
                item_options[item] = kept_opts
                opt_edges[item] = edge_list
                opt_armsum[item] = arm_list

            order_items = sorted(
                all_items, key=lambda it: (len(item_options[it]), it))
            arm_opts: dict[
                str, list[tuple[int, tuple[tuple[str, str, int], ...]]]] = {}
            for item in all_items:
                seen: set[tuple[tuple[str, str, int], ...]] = set()
                alist: list[
                    tuple[int, tuple[tuple[str, str, int], ...]]] = []
                for oi, arm_tuple in enumerate(opt_armsum[item]):
                    if arm_tuple in seen:
                        continue
                    seen.add(arm_tuple)
                    alist.append((oi, arm_tuple))
                arm_opts[item] = alist
            return {
                "rows": rows,
                "row_of": row_of,
                "row_off": row_off,
                "band_rows": band_rows,
                "base_orders": row_orders,
                "item_options": item_options,
                "opt_edges": opt_edges,
                "opt_armsum": opt_armsum,
                "order_items": order_items,
                "arm_opts": arm_opts,
            }

        def make_arm_solver(prep: dict):
            caps = arm_side_caps
            arm_opts_local = prep["arm_opts"]
            order_items = prep["order_items"]
            cidx: dict[tuple[str, str], int] = {}
            cap_list: list[int] = []

            def c_index(nid: str, side: str) -> int:
                key = (nid, side)
                idx = cidx.get(key)
                if idx is None:
                    idx = len(cap_list)
                    cidx[key] = idx
                    cap_list.append(caps[nid][side])
                return idx

            item_opts: dict[str, list[tuple[int, tuple[tuple[int, int], ...]]]] = {}
            for item in order_items:
                seen: set[tuple[tuple[int, int], ...]] = set()
                kept: list[tuple[int, tuple[tuple[int, int], ...]]] = []
                for oi, sums in arm_opts_local[item]:
                    if any(arms > caps[nid][side]
                           for nid, side, arms in sums):
                        continue
                    arr = tuple((c_index(nid, side), arms)
                                for nid, side, arms in sums)
                    if arr in seen:
                        continue
                    seen.add(arr)
                    kept.append((oi, arr))
                item_opts[item] = kept
            items_sorted = list(order_items)
            n_caps = len(cap_list)

            def solve(rng_local: random.Random,
                      visit_limit: int = 200000) -> dict[str, int] | None:
                used = [0] * n_caps
                remaining = list(items_sorted)
                assign: dict[str, int] = {}
                visits = 0

                def rec() -> bool:
                    nonlocal visits
                    visits += 1
                    if visits > visit_limit:
                        return False
                    if not remaining:
                        return True
                    best_pos = -1
                    best_feas: list[
                        tuple[int, tuple[tuple[int, int], ...]]] = []
                    for pos, item in enumerate(remaining):
                        opts = item_opts[item]
                        feas = [
                            (oi, arr) for oi, arr in opts
                            if all(used[c] + a <= cap_list[c]
                                   for c, a in arr)]
                        if not feas:
                            return False
                        if best_pos < 0 or len(feas) < len(best_feas) or (
                                len(feas) == len(best_feas)
                                and item < remaining[best_pos]):
                            best_pos = pos
                            best_feas = feas
                    item = remaining.pop(best_pos)
                    if len(best_feas) > 1:
                        rng_local.shuffle(best_feas)
                    for oi, arr in best_feas:
                        for c, a in arr:
                            used[c] += a
                        assign[item] = oi
                        if rec():
                            return True
                        assign.pop(item, None)
                        for c, a in arr:
                            used[c] -= a
                    remaining.insert(best_pos, item)
                    return False

                return dict(assign) if rec() else None

            return solve

        def solve_row_candidate(
            active: int, row_tuple: tuple[int, ...],
            pads: tuple[int, ...] = (3, 2, 1, 0),
            variant_choices: tuple[int, ...] | None = None,
            extra: tuple[int, ...] | None = None,
            fast_attempts: int = 2,
        ) -> tuple[CompactPlan, tuple] | None:
            prep = prepare_row(active, row_tuple, extra)
            if prep is None:
                return None
            rows = prep["rows"]
            row_of = prep["row_of"]
            row_off = prep["row_off"]
            band_rows = prep["band_rows"]
            item_options = prep["item_options"]
            opt_edges = prep["opt_edges"]
            opt_armsum = prep["opt_armsum"]
            side_cap_key = side_caps

            def row_order_for(variant: int) -> list[list[str]]:
                if variant == 0:
                    return [list(x) for x in prep["base_orders"]]
                orng = random.Random(cfg.seed + 7001 * variant + sum(
                    (i + 1) * r for i, r in enumerate(row_tuple)))
                deps: dict[str, set[str]] = {nid: set() for nid in node_ids}
                for it in produced_items:
                    pn = prod_of_stream[it]
                    for cn, _amt in consumers_of_item.get(
                            stream_real.get(it, it), []):
                        if cn != pn and row_of[cn] == row_of[pn]:
                            deps[cn].add(pn)
                out = [list(x) for x in prep["base_orders"]]
                for r in range(1, rows):
                    rnodes = set(out[r])
                    indeg = {nid: len(deps[nid] & rnodes) for nid in rnodes}
                    ready = sorted([nid for nid in rnodes if indeg[nid] == 0])
                    ordered: list[str] = []
                    row_rng = (
                        random.Random(435 + r) if variant == 12 else orng)
                    while ready:
                        min_tier = min(
                            1 if nid in side_input_needed else 0
                            for nid in ready)
                        pool = [
                            n for n in ready
                            if (1 if n in side_input_needed else 0) == min_tier]
                        pick = pool[row_rng.randrange(len(pool))]
                        ready.remove(pick)
                        ordered.append(pick)
                        for nxt in sorted(rnodes):
                            if pick in deps[nxt]:
                                indeg[nxt] -= 1
                                if indeg[nxt] == 0:
                                    ready.append(nxt)
                    if len(ordered) != len(rnodes):
                        return []
                    out[r] = ordered
                return out

            def make_x(
                row_orders: list[list[str]], pad: int,
            ) -> tuple[dict[str, int], dict[int, int]] | None:
                local_x: dict[str, int] = {}
                for r in range(rows):
                    cx = 0
                    for nid in row_orders[r]:
                        local_x[nid] = cx
                        cx += width_by_node[nid] + pad
                row_vars = list(range(1, rows))
                dist_x: dict[int, int] = {r: 0 for r in row_vars}
                edges_diff: list[tuple[int, int, int]] = []
                for it in produced_items:
                    pn = prod_of_stream[it]
                    for cn, _amt in consumers_of_item.get(
                            stream_real.get(it, it), []):
                        if cn == pn:
                            continue
                        rp, rc = row_of[pn], row_of[cn]
                        if rp == rc:
                            if local_x[pn] + W_by_node[pn] - 1 > local_x[cn]:
                                return None
                            continue
                        if rp not in dist_x or rc not in dist_x:
                            continue
                        edges_diff.append((
                            rc, rp,
                            local_x[cn] - local_x[pn]
                            - (W_by_node[pn] - 1)))
                for _ in range(len(row_vars) + 1):
                    changed = False
                    for u, v, w in edges_diff:
                        if dist_x[v] > dist_x[u] + w:
                            dist_x[v] = dist_x[u] + w
                            changed = True
                    if not changed:
                        break
                else:
                    return None
                base_shift = min(dist_x.values()) if dist_x else 0
                row_x = {r: dist_x[r] - base_shift for r in row_vars}
                block_x = {
                    nid: row_x.get(row_of[nid], 0) + local_x[nid]
                    for nid in node_ids}
                return block_x, row_x

            arm_solver = make_arm_solver(prep)

            def find_arm_feasible(
                rng_local: random.Random, visit_limit: int = 200000,
            ) -> dict[str, int] | None:
                return arm_solver(rng_local, visit_limit)

            def used_from(choice_idx: dict[str, int]
                          ) -> dict[tuple[str, str], int]:
                used: dict[tuple[str, str], int] = {}
                for item in all_items:
                    for nid, side, arms in opt_armsum[item][choice_idx[item]]:
                        key = (nid, side)
                        used[key] = used.get(key, 0) + arms
                return used

            def fits(item: str, oi: int, choice_idx: dict[str, int],
                     used: dict[tuple[str, str], int]) -> bool:
                old = choice_idx[item]
                old_arms = {(nid, side): arms
                            for nid, side, arms in opt_armsum[item][old]}
                new_arms = {(nid, side): arms
                            for nid, side, arms in opt_armsum[item][oi]}
                for key in set(old_arms) | set(new_arms):
                    val = (used.get(key, 0) - old_arms.get(key, 0)
                           + new_arms.get(key, 0))
                    nid, side = key
                    if val > side_cap_key[nid][side]:
                        return False
                return True

            def penalty(choice_idx: dict[str, int], block_x: dict[str, int]
                        ) -> tuple[int, int, set[str]]:
                top_arms: dict[str, list[tuple[str, str, int]]] = {
                    nid: [] for nid in nodes}
                bot_arms: dict[str, list[tuple[str, str, int]]] = {
                    nid: [] for nid in nodes}
                for item in all_items:
                    for ent in opt_edges[item][choice_idx[item]]:
                        nid, side, role, it, dist, n_arms, _cnt = ent
                        target = top_arms[nid] if side == "top" else bot_arms[nid]
                        target.extend([(role, it, dist)] * n_arms)
                drop_xs: dict[str, list[int]] = defaultdict(list)
                pick_xs: dict[str, list[int]] = defaultdict(list)
                over_pen = 0
                over_bad: set[str] = set()
                long_arms_total = 0
                side_product_items: set[str] = set()
                side_input_coords: list[tuple[str, int]] = []
                pen_fluid_ports: dict[str, list[tuple[str, str, str, int]]] = {}
                arm_tiles: set[tuple[int, int]] = set()
                for nid in nodes:
                    Wn = W_by_node[nid]
                    count = nodes[nid].machines
                    lpad = left_pad_by_node[nid]
                    split = _split_side_arms(
                        nid, top_arms[nid], bot_arms[nid])
                    if split is None:
                        return 10000, 0, {
                            a[1] for a in top_arms[nid] + bot_arms[nid]}
                    k_top, k_bottom, side_specs = split
                    used_offsets: dict[str, list[int]] = {
                        "top": [], "bottom": []}
                    by0 = row_off[row_of[nid]]
                    for side, arms in (("top", k_top),
                                       ("bottom", k_bottom)):
                        cap_side = side_caps[nid][side]
                        fcount = fluid_side_counts[nid][side]
                        long_arms_total += sum(
                            nodes[nid].machines for a in arms if a[2] == 2)
                        if len(arms) > cap_side:
                            over_pen += 40 * (len(arms) - cap_side)
                            over_bad.update(a[1] for a in arms)
                        arms.sort(key=lambda a: (
                            0 if a[0] == "input" else 1, a[1], a[2]))
                        if len(arms) > cap_side:
                            avail = max(1, Wn - fcount)
                            offs: list[int | tuple[int, ...]] = [
                                i % avail for i in range(len(arms))]
                        else:
                            offs = side_arm_offsets(nid, side, arms)
                        for off in offs:
                            if isinstance(off, tuple):
                                used_offsets[side].extend(v for v in off if v >= 0)
                            elif int(off) >= 0:
                                used_offsets[side].append(int(off))
                        arm_y = by0 + (1 if side == "top" else 5)
                        for off, (role, it, _dist) in zip(
                                offs, arms, strict=True):
                            for k in range(count):
                                off_k = off[k] if isinstance(off, tuple) else off
                                if off_k < 0:
                                    continue
                                x = block_x[nid] + lpad + k * Wn + off_k
                                arm_tiles.add((x, arm_y))
                                (drop_xs if role == "output"
                                 else pick_xs)[it].append(x)
                    for side_name, side_list in side_specs.items():
                        if not side_list:
                            continue
                        col_x = block_x[nid] + (
                            0 if side_name == "W"
                            else lpad + count * Wn + 1)
                        arm_sx = block_x[nid] + (
                            lpad - 1 if side_name == "W"
                            else lpad + count * Wn)
                        for _y_off, role, item, _dist in side_list:
                            arm_tiles.add((arm_sx, by0 + 2 + _y_off))
                            if role == "input":
                                pick_xs[item].append(col_x)
                                side_input_coords.append((item, col_x))
                            elif item in terminal_only_items:
                                side_product_items.add(item)
                            else:
                                return 10000, 0, set()
                    fports = grid_fluid_ports(nid, used_offsets)
                    if fports is None:
                        return 10000, 0, set()
                    pen_fluid_ports[nid] = fports
                for _real_item, toks in split_produced.items():
                    if len({item_options[tok][choice_idx[tok]][0]
                            for tok in toks}) != len(toks):
                        return 10000, 0, set(toks)
                for item, col_x in side_input_coords:
                    others = drop_xs.get(item, []) + pick_xs.get(item, [])
                    removed = False
                    other_max = None
                    for x in others:
                        if not removed and x == col_x:
                            removed = True
                            continue
                        other_max = x if other_max is None else max(other_max, x)
                    if other_max is not None and col_x <= other_max:
                        return 10000, 0, {item}
                intervals: dict[str, tuple[int, int, int]] = {}
                pen = over_pen
                bad: set[str] = set(over_bad)
                for item in all_items:
                    if item in side_product_items:
                        continue
                    band_y = item_options[item][choice_idx[item]][0]
                    drops = drop_xs.get(item, [])
                    picks = pick_xs.get(item, [])
                    if item in produced_item_set:
                        if not drops:
                            return 10000, 0, set()
                        start = min(drops)
                        if picks and min(picks) < start:
                            pen += 10
                            bad.add(item)
                        end = max(picks + drops)
                    else:
                        if not picks:
                            return 10000, 0, set()
                        start, end = min(picks), max(picks)
                    if end < start:
                        return 10000, 0, set()
                    intervals[item] = (band_y, start, end)
                occupied_machine: set[tuple[int, int]] = set()
                for nid in nodes:
                    by0 = row_off[row_of[nid]]
                    bx0 = block_x[nid] + left_pad_by_node[nid]
                    for kk in range(nodes[nid].machines * W_by_node[nid]):
                        for yy in range(by0 + 2, by0 + 2 + H_by_node[nid]):
                            occupied_machine.add((bx0 + kk, yy))

                def _tile_blocked(nx: int, ny: int) -> bool:
                    if (nx, ny) in occupied_machine or (nx, ny) in arm_tiles:
                        return True
                    for _itm, (by, st, en) in intervals.items():
                        if by == ny and st <= nx <= en:
                            return True
                    return False

                for nid, fports in pen_fluid_ports.items():
                    by0 = row_off[row_of[nid]]
                    lpad0 = left_pad_by_node[nid]
                    for fside, _frole, _fluid, foff in fports:
                        px = block_x[nid] + lpad0 + foff
                        py = by0 + (
                            1 if fside == "N" else 2 + H_by_node[nid])
                        dx, dy = ((0, -1) if fside == "N" else (0, 1))
                        if any(
                            not _tile_blocked(px + ddx, py + ddy)
                            for ddx, ddy in ((dx, dy), (1, 0), (-1, 0))
                        ):
                            continue
                        pen += 100
                        for itm in all_items:
                            if any(e[0] == nid
                                   for e in opt_edges[itm][choice_idx[itm]]):
                                bad.add(itm)

                def _cell_used(nx: int, ny: int) -> bool:
                    if (nx, ny) in occupied_machine or (nx, ny) in arm_tiles:
                        return True
                    for _by, _st, _en in intervals.values():
                        if _by == ny and _st <= nx <= _en:
                            return True
                    return False

                for item in sorted(terminal_only_items):
                    if (not need_parallel or item in side_product_items
                            or item not in item_options):
                        continue
                    _row_prod = item_options[item][choice_idx[item]][0]
                    _drops = drop_xs.get(item, [])
                    if not _drops:
                        continue
                    _lo_p, _hi_p = min(_drops), max(_drops)
                    _slot = False
                    for _px in range(_lo_p, _hi_p + 1):
                        for _dx, _dy in ((1, 0), (-1, 0), (0, -1), (0, 1)):
                            if not _cell_used(_px + _dx, _row_prod + _dy):
                                _slot = True
                                break
                        if _slot:
                            break
                    if not _slot:
                        pen += 100
                        bad.add(item)
                lanes_by_item = {
                    item: item_options[item][choice_idx[item]][1]
                    for item in all_items}
                by_row: dict[int, list[tuple[int, int, str, int]]] = \
                    defaultdict(list)
                for item, (band_y, start, end) in intervals.items():
                    by_row[band_y].append(
                        (start, end, item, lanes_by_item[item]))
                mixed_items: set[str] = set()
                for _band_y, vals in by_row.items():
                    vals.sort()
                    for i in range(len(vals)):
                        s1, e1, it1, l1 = vals[i]
                        for j in range(i + 1, len(vals)):
                            s2, e2, it2, l2 = vals[j]
                            if s2 > e1:
                                break
                            if e2 >= s1:
                                mixed_items.add(it1)
                                mixed_items.add(it2)
                                if l1 == l2:
                                    pen += 10
                                    bad.add(it1)
                                    bad.add(it2)
                    for _lane_id in (0, 1):
                        prev_end = None
                        prev_it = None
                        for s, e, it, lane in vals:
                            if lane != _lane_id:
                                continue
                            if prev_end is not None and s <= prev_end + 1:
                                pen += 10 if s <= prev_end else 5
                                if prev_it is not None:
                                    bad.add(prev_it)
                                bad.add(it)
                            if prev_end is None or e >= prev_end:
                                prev_end = e
                                prev_it = it
                    comps: list[tuple[int, int, list[str]]] = []
                    cur: list[str] = []
                    cur_start = 0
                    cur_end = 0
                    for s, e, it, _lane in vals:
                        if not cur:
                            cur = [it]
                            cur_start = s
                            cur_end = e
                        elif s <= cur_end:
                            cur.append(it)
                            cur_end = max(cur_end, e)
                        else:
                            comps.append((cur_start, cur_end, cur))
                            cur = [it]
                            cur_start = s
                            cur_end = e
                    if cur:
                        comps.append((cur_start, cur_end, cur))
                    for _lo, _hi, comp in comps:
                        if len(comp) > 2:
                            pass
                    for left, right in zip(comps, comps[1:], strict=False):
                        if right[0] <= left[1] + 1:
                            pen += 5
                            bad.update(left[2])
                            bad.update(right[2])
                for item in produced_items:
                    cap = (belt_cap if item in lane_switch_items
                           else lane_cap)
                    if (item in lane_switch_items
                            and item in mixed_items):
                        pen += 100
                        band_sw, st_sw, en_sw = intervals.get(
                            item, (-1, 0, -1))
                        for other, (oband, ost, oen) in intervals.items():
                            if (other != item and oband == band_sw
                                    and not (oen < st_sw or en_sw < ost)):
                                bad.add(other)
                    if item_total_rate.get(item, 0.0) > cap + 1e-6:
                        pen += 100
                        bad.add(item)
                return pen, long_arms_total, bad

            def improve_long(
                row_orders: list[list[str]], block_x: dict[str, int],
                row_x: dict[int, int], pad: int,
                choice_idx: dict[str, int],
            ) -> tuple[CompactPlan, dict[str, int], dict[int, int]] | None:
                """Greedily cut long-handed arms while preserving hard checks."""

                def geometry_ok(
                    ch: dict[str, int],
                ) -> tuple[CompactPlan, dict[int, int]] | None:
                    assign_map = {
                        item: item_options[item][ch[item]]
                        for item in all_items}
                    fluid_rows = sorted({
                        row_of[nid] for nid in nodes
                        if grid_fluid_slots.get(nid)})
                    shift_tries: list[dict[int, int]] = [dict(row_x)]
                    for fr in fluid_rows:
                        for k in range(1, 13):
                            cand_rx = dict(row_x)
                            cand_rx[fr] = cand_rx.get(fr, 0) + k
                            shift_tries.append(cand_rx)
                    for cand_rx in shift_tries:
                        res = evaluate_grid(
                            row_of, rows, row_orders, row_off,
                            band_rows, assign_map, cand_rx, pad)
                        if res is not None:
                            return res[1], cand_rx
                    return None

                cur = dict(choice_idx)
                pen, cur_long, _bad = penalty(cur, block_x)
                if pen != 0:
                    return None
                got0 = geometry_ok(cur)
                if got0 is None:
                    return None
                cur_plan, cur_rx = got0
                items_sorted = sorted(all_items)

                def better_candidate(
                    cands: list[tuple[int, dict[str, int]]],
                ) -> tuple[CompactPlan, dict[str, int], dict[int, int]] | None:
                    cands.sort(key=lambda c: c[0])
                    for new_long, cand in cands:
                        if new_long >= cur_long:
                            break
                        cpen, clong, _cbad = penalty(cand, block_x)
                        if cpen != 0 or clong != new_long:
                            continue
                        got = geometry_ok(cand)
                        if got is not None:
                            return got[0], cand, got[1]
                    return None

                for _round in range(12):
                    singles: list[tuple[int, dict[str, int]]] = []
                    for item in items_sorted:
                        old = cur[item]
                        for oi in range(len(item_options[item])):
                            if oi == old:
                                continue
                            cand = dict(cur)
                            cand[item] = oi
                            cpen, clong, _cbad = penalty(cand, block_x)
                            if cpen == 0 and clong < cur_long:
                                singles.append((clong, cand))
                    got = better_candidate(singles)
                    if got is None:
                        pairs: list[tuple[int, dict[str, int]]] = []
                        for ia, it_a in enumerate(items_sorted):
                            old_a = cur[it_a]
                            opts_a = range(len(item_options[it_a]))
                            for it_b in items_sorted[ia + 1:]:
                                old_b = cur[it_b]
                                opts_b = range(len(item_options[it_b]))
                                for oa in opts_a:
                                    if oa == old_a:
                                        continue
                                    for ob in opts_b:
                                        if ob == old_b:
                                            continue
                                        cand = dict(cur)
                                        cand[it_a] = oa
                                        cand[it_b] = ob
                                        cpen, clong, _cbad = penalty(
                                            cand, block_x)
                                        if cpen == 0 and clong < cur_long:
                                            pairs.append((clong, cand))
                        got = better_candidate(pairs)
                    if got is None and split_produced:
                        grouped: list[tuple[int, dict[str, int]]] = []
                        for _real, toks in split_produced.items():
                            opt_lists = [
                                range(len(item_options[t])) for t in toks]
                            for combo in itertools.product(*opt_lists):
                                if all(combo[i] == cur[t]
                                       for i, t in enumerate(toks)):
                                    continue
                                base = dict(cur)
                                for i, t in enumerate(toks):
                                    base[t] = combo[i]
                                cpen, clong, _cbad = penalty(base, block_x)
                                if cpen == 0 and clong < cur_long:
                                    grouped.append((clong, base))
                                _rows = {
                                    item_options[t][base[t]][0] for t in toks}
                                related = [
                                    o for o in items_sorted
                                    if o not in toks and (
                                        o in supplied_item_set
                                        or item_options[o][cur[o]][0] in _rows)]
                                for other in related:
                                    for oi in range(len(item_options[other])):
                                        if oi == cur[other]:
                                            continue
                                        cand = dict(base)
                                        cand[other] = oi
                                        cpen, clong, _cbad = penalty(
                                            cand, block_x)
                                        if cpen == 0 and clong < cur_long:
                                            grouped.append((clong, cand))
                        got = better_candidate(grouped)
                    if got is None:
                        break
                    cur_plan, cur, cur_rx = got
                    _cpen, cur_long, _cbad = penalty(cur, block_x)
                return cur_plan, cur, cur_rx

            def run_variant(
                row_orders: list[list[str]], block_x: dict[str, int],
                row_x: dict[int, int], pad: int, seed_offset: int,
                seed_choice: dict[str, int] | None = None,
                fast_attempts: int = 2,
            ) -> tuple[CompactPlan, dict[str, int], dict[int, int]] | None:

                rng = random.Random(
                    cfg.seed + 1009 * active + 31 * pad + seed_offset + sum(
                        (i + 1) * r for i, r in enumerate(row_tuple)))
                max_attempts = (
                    1 if seed_choice is not None
                    else max(1, fast_attempts))
                for _attempt in range(max_attempts):
                    seed_assign: dict[str, int] | None
                    if seed_choice is not None:
                        seed_assign = dict(seed_choice)
                    else:
                        seed_assign = find_arm_feasible(rng)
                    if seed_assign is None:
                        return None
                    choice_idx = seed_assign
                    pen, _long_count, bad = penalty(choice_idx, block_x)
                    _bestpen = pen
                    _bestlong = _long_count
                    _bestchoice = dict(choice_idx)
                    for _step in range(450):
                        if pen == 0:
                            assign_map = {
                                item: item_options[item][choice_idx[item]]
                                for item in all_items}
                            fluid_rows = sorted({
                                row_of[nid] for nid in nodes
                                if grid_fluid_slots.get(nid)})
                            shift_tries: list[dict[int, int]] = [dict(row_x)]
                            for fr in fluid_rows:
                                for k in range(1, 13):
                                    cand_rx = dict(row_x)
                                    cand_rx[fr] = cand_rx.get(fr, 0) + k
                                    shift_tries.append(cand_rx)
                            for cand_rx in shift_tries:
                                result = evaluate_grid(
                                    row_of, rows, row_orders, row_off,
                                    band_rows, assign_map, cand_rx, pad)
                                if result is not None:
                                    improved = improve_long(
                                        row_orders, block_x, row_x, pad,
                                        choice_idx)
                                    if improved is not None:
                                        return improved
                                    return result[1], dict(choice_idx), cand_rx
                            break
                        if bad and rng.random() < 0.75:
                            item = rng.choice(sorted(bad))
                        else:
                            item = rng.choice(all_items)
                        old = choice_idx[item]
                        choices_oi = [
                            oi for oi in range(len(item_options[item]))
                            if oi != old]
                        if not choices_oi:
                            continue
                        best_cand: list[tuple[int, int, int, set[str]]] = []
                        for oi in choices_oi:
                            choice_idx[item] = oi
                            np, nl, nb = penalty(choice_idx, block_x)
                            best_cand.append((np, nl, oi, nb))
                        choice_idx[item] = old
                        best_cand.sort(
                            key=lambda t: (t[0], t[1], rng.random()))
                        np, nl, oi, nb = best_cand[0]
                        if np > pen and rng.random() < 0.25:
                            np, nl, oi, nb = rng.choice(best_cand)
                        choice_idx[item] = oi
                        pen, _long_count, bad = np, nl, nb
                        if (pen, _long_count) < (_bestpen, _bestlong):
                            _bestpen = pen
                            _bestlong = _long_count
                            _bestchoice = dict(choice_idx)
                        if _bestpen < pen and rng.random() < 0.05:
                            choice_idx = dict(_bestchoice)
                            pen, _long_count, bad = penalty(
                                choice_idx, block_x)
                return None

            def compact_positions(
                row_orders: list[list[str]], block_x: dict[str, int],
                row_x: dict[int, int], pad: int, choice_idx: dict[str, int],
                solved: CompactPlan, found_rx: dict[int, int],
            ) -> tuple[CompactPlan, tuple] | None:
                assign_map = {
                    item: item_options[item][choice_idx[item]]
                    for item in all_items}
                solved_key: tuple | None = None

                def valid(
                    bx: dict[str, int],
                ) -> tuple[CompactPlan, tuple] | None:
                    pen_ok, _long_ok, _bad = penalty(choice_idx, bx)
                    if pen_ok != 0:
                        return None
                    res = evaluate_grid(
                        row_of, rows, row_orders, row_off, band_rows,
                        assign_map, found_rx, pad, bx)
                    return (res[1], res[0]) if res is not None else None

                local_x: dict[str, int] = {}
                for _r in range(rows):
                    _cx = 0
                    for _nid in row_orders[_r]:
                        local_x[_nid] = _cx
                        _cx += width_by_node[_nid] + pad
                bx = {
                    _nid: found_rx.get(row_of[_nid], 0) + local_x[_nid]
                    for _nid in node_ids}
                min_x = min(bx.values())
                if min_x > 0:
                    cand = {nid: x - min_x for nid, x in bx.items()}
                    res0 = valid(cand)
                    if res0 is not None:
                        bx = cand
                        solved, solved_key = res0
                changed = True
                guard = 0
                while changed and guard < 80:
                    changed = False
                    guard += 1
                    for r in range(1, rows):
                        row_nodes = row_orders[r]
                        for idx, nid in enumerate(row_nodes):
                            if idx == 0:
                                if bx[nid] <= 0:
                                    continue
                            else:
                                prev = row_nodes[idx - 1]
                                if bx[nid] <= bx[prev] + width_by_node[prev]:
                                    continue
                            cand = dict(bx)
                            for nid2 in row_nodes[idx:]:
                                cand[nid2] -= 1
                            if min(cand.values()) < 0:
                                continue
                            res1 = valid(cand)
                            if res1 is not None:
                                bx = cand
                                solved, solved_key = res1
                                changed = True
                if solved_key is None:
                    resf = valid(bx)
                    if resf is None:
                        return None
                    solved, solved_key = resf
                return solved, solved_key

            # The arm feasibility check is independent of row ordering and
            # spacing, so reject impossible row partitions immediately.
            check_rng = random.Random(
                cfg.seed + 17 * active + sum(
                    (i + 1) * r for i, r in enumerate(row_tuple)))
            check_assign = find_arm_feasible(check_rng)
            if check_assign is None:
                return None
            for pad in pads:
                if variant_choices is not None:
                    variant_order = list(variant_choices)
                else:
                    variant_order = [
                        12, 8, 0, 1, 2, 3, 4, 5, 6, 7, 9, 10, 11,
                    ]
                for variant in variant_order:
                    row_orders = row_order_for(variant)
                    if not row_orders:
                        continue
                    coords = make_x(row_orders, pad)
                    if coords is None:
                        continue
                    block_x, row_x = coords
                    solved_data = run_variant(
                        row_orders, block_x, row_x, pad,
                        seed_offset=variant * 131 + pad * 17,
                        fast_attempts=fast_attempts)
                    if solved_data is not None:
                        solved_n, choice_idx, found_rx = solved_data
                        compacted = compact_positions(
                            row_orders, block_x, row_x, pad,
                            choice_idx, solved_n, found_rx)
                        if compacted is not None:
                            return compacted
                        assign_map = {
                            item: item_options[item][choice_idx[item]]
                            for item in all_items}
                        res = evaluate_grid(
                            row_of, rows, row_orders, row_off, band_rows,
                            assign_map, found_rx, pad)
                        if res is not None:
                            return res[1], res[0]
            return None

        solved: CompactPlan | None = None
        partitions = candidate_row_partitions()
        if not partitions:
            raise UnsupportedCompactPlanError(
                "no feasible compact grid packing for eligible large DAG "
                f"({len(nodes)} nodes, "
                f"{sum(n.machines for n in plan.nodes)} machines, "
                f"{len(all_items)} items)")
        active_rows = partitions[0][0]
        rows_n = active_rows + 1

        def solve_extra(
            extra: tuple[int, ...], fast: bool = True,
        ) -> tuple[
            tuple[int, int], CompactPlan, int, tuple[int, ...],
            tuple[int, ...]] | None:
            best_cand: tuple[
                tuple[int, int], CompactPlan, int, tuple[int, ...],
                tuple[int, ...]] | None = None
            for active, rt in partitions:
                if active != active_rows:
                    continue
                res = solve_row_candidate(
                    active, rt, (3,),
                    (12, 0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11),
                    extra, fast_attempts=2)
                if res is None:
                    continue
                plan_c, key = res
                score = (int(key[1]), int(key[0]))
                if best_cand is None or score < best_cand[0]:
                    best_cand = (score, plan_c, active, rt, extra)
                break
            return best_cand

        cache: dict[
            tuple[int, ...],
            tuple[
                tuple[int, int], CompactPlan, int, tuple[int, ...],
                tuple[int, ...]] | None,
        ] = {}

        def eval_extra(
            extra: tuple[int, ...],
        ) -> tuple[
            tuple[int, int], CompactPlan, int, tuple[int, ...],
            tuple[int, ...]] | None:
            if extra not in cache:
                cache[extra] = solve_extra(extra)
            return cache[extra]

        start_extra = (0,) + (1,) * max(0, rows_n - 2) + (0,)
        best = eval_extra(start_extra)
        if best is None:
            best = eval_extra((1,) * rows_n)
        if best is not None:
            tested = 0
            for _round in range(0):
                improved = False
                cur_extra = best[4]
                for r in range(1, rows_n - 1):
                    for st in (0, 2, 3, 1):
                        if st == cur_extra[r]:
                            continue
                        cand_extra = list(cur_extra)
                        cand_extra[r] = st
                        cand_extra_t = tuple(cand_extra)
                        if cand_extra_t in cache or tested >= 8:
                            continue
                        tested += 1
                        cand = eval_extra(cand_extra_t)
                        if cand is not None and cand[0] < best[0]:
                            best = cand
                            cur_extra = best[4]
                            improved = True
                if not improved:
                    break
            # Refine the winning band layout over deterministic row orders.
            row_variants: tuple[int, ...] = (0, 8, 1, 2, 3, 4, 5, 6, 7, 9, 10, 11)
            for _variant in row_variants:
                cand_row = solve_row_candidate(
                    best[2], best[3], (3,), (_variant,), best[4],
                    fast_attempts=2)
                if cand_row is None:
                    continue
                cand_plan, key_v = cand_row
                score_v = (int(key_v[1]), int(key_v[0]))
                if score_v < best[0]:
                    best = (score_v, cand_plan, best[2], best[3], best[4])
            solved = best[1]
        if solved is None:
            raise UnsupportedCompactPlanError(
                "no feasible compact grid packing for eligible large DAG "
                f"({len(nodes)} nodes, "
                f"{sum(n.machines for n in plan.nodes)} machines, "
                f"{len(all_items)} items)")
        if aux_info:
            merged_nodes = dict(solved.nodes)
            merged_nodes.update(aux_info)
            solved = CompactPlan(
                kind=solved.kind, per=per, nodes=merged_nodes,
                order=list(solved.order) + sorted(aux_info),
                item_lanes=solved.item_lanes)
        return solved

    best_grid: tuple[tuple, CompactPlan] | None = None
    fast_mode = len(all_items) > 10 or len(node_ids) > 8
    # Try compact arrangements in increasing rough area order.
    configs: list[tuple[
        int, int, tuple[int, ...], list[int], list[list[int]],
        tuple[int, ...]]] = []
    max_rows = 4 if fast_mode else 3
    _belt_produced = [
        tok for tok in produced_items if tok not in direct_chest_items]
    _wrap_candidates = sorted(
        (tok for tok in _belt_produced
         if nodes[prod_of_stream[tok]].machines == 1
         and stream_real.get(tok, tok) == tok),
        key=lambda tok: (
            len(consumers_of_item.get(stream_real.get(str(tok), str(tok)), [])), str(tok)))
    min_rows = 1 if (direct_chest_items and (
        len(_belt_produced) <= 4 or _wrap_candidates)) else 2
    for rows in range(min_rows, min(max_rows, len(node_ids)) + 1):
        extras = ([(0,)] if rows == 1
                  else list(itertools.product((0, 1), repeat=rows)))
        height_variants = (
            [(H_default,) * rows] if not mixed_height
            else list(itertools.product(height_values, repeat=rows)))
        for extra in extras:
            for row_heights in height_variants:
                row_off, band_rows = layout_bands(rows, extra, row_heights)
                min_width_lb = max(max(width_by_node.values()),
                                   ((sum(width_by_node.values()) + rows - 1) // rows + 2) // 3 * 3)
                min_height_lb = max(
                    row_off[r] + 2 + row_heights[r] for r in range(rows))
                configs.append((
                    min_width_lb * min_height_lb, rows, extra, row_off,
                    band_rows, row_heights))
    if fast_mode and not direct_chest_items:
        configs.sort(key=lambda item: (0 if all(item[2]) else 1,
                                       -item[1] if all(item[2]) else item[1],
                                       item[0], item[2]))
    else:
        configs.sort(key=lambda cfg: (cfg[0], cfg[1], cfg[2]))

    for cfg_lb, rows, _extra, row_off, band_rows, row_heights in configs:
        wrapped_item = (_wrap_candidates[0]
                        if (rows == 1 and direct_chest_items
                            and len(_belt_produced) > 4 and _wrap_candidates)
                        else None)
        if fast_mode and best_grid is not None and not direct_chest_items:
            break
        if best_grid is not None and cfg_lb > best_grid[0][0]:
            continue
        assignments_rows: list[tuple[int, int, int, tuple[int, ...]]] = []
        rwidth = [0] * rows
        rforced = [False] * rows
        row_assign: dict[str, int] = {}
        min_height_lb = max(
            row_off[r] + 2 + row_heights[r] for r in range(rows))

        def assign_rows(
            idx: int,
            rows: int = rows,
            row_off: list[int] = row_off,
            rwidth: list[int] = rwidth,
            rforced: list[bool] = rforced,
            row_assign: dict[str, int] = row_assign,
            assignments_rows: list[tuple[int, int, int, tuple[int, ...]]] = assignments_rows,
            min_height_lb: int = min_height_lb,
            _row_heights: tuple[int, ...] = row_heights,
        ) -> None:
            if best_grid is not None and max(rwidth) * min_height_lb > best_grid[0][0]:
                return
            if idx == len(node_ids):
                width = max(rwidth)
                used_rows = [r for r in range(rows)
                             if any(row_assign[nid] == r for nid in node_ids)]
                lo_r, hi_r = min(used_rows), max(used_rows)
                height_lb = (
                    row_off[hi_r] - row_off[lo_r]
                    + 2 + _row_heights[hi_r]
                    + (2 if rforced[hi_r] else 0))
                assignments_rows.append((width * height_lb, width, height_lb,
                                         tuple(row_assign[nid] for nid in node_ids)))
                return
            nid = node_ids[idx]
            for r in range(rows):
                if H_by_node[nid] != _row_heights[r]:
                    continue
                if r == 0 and rows > 1 and forced_bottom[nid]:
                    continue
                prev = rforced[r]
                rforced[r] = prev or forced_bottom[nid]
                row_assign[nid] = r
                rwidth[r] += width_by_node[nid]
                assign_rows(idx + 1)
                rwidth[r] -= width_by_node[nid]
                row_assign.pop(nid, None)
                rforced[r] = prev

        assign_rows(0)
        assignments_rows.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
        for lb, _width, _height_lb, row_tuple in assignments_rows:
            if best_grid is not None and lb > best_grid[0][0]:
                continue
            row_of = {nid: row_tuple[i] for i, nid in enumerate(node_ids)}
            accessible: dict[str, set[int]] = {}
            for nid in node_ids:
                r = row_of[nid]
                acc = set(band_rows[r])
                if r > 0:
                    acc |= set(band_rows[r - 1])
                accessible[nid] = acc
            item_rows: dict[str, list[int]] = {}
            impossible = False
            for item in all_items:
                if item in direct_chest_items:
                    item_rows[item] = []
                    continue
                intersection: set[int] | None = None
                for nid in item_node_sets[item]:
                    acc = accessible[nid]
                    intersection = set(acc) if intersection is None else intersection & acc
                    if not intersection:
                        break
                if not intersection:
                    impossible = True
                    break
                item_rows[item] = sorted(intersection)
            if impossible:
                continue
            item_options: dict[str, list[tuple[int, int]]] = {}
            for item in all_items:
                opts: list[tuple[int, int]] = []
                if item in direct_chest_items:
                    pnid = prod_of_stream[item]
                    pr = row_of[pnid]
                    yr = row_off[pr]
                    h_pr = H_by_node[pnid]
                    opts = [(yr, 0), (yr + 3 + h_pr, 1)]
                elif item == wrapped_item:
                    pnid = prod_of_stream[item]
                    pr = row_of[pnid]
                    yr = row_off[pr]
                    h_pr = H_by_node[pnid]
                    opts = [(yr + 4 + h_pr, 0)]
                elif item in produced_item_set:
                    pnid = prod_of_stream[item]
                    pr = row_of[pnid]
                    yr = row_off[pr]
                    h_pr = H_by_node[pnid]
                    for band_y in item_rows[item]:
                        if band_y in band_rows[pr] and band_y - (yr + 2 + h_pr) in (1, 2):
                            opts.append((band_y, 1))
                        elif ((pr > 0 and band_y in band_rows[pr - 1])
                              or (pr == 0 and rows == 1 and band_y in band_rows[0])) and \
                                (yr + 1) - band_y in (1, 2):
                            opts.append((band_y, 0))
                else:
                    for band_y in item_rows[item]:
                        opts.extend([(band_y, 0), (band_y, 1)])
                if not opts:
                    impossible = True
                    break
                item_options[item] = opts
            if impossible:
                continue
            row_order_candidates = topo_row_orders(row_of, rows)
            if rows == 1 and wrapped_item is not None:
                _rpn = prod_of_stream.get(wrapped_item)
                if _rpn is not None and row_order_candidates:
                    _r0 = list(row_order_candidates[0][0])
                    _r0.sort(key=lambda nid: (
                        level[nid],
                        0 if nid == _rpn else 1,
                        nodes[nid].recipe, nid))
                    row_order_candidates = [[_r0]]
            order_items = sorted(all_items, key=lambda it: (len(item_options[it]), it))
            for row_orders in row_order_candidates:
                if best_grid is not None and lb > best_grid[0][0]:
                    break
                used_arms = {nid: {"top": 0, "bottom": 0} for nid in nodes}

                def item_side_dist(
                    nid: str,
                    band_y: int,
                    item: str | None = None,
                    row_of: dict[str, int] = row_of,
                    row_off: list[int] = row_off,
                    band_rows: list[list[int]] = band_rows,
                    _rows: int = rows,
                    _wrapped_item: str | None = wrapped_item,
                    _h_by_node: dict[str, int] = H_by_node,
                ) -> tuple[str, int] | None:
                    r = row_of[nid]
                    yr = row_off[r]
                    h_node = _h_by_node[nid]
                    if item in direct_chest_items:
                        if band_y == yr:
                            return "top", 1
                        if band_y == yr + 3 + h_node:
                            return "bottom", 1
                        return None
                    if item is not None and item == _wrapped_item:
                        _wb = yr + 4 + h_node
                        if nid == prod_of_stream.get(item):
                            if band_y == _wb:
                                return "bottom", 1
                            return None
                        if band_y == _wb:
                            return "bottom", 2
                        return None
                    if band_y in band_rows[r]:
                        dist = band_y - (yr + 2 + h_node)
                        if dist in (1, 2):
                            return "bottom", dist
                    top_bands = (band_rows[r - 1] if r > 0
                                 else (band_rows[0] if _rows == 1 else []))
                    if band_y in top_bands:
                        dist = (yr + 1) - band_y
                        if dist in (1, 2):
                            return "top", dist
                    return None

                def refine_direct_offsets(
                    res: tuple[tuple, CompactPlan] | None,
                    assign: dict[str, tuple[int, int]],
                    row_of: dict[str, int] = row_of,
                    rows: int = rows,
                    row_orders: list[list[str]] = row_orders,
                    row_off: list[int] = row_off,
                    band_rows: list[list[int]] = band_rows,
                    _wrapped: str | None = wrapped_item,
                ) -> tuple[tuple, CompactPlan] | None:
                    if res is None or not direct_chest_items:
                        return res
                    row_widths = [
                        sum(width_by_node[nid] for nid in row_orders[r])
                        for r in range(rows)]
                    maxrw = max(row_widths) if row_widths else 0
                    best_res = res
                    offsets = [0] * rows
                    for r in range(rows):
                        w = row_widths[r]
                        if w <= 0 or w >= maxrw:
                            continue
                        for off in range(maxrw - w, -1, -1):
                            trial = list(offsets)
                            trial[r] = off
                            rx = {rr: trial[rr] for rr in range(rows)}
                            cand = evaluate_grid(
                                row_of, rows, row_orders, row_off, band_rows,
                                assign, rx, wrapped_item=_wrapped)
                            if cand is not None and cand[0] < best_res[0]:
                                best_res = cand
                                offsets = trial
                    return best_res

                if fast_mode:
                    # Larger DAGs: branch on the physical belt row per item
                    # (lanes are fixed for produced items and colored
                    # deterministically for supplied ones), then evaluate only
                    # complete lane assignments.  This avoids enumerating
                    # lane/row combinations that are identical geometrically.
                    _row_block_x: dict[str, int] = {}
                    for _r in range(rows):
                        _cx = 0
                        for _nid in row_orders[_r]:
                            _row_block_x[_nid] = _cx
                            _cx += width_by_node[_nid]
                    _backwards = False
                    for _item in produced_items:
                        _pnid = prod_of_stream[_item]
                        for _cnid, _amt in consumers_of_item.get(
                                stream_real[_item], []):
                            if _cnid != _pnid and _row_block_x[_pnid] > _row_block_x[_cnid]:
                                _backwards = True
                                break
                        if _backwards:
                            break
                    if _backwards:
                        continue
                    band_choices: dict[str, list[tuple[int, int | None]]] = {}
                    for item in all_items:
                        if item in produced_item_set:
                            dedup: dict[int, int] = {}
                            for by, ln in item_options[item]:
                                dedup.setdefault(by, ln)
                            band_choices[item] = sorted(dedup.items())
                        else:
                            band_choices[item] = sorted(
                                (by, None) for by in sorted({o[0] for o in item_options[item]}))
                    fast_items = sorted(
                        all_items, key=lambda it: (len(band_choices[it]), it))
                    _approx_span: dict[str, tuple[int, int]] = {}
                    for _item in all_items:
                        _xs = [_row_block_x[_nid] for _nid in item_node_sets[_item]]
                        _xes = [_row_block_x[_nid] + width_by_node[_nid]
                                for _nid in item_node_sets[_item]]
                        _approx_span[_item] = (min(_xs), max(_xes))

                    def try_fast_assignment(
                        band_map: dict[str, tuple[int, int | None]],
                        rows: int = rows,
                        row_orders: list[list[str]] = row_orders,
                        row_of: dict[str, int] = row_of,
                        row_off: list[int] = row_off,
                        band_rows: list[list[int]] = band_rows,
                        _wrapped: str | None = wrapped_item,
                    ) -> None:
                        nonlocal best_grid
                        block_x: dict[str, int] = {}
                        for r in range(rows):
                            cx = 0
                            for nid in row_orders[r]:
                                block_x[nid] = cx
                                cx += width_by_node[nid]
                        drop_xs: dict[str, list[int]] = defaultdict(list)
                        pick_xs: dict[str, list[int]] = defaultdict(list)
                        for nid in nodes:
                            Wn = W_by_node[nid]
                            count = nodes[nid].machines
                            by_side: dict[str, list[tuple[str, str, int]]] = {
                                "top": [], "bottom": []}
                            for item in sorted(input_stream_flow[nid]):
                                band_y = band_map[item][0]
                                edge_info = item_side_dist(nid, band_y, item)
                                if edge_info is None:
                                    return
                                side, dist = edge_info
                                n_arms = arm_count_for(nid, "input", item, dist)
                                by_side[side].extend(
                                    [("input", item, dist)] * n_arms)
                            for out_item in sorted(output_stream_flow[nid]):
                                band_y = band_map[out_item][0]
                                edge_info = item_side_dist(nid, band_y, out_item)
                                if edge_info is None:
                                    return
                                side, dist = edge_info
                                if out_item in direct_chest_items and dist != 1:
                                    return
                                n_arms = (1 if out_item in direct_chest_items
                                          else arm_count_for(
                                              nid, "output", out_item, dist))
                                by_side[side].extend(
                                    [("output", out_item, dist)] * n_arms)
                            used_offsets: dict[str, list[int]] = {"top": [], "bottom": []}
                            for side in ("top", "bottom"):
                                arms = by_side[side]
                                if len(arms) > side_caps[nid][side]:
                                    return
                                arms.sort(key=lambda a: (
                                    0 if a[0] == "output" else 1, a[1], a[2]))
                                offs = grid_side_offsets(nid, side, len(arms))
                                used_offsets[side].extend(offs)
                                for off, (role, item, _dist) in zip(
                                        offs, arms, strict=True):
                                    for k in range(count):
                                        x = block_x[nid] + k * Wn + off
                                        (drop_xs if role == "output"
                                         else pick_xs)[item].append(x)
                            if grid_fluid_ports(nid, used_offsets) is None:
                                return
                        intervals: dict[str, tuple[int, int, int]] = {}
                        belt_items_fast = [
                            it for it in all_items
                            if it not in direct_chest_items]
                        for item in belt_items_fast:
                            band_y = band_map[item][0]
                            drops = drop_xs.get(item, [])
                            picks = pick_xs.get(item, [])
                            if item in produced_item_set:
                                if not drops:
                                    return
                                start = min(drops)
                                if picks and min(picks) < start:
                                    return
                                end = max(picks + drops)
                            else:
                                if not picks:
                                    return
                                start, end = min(picks), max(picks)
                            if end < start:
                                return
                            intervals[item] = (band_y, start, end)
                        conflicts: list[tuple[str, str]] = []
                        for i, a in enumerate(belt_items_fast):
                            ra, sa, ea = intervals[a]
                            for b in belt_items_fast[i + 1:]:
                                rb, sb, eb = intervals[b]
                                if ra == rb and sa <= eb and sb <= ea:
                                    conflicts.append((a, b))
                        supplied_lane_items = [
                            it for it in all_items
                            if band_map[it][1] is None]
                        lane_map: dict[str, int] = {
                            it: int(band_map[it][1])  # type: ignore[arg-type]
                            for it in all_items if band_map[it][1] is not None}

                        def check_conflicts(extra_item: str | None = None) -> bool:
                            for a, b in conflicts:
                                la = lane_map.get(a)
                                lb = lane_map.get(b)
                                if la is not None and lb is not None and la == lb:
                                    return False
                            return True

                        if not check_conflicts():
                            return

                        def assign_lanes(idx: int) -> None:
                            nonlocal best_grid
                            if idx == len(supplied_lane_items):
                                assign = {
                                    it: (band_map[it][0], lane_map[it])
                                    for it in all_items}
                                result = refine_direct_offsets(
                                    evaluate_grid(
                                        row_of, rows, row_orders, row_off,
                                        band_rows, assign,
                                        wrapped_item=_wrapped),
                                    assign)
                                if result is not None:
                                    if best_grid is None or result[0] < best_grid[0]:
                                        best_grid = result
                                return
                            item = supplied_lane_items[idx]
                            for lane in (0, 1):
                                lane_map[item] = lane
                                if check_conflicts():
                                    assign_lanes(idx + 1)
                            lane_map.pop(item, None)

                        assign_lanes(0)

                    # Deterministic beam over item band rows: keeps the most
                    # balanced arm allocations instead of enumerating every
                    # row combination of large DAGs.
                    beam_width = (
                        4096 if ((rows == 1 and direct_chest_items)
                                or mixed_height) else 160)
                    beam: list[tuple[
                        dict[str, tuple[int, int | None]],
                        dict[str, dict[str, int]],
                        tuple[tuple[int, ...], ...]]] = [
                        ({}, {nid: {"top": 0, "bottom": 0} for nid in nodes}, ())]
                    for item in fast_items:
                        next_beam: list[tuple[
                            dict[str, tuple[int, int | None]],
                            dict[str, dict[str, int]],
                            tuple[tuple[int, ...], ...]]] = []
                        for bmap, bused, bkey in beam:
                            for band_y, lane in band_choices[item]:
                                touched: list[tuple[str, str, int]] = []
                                ok = True
                                prod_nid = item_producers.get(item)
                                if prod_nid is not None:
                                    edge_info = item_side_dist(
                                        prod_nid, band_y, item)
                                    if edge_info is None:
                                        continue
                                    side, dist = edge_info
                                    n_arms = (1 if item in direct_chest_items
                                              else arm_count_for(
                                                  prod_nid, "output", item, dist))
                                    if bused[prod_nid][side] + n_arms > side_caps[prod_nid][side]:
                                        ok = False
                                    else:
                                        touched.append((prod_nid, side, n_arms))
                                if ok:
                                    for nid in nodes:
                                        if item in input_stream_flow[nid]:
                                            edge_info = item_side_dist(
                                                nid, band_y, item)
                                            if edge_info is None:
                                                ok = False
                                                break
                                            side, dist = edge_info
                                            n_arms = arm_count_for(
                                                nid, "input", item, dist)
                                            if bused[nid][side] + n_arms > side_caps[nid][side]:
                                                ok = False
                                                break
                                            touched.append((nid, side, n_arms))
                                if not ok:
                                    continue
                                nbmap = dict(bmap)
                                nbmap[item] = (band_y, lane)
                                nbused = {nid: dict(vals) for nid, vals in bused.items()}
                                for nid, side, n_arms in touched:
                                    nbused[nid][side] += n_arms
                                next_beam.append((nbmap, nbused, bkey + ((band_y,),)))
                        if not next_beam:
                            beam = []
                            break
                        # Balance arm usage across both machine edges and
                        # prefer fewer far-lane arms; stable tie on choices.
                        def beam_score(entry, fast_items=fast_items,
                                       _approx_span=_approx_span,
                                       _rows: int = rows,
                                       _rblock: dict[str, int] = _row_block_x):
                            bm, used, _key = entry
                            bal = 0
                            total = 0
                            for nid in nodes:
                                for side in ("top", "bottom"):
                                    uval = used[nid][side]
                                    total += uval
                                    bal += uval * uval
                            fixed = [(it, bm[it][0], bm[it][1])
                                     for it in bm if it in produced_item_set
                                     and it not in direct_chest_items]
                            conflict = 0
                            for i, (ia, ba, la) in enumerate(fixed):
                                sa0, sa1 = _approx_span[ia]
                                for ib, bb, lb in fixed[i + 1:]:
                                    if ba != bb:
                                        continue
                                    sb0, sb1 = _approx_span[ib]
                                    if sa0 <= sb1 and sb0 <= sa1 and la == lb:
                                        conflict += 1
                            if direct_chest_items:
                                product_long = 0
                                for it, (by, _ln) in bm.items():
                                    pn = item_producers.get(it)
                                    if pn is None:
                                        continue
                                    ei = item_side_dist(pn, by, it)
                                    if (ei is not None and ei[1] == 2
                                            and stream_real.get(it, it) in plan.products):
                                        product_long += 1
                                hard_lane = 0
                                for it, (by, ln) in bm.items():
                                    if ln is not None:
                                        continue
                                    sp0, sp1 = _approx_span[it]
                                    blocked_lanes: set[int] = set()
                                    for pit, (pby, pln) in bm.items():
                                        if (pit in direct_chest_items
                                                or pit not in produced_item_set
                                                or pln is None or pby != by):
                                            continue
                                        q0, q1 = _approx_span[pit]
                                        if sp0 <= q1 and q0 <= sp1:
                                            blocked_lanes.add(int(pln))
                                    if len(blocked_lanes) >= 2:
                                        hard_lane += 1
                                direct_conf = 0
                                gap_conf = 0
                                _belt_cands = [
                                    (_it, _by)
                                    for _it, (_by, _ln) in bm.items()
                                    if _it not in direct_chest_items]
                                if _rows == 1:
                                    for _it, (_by, _ln) in bm.items():
                                        if _it not in direct_chest_items:
                                            continue
                                        _pn = item_producers.get(_it)
                                        if _pn is None:
                                            continue
                                        _tx = _rblock[_pn]
                                        for _oit, (_oby, _oln) in bm.items():
                                            if _oit in direct_chest_items or _oby != _by:
                                                continue
                                            _o0, _o1 = _approx_span[_oit]
                                            if _o0 <= _tx < _o1:
                                                direct_conf += 1
                                    for _i, (_it, _by) in enumerate(_belt_cands):
                                        _a0, _a1 = _approx_span[_it]
                                        for _oit, _oby in _belt_cands[_i + 1:]:
                                            if _oby != _by:
                                                continue
                                            _b0, _b1 = _approx_span[_oit]
                                            if _a1 <= _b0 and _b0 - _a1 <= 1:
                                                gap_conf += 1
                                            elif _b1 <= _a0 and _a0 - _b1 <= 1:
                                                gap_conf += 1
                                return (conflict, direct_conf, gap_conf,
                                        hard_lane, product_long, bal, total,
                                        tuple((it, bm.get(it))
                                              for it in fast_items if it in bm))
                            return (conflict, bal, total,
                                    tuple((it, bm.get(it))
                                          for it in fast_items if it in bm))
                        next_beam.sort(key=beam_score)
                        dedup_beam = []
                        seen_keys = set()
                        for entry in next_beam:
                            dedup_key = tuple((it, entry[0][it]) for it in fast_items
                                              if it in entry[0])
                            if dedup_key in seen_keys:
                                continue
                            seen_keys.add(dedup_key)
                            dedup_beam.append(entry)
                            if len(dedup_beam) >= beam_width:
                                break
                        beam = dedup_beam
                        if best_grid is not None and lb > best_grid[0][0]:
                            beam = []
                            break
                    for bmap, _bused, _bkey in beam:
                        try_fast_assignment(bmap)
                    continue

                assign_map: dict[str, tuple[int, int]] = {}

                def assign_items(
                    idx: int,
                    order_items: list[str] = order_items,
                    item_options: dict[str, list[tuple[int, int]]] = item_options,
                    assign_map: dict[str, tuple[int, int]] = assign_map,
                    used_arms: dict[str, dict[str, int]] = used_arms,
                    row_of: dict[str, int] = row_of,
                    rows: int = rows,
                    row_orders: list[list[str]] = row_orders,
                    row_off: list[int] = row_off,
                    band_rows: list[list[int]] = band_rows,
                    _wrapped: str | None = wrapped_item,
                ) -> None:
                    nonlocal best_grid
                    if idx == len(order_items):
                        result = refine_direct_offsets(
                            evaluate_grid(row_of, rows, row_orders, row_off,
                                          band_rows, assign_map,
                                          wrapped_item=_wrapped),
                            assign_map)
                        if result is not None:
                            if best_grid is None or result[0] < best_grid[0]:
                                best_grid = result
                        return
                    item = order_items[idx]
                    for band_y, lane in item_options[item]:
                        touched: list[tuple[str, str, int]] = []
                        ok = True
                        prod_nid = item_producers.get(item)
                        if prod_nid is not None:
                            edge_info = item_side_dist(prod_nid, band_y, item)
                            if edge_info is None:
                                continue
                            side, dist = edge_info
                            n_arms = (1 if item in direct_chest_items
                                      else arm_count_for(
                                          prod_nid, "output", item, dist))
                            if used_arms[prod_nid][side] + n_arms > side_caps[prod_nid][side]:
                                ok = False
                            else:
                                touched.append((prod_nid, side, n_arms))
                        if ok:
                            for nid in nodes:
                                if item in input_stream_flow[nid]:
                                    edge_info = item_side_dist(nid, band_y, item)
                                    if edge_info is None:
                                        ok = False
                                        break
                                    side, dist = edge_info
                                    n_arms = arm_count_for(nid, "input", item, dist)
                                    if used_arms[nid][side] + n_arms > side_caps[nid][side]:
                                        ok = False
                                        break
                                    touched.append((nid, side, n_arms))
                        if not ok:
                            continue
                        for nid, side, n_arms in touched:
                            used_arms[nid][side] += n_arms
                        assign_map[item] = (band_y, lane)
                        assign_items(idx + 1)
                        assign_map.pop(item, None)
                        for nid, side, n_arms in touched:
                            used_arms[nid][side] -= n_arms

                assign_items(0)

    if best_grid is None:
        raise UnsupportedCompactPlanError(
            "no feasible compact grid packing for eligible DAG "
            f"({len(nodes)} nodes, {sum(n.machines for n in plan.nodes)} machines, "
            f"{len(all_items)} items)")
    result = best_grid[1]
    if aux_info:
        merged_nodes = dict(result.nodes)
        merged_nodes.update(aux_info)
        result = CompactPlan(
            kind=result.kind,
            per=per,
            nodes=merged_nodes,
            order=list(result.order) + sorted(aux_info),
            item_lanes=result.item_lanes,
        )
    return result


def compact_plan_eligible(plan: Plan, reg: Registry, cfg: Config,
                          rate: float) -> tuple[bool, str]:
    """Return whether the compact lane-chain planner owns this plan.

    Eligibility covers physical/configuration limits only: a small DAG
    (1+ nodes, at most 24 machines, or up to 96 for large item DAGs), classic
    lane-chain placement settings,
    a positive fast inserter rate, long-handed availability and backpressure
    products used by demand throttling.  Fluid recipes are owned by the grid
    planner when expressible and otherwise fall back to legacy templates.
    """
    if cfg.place.compact_ports:
        return False, "compact_ports geometry keeps legacy compact templates"
    if cfg.place.gap < 2:
        return False, f"placement gap {cfg.place.gap} is below 2"
    if len(plan.nodes) < 1:
        return False, "plan has no production nodes"
    item_types: set[str] = {
        it for it in plan.supplied if it not in reg.fluids}
    for node in plan.nodes:
        recipe = reg.recipes[node.recipe]
        for ing in recipe.ingredients:
            if ing.type == "item" and ing.name not in reg.fluids:
                item_types.add(ing.name)
        for res in recipe.results:
            if res.type == "item" and res.name not in reg.fluids:
                item_types.add(res.name)
    machine_limit = 96 if len(item_types) > 16 else 24
    total_machines = sum(node.machines for node in plan.nodes)
    if total_machines > machine_limit:
        return False, (
            f"plan has {total_machines} machines "
            f"(compact limit is {machine_limit})")
    if is_multitype(cfg):
        try:
            validate_inserter_config(cfg, reg)
        except InserterSelectionError as exc:
            return False, str(exc)
        if not near_types(cfg, reg):
            return False, (
                "tiers.inserter_types: no permitted reach-1 inserter type "
                "for near lanes")
    elif LONG_HANDED_INSERTER not in reg.inserters:
        return False, f"no {LONG_HANDED_INSERTER!r} in registry for compact far-lane templates"
    if rate <= 0:
        return False, "inserter rate is not positive"
    if len(plan.products) < 1:
        return False, "plan has no target products"
    bad_modes = sorted(item for item, mode in plan.surplus_mode.items()
                       if mode != "backpressure")
    if bad_modes:
        return False, (
            f"non-backpressure surplus mode for {bad_modes[0]!r} "
            f"({plan.surplus_mode[bad_modes[0]]})")
    return True, ""


def plan_compact_chain(plan: Plan, reg: Registry, cfg: Config,
                       rate: float) -> CompactPlan:
    """Plan one compact chain via deterministic pair -> line -> general cascade.

    Pair-chain and line strategies are fast specializations for their preferred
    shapes; the general packing solver handles every remaining eligible DAG
    (including 2-node chains) and raises UnsupportedCompactPlanError with a
    concrete reason when physical limits cannot be satisfied.
    """
    eligible, reason = compact_plan_eligible(plan, reg, cfg, rate)
    if not eligible:
        raise UnsupportedCompactPlanError(
            f"compact lane-chain planner is not applicable: {reason}")
    node_heights = {
        reg.machines[node.machine].height for node in plan.nodes}
    if len(node_heights) > 1:
        return _lane_grid_plan(plan, reg, cfg, rate)
    paired = _lane_chain_plan(plan, reg, cfg, rate)
    if paired is not None:
        info, per, order = paired
        return CompactPlan(kind="chain", per=per, nodes=info, order=order)
    line = _lane_line_plan(plan, reg, cfg, rate)
    if line is not None:
        return CompactPlan(kind="line", per=line["per"], nodes=line["nodes"],
                           order=line["order"])
    total_machines = sum(node.machines for node in plan.nodes)
    total_width = sum(node.machines * reg.machines[node.machine].width
                      for node in plan.nodes)
    if total_machines > 8 or total_width > 24 or len(plan.nodes) >= 5:
        return _lane_grid_plan(plan, reg, cfg, rate)
    result = _lane_general_plan(plan, reg, cfg, rate)
    if result is None:
        raise UnsupportedCompactPlanError(
            "general compact solver returned no plan for an eligible DAG")
    return result
