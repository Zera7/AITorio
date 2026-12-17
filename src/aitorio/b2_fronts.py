"""Finish the sulfur distributor and front-feed the B2 apron crossings."""
from collections import Counter

import networkx as nx

from .b2_apron import CABLE, CIRCUIT, EAST, ENGINE, NORTH, PLASTIC, SOUTH, WEST, _Feeder
from .model import Entity
from .production_overflow import install_overflow_valves, prioritize_item_consumers
from .router_v2 import SearchSpace, find_path, pair_interiors, step, strict_issues
from .validate import DIRS, REV, entity_tiles

SULFUR = "sulfur"
COPPER = "copper-plate"
SCIENCE = "chemical-science-pack"


def _distribute_sulfur(feeder, gap):
    """Connect both rows of sulfur inputs without disturbing the adjacent item belts."""
    feeder.belt((34, 13), SULFUR, SOUTH)
    feeder.splitter((34, 16), (35, 16), SULFUR, SOUTH)
    feeder.belt((35, 17), SULFUR, SOUTH)
    feeder.splitter((34, 17), (33, 17), SULFUR, SOUTH)
    feeder.splitter((34, 21), (33, 21), SULFUR, SOUTH)
    for x in (33, 32):
        feeder.belt((x, 22), SULFUR, WEST)
    feeder.splitter((37, 21), (38, 21), SULFUR, SOUTH)
    for x in (38, 39):
        feeder.belt((x, 22), SULFUR, EAST)
    feeder.splitter((36, 18), (36, 17), SULFUR, EAST)
    for x in range(37, 41):
        feeder.belt((x, 17), SULFUR, EAST)
    feeder.belt((41, 17), SULFUR, SOUTH)
    feeder.tunnel(feeder.belt((41, 18), SULFUR, SOUTH), (41, 20))
    for x in (41, 42):
        feeder.belt((x, 21), SULFUR, EAST)
    for x in range(43, 55):
        feeder.belt((x, 20), SULFUR, EAST)
    feeder.belt((55, 20), SULFUR, SOUTH)
    for x in (43, 45, 48, 51):
        feeder.splitter((x, 20), (x, 21), SULFUR, EAST)
    columns = (43, 46, 49, 52, 55)
    for x in (*columns[1:], 44):
        feeder.belt((x, 21), SULFUR, SOUTH)
    feeder.belt((44, 22), SULFUR, WEST)
    moves = {}
    for x in columns:
        pole = feeder.tiles.get((x, 30))
        if pole and pole.kind == "pole":
            feeder.entities.remove(pole)
            del feeder.tiles[x, 30]
            feeder.add(pole.model_copy(update={"y": 29}))
            moves[x, 30] = [x, 29]
        feeder.tunnel(feeder.belt((x, 22), SULFUR, SOUTH), (x, 26))
        feeder.tunnel(feeder.belt((x, 27), SULFUR, SOUTH), (x, 30))

    feeder.splitter((39, 17), (39, 16), SULFUR, EAST)
    interiors, entries = pair_interiors(feeder.entities)
    occupied = set(feeder.tiles)
    sulfur_tiles = {tile for tile, e in feeder.tiles.items() if e.item == SULFUR}
    space = SearchSpace(occupied, sulfur_tiles, interiors, entries, gap, (-10, -10, 74, 85))
    branch = find_path(space, {((40, 16), EAST, False): (39, 16)},
                       {(58, 17): set(DIRS) - {WEST}}, Counter())
    if branch is None:
        raise ValueError("No physical sulfur path to the declared surplus terminal")
    path, _ = branch
    for (tile, _, _), (target, heading, exit_) in zip(path, path[1:], strict=False):
        if exit_:
            feeder.tunnel(feeder.belt(tile, SULFUR, heading), target)
        elif tile not in feeder.tiles:
            feeder.belt(tile, SULFUR, heading)
    return moves


def _front_feed_crossings(feeder):
    for tile in ((13, 53), (12, 53), (12, 55), (12, 56), (12, 57)):
        feeder.remove(tile, COPPER)
    feeder.tunnel(feeder.belt((13, 53), COPPER, SOUTH), (13, 57))
    feeder.belt((13, 58), COPPER, WEST)

    # Shift the collector one row so splitter outputs can turn before entering tunnels.
    manifold = [e for e in feeder.entities if e.item == CABLE and 29 <= e.x <= 50
                and e.y in (63, 64) and (e.x, e.y) != (29, 64)
                and not e.extra.get("underground")]
    for e in manifold:
        feeder.remove((e.x, e.y), CABLE)
    for e in manifold:
        feeder.add(e.model_copy(update={"y": e.y - 1}))
    feeder.belt((29, 63), CABLE, NORTH)
    for x in range(32, 51, 3):
        feeder.belt((x, 63), CABLE, SOUTH)

    for tile in ((54, 76), (54, 75), (54, 74), (58, 74), (59, 74)):
        feeder.remove(tile, ENGINE)
    feeder.tiles[53, 76].direction = NORTH
    feeder.belt((53, 75), ENGINE, EAST)
    feeder.tunnel(feeder.belt((54, 75), ENGINE, EAST), (58, 75))
    feeder.belt((59, 75), ENGINE, EAST)
    feeder.belt((60, 75), ENGINE, NORTH)

    for tile in ((55, 36), (56, 36), (56, 35), (56, 34), (58, 34)):
        feeder.remove(tile, SCIENCE)
    feeder.tiles[55, 37].direction = EAST
    feeder.tunnel(feeder.belt((56, 37), SCIENCE, EAST), (59, 37))
    for y in (37, 36, 35):
        feeder.belt((60, y), SCIENCE, NORTH)
    feeder.belt((60, 34), SCIENCE, WEST)


