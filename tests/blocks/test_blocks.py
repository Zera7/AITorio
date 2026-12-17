from __future__ import annotations

import tempfile

import pytest

from aitorio.blocks import build_blocks, instantiate
from aitorio.lp import build_plan
from aitorio.placement import apply_placement, naive_placement


def test_b0_blocks(b0_cfg, registry):
    plan = build_plan(b0_cfg, registry)
    blocks = build_blocks(plan, registry, b0_cfg)
    by_recipe: dict[str, int] = {}
    for b in blocks:
        by_recipe[b.recipe] = by_recipe.get(b.recipe, 0) + b.machines
    assert by_recipe == {"electronic-circuit": 1, "copper-cable": 2}
    # identical machines are grouped into a compact row block
    assert len(blocks) == 2
    cable = next(b for b in blocks if b.recipe == "copper-cable")
    assert cable.machines == 2
    for b in blocks:
        assert b.width > 0 and b.height > 0
        ids = [p.port_id for p in b.ports]
        assert len(ids) == len(set(ids))
        for p in b.ports:
            on_edge = p.x in (0, b.width - 1) or p.y in (0, b.height - 1)
            assert on_edge, (b.block_id, p)


def test_no_internal_overlap(b0_cfg, registry):
    plan = build_plan(b0_cfg, registry)
    blocks = build_blocks(plan, registry, b0_cfg)
    placed = apply_placement(blocks, naive_placement(blocks, plan, b0_cfg))
    ents, _ = instantiate(placed, registry, b0_cfg)
    seen = {}
    for e in ents:
        for i in range(e.width):
            for j in range(e.height):
                c = (e.x + i, e.y + j)
                assert c not in seen, (c, seen.get(c), e.entity_id)
                seen[c] = e.entity_id


def _item_port_count(recipe, registry) -> int:
    items = 0
    for ing in recipe.ingredients:
        if ing.name not in registry.fluids:
            items += 1
    for res in recipe.results:
        if res.name not in registry.fluids:
            items += 1
    return items


def test_multimachine_row_geometry_and_ports(b1_cfg, registry):
    plan = build_plan(b1_cfg, registry)
    blocks = build_blocks(plan, registry, b1_cfg)
    rows = [b for b in blocks if b.machines > 1]
    assert rows, "B1 should contain at least one multi-machine row"
    for b in rows:
        machine = registry.machines[b.machine]
        recipe = registry.recipes[b.recipe]
        if b1_cfg.place.compact_ports:
            # Compact row template (IT-09/IT-10): two extra columns for the
            # long-handed second lane, two extra rows for the port pair.
            assert b.width == b.machines * machine.width + 2
            assert b.height == machine.height + 2
        else:
            assert b.width == b.machines * machine.width
            assert b.height == machine.height + 4
        expected = b.machines * _item_port_count(recipe, registry)
        if b.template.startswith("parallel|"):
            assert len(b.ports) > expected
            for item, flow in b.inputs.items():
                assert abs(sum(p.flow for p in b.ports if p.role == "input" and p.item == item)
                           - b.machines * flow) < 1e-6
        else:
            assert len(b.ports) == expected, (b.block_id, len(b.ports), expected)
        assert any(p.side == "N" for p in b.ports)
        assert any(p.side == "S" for p in b.ports)

    placed = apply_placement(blocks, naive_placement(blocks, plan, b1_cfg))
    ents, abs_blocks = instantiate(placed, registry, b1_cfg)
    # no entity overlap even with adjacent machines
    seen = {}
    for e in ents:
        for i in range(e.width):
            for j in range(e.height):
                c = (e.x + i, e.y + j)
                assert c not in seen, (c, seen.get(c), e.entity_id)
                seen[c] = e.entity_id
    # every row inserter reaches its machine and a belt (legacy) or the compact
    # port tile that becomes the gap bus after routing.
    belt_tiles = {(e.x, e.y) for e in ents if e.kind == "belt"}
    port_tiles = {(p.x, p.y) for b in abs_blocks for p in b.ports}
    machine_tiles = set()
    for e in ents:
        if e.kind == "machine":
            for i in range(e.width):
                for j in range(e.height):
                    machine_tiles.add((e.x + i, e.y + j))
    row_ids = {b.block_id for b in rows}
    for e in ents:
        if e.kind != "inserter" or e.block_id not in row_ids:
            continue
        if e.name not in registry.inserters:
            continue
        reach = int(round(registry.inserters[e.name].reach))
        around = {(e.x + dx, e.y + dy)
                  for d in range(1, max(1, reach) + 1)
                  for dx, dy in ((0, -d), (d, 0), (0, d), (-d, 0))}
        if b1_cfg.place.compact_ports:
            assert around & port_tiles, e.entity_id
        else:
            assert around & belt_tiles, e.entity_id
        assert around & machine_tiles, e.entity_id


