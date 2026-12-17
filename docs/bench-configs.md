# Benchmark configs B2–B4

> **Status update (final).** After fixing the integerizer's per-machine output
> term, the accepted plan totals are: **B2 46 machines / 16.65 MW**,
> **B3 41 / 14.43 MW**, **B4 110 / 38.69 MW** (refineries: B2 5, B3 12, B4 20).
> The detailed tables below were captured before that fix and are kept for
> provenance; the "Updated totals" section records the final numbers. All three
> configs build end-to-end with **0 validation errors** (see `docs/02-status.md`).

Reference outputs of `build_plan` (LP + integerization, no placement/routing)
on `out/registry.json` (Factorio 2.1.25 + Space Age, Nauvis only, no quality,
no modules, no beacons). Numbers below are what the planner actually produced;
rounded to 3 decimals where useful.

Common conventions:

- Raw resources: only mined/pumped inputs are never crafted and are listed as
  `supplied` (`coal`, `crude-oil`, `water`; ores are unused because plates are
  supplied). Plate intermediates are supplied, so no smelting is present —
  this is applied consistently in all three configs.
- Machine mapping by recipe category: `crafting`, `advanced-crafting`,
  `crafting-with-fluid` → `assembling-machine-3`; `chemistry` →
  `chemical-plant`; `oil-processing` → `oil-refinery`. No other machine type
  appears.
- Tiers: `fast-transport-belt`, `fast-inserter`, `medium-electric-pole`, `pipe`.
- Weights: `alpha=1.0`, `beta=1.0`, `lambda_=3.0`; `place.gap=4`,
  `margin=4`. Seeds: B2 1234, B3 1235, B4 1236.

## B2 — 60 spm blue science (chemical-science-pack 1/s)

Target: `chemical-science-pack: 1.0`.
Supplied: `iron-plate`, `copper-plate`, `steel-plate`, `coal`, `crude-oil`,
`water`.
Allowed recipes: chemical-science-pack, advanced-circuit, electronic-circuit,
copper-cable, plastic-bar, sulfur, engine-unit, iron-gear-wheel, pipe,
advanced-oil-processing, heavy-oil-cracking, light-oil-cracking.
(`basic-oil-processing` is deliberately excluded so heavy/light oil exist.)

| recipe | machines | rate (crafts/s) | inputs/s | outputs/s |
|---|---|---|---|---|
| chemical-science-pack | 10 | 0.521 | engine-unit 1.042, adv-circuit 1.563, sulfur 0.521 | pack 1.042 |
| advanced-circuit | 8 | 1.667 | e-circuit 3.333, plastic 3.333, cable 6.667 | adv-circuit 1.667 |
| electronic-circuit | 2 | 5.000 | iron 5.0, cable 15.0 | e-circuit 5.0 |
| copper-cable | 6 | 15.000 | copper 15.0 | cable 30.0 |
| engine-unit | 9 | 1.125 | steel 1.125, gear 1.125, pipe 2.25 | engine 1.125 |
| iron-gear-wheel | 1 | 2.500 | iron 5.0 | gear 2.5 |
| pipe | 1 | 2.500 | iron 2.5 | pipe 2.5 |
| plastic-bar | 2 | 2.000 | petroleum 40.0, coal 2.0 | plastic 4.0 |
| sulfur | 1 | 1.000 | water 30.0, petroleum 30.0 | sulfur 2.0 |
| advanced-oil-processing | 18 | 3.600 | crude 360.0, water 180.0 | heavy 90.0, light 162.0, petroleum 198.0 |
| light-oil-cracking | 2 | 1.000 | water 30.0, light 30.0 | petroleum 20.0 |

Totals: **60 machines**, 22.485 MW, supplied `crude-oil 360/s`,
`water 240/s`, `coal 2/s`, `iron-plate 12.5/s`, `copper-plate 15/s`,
`steel-plate 1.125/s`.
Fluids: crude→heavy/light/petroleum is fully present; heavy-oil-cracking is
allowed but the LP dumps heavy (`heavy 90/s` surplus) and cracks only light
(`light 132/s`, `petroleum-gas 148/s` surplus). All other surplus is rounding
overflow of single/multi-output recipes (max 8.33/s cable).
Simplification: plates supplied, no smelting.

