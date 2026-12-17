"""Resolve blocked production ports before connecting the declared overflow outlets."""
import networkx as nx

from .model import Entity
from .router_v2 import step, strict_issues
from .validate import DIRS, REV, _pipe_allows, entity_tiles


def prioritize_item_consumers(layout, plan, items):
    """Give a splitter's production output priority over its surplus-only output."""
    updates = {}
    for item in items:
        net = next((n for n in layout.nets if n.item == item and n.kind == "belt"), None)
        if net is None or item in plan.products or plan.surplus_mode.get(item) != "sink":
            continue
        drain = next((e for e in layout.entities if e.kind == "terminal" and e.item == item
                      and e.extra.get("role") == "consumer"), None)
        if drain is None:
            continue
        terminal = drain.x, drain.y
        receivers = {(p.x, p.y) for p in net.sinks} - {terminal}
        routing = [e for e in layout.entities if e.net_id == net.net_id and e.kind in ("belt", "splitter")]
        tiles = {tile: e for e in routing for tile in entity_tiles(e)}
        exits = {e.extra["pair_id"]: tile for tile, e in tiles.items()
                 if e.extra.get("underground") == "output"}
        graph = nx.DiGraph()
        graph.add_nodes_from(tiles)
        graph.add_node(terminal)
        for tile, e in tiles.items():
            if e.extra.get("underground") == "input":
                other = exits.get(e.extra.get("pair_id"))
                if other is not None:
                    graph.add_edge(tile, other)
                continue
            adjacent = step(tile, e.direction)
            other = tiles.get(adjacent)
            if adjacent == terminal or (other and other.direction != REV[e.direction]
                    and other.extra.get("underground") != "output"
                    and (other.kind != "splitter" or other.direction == e.direction)):
                graph.add_edge(tile, adjacent)
            if e.kind == "splitter":
                graph.add_edges_from((tile, other_tile) for other_tile in entity_tiles(e) if other_tile != tile)

        for splitter in routing:
            if splitter.kind != "splitter" or splitter.extra.get("output_priority"):
                continue
            left, right = sorted(entity_tiles(splitter))
            if step(left, (splitter.direction + 4) % 16) != right:
                left, right = right, left
            downstream = [step(tile, splitter.direction) for tile in (left, right)]
            left_reach, right_reach = (nx.descendants(graph, tile) | {tile} if tile in graph else set()
                                      for tile in downstream)
            priority = None
            if left_reach & receivers and terminal in right_reach and not right_reach & receivers:
                priority = "left"
            elif right_reach & receivers and terminal in left_reach and not left_reach & receivers:
                priority = "right"
            if priority:
                updates[splitter.entity_id] = splitter.model_copy(update={
                    "extra": {**splitter.extra, "output_priority": priority},
                })
    return layout.model_copy(update={"entities": [updates.get(e.entity_id, e) for e in layout.entities]})


def install_overflow_valves(layout, plan, reg):
    """Keep each declared sink and gate its intake at its physical upstream tile."""
    if "overflow-valve" not in reg.items:
        return layout
    occupied = {tile: e for e in layout.entities for tile in entity_tiles(e)}
    drains = [e for e in layout.entities if e.kind == "terminal" and e.extra.get("kind") == "fluid"
              and e.extra.get("role") == "consumer" and plan.surplus_mode.get(e.item) == "sink"]
    replacements, pipes, extra_tiles = {}, [], {}
    for terminal in drains:
        x, y = terminal.x, terminal.y
        feeds = [direction for direction, (dx, dy) in DIRS.items()
                 if (pipe := occupied.get((x - dx, y - dy))) and pipe.kind == "pipe"
                 and pipe.fluid == terminal.item and _pipe_allows(pipe, direction)]
        # Retain the original plumbing if a drain has multiple feeds or no clear exit.
        if len(feeds) != 1:
            continue
        direction, = feeds
        downstream = step((x, y), direction)
        if downstream in occupied:
            continue
        occupied[downstream] = terminal
        net_id = f"netfluid:{terminal.item}"
        replacements[terminal.entity_id] = terminal.model_copy(update={"x": downstream[0], "y": downstream[1]})
        pipes.append(Entity(entity_id=f"overflow-valve:{terminal.item}", name="overflow-valve", kind="pipe",
                            layer="pipes", x=x, y=y, direction=direction,
                            item=terminal.item, fluid=terminal.item, net_id=net_id))
        extra_tiles[net_id] = downstream

    def relocate(port):
        if port.block_id not in replacements:
            return port
        terminal = replacements[port.block_id]
        return port.model_copy(update={"x": terminal.x, "y": terminal.y})

    nets = [net.model_copy(update={"sinks": [relocate(p) for p in net.sinks],
                                   "tiles": [list(t) for t in sorted(
                                       set(map(tuple, net.tiles)) | {extra_tiles[net.net_id]})]})
            if net.net_id in extra_tiles else net for net in layout.nets]
    entities = [replacements.get(e.entity_id, e) for e in layout.entities] + pipes
    return layout.model_copy(update={"entities": sorted(entities, key=lambda e: (e.layer, e.entity_id)),
                                    "nets": nets})


def stitch_b3_acid(layout, plan, reg):
    """Cross the corridor between the last unserved B3 processor and the acid manifold."""
    net_id = "netfluid:sulfuric-acid"
    positions = [(x, 23) for x in (*range(136, 141), *range(148, 152))] + [(136, 24), (148, 24)]
    entrance, exit_tile = (137, 24), (147, 24)
    occupied = {tile: e for e in layout.entities for tile in entity_tiles(e)}
    # The surveyed crossing leaves the existing red and green belt routes intact.
    if any(tile in occupied for tile in (*positions, entrance, exit_tile)):
        return layout
    if any(tile not in occupied or occupied[tile].fluid != "sulfuric-acid" for tile in ((141, 23), (152, 23))):
        return layout
    acid = [Entity(entity_id=f"acid-stitch:{x}:{y}", name="pipe", kind="pipe", layer="pipes",
                   x=x, y=y, fluid="sulfuric-acid", net_id=net_id) for x, y in positions]
    for (x, y), role in ((entrance, "input"), (exit_tile, "output")):
        acid.append(Entity(entity_id=f"acid-stitch:{x}:{y}", name="pipe-to-ground", kind="pipe",
                           layer="pipes", x=x, y=y, fluid="sulfuric-acid", net_id=net_id, direction=4,
                           underground=role, pair_id="acid-stitch:137:24", pair_distance=9))
    tiles = set(positions) | {entrance, exit_tile}
    nets = [n.model_copy(update={"tiles": [list(t) for t in sorted(set(map(tuple, n.tiles)) | tiles)]})
            if n.net_id == net_id else n for n in layout.nets]
    candidate = layout.model_copy(update={"entities": sorted(layout.entities + acid,
                                                            key=lambda e: (e.layer, e.entity_id)),
                                          "nets": nets})
    return layout if strict_issues(candidate, plan, reg) else candidate
