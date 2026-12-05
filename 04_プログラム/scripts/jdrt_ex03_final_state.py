"""Summarize final states and road closure at the run horizon."""

import argparse
from collections import Counter
import csv
import gzip
import hashlib
import json
from pathlib import Path


EXCLUDED = {"admitted", "boundary_exit"}
FINAL_STATES = (
    "capacity_rejected", "no_origin_connection", "no_route", "walk_limit",
    "initial_or_current_closed", "route_cut", "stranded_drt", "time_limit",
)
OVER = "位置の道路が閾値超過"
AT_OR_BELOW = "位置の道路が閾値以下"
UNKNOWN = "位置不明"
FIELDS = ("final_status", "position_category", "count")
MODES = {"walk": "pedestrian", "car": "passenger", "drt": "passenger"}


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def csv_rows(path):
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8", newline="") as stream:
        yield from csv.DictReader(stream)


def closure_times(inputs, thresholds):
    times = {}
    for row in csv_rows(inputs / "hazard.csv"):
        mode = row["mode"]
        if "threshold_m" in row and float(row["threshold_m"]) != thresholds[mode]:
            raise ValueError(f"Unregistered threshold for {mode}: {row['edge_id']}")
        time = row["closure_sec"]
        times[mode, row["edge_id"]] = int(time) if time else None
    return times


def origin_roads(inputs):
    roads = {}
    fixture_origins = None
    for row in csv_rows(inputs / "place_positions.csv"):
        if row["kind"] != "origin":
            continue
        origin = row["place_id"]
        if "edge_id" in row:
            roads[origin] = row["edge_id"]
        else:
            # The fixture placement table stores offsets; origins.csv stores its roads.
            if fixture_origins is None:
                fixture_origins = {
                    r["origin_id"]: r["edge_id"] for r in csv_rows(inputs / "origins.csv")
                }
            roads[origin] = fixture_origins.get(origin, "")
    return roads


def person_positions(people, run_dir, inputs, horizon):
    """Return the road and closure mode where the executor provides a position."""
    positions, moving, actor_keys = {}, {}, {}
    drt_people = {
        pid for pid, person in people.items()
        if person["mode"] == "drt"
        and (person["boarding_started_sec"] or person["status"] == "stranded_drt")
    }
    assignments = {}
    if drt_people:
        assignments = {
            row["person_id"]: row["vehicle_id"]
            for row in csv_rows(run_dir / "request_results.csv")
        }

    at_origin = set()
    for pid, person in people.items():
        mode = person["mode"]
        if pid in drt_people:
            actor = assignments.get(pid)
            if actor:
                key = ("drt", actor, pid)
                actor_keys[pid] = key
                moving[key] = (
                    float(person["boarding_started_sec"] or 0),
                    min(horizon, float(person["alighted_sec"] or horizon)),
                )
        elif mode in ("walk", "car") and person["depart_sec"]:
            actor = pid if mode == "walk" else person["vehicle_id"]
            key = (mode, actor, "")
            actor_keys[pid] = key
            moving[key] = (float(person["depart_sec"]), horizon)
        else:
            at_origin.add(pid)

    latest = {}
    if moving:
        for row in csv_rows(run_dir / "actor_observations.csv.gz"):
            kind = row["kind"]
            key = (kind, row["actor_id"], row["active_person"] if kind == "drt" else "")
            if key not in moving:
                continue
            time = float(row["time_sec"])
            start, end = moving[key]
            if start <= time <= end and (key not in latest or time >= latest[key][0]):
                observation_kind = row["observation_kind"]
                edge = row["road_id"]
                if kind == "drt" and observation_kind == "reentry_pending":
                    edge = row.get("reentry_source_edge", "")
                latest[key] = time, edge, observation_kind

    for pid, key in actor_keys.items():
        if key not in latest:
            continue
        mode = key[0]
        _, edge, observation_kind = latest[key]
        if edge and not edge.startswith(":") and (
            observation_kind in ("onroad", "parked")
            or (mode == "drt" and observation_kind == "reentry_pending")
        ):
            positions[pid] = MODES[mode], edge
        elif mode == "car" and observation_kind == "departure_pending":
            at_origin.add(pid)

    if at_origin:
        origins = origin_roads(inputs)
        for pid in at_origin:
            person = people[pid]
            mode = "passenger" if person["mode"] == "car" else "pedestrian"
            positions[pid] = mode, origins.get(person["origin_id"])
    return positions


