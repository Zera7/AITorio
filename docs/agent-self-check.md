# AITorio — agent self-check (autonomous)

Purpose: decide **PASS/FAIL without a GUI and without screenshots**. The
sources of truth are exit codes, `validation.json`, `metrics.json`,
`layout.json`, the ASCII map, structural SVG attributes, and `/api/*` +
`window.__AITORIO_STATE__`. A PNG/screenshot is never acceptance evidence.

Run from the repository root. Commands use `uv run`; `--registry` is global
and must precede the subcommand. Reference values below are for B0; always
compare artifacts against each other instead of hard-coding them.

## 0. Preconditions

```bash
uv --version                                   # any recent uv
uv sync --extra dev
uv run aitorio --version                       # expected: aitorio 0.1.0, exit 0
```

Factorio 2.1 + Space Age must be installed for sprites/PNG; the JSON pipeline
and SVG work without it. If `out/registry.json` is missing, run
`uv run aitorio data dump && uv run aitorio data build` (§7 needs the registry).

## 1. Fast test sanity (expected exit 0)

```bash
uv run ruff check .
uv run mypy src
uv run pytest -q                               # snapshot: 32 passed, 1 skipped
```

## 2. Unified gate + quality gates (expected exit 0)

```bash
scripts/verify.sh --quick        # expected 0; writes out/verify/report.md + hashes.txt
for g in G0 G1 G2 G3 G4 G5 G6 G7; do uv run aitorio gate "$g"; done   # all 0
```

A non-zero exit from `verify.sh` or any gate is a FAIL. Every gate writes
`out/gates/G<N>.json` (`status`, `checks`, `hashes`); a file without `checks`
or `hashes` is invalid. If `scripts/verify.sh` is absent, record
`SKIP: verify.sh missing`, not FAIL, and continue with §3–§9.

## 3. Build an isolated run (expected exit 0)

```bash
RUN=out/selfcheck
rm -rf "$RUN"
uv run aitorio build configs/B0.yaml --out "$RUN"
```

`build` exits 0 only when `validation.json` has 0 errors (warnings/infos are
allowed), 1 on pipeline/validation failure, 2 on bad config/input.
Expected reference (B0): 116 entities, 4 nets, bbox 40×13, area 520,
`transport_cost≈16.87`, `power_coverage=1.0`.

## 4. Read validation.json and metrics.json (assert exit 0)

```bash
python3 - <<'PY'
import json
from pathlib import Path
run = Path("out/selfcheck")
lay = json.loads((run / "layout.json").read_text())
met = json.loads((run / "metrics.json").read_text())
val = json.loads((run / "validation.json").read_text())

assert val["status"] == "pass" and val["errors"] == 0, val
b, mb = lay["bbox"], met["bbox"]
assert b == mb, (b, mb)
assert met["area_bbox"] == (b["max_x"] - b["min_x"]) * (b["max_y"] - b["min_y"])
assert met["area_bbox"] == b["area"]
# metrics excludes virtual terminals; layout.entities includes them.
nonvirtual = [e for e in lay["entities"] if not e.get("virtual")]
assert sum(met["counts"].values()) == len(nonvirtual), (met["counts"], len(nonvirtual))
assert met["machine_count"] == met["counts"].get("machine", 0)
assert met["inserter_count"] == met["counts"].get("inserter", 0)
assert met["belt_tiles"] == met["counts"].get("belt", 0)
assert met["pole_count"] == met["counts"].get("pole", 0)
assert met["transport_cost"] >= 0 and met["power_coverage"] > 0.999
print("OK", met["counts"], "entities", len(lay["entities"]),
      "area", met["area_bbox"], "transport", met["transport_cost"])
PY
```

Every assertion is mandatory. `validation.errors > 0` or a failed invariant
is FAIL. The expected B0 info (`rounding_surplus`) is not an error.

## 5. Strict verification (expected exit 0)

```bash
uv run aitorio verify "$RUN/layout.json" --strict
```

Exit 0 = no errors (warnings promoted); 1 = errors/warnings; 2 = bad input.
This rewrites `validation.json` in the run directory, so re-run §4 if in doubt.
`verify --format json` is available for machine parsing.

