"""Tests for the EX-02 generator and independent verifier."""

import csv
import hashlib
import json
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

import h5py
import numpy as np

from scripts import jdrt_ext_depth_series
from scripts.jdrt_ext_depth_series import (
    CSV_NAME,
    MANIFEST_NAME,
    TIME_STAMP,
    WATER_SURFACE,
    _temporary_directory,
    build_depth_series,
    verify_depth_series,
)


ROOT = Path(__file__).resolve().parents[1]
REGISTERED = ROOT / "output/sumo/regions/08211/experiments/jdrt_realtime_choice_corrected_v1/inputs/registered01"
HYDRAULIC = (ROOT.parent / "02_情報調査/氾濫・浸水/jdrt_realtime_20261015/derived/usace_original"
             / "LifeSim_Validation_Joso/Hydraulic_Data/Calibrated/Calibrated.hdf")
SOURCES = {
    "spec/inputs/road_samples.npz": REGISTERED / "road_samples.npz",
    "spec/inputs/hazard.csv": REGISTERED / "hazard.csv",
    "spec/hydraulic/Calibrated.hdf": HYDRAULIC,
    "spec/jdrt_realtime_choice_corrected_v1.json": ROOT / "config/jdrt_realtime_choice_corrected_v1.json",
}
HAZARD_HEADER = (
    "edge_id,mode,closure_sec,lower_sec,upper_sec,initial_depth_m,"
    "max_depth_m,sample_count,threshold_m\n"
)


class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(_temporary_directory(None))
        self.directory = self.root / "out"
        self.directory.mkdir()
        source = Path(jdrt_ext_depth_series.__file__)
        copied_source = shutil.copyfile(source, self.directory / source.name)
        self.enterContext(patch.object(jdrt_ext_depth_series, "__file__", str(copied_source)))


@unittest.skipUnless(all(p.is_file() for p in SOURCES.values()), "登録済み入力または水理結果がこの環境にありません")
class RealDataTest(WorkspaceTest):
    def test_build_and_verify_registered_data(self):
        args = (
            self.root,
            "spec/inputs",
            "spec/hydraulic/Calibrated.hdf",
            "spec/jdrt_realtime_choice_corrected_v1.json",
            self.directory / "dataset",
        )
        for relative, source in SOURCES.items():
            target = self.root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        manifest = build_depth_series(*args)
        stats = verify_depth_series(*args)
        self.assertEqual(manifest["time_columns"], [f"t{i}" for i in range(0, 21601, 300)])
        self.assertEqual(stats["row_count"], 35366)
        self.assertEqual(stats["closure_matches"], 35366)
        self.assertEqual(stats["closed_count"], 13665)
        self.assertEqual(stats["depth_values_matched"], 35366 * 73)
        print(f"Registered data: {json.dumps(stats)}", flush=True)


