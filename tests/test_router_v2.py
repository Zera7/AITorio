from collections import Counter
from pathlib import Path

import pytest

from aitorio import router_v2
from aitorio.config import load_config
from aitorio.data import load_registry
from aitorio.fluid_ports import connector_tile
from aitorio.model import BeltTier, Entity, FluidBox, Issue, Layout, Net, Plan, PortRef, Registry
from aitorio.pipeline import build_layout
from aitorio.router_v2 import (
    Endpoint,
    Network,
    RoutingFailure,
    SearchSpace,
    check_materialized,
    flow_proof,
    materialize,
    replace_network,
    search,
)


def test_front_feed_rejects_approach_on_wrong_axis():
    space = SearchSpace(set(), set(), set(), set(), 0, (0, 0, 2, 0))
    starts = {((0, 0), 4, False): (0, 0)}
    assert search(space, starts, {(2, 0): {8}}, Counter()) is None
    path, _ = search(space, starts, {(2, 0): {4}}, Counter())
    assert [tile for tile, _, _ in path] == [(0, 0), (1, 0), (2, 0)]


def test_refinery_ports_use_prototype_offsets_and_rotation():
    refinery = Entity(entity_id="refinery", name="oil-refinery", x=15, y=35, width=5, height=5)
    water = FluidBox(x=-1, y=2, production_type="input", connections=[8])
    oil = FluidBox(x=1, y=2, production_type="input", connections=[8])
    assert connector_tile(refinery, water) == ((16, 40), 8)
    assert connector_tile(refinery, oil) == ((18, 40), 8)
    refinery.direction = 4
    assert connector_tile(refinery, water) == ((14, 36), 12)


def test_underground_pair_exclusively_reserves_gap_and_has_a_straight_exit():
    starts = {((0, 0), 4, False): (0, 0)}
    goal = {(4, 0): {4}}
    space = SearchSpace({(2, 0)}, set(), set(), set(), 1, (0, 0, 4, 0))
    path, _ = search(space, starts, goal, Counter())
    assert path == [((0, 0), 4, False), ((1, 0), 4, False),
                    ((3, 0), 4, True), ((4, 0), 4, False)]
    occupied_tunnel = SearchSpace({(2, 0)}, set(), {(2, 0)}, set(), 1, (0, 0, 4, 0))
    assert search(occupied_tunnel, starts, goal, Counter()) is None
    turn_after_exit = SearchSpace({(2, 0), (1, 1), (2, 1), (0, 1)}, set(), set(),
                                  set(), 1, (0, 0, 3, 1))
    assert search(turn_after_exit, starts, {(3, 1): {8}}, Counter()) is None


def test_splitter_has_two_live_outputs_and_shared_belt_load():
    source = Endpoint("drop", "drop", (0, 0), None, 4, 4)
    straight = Endpoint("arm-1", "port-1", (5, 0), 4, 2, 2, front=True)
    branch = Endpoint("arm-2", "port-2", (5, 1), 4, 2, 2, front=True)
    network = Network(set(), set(), set(), [source], [straight, branch], {}, 0, 2, Counter())
    network.primary(source, straight)
    network.split(branch)
    proof = flow_proof(network.graph, [source], [straight, branch], 7.5)
    assert proof["delivered"] == 4
    assert max(e["load"] for e in proof["edges"]) == 4
    assert {p["sink"] for p in proof["paths"]} == {"port-1", "port-2"}
    net = Net(net_id="net:pipe", item="pipe", capacity=15)
    entities, _ = materialize(network, net, "transport-belt", [straight, branch], [source], [], {})
    splitter, = [entity for entity in entities if entity.kind == "splitter"]
    assert (splitter.width, splitter.height, splitter.direction) == (1, 2, 4)
    check_materialized(network, entities, [source], [straight, branch])
    splitter.direction = 12
    with pytest.raises(RoutingFailure, match="heading|faces"):
        check_materialized(network, entities, [source], [straight, branch])
    with pytest.raises(RoutingFailure, match="one-lane capacity"):
        flow_proof(network.graph, [source], [straight, branch], 3)