def summarize(run_dir, inputs=None, parameters=None, root=None):
    run_dir = Path(run_dir)
    manifest = read_json(run_dir / "manifest.json")
    horizon = manifest["end_sec"]
    inputs = Path(manifest["input_directory"] if inputs is None else inputs)
    if parameters is not None:
        parameter_path = Path(parameters)
    elif manifest.get("parameter_path"):
        parameter_path = Path(root if root is not None else Path.cwd()) / manifest["parameter_path"]
    else:
        raise ValueError("manifest.json に parameter_path がありません。--parameters を指定してください")
    parameter_bytes = parameter_path.read_bytes()
    if ("parameter_sha256" in manifest
            and hashlib.sha256(parameter_bytes).hexdigest() != manifest["parameter_sha256"]):
        raise ValueError(f"manifest.json の parameter_sha256 と一致しません: {parameter_path}")
    parameters = json.loads(parameter_bytes.decode("utf-8"))
    thresholds = {
        "passenger": parameters["hazard"]["vehicle_depth_m"],
        "pedestrian": parameters["hazard"]["pedestrian_depth_m"],
    }
    if parameters["execution"]["strict_closed_entry_inclusive"] is not True:
        raise ValueError("Expected the registered inclusive closure boundary")

    statuses = Counter()
    seen = set()
    people = {}
    for person in csv_rows(run_dir / "person_results.csv"):
        pid, status = person["person_id"], person["status"]
        if not pid or pid in seen:
            raise ValueError(f"Missing or duplicate person_id: {pid!r}")
        seen.add(pid)
        statuses[status] += 1
        if status in EXCLUDED:
            continue
        if status not in FINAL_STATES or person["mode"] not in MODES:
            raise ValueError(f"Unexpected final status or mode for {pid}")
        people[pid] = person

    counts = Counter()
    if people:
        closures = closure_times(inputs, thresholds)
        positions = person_positions(people, run_dir, inputs, horizon)
        for pid, person in people.items():
            key = positions.get(pid)
            category = UNKNOWN
            if key in closures:
                time = closures[key]
                category = OVER if time is not None and time <= horizon else AT_OR_BELOW
            counts[person["status"], category] += 1

    rows = [
        dict(zip(FIELDS, (state, category, counts[state, category])))
        for state in FINAL_STATES
        for category in (OVER, AT_OR_BELOW, UNKNOWN)
    ]
    expected = len(seen) - sum(statuses[status] for status in EXCLUDED)
    counted = sum(row["count"] for row in rows)
    manifest_states = (manifest.get("summary") or {}).get("states")
    csv_states = dict(statuses)
    if manifest_states is None:
        states_check = "照合なし"
    elif manifest_states == csv_states:
        states_check = "一致"
    else:
        states_check = "不一致"
    result = {
        "run_status": manifest.get("status", "status なし"),
        "horizon_sec": horizon,
        "thresholds_m": thresholds,
        "rows": rows,
        "accounting": {
            "total_people": len(seen),
            "admitted": statuses["admitted"],
            "boundary_exit": statuses["boundary_exit"],
            "expected": expected,
            "counted": counted,
            "passed": counted == expected,
        },
        "manifest_states_check": {
            "status": states_check,
            "manifest_states": manifest_states,
            "csv_states": csv_states,
        },
    }
    if "status" in manifest and result["run_status"] != "COMPLETED":
        result["warning"] = "完了していない run の集計"
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--inputs", type=Path, help="Path to the run's inputs")
    parser.add_argument("--parameters", type=Path, help="Override the manifest parameter file")
    parser.add_argument("--root", type=Path, default=Path.cwd(),
                        help="Base directory for the manifest parameter_path (default: current directory)")
    parser.add_argument("--out-dir", type=Path, required=True, help="Directory for both reports")
    args = parser.parse_args()
    try:
        result = summarize(args.run_dir, args.inputs, args.parameters, args.root)
        out_dir = args.out_dir.resolve()
        json_path = (out_dir / "ex03_final_state.json").resolve()
        csv_path = (out_dir / "ex03_final_state.csv").resolve()
        if json_path.parent != out_dir or csv_path.parent != out_dir:
            raise ValueError("Reports must be written under --out-dir")
        out_dir.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        with csv_path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(result["rows"])
    except (OSError, ValueError, KeyError) as error:
        parser.exit(2, f"EX-03: {error}\n")
    if ("warning" in result or not result["accounting"]["passed"]
            or result["manifest_states_check"]["status"] == "不一致"):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
