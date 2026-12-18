"""Shared inserter-type resolution and per-arm selection.

Legacy configurations (``tiers.inserter_types is None``) keep the historical
single-inserter behavior exactly.  When ``tiers.inserter_types`` is set, the
resolved list is authoritative (filtered by ``tiers.inserter_deny``) and each
arm picks a concrete inserter from the allowed types that matches its reach
and flow.
"""
from __future__ import annotations

from .config import Config
from .inserter_rates import inserter_rate
from .model import Registry

LONG_HANDED_INSERTER = "long-handed-inserter"
_REACH_EPS = 0.25


class InserterSelectionError(ValueError):
    """Invalid or unsatisfiable inserter-type configuration."""


def is_multitype(cfg: Config) -> bool:
    return cfg.tiers.inserter_types is not None


def _dedupe(items: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        name = str(item)
        if name not in seen:
            seen.add(name)
            out.append(name)
    return out


def validate_inserter_config(cfg: Config, reg: Registry) -> None:
    tiers = cfg.tiers
    if tiers.inserter_types is not None:
        if not tiers.inserter_types:
            raise InserterSelectionError(
                "tiers.inserter_types: at least one inserter type is required")
        unknown = [t for t in tiers.inserter_types if t not in reg.inserters]
        if unknown:
            raise InserterSelectionError(
                f"tiers.inserter_types: unknown inserter type '{unknown[0]}'")
    if tiers.inserter_priority is not None:
        unknown = [t for t in tiers.inserter_priority if t not in reg.inserters]
        if unknown:
            raise InserterSelectionError(
                f"tiers.inserter_priority: unknown inserter type '{unknown[0]}'")


def allowed_inserter_types(cfg: Config, reg: Registry) -> list[str]:
    """Resolved allowed types for multitype mode (deduped, deny filtered)."""
    validate_inserter_config(cfg, reg)
    types = cfg.tiers.inserter_types or []
    deny = set(cfg.tiers.inserter_deny or [])
    out = [t for t in _dedupe(types) if t not in deny]
    if not out:
        raise InserterSelectionError(
            "tiers.inserter_types: no permitted inserter types remain after "
            "inserter_deny")
    return out


def _reach_matches(reg: Registry, name: str, dist: int) -> bool:
    tier = reg.inserters.get(name)
    if tier is None:
        return False
    return abs(float(tier.reach) - float(dist)) <= _REACH_EPS


def types_for_distance(cfg: Config, reg: Registry, dist: int) -> list[str]:
    """Allowed inserter names for a near (dist=1) or far (dist=2) arm."""
    if not is_multitype(cfg):
        if dist == 1:
            return [cfg.tiers.inserter_max or "inserter"]
        return [LONG_HANDED_INSERTER]
    return [t for t in allowed_inserter_types(cfg, reg)
            if _reach_matches(reg, t, dist)]


def near_types(cfg: Config, reg: Registry) -> list[str]:
    return types_for_distance(cfg, reg, 1)


def far_types(cfg: Config, reg: Registry) -> list[str]:
    return types_for_distance(cfg, reg, 2)


def _geometry_error(dist: int) -> str:
    reach = 1 if dist == 1 else 2
    return (
        f"tiers.inserter_types: no permitted reach-{reach} inserter type for "
        f"{'near' if dist == 1 else 'far'} lanes")


def require_types(cfg: Config, reg: Registry, dist: int) -> list[str]:
    names = types_for_distance(cfg, reg, dist)
    if not names:
        raise InserterSelectionError(_geometry_error(dist))
    return names


def _rate(reg: Registry, cfg: Config, name: str) -> float:
    return inserter_rate(
        reg, name, cfg.tiers.inserter_capacity_bonus,
        cfg.tiers.bulk_inserter_capacity_bonus)


def _priority_rank(cfg: Config, name: str) -> int:
    priority = cfg.tiers.inserter_priority
    if not is_multitype(cfg) or not priority:
        return 10**9
    try:
        return priority.index(name)
    except ValueError:
        return len(priority)


def _best_fastest(cfg: Config, reg: Registry, names: list[str]) -> str:
    return min(names, key=lambda n: (
        -_rate(reg, cfg, n), _priority_rank(cfg, n), n))


def max_inserter_for_distance(cfg: Config, reg: Registry, dist: int) -> str | None:
    names = types_for_distance(cfg, reg, dist)
    if not names:
        return None
    if not is_multitype(cfg):
        return names[0]
    return _best_fastest(cfg, reg, names)


def max_rate_for_distance(cfg: Config, reg: Registry, dist: int) -> float:
    name = max_inserter_for_distance(cfg, reg, dist)
    if name is None:
        return 0.0
    return _rate(reg, cfg, name)


def max_near_inserter(cfg: Config, reg: Registry) -> str:
    name = max_inserter_for_distance(cfg, reg, 1)
    if name is None:
        raise InserterSelectionError(_geometry_error(1))
    return name


def max_near_rate(cfg: Config, reg: Registry) -> float:
    return _rate(reg, cfg, max_near_inserter(cfg, reg))


def max_far_inserter(cfg: Config, reg: Registry) -> str | None:
    return max_inserter_for_distance(cfg, reg, 2)


def max_far_rate(cfg: Config, reg: Registry) -> float:
    return max_rate_for_distance(cfg, reg, 2)


def select_inserter(cfg: Config, reg: Registry, flow: float,
                    dist: int = 1) -> str:
    """Pick the concrete inserter for one arm of ``flow`` at reach ``dist``."""
    if not is_multitype(cfg):
        if dist == 1:
            return cfg.tiers.inserter_max or "inserter"
        return LONG_HANDED_INSERTER
    names = require_types(cfg, reg, dist)
    rates = {name: _rate(reg, cfg, name) for name in names}
    usable = [name for name in names if rates[name] > 0]
    if not usable:
        raise InserterSelectionError(
            f"tiers.inserter_types: allowed {('near' if dist == 1 else 'far')} "
            "inserters have zero throughput")
    flow = max(0.0, float(flow))
    priority = cfg.tiers.inserter_priority
    if priority:
        ordered = sorted(usable, key=lambda n: (
            _priority_rank(cfg, n), rates[n], n))
        for name in ordered:
            if rates[name] + 1e-9 >= flow:
                return name
        return _best_fastest(cfg, reg, usable)
    ordered = sorted(usable, key=lambda n: (rates[n], n))
    for name in ordered:
        if rates[name] + 1e-9 >= flow:
            return name
    return _best_fastest(cfg, reg, usable)
