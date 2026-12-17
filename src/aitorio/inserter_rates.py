"""Inserter capacity in the registry's unbonused items-per-second model."""
from __future__ import annotations

import math
from collections import defaultdict

from .model import Machine, Recipe, Registry


def inserter_rate(registry: Registry, name: str, capacity_bonus: int = 0,
                  bulk_capacity_bonus: int = 0) -> float:
    tier = registry.inserters.get(name)
    if tier is None:
        return 0.0
    # Factorio has two research tracks: bulk inserters get the larger
    # bulk-inserter-capacity-bonus; ordinary inserters get the smaller
    # inserter-stack-size-bonus.
    if tier.stack_size > 1:
        stack = tier.stack_size + max(0, int(bulk_capacity_bonus))
    else:
        stack = max(1, tier.stack_size) + max(0, int(capacity_bonus))
    return tier.items_per_s * stack


def required_inserters(flow: float, rate: float) -> int:
    return max(0, math.ceil(flow / rate - 1e-9))


def inserter_limited_speed(machine: Machine, recipe: Recipe, registry: Registry, inserter: str,
                           capacity_bonus: int = 0, bulk_capacity_bonus: int = 0) -> float:
    """Maximum crafting speed serviceable by the machine's item perimeter."""
    reserved: set[int] = set()
    amounts: list[float] = []
    for role, lines in (("input", recipe.ingredients), ("output", recipe.results)):
        items: dict[str, float] = defaultdict(float)
        for line in lines:
            if line.type == "fluid" or line.name in registry.fluids:
                reserved.update(box.connections[0] if box.connections else 0 for box in machine.fluid_boxes
                                if ("output" if box.production_type == "output" else "input") == role)
            elif line.amount > 0:
                items[line.name] += line.amount
        amounts.extend(items.values())
    if not amounts:
        return machine.crafting_speed
    rate = inserter_rate(registry, inserter, capacity_bonus, bulk_capacity_bonus)
    spans = {0: machine.width, 4: machine.height, 8: machine.width, 12: machine.height}
    slots = sum(count for side, count in spans.items() if side not in reserved)
    if rate <= 0 or slots < len(amounts):
        return 0.0
    crafts = machine.crafting_speed / recipe.energy
    if sum(required_inserters(amount * crafts, rate) for amount in amounts) <= slots:
        return machine.crafting_speed
    # A feasible maximum occurs when at least one item saturates an integer
    # number of arms. Solve at those breakpoints without rounding the rate up.
    candidates = {arms * rate / amount for amount in amounts for arms in range(1, slots + 1)
                  if arms * rate / amount < crafts}
    for candidate in sorted(candidates, reverse=True):
        if sum(required_inserters(amount * candidate, rate) for amount in amounts) <= slots:
            return candidate * recipe.energy
    return 0.0
