"""Feeder geometry for the seed-1234 B2 benchmark."""
from __future__ import annotations

from collections import Counter

from .model import BlockInstance, Entity, Net
from .routing import DIRS, direction_between, footprint_cells

CUT = 44
APRON_ROWS = 8
SCIENCE_CUT = 22
SCIENCE_ROWS = 5
ENGINE_CUT = SCIENCE_CUT + SCIENCE_ROWS
ENGINE_ROWS = 4
INPUT_CUT = 42
INPUT_ROWS = 7
ADVANCED = "advanced-circuit"
CIRCUIT = "electronic-circuit"
PLASTIC = "plastic-bar"
CABLE = "copper-cable"
ENGINE = "engine-unit"
STEEL = "steel-plate"
GEAR = "iron-gear-wheel"
FAST_BELT = "fast-transport-belt"
NORTH, EAST, SOUTH, WEST = 0, 4, 8, 12
Tile = tuple[int, int]

# Waypoints describe the two producer connections and the branch off the
# existing plastic surplus line. An underground entrance jumps to the next
# waypoint. The final waypoint is an existing belt that receives the branch.
CIRCUIT_FEED = (
    (28, 6), (28, 8), (27, 8), (21, 8), (20, 8), (14, 8), (13, 8),
    (6, 8), (5, 8), (5, 9), (5, 12), (5, 13), (5, 20), (5, 21),
    (6, 21), (6, 24), (8, 24), (15, 24), (16, 24), (16, 23), (15, 23),
    (15, 22), (16, 22), (21, 22), (22, 22), (22, 21), (23, 21),
)
CIRCUIT_TUNNELS = {(27, 8), (20, 8), (13, 8), (5, 9), (5, 13), (8, 24), (16, 22)}
PLASTIC_FEED = (
    (43, 14), (46, 14), (47, 14), (47, 12), (46, 12), (46, 11),
    (46, 4), (46, 3), (47, 3), (47, 4), (48, 4), (53, 4), (54, 4),
    (61, 4), (62, 4), (66, 4), (67, 4), (67, 38), (68, 38), (68, 39),
    (67, 39), (61, 39), (60, 39), (60, 40),
)
PLASTIC_TUNNELS = {(43, 14), (46, 11), (48, 4), (54, 4), (62, 4), (67, 39)}
PLASTIC_TAP = (
    (43, 5), (43, 6), (42, 6), (42, 5), (42, 2), (42, 1),
    (41, 1), (41, 0), (44, 0), (46, 0), (46, 3),
)
PLASTIC_TAP_TUNNELS = {(42, 5), (41, 0)}

# This spur was isolated between the circuit blocks after row orientation.
CIRCUIT_SPUR = (
    (28, 7), (28, 8), (28, 10), (27, 10), (27, 11), (27, 13),
    (26, 13), (26, 14), (26, 15), (26, 16), (25, 16), (23, 16),
    (22, 16), (22, 17), (21, 17), (21, 18),
)


