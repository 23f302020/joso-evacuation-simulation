import csv
import gzip
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from scripts import jdrt_ex03_final_state as ex03


PERSON_FIELDS = (
    "person_id", "status", "mode", "origin_id", "vehicle_id", "depart_sec",
    "boarding_started_sec", "alighted_sec",
)
ACTOR_FIELDS = (
    "time_sec", "kind", "actor_id", "road_id", "active_person", "observation_kind",
    "reentry_source_edge",
)
HORIZON = 10
PARAMETERS = Path(__file__).resolve().parents[1] / "config" / "jdrt_realtime_choice_corrected_v1.json"


def write_csv(path, fields, rows):
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "wt", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(fields)
        writer.writerows(rows)


def person(pid, status="time_limit", mode="walk", origin="origin", vehicle="",
           depart="", boarding="", alighted=""):
    return pid, status, mode, origin, vehicle, depart, boarding, alighted


class FinalStateTest(unittest.TestCase):
    def setUp(self):
        root = Path(tempfile.mkdtemp(prefix=f"ex03-test-{uuid4().hex}-"))
        self.addCleanup(shutil.rmtree, root)
        self.run_dir = root / "run"
        self.inputs = root / "inputs"
        self.out_dir = root / "reports"
        self.run_dir.mkdir()
        self.inputs.mkdir()
        self.write_manifest(parameter_path=PARAMETERS.as_posix())

    def write_manifest(self, **fields):
        (self.run_dir / "manifest.json").write_text(json.dumps({
            "end_sec": HORIZON,
            "input_directory": self.inputs.as_posix(),
            **fields,
        }), encoding="utf-8")

    def run_cli(self, *options):
        with patch("sys.argv", [
            "jdrt_ex03_final_state.py", str(self.run_dir), "--out-dir", str(self.out_dir),
            *options,
        ]):
            return ex03.main()

    def read_report(self):
        return ex03.read_json(self.out_dir / "ex03_final_state.json")

    def results(self, people):
        write_csv(self.run_dir / "person_results.csv", PERSON_FIELDS, people)

    def table(self, result):
        return {(row["final_status"], row["position_category"]): row["count"]
                for row in result["rows"]}

    def test_accounting_unknown_and_mode_specific_inclusive_closure(self):
        self.results([
            person("car", mode="car"),
            person("walk"),
            person("waiting", mode="drt"),
            person("missing-origin", "no_origin_connection", origin="missing"),
            person("unlisted-road", "no_route", origin="unlisted"),
            person("never-closed", "walk_limit", origin="open"),
            person("in", "admitted"),
            person("out", "boundary_exit"),
        ])
        write_csv(self.inputs / "place_positions.csv", ("kind", "place_id", "edge_id"), [
            ("origin", "origin", "shared"),
            ("origin", "missing", ""),
            ("origin", "unlisted", "unlisted-road"),
            ("origin", "open", "open-road"),
            ("terminal", "origin", "open-road"),
        ])
        hazard = ex03.read_json(PARAMETERS)["hazard"]
        write_csv(self.inputs / "hazard.csv", ("edge_id", "mode", "closure_sec", "threshold_m"), [
            ("shared", "passenger", HORIZON + 1, hazard["vehicle_depth_m"]),
            ("shared", "pedestrian", HORIZON, hazard["pedestrian_depth_m"]),
            ("open-road", "pedestrian", "", hazard["pedestrian_depth_m"]),
        ])
        result = ex03.summarize(self.run_dir)
        counts = self.table(result)
        self.assertEqual(counts["time_limit", ex03.OVER], 2)
        self.assertEqual(counts["time_limit", ex03.AT_OR_BELOW], 1)
        self.assertEqual(counts["no_origin_connection", ex03.UNKNOWN], 1)
        self.assertEqual(counts["no_route", ex03.UNKNOWN], 1)
        self.assertEqual(counts["walk_limit", ex03.AT_OR_BELOW], 1)
        self.assertNotEqual(result["thresholds_m"]["passenger"], result["thresholds_m"]["pedestrian"])
        self.assertEqual(result["accounting"], {
            "total_people": 8, "admitted": 1, "boundary_exit": 1,
            "expected": 6, "counted": 6, "passed": True,
        })

    def test_fixture_positions_and_last_actor_observations(self):
        self.results([
            person("ped", "route_cut", depart=0),
            person("internal", "route_cut", depart=0),
            person("lost", "walk_limit", depart=1),
            person("crew-1", mode="car", vehicle="shared", depart=1),
            person("crew-2", mode="car", vehicle="shared", depart=1),
            person("pending", mode="car", vehicle="pending", depart=1),
            person("owner", "stranded_drt", mode="drt", boarding=2),
            person("alighted", "capacity_rejected", mode="drt", boarding=2, alighted=6),
            person("before-boarding", "stranded_drt", mode="drt", boarding=2),
            person("reentry", "stranded_drt", mode="drt", boarding=2),
            person("reentry-no-source", "stranded_drt", mode="drt", boarding=2),
        ])
        write_csv(self.inputs / "place_positions.csv",
                  ("kind", "place_id", "car_pos_m", "pedestrian_pos_m"), [("origin", "origin", 7, 7)])
        write_csv(self.inputs / "origins.csv", ("origin_id", "edge_id"), [("origin", "open")])
        write_csv(self.inputs / "hazard.csv", ("edge_id", "mode", "closure_sec"), [
            ("open", "pedestrian", ""), ("closed", "pedestrian", HORIZON - 1),
            ("open", "passenger", ""), ("closed", "passenger", HORIZON),
            ("walk-only-closure", "pedestrian", HORIZON), ("walk-only-closure", "passenger", ""),
            ("reentry-source", "pedestrian", ""), ("reentry-source", "passenger", HORIZON),
        ])
        write_csv(self.run_dir / "request_results.csv", ("person_id", "vehicle_id"), [
            ("owner", "drt-1"), ("alighted", "drt-2"),
            ("before-boarding", "drt-3"), ("reentry", "drt-4"), ("reentry-no-source", "drt-5"),
        ])
        write_csv(self.run_dir / "actor_observations.csv.gz", ACTOR_FIELDS, [
            (1, "walk", "ped", "open", "", "onroad", ""),
            (6, "walk", "ped", "walk-only-closure", "", "onroad", ""),
            (HORIZON + 1, "walk", "ped", "open", "", "onroad", ""),
            (5, "walk", "internal", "closed", "", "onroad", ""),
            (6, "walk", "internal", ":junction", "", "onroad", ""),
            (8, "car", "shared", "closed", "", "onroad", ""),
            (9, "car", "pending", "", "", "departure_pending", ""),
            (3, "drt", "drt-1", "open", "owner", "onroad", ""),
            (5, "drt", "drt-1", "closed", "owner", "parked", ""),
            (9, "drt", "drt-1", "open", "other", "onroad", ""),
            (6, "drt", "drt-2", "open", "alighted", "parked", ""),
            (8, "drt", "drt-2", "closed", "", "onroad", ""),
            (8, "drt", "drt-2", "closed", "alighted", "onroad", ""),
            (1, "drt", "drt-3", "closed", "before-boarding", "onroad", ""),
            (5, "drt", "drt-4", "", "reentry", "reentry_pending", "reentry-source"),
            (3, "drt", "drt-5", "closed", "reentry-no-source", "onroad", ""),
            (5, "drt", "drt-5", "", "reentry-no-source", "reentry_pending", ""),
        ])
        result = ex03.summarize(self.run_dir, self.inputs)
        counts = self.table(result)
        self.assertEqual(counts["route_cut", ex03.OVER], 1)
        self.assertEqual(counts["route_cut", ex03.UNKNOWN], 1)
        self.assertEqual(counts["walk_limit", ex03.UNKNOWN], 1)
        self.assertEqual(counts["time_limit", ex03.OVER], 2)
        self.assertEqual(counts["time_limit", ex03.AT_OR_BELOW], 1)
        self.assertEqual(counts["stranded_drt", ex03.OVER], 2)
        self.assertEqual(counts["stranded_drt", ex03.UNKNOWN], 2)
        self.assertEqual(counts["capacity_rejected", ex03.AT_OR_BELOW], 1)
        self.assertTrue(result["accounting"]["passed"])

    def test_empty_input_and_report_files(self):
        self.results([])
        self.write_manifest(summary=None)
        self.assertEqual(self.run_cli("--inputs", str(self.inputs), "--parameters", str(PARAMETERS)), 0)
        result = self.read_report()
        self.assertEqual(result["accounting"]["expected"], 0)
        self.assertEqual(result["accounting"]["counted"], 0)
        self.assertTrue(result["accounting"]["passed"])
        self.assertEqual(result["manifest_states_check"]["status"], "照合なし")
        self.assertEqual(result["run_status"], "status なし")
        self.assertEqual(len(self.table(result)), len(ex03.FINAL_STATES) * 3)
        with (self.out_dir / "ex03_final_state.csv").open(encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(rows, [
            {**row, "count": str(row["count"])} for row in result["rows"]
        ])

    def test_parameters_override_invalid_manifest_path_and_match_hash(self):
        self.results([])
        self.write_manifest(
            parameter_path="missing-parameters.json",
            parameter_sha256=hashlib.sha256(PARAMETERS.read_bytes()).hexdigest(),
        )
        self.assertEqual(self.run_cli("--parameters", str(PARAMETERS)), 0)

    def test_parameter_hash_mismatch(self):
        self.results([])
        self.write_manifest(parameter_path=PARAMETERS.as_posix(), parameter_sha256="0" * 64)
        with self.assertRaisesRegex(ValueError, "parameter_sha256"):
            ex03.summarize(self.run_dir, parameters=PARAMETERS)

    def test_root_resolves_relative_manifest_parameter_path(self):
        self.results([])
        self.write_manifest(parameter_path=PARAMETERS.name)
        self.assertEqual(self.run_cli("--root", str(PARAMETERS.parent)), 0)

    def test_run_status_and_exit_code(self):
        self.results([person("in", "admitted")])
        for run_status, exit_code in (("COMPLETED", 0), ("FAILED", 1), ("RUNNING", 1)):
            with self.subTest(run_status=run_status):
                self.write_manifest(parameter_path=PARAMETERS.as_posix(), status=run_status)
                self.assertEqual(self.run_cli(), exit_code)
                result = self.read_report()
                self.assertEqual(result["run_status"], run_status)
                self.assertEqual(result["accounting"]["admitted"], 1)
                if run_status == "COMPLETED":
                    self.assertNotIn("warning", result)
                else:
                    self.assertEqual(result["warning"], "完了していない run の集計")

    def test_manifest_states_check_with_same_total(self):
        self.results([person("in", "admitted"), person("out", "boundary_exit")])
        for states, status, exit_code in (
            ({"admitted": 1, "boundary_exit": 1}, "一致", 0),
            ({"admitted": 2}, "不一致", 1),
        ):
            with self.subTest(states=states):
                self.write_manifest(parameter_path=PARAMETERS.as_posix(), summary={"states": states})
                self.assertEqual(self.run_cli(), exit_code)
                result = self.read_report()
                self.assertTrue(result["accounting"]["passed"])
                self.assertEqual(result["manifest_states_check"], {
                    "status": status,
                    "manifest_states": states,
                    "csv_states": {"admitted": 1, "boundary_exit": 1},
                })


if __name__ == "__main__":
    unittest.main()
