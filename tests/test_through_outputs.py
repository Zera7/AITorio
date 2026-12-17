from __future__ import annotations

import tempfile

import pytest

from aitorio.config import Config
from aitorio.model import (
    BeltTier,
    BlockInstance,
    Entity,
    Layout,
    Net,
    Plan,
    Port,
    Registry,
)
from aitorio.routing import fold_through_outputs
from aitorio.validate import validate_layout

ITEM = "iron-plate"
NET = f"net:{ITEM}"


def _cfg(**place) -> Config:
    return Config(targets={ITEM: 1.0}, place=place)


def _reg() -> Registry:
    reg = Registry()
    reg.belts["transport-belt"] = BeltTier(
        name="transport-belt", items_per_s=15.0, underground_max=4)
    return reg


def _belt(x: int, y: int, direction: int, *, role: str | None = None,
          net_id: str = NET, item: str = ITEM, name: str = "transport-belt") -> Entity:
    extra = {"role": role} if role else {}
    return Entity(entity_id=f"belt:{item}:{x}:{y}", name=name, kind="belt",
                  x=x, y=y, direction=direction, item=item, net_id=net_id,
                  extra=extra)


def _blocks() -> list[BlockInstance]:
    ports = [
        Port(port_id=f"out_{x}", side="S", x=x, y=10, direction=8, kind="item",
             item=ITEM, role="output", through=True, flow=1.0)
        for x in (1, 4)
    ]
    return [BlockInstance(block_id="blk", recipe="r", machine="m", template="t",
                          x=0, y=0, width=6, height=1, machines=2, ports=ports)]


def _world(*, rate: float = 1.0):
    """Two producer ports at y=10, a straight E bus at y=11 and an end turn."""
    entities = [
        _belt(1, 10, 8, role="output_stub"),
        _belt(4, 10, 8, role="output_stub"),
        _belt(1, 11, 4),
        _belt(2, 11, 4),
        _belt(3, 11, 4),
        _belt(4, 11, 4),
        _belt(5, 11, 0),   # end turn into the riser
        _belt(5, 10, 0),   # riser already in the port row (outside the span)
    ]
    net = Net(net_id=NET, kind="belt", item=ITEM, rate=rate, capacity=15.0,
              tiles=[[e.x, e.y] for e in entities])
    return entities, [net], _blocks()


def test_through_output_folds_stub_into_port_row():
    entities, nets, blocks = _world()
    before = len(entities)
    entities, warnings = fold_through_outputs(entities, nets, blocks, _cfg(through_outputs="auto"), _reg())

    at = {(e.x, e.y): e for e in entities}
    assert not any((e.extra or {}).get("role") == "output_stub" for e in entities)
    # Port tiles are now the bus: straight along the row, flagged as through.
    for x in (1, 4):
        e = at[(x, 10)]
        assert e.kind == "belt" and e.direction == 4
        assert (e.extra or {}).get("through") is True
        assert (e.extra or {}).get("role") == "through_output"
    assert at[(2, 10)].direction == 4 and at[(3, 10)].direction == 4
    # The old bus row and the bypassed end turn are gone.
    assert (1, 11) not in at and (4, 11) not in at
    assert (5, 11) not in at
    assert (5, 10) in at  # riser stays and now feeds from the shifted row
    assert len(entities) == before - 3  # two stubs + one end turn
    assert all(p.through for b in blocks for p in b.ports)
    # Net tiles follow the shifted bus.
    assert [1, 10] in nets[0].tiles and [1, 11] not in nets[0].tiles
    assert any(w["code"] == "through_output" for w in warnings)


def test_through_output_mixed_row_falls_back_to_stub():
    entities, nets, blocks = _world()
    # A foreign belt crosses the port row between the two ports.
    entities.append(_belt(2, 10, 4, net_id="net:copper-plate", item="copper-plate"))
    before = {(e.x, e.y): e.direction for e in entities}
    entities, _warnings = fold_through_outputs(entities, nets, blocks, _cfg(through_outputs="auto"), _reg())
    after = {(e.x, e.y): e.direction for e in entities}
    assert before == after
    assert any((e.extra or {}).get("role") == "output_stub" for e in entities)
    assert not any(p.through for b in blocks for p in b.ports)


