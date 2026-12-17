# AITorio

Entity-level Factorio 2.1 (Space Age, Nauvis) factory planner prototype:
config → LP production plan → blocks/ports → placement (SA + Pareto) →
belts/fluids/power routing → validated layout, PNG/SVG, local viewer.

**Version:** `0.1.0` · B0/B1 pass structural validation on Windows. The benchmark audit tracks physical throughput and open B2–B4 routing failures in [`docs/02-status.md`](docs/02-status.md).

## Requirements

- Python 3.12 and [uv](https://docs.astral.sh/uv/).
- Factorio **2.1.25 + Space Age** is needed to regenerate the registry or use
  real sprites. The checked-in registry supports planning, structural
  validation and SVG without a game installation.
- Override detection with `AITORIO_FACTORIO_DATA` (the install's `data`
  directory) and `AITORIO_FACTORIO_BIN` (the `factorio` executable).
  On Windows, autodetection checks the Steam installation and its libraries.
  The default write-data directory is `%APPDATA%\Factorio`. Set
  `AITORIO_FACTORIO_USER_DATA` to direct the dump to a portable or isolated
  directory.

## Quickstart

```bash
brew install uv                       # or: curl -LsSf https://astral.sh/uv/install.sh | sh
uv sync --locked --extra dev --python 3.12
uv run aitorio --version              # aitorio 0.1.0
```

On Windows, install `uv` and run the following in PowerShell from the project root.

```powershell
$env:PYTHONUTF8 = '1'
uv sync --locked --extra dev --python 3.12
uv run aitorio --version
uv run aitorio --registry out/registry.json data check
uv run playwright install chromium
uv run ruff check .
uv run mypy src
uv run pytest -q -rs

$run = 'out/audit-' + (Get-Date -Format 'yyyyMMdd-HHmmss-fff')
$b0 = Join-Path $run 'B0'
uv run aitorio build configs/B0.yaml --out $b0
Copy-Item (Join-Path $b0 'validation.json') (Join-Path $b0 'validation.build.json')
uv run aitorio --registry out/registry.json verify (Join-Path $b0 'layout.json') --strict
uv run aitorio inspect (Join-Path $b0 'layout.json') --format ascii
uv run aitorio render (Join-Path $b0 'layout.json') --svg (Join-Path $b0 'render.svg')
uv run aitorio serve --out $b0 --smoke
```

To regenerate from the installed game, use a separate registry file.

```bash
uv run aitorio data dump              # runs factorio --dump-data; writes data/dump/manifest.json
uv run aitorio --registry out/registry-local.json data build
uv run aitorio --registry out/registry-local.json data sprites --smoke   # expect resolved>=10
uv run aitorio --registry out/registry-local.json data check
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
`verify` honors an explicit global `--registry` and returns 2 if it cannot
read that registry. Keep the actual `plan.json` alongside `layout.json` to
enable the comparisons against the production plan.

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

```text
uv run python -m aitorio.gates            # lint, types, tests, B0, SVG, API, Chromium
uv run python -m aitorio.gates --quick    # skip the headless browser stage
```

`scripts/verify.sh` provides the same entry point for Bash. The gate writes
`out/verify/report.md` and `hashes.txt`. `aitorio gate G0..G7 [--quick]` writes
`out/gates/G<N>.json`. Run the gates in a disposable copy to preserve existing
artifacts under `out/B0` and `out/B1`.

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
