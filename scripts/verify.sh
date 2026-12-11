#!/usr/bin/env bash
# AITorio acceptance gate (ORC-05): one exit code for the whole prototype.
#
#   bash scripts/verify.sh [--quick]
#
# --quick skips the headless browser stage (and any slow test run); it still
# runs build/verify/inspect/render/serve and writes the review bundle.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${ROOT}"

MODE="full"
for arg in "$@"; do
  case "${arg}" in
    --quick) MODE="quick" ;;
    -h|--help)
      sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "verify: unknown argument: ${arg}" >&2
      exit 2
      ;;
  esac
done

# Prefer the project venv; fall back to uv.
if [ -x "./.venv/bin/python" ]; then
  PY=(./.venv/bin/python)
else
  PY=(uv run python)
fi

now_ms() { "${PY[@]}" -c 'import time; print(int(time.time() * 1000))'; }

hash_file() {
  "${PY[@]}" -c '
import hashlib
import sys

h = hashlib.sha256()
with open(sys.argv[1], "rb") as fh:
    for chunk in iter(lambda: fh.read(1 << 20), b""):
        h.update(chunk)
print("sha256:" + h.hexdigest() + "  " + sys.argv[1])
' "$1"
}

key_numbers() {
  "${PY[@]}" -c '
import json

def load(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}

v = load("out/B0/validation.json")
m = load("out/B0/metrics.json")
if v:
    print("validation: status=%s errors=%s warnings=%s"
          % (v.get("status"), v.get("errors"), v.get("warnings")))
else:
    print("validation: missing")
if m:
    b = m.get("bbox", {})
    print("metrics: bbox=%sx%s area=%s machines=%s belts=%s pipes=%s "
          "transport=%s power=%s"
          % (b.get("width"), b.get("height"), m.get("area_bbox"),
             m.get("machine_count"), m.get("belt_tiles"), m.get("pipe_tiles"),
             m.get("transport_cost"), m.get("power_coverage")))
else:
    print("metrics: missing")
'
}

STAGE_REPORT=""
CURRENT_STAGE="startup"
CURRENT_CMD=""
STAGE_SKIP_REASON=""
STAGE_LOG="$(mktemp "${TMPDIR:-/tmp}/aitorio-verify.XXXXXX")"

cleanup() { rm -f "${STAGE_LOG}"; }
trap cleanup EXIT
trap 'rc=$?; echo "VERIFY FAILED at ${CURRENT_STAGE}" >&2; echo "  command: ${CURRENT_CMD:-$BASH_COMMAND}" >&2; exit ${rc}' ERR

run_stage() {
  local name="$1"
  local display="$2"
  shift 2
  CURRENT_STAGE="${name}"
  CURRENT_CMD="${display}"
  STAGE_SKIP_REASON=""

  local t0 t1 rc dt status line
  t0="$(now_ms)"
  : > "${STAGE_LOG}"
  if "$@" >"${STAGE_LOG}" 2>&1; then rc=0; else rc=$?; fi
  t1="$(now_ms)"
  dt=$((t1 - t0))

  if [ "${rc}" -ne 0 ]; then
    echo "VERIFY FAILED: stage ${name}" >&2
    echo "  command: ${display}" >&2
    echo "  exit code: ${rc}" >&2
    echo "  --- output (last 40 lines) ---" >&2
    tail -n 40 "${STAGE_LOG}" >&2 || true
    exit "${rc}"
  fi

  status="OK"
  if [ -n "${STAGE_SKIP_REASON}" ]; then
    status="SKIP"
  fi
  line="$(printf '  %-24s %-4s %6sms' "${name}" "${status}" "${dt}")"
  if [ -n "${STAGE_SKIP_REASON}" ]; then
    line="${line}  (${STAGE_SKIP_REASON})"
  fi
  echo "${line}"
  if [ "${status}" = "SKIP" ] && [ -s "${STAGE_LOG}" ]; then
    sed 's/^/  | /' "${STAGE_LOG}"
  fi
  STAGE_REPORT="${STAGE_REPORT}${line}"$'\n'
}

skip_stage() {
  local name="$1"
  local reason="$2"
  local line
  line="$(printf '  %-24s %-4s %6sms' "${name}" "SKIP" "0")"
  line="${line}  (${reason})"
  echo "${line}"
  STAGE_REPORT="${STAGE_REPORT}${line}"$'\n'
}

stage_registry() {
  if [ -f out/registry.json ]; then
    echo "registry present: out/registry.json"
  else
    "${PY[@]}" -m aitorio.cli data build
  fi
}

stage_inspect() {
  "${PY[@]}" -m aitorio.cli inspect out/B0/layout.json --format ascii > out/B0/inspect.txt
  test -s out/B0/inspect.txt
}

stage_render() {
  "${PY[@]}" -m aitorio.cli render out/B0/layout.json --svg out/B0.svg
  "${PY[@]}" -c "import xml.etree.ElementTree as ET; ET.parse('out/B0.svg')"
}

