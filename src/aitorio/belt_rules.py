"""Shared belt-lane physics: directions, lane lookup and lane geometry.

This module is the single source of truth for how items occupy belt lanes.
It depends only on the domain model so planner, validator and renderer can all
import it without creating cycles.
"""
from __future__ import annotations

from .model import Entity

# Canonical Factorio directions: 0=N, 4=E, 8=S, 12=W.
DIR_N, DIR_E, DIR_S, DIR_W = 0, 4, 8, 12
DIRS: dict[int, tuple[int, int]] = {
    DIR_N: (0, -1),
    DIR_E: (1, 0),
    DIR_S: (0, 1),
    DIR_W: (-1, 0),
}
REV: dict[int, int] = {DIR_N: DIR_S, DIR_S: DIR_N, DIR_E: DIR_W, DIR_W: DIR_E}


def inserter_drop_lane(target_direction: int, offset: tuple[int, int]) -> int | None:
    """Lane index hit by an inserter drop (far lane).

    Belt lanes are fixed screen halves: horizontal belts use lane 0 = north
    and lane 1 = south; vertical belts use lane 0 = west and lane 1 = east.
    An inserter drops onto the lane furthest from its own side: from north ->
    lane 1 (south/lower), from south -> lane 0 (north/upper).
    """
    ox, oy = offset
    if int(target_direction) in (4, 12):
        if oy < 0:
            return 1
        if oy > 0:
            return 0
    else:
        if ox < 0:
            return 1
        if ox > 0:
            return 0
    return None


def side_load_lane(target_direction: int, offset: tuple[int, int]) -> int | None:
    """Lane index hit by a belt side-load or terminal feed (same-side lane).

    A side-load enters the lane on its own side: from the south into an
    eastbound belt lands on lane 1 (south/lower); from the north lands on
    lane 0 (north/upper).
    """
    ox, oy = offset
    if int(target_direction) in (4, 12):
        if oy < 0:
            return 0
        if oy > 0:
            return 1
    else:
        if ox < 0:
            return 0
        if ox > 0:
            return 1
    return None


def terminal_feed_lane(target_direction: int, offset: tuple[int, int]) -> int | None:
    """Lane fed by a producer terminal side-load (same-side lane)."""
    return side_load_lane(target_direction, offset)


def declared_lanes(entity: Entity) -> list[str] | None:
    """Return explicit lane 0/1 item assignments, or None if not declared."""
    if entity.lanes and len(entity.lanes) == 2 and (
            all(entity.lanes) or (entity.extra or {}).get("lane_optional")):
        return list(entity.lanes)
    return None


def entity_lanes_for_render(entity: Entity) -> list[str]:
    """Lanes exposed by rendering; single-item belts repeat their item on both."""
    if entity.lanes:
        return list(entity.lanes)
    if entity.item:
        return [entity.item, entity.item]
    return []


def lane_assignment(entity: Entity) -> tuple[str, str] | None:
    """Return (lane 0 item, lane 1 item) for a belt/splitter, else None.

    Shared tiles declare two explicit lanes; ordinary single-item belts and
    splitters carry the same item on both lanes.  Explicitly empty painted
    tiles carry nothing and cannot continue a stream.
    """
    if entity.kind not in ("belt", "splitter"):
        return None
    if (entity.extra or {}).get("empty"):
        return None
    lanes = declared_lanes(entity)
    if lanes is not None:
        return (str(lanes[0]), str(lanes[1]))
    item = entity.item or (entity.extra or {}).get("item")
    if item:
        return (str(item), str(item))
    if entity.net_id and entity.net_id.startswith("net:"):
        net_item = entity.net_id[4:]
        if net_item:
            return (net_item, net_item)
    return None


def lane_center_offset(target_direction: int, lane: int) -> tuple[float, float]:
    """Tile-relative centre of one belt lane (east/west or north/south)."""
    if int(target_direction) in (4, 12):
        return 0.5, (0.25 if lane == 0 else 0.75)
    return (0.25 if lane == 0 else 0.75), 0.5


def lane_center(entity: Entity, lane: int) -> tuple[float, float]:
    """Absolute centre of one belt lane on the tile grid."""
    dx, dy = lane_center_offset(entity.direction, lane)
    return entity.x + dx, entity.y + dy


def lane_rect(entity: Entity, lane: int) -> tuple[float, float, float, float]:
    """Rectangle (x, y, width, height) covering one lane half of a belt tile."""
    horizontal = int(entity.direction) in (4, 12)
    offset = lane * 0.5
    if horizontal:
        return entity.x, entity.y + offset, 1.0, 0.5
    return entity.x + offset, entity.y, 0.5, 1.0


def upstream_tile(tile: tuple[int, int], direction: int) -> tuple[int, int]:
    """Tile immediately behind ``tile`` for a belt moving in ``direction``."""
    dx, dy = DIRS[direction]
    return tile[0] - dx, tile[1] - dy


def _normalize_row_side(side: str) -> str:
    key = side.upper()
    if key in ("TOP", "N"):
        return "top"
    if key in ("BOTTOM", "S"):
        return "bottom"
    raise ValueError(f"unsupported row side: {side!r}")


def row_lane_for(side: str, produced: bool) -> int:
    """Lane index on an eastbound row for a produced or supplied item.

    Produced items take the lane on their own edge: top/N -> lane 0,
    bottom/S -> lane 1.  Supplied items use the outer terminal lanes:
    top/N -> lane 1, bottom/S -> lane 0.
    """
    top = _normalize_row_side(side) == "top"
    if produced:
        return 0 if top else 1
    return 1 if top else 0


def produced_output_lane(side: str) -> int:
    """Lane of a produced item leaving the given row side (top/N=0, bottom/S=1)."""
    return row_lane_for(side, produced=True)


def supplied_terminal_lane(side: str) -> int:
    """Lane of a supplied item fed from the given side (top/N=1, bottom/S=0)."""
    return row_lane_for(side, produced=False)


def terminal_side_dy(lane: int) -> int:
    """Y offset from an eastbound belt row to the terminal side feeding a lane.

    Lane 0 is the north half (terminal tile north, -1); lane 1 is the south
    half (terminal tile south, +1).
    """
    return -1 if int(lane) == 0 else 1
