from aitorio.b2_apron import (
    ADVANCED,
    CABLE,
    CIRCUIT,
    EAST,
    ENGINE,
    ENGINE_CUT,
    ENGINE_ROWS,
    GEAR,
    INPUT_CUT,
    INPUT_ROWS,
    NORTH,
    PLASTIC,
    SOUTH,
    STEEL,
    WEST,
    _distribute,
    _distribute_advanced,
    _distribute_engines,
    _extend_engine_input_apron,
    _Feeder,
    _route_cable,
)
from aitorio.model import Entity, Layout, Net, Plan, PortRef
from aitorio.validate import validate_layout


def test_b2_engine_splitters_feed_ten_fronts_and_surplus(registry):
    feeder = _Feeder([])
    columns = list(range(26, 54, 3))
    front = ENGINE_CUT + ENGINE_ROWS
    for y in range(26, 31):
        feeder.belt((66, y), ENGINE, NORTH)
    feeder.tiles[66, 30].extra["role"] = "output_stub"
    feeder.add(Entity(entity_id="surplus", name="product-terminal", kind="terminal",
                      x=66, y=25, item=ENGINE, extra={"role": "consumer"}))
    sinks = [PortRef(block_id="surplus", port_id=ENGINE, x=66, y=25, direction=NORTH)]
    for x in columns:
        feeder.belt((x, front), ENGINE, SOUTH).extra["role"] = "input_stub"
        sinks.append(PortRef(block_id="science", port_id=str(x), x=x, y=front, direction=SOUTH))

    _distribute_engines(feeder, columns)

    tap = feeder.tiles[66, 29]
    assert tap is feeder.tiles[65, 29]
    assert tap.extra["output_priority"] == "left"
    assert (feeder.tiles[65, 28].direction, feeder.tiles[66, 28].direction) == (WEST, NORTH)
    for x in columns[1:]:
        assert feeder.tiles[x + 1, 28] is feeder.tiles[x + 1, 29]
        assert (feeder.tiles[x, 28].direction, feeder.tiles[x, 29].direction) == (WEST, SOUTH)
    assert feeder.tiles[60, 28].extra["underground"] == "input"
    assert feeder.tiles[55, 28].extra["underground"] == "output"
    assert feeder.tiles[60, 28].extra["pair_id"] == feeder.tiles[55, 28].extra["pair_id"]
    net = Net(net_id=f"net:{ENGINE}", item=ENGINE, rate=1.125, capacity=30, sinks=sinks,
              source=PortRef(block_id="producer", port_id=ENGINE, x=66, y=30, direction=NORTH))
    layout = Layout(entities=feeder.entities, nets=[net], config={"route": {"strict_feeds": True}})
    report = validate_layout(layout, Plan(), [], registry)
    assert not [issue.message for issue in report.issues if issue.severity in {"error", "warning"}]


def test_b2_apron_distributes_both_items_to_every_front(registry):
    feeder = _Feeder([])
    nets = []
    for item, source, columns in (
        (CIRCUIT, (26, 43), range(30, 54, 3)),
        (PLASTIC, (52, 43), range(31, 53, 3)),
    ):
        origin = feeder.belt(source, item, SOUTH)
        origin.extra["role"] = "output_stub"
        sinks = []
        for x in columns:
            stub = feeder.belt((x, 52), item, SOUTH)
            stub.extra["role"] = "input_stub"
            sinks.append(PortRef(block_id="consumers", port_id=str(x), x=x, y=52, direction=SOUTH))
        nets.append(Net(net_id=f"net:{item}", item=item, source=PortRef(
            block_id="producer", port_id=item, x=source[0], y=source[1], direction=SOUTH), sinks=sinks))
    _distribute(feeder)
    layout = Layout(entities=feeder.entities, nets=nets, config={"route": {"strict_feeds": True}})
    report = validate_layout(layout, Plan(), [], registry)
    assert not {issue.code for issue in report.issues if issue.severity == "error"}
    for x in range(30, 54, 3):
        entrance = feeder.tiles[x, 47]
        exit_belt = feeder.tiles[x, 51]
        assert (entrance.extra["underground"], exit_belt.extra["underground"]) == ("input", "output")
        assert entrance.extra["pair_id"] == exit_belt.extra["pair_id"]
    splitter = feeder.tiles[51, 48]
    assert splitter is feeder.tiles[52, 48]
    assert (feeder.tiles[51, 49].direction, feeder.tiles[52, 49].direction) == (12, SOUTH)


def test_b2_advanced_tap_feeds_all_fronts_and_keeps_surplus(registry):
    feeder = _Feeder([])
    columns = list(range(27, 55, 3))
    source = feeder.belt((64, 25), ADVANCED, NORTH)
    source.extra["role"] = "output_stub"
    feeder.belt((64, 23), ADVANCED, NORTH)
    feeder.add(Entity(entity_id="surplus", name="product-terminal", kind="terminal", x=64, y=22,
                      item=ADVANCED, extra={"role": "consumer"}))
    sinks = [PortRef(block_id="surplus", port_id=ADVANCED, x=64, y=22, direction=NORTH)]
    for x in columns:
        stub = feeder.belt((x, 27), ADVANCED, SOUTH)
        stub.extra["role"] = "input_stub"
        sinks.append(PortRef(block_id="science", port_id=str(x), x=x, y=27, direction=SOUTH))

    _distribute_advanced(feeder, columns)

    entrance = feeder.tiles[62, 23]
    exit_belt = feeder.tiles[55, 23]
    assert entrance.extra["underground"] == "input"
    assert exit_belt.extra["underground"] == "output"
    assert entrance.extra["pair_id"] == exit_belt.extra["pair_id"]
    tap = feeder.tiles[64, 24]
    assert tap is feeder.tiles[63, 24]
    assert tap.extra["output_priority"] == "left"
    assert feeder.tiles[63, 23].direction == WEST
    assert feeder.tiles[64, 23].direction == NORTH

    net = Net(net_id=f"net:{ADVANCED}", item=ADVANCED, source=PortRef(
        block_id="producer", port_id=ADVANCED, x=64, y=25, direction=NORTH), sinks=sinks)
    layout = Layout(entities=feeder.entities, nets=[net], config={"route": {"strict_feeds": True}})
    report = validate_layout(layout, Plan(), [], registry)
    assert not {issue.code for issue in report.issues if issue.severity == "error"}


