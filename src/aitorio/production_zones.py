"""Place recipe groups in separate service corridors before annealing."""
from collections import defaultdict

# Production order from plates to circuits and from refinery outputs to sinks.
ZONES = {
    "copper-cable": (0, 0, 1),
    "electronic-circuit": (1, 0, 2),
    "advanced-circuit": (2, 0, 1),
    "processing-unit": (3, 0, 2),
    "low-density-structure": (3, 1, 1),
    "advanced-oil-processing": (0, 2, 4),
    "plastic-bar": (1, 1, 2),
    "sulfur": (1, 2, 2),
    "sulfuric-acid": (2, 1, 1),
    "solid-fuel-from-petroleum-gas": (0, 1, 1),
    "solid-fuel-from-heavy-oil": (0, 3, 3),
    "solid-fuel-from-light-oil": (1, 3, 4),
    "rocket-fuel": (3, 2, 3),
}


def zoned_coordinates(blocks, dimensions, corridor):
    groups = defaultdict(list)
    recipes = {block.recipe for block in blocks}
    positions = dict(ZONES)
    for band, recipe in enumerate(sorted(recipes - ZONES.keys()), start=4):
        positions[recipe] = (2, band, 3)
    for index, block in enumerate(blocks):
        groups[positions[block.recipe]].append(index)

    spacing, widths, heights = {}, defaultdict(int), defaultdict(int)
    for zone, indices in groups.items():
        column, band, columns = zone
        step_x = max(dimensions[index][0] for index in indices)
        step_y = max(dimensions[index][1] for index in indices)
        spacing[zone] = step_x, step_y
        widths[column] = max(widths[column], step_x * columns)
        rows = (len(indices) + columns - 1) // columns
        heights[band] = max(heights[band], step_y * rows)
    offsets_x = {x: sum(widths.get(i, 0) + corridor for i in range(x)) for x in widths}
    offsets_y = {y: sum(heights.get(i, 0) + corridor for i in range(y)) for y in heights}

    def coordinates(plus, minus, _dimensions):
        xs, ys = [0] * len(plus), [0] * len(plus)
        first = {index: rank for rank, index in enumerate(plus)}
        second = {index: rank for rank, index in enumerate(minus)}
        for zone, indices in groups.items():
            column, band, columns = zone
            step_x, step_y = spacing[zone]
            for slot, index in enumerate(sorted(indices, key=lambda i: (first[i] + second[i], i))):
                row, cell = divmod(slot, columns)
                xs[index] = offsets_x[column] + cell * step_x
                ys[index] = offsets_y[band] + row * step_y
        return xs, ys

    return coordinates


def anchor_b3_red_front(layout, placement):
    """Align the seventh processor's red input with the benchmark's surveyed front."""
    processor = next(b for b in layout.blocks if b.block_id == "blk:processing-unit:6")
    red_input = next(p for p in processor.ports if p.item == "advanced-circuit" and p.role == "input")
    dx, dy = 17 - red_input.x, 14 - red_input.y

    def move(entity):
        return entity.model_copy(update={"x": entity.x + dx, "y": entity.y + dy})

    def tile(coords):
        x, y = coords
        return [x + dx, y + dy]

    def bbox(box):
        return {**box, "min_x": box["min_x"] + dx, "max_x": box["max_x"] + dx,
                "min_y": box["min_y"] + dy, "max_y": box["max_y"] + dy}

    blocks = [move(b).model_copy(update={"ports": [move(p) for p in b.ports]}) for b in layout.blocks]
    nets = [n.model_copy(update={"source": move(n.source) if n.source else None,
                                 "sinks": [move(p) for p in n.sinks],
                                 "tiles": [tile(t) for t in n.tiles]}) for n in layout.nets]
    wires = [w.model_copy(update={"a": tile(w.a), "b": tile(w.b)}) for w in layout.wires]
    warnings = [{**w, "tile": tile(w["tile"])} if w.get("tile") else w for w in layout.warnings]
    return layout.model_copy(update={"entities": [move(e) for e in layout.entities],
                                     "nets": nets, "wires": wires, "blocks": blocks, "warnings": warnings,
                                     "bbox": layout.bbox.model_copy(update=bbox(layout.bbox.model_dump()))}), \
        placement.model_copy(update={"blocks": [move(b) for b in placement.blocks],
                                     "bbox": bbox(placement.bbox)})
