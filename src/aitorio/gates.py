"""Quality gates GATE-00..GATE-07 (implementation plan §5).

Each gate runs real commands against the repository, writes
``out/gates/G<N>.json`` and returns 0 only when every check exited 0.
"""
from __future__ import annotations

import argparse
import re
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .util import read_json, sha256_file, write_json

PY = sys.executable
ROOT = Path(__file__).resolve().parents[2]

GATES: dict[str, dict[str, str]] = {
    "G0": {
        "gate": "GATE-00",
        "title": "Foundations/CI",
        "blocked_stage": "Wave 1",
    },
    "G1": {
        "gate": "GATE-01",
        "title": "Data",
        "blocked_stage": "Wave 3",
    },
    "G2": {
        "gate": "GATE-02",
        "title": "LP",
        "blocked_stage": "Wave 4",
    },
    "G3": {
        "gate": "GATE-03",
        "title": "Blocks",
        "blocked_stage": "Wave 5",
    },
    "G4": {
        "gate": "GATE-04",
        "title": "Placement",
        "blocked_stage": "Wave 6",
    },
    "G5": {
        "gate": "GATE-05",
        "title": "Routing",
        "blocked_stage": "Wave 7",
    },
    "G6": {
        "gate": "GATE-06",
        "title": "Integration",
        "blocked_stage": "GATE-07",
    },
    "G7": {
        "gate": "GATE-07",
        "title": "Acceptance",
        "blocked_stage": "prototype closure",
    },
}

# Artifact key -> repository-relative path.  Only paths that exist are reported.
_ARTIFACT_CANDIDATES: tuple[tuple[str, str], ...] = (
    ("layout", "out/B0/layout.json"),
    ("validation", "out/B0/validation.json"),
    ("metrics", "out/B0/metrics.json"),
    ("plan", "out/B0/plan.json"),
    ("blocks", "out/B0/blocks.json"),
    ("inspect", "out/B0/inspect.txt"),
    ("svg", "out/B0.svg"),
    ("b1_layout", "out/B1/layout.json"),
    ("b1_validation", "out/B1/validation.json"),
    ("b1_metrics", "out/B1/metrics.json"),
    ("b1_plan", "out/B1/plan.json"),
    ("b1_blocks", "out/B1/blocks.json"),
)
_HASH_FILENAMES = frozenset({"layout.json", "validation.json", "metrics.json"})

_XML_CHECK = "import xml.etree.ElementTree as ET; ET.parse('out/B0.svg')"
_IMPROVEMENT_RE = re.compile(r"improvement=([0-9]+(?:\.[0-9]+)?)%")


@dataclass
class CheckResult:
    """Outcome of one gate check."""

    name: str
    cmd: str
    exit_code: int
    output: str = ""
    duration_s: float = 0.0

    def as_dict(self) -> dict[str, object]:
        return {"name": self.name, "cmd": self.cmd, "exit_code": self.exit_code}


def _cli(*args: str) -> list[str]:
    return [PY, "-m", "aitorio.cli", *args]


def _pytest(*args: str) -> list[str]:
    return [PY, "-m", "pytest", *args]


def _display(argv: list[str]) -> str:
    parts = list(argv)
    if parts and parts[0] == PY:
        parts = ["python", *parts[1:]]
    return " ".join(shlex.quote(part) for part in parts)


def _run(
    name: str,
    argv: list[str],
    *,
    display: str | None = None,
    stdout_file: str | None = None,
) -> CheckResult:
    """Run one command (cwd = repo root) and capture its result."""
    cmd = display or _display(argv)
    started = time.perf_counter()
    if argv[0] == PY:
        argv = [PY, "-X", "utf8", *argv[1:]]
    try:
        if stdout_file is not None:
            target = ROOT / stdout_file
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "w", encoding="utf-8") as handle:
                proc = subprocess.run(
                    argv,
                    cwd=ROOT,
                    stdout=handle,
                    stderr=subprocess.PIPE,
                    encoding="utf-8",
                    errors="replace",
                )
            output = proc.stderr or ""
        else:
            proc = subprocess.run(argv, cwd=ROOT, capture_output=True, encoding="utf-8", errors="replace")
            output = (proc.stdout or "") + (proc.stderr or "")
        return CheckResult(name=name, cmd=cmd, exit_code=proc.returncode, output=output,
                           duration_s=time.perf_counter() - started)
    except OSError as exc:  # command missing / not executable
        return CheckResult(name=name, cmd=cmd, exit_code=127, output=str(exc))