## 6. Inspect text + ASCII map (expected exit 0)

```bash
uv run aitorio inspect "$RUN/layout.json" --format ascii > "$RUN/inspect.txt"
test -s "$RUN/inspect.txt"
grep -q "non_empty=True" "$RUN/inspect.txt"
head -8 "$RUN/inspect.txt"
```

The map must contain machines/inserters/belts (`M`, `+`, `=`), and the summary
must show `validation: pass errors=0`. An empty map, missing legend, or zero
counts is FAIL. Also run `--format json` if you need stable counts.

## 7. Structural SVG (expected exit 0)

```bash
uv run aitorio render "$RUN/layout.json" --svg "$RUN/render.svg"
python3 - <<'PY'
import json, xml.etree.ElementTree as ET
lay = json.load(open("out/selfcheck/layout.json"))
root = ET.parse("out/selfcheck/render.svg").getroot()   # must parse as XML
ids = [e.get("data-id") for e in root.iter() if e.get("data-id")]
assert len(ids) == len(lay["entities"]), (len(ids), len(lay["entities"]))
assert len(ids) == len(set(ids))
for e in lay["entities"][:5]:
    assert e["entity_id"] in ids
print("svg ok:", len(ids), "entity ids")
PY
```

The SVG root must carry `data-schema`/`data-bbox`; entities must have
`data-id/name/x/y/direction`, nets `data-net`. A PNG (`--png`) is optional and
non-blocking; sprite failures fall back and do not change the verdict.

## 8. API smoke + headless state (API expected 200)

```bash
uv run aitorio serve --out "$RUN" --smoke       # expected exit 0, four 200s
uv run aitorio serve --out "$RUN" --port 8877 >"$RUN/serve.log" 2>&1 &
PID=$!
for _ in $(seq 1 20); do curl -sf http://127.0.0.1:8877/api/health >/dev/null && break; sleep 0.25; done
curl -sf http://127.0.0.1:8877/api/layout     -o "$RUN/api_layout.json"
curl -sf http://127.0.0.1:8877/api/metrics    -o "$RUN/api_metrics.json"
curl -sf http://127.0.0.1:8877/api/validation -o "$RUN/api_validation.json"

python3 - <<'PY'
import json
from pathlib import Path
run = Path("out/selfcheck")
al = json.loads((run / "api_layout.json").read_text())
am = json.loads((run / "api_metrics.json").read_text())
av = json.loads((run / "api_validation.json").read_text())
lay = json.loads((run / "layout.json").read_text())
met = json.loads((run / "metrics.json").read_text())
assert len(al["entities"]) == len(lay["entities"])
assert al["bbox"] == lay["bbox"]
assert am["area_bbox"] == met["area_bbox"]
assert av["status"] == "pass" and av["errors"] == 0
print("api ok:", len(al["entities"]), "entities, area", am["area_bbox"])
PY

# Optional headless DOM check. SKIP explicitly if Playwright is unavailable.
if command -v node >/dev/null && node -e "require.resolve('playwright')" 2>/dev/null; then
  node - <<'JS'
const fs = require("fs");
const { chromium } = require("playwright");
const lay = JSON.parse(fs.readFileSync("out/selfcheck/layout.json"));
const exp = {};
for (const e of lay.entities) exp[e.kind] = (exp[e.kind] || 0) + 1;
(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage();
  await page.goto("http://127.0.0.1:8877/");
  await page.waitForFunction(() => window.__AITORIO_STATE__ && window.__AITORIO_STATE__.ready);
  const s = await page.evaluate(() => window.__AITORIO_STATE__);
  if (s.entities !== lay.entities.length) throw new Error("entities mismatch");
  if (s.nets !== lay.nets.length) throw new Error("nets mismatch");
  for (const k of Object.keys(exp)) if (s.counts[k] !== exp[k]) throw new Error("count " + k);
  if (JSON.stringify(s.bbox) !== JSON.stringify(lay.bbox)) throw new Error("bbox mismatch");
  if (!s.validation || s.validation.status !== "pass") throw new Error("validation state");
  console.log("DOM state ok:", s.entities, "entities", s.nets, "nets");
  await browser.close();
})().catch((e) => { console.error(e); process.exit(1); });
JS
else
  echo "SKIP headless DOM: node/playwright not installed (API result remains authoritative)"
fi
kill "$PID" 2>/dev/null || true
```