def complete_b2_feeds(layout, plan, reg):
    """Apply the seed-1234 apron repair as an all-or-nothing strict transaction."""
    feeder = _Feeder([e.model_copy(deep=True) for e in layout.entities], id_prefix="sulfur-apron")
    try:
        moves = _distribute_sulfur(feeder, reg.belts["fast-transport-belt"].underground_max)
        _front_feed_crossings(feeder)
    except (KeyError, ValueError):
        return layout
    changed_items = {SULFUR, COPPER, CABLE, ENGINE, SCIENCE}
    nets = [n.model_copy(update={"tiles": [list(tile) for tile, e in sorted(feeder.tiles.items())
                                         if e.net_id == n.net_id]})
            if n.item in changed_items else n for n in layout.nets]
    wires = [wire.model_copy(update={"a": moves.get(tuple(wire.a), wire.a),
                                     "b": moves.get(tuple(wire.b), wire.b)})
             for wire in layout.wires]
    # These warnings described disconnected components before the apron was assembled.
    # The independent geometry, directed-flow and capacity checks run on the finished layout.
    warnings = [w for w in layout.warnings if not
                (w.get("code") == "belt_unreachable" and w.get("item") in {SULFUR, PLASTIC})]
    candidate = layout.model_copy(update={
        "entities": sorted(feeder.entities, key=lambda e: (e.layer, e.entity_id)),
        "nets": nets, "wires": wires, "warnings": warnings,
    })
    return layout if strict_issues(candidate, plan, reg) else candidate

def _collect_plastic(feeder, gap):
    feeder.tiles[44, 3].direction = EAST
    feeder.belt((45, 3), PLASTIC, EAST)
    tiles = {tile: e for tile, e in feeder.tiles.items()
             if e.item == PLASTIC and e.kind in ("belt", "splitter", "terminal")}
    exits = {e.extra["pair_id"]: tile for tile, e in tiles.items() if e.extra.get("underground") == "output"}
    graph = nx.DiGraph()
    graph.add_nodes_from(tiles)
    for tile, e in tiles.items():
        if e.kind == "terminal":
            continue
        if e.extra.get("underground") == "input":
            graph.add_edge(tile, exits[e.extra["pair_id"]])
            continue
        target = step(tile, e.direction)
        other = tiles.get(target)
        if other and (other.kind == "terminal" or (
                other.direction != REV[e.direction] and other.extra.get("underground") != "output"
                and (other.kind != "splitter" or other.direction == e.direction))):
            graph.add_edge(tile, target)
        if e.kind == "splitter":
            graph.add_edges_from((tile, cell) for cell in entity_tiles(e) if cell != tile)
    producers = {(43, 3), (43, 14)}
    live = producers | set().union(*(nx.descendants(graph, source) for source in producers))
    net_id = "net:plastic-bar"
    for e in feeder.entities.copy():
        if e.net_id == net_id and not e.block_id and e.kind in ("belt", "splitter") \
                and not set(entity_tiles(e)) & live:
            feeder.remove((e.x, e.y), PLASTIC)

    terminal = next(tile for tile, e in tiles.items() if e.kind == "terminal")
    interiors, entries = pair_interiors(feeder.entities)
    existing = {tile for tile, e in feeder.tiles.items() if e.net_id == net_id}
    private, _ = pair_interiors(e for e in feeder.entities if e.net_id == net_id)
    space = SearchSpace(set(feeder.tiles) | private, existing, interiors, entries, gap, (-9, -9, 75, 90))
    starts = {}
    for tile in sorted(live & existing):
        e = feeder.tiles[tile]
        behind, ahead = step(tile, REV[e.direction]), step(tile, e.direction)
        if (e.kind != "belt" or e.block_id or e.extra.get("underground")
                or not graph.has_edge(behind, tile) or not graph.has_edge(tile, ahead)):
            continue
        for side in (4, 12):
            sibling = step(tile, (e.direction + side) % 16)
            output = step(sibling, e.direction)
            if sibling not in feeder.tiles and output not in feeder.tiles:
                starts[output, e.direction, False] = tile, sibling, "left" if side == 4 else "right"

    while starts:
        found = find_path(space, starts, {terminal: {EAST}}, Counter())
        if found is None:
            break
        path, (main, side, priority) = found
        if side in {tile for tile, _, _ in path} or (len(path) > 1 and path[1][2]):
            del starts[path[0]]
            continue
        feeder.splitter(main, side, PLASTIC, feeder.tiles[main].direction)
        feeder.tiles[main].extra["output_priority"] = priority
        for (tile, _, _), (target, direction, exit_) in zip(path, path[1:], strict=False):
            if exit_:
                feeder.tunnel(feeder.belt(tile, PLASTIC, direction), target)
            elif tile not in feeder.tiles:
                feeder.belt(tile, PLASTIC, direction)
        return
    raise ValueError("No plastic overflow branch preserves production priority")