stage_headless() {
  if ! "${PY[@]}" -c 'import playwright' >/dev/null 2>&1; then
    STAGE_SKIP_REASON="playwright not installed"
    echo "HEADLESS: SKIP (playwright not installed)"
    return 0
  fi
  if ! "${PY[@]}" -c '
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    browser = p.chromium.launch()
    browser.close()
' >/dev/null 2>&1; then
    STAGE_SKIP_REASON="playwright browsers not installed"
    echo "HEADLESS: SKIP (playwright browsers not installed)"
    return 0
  fi
  if [ -f tests/web/test_headless.py ]; then
    "${PY[@]}" -m pytest tests/web/test_headless.py -q
  else
    STAGE_SKIP_REASON="tests/web/test_headless.py not found"
    echo "HEADLESS: SKIP (tests/web/test_headless.py not found)"
  fi
}

stage_bundle() {
  mkdir -p out/verify
  local generated
  generated="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

  {
    echo "# AITorio verify report"
    echo
    echo "- generated: ${generated}"
    echo "- mode: ${MODE}"
    echo "- status: pass"
    echo
    echo "## Stages"
    echo '```'
    printf '%s' "${STAGE_REPORT}"
    echo '```'
    echo
    echo "## Key numbers"
    echo '```'
    key_numbers
    echo '```'
    echo
    echo "## Artifacts"
    echo
    echo "- layout: \`out/B0/layout.json\`"
    echo "- metrics: \`out/B0/metrics.json\`"
    echo "- validation: \`out/B0/validation.json\`"
    echo "- svg: \`out/B0.svg\`"
    echo "- inspect: \`out/B0/inspect.txt\`"
    echo "- hashes: \`out/verify/hashes.txt\`"
  } > out/verify/report.md

  : > out/verify/hashes.txt
  for f in out/B0/layout.json out/B0/metrics.json out/B0/validation.json \
           out/B0/plan.json out/B0/blocks.json out/B0/inspect.txt out/B0.svg; do
    if [ -f "${f}" ]; then
      hash_file "${f}" >> out/verify/hashes.txt
    fi
  done

  echo "bundle: out/verify/report.md out/verify/hashes.txt"
}

TOTAL_START="$(now_ms)"

echo "=== AITorio verify (${MODE}) ==="

run_stage "[1/11] ruff" "${PY[*]} -m ruff check src tests" \
  "${PY[@]}" -m ruff check src tests

run_stage "[2/11] mypy" "${PY[*]} -m mypy src/aitorio" \
  "${PY[@]}" -m mypy src/aitorio

run_stage "[3/11] pytest" "${PY[*]} -m pytest -m 'not slow' -q" \
  "${PY[@]}" -m pytest -m "not slow" -q

run_stage "[4/11] registry" "test -f out/registry.json || aitorio data build" \
  stage_registry

run_stage "[5/11] build B0" "${PY[*]} -m aitorio.cli build configs/B0.yaml" \
  "${PY[@]}" -m aitorio.cli build configs/B0.yaml

run_stage "[6/11] verify B0" "${PY[*]} -m aitorio.cli verify out/B0/layout.json --strict" \
  "${PY[@]}" -m aitorio.cli verify out/B0/layout.json --strict

run_stage "[7/11] inspect B0" "aitorio inspect out/B0/layout.json --format ascii > out/B0/inspect.txt" \
  stage_inspect

run_stage "[8/11] render B0" "aitorio render out/B0/layout.json --svg out/B0.svg" \
  stage_render

run_stage "[9/11] serve smoke" "${PY[*]} -m aitorio.cli serve --out out/B0 --smoke" \
  "${PY[@]}" -m aitorio.cli serve --out out/B0 --smoke

if [ "${MODE}" = "quick" ]; then
  skip_stage "[10/11] headless" "quick mode"
else
  run_stage "[10/11] headless" "pytest tests/web/test_headless.py (if playwright installed)" \
    stage_headless
fi

run_stage "[11/11] bundle" "write out/verify/report.md + out/verify/hashes.txt" \
  stage_bundle

TOTAL_MS=$(( $(now_ms) - TOTAL_START ))
TOTAL_S="$("${PY[@]}" -c "print(f'{${TOTAL_MS} / 1000:.2f}')")"

echo
echo "=== VERIFY REPORT (${MODE}) ==="
printf '%s' "${STAGE_REPORT}"
key_numbers
echo "artifacts:"
echo "  layout:     out/B0/layout.json"
echo "  metrics:    out/B0/metrics.json"
echo "  validation: out/B0/validation.json"
echo "  svg:        out/B0.svg"
echo "  inspect:    out/B0/inspect.txt"
echo "  report:     out/verify/report.md"
echo "  hashes:     out/verify/hashes.txt"
echo "status: PASS  total: ${TOTAL_S}s"
