"""Measure terminal throughput with the native Factorio scenario runner."""
import argparse
import json
import math
import subprocess
from pathlib import Path


def explicit_outlet_offers(entities, supplied):
    groups = {}
    for entity in entities:
        if entity["kind"] == "terminal" and entity["extra"].get("role") == "producer":
            groups.setdefault(entity["item"], []).append(entity)
    offers = {}
    for item, outlets in groups.items():
        if not any("supply_rate" in outlet["extra"] for outlet in outlets):
            continue
        logical_ids = {outlet["extra"].get("logical_terminal") for outlet in outlets}
        rates = [outlet["extra"].get("supply_rate") for outlet in outlets]
        nominal = supplied.get(item, 0)
        if (len(logical_ids) != 1 or not all(logical_ids)
                or any(type(rate) not in (int, float) or not 0 < rate <= nominal for rate in rates)
                or not math.isclose(sum(rates), nominal, rel_tol=0, abs_tol=1e-8)):
            raise ValueError(f"Outlet rates for {item} must be positive and sum to the planned supply")
        offers.update((outlet["entity_id"], rate) for outlet, rate in zip(outlets, rates, strict=True))
    return offers


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path, help="build directory containing plan.json and layout.json")
    parser.add_argument("--factorio", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--warmup", type=int, default=600, help="simulated seconds")
    parser.add_argument("--measure", type=int, default=300, help="simulated seconds")
    parser.add_argument("--supply-multiplier", type=float, default=1.0,
                        help="multiply the offer at declared supply terminals only")
    parser.add_argument("--probe-belt", action="append", nargs=2, metavar=("X", "Y"),
                        type=int, default=[], help="record native belt inventories at a tile")
    parser.add_argument("--rated-fluid-sinks", action="store_true",
                        help="diagnose fluid competition with extraction capped at the declared rate")
    args = parser.parse_args()
    if args.warmup < 0 or args.measure <= 0:
        parser.error("require nonnegative warm-up and positive measurement interval")
    if not 0 < args.supply_multiplier <= 100:
        parser.error("supply multiplier must be positive and no greater than 100")

    binary = args.factorio.resolve()
    output = args.out.resolve()
    output.mkdir(parents=True, exist_ok=True)
    layout = json.loads((args.run / "layout.json").read_bytes())
    plan = json.loads((args.run / "plan.json").read_bytes())
    try:
        outlet_offers = explicit_outlet_offers(layout["entities"], plan["supplied"])
    except ValueError as exc:
        parser.error(str(exc))
    fixture = {
        "entities": layout["entities"], "wires": layout["wires"], "bbox": layout["bbox"],
        "net_sources": {n["item"]: n.get("source") for n in layout["nets"] if n["kind"] == "belt"},
        "supplied": plan["supplied"], "products": plan["products"], "surplus": plan["surplus"],
        "surplus_mode": plan.get("surplus_mode", {}),
        "warmup": 60 * args.warmup, "measure": 60 * args.measure,
        "supply_multiplier": args.supply_multiplier,
        "belt_probes": sorted(set(map(tuple, args.probe_belt))),
        "outlet_offers": outlet_offers,
        "rated_fluid_sinks": args.rated_fluid_sinks,
    }
    instance = output / "instance"
    scenario = instance / "scenarios" / "aitorio-trial"
    scenario.mkdir(parents=True, exist_ok=True)
    (instance / "script-output").mkdir(exist_ok=True)
    data = binary.parent.parent.parent / "data"
    config = instance / "config.ini"
    config.write_text(f"[path]\nread-data={data.as_posix()}\nwrite-data={instance.as_posix()}\n",
                      encoding="utf-8")
    source = Path(__file__).with_name("factorio_trial.lua").read_text(encoding="utf-8")
    payload = json.dumps(fixture, ensure_ascii=True, separators=(",", ":"))
    if "]====]" in payload:
        raise ValueError("fixture collides with Lua string delimiter")
    (scenario / "control.lua").write_text(f"local payload = [====[{payload}]====]\n" + source,
                                          encoding="utf-8")
    result_file = instance / "script-output" / "aitorio-result.json"
    if result_file.exists():
        raise FileExistsError(f"Use a fresh trial output directory: {output}")
    command = [str(binary), "--config", str(config), "--disable-audio",
               "--test-scenario", "aitorio-trial", "--test-ticks", str(fixture["warmup"] + fixture["measure"] + 120)]
    with (output / "factorio.log").open("wb") as log:
        result = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, timeout=600, check=False)
    (output / "invocation.json").write_text(json.dumps(
        {"command": command, "exit_code": result.returncode}, indent=2), encoding="utf-8")
    if not result_file.is_file():
        raise SystemExit(f"Factorio produced no measurement (exit {result.returncode}); see {output / 'factorio.log'}")
    stats = json.loads(result_file.read_bytes())
    stats["source_layout"] = str((args.run / "layout.json").resolve())
    stats["exit_code"] = result.returncode
    (output / "result.json").write_text(json.dumps(stats, indent=2, sort_keys=True), encoding="utf-8")
    raise SystemExit(result.returncode)


if __name__ == "__main__":
    main()
