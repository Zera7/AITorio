from __future__ import annotations

import pytest

from aitorio.model import Entity, Layout, Net, Plan, PortRef
from aitorio.routing import repair_underground_pairs
from aitorio.validate import validate_layout


@pytest.mark.parametrize("blocked", [False, True])
def test_repair_builds_first_belt_after_tunnel_only_if_free(registry, blocked):
    item = "copper-cable"
    net_id = f"net:{item}"

    def belt(x, y, direction, **extra):
        return Entity(entity_id=f"belt:{x}:{y}", name="transport-belt", kind="belt",
                      x=x, y=y, direction=direction, item=item, net_id=net_id, extra=extra)

    entities = [
        belt(0, 1, 4, role="output_stub"), belt(1, 1, 4),
        belt(2, 1, 4, underground="input", pair_id="test", pair_dist=1),
        belt(4, 1, 4, underground="output", pair_id="test", pair_dist=1),
        belt(5, 0, 0), belt(5, -1, 0, role="input_stub"),
    ]
    if blocked:
        entities.append(Entity(entity_id="water", name="pipe", kind="pipe", x=5, y=1, fluid="water"))
    net = Net(net_id=net_id, item=item, capacity=15, rate=1,
              source=PortRef(block_id="source", port_id="source", x=0, y=1, direction=4),
              sinks=[PortRef(block_id="sink", port_id="sink", x=5, y=-1, direction=0)])
    entities, _ = repair_underground_pairs(entities, [net])
    front = [e for e in entities if (e.x, e.y) == (5, 1)]
    assert len(front) == 1
    assert front[0].kind == ("pipe" if blocked else "belt")
    report = validate_layout(Layout(entities=entities, nets=[net]), Plan(), [], registry)
    unreachable = [i for i in report.issues if i.code == "flow_unreachable_sink"]
    assert bool(unreachable) is blocked
    assert not any(i.code == "overlap" for i in report.issues)
