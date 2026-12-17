"""Prepare native fluid ports and processor approaches before shared routing."""
from collections import defaultdict

from .fluid_ports import native_connectors
from .validate import DIRS, REV, entity_tiles


def prepare_mixed_ports(entities, blocks, reg):
    occupied = {tile: e for e in entities for tile in entity_tiles(e)}
    machines = defaultdict(list)
    for entity in entities:
        if entity.kind == "machine":
            machines[entity.block_id].append(entity)
    replacements = {}
    prepared = []
    item_fronts = {}
    fluid_fronts = {}
    for block in blocks:
        group = machines[block.block_id]
        native = {}
        if len(group) == 1:
            machine, = group
            native = native_connectors(machine, reg.recipes[block.recipe], reg.machines[machine.name])
        ports = []
        for port in block.ports:
            tile = (port.x, port.y)
            stub = occupied.get(tile)
            if port.kind == "fluid":
                target, direction = native.get((port.role, port.item), (tile, port.direction))
                if (stub is not None and stub.kind == "pipe" and stub.block_id == block.block_id
                        and (target == tile or target not in occupied)):
                    moved = stub.model_copy(update={"x": target[0], "y": target[1]})
                    if target != tile:
                        del occupied[tile]
                    occupied[target] = moved
                    replacements[stub.entity_id] = moved
                    port = port.model_copy(update={"x": target[0], "y": target[1],
                                                   "direction": direction, "side": "NESW"[direction // 4]})
                if target == (port.x, port.y):
                    dx, dy = DIRS[direction]
                    for reach in (1, 2):
                        fluid_fronts[(port.x + reach * dx, port.y + reach * dy)] = port.item
            elif (block.recipe == "processing-unit" and block.template.startswith("parallel|")
                  and stub is not None and stub.kind == "belt" and stub.block_id == block.block_id):
                # The red feed turns along the east wall one tile before the arm.
                # The green feed follows the belt beneath both arms.
                direction = 8 if port.item == "advanced-circuit" else stub.direction
                outward = REV[direction] if port.role == "input" else direction
                dx, dy = DIRS[outward]
                approach = [(port.x + reach * dx, port.y + reach * dy) for reach in (1, 2)]
                if all(t not in occupied and t not in item_fronts for t in approach):
                    port = port.model_copy(update={"direction": direction, "side": "NESW"[outward // 4]})
                    replacements[stub.entity_id] = stub.model_copy(update={"direction": direction})
                    item_fronts.update((t, port.item) for t in approach)
            ports.append(port)
        prepared.append(block.model_copy(update={"ports": ports}))
    # A native pipe front has priority over a distant belt lane reservation.
    item_fronts = {tile: item for tile, item in item_fronts.items() if tile not in fluid_fronts}
    return ([replacements.get(e.entity_id, e) for e in entities], prepared,
            item_fronts, fluid_fronts)


def reserve_production_space(blocks, gap):
    """Keep room beside pipe manifolds and grouped belt exits before annealing."""
    reserved = []
    for block in blocks:
        fluid_ports = [p for p in block.ports if p.kind == "fluid"]
        if fluid_ports:
            sides = {p.side for p in fluid_ports}
            width = block.width + (gap if sides & {"E", "W"} else 0)
            height = block.height + (gap if sides & {"N", "S"} else 0)
        else:
            # A wide production row needs room for its output branch and belt entry.
            width = block.width
            height = block.height + (gap if block.machines > 1 else 0)
        reserved.append(block.model_copy(update={"width": width, "height": height}))
    return reserved


def copper_supply_rows(blocks, count):
    """Place physical outputs near equally loaded bands of copper consumers."""
    from itertools import accumulate

    demand = defaultdict(float)
    for block in blocks:
        for port in block.ports:
            if port.kind == "item" and port.item == "copper-plate" and port.role == "input":
                demand[port.y] += port.flow
    if not demand:
        return ()
    rows = sorted(demand)
    totals = list(accumulate(demand[y] for y in rows))
    choices = []
    for outlet in range(count):
        threshold = totals[-1] * (outlet + 0.5) / count
        row = next(y for y, amount in zip(rows, totals, strict=True) if amount >= threshold)
        choices.append(max(row, choices[-1] + 3) if choices else row)
    return tuple(choices)