def test_b2_cable_feeds_every_front_and_surplus(registry):
    feeder = _Feeder([])
    for x in range(11, 26):
        drop = feeder.belt((x, 67), CABLE, SOUTH if x == 25 else EAST)
        drop.block_id = "cable-producer"
        drop.extra["role"] = "output_stub"

    sinks = []
    for x in range(32, 54, 3):
        stub = feeder.belt((x, 57), CABLE, SOUTH)
        stub.block_id = "advanced-circuit"
        stub.extra["role"] = "input_stub"
        sinks.append(PortRef(block_id="advanced-circuit", port_id=str(x), x=x, y=57, direction=SOUTH))
    for x, y in ((13, 17), (26, 4)):
        feeder.belt((x - 1, y), CABLE, EAST)
        stub = feeder.belt((x, y), CABLE, NORTH)
        stub.block_id = "electronic-circuit"
        stub.extra.update(role="input_stub", lane=True)
        sinks.append(PortRef(block_id="electronic-circuit", port_id=str(x), x=x, y=y, direction=EAST))
    for y in (15, 16):
        feeder.belt((13, y), CABLE, NORTH).block_id = "electronic-circuit"
    for x in (13, 14, 15):
        feeder.belt((x, 13), CABLE, EAST).block_id = "electronic-circuit"
    end = feeder.belt((16, 13), CABLE, NORTH)
    end.extra["role"] = "input_port"
    end.block_id = "electronic-circuit"
    feeder.belt((58, 5), CABLE, EAST)
    feeder.add(Entity(entity_id="surplus", name="product-terminal", kind="terminal",
                      x=59, y=5, item=CABLE, extra={"role": "consumer"}))
    sinks.append(PortRef(block_id="surplus", port_id=CABLE, x=59, y=5, direction=EAST))

    for x in range(30, 49, 3):
        feeder.belt((x, 51), CIRCUIT, SOUTH)
        feeder.tunnel(feeder.belt((x, 52), CIRCUIT, SOUTH), (x, 56))
    _route_cable(feeder)
    net = Net(net_id=f"net:{CABLE}", item=CABLE, rate=25, capacity=30, sinks=sinks,
              source=PortRef(block_id="cable-producer", port_id=CABLE, x=25, y=67, direction=SOUTH))
    layout = Layout(entities=[e for e in feeder.entities if e.item == CABLE], nets=[net],
                    config={"route": {"strict_feeds": True}})
    report = validate_layout(layout, Plan(), [], registry)
    errors = [issue.message for issue in report.issues if issue.severity == "error"]
    assert not errors, "\n".join(errors)
    assert not [i for i in report.issues if i.severity == "warning" and i.code == "underground_side_entry"]
    for x in range(32, 54, 3):
        assert feeder.tiles[x, 56].direction == SOUTH
        assert feeder.tiles[x, 56].extra["underground"] == "output"
    for x in range(30, 49, 3):
        assert feeder.tiles[x, 51].extra["pair_id"] == feeder.tiles[x, 56].extra["pair_id"]
    for tile, priority in (((22, 72), "right"), ((25, 73), "left"), ((56, 48), "left")):
        assert feeder.tiles[tile].extra["output_priority"] == priority


def test_b2_engine_input_apron_supplies_steel_and_preserves_gear_branch(registry):
    supplied = {STEEL: (-1, 7), GEAR: (51, 41)}
    destinations = {STEEL: list(range(26, 51, 3)), GEAR: list(range(27, 52, 3))}
    feeder = _Feeder([])
    feeder.add(Entity(entity_id="steel-source", name="supply-terminal", kind="terminal",
                      x=-1, y=7, item=STEEL, extra={"role": "producer"}))
    feeder.belt((51, 41), GEAR, SOUTH).extra["role"] = "output_stub"
    for item, columns in destinations.items():
        for x in columns:
            feeder.belt((x, 42), item, SOUTH).extra["role"] = "input_stub"

    expanded, _ = _extend_engine_input_apron(feeder)

    front = INPUT_CUT + INPUT_ROWS
    nets = [
        Net(net_id=f"net:{item}", item=item, rate=0.125 * len(columns), capacity=30,
            source=PortRef(block_id="source", port_id=item, x=supplied[item][0], y=supplied[item][1],
                           direction=WEST if item == STEEL else SOUTH),
            sinks=[PortRef(block_id="engine", port_id=str(x), x=x, y=front, direction=SOUTH)
                   for x in columns])
        for item, columns in destinations.items()
    ]
    layout = Layout(entities=expanded.entities, nets=nets, config={"route": {"strict_feeds": True}})
    report = validate_layout(layout, Plan(), [], registry)
    assert not [issue.message for issue in report.issues if issue.severity in {"error", "warning"}]
    for item, columns in destinations.items():
        for x in columns:
            predecessor = expanded.tiles[x, front - 1]
            assert (predecessor.direction, predecessor.item) == (SOUTH, item)
    assert expanded.tiles[50, 45] is expanded.tiles[51, 45]
    assert (expanded.tiles[50, 46].direction, expanded.tiles[51, 46].direction) == (WEST, SOUTH)
