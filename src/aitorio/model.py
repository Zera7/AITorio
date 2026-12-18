"""Domain model and versioned stage contracts (FND-02, WEB-01).

One set of pydantic models shared by every pipeline stage and the viewer.
Breaking changes to these schemas must bump ``SCHEMA_VERSION``.
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

SCHEMA_VERSION = "aitorio/1.0"

Direction = Literal[0, 4, 8, 12]  # Factorio: 0=N, 4=E, 8=S, 12=W


# ---------------------------------------------------------------------------
# Registry prototypes (normalized dump)
# ---------------------------------------------------------------------------
class Item(BaseModel):
    name: str
    type: str = "item"
    stack_size: int = 1
    fuel_value: float = 0.0
    flags: list[str] = Field(default_factory=list)
    subgroup: str | None = None
    order: str | None = None
    hidden: bool = False
    minable: bool = False
    icon: str = ""


class Fluid(BaseModel):
    name: str
    type: str = "fluid"
    base_color: list[float] = Field(default_factory=lambda: [1.0, 1.0, 1.0])
    flow_color: list[float] = Field(default_factory=lambda: [1.0, 1.0, 1.0])
    default_temperature: float = 15.0
    max_temperature: float = 15.0
    subgroup: str | None = None
    hidden: bool = False
    icon: str = ""


class Ingredient(BaseModel):
    type: str = "item"  # item | fluid
    name: str
    amount: float


class Recipe(BaseModel):
    name: str
    category: str = "crafting"
    categories: list[str] = Field(default_factory=list)
    ingredients: list[Ingredient] = Field(default_factory=list)
    results: list[Ingredient] = Field(default_factory=list)
    energy: float = 0.5  # seconds per craft (energy_required)
    hidden: bool = False
    enabled: bool = True
    allow_productivity: bool = False


class FluidBox(BaseModel):
    x: float
    y: float
    production_type: str = "input"  # input | output | input-output
    connections: list[int] = Field(default_factory=list)


class Machine(BaseModel):
    name: str
    type: str = "assembling-machine"
    width: int = 3
    height: int = 3
    collision_box: list[list[float]] = Field(default_factory=list)
    crafting_speed: float = 1.0
    energy_usage: float = 0.0  # watts
    energy_type: str = "electric"
    categories: list[str] = Field(default_factory=list)
    fluid_boxes: list[FluidBox] = Field(default_factory=list)
    hidden: bool = False


class BeltTier(BaseModel):
    name: str
    speed: float = 0.03125
    items_per_s: float = 15.0
    underground_max: int = 4


class InserterTier(BaseModel):
    name: str
    rotation_speed: float = 0.014
    items_per_s: float = 0.84
    reach: float = 1.0
    # Base stack size per swing (1 for ordinary inserters, >1 for bulk/stack).
    stack_size: int = 1


class PipeTier(BaseModel):
    name: str
    underground_max: int = 10
    capacity: float = 100.0


class PoleTier(BaseModel):
    name: str
    supply_area: float = 2.5
    wire_reach: float = 7.5
    width: int = 1
    height: int = 1


class Technology(BaseModel):
    name: str
    prerequisites: list[str] = Field(default_factory=list)
    unlocks: list[str] = Field(default_factory=list)
    science_packs: list[str] = Field(default_factory=list)
    unit_count: int = 0
    tier: int = 0
    hidden: bool = False


class Registry(BaseModel):
    schema_version: str = SCHEMA_VERSION
    game_version: str = ""
    mods: list[dict[str, Any]] = Field(default_factory=list)
    dump_hash: str = ""
    items: dict[str, Item] = Field(default_factory=dict)
    fluids: dict[str, Fluid] = Field(default_factory=dict)
    recipes: dict[str, Recipe] = Field(default_factory=dict)
    machines: dict[str, Machine] = Field(default_factory=dict)
    belts: dict[str, BeltTier] = Field(default_factory=dict)
    inserters: dict[str, InserterTier] = Field(default_factory=dict)
    pipes: dict[str, PipeTier] = Field(default_factory=dict)
    poles: dict[str, PoleTier] = Field(default_factory=dict)
    technologies: dict[str, Technology] = Field(default_factory=dict)
    sprites: dict[str, dict[str, Any]] = Field(default_factory=dict)
    display: dict[str, str] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------
class PlanNode(BaseModel):
    node_id: str
    recipe: str
    machine: str
    machines: int
    machines_exact: float = 0.0
    rate: float  # crafts per second (integerized)
    outputs: dict[str, float] = Field(default_factory=dict)
    inputs: dict[str, float] = Field(default_factory=dict)
    energy: float = 0.0
    category: str = "crafting"


class PlanEdge(BaseModel):
    item: str
    kind: str = "item"  # item | fluid
    source: str  # node_id or "supplied:<item>"
    sink: str  # node_id or "product:<item>"
    rate: float


class Plan(BaseModel):
    schema_version: str = SCHEMA_VERSION
    config: dict[str, Any] = Field(default_factory=dict)
    nodes: list[PlanNode] = Field(default_factory=list)
    edges: list[PlanEdge] = Field(default_factory=list)
    supplied: dict[str, float] = Field(default_factory=dict)
    products: dict[str, float] = Field(default_factory=dict)
    surplus: dict[str, float] = Field(default_factory=dict)
    # item -> "rounding_surplus" | "byproduct_surplus"
    surplus_kind: dict[str, str] = Field(default_factory=dict)
    # item -> "backpressure" | "sink"
    surplus_mode: dict[str, str] = Field(default_factory=dict)
    energy_total: float = 0.0
    values: dict[str, float] = Field(default_factory=dict)
    warnings: list[dict[str, Any]] = Field(default_factory=list)
    status: str = "optimal"


# ---------------------------------------------------------------------------
# Blocks / ports
# ---------------------------------------------------------------------------
class Port(BaseModel):
    port_id: str
    side: Literal["N", "E", "S", "W"]
    x: int  # absolute tile of the belt/pipe stub
    y: int
    direction: int = 4
    kind: Literal["item", "fluid"] = "item"
    item: str
    role: Literal["input", "output"] = "input"
    lane: int = 0  # 0=left,1=right,-1=any
    flow: float = 0.0
    # A "through" output drops directly onto the transit row bus: there is no
    # one-tile output stub and ``x, y`` is the bus tile itself.
    through: bool = False
    # A direct-chest output drops straight into a consumer terminal on the port
    # tile; no belt tile or belt net is laid for the item.  Kept in-memory only
    # (template keys carry the C marker) so legacy JSON stays byte-stable.
    direct: bool = Field(default=False, exclude=True)
    # A wrapped item leaves its producer on the fast bottom-near lane and
    # drops through a one-tile vertical connector onto the free lane of the
    # bottom far service row, keeping the machine line single-row.
    wrapped: bool = Field(default=False, exclude=True)


class BlockInstance(BaseModel):
    block_id: str
    recipe: str
    machine: str
    template: str
    x: int
    y: int
    width: int
    height: int
    machines: int = 1
    rate: float = 0.0
    ports: list[Port] = Field(default_factory=list)
    inputs: dict[str, float] = Field(default_factory=dict)
    outputs: dict[str, float] = Field(default_factory=dict)
    direction: int = 0


class Blocks(BaseModel):
    schema_version: str = SCHEMA_VERSION
    blocks: list[BlockInstance] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Placement
# ---------------------------------------------------------------------------
class PlacementBlock(BaseModel):
    block_id: str
    x: int
    y: int
    width: int
    height: int
    rotated: bool = False


class Placement(BaseModel):
    schema_version: str = SCHEMA_VERSION
    blocks: list[PlacementBlock] = Field(default_factory=list)
    bbox: dict[str, int] = Field(default_factory=dict)
    seed: int = 0
    lambda_: float = 1.0
    cost: float = 0.0
    cost_breakdown: dict[str, float] = Field(default_factory=dict)
    method: str = "naive"


# ---------------------------------------------------------------------------
# Layout (primary cross-stage contract — WEB-01)
# ---------------------------------------------------------------------------
class Entity(BaseModel):
    entity_id: str
    name: str
    kind: Literal[
        "machine", "inserter", "belt", "splitter", "pipe", "pole", "terminal", "pump", "other"
    ] = "machine"
    x: int = 0
    y: int = 0
    width: int = 1
    height: int = 1
    direction: int = 0
    layer: str = "machines"
    recipe: str | None = None
    product: str | None = None
    products: list[str] = Field(default_factory=list)
    item: str | None = None
    # Multi-item inserter arm: list of items this arm may pick/drop.  Empty
    # for ordinary item-specific arms (which carry ``item``).
    items: list[str] = Field(default_factory=list)
    # Shared belt tile: lane index (0/1) -> item name.  Empty for ordinary
    # single-item belts (which carry ``item``).  A tile may therefore carry two
    # different items as long as they stay on separate lanes.
    lanes: list[str] = Field(default_factory=list)
    fluid: str | None = None
    flow: float | None = None
    capacity: float | None = None
    util: float | None = None
    net_id: str | None = None
    shape: str | None = None
    sprite_row: int | None = None
    pickup_direction: int | None = None
    drop_direction: int | None = None
    pickup_distance: int = 1
    drop_distance: int = 1
    # Pipe-to-ground pairs (fluids only).  ``underground`` is the role of the
    # endpoint, ``pair_id`` links input and output, ``pair_distance`` is the
    # number of tunnel interior tiles between them.  Normal pipes leave these
    # unset.
    pair_id: str | None = None
    underground: Literal["input", "output"] | None = None
    pair_distance: int | None = None
    block_id: str | None = None
    virtual: bool = False
    electric: bool = False
    extra: dict[str, Any] = Field(default_factory=dict)


class PortRef(BaseModel):
    block_id: str
    port_id: str
    x: int
    y: int
    direction: int = 4


class Net(BaseModel):
    net_id: str
    kind: Literal["belt", "pipe"] = "belt"
    item: str
    rate: float = 0.0
    capacity: float = 0.0
    util: float = 0.0
    source: PortRef | None = None
    sinks: list[PortRef] = Field(default_factory=list)
    tiles: list[list[int]] = Field(default_factory=list)
    mixed_with: list[str] = Field(default_factory=list)
    deficit: float = 0.0
    # "surplus_backpressure" marks a source-only/dead-end net that is allowed to
    # fill up instead of being routed to a terminal.
    policy: str = ""

    def end_coords(self) -> list[tuple[int, int]]:
        """Return source/sink and first/last tile coordinates of this net."""
        pts: list[tuple[int, int]] = []
        if self.source:
            pts.append((self.source.x, self.source.y))
        pts.extend((s.x, s.y) for s in self.sinks)
        if self.tiles:
            pts.append((self.tiles[0][0], self.tiles[0][1]))
            pts.append((self.tiles[-1][0], self.tiles[-1][1]))
        return pts


class Wire(BaseModel):
    wire_id: str
    a: list[int]
    b: list[int]
    length: float = 0.0
    kind: str = "copper"


class BBox(BaseModel):
    min_x: int = 0
    min_y: int = 0
    max_x: int = 0
    max_y: int = 0
    width: int = 0
    height: int = 0
    area: int = 0


class Layout(BaseModel):
    schema_version: str = SCHEMA_VERSION
    config: dict[str, Any] = Field(default_factory=dict)
    bbox: BBox = Field(default_factory=BBox)
    entities: list[Entity] = Field(default_factory=list)
    nets: list[Net] = Field(default_factory=list)
    wires: list[Wire] = Field(default_factory=list)
    blocks: list[BlockInstance] = Field(default_factory=list)
    warnings: list[dict[str, Any]] = Field(default_factory=list)
    meta: dict[str, Any] = Field(default_factory=dict)


class Issue(BaseModel):
    severity: Literal["error", "warning", "info"] = "warning"
    code: str
    message: str
    message_ru: str | None = None
    entity_ids: list[str] = Field(default_factory=list)
    tile: list[int] | None = None


class ValidationReport(BaseModel):
    schema_version: str = SCHEMA_VERSION
    status: Literal["pass", "fail"] = "pass"
    errors: int = 0
    warnings: int = 0
    infos: int = 0
    issues: list[Issue] = Field(default_factory=list)
    checks: list[dict[str, Any]] = Field(default_factory=list)


class Metrics(BaseModel):
    schema_version: str = SCHEMA_VERSION
    area_bbox: int = 0
    area_used: int = 0
    bbox: BBox = Field(default_factory=BBox)
    belt_tiles: int = 0
    pipe_tiles: int = 0
    pole_count: int = 0
    wire_length: float = 0.0
    inserter_count: int = 0
    machine_count: int = 0
    weighted_belt_cost: float = 0.0
    weighted_pipe_cost: float = 0.0
    transport_cost: float = 0.0
    energy_total: float = 0.0
    belts_by_item: dict[str, dict[str, float]] = Field(default_factory=dict)
    pipes_by_fluid: dict[str, dict[str, float]] = Field(default_factory=dict)
    machines_by_recipe: dict[str, int] = Field(default_factory=dict)
    flows: dict[str, float] = Field(default_factory=dict)
    surplus: dict[str, float] = Field(default_factory=dict)
    warnings: int = 0
    power_coverage: float = 1.0
    counts: dict[str, int] = Field(default_factory=dict)
    underground_front_entries: int = 0
    underground_side_entries: int = 0
    underground_blocked_entries: int = 0
    underground_unfed_entries: int = 0
    underground_side_rate: float = 0.0
    # Through outputs: number of output ports that drop directly onto the row
    # bus (no one-tile stub) and number of remaining `*_stub` belt tiles.
    output_direct_drops: int = 0
    stub_belts: int = 0


class Values(BaseModel):
    schema_version: str = SCHEMA_VERSION
    values: dict[str, float] = Field(default_factory=dict)