def _collect_artifacts() -> tuple[dict[str, str], dict[str, str]]:
    artifacts: dict[str, str] = {}
    hashes: dict[str, str] = {}
    for key, rel in _ARTIFACT_CANDIDATES:
        path = ROOT / rel
        if not path.exists():
            continue
        artifacts[key] = rel
        if path.name in _HASH_FILENAMES or path.suffix == ".svg":
            hashes[rel] = sha256_file(path)
    return artifacts, hashes


def _gate_g0(_quick: bool) -> list[CheckResult]:
    return [
        _run("ruff check src tests", [PY, "-m", "ruff", "check", "src", "tests"]),
        _run("mypy src/aitorio", [PY, "-m", "mypy", "src/aitorio"]),
        _run("pytest (not slow)", _pytest("-m", "not slow", "-q")),
        _run("aitorio --version", _cli("--version")),
    ]


def _gate_g1(_quick: bool) -> list[CheckResult]:
    checks: list[CheckResult] = []
    if not (ROOT / "out/registry.json").exists():
        checks.append(_run("data build (registry missing)", _cli("data", "build")))
    checks.extend(
        [
            _run("pytest tests/data", _pytest("tests/data", "-q")),
            _run(
                "data check",
                [PY, "-m", "aitorio.cli", "--registry", "out/registry.json", "data", "check"],
                display="aitorio --registry out/registry.json data check",
            ),
            _run("data sprites --smoke", _cli("data", "sprites", "--smoke")),
        ]
    )
    return checks


def _gate_g2(_quick: bool) -> list[CheckResult]:
    return [
        _run("pytest tests/lp", _pytest("tests/lp", "-q")),
        _run(
            "plan B0 -> out/B0/plan.json",
            _cli("plan", "configs/B0.yaml", "--format", "json"),
            display="aitorio plan configs/B0.yaml --format json > out/B0/plan.json",
            stdout_file="out/B0/plan.json",
        ),
        _run("pytest B0 reference", _pytest("tests/lp/test_b0_reference.py", "-q")),
    ]


def _gate_g3(_quick: bool) -> list[CheckResult]:
    checks: list[CheckResult] = []
    if not (ROOT / "out/B0/blocks.json").exists():
        checks.append(_run("build B0 (blocks missing)", _cli("build", "configs/B0.yaml")))
    checks.extend(
        [
            _run("pytest tests/blocks", _pytest("tests/blocks", "-q")),
            _run("blocks check B0", _cli("blocks", "check", "--blocks", "out/B0/blocks.json")),
        ]
    )
    return checks


def _gate_g4(_quick: bool) -> list[CheckResult]:
    checks = [
        _run("pytest tests/placement", _pytest("tests/placement", "-q")),
    ]
    place = _run(
        "place B1 (overlap + determinism)",
        _cli("place", "configs/B1.yaml", "--check-overlap", "--check-determinism"),
    )
    checks.append(place)

    match = _IMPROVEMENT_RE.search(place.output)
    if match is None:
        checks.append(
            CheckResult(
                name="placement improvement >= 20.00% (not found in output)",
                cmd="parse `place` output: improvement=XX.XX%",
                exit_code=1,
                output=place.output,
            )
        )
    else:
        improvement = float(match.group(1))
        passed = improvement >= 20.0
        checks.append(
            CheckResult(
                name=f"placement improvement >= 20.00% (got {improvement:.2f}%)",
                cmd="parse `place` output: improvement=XX.XX%",
                exit_code=0 if passed else 1,
                output="" if passed else place.output,
            )
        )
    return checks


def _gate_g5(_quick: bool) -> list[CheckResult]:
    return [
        _run("build B0", _cli("build", "configs/B0.yaml")),
        _run("build B1", _cli("build", "configs/B1.yaml")),
        _run("verify B0 --strict", _cli("verify", "out/B0/layout.json", "--strict")),
        _run("verify B1 --strict", _cli("verify", "out/B1/layout.json", "--strict")),
    ]