def test_through_output_splitter_in_bus_row_falls_back():
    entities, nets, blocks = _world()
    entities.append(Entity(entity_id="splitter:test", name="splitter", kind="splitter",
                           x=2, y=11, width=2, height=1, direction=4,
                           item=ITEM, net_id=NET))
    entities, _warnings = fold_through_outputs(entities, nets, blocks, _cfg(through_outputs="auto"), _reg())
    assert any((e.extra or {}).get("role") == "output_stub" for e in entities)
    assert not any(p.through for b in blocks for p in b.ports)


def test_through_output_rate_exceeded_keeps_stub():
    entities, nets, blocks = _world(rate=10.0)  # 10/s > 0.48 * 15/s
    entities, warnings = fold_through_outputs(entities, nets, blocks, _cfg(through_outputs="auto"), _reg())
    assert any((e.extra or {}).get("role") == "output_stub" for e in entities)
    assert any(w["code"] == "through_output_rate_exceeded" for w in warnings)
    assert not any(p.through for b in blocks for p in b.ports)


def test_through_output_off_does_nothing():
    entities, nets, blocks = _world()
    before = [(e.entity_id, e.direction) for e in entities]
    entities, warnings = fold_through_outputs(entities, nets, blocks, _cfg(), _reg())
    assert [(e.entity_id, e.direction) for e in entities] == before
    assert warnings == []


def _subrun_world(*, occupied_end: bool = False, bridge: bool = False):
    """Two ports on y=10, an E run x=1..5 and a south branch at x=6.

    The straight run extends one tile past the last port (x=5) and ends in a
    side-load into ``(6,11) S``; the fold must place ``(6,10) S`` and keep the
    branch.  ``bridge`` adds a left branch at x=0 so the run is the only link
    between the two sides (connectivity guard must reject the fold).
    """
    entities = [
        _belt(1, 10, 8, role="output_stub"),
        _belt(4, 10, 8, role="output_stub"),
        _belt(1, 11, 4), _belt(2, 11, 4), _belt(3, 11, 4),
        _belt(4, 11, 4), _belt(5, 11, 4),
        _belt(6, 11, 8),   # south branch / side-load end
        _belt(6, 12, 8),
    ]
    if occupied_end:
        entities.append(_belt(6, 10, 8))       # end-turn tile already taken
    if bridge:
        entities.append(_belt(0, 11, 8))       # left branch fed by the run only
        entities.append(_belt(0, 12, 8))
    net = Net(net_id=NET, kind="belt", item=ITEM, rate=1.0, capacity=15.0,
              tiles=[[e.x, e.y] for e in entities])
    return entities, [net], _blocks()


def test_through_output_subrun_with_south_end_turn():
    entities, nets, blocks = _subrun_world()
    entities, warnings = fold_through_outputs(entities, nets, blocks, _cfg(through_outputs="auto"), _reg())
    at = {(e.x, e.y): e for e in entities}
    assert not any((e.extra or {}).get("role") == "output_stub" for e in entities)
    for x in (1, 4):
        assert at[(x, 10)].direction == 4
        assert (at[(x, 10)].extra or {}).get("through") is True
    # The run is shifted one row up, including the gap tile x=5.
    assert at[(5, 10)].direction == 4
    # Side-load connector into the existing south branch.
    assert at[(6, 10)].direction == 8
    assert at[(6, 11)].direction == 8
    assert (1, 11) not in at and (5, 11) not in at
    assert any(w["code"] == "through_output" and w.get("ports") == 2 for w in warnings)


def test_through_output_occupied_end_turn_falls_back():
    entities, nets, blocks = _subrun_world(occupied_end=True)
    before = {(e.x, e.y): e.direction for e in entities}
    entities, warnings = fold_through_outputs(entities, nets, blocks, _cfg(through_outputs="auto"), _reg())
    after = {(e.x, e.y): e.direction for e in entities}
    assert before == after
    assert any((e.extra or {}).get("role") == "output_stub" for e in entities)
    assert any(w["code"] == "through_output_fallback" and "end turn" in w["reason"]
               for w in warnings)