def test_failed_replacement_keeps_original_layout_and_entities():
    source = Entity(entity_id="terminal:supplied:pipe", name="terminal", item="pipe", kind="terminal",
                    virtual=True, extra={"role": "producer"})
    sink = Entity(entity_id="terminal:product:pipe", name="terminal", item="pipe", kind="terminal",
                  x=4, virtual=True, extra={"role": "consumer"})
    blocker = Entity(entity_id="pole", name="pole", kind="other", x=1)
    old_belt = Entity(entity_id="legacy", kind="belt", x=2, direction=4, item="pipe",
                      net_id="net:pipe", name="transport-belt")
    net = Net(net_id="net:pipe", item="pipe", rate=1, capacity=15, tiles=[[2, 0]],
              source=PortRef(block_id=source.entity_id, port_id=source.entity_id, x=0, y=0),
              sinks=[PortRef(block_id=sink.entity_id, port_id=sink.entity_id, x=4, y=0)])
    layout = Layout(entities=[source, sink, blocker, old_belt], nets=[net])
    serialized = layout.model_dump()
    registry = Registry(belts={"transport-belt": BeltTier(name="transport-belt")})
    result, report = replace_network(layout, Plan(supplied={"pipe": 1}, products={"pipe": 1}),
                                     registry, net.net_id, "transport-belt", False)
    assert result is layout
    assert result.model_dump() == serialized
    assert not report["accepted"]
    assert "blocked terminal exit (1, 0)" in report["reason"]


def test_automatic_b1_recovers_front_delivery_and_backpressure(tmp_path):
    root = Path(__file__).resolve().parents[1]
    registry_file = root / "out" / "registry.json"
    if not registry_file.exists():
        pytest.skip("B1 acceptance requires the Factorio registry")
    registry = load_registry(registry_file)
    cfg = load_config(root / "configs" / "B1.yaml")
    result = build_layout(cfg, registry, tmp_path, reroute_auto=True)
    report = result["routing_report"]
    assert report["before"] == 12
    assert report["after"] == 0
    assert result["metrics"].power_coverage == 1.0
    accepted = [transaction for transaction in report["transactions"] if transaction["accepted"]]
    proofs = {route["net"]: route for transaction in accepted for route in transaction["routes"]}
    science = proofs["net:automation-science-pack"]
    first = next(p for p in science["proof"]["paths"]
                 if p["source"] == "blk:automation-science-pack:0:out_ins_0_2")
    assert first["tiles"][0] == (3, 16)
    assert first["tiles"][-2:] == [(35, 1), (36, 1)]
    assert science["proof"]["delivered"] == pytest.approx(1)
    belts = proofs["net:transport-belt"]
    assert sum(source["rate"] for source in belts["sources"]) == pytest.approx(2)
    assert sum(delivery["rate"] for delivery in belts["proof"]["deliveries"]) == pytest.approx(1)
    assert all(not sink["terminal"] for sink in belts["sinks"])


@pytest.mark.parametrize("new_fault", [False, True])
def test_competing_networks_are_committed_or_rolled_back_together(monkeypatch, new_fault):
    ids = ("net:a", "net:b")
    original = Layout(nets=[Net(net_id=net_id, item=net_id[-1]) for net_id in ids])
    broken = Issue(code="flow_unreachable_sink", severity="error", message="net net:a: sink", tile=[0, 1])
    collision = Issue(code="overlap", severity="error", message="collision", tile=[1, 0])

    def findings(layout, plan, reg):
        return [broken] if layout is original else [collision] if new_fault else []

    def route(layout, plan, reg, net_id, belt, underground, *, clearing, reserved, **kwargs):
        if net_id == ids[0] and clearing == (ids[1],):
            return layout.model_copy(update={"meta": {"first_route": True}}), {"accepted": True}
        if net_id == ids[1] and layout.meta.get("first_route"):
            return layout.model_copy(update={"meta": {"both_routes": True}}), {"accepted": True}
        return layout, {"accepted": False, "reason": "blocked",
                        "attempts": [{"approaches": [{"tile": (1, 0), "net": ids[1]}]}]}

    monkeypatch.setattr(router_v2, "strict_issues", findings)
    monkeypatch.setattr(router_v2, "replace_network", route)
    result, report = router_v2.repair_networks(original, Plan(), Registry(), "transport-belt", True)
    joint = next(trial for trial in report["transactions"] if trial["nets"] == ids)
    assert joint["accepted"] is not new_fault
    if new_fault:
        assert result is original
        assert joint["new_issues"][0]["tile"] == [1, 0]
    else:
        assert result.meta == {"both_routes": True}