def _gate_g6(quick: bool) -> list[CheckResult]:
    verify_args = ["--quick"] if quick else []
    checks = [
        _run("project verification", [PY, "-m", "aitorio.gates", *verify_args]),
        _run(
            "inspect B0 ascii",
            _cli("inspect", "out/B0/layout.json", "--format", "ascii"),
            display="aitorio inspect out/B0/layout.json --format ascii > out/B0/inspect.txt",
            stdout_file="out/B0/inspect.txt",
        ),
    ]

    inspect_path = ROOT / "out/B0/inspect.txt"
    non_empty = inspect_path.exists() and inspect_path.stat().st_size > 0
    checks.append(
        CheckResult(
            name="inspect.txt non-empty",
            cmd="test -s out/B0/inspect.txt",
            exit_code=0 if non_empty else 1,
            output="" if non_empty else "out/B0/inspect.txt is missing or empty",
        )
    )
    checks.extend(
        [
            _run(
                "render B0 --svg out/B0.svg",
                _cli("render", "out/B0/layout.json", "--svg", "out/B0.svg"),
            ),
            _run(
                "SVG well-formed XML",
                [PY, "-c", _XML_CHECK],
                display='python -c "import xml.etree.ElementTree as ET; ET.parse(\'out/B0.svg\')"',
            ),
            _run("serve --smoke", _cli("serve", "--out", "out/B0", "--smoke")),
        ]
    )
    return checks


def _gate_g7(quick: bool) -> list[CheckResult]:
    verify_args = ["--quick"] if quick else []
    checks = [
        _run("project verification", [PY, "-m", "aitorio.gates", *verify_args]),
    ]
    if quick:
        print("  [SKIP] pytest tests/acceptance (quick mode)")
    else:
        checks.append(_run("pytest tests/acceptance", _pytest("tests/acceptance", "-q")))
    return checks


_GATE_RUNNERS = {
    "G0": _gate_g0,
    "G1": _gate_g1,
    "G2": _gate_g2,
    "G3": _gate_g3,
    "G4": _gate_g4,
    "G5": _gate_g5,
    "G6": _gate_g6,
    "G7": _gate_g7,
}


def _emit_report(
    gate_id: str,
    checks: list[CheckResult],
    started_at: str,
    duration_s: float,
    quick: bool,
) -> int:
    meta = GATES[gate_id]
    passed = bool(checks) and all(check.exit_code == 0 for check in checks)
    status = "pass" if passed else "fail"
    artifacts, hashes = _collect_artifacts()
    report = {
        "gate": meta["gate"],
        "status": status,
        "started_at": started_at,
        "duration_s": round(duration_s, 3),
        "checks": [check.as_dict() for check in checks],
        "artifacts": artifacts,
        "hashes": hashes,
        "blocked_stage": meta["blocked_stage"],
    }
    report_path = ROOT / "out" / "gates" / f"{gate_id}.json"
    write_json(report_path, report)

    suffix = " [quick]" if quick else ""
    print(f"{meta['gate']} {meta['title']}{suffix}")
    for check in checks:
        mark = "PASS" if check.exit_code == 0 else "FAIL"
        print(f"  {mark}  {check.name}  (exit {check.exit_code})")
        if check.name == "aitorio --version" and check.exit_code == 0 and check.output.strip():
            print(f"        | {check.output.strip().splitlines()[0]}")
        if check.exit_code != 0 and check.output:
            for line in check.output.strip().splitlines()[-15:]:
                print(f"        | {line}")
    try:
        shown_path = report_path.relative_to(ROOT)
    except ValueError:  # pragma: no cover - report is always under ROOT
        shown_path = report_path
    print(f"{meta['gate']}: {status.upper()} in {duration_s:.2f}s -> {shown_path}")
    return 0 if passed else 1


