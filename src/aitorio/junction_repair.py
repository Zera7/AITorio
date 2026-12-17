"""Repair junctions with a single usable entry on a crowded production layout."""
from collections import Counter

from .model import Entity
from .router_v2 import issue_key, step, strict_issues
from .validate import DIRS, REV, entity_tiles


def remove_shadowed_gapfills(layout, plan, reg):
    """Remove generated filler belts fully replaced by same-direction splitter lanes."""
    splitters = {tile: e for e in layout.entities if e.kind == "splitter"
                 for tile in entity_tiles(e)}
    covered = []
    for entity in layout.entities:
        if entity.kind != "belt" or not entity.extra.get("gapfill") or entity.block_id:
            continue
        splitter = splitters.get((entity.x, entity.y))
        if (splitter and splitter.net_id == entity.net_id
                and splitter.direction == entity.direction):
            covered.append(entity.entity_id)
    if not covered:
        return layout, []
    candidate = layout.model_copy(update={
        "entities": [e for e in layout.entities if e.entity_id not in covered],
    })
    before = Counter(map(issue_key, strict_issues(layout, plan, reg)))
    after = Counter(map(issue_key, strict_issues(candidate, plan, reg)))
    if after - before or sum(after.values()) >= sum(before.values()):
        return layout, []
    return candidate, [{"removed_gapfills": covered, "before": sum(before.values()),
                        "after": sum(after.values())}]


def reconnect_junctions(layout, plan, reg, belt_name):
    layout, repaired = remove_shadowed_gapfills(layout, plan, reg)
    findings = strict_issues(layout, plan, reg)
    keys = Counter(map(issue_key, findings))
    suspects = {eid for issue in findings
                if issue.code in {"splitter_no_output", "splitter_output_net"}
                for eid in issue.entity_ids}
    for splitter in layout.entities:
        if splitter.kind != "splitter" or splitter.entity_id not in suspects:
            continue
        occupied = {tile: e for e in layout.entities for tile in entity_tiles(e)}
        cells = sorted(entity_tiles(splitter))
        entries = []
        exits = []
        for tile in cells:
            for direction in DIRS:
                neighbor = occupied.get(step(tile, direction))
                if not neighbor or neighbor.kind != "belt" or neighbor.net_id != splitter.net_id:
                    continue
                role = neighbor.extra.get("underground")
                if role != "input" and neighbor.direction == REV[direction]:
                    entries.append(tile)
                elif role not in {"input", "output"} and neighbor.direction != REV[direction]:
                    exits.append((step(tile, direction), tile, direction))
        if len(entries) != 1:
            continue
        entrance, = entries
        for _, exit_cell, direction in sorted(exits):
            path = [(exit_cell, direction)]
            if entrance != exit_cell:
                handoff = next(d for d in DIRS if step(entrance, d) == exit_cell)
                path.insert(0, (entrance, handoff))
            belts = [
                Entity(entity_id=f"join:{splitter.item}:{x}:{y}", name=belt_name, kind="belt",
                       layer="belts", x=x, y=y, direction=heading, net_id=splitter.net_id,
                       item=splitter.item, electric=False)
                for (x, y), heading in path
            ]
            entities = [e for e in layout.entities if e.entity_id != splitter.entity_id] + belts
            candidate = layout.model_copy(update={
                "entities": sorted(entities, key=lambda e: (e.layer, e.entity_id)),
            })
            after = Counter(map(issue_key, strict_issues(candidate, plan, reg)))
            if sum(after.values()) < sum(keys.values()) and not after - keys:
                repaired.append({"splitter": splitter.entity_id, "path": path,
                                 "before": sum(keys.values()), "after": sum(after.values())})
                layout, keys = candidate, after
                break
    return layout, repaired
