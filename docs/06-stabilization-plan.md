# AITorio stabilization plan (2026-12-17)

Goal: make the planner produce valid layouts for the UI default plan and B0–B4
from the general pipeline, without benchmark-specific branches and without
editing tests.

Constraints:
- Do not modify or weaken anything under `tests/`.
- Keep determinism (identical config + seed -> identical normalized JSON).
- Preserve existing passing benchmarks B0–B3 unless a deliberate acceptance
  change is agreed.

## P0 — Hygiene and baseline

1. `ruff check src tests` -> 0 (I001, B905, B007, B023).
2. `mypy src/aitorio` -> 0 (data.py platform guard, validate.py Optionals,
   routing.py types, router_v2 report/attempt typing, pipeline Optional tiers).
3. Minimal-fixture compatibility without touching tests: splitter prototype
   selection/validation must work when the fixture lacks `fast-splitter`.
4. Tests are intentionally left untouched to save time; stale area thresholds
   (`<=1560`/`<=1568`) are treated as known test drift, not product targets.
5. Record factual B0–B4 metrics in docs; do not let docs drive code.

## P1 — Unified routing core

1. Promote `router_v2` from opt-in repair to the general item-belt router.
   Remove reliance on legacy post-passes for new layouts.
2. Honest physical capacity: a logical net with rate above one lane must have
   real parallel physical lines; validation checks per-line/edge load instead
   of `capacity = belt_cap * lines`.
3. Negotiated congestion / deterministic rip-up for dense multi-input rows;
   rollback transaction only accepts layouts improving strict validation.
4. Fluid routing: generalize native pipe-to-ground / pipe routing; no
   `cfg.name`, `seed`, or `game_version` branches in production routing.

## P2 — Ports, placement and power

1. `blocks.py` row templates must plan lanes for every input/output net;
   multi-input rows must have reachable approaches (or be split into blocks).
2. Reserve pole sites before routing. `small-electric-pole` must be able to
   cover rows or the planner must adapt geometry so coverage is 100%.
3. Remove benchmark-specific hardcoding (`b2_apron`, B3 anchor, B4 lengths)
   from production paths after generalized equivalents exist.

## P3 — Scenarios and acceptance

1. UI default plan (`processing-unit: 1.0`, seed 1234, UI defaults):
   build exit 0, strict 0 errors, `power_coverage == 1.0`.
2. `POST /api/plan/build` frontier test returns ok with 0 errors.
3. B0–B4: strict 0 errors (B0/B1 0 warnings, B2/B3/B4 as agreed).
4. `pytest -q`, `ruff check .`, `mypy src` green; determinism checks pass.
