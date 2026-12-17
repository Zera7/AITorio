from __future__ import annotations

from aitorio.model import SCHEMA_VERSION, BBox, Entity, Layout, Metrics, Net, PortRef


def test_layout_roundtrip():
    layout = Layout(
        bbox=BBox(min_x=0, min_y=0, max_x=10, max_y=10, width=10, height=10, area=100),
        entities=[Entity(entity_id="e1", name="assembling-machine-1", kind="machine", x=1, y=1,
                         width=3, height=3, recipe="electronic-circuit", electric=True)],
        nets=[Net(net_id="net:x", kind="belt", item="x", rate=1.0, capacity=15.0,
                  source=PortRef(block_id="b", port_id="p", x=0, y=0))],
    )
    data = layout.model_dump()
    again = Layout.model_validate(data)
    assert again.schema_version == SCHEMA_VERSION
    assert again.entities[0].entity_id == "e1"
    assert again.nets[0].net_id == "net:x"


def test_metrics_nonnegative():
    m = Metrics(area_bbox=100, area_used=50, belt_tiles=10)
    assert m.area_bbox >= m.area_used
    assert m.transport_cost >= 0