`window.__AITORIO_STATE__` counts **all** entities (terminals included), unlike
`metrics.counts`; compare it to counts derived from `layout.json`, not to
`metrics.json`. A missing Playwright is a documented SKIP, never a FAIL.

## 9. Determinism (expected exit 0)

```bash
uv run aitorio place configs/B0.yaml --check-overlap --check-determinism
uv run aitorio build configs/B0.yaml --out out/selfcheck_a --no-pareto
uv run aitorio build configs/B0.yaml --out out/selfcheck_b --no-pareto
shasum -a 256 out/selfcheck_a/layout.json out/selfcheck_b/layout.json
```

Expect `0 overlaps`, `determinism: ... -> ok`, and identical hashes. Different
hashes with the same config+seed are FAIL. (Timings are excluded from
`layout.json`.)

## Exit-code reference

| Command | 0 | 1 | 2 |
|---|---|---|---|
| `build` | 0 validation errors | pipeline or validation errors | bad config/input |
| `verify` | no errors | errors (warnings too with `--strict`) | bad/unreadable layout or missing registry |
| `inspect` / `render` | success | — | bad input |
| `serve --smoke` | all endpoints 200 | an endpoint non-200 | app/TestClient failure |
| `place` | checks pass | overlap or hash mismatch | pipeline error |
| `data check` | 0 problems | referential problems | — |
| `data sprites --smoke` | ≥10 resolved | <10 resolved | install not found |
| `gate G<N>` | all checks exit 0 | any check failed | bad gate id |

## PASS/FAIL template

```text
AITorio agent self-check
Date: __________  Config: configs/B0.yaml  Run: out/selfcheck  Seed: 1234
Overall: PASS | FAIL | PASS WITH SKIPS (list)

| # | Check                    | Command / evidence                          | Expected            | Actual                  | Result |
|---|--------------------------|---------------------------------------------|---------------------|-------------------------|--------|
| 1 | Tests/lint/types         | ruff + mypy + pytest                        | exit 0, 32 passed   |                         |        |
| 2 | Unified gate             | scripts/verify.sh --quick                   | exit 0              |                         |        |
| 2b| Gates                    | aitorio gate G0; G1; G2..G7                 | exit 0 for all      |                         |        |
| 3 | Build                    | aitorio build configs/B0.yaml --out ...     | exit 0              |                         |        |
| 4 | validation.json          | status/errors                               | pass / 0            |                         |        |
| 5 | metrics invariants       | area = w*h; counts; coverage                | all assertions pass |                         |        |
| 6 | verify --strict          | aitorio verify ... --strict                 | exit 0              |                         |        |
| 7 | inspect ASCII            | --format ascii                              | non_empty=True      |                         |        |
| 8 | SVG                      | render --svg + XML/entity-id assertions     | valid, ids match    |                         |        |
| 9 | serve API                | /api/layout|metrics|validation              | 200; counts/bbox    |                         |        |
| 10| Headless DOM (optional)  | window.__AITORIO_STATE__                    | matches layout/SKIP |                         |        |
| 11| Determinism              | place --check-determinism; two builds       | same hash           |                         |        |

Skips (must be explicit): Playwright headless: yes/no · sprites/PNG: yes/no.
Key numbers: entities ___  nets ___  bbox ___x___  area ___  machines ___
belts ___  poles ___  transport ___  power_coverage ___  errors/warnings ___.
Hashes: layout.json sha256 ____________________  validation.json sha256 ____________________.
Notes / failing assertion: ________________________________________________.
```

Rules: any non-zero exit outside an explicit SKIP, any `errors > 0`, any failed
invariant, or a hash mismatch makes the run **FAIL**. Screenshots do not change
the verdict.