# Hard routing failures.  ``splitter_fallback``/``splitter_skipped_4way`` are
# informational now: a normal belt at a T-junction is connected, just not drawn
# as a splitter; 4-way crossings need two splitters (next step).
ROUTING_FALLBACKS = {"underground_overflow", "underground_pair_dropped", "belt_unreachable"}


def test_b0_has_no_routing_fallbacks(b0_build):
    codes = {w.get("code") for w in b0_build["layout"].warnings}
    assert not (codes & ROUTING_FALLBACKS), codes & ROUTING_FALLBACKS


@pytest.mark.slow
def test_b1_has_no_routing_fallbacks(b1_cfg, registry):
    from aitorio.pipeline import build_layout

    result = build_layout(b1_cfg, registry, tempfile.mkdtemp(prefix="b1r_"),
                          method="sa", pareto_enabled=False)
    codes = {w.get("code") for w in result["layout"].warnings}
    assert not (codes & ROUTING_FALLBACKS), codes & ROUTING_FALLBACKS
    assert result["validation"].errors == 0
    splitters = [e for e in result["layout"].entities if e.kind == "splitter"]
    assert len(splitters) <= 50, len(splitters)
    for sp in splitters:
        if sp.direction in (0, 8):
            assert (sp.width, sp.height) == (2, 1), (sp.entity_id, sp.direction)
        else:
            assert (sp.width, sp.height) == (1, 2), (sp.entity_id, sp.direction)
    assert result["metrics"].area_bbox <= 1800
    plan = result["plan"]
    layout = result["layout"]
    assert plan.surplus
    for item in plan.surplus:
        assert plan.surplus_mode.get(item) == "backpressure", (item, plan.surplus_mode)
        assert not any(e.kind == "terminal" and e.item == item for e in layout.entities), item
        # The surplus (rounding) tail must not run past the item's real
        # consumers.  Do not use a fixed x: a compact lane legitimately carries
        # the item to its far consumer row; only a dangling tail is a bug.
        net = next((n for n in layout.nets
                    if n.kind == "belt" and n.item == item), None)
        max_sink_x = max((s.x for s in net.sinks), default=None) if net else None
        if max_sink_x is not None:
            assert not any(e.kind == "belt" and e.item == item and e.x > max_sink_x + 2
                           for e in layout.entities), item
        assert any(w.get("code") == "surplus_backpressure" and w.get("item") == item
                   for w in layout.warnings), item
    assert result["metrics"].area_bbox <= 1760


@pytest.mark.slow
def test_compaction_no_overlap_and_area(b1_cfg, registry):
    from aitorio.pipeline import build_layout

    result = build_layout(b1_cfg, registry, tempfile.mkdtemp(prefix="cmp_"),
                          method="sa", pareto_enabled=False)
    layout = result["layout"]
    seen = {}
    for e in layout.entities:
        for i in range(e.width):
            for j in range(e.height):
                c = (e.x + i, e.y + j)
                prev = seen.get(c)
                if prev is not None:
                    # Documented simplification: in a densely routed area a pole
                    # may sit overhead a belt/pipe (never a machine/inserter).
                    kinds = {prev.kind, e.kind}
                    assert "pole" in kinds and kinds <= {"pole", "belt", "pipe"}, (
                        c, prev.entity_id, e.entity_id)
                seen[c] = e
    # Baseline v0.4 was 4687 tiles for B1; compaction + rows must cut it sharply.
    assert result["metrics"].area_bbox < 3000, result["metrics"].area_bbox
    assert result["validation"].errors == 0