## B3 — 1 processing-unit/s

Target: `processing-unit: 1.0`.
Supplied: `electronic-circuit`, `iron-plate`, `copper-plate`, `coal`,
`crude-oil`, `water`.
Allowed recipes: processing-unit, advanced-circuit, copper-cable, plastic-bar,
sulfur, sulfuric-acid, advanced-oil-processing, heavy-oil-cracking,
light-oil-cracking.
Documented supply choice: **electronic-circuit is supplied**; advanced-circuit
and copper-cable are crafted.

| recipe | machines | rate (crafts/s) | inputs/s | outputs/s |
|---|---|---|---|---|
| processing-unit | 8 | 1.000 | e-circuit 20.0, adv-circuit 2.0, sulfuric-acid 5.0 | PU 1.0 |
| advanced-circuit | 10 | 2.083 | e-circuit 4.167, plastic 4.167, cable 8.333 | adv-circuit 2.083 |
| copper-cable | 2 | 5.000 | copper 5.0 | cable 10.0 |
| plastic-bar | 3 | 3.000 | petroleum 60.0, coal 3.0 | plastic 6.0 |
| sulfur | 4 | 4.000 | water 120.0, petroleum 120.0 | sulfur 8.0 |
| sulfuric-acid | 1 | 1.000 | sulfur 5.0, iron 1.0, water 100.0 | acid 50.0 |
| advanced-oil-processing | 18 | 3.600 | crude 360.0, water 180.0 | heavy 90.0, light 162.0, petroleum 198.0 |
| light-oil-cracking | 2 | 1.000 | water 30.0, light 30.0 | petroleum 20.0 |

Totals: **48 machines**, 17.16 MW, supplied `electronic-circuit 24.167/s`,
`crude-oil 360/s`, `water 430/s`, `coal 3/s`, `iron-plate 1/s`,
`copper-plate 5/s`.
Fluids: sulfuric acid (the required fluid) is present: 50/s produced, 5/s
consumed by PU, `45/s` surplus because one chemical plant is the minimum.
Surplus: heavy 90/s, light 132/s, petroleum 38/s, sulfur 3/s, plastic 1.83/s,
plus rounding overflow.
Simplification: EC supplied; plates supplied.

## B4 — 1 rocket-part/s (silo input bus)

Targets: `processing-unit: 1.0`, `low-density-structure: 1.0`,
`rocket-fuel: 1.0` (= the exact 1:1:1 feed of one rocket part per second).
Supplied: `iron-plate`, `copper-plate`, `steel-plate`, `coal`, `crude-oil`,
`water`.
Allowed recipes: processing-unit, advanced-circuit, electronic-circuit,
copper-cable, plastic-bar, sulfur, sulfuric-acid, low-density-structure,
rocket-fuel, solid-fuel-from-heavy-oil, solid-fuel-from-light-oil,
solid-fuel-from-petroleum-gas, advanced-oil-processing, heavy-oil-cracking,
light-oil-cracking.

**Required simplification (blocker):** `rocket-part` is category
`rocket-building`, which in Factorio 2.1 is craftable only by `rocket-silo`.
The silo is neither in `MACHINE_ALLOWLIST` nor in the registry (only the nine
allowed machines are parsed), so a literal `rocket-part: 1.0` target makes
`build_plan` fail with "no machine can craft recipe 'rocket-part'". The config
therefore targets the three components at the same rate; the final 3→1 silo
step is outside the current machine model.

