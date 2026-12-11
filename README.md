# AITorio

Entity-level Factorio 2.1 (Space Age, Nauvis) factory planner prototype:
config → LP production plan → blocks/ports → placement (SA + Pareto) →
belts/fluids/power routing → validated layout, PNG/SVG, local viewer.

**Version:** `0.1.0` · **Status:** B0/B1 build and validate — see [`docs/02-status.md`](docs/02-status.md).

## Requirements

- Python 3.12 and [uv](https://docs.astral.sh/uv/).
- Factorio **2.1.25 + Space Age**, installed locally (Steam path is
  auto-detected). Game assets and dumps are **not** bundled.
- Override detection with `AITORIO_FACTORIO_DATA` (the install's `data`
  directory) and `AITORIO_FACTORIO_BIN` (the `factorio` executable).

## Quickstart

```bash
brew install uv                       # or: curl -LsSf https://astral.sh/uv/install.sh | sh
uv sync --extra dev
uv run aitorio --version              # aitorio 0.1.0
```

Regenerate data once per game version:

```bash
uv run aitorio data dump              # runs factorio --dump-data; writes data/dump/manifest.json
uv run aitorio data build             # normalize the dump -> out/registry.json
uv run aitorio --registry out/registry.json data sprites --smoke   # expect resolved>=10
uv run aitorio --registry out/registry.json data check             # 0 problems on Nauvis-only data
```

> The global `--registry` flag must come **before** the subcommand. `data check`
> validates the Nauvis-filtered registry (255 items, 33 fluids, 189 recipes,
> 9 machines) and exits 0 with `registry ok`.

Build, verify and view B0:

```bash
uv run aitorio build configs/B0.yaml
uv run aitorio verify out/B0/layout.json --strict
uv run aitorio inspect out/B0/layout.json --format ascii
uv run aitorio render out/B0/layout.json --svg out/B0/render.svg --png out/B0/render.png
uv run aitorio serve --out out/B0 --smoke          # API smoke, no server left running
uv run aitorio serve --out out/B0                  # http://127.0.0.1:8765
```

In the viewer, click **«План»** to edit targets, supplied/produce resources,
technologies, recipes, buildings and tiers, then **«Построить»**. The backend
(`GET /api/plan/options`, `POST /api/plan/build`, `POST /api/run/select`) writes
`out/ui/<name>/config.yaml`, runs the same pipeline via `subprocess.run([...])`,
and switches the served run; the page reloads with the new layout. Selecting a
technology adds its `unlock-recipe` effects to the allowed recipes. The UI is
Russian; display names come from `/api/i18n` (parsed from the game's `ru` locale),
while all IDs/JSON fields stay unchanged.

`build` exits 0 when `validation.json` has 0 errors (warnings allowed), 1 on a
pipeline/validation failure, 2 on bad config/input. `verify` exits 0 pass,
1 errors (warnings too with `--strict`), 2 bad input. `inspect`/`render` exit
0, or 2 on bad input; a PNG sprite failure is non-fatal (SVG/fallback remains).

## Artifacts

```text
out/registry.json       shared normalized registry (items, recipes, machines, sprites)
out/B0/plan.json        LP plan: machines, rates, inputs/outputs, values
out/B0/blocks.json      one block per machine + ports and lane flows
out/B0/placement.json · pareto.json   placed blocks; lambda sweep (area vs transport)
out/B0/layout.json      entities, nets, wires, blocks, warnings (main contract)
out/B0/metrics.json     area_bbox/area_used, belt/pipe cost, counts, power coverage
out/B0/validation.json  status, errors/warnings/infos, issues[]
out/B0/warnings.json · report.txt   warnings and report; render.svg|png after `render`
```

Identical config + seed → identical `layout.json` (timings excluded), covered by
`place --check-determinism` and `tests/test_determinism.py`.

## One-command gate

```bash
scripts/verify.sh            # ORC-05 gate: fmt/lint/types/tests/B0/verify/inspect/SVG/API
scripts/verify.sh --quick    # skip slow/headless stages, never skip verify
```

`scripts/verify.sh` is implemented (ORC-05): fail-fast by stage, writes
`out/verify/report.md` + `hashes.txt`. `aitorio gate G0..G7 [--quick]` writes
`out/gates/G<N>.json`; all eight gates pass in the current snapshot (G1 covers
the Nauvis-filtered registry).

## CLI

```text
data dump|build|check|sprites --smoke · plan · blocks check · place
build [--method sa|naive] [--no-pareto] · verify · inspect · render · serve
gate G0..G7 [--quick] · all commands accept --help
```

`plan`/`verify`/`inspect` accept `--format`; `build`/`serve` accept `--out DIR`;
`serve` adds `--port`/`--smoke`; `--strict` promotes warnings. `inspect --format
ascii` prints the map; global `--registry` precedes the subcommand.

## Assumptions (A1–A14 summary)

- **A1–A2** Dump via `factorio --dump-data` (CLI wrapper); machine per
  category from config, else the fastest allowed.
- **A3–A4** Lane capacity from belt speed (conservative, compressed flow);
  inserter throughput from `rotation_speed` (approximation).
- **A5–A6** Water is supplied (no miners/offshore pumps); one electric
  network, no generation/batteries/priorities.
- **A7–A8** Infinite plane, integer tile grid at (0,0); render frame 0 only.
- **A9–A10** Supplied/product terminals are virtual (no blueprint export);
  no modules, beacons or quality.
- **A11–A13** Nauvis content and fluids only; LP continuous + `ceil` by
  default (MILP opt-in).
- **A14** Blueprint export is out of scope; only entity-model compatibility.

## Licensing

No Factorio assets, dumps or extracted sprites are committed or distributed.
Prototype data and sprite PNGs are read at runtime from the user's local game
installation; missing sprites fall back to colored rectangles/icons, so the
pipeline and structural SVG work without game assets. Factorio is a trademark of Wube Software.

## Docs
- [`docs/02-status.md`](docs/02-status.md) — workstreams, gates, limitations;
  [`docs/agent-self-check.md`](docs/agent-self-check.md) — PASS/FAIL loop.
- [`docs/00-plan.md`](docs/00-plan.md), [`docs/01-implementation-plan.md`](docs/01-implementation-plan.md).