def run_gate(gate_id: str, quick: bool = False) -> int:
    """Run one quality gate; return 0 on pass, 1 on failure, 2 on bad id."""
    key = gate_id.upper()
    runner = _GATE_RUNNERS.get(key)
    if runner is None:
        print(f"unknown gate: {gate_id} (expected G0..G7)", file=sys.stderr)
        return 2

    (ROOT / "out" / "gates").mkdir(parents=True, exist_ok=True)
    started_at = datetime.now(UTC).isoformat(timespec="seconds")
    started = time.perf_counter()
    checks = runner(quick)
    duration_s = time.perf_counter() - started
    return _emit_report(key, checks, started_at, duration_s, quick)


def verify_project(quick: bool = False) -> int:
    """Run the repository verification stages on the current Python runtime."""
    from xml.etree import ElementTree

    b0 = "out/B0"
    layout = f"{b0}/layout.json"
    validation = f"{b0}/validation.json"
    metrics = f"{b0}/metrics.json"
    inspect = f"{b0}/inspect.txt"
    svg = "out/B0.svg"
    artifacts = [layout, metrics, validation, f"{b0}/plan.json", f"{b0}/blocks.json", inspect, svg]
    stages: list[tuple[str, list[str], str | None]] = [
        ("ruff", [PY, "-m", "ruff", "check", "src", "tests"], None),
        ("mypy", [PY, "-m", "mypy", "src/aitorio"], None),
        ("pytest", _pytest("-m", "not slow", "-q"), None),
    ]
    if not (ROOT / "out/registry.json").is_file():
        stages.append(("registry", _cli("data", "build"), None))
    stages.extend([
        ("build B0", _cli("build", "configs/B0.yaml"), None),
        ("verify B0", _cli("verify", layout, "--strict"), None),
        ("inspect B0", _cli("inspect", layout, "--format", "ascii"), inspect),
        ("render B0", _cli("render", layout, "--svg", svg), None),
        ("serve smoke", _cli("serve", "--out", b0, "--smoke"), None),
    ])
    if not quick:
        stages.append(("headless", _pytest("tests/web/test_headless.py", "-q", "-rs"), None))

    status_lines = []
    for name, argv, stdout_file in stages:
        check = _run(name, argv, stdout_file=stdout_file)
        if check.exit_code:
            print(f"FAIL {name} ({check.exit_code})\n{check.cmd}", file=sys.stderr)
            print("\n".join(check.output.splitlines()[-40:]), file=sys.stderr)
            return check.exit_code
        if name == "inspect B0" and not (ROOT / inspect).stat().st_size:
            print("FAIL inspect B0: empty ASCII output", file=sys.stderr)
            return 1
        if name == "render B0":
            try:
                ElementTree.parse(ROOT / svg)
            except (OSError, ElementTree.ParseError) as exc:
                print(f"FAIL render B0: {exc}", file=sys.stderr)
                return 1
        skipped = [line for line in check.output.splitlines() if line.startswith("SKIPPED [")]
        if name == "headless" and skipped:
            status = "SKIP " + " ".join(skipped)
        else:
            status = "PASS"
        row = f"{name:<14} {status}  ({check.duration_s:.2f}s)"
        print(row)
        status_lines.append(row)
    if quick:
        print("headless       SKIP quick mode")
        status_lines.append("headless       SKIP quick mode")

    out = ROOT / "out/verify"
    out.mkdir(parents=True, exist_ok=True)
    lines = ["# AITorio verify report", "", f"- Generated {datetime.now(UTC).isoformat(timespec='seconds')}",
             f"- Mode {'quick' if quick else 'full'}", "- Status pass", "", "## Stages", "",
             "```", *status_lines, "```", "", "## Key numbers", ""]
    v = read_json(ROOT / validation)
    m = read_json(ROOT / metrics)
    lines.extend([f"- Validation {v['status']}, {v['errors']} errors, {v['warnings']} warnings",
                  f"- Area {m['area_bbox']}, power coverage {m['power_coverage']}", "",
                  "## Artifacts", "", *(f"- `{p}`" for p in artifacts), "- `out/verify/hashes.txt`"])
    (out / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (out / "hashes.txt").write_text(
        "".join(f"{sha256_file(ROOT / p)}  {p}\n" for p in artifacts), encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Verify the AITorio prototype")
    parser.add_argument("--quick", action="store_true", help="skip the headless browser stage")
    raise SystemExit(verify_project(quick=parser.parse_args().quick))