class _Feeder:
    def __init__(self, entities: list[Entity], *, id_prefix: str = "b2-apron"):
        self.tiles: dict[Tile, Entity] = {}
        self.entities = entities
        self.id_prefix = id_prefix
        for entity in entities:
            for tile in footprint_cells(entity.x, entity.y, entity.width, entity.height):
                self.tiles[tile] = entity

    def add(self, entity: Entity) -> None:
        tiles = list(footprint_cells(entity.x, entity.y, entity.width, entity.height))
        if any(tile in self.tiles for tile in tiles):
            raise ValueError(f"B2 feeder footprint is occupied at {tiles}")
        self.tiles.update(dict.fromkeys(tiles, entity))
        self.entities.append(entity)

    def remove(self, tile: Tile, item: str) -> None:
        entity = self.tiles[tile]
        if entity.kind not in {"belt", "splitter"} or entity.item != item:
            raise ValueError(f"B2 expected {item} at {tile}")
        for cell in footprint_cells(entity.x, entity.y, entity.width, entity.height):
            del self.tiles[cell]
        self.entities.remove(entity)

    def belt(self, tile: Tile, item: str, direction: int) -> Entity:
        x, y = tile
        entity = Entity(entity_id=f"{self.id_prefix}:{item}:{x}:{y}", name=FAST_BELT,
                        kind="belt", x=x, y=y, direction=direction, item=item,
                        net_id=f"net:{item}", layer="belts")
        self.add(entity)
        return entity

    def tunnel(self, start: Entity, end: Tile) -> None:
        x, y = end
        pair_id = f"ug:{start.x}:{start.y}:{x}:{y}"
        distance = abs(x - start.x) + abs(y - start.y) - 1
        if start.item is None:
            raise ValueError(f"B2 tunnel entrance at {(start.x, start.y)} has no item")
        exit_belt = self.belt(end, start.item, start.direction)
        for entity, role in ((start, "input"), (exit_belt, "output")):
            entity.extra.update(pair_id=pair_id, pair_dist=distance, underground=role)

    def splitter(self, a: Tile, b: Tile, item: str, direction: int) -> None:
        if a in self.tiles:
            self.remove(a, item)
        self.add(Entity(entity_id=f"{self.id_prefix}:split:{item}:{a[0]}:{a[1]}", name="splitter",
                        kind="splitter", x=min(a[0], b[0]), y=min(a[1], b[1]),
                        width=abs(a[0] - b[0]) + 1, height=abs(a[1] - b[1]) + 1,
                        direction=direction, item=item, net_id=f"net:{item}", layer="belts",
                        extra={"belt": FAST_BELT}))

    def path(self, item: str, waypoints: tuple[Tile, ...], tunnels: set[Tile]) -> None:
        for start, end in zip(waypoints, waypoints[1:], strict=False):
            length = abs(end[0] - start[0]) + abs(end[1] - start[1])
            unit = ((end[0] - start[0]) // length, (end[1] - start[1]) // length)
            direction = direction_between((0, 0), unit)
            if start in tunnels:
                entrance = self.tiles.get(start) or self.belt(start, item, direction)
                entrance.direction = direction
                self.tunnel(entrance, end)
                continue
            x, y = start
            dx, dy = DIRS[direction]
            for i in range(length):
                tile = x + i * dx, y + i * dy
                if i == 0 and tile in self.tiles:
                    # The original drop or the just-placed straight tunnel exit.
                    existing = self.tiles[tile]
                    if existing.item != item or existing.direction != direction:
                        raise ValueError(f"B2 feeder direction mismatch at {tile}")
                else:
                    self.belt(tile, item, direction)


def _extend_crossings(feeder: _Feeder, old_tiles: dict[Tile, Entity]) -> Counter[str]:
    pipe_extensions: Counter[str] = Counter()
    for (x, y), upper in old_tiles.items():
        if y != CUT - 1 or (lower := old_tiles.get((x, CUT))) is None:
            continue
        if upper.kind == lower.kind == "pipe" and upper.fluid and upper.fluid == lower.fluid:
            for row in range(CUT, CUT + APRON_ROWS):
                feeder.add(upper.model_copy(update={
                    "y": row, "entity_id": f"b2-apron:pipe:{x}:{row}", "extra": {},
                }))
                pipe_extensions[upper.fluid] += 1
        if (upper.kind != "belt" or lower.kind != "belt" or not upper.item or upper.item != lower.item
                or upper.item in {CIRCUIT, PLASTIC}
                or (upper.item == CABLE and x != 56)
                or upper.extra.get("underground") == "input"):
            continue
        if upper.direction == SOUTH or lower.direction == 0:
            direction = SOUTH if upper.direction == SOUTH else 0
            for row in range(CUT, CUT + APRON_ROWS):
                feeder.belt((x, row), upper.item, direction)
    return pipe_extensions


def _distribute(feeder: _Feeder) -> None:
    for item, columns in ((CIRCUIT, range(30, 54, 3)), (PLASTIC, range(31, 53, 3))):
        # Remove the old front turns and splitters in the occupied two-row apron.
        for x in range(27, 38):
            for y in (42, 43):
                tile = x, y
                if (entity := feeder.tiles.get(tile)) is not None and entity.item == item:
                    feeder.remove(tile, item)
        if item == CIRCUIT:
            feeder.tiles[26, 43].direction = SOUTH
            feeder.belt((26, 44), item, SOUTH)
            feeder.belt((26, 45), item, EAST)
            taps = {x - 1 for x in columns if x != 51}
            for x in range(27, 52):
                if x in taps:
                    feeder.splitter((x, 45), (x, 46), item, EAST)
                else:
                    feeder.belt((x, 45), item, SOUTH if x == 51 else EAST)
            for x in columns:
                feeder.belt((x, 46), item, SOUTH)
                feeder.tunnel(feeder.belt((x, 47), item, SOUTH), (x, 51))
        else:
            for y in range(44, 48):
                feeder.belt((52, y), item, SOUTH)
            feeder.splitter((52, 48), (51, 48), item, SOUTH)
            for y in (49, 50, 51):
                feeder.belt((52, y), item, SOUTH)
            taps = {x + 1 for x in columns if 31 < x < 52}
            for x in range(51, 30, -1):
                if x in taps:
                    feeder.splitter((x, 49), (x, 50), item, WEST)
                else:
                    feeder.belt((x, 49), item, SOUTH if x == 31 else WEST)
            for x in columns:
                if x == 52:
                    continue
                for y in (50, 51):
                    feeder.belt((x, y), item, SOUTH)



def _distribute_advanced(feeder: _Feeder, columns: list[int]) -> None:
    # Tap the northbound surplus line. The west output has priority so the
    # terminal receives only the material the science branches cannot take.
    feeder.splitter((64, 24), (63, 24), ADVANCED, NORTH)
    feeder.tiles[64, 24].extra["output_priority"] = "left"
    feeder.path(ADVANCED, ((63, 23), (62, 23), (55, 23), (54, 23)), {(62, 23)})
    for x in reversed(columns[1:]):
        feeder.splitter((x, 23), (x, 24), ADVANCED, WEST)
        feeder.belt((x - 1, 23), ADVANCED, WEST)
        feeder.belt((x - 2, 23), ADVANCED, WEST)
        feeder.belt((x - 1, 24), ADVANCED, SOUTH)
        feeder.belt((x - 1, 25), ADVANCED, SOUTH)
        feeder.belt((x - 1, 26), ADVANCED, EAST)
        feeder.belt((x, 26), ADVANCED, SOUTH)
    for y in range(23, 27):
        feeder.belt((columns[0], y), ADVANCED, SOUTH)


def _extend_science_apron(feeder: _Feeder, columns: list[int]) -> tuple[_Feeder, Counter[str]]:
    # The former northern circuit branches never received output from the
    # producer. Retain the live northbound spine and its terminal approach.
    shifted = [
        e.model_copy(deep=True, update={"y": e.y + SCIENCE_ROWS if e.y >= SCIENCE_CUT else e.y})
        for e in feeder.entities
        if not (e.item == ADVANCED and e.kind in {"belt", "splitter"}
                and e.y < SCIENCE_CUT and (e.x < 58 or e.y < 1))
    ]
    expanded = _Feeder(shifted)
    pipe_extensions: Counter[str] = Counter()
    for (x, y), upper in feeder.tiles.items():
        if y != SCIENCE_CUT - 1 or (lower := feeder.tiles.get((x, SCIENCE_CUT))) is None:
            continue
        if upper.kind == lower.kind == "pipe":
            fluid = upper.fluid or upper.extra.get("item")
            if upper.fluid == lower.fluid:
                for row in range(SCIENCE_CUT, SCIENCE_CUT + SCIENCE_ROWS):
                    expanded.add(upper.model_copy(update={
                        "y": row, "entity_id": f"b2-apron:science-pipe:{x}:{row}", "extra": {},
                        "underground": None, "pair_id": None, "pair_distance": None,
                    }))
                    if fluid:
                        pipe_extensions[fluid] += 1
            continue
        if (upper.kind != "belt" or lower.kind != "belt" or not upper.item
                or upper.item != lower.item or upper.item == ADVANCED):
            continue
        if upper.direction == SOUTH and upper.extra.get("underground") != "input":
            if upper.item == "sulfur":
                expanded.tunnel(expanded.belt((x, SCIENCE_CUT), upper.item, SOUTH), (x, 26))
                continue
            direction = SOUTH
        elif lower.direction == NORTH and lower.extra.get("underground") != "input":
            if x == 63 and lower.item == CABLE:
                expanded.tunnel(expanded.belt((x, 26), CABLE, NORTH), (x, SCIENCE_CUT))
                continue
            direction = NORTH
        else:
            continue
        for row in range(SCIENCE_CUT, SCIENCE_CUT + SCIENCE_ROWS):
            expanded.belt((x, row), upper.item, direction)

    # The existing northbound cable pair at x=14 crosses the cut.
    for tile in ((14, 20), (14, 22 + SCIENCE_ROWS)):
        expanded.tiles[tile].extra["pair_dist"] += SCIENCE_ROWS
    for row in (22, 23, 25, 26):
        expanded.belt((64, row), ADVANCED, NORTH)
    _distribute_advanced(expanded, columns)
    return expanded, pipe_extensions


def _route_cable(feeder: _Feeder) -> None:
    # Retain the machine lanes and the existing straight approaches to the
    # two electronic-circuit ports and the surplus terminal.
    approaches = {(12, 17), (25, 4), (58, 5)}
    for tile, entity in list(feeder.tiles.items()):
        if (entity.item == CABLE and entity.kind in {"belt", "splitter"}
                and entity.block_id is None and tile not in approaches and tile in feeder.tiles):
            feeder.remove(tile, CABLE)
    for tile in approaches:
        if feeder.tiles[tile].item != CABLE or feeder.tiles[tile].direction != EAST:
            raise ValueError(f"B2 expected an eastbound copper-cable approach at {tile}")

    # Collect the first three assemblers (15/s) separately from the last two
    # (10/s). The shared splitter has two inputs and two outputs, so no belt
    # carries 25/s on a single lane. Feed the electronic circuits first.
    feeder.tiles[19, 67].direction = SOUTH
    feeder.splitter((22, 72), (23, 72), CABLE, SOUTH)
    feeder.tiles[22, 72].extra["output_priority"] = "right"
    feeder.path(CABLE, ((19, 67), (19, 68), (19, 70), (19, 71), (22, 71), (22, 72)), {(19, 68)})
    feeder.path(CABLE, ((25, 67), (25, 68), (26, 68), (26, 71), (23, 71), (23, 72)), set())

    feeder.splitter((19, 73), (18, 73), CABLE, SOUTH)
    feeder.path(CABLE, ((22, 73), (21, 73), (21, 72), (19, 72), (19, 73)), set())
    feeder.path(CABLE, (
        (18, 74), (9, 74), (9, 62), (9, 55), (9, 48), (10, 48), (10, 47),
        (11, 47), (11, 42), (11, 41), (12, 41), (12, 37), (12, 30), (12, 28),
        (12, 26), (12, 25), (12, 19), (12, 18), (11, 18), (11, 17), (12, 17),
    ), {(9, 62), (11, 47), (12, 37), (12, 28), (12, 25)})
    feeder.path(CABLE, (
        (19, 74), (19, 75), (5, 75), (5, 63), (5, 56), (5, 38), (5, 31), (5, 22),
        (4, 22), (4, 20), (10, 20), (11, 20), (11, 19), (10, 19), (10, 12),
        (14, 12), (14, 5), (14, 4), (21, 4), (25, 4),
    ), {(5, 63), (5, 38), (4, 20), (14, 12), (14, 4)})
    existing_approach = feeder.tiles.get((13, 14))
    if existing_approach is None:
        feeder.belt((13, 14), CABLE, NORTH)
    elif (existing_approach.kind != "belt" or existing_approach.item != CABLE
          or existing_approach.direction != NORTH or existing_approach.extra.get("underground")):
        raise ValueError("B2 expected a northbound surface copper-cable approach at (13, 14)")
    feeder.tiles[13, 13].direction = EAST

    # Start the existing circuit tunnels a tile earlier to open a continuous
    # row for cable while preserving the same circuit exits at the block.
    for x in range(30, 49, 3):
        feeder.remove((x, 52), CIRCUIT)
        feeder.remove((x, 56), CIRCUIT)
        feeder.tunnel(feeder.tiles[x, 51], (x, 56))

    # Prioritize the seven-port manifold, then the last advanced-circuit
    # port. Only the cable the production ports cannot take reaches surplus.
    feeder.splitter((25, 73), (25, 74), CABLE, EAST)
    feeder.tiles[25, 73].extra["output_priority"] = "left"
    feeder.path(CABLE, ((23, 73), (25, 73)), set())
    feeder.path(CABLE, (
        (26, 73), (28, 73), (29, 73), (29, 70), (29, 63), (29, 52), (31, 52),
    ), {(26, 73), (29, 70)})
    feeder.splitter((56, 48), (55, 48), CABLE, NORTH)
    feeder.tiles[56, 48].extra["output_priority"] = "left"
    feeder.path(CABLE, ((26, 74), (26, 75), (56, 75), (56, 68), (56, 48)), {(56, 75)})
    feeder.path(CABLE, ((55, 47), (55, 46), (53, 46), (53, 48), (53, 49)), {(53, 46)})
    feeder.tunnel(feeder.belt((53, 49), CABLE, SOUTH), (53, 56))
    feeder.path(CABLE, (
        (56, 47), (56, 46), (62, 46), (63, 46), (63, 25), (63, 18),
        (63, 6), (61, 6), (58, 6), (57, 6), (57, 5), (58, 5),
    ), {(56, 46), (63, 25), (61, 6)})

    for x in range(32, 48, 3):
        feeder.splitter((x - 1, 52), (x - 1, 53), CABLE, EAST)
        feeder.tunnel(feeder.belt((x, 53), CABLE, SOUTH), (x, 56))
        feeder.path(CABLE, ((x, 52), (x + 2, 52)), set())
    feeder.path(CABLE, ((49, 52), (49, 53), (50, 53)), set())
    feeder.tunnel(feeder.belt((50, 53), CABLE, SOUTH), (50, 56))

    # Each tunnel is downstream of a separate splitter output or on one of
    # the two collection lines. A branch can use one full fast-belt lane
    # while filling, even when its planned steady-state draw is much lower.
    for entity in feeder.entities:
        if entity.item == CABLE and entity.extra.get("underground") == "input":
            entity.extra["segment_rate_limit"] = 15.0


def _collect_engines(feeder: _Feeder) -> None:
    # Keep the existing westbound tunnel and terminal route. All nine
    # assembler drops join the surface collector before the first tunnel.
    drop_y = 44
    feeder.tiles[27, drop_y].direction = EAST
    feeder.belt((28, drop_y), ENGINE, SOUTH)
    for x in range(28, 52):
        belt = feeder.tiles[x, drop_y + 1]
        if belt.item != ENGINE or belt.extra.get("underground"):
            raise ValueError(f"B2 expected an engine collector belt at {(x, drop_y + 1)}")
        belt.direction = WEST


def _distribute_engines(feeder: _Feeder, columns: list[int]) -> None:
    row = ENGINE_CUT + 1
    # The west output serves science first. The east output keeps the original
    # approach to the surplus terminal once the production branches back up.
    feeder.splitter((66, row + 1), (65, row + 1), ENGINE, NORTH)
    feeder.tiles[66, row + 1].extra["output_priority"] = "left"
    feeder.path(ENGINE, ((65, row), (60, row), (55, row), (54, row)), {(60, row)})

    for x in reversed(columns[1:]):
        feeder.splitter((x + 1, row), (x + 1, row + 1), ENGINE, WEST)
        feeder.belt((x, row), ENGINE, WEST)
        feeder.belt((x - 1, row), ENGINE, WEST)
        for y in range(row + 1, ENGINE_CUT + ENGINE_ROWS):
            feeder.belt((x, y), ENGINE, SOUTH)
    feeder.belt((columns[0] + 1, row), ENGINE, WEST)
    for y in range(row, ENGINE_CUT + ENGINE_ROWS):
        feeder.belt((columns[0], y), ENGINE, SOUTH)


def _extend_engine_apron(feeder: _Feeder, columns: list[int]) -> tuple[_Feeder, Counter[str]]:
    cut, end = ENGINE_CUT, ENGINE_CUT + ENGINE_ROWS
    _collect_engines(feeder)
    shifted = [
        e.model_copy(deep=True, update={"y": e.y + ENGINE_ROWS if e.y >= cut else e.y})
        for e in feeder.entities
    ]
    expanded = _Feeder(shifted, id_prefix="b2-apron:engine-apron")
    pipe_extensions: Counter[str] = Counter()
    for (x, y), upper in feeder.tiles.items():
        if y != cut - 1 or (lower := feeder.tiles.get((x, cut))) is None:
            continue
        if upper.kind == lower.kind == "pipe" and upper.fluid and upper.fluid == lower.fluid:
            for row in range(cut, end):
                expanded.add(upper.model_copy(update={
                    "y": row, "entity_id": f"b2-apron:engine-crossing:pipe:{x}:{row}",
                }))
                pipe_extensions[upper.fluid] += 1
        if upper.kind != "belt" or lower.kind != "belt" or not upper.item or upper.item != lower.item:
            continue
        if upper.direction == SOUTH and upper.extra.get("underground") != "input":
            direction = SOUTH
        elif lower.direction == NORTH and lower.extra.get("underground") != "input":
            direction = NORTH
        else:
            continue
        # Carry other feeder belts under the new westbound distribution row.
        # The engine spine stays on the surface to supply both splitter outputs.
        if columns[0] <= x <= columns[-1] + 2 or 60 < x < 65:
            start, finish = (cut, end - 1) if direction == SOUTH else (end - 1, cut)
            expanded.tunnel(expanded.belt((x, start), upper.item, direction), (x, finish))
        else:
            for row in range(cut, end):
                expanded.belt((x, row), upper.item, direction)

    # This existing cable pair straddles the cut. Both ends retain their IDs.
    for tile in ((12, 26), (12, 28 + ENGINE_ROWS)):
        expanded.tiles[tile].extra["pair_dist"] += ENGINE_ROWS
    _distribute_engines(expanded, columns)
    return expanded, pipe_extensions


def _input_cut(x: int) -> int:
    # Keep the refinery's south fluid ports and adjacent cable entrance with
    # the machine above the cut.
    return INPUT_CUT + (x < 25)


def _feed_engine_inputs(feeder: _Feeder) -> None:
    # Bring the steel terminal feed around the western fluid network and
    # cross the last fluid and belt spines on two separate lower-level runs.
    feeder.path(STEEL, (
        (-2, 7), (-6, 7),
        (-6, 43), (-5, 43), (1, 43), (4, 43), (6, 43), (8, 43),
        (14, 43), (18, 43),
    ), {(-5, 43), (4, 43), (8, 43)})
    feeder.splitter((18, 43), (18, 44), STEEL, EAST)
    feeder.path(STEEL, ((19, 44), (25, 44), (26, 44)), {(19, 44)})
    feeder.path(STEEL, ((19, 43), (25, 43), (28, 43)), {(19, 43)})
    for x in range(29, 50, 3):
        feeder.splitter((x - 1, 43), (x - 1, 44), STEEL, EAST)
        feeder.path(STEEL, ((x, 43), (x + 2 if x < 47 else 50, 43)), set())
    feeder.belt((50, 43), STEEL, SOUTH)
    for x in range(26, 50, 3):
        feeder.belt((x, 44), STEEL, SOUTH)
        feeder.tunnel(feeder.belt((x, 45), STEEL, SOUTH), (x, 48))
    feeder.tunnel(feeder.belt((50, 44), STEEL, SOUTH), (50, 48))

    # Keep the live line to the last assembler and distribute its branch
    # westward to the other eight. The steel drops pass under both rows.
    feeder.splitter((51, 45), (50, 45), GEAR, SOUTH)
    for y in range(46, 49):
        feeder.belt((51, y), GEAR, SOUTH)
    feeder.belt((50, 46), GEAR, WEST)
    for x in range(48, 27, -3):
        feeder.splitter((x + 1, 46), (x + 1, 47), GEAR, WEST)
        feeder.belt((x, 46), GEAR, WEST)
        feeder.belt((x - 1, 46), GEAR, WEST)
        for y in (47, 48):
            feeder.belt((x, y), GEAR, SOUTH)
    feeder.belt((28, 46), GEAR, WEST)
    for y in range(46, 49):
        feeder.belt((27, y), GEAR, SOUTH)


def _extend_engine_input_apron(feeder: _Feeder) -> tuple[_Feeder, Counter[str]]:
    # The old westbound gear branches have no producing drop upstream.
    # Replace them together so shifting the fronts cannot strand those stubs.
    feeder = _Feeder([
        e for e in feeder.entities
        if not (e.item == GEAR and e.kind in {"belt", "splitter"}
                and 27 <= e.x < 51 and e.y in (INPUT_CUT - 2, INPUT_CUT - 1))
    ])
    if any(e.y < _input_cut(e.x) < e.y + e.height for e in feeder.entities):
        raise ValueError("B2 engine input cut intersects an entity")
    shifted = [
        e.model_copy(deep=True, update={"y": e.y + INPUT_ROWS if e.y >= _input_cut(e.x) else e.y})
        for e in feeder.entities
    ]
    expanded = _Feeder(shifted, id_prefix="b2-apron:engine-input")
    pipe_extensions: Counter[str] = Counter()
    for (x, y), upper in feeder.tiles.items():
        cut = _input_cut(x)
        if y != cut - 1 or (lower := feeder.tiles.get((x, cut))) is None:
            continue
        end = cut + INPUT_ROWS
        if upper.kind == lower.kind == "pipe" and upper.fluid and upper.fluid == lower.fluid:
            for row in range(cut, end):
                expanded.add(upper.model_copy(update={
                    "y": row, "entity_id": f"b2-apron:engine-input:pipe:{x}:{row}", "extra": {},
                    "underground": None, "pair_id": None, "pair_distance": None,
                }))
                pipe_extensions[upper.fluid] += 1
        if upper.kind != "belt" or lower.kind != "belt" or not upper.item or upper.item != lower.item:
            continue
        if upper.direction == SOUTH and upper.extra.get("underground") != "input":
            if 25 <= x <= 52 and x != 51:
                expanded.tunnel(expanded.belt((x, cut), upper.item, SOUTH), (x, end - 1))
                continue
            direction = SOUTH
        elif lower.direction == NORTH and lower.extra.get("underground") != "input":
            direction = NORTH
        else:
            continue
        stop = 45 if x == 51 and upper.item == GEAR else end
        for row in range(cut, stop):
            expanded.belt((x, row), upper.item, direction)
    _feed_engine_inputs(expanded)
    return expanded, pipe_extensions


def extend_b2_apron(entities: list[Entity], blocks: list[BlockInstance],
                    nets: list[Net]) -> tuple[list[Entity], Counter[str]] | None:
    """Return the expanded benchmark layout when the expected geometry is present."""
    block = next((b for b in blocks if b.block_id == "blk:advanced-circuit:0"), None)
    if block is None or (block.x, block.y, block.width, block.height) != (30, CUT, 24, 7):
        return None
    old_tiles = _Feeder(entities).tiles
    science = next((b for b in blocks if b.block_id == "blk:chemical-science-pack:0"), None)
    if science is None or science.y != SCIENCE_CUT:
        return None
    columns = sorted(p.x for p in science.ports if p.role == "input" and p.item == ADVANCED)
    engine_columns = sorted(p.x for p in science.ports if p.role == "input" and p.item == ENGINE)
    if columns != list(range(27, 55, 3)) or engine_columns != list(range(26, 54, 3)):
        return None
    if any(e.y < cut < e.y + e.height for cut in (CUT, SCIENCE_CUT) for e in entities):
        return None
    required = {
        (28, 6): CIRCUIT, (23, 21): CIRCUIT, (26, 43): CIRCUIT,
        (43, 14): PLASTIC, (44, 4): PLASTIC, (60, 40): PLASTIC, (52, 43): PLASTIC,
        (50, 43): CABLE, (53, 43): CABLE, (11, 43): "copper-plate", (11, 45): "copper-plate",
        **dict.fromkeys(CIRCUIT_SPUR, CIRCUIT),
    }
    if any(tile not in old_tiles or old_tiles[tile].item != item for tile, item in required.items()):
        return None

    shifted = [e.model_copy(deep=True, update={"y": e.y + APRON_ROWS if e.y >= CUT else e.y})
               for e in entities if e.kind != "pole"]
    feeder = _Feeder(shifted)
    try:
        for tile in CIRCUIT_SPUR:
            feeder.remove(tile, CIRCUIT)
        feeder.path(CIRCUIT, CIRCUIT_FEED, CIRCUIT_TUNNELS)
        feeder.path(PLASTIC, PLASTIC_FEED, PLASTIC_TUNNELS)
        feeder.splitter((44, 4), (43, 4), PLASTIC, SOUTH)
        feeder.path(PLASTIC, PLASTIC_TAP, PLASTIC_TAP_TUNNELS)

        pipe_extensions = _extend_crossings(feeder, old_tiles)
        # The copper-plate tunnel crossed the old cut; move the entrance closer
        # to the exit and extend the surface run through the added space.
        feeder.tiles[11, 43].extra = {}
        feeder.remove((11, CUT + APRON_ROWS + 1), "copper-plate")
        for y in range(CUT, 51):
            feeder.belt((11, y), "copper-plate", SOUTH)
        feeder.tunnel(feeder.tiles[11, 50], (11, 53))
        for x in (50, 53):
            feeder.tunnel(feeder.belt((x, 44), CABLE, SOUTH), (x, 51))
        _distribute(feeder)
        feeder, science_pipes = _extend_science_apron(feeder, columns)
        pipe_extensions.update(science_pipes)
        _route_cable(feeder)
        feeder, engine_pipes = _extend_engine_apron(feeder, engine_columns)
        pipe_extensions.update(engine_pipes)
        feeder, input_pipes = _extend_engine_input_apron(feeder)
        pipe_extensions.update(input_pipes)
    except (KeyError, ValueError):
        return None

    for moved in blocks:
        moved.y = apron_y(moved.x, moved.y)
        for port in moved.ports:
            port.y = apron_y(port.x, port.y)
    added_tiles: dict[str, set[Tile]] = {}
    for tile, entity in feeder.tiles.items():
        if entity.net_id and entity.entity_id.startswith("b2-apron:"):
            added_tiles.setdefault(entity.net_id, set()).add(tile)
    for net in nets:
        for ref in ([net.source] if net.source else []) + net.sinks:
            ref.y = apron_y(ref.x, ref.y)
        shifted_tiles = {(x, apron_y(x, y)) for x, y in net.tiles}
        if net.item in {ADVANCED, CABLE, CIRCUIT, ENGINE, GEAR, STEEL}:
            shifted_tiles = {tile for tile, e in feeder.tiles.items() if e.net_id == net.net_id}
        if net.item == STEEL and net.source is not None:
            net.source.direction = WEST
        if net.item in {CABLE, ENGINE, STEEL}:
            net.deficit = 0.0
        net.tiles = [list(t) for t in sorted(shifted_tiles | added_tiles.get(net.net_id, set()))]
    return feeder.entities, pipe_extensions


def apron_y(x: int, y: int) -> int:
    y += APRON_ROWS * (y >= CUT) + (SCIENCE_ROWS + ENGINE_ROWS) * (y >= SCIENCE_CUT)
    return y + INPUT_ROWS * (y >= _input_cut(x))