| recipe | machines | rate (crafts/s) | inputs/s | outputs/s |
|---|---|---|---|---|
| processing-unit | 8 | 1.000 | e-circuit 20.0, adv-circuit 2.0, acid 5.0 | PU 1.0 |
| advanced-circuit | 10 | 2.083 | e-circuit 4.167, plastic 4.167, cable 8.333 | adv-circuit 2.083 |
| electronic-circuit | 10 | 25.000 | iron 25.0, cable 75.0 | e-circuit 25.0 |
| copper-cable | 18 | 45.000 | copper 45.0 | cable 90.0 |
| low-density-structure | 12 | 1.000 | steel 2.0, copper 20.0, plastic 5.0 | LDS 1.0 |
| rocket-fuel | 12 | 1.000 | solid-fuel 10.0, light 10.0 | rocket-fuel 1.0 |
| solid-fuel-from-heavy-oil | 3 | 3.000 | heavy 60.0 | solid-fuel 3.0 |
| solid-fuel-from-light-oil | 8 | 8.000 | light 80.0 | solid-fuel 8.0 |
| solid-fuel-from-petroleum-gas | 1 | 1.000 | petroleum 20.0 | solid-fuel 1.0 |
| plastic-bar | 5 | 5.000 | petroleum 100.0, coal 5.0 | plastic 10.0 |
| sulfur | 4 | 4.000 | water 120.0, petroleum 120.0 | sulfur 8.0 |
| sulfuric-acid | 1 | 1.000 | sulfur 5.0, iron 1.0, water 100.0 | acid 50.0 |
| advanced-oil-processing | 60 | 12.000 | crude 1200.0, water 600.0 | heavy 300.0, light 540.0, petroleum 660.0 |

Totals: **152 machines**, 56.07 MW, supplied `crude-oil 1200/s`,
`water 820/s`, `coal 5/s`, `iron-plate 26/s`, `copper-plate 65/s`,
`steel-plate 2/s`.
Fluids: solid fuel is split 3 heavy / 8 light / 1 petroleum; heavy is 60/s
consumed and 240/s surplus, light 90/s consumed (80 SF + 10 rocket fuel) and
450/s surplus, petroleum 420/s surplus; sulfuric acid 45/s surplus (single
chemical plant minimum).
Simplification: plates supplied; no smelting; component targets as above.

## Updated totals (after LP integerizer fix)

Final `build_plan` result (verified, `out/registry.json`):

- **B2, 46 machines, 16.65 MW**: chemical-science-pack=10, engine-unit=9,
  advanced-circuit=8, advanced-oil-processing=5, copper-cable=5,
  electronic-circuit=2, light-oil-cracking=2, plastic-bar=2, sulfur=1,
  iron-gear-wheel=1, pipe=1. Supplied: iron 12.5, copper 12.5, steel 1.125,
  coal 2, crude 100/s, water 110/s.
- **B3, 41 machines, 14.43 MW**: advanced-oil-processing=12,
  advanced-circuit=10, processing-unit=8, plastic-bar=3, sulfur=3,
  copper-cable=2, light-oil-cracking=2, sulfuric-acid=1. Supplied:
  electronic-circuit 24.17/s, iron 1, copper 5, coal 3, crude 240/s, water 340/s.
- **B4, 110 machines, 38.69 MW**: advanced-oil-processing=20, copper-cable=17,
  low-density-structure=12, rocket-fuel=12, advanced-circuit=10,
  electronic-circuit=10, processing-unit=8, solid-fuel-from-light-oil=8,
  plastic-bar=5, solid-fuel-from-heavy-oil=3, sulfur=3, sulfuric-acid=1,
  solid-fuel-from-petroleum-gas=1. Supplied: iron 26, copper 62.5, steel 2,
  coal 5, crude 400/s, water 390/s.

## Known planner behaviour (historical note)

The tables above predate the integerizer fix. `build_plan` now uses the
producing recipe's output amount (`items/s per machine`) when repairing a
rounding deficit, so refinery counts are correct (B2=5, B3=12, B4=20) and
byproduct surplus is minimal. Remaining surplus that the configs intentionally
accept: heavy/light oil byproducts to the abstract sink (LP-04 policy).