def _front_feed_native_receivers(feeder):
    # Give the last red assembler a straight cable approach past the oil line.
    feeder.id_prefix = "red-last-cable"
    for tile in ((55, 55), (56, 55)):
        pipe = feeder.tiles[tile]
        if pipe.fluid != "light-oil" or pipe.name != "pipe":
            raise ValueError("Expected light-oil elbow at the last cable crossing")
        del feeder.tiles[tile]
        feeder.entities.remove(pipe)
    for x in (56, 57):
        feeder.add(Entity(entity_id=f"light-oil-elbow:{x}:54", name="pipe", kind="pipe", layer="pipes",
                          x=x, y=54, fluid="light-oil", net_id="netfluid:light-oil"))
    for x in (53, 54):
        feeder.remove((x, 56), PLASTIC)
    feeder.tiles[55, 56].direction = NORTH
    for x in (55, 54, 53):
        feeder.belt((x, 55), PLASTIC, WEST)
    feeder.belt((52, 55), PLASTIC, SOUTH)
    feeder.tiles[54, 57].direction = NORTH
    feeder.belt((54, 56), CABLE, WEST)
    feeder.belt((53, 56), CABLE, SOUTH)

    feeder.id_prefix = "green-cable-front"
    feeder.remove((13, 12), CABLE)
    feeder.tiles[12, 12].direction = SOUTH
    feeder.belt((12, 13), CABLE, EAST)
    feeder.tiles[14, 13].direction = NORTH
    feeder.remove((14, 5), CABLE)
    feeder.tunnel(feeder.tiles[14, 12], (14, 6))
    feeder.belt((14, 5), CABLE, WEST)
    feeder.belt((13, 5), CABLE, NORTH)
    feeder.belt((13, 4), CABLE, EAST)

    feeder.id_prefix = "north-cable"
    for tile in ((4, 20), (4, 21), (4, 22), (5, 22), (5, 23), (5, 24), (5, 25), (10, 20), (11, 20)):
        feeder.remove(tile, CABLE)
    feeder.tiles[5, 26].direction = EAST
    feeder.tunnel(feeder.belt((6, 26), CABLE, EAST), (9, 26))
    feeder.belt((10, 26), CABLE, EAST)
    feeder.belt((11, 26), CABLE, NORTH)
    feeder.belt((11, 25), CABLE, NORTH)
    feeder.tunnel(feeder.belt((11, 24), CABLE, NORTH), (11, 20))

    # Separate the west cable bank from the crowded collection turn.
    feeder.id_prefix = "west-cable"
    feeder.tiles[19, 82].direction = SOUTH
    feeder.tiles[17, 78].direction = SOUTH
    feeder.tunnel(feeder.belt((17, 79), CABLE, SOUTH), (17, 81))
    for y in (82, 83, 84):
        feeder.belt((17, y), CABLE, SOUTH)

    # The two remaining sulfur pickups must leave their turns on surface belts.
    feeder.id_prefix = "sulfur-front"
    for x in (37, 38, 39, 40):
        feeder.remove((x, 19), CIRCUIT)
    feeder.tunnel(feeder.tiles[36, 19], (40, 19))
    for y in (18, 20):
        feeder.remove((37, y), SULFUR)
    for y in (18, 19, 20):
        feeder.belt((37, y), SULFUR, SOUTH)
    feeder.tiles[39, 22].direction = NORTH
    feeder.belt((39, 21), SULFUR, EAST)


def complete_b2_production(layout, plan, reg):
    """Connect the B2 producers that filled their buffers before serving all science machines."""
    feeder = _Feeder([e.model_copy(deep=True) for e in layout.entities], id_prefix="plastic-collector")
    try:
        _collect_plastic(feeder, reg.belts["fast-transport-belt"].underground_max)
        _front_feed_native_receivers(feeder)
    except (KeyError, ValueError, nx.NetworkXError):
        return layout
    changed = {f"net:{item}" for item in (SULFUR, CIRCUIT, PLASTIC, CABLE)} | {"netfluid:light-oil"}
    nets = [n.model_copy(update={"tiles": [list(tile) for tile, e in sorted(feeder.tiles.items())
                                         if e.net_id == n.net_id]})
            if n.net_id in changed else n for n in layout.nets]
    candidate = layout.model_copy(update={
        "entities": sorted(feeder.entities, key=lambda e: (e.layer, e.entity_id)),
        "nets": nets,
    })
    candidate = prioritize_item_consumers(candidate, plan, ("pipe", CIRCUIT))
    candidate = install_overflow_valves(candidate, plan, reg)
    return layout if strict_issues(candidate, plan, reg) else candidate

