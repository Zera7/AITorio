from __future__ import annotations

from aitorio.model import Entity
from aitorio.validate import validate_layout


def test_b0_valid(b0_build):
    rep = b0_build["validation"]
    assert rep.status == "pass"
    assert rep.errors == 0
    assert rep.warnings == 0


def test_issue_russian_messages(b0_build):
    rep = b0_build["validation"]
    assert rep.issues
    assert all(i.message_ru for i in rep.issues)
    assert any("Излишек" in (i.message_ru or "") for i in rep.issues)


def test_overlap_detected(b0_build):
    layout = b0_build["layout"].model_copy(deep=True)
    m = next(e for e in layout.entities if e.kind == "machine")
    layout.entities.append(Entity(entity_id="dup", name=m.name, kind="machine", x=m.x, y=m.y,
                                  width=m.width, height=m.height, recipe=m.recipe, electric=True))
    rep = validate_layout(layout, b0_build["plan"], b0_build["blocks"], b0_build["registry"])
    assert rep.errors >= 1
    assert any(i.code == "overlap" for i in rep.issues)


def test_capacity_detected(b0_build):
    layout = b0_build["layout"].model_copy(deep=True)
    net = next(n for n in layout.nets if n.kind == "belt")
    net.rate = net.capacity * 3
    rep = validate_layout(layout, b0_build["plan"], b0_build["blocks"], b0_build["registry"])
    assert any(i.code == "belt_capacity" for i in rep.issues)


def test_non_integer_position(b0_build):
    layout = b0_build["layout"].model_copy(deep=True)
    e = next(e for e in layout.entities if e.kind == "machine")
    e.x = 2.5  # type: ignore[assignment]
    rep = validate_layout(layout, b0_build["plan"], b0_build["blocks"], b0_build["registry"])
    assert any(i.code == "non_integer" for i in rep.issues)


def test_belt_disconnected_detected(b0_build):
    """Removing one interior belt must split its net into two components."""
    from collections import Counter

    layout = b0_build["layout"].model_copy(deep=True)
    belts = [e for e in layout.entities if e.kind == "belt" and e.net_id]
    count = Counter(e.net_id for e in belts)
    net_id = next(n for n, c in sorted(count.items()) if c >= 4)
    net_belts = [e for e in belts if e.net_id == net_id]
    # drop an entity that is not an underground endpoint and not a stub
    victim = next(e for e in net_belts
                  if not e.extra.get("underground") and not e.extra.get("role"))
    layout.entities.remove(victim)
    rep = validate_layout(layout, b0_build["plan"], b0_build["blocks"], b0_build["registry"])
    assert any(i.code == "belt_disconnected" for i in rep.issues), net_id


def test_entity_on_terminal_detected(b0_build):
    layout = b0_build["layout"].model_copy(deep=True)
    term = next(e for e in layout.entities if e.kind == "terminal")
    layout.entities.append(Entity(
        entity_id="belt:on-terminal", name="transport-belt", kind="belt",
        x=term.x, y=term.y, width=1, height=1, direction=4, layer="belts",
        item=term.item, net_id=f"net:{term.item}", electric=False,
    ))
    rep = validate_layout(layout, b0_build["plan"], b0_build["blocks"], b0_build["registry"])
    assert any(i.code == "entity_on_terminal" for i in rep.issues)


def test_inserter_drop_without_belt_detected(b0_build):
    DIRS = {0: (0, -1), 4: (1, 0), 8: (0, 1), 12: (-1, 0)}
    layout = b0_build["layout"].model_copy(deep=True)
    ins = next(e for e in layout.entities
               if e.kind == "inserter" and (e.extra or {}).get("role") == "output")
    drop_dir = ins.drop_direction if ins.drop_direction is not None else ins.direction
    dx, dy = DIRS[drop_dir]
    drop = (ins.x + dx, ins.y + dy)
    layout.entities = [e for e in layout.entities
                       if not (e.kind == "belt" and (e.x, e.y) == drop)]
    rep = validate_layout(layout, b0_build["plan"], b0_build["blocks"], b0_build["registry"])
    assert any(i.code == "inserter_output_no_belt" for i in rep.issues), drop


def test_inserter_pickup_without_belt_detected(b0_build):
    DIRS = {0: (0, -1), 4: (1, 0), 8: (0, 1), 12: (-1, 0)}
    layout = b0_build["layout"].model_copy(deep=True)
    ins = next(e for e in layout.entities
               if e.kind == "inserter" and (e.extra or {}).get("role") == "input")
    pick_dir = ins.pickup_direction if ins.pickup_direction is not None else ins.direction
    dx, dy = DIRS[pick_dir]
    pickup = (ins.x + dx, ins.y + dy)
    layout.entities = [e for e in layout.entities
                       if not (e.kind == "belt" and (e.x, e.y) == pickup)]
    rep = validate_layout(layout, b0_build["plan"], b0_build["blocks"], b0_build["registry"])
    assert any(i.code == "inserter_belt_target" for i in rep.issues), pickup


def test_surplus_backpressure_dead_end_allowed():
    from aitorio.model import Layout, Net, Plan, PortRef, Registry

    # source-only/dead-end net marked backpressure: disconnected stubs are fine
    layout = Layout(
        entities=[
            Entity(entity_id="b0", name="transport-belt", kind="belt", x=0, y=0,
                   direction=4, item="copper-cable", net_id="net:copper-cable"),
            Entity(entity_id="b1", name="transport-belt", kind="belt", x=5, y=0,
                   direction=4, item="copper-cable", net_id="net:copper-cable"),
        ],
        nets=[Net(net_id="net:copper-cable", kind="belt", item="copper-cable",
                  source=PortRef(block_id="x", port_id="x", x=0, y=0),
                  sinks=[], tiles=[[0, 0], [5, 0]],
                  policy="surplus_backpressure")],
    )
    rep = validate_layout(layout, Plan(), [], Registry())
    assert not any(i.code == "belt_disconnected" for i in rep.issues)
