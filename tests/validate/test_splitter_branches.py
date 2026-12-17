from aitorio.model import Entity, Layout, Net, Plan, PortRef
from aitorio.routing import extend_stub_branches, recover_splitter_branches
from aitorio.validate import validate_layout


def test_recover_splitter_branch_after_pruning(registry):
    item = "electronic-circuit"
    net_id = f"net:{item}"

    def belt(x, y, direction, **extra):
        return Entity(entity_id=f"belt:{x}:{y}", name="transport-belt", kind="belt",
                      x=x, y=y, direction=direction, item=item, net_id=net_id, extra=extra)

    entities = [
        belt(1, 2, 4, role="output_stub"),
        Entity(entity_id="splitter", name="splitter", kind="splitter", x=2, y=2,
               width=1, height=2, direction=4, item=item, net_id=net_id),
        belt(3, 2, 8), belt(3, 3, 8, role="input_stub"),
        belt(3, 1, 4), belt(4, 1, 8), belt(4, 2, 8), belt(4, 3, 8, role="input_stub"),
    ]
    net = Net(net_id=net_id, item=item, capacity=15, rate=1,
              source=PortRef(block_id="source", port_id="out", x=1, y=2, direction=4),
              sinks=[PortRef(block_id="sink", port_id=f"in_{x}", x=x, y=3, direction=8)
                     for x in (3, 4)])

    def errors():
        layout = Layout(entities=entities, nets=[net], config={"route": {"strict_feeds": True}})
        report = validate_layout(layout, Plan(), [], registry)
        return {issue.code for issue in report.issues if issue.severity == "error"}

    assert "flow_unreachable_sink" in errors()
    recover_splitter_branches(entities, [net])
    assert not errors() & {"flow_unreachable_sink", "stub_unfed", "overlap", "splitter_output_lost"}
    assert entities[1].y == 1


def test_extend_stub_branch_under_pole_without_losing_original_feed(registry):
    item = "electronic-circuit"
    net_id = f"net:{item}"

    def belt(x, y, direction, **extra):
        return Entity(entity_id=f"belt:{x}:{y}", name="transport-belt", kind="belt",
                      x=x, y=y, direction=direction, item=item, net_id=net_id, extra=extra)

    pole = Entity(entity_id="pole", name="small-electric-pole", kind="pole", x=5, y=1)
    entities = [
        belt(0, 1, 4, role="output_stub"), belt(1, 1, 4), belt(2, 1, 4),
        belt(3, 1, 8), belt(3, 2, 8), belt(3, 3, 8, role="input_stub"),
        pole, belt(6, 3, 8, role="input_stub"),
    ]
    net = Net(net_id=net_id, item=item, capacity=15, rate=1,
              source=PortRef(block_id="source", port_id="out", x=0, y=1, direction=4),
              sinks=[PortRef(block_id="sink", port_id=f"in_{x}", x=x, y=3, direction=8)
                     for x in (3, 6)])

    def errors(result):
        layout = Layout(entities=result, nets=[net], config={"route": {"strict_feeds": True}})
        return {i.code for i in validate_layout(layout, Plan(), [], registry).issues
                if i.severity == "error"}

    assert {"stub_unfed", "flow_unreachable_sink"} <= errors(entities)
    assert extend_stub_branches(entities, [net], registry, allow_underground=False) == (entities, [])
    result, warnings = extend_stub_branches(entities, [net], registry, allow_underground=True)
    assert len(warnings) == 1
    assert not errors(result) & {
        "stub_unfed", "flow_unreachable_sink", "overlap", "pole_on_belt",
        "splitter_output_lost", "underground_exit_dead", "underground_direction",
        "tunnel_interior_overlap",
    }
    assert pole in result
    at = {(e.x, e.y): e for e in result}
    assert at[4, 1].extra["underground"] == "input"
    assert at[6, 1].extra["underground"] == "output"
    assert at[4, 1].extra["pair_id"] == at[6, 1].extra["pair_id"]
    assert at[3, 2].direction == at[6, 2].direction == 8