class SyntheticDataTest(WorkspaceTest):
    def setUp(self):
        super().setUp()
        self.inputs = self.directory
        self.hazard = self.inputs / "hazard.csv"
        self.hdf = self.directory / "test.hdf"
        self.config = self.directory / "config.json"
        self.output = self.directory / "dataset"
        self.args = self.root, self.inputs, self.hdf, self.config, self.output

        np.savez(
            self.inputs / "road_samples.npz",
            xy=np.zeros((7, 2)),
            edge_id=["wet", "wet", "wet", "dry", "excluded", "excluded", "unregistered"],
            mode=[
                "passenger", "pedestrian", "pedestrian", "pedestrian",
                "passenger", "pedestrian", "pedestrian",
            ],
            cell_id=[0, 0, 1, 1, -1, 0, 0],
            elevation_m=[1.0, 1.0, 1.0, 2.0, np.nan, 1.0, 1.0],
            valid=[True, True, True, True, False, True, True],
            native_sec=[0, 300, 600, 900],
        )
        self.hazard.write_text(
            HAZARD_HEADER
            + "wet,pedestrian,300,0,300,0,0.5,2,0.25\n"
            + "dry,pedestrian,,,,0,0,1,0.25\n"
            + "wet,passenger,900,600,900,0,0.5,1,0.5\n",
            encoding="utf-8",
        )
        with h5py.File(self.hdf, "w") as source:
            source[TIME_STAMP] = np.array([
                b"10Sep2015 12:45:00", b"10Sep2015 12:50:00", b"10Sep2015 12:55:00",
                b"10Sep2015 13:00:00", b"10Sep2015 13:05:00", b"10Sep2015 13:10:00",
            ])
            source[WATER_SURFACE] = [
                [3.0, 3.0], [0.75, 0.5], [1.0, 1.25],
                [1.125, 1.0], [1.5, 1.25], [3.0, 3.0],
            ]
        self.config.write_text(
            json.dumps({
                "simulation": {"start_jst": "2015-09-10T12:50:00+09:00", "duration_sec": 900},
                "hazard": {"pedestrian_depth_m": 0.25, "vehicle_depth_m": 0.5},
            }),
            encoding="utf-8",
        )
        self.csv_path = self.output / CSV_NAME
        self.manifest_path = self.output / MANIFEST_NAME

    def read_rows(self):
        with self.csv_path.open(encoding="utf-8", newline="") as stream:
            return list(csv.reader(stream))

    def write_rows(self, rows):
        with self.csv_path.open("w", encoding="utf-8", newline="") as stream:
            csv.writer(stream).writerows(rows)

    def update_sha(self, path):
        manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if path == self.csv_path:
            manifest["artifacts"][CSV_NAME] = digest
        else:
            manifest["source_sha256"][path.relative_to(self.root).as_posix()] = digest
        self.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    def test_aggregation_order_and_inclusive_closure(self):
        build_depth_series(*self.args)
        self.assertEqual(self.read_rows(), [
            ["edge_id", "mode", "t0", "t300", "t600", "t900"],
            ["wet", "pedestrian", "0.0", "0.25", "0.125", "0.5"],
            ["dry", "pedestrian", "0.0", "0.0", "0.0", "0.0"],
            ["wet", "passenger", "0.0", "0.0", "0.125", "0.5"],
        ])
        stats = verify_depth_series(*self.args)
        self.assertEqual(stats["closure_matches"], 3)
        self.assertEqual(stats["closed_count"], 2)

    def test_removed_row(self):
        build_depth_series(*self.args)
        self.write_rows(self.read_rows()[:-1])
        with self.assertRaisesRegex(ValueError, "missing depth CSV row"):
            verify_depth_series(*self.args)

    def test_extra_row(self):
        build_depth_series(*self.args)
        rows = self.read_rows()
        self.write_rows([*rows, rows[-1]])
        self.update_sha(self.csv_path)
        with self.assertRaisesRegex(ValueError, "extra depth CSV row"):
            verify_depth_series(*self.args)

    def test_changed_column_name(self):
        build_depth_series(*self.args)
        rows = self.read_rows()
        rows[0][4] = "t601"
        self.write_rows(rows)
        self.update_sha(self.csv_path)
        with self.assertRaisesRegex(ValueError, "depth CSV header"):
            verify_depth_series(*self.args)

    def test_changed_depths(self):
        build_depth_series(*self.args)
        for column, value, error in (
            (2, "0.01", "Initial depth"),
            (3, "0.24", "Closure time"),
            (4, "0.0625", "Recomputed depth.*t600"),
            (5, "0.6", "Maximum depth"),
        ):
            with self.subTest(column=column):
                rows = self.read_rows()
                original = rows[1][column]
                rows[1][column] = value
                self.write_rows(rows)
                with self.assertRaisesRegex(ValueError, error):
                    verify_depth_series(*self.args)
                rows[1][column] = original
                self.write_rows(rows)

    def test_changed_intermediate_depth_with_updated_sha(self):
        build_depth_series(*self.args)
        rows = self.read_rows()
        rows[1][4] = "0.0625"
        self.write_rows(rows)
        self.update_sha(self.csv_path)
        with self.assertRaisesRegex(ValueError, "Recomputed depth.*t600"):
            verify_depth_series(*self.args)

    def test_changed_source_sha(self):
        manifest = build_depth_series(*self.args)
        key = self.hdf.relative_to(self.root).as_posix()
        manifest["source_sha256"][key] = "0" * 64
        self.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "source paths or SHA-256"):
            verify_depth_series(*self.args)

    def test_absolute_source_path(self):
        manifest = build_depth_series(*self.args)
        key = self.hdf.relative_to(self.root).as_posix()
        manifest["source_sha256"][self.hdf.as_posix()] = manifest["source_sha256"].pop(key)
        self.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "source paths or SHA-256"):
            verify_depth_series(*self.args)

    def test_backslash_source_path(self):
        manifest = build_depth_series(*self.args)
        key = self.hdf.relative_to(self.root).as_posix()
        manifest["source_sha256"][key.replace("/", chr(92))] = manifest["source_sha256"].pop(key)
        self.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "source paths or SHA-256"):
            verify_depth_series(*self.args)

    def test_changed_manifest_status(self):
        manifest = build_depth_series(*self.args)
        for key, value in (
            ("status", "READY"), ("technical_ready", True), ("research_adoption_permitted", True)
        ):
            with self.subTest(key=key):
                self.manifest_path.write_text(json.dumps({**manifest, key: value}), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "Invalid manifest status"):
                    verify_depth_series(*self.args)

    def test_unknown_manifest_key(self):
        manifest = build_depth_series(*self.args)
        manifest["unexpected"] = False
        self.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Unknown manifest keys"):
            verify_depth_series(*self.args)

    def test_hdf_time_mismatch(self):
        build_depth_series(*self.args)
        with h5py.File(self.hdf, "r+") as source:
            source[TIME_STAMP][3] = b"10Sep2015 13:01:00"
        self.update_sha(self.hdf)
        with self.assertRaisesRegex(ValueError, "HDF times differ"):
            verify_depth_series(*self.args)
        with self.assertRaisesRegex(ValueError, "HDF times differ"):
            build_depth_series(*self.args[:-1], self.directory / "new-dataset")

    def test_sample_count_mismatch(self):
        build_depth_series(*self.args)
        hazard = self.hazard.read_text(encoding="utf-8").replace(",0.5,2,0.25", ",0.5,3,0.25")
        self.hazard.write_text(hazard, encoding="utf-8")
        self.update_sha(self.hazard)
        with self.assertRaisesRegex(ValueError, "Road sample count differs"):
            verify_depth_series(*self.args)
        with self.assertRaisesRegex(ValueError, "Road sample count differs"):
            build_depth_series(*self.args[:-1], self.directory / "new-dataset")

    def test_threshold_mismatch(self):
        build_depth_series(*self.args)
        hazard = self.hazard.read_text(encoding="utf-8")
        for original, changed, mode in ((",0.25", ",0.24", "pedestrian"), (",1,0.5", ",1,0.49", "passenger")):
            with self.subTest(mode=mode):
                self.hazard.write_text(hazard.replace(original + "\n", changed + "\n"), encoding="utf-8")
                self.update_sha(self.hazard)
                with self.assertRaisesRegex(ValueError, f"Hazard threshold differs.*{mode}"):
                    verify_depth_series(*self.args)

    def test_output_outside_out(self):
        destination = self.root / "outside" / "dataset"
        with self.assertRaisesRegex(ValueError, "within root/out"):
            build_depth_series(*self.args[:-1], destination)
        self.assertFalse(destination.parent.exists())

    def test_registered_mode_with_invalid_sample_in_other_mode_is_rejected(self):
        with self.hazard.open("a", encoding="utf-8") as stream:
            stream.write("excluded,pedestrian,900,600,900,0,0.5,1,0.25\n")
        before = set(self.directory.iterdir())
        with self.assertRaisesRegex(ValueError, "invalid road sample"):
            build_depth_series(*self.args)
        self.assertEqual(set(self.directory.iterdir()), before)

    def test_cleanup_failure_preserves_original_exception(self):
        original = ValueError("original validation failure")
        with self.assertRaises(ValueError) as failure:
            with patch("scripts.jdrt_ext_depth_series.shutil.rmtree", side_effect=OSError("cleanup failed")):
                with _temporary_directory(self.directory):
                    raise original
        self.assertIs(failure.exception, original)
        self.assertIn("cleanup failed", original.__notes__[0])

    def test_failed_verification_leaves_no_output_or_staging(self):
        contents = self.hazard.read_text(encoding="utf-8").replace(
            "wet,pedestrian,300", "wet,pedestrian,600"
        )
        self.hazard.write_text(contents, encoding="utf-8")
        before = set(self.directory.iterdir())
        with self.assertRaisesRegex(ValueError, "Closure time"):
            build_depth_series(*self.args)
        self.assertEqual(set(self.directory.iterdir()), before)


if __name__ == "__main__":
    unittest.main()