def test_through_output_bridge_guard_keeps_stubs():
    entities, nets, blocks = _subrun_world(bridge=True)
    entities, warnings = fold_through_outputs(entities, nets, blocks, _cfg(through_outputs="auto"), _reg())
    assert any((e.extra or {}).get("role") == "output_stub" for e in entities)
    assert any("would split" in w["reason"] for w in warnings
               if w["code"] == "through_output_fallback")


def _validate_one(belt: Entity | None):
    blocks = _blocks()[:1]
    blocks[0].ports = blocks[0].ports[:1]
    ents = [belt] if belt is not None else []
    layout = Layout(entities=ents, blocks=blocks,
                    nets=[Net(net_id=NET, kind="belt", item=ITEM)])
    return validate_layout(layout, Plan(), blocks, _reg())


def test_validation_no_belt_error():
    rep = _validate_one(None)
    codes = {i.code for i in rep.issues if i.severity == "error"}
    assert "through_output_no_belt" in codes


def test_validation_wrong_direction_error():
    rep = _validate_one(_belt(1, 10, 8))  # points back at the machine
    codes = {i.code for i in rep.issues if i.severity == "error"}
    assert "through_output_wrong_direction" in codes


def test_validation_item_mix_error():
    rep = _validate_one(_belt(1, 10, 4, net_id="net:copper-plate", item="copper-plate"))
    codes = {i.code for i in rep.issues if i.severity == "error"}
    assert "through_output_item_mix" in codes


def test_validation_accepts_through_belt():
    rep = _validate_one(_belt(1, 10, 4))
    codes = {i.code for i in rep.issues if i.severity == "error"}
    assert not (codes & {"through_output_no_belt", "through_output_item_mix",
                         "through_output_wrong_direction"})
    assert any(i.code == "through_output" and i.severity == "info" for i in rep.issues)


def _stub_count(layout) -> int:
    return sum(1 for e in layout.entities
               if e.kind == "belt" and (e.extra or {}).get("role") == "output_stub")


def _through_count(layout) -> int:
    return sum(1 for e in layout.entities
               if e.kind == "belt" and (e.extra or {}).get("through"))


@pytest.mark.slow
def test_b1_through_output_saves_belt_tiles(registry, b1_cfg):
    from aitorio.pipeline import build_layout

    result = build_layout(b1_cfg, registry, tempfile.mkdtemp(prefix="b1through_"),
                          method="sa", pareto_enabled=False)
    rep = result["validation"]
    met = result["metrics"]
    assert b1_cfg.place.through_outputs == "auto"
    assert rep.errors == 0, [i.message for i in rep.issues if i.severity == "error"]
    assert rep.warnings == 0, [i.message for i in rep.issues if i.severity == "warning"]
    assert _stub_count(result["layout"]) < 30
    assert _through_count(result["layout"]) > 0
    assert met.output_direct_drops == _through_count(result["layout"])
    assert met.belt_tiles < 572
    assert met.area_bbox <= 1568


@pytest.mark.slow
def test_b2_through_output_does_not_worsen_errors(registry):
    from pathlib import Path

    from aitorio.config import load_config
    from aitorio.pipeline import build_layout
    if "chemical-science-pack" not in registry.recipes:
        pytest.skip("fixture registry has no B2 recipes; B2 is checked via the real registry")
    cfg = load_config(Path(__file__).resolve().parents[1] / "configs" / "B2.yaml")
    result = build_layout(cfg, registry, tempfile.mkdtemp(prefix="b2through_"),
                          method="sa", pareto_enabled=False)
    assert _stub_count(result["layout"]) < 39
    assert result["validation"].errors <= 9
    assert result["metrics"].area_bbox <= 5329


def test_b0_through_outputs_stay_off(b0_build):
    # Parallel arms share fixed feed/drain belts within each machine block.
    assert b0_build["metrics"].area_bbox == 220
    assert b0_build["validation"].errors == 0
    assert b0_build["validation"].warnings == 0
    assert _through_count(b0_build["layout"]) == 0
    assert _stub_count(b0_build["layout"]) == 8
