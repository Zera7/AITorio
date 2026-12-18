"""Typed user configuration (LP-01) with human-readable validation errors."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator


class ConfigError(Exception):
    """Raised when a config is invalid; message names the offending field."""


class TierConfig(BaseModel):
    belt_max: str | None = None
    belt_deny: list[str] = Field(default_factory=list)
    inserter_max: str | None = None
    # Multitype inserter mode: when set, this list is authoritative and
    # ``inserter_max`` is kept only for backward compatibility.  ``None`` keeps
    # the legacy single-inserter behavior and byte-identical artifacts.
    inserter_types: list[str] | None = None
    inserter_priority: list[str] | None = None
    inserter_deny: list[str] = Field(default_factory=list)
    # Extra items per swing from inserter capacity research.
    # ``inserter_capacity_bonus`` is "inserter-stack-size-bonus" for non-bulk
    # inserters; ``bulk_inserter_capacity_bonus`` is the separate
    # "bulk-inserter-capacity-bonus" track for bulk/stack inserters.
    inserter_capacity_bonus: int = Field(default=0, ge=0)
    bulk_inserter_capacity_bonus: int = Field(default=0, ge=0)
    pole_max: str | None = None
    pole_types: list[str] = Field(default_factory=list)
    pole_deny: list[str] = Field(default_factory=list)
    pipe_max: str | None = None
    pipeline_deny: list[str] = Field(default_factory=list)

    @field_validator("inserter_types")
    @classmethod
    def _validate_inserter_types(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if len(value) == 0:
            raise ValueError(
                "tiers.inserter_types: at least one inserter type is required")
        if any(not str(x).strip() for x in value):
            raise ValueError(
                "tiers.inserter_types: inserter type names must be non-empty")
        return [str(x) for x in value]

    @field_validator("inserter_priority")
    @classmethod
    def _validate_inserter_priority(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if any(not str(x).strip() for x in value):
            raise ValueError(
                "tiers.inserter_priority: inserter type names must be non-empty")
        return [str(x) for x in value]


class WeightConfig(BaseModel):
    alpha: float = 1.0
    beta: float = 1.0
    lambda_: float = 1.0


class PlaceConfig(BaseModel):
    # ``gap`` is the routing channel kept between blocks.  The old (v0.1..v0.4)
    # configs used 4, which left huge empty strips; 1 is enough for a bus.
    gap: int = 1
    margin: int = 4
    sa_iterations: int = 4000
    sa_restarts: int = 1
    # Group identical-recipe machines into one block row of at most N machines.
    max_block_machines: int = 10
    recipe_row_limits: dict[str, int] = Field(default_factory=dict)
    # Compaction pass: slide blocks left/up and drop empty rows/columns.
    compact: bool = True
    production_corridor: int = Field(default=0, ge=0)
    pareto_lambdas: list[float] = Field(default_factory=lambda: [0.1, 1.0, 4.0, 10.0])
    # Output ports whose row bus runs parallel to the port row may fold the
    # one-tile output stub away and drop straight onto the transit bus
    # ("through" outputs).  ``off`` keeps the v0.10 golden layouts byte-identical.
    through_outputs: Literal["auto", "off"] = "off"
    # Consumer stubs on a machine row may fold the parallel input bus onto the
    # port row ("through inputs") so the inserter picks straight off the bus.
    # ``off`` keeps older layouts byte-identical; ``auto`` also turns on the
    # strict feed/underground geometry checks.
    through_inputs: Literal["auto", "off"] = "off"
    # Consumer rows with two input items put them on the SAME edge today, so the
    # two input nets share one braid row.  ``split_input_sides`` alternates the
    # inputs across the N/S edges so each input net gets its own row (opt-in; B0
    # stays byte-identical).
    split_input_sides: bool = False
    # Compact port geometry (docs/03 IT-09/IT-10): margin 1, no stub, the port is
    # the bus tile in the gap; long-handed inserters get their own 2nd lane.
    compact_ports: bool = False
    long_handed_ports: bool = False


class RouteConfig(BaseModel):
    pipe_capacity: float = 100.0
    pump_every: int = 20
    allow_underground: bool = True
    # Underground belt entries: a "front" entry is fed by a belt moving in the
    # tunnel direction (full two-lane throughput); a "side" entry side-loads
    # (half throughput); a "blocked" entry faces the feeding belt (no flow).
    require_underground_front: bool = True
    underground_side_penalty: float = 200.0
    underground_blocked_penalty: float = 2000.0
    allow_side_entry: bool = True
    # item -> belt prototype override for a single high-rate net (e.g. a
    # 9/s iron-plate bus on a 15/s tier gets a fast belt instead of a second
    # parallel line).  Other nets keep ``tiers.belt_max``.
    belt_overrides: dict[str, str] = Field(default_factory=dict)
    # Maximum bus utilisation (rate / single-belt capacity) at which a
    # through-output side-load is still safe.  Above it the layout keeps the
    # one-tile stub (a mostly full belt cannot absorb a side input).
    output_side_load_max_util: float = 0.48
    # Turn the strict consumer-feed / underground-geometry checks (stub_unfed,
    # underground_entry_interrupts_belt, underground_exit_not_straight) into
    # hard errors.  On by default; ``false`` is an explicit legacy escape hatch
    # for old dumps only.
    strict_feeds: bool = True
    # Directed trunk/junction planning (docs/04 NC-07).  When on, fork junction
    # boxes are reserved *before* splitter placement (preferring boxes whose
    # cells are already belts), splitter outputs are assigned so that parallel
    # trunk rows are all fed, and belts that dead-end into an inserter which
    # does not pick from them are reoriented toward the sink.  Default off so
    # legacy goldens (B0) stay byte-identical.
    trunk_directed: bool = False
    # Give every materialised consumer terminal a fixed one-tile lane and keep
    # the terminal column free of trunk belts.  Without this a layout with many
    # surplus/product terminals (B2/B3) lets the first routed net lay a surface
    # trunk on the only apron of every other terminal.  Off for B0/B1 so their
    # golden layouts stay byte-identical.
    terminal_lanes: bool = False


class Config(BaseModel):
    name: str = "plan"
    targets: dict[str, float]
    supplied: list[str] = Field(default_factory=list)
    allowed_recipes: list[str] | None = None
    technologies: list[str] = Field(default_factory=list)
    machines: dict[str, str] = Field(default_factory=dict)
    tiers: TierConfig = Field(default_factory=TierConfig)
    weights: WeightConfig = Field(default_factory=WeightConfig)
    seed: int = 1234
    allow_abstract_sink: bool = True
    # Rounding overflow normally back-pressures the producing belt; byproducts
    # (oil etc.) still go to an abstract sink by default so production never
    # stalls.  ``allow_abstract_sink=False`` forces byproducts to back-pressure.
    surplus_mode: Literal["backpressure", "sink"] = "backpressure"
    byproduct_surplus_mode: Literal["backpressure", "sink"] = "sink"
    values_overrides: dict[str, float] = Field(default_factory=dict)
    place: PlaceConfig = Field(default_factory=PlaceConfig)
    route: RouteConfig = Field(default_factory=RouteConfig)

    @property
    def lam(self) -> float:
        return self.weights.lambda_

    @property
    def effective_byproduct_surplus_mode(self) -> str:
        return self.byproduct_surplus_mode if self.allow_abstract_sink else "backpressure"


def load_config(path: str | Path) -> Config:
    p = Path(path)
    if not p.exists():
        raise ConfigError(f"config not found: {p}")
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {p.name}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{p.name}: expected a mapping at top level")
    try:
        cfg = Config.model_validate(raw)
    except ValidationError as exc:
        parts = []
        for err in exc.errors():
            loc = ".".join(str(x) for x in err.get("loc", ()))
            parts.append(f"{loc}: {err.get('msg')}")
        raise ConfigError(f"{p.name}: invalid config -> " + "; ".join(parts)) from exc
    _validate_semantics(cfg)
    return cfg


def _validate_semantics(cfg: Config) -> None:
    if not cfg.targets:
        raise ConfigError("targets: at least one target product is required")
    for item, rate in cfg.targets.items():
        if not item:
            raise ConfigError("targets: item name must be non-empty")
        if rate is None or rate <= 0:
            raise ConfigError(f"targets.{item}: rate must be > 0, got {rate}")
    overlap = set(cfg.targets) & set(cfg.supplied)
    if overlap:
        raise ConfigError(f"supplied: {sorted(overlap)} cannot also be a target")
    if cfg.allow_abstract_sink is None:
        raise ConfigError("allow_abstract_sink: must be a boolean")
    if cfg.place.gap < 0:
        raise ConfigError("place.gap: must be >= 0")
    if cfg.place.max_block_machines < 1:
        raise ConfigError("place.max_block_machines: must be >= 1")
    if any(limit < 1 for limit in cfg.place.recipe_row_limits.values()):
        raise ConfigError("place.recipe_row_limits: each limit must be >= 1")


def config_to_dict(cfg: Config) -> dict[str, Any]:
    d = cfg.model_dump()
    tiers = d.get("tiers")
    if isinstance(tiers, dict):
        if tiers.get("inserter_types") is None:
            tiers.pop("inserter_types", None)
        if tiers.get("inserter_priority") is None:
            tiers.pop("inserter_priority", None)
    return d
