"""Exercise T3 using the registered parent artifacts and original HDF."""

import csv
import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import jdrt_ext_inputs as inputs
from scripts.jdrt_ext_cells import build_cells
from scripts.jdrt_ext_depth_series import _temporary_directory, build_depth_series
from scripts.jdrt_ext_depth_speed import limit_depth_m
from scripts.jdrt_ext_hazard import derive_hazard, verify_hazard
from scripts.jdrt_ext_params import derive_config
from scripts.jdrt_ext_ready_dataset import derive_dataset


PROJECT = Path(__file__).resolve().parents[1]
RESEARCH = PROJECT.parent
PARENT_INPUTS = PROJECT / "output/sumo/regions/08211/experiments/jdrt_realtime_choice_corrected_v1/inputs/registered01"
PARENT_CONFIG = PROJECT / "config/jdrt_realtime_choice_corrected_v1.json"
PARENT_CELLS = PROJECT / "config/jdrt_realtime_choice_corrected_v1_cells.json"
if (PROJECT / "spec/registered01/manifest.json").is_file():
    PARENT_INPUTS = PROJECT / "spec/registered01"
    PARENT_CONFIG = PROJECT / "spec" / PARENT_CONFIG.name
    PARENT_CELLS = PROJECT / "spec" / PARENT_CELLS.name
    RESEARCH = Path(sys.executable).resolve().parents[3]
HDF = (RESEARCH / "02_情報調査/氾濫・浸水/jdrt_realtime_20261015/derived/usace_original/"
       "LifeSim_Validation_Joso/Hydraulic_Data/Calibrated/Calibrated.hdf")
SOURCES = (PARENT_INPUTS / "manifest.json", PARENT_CONFIG, PARENT_CELLS)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


@unittest.skipUnless(all(p.is_file() for p in SOURCES), "登録済み入力がこの環境にありません")
class InputsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = cls.enterClassContext(_temporary_directory(tempfile.gettempdir()))
        cls.work = cls.root / "out"
        cls.work.mkdir()
        spec = cls.root / "spec"
        shutil.copytree(PARENT_INPUTS, spec / "registered01")
        shutil.copyfile(PARENT_CONFIG, spec / PARENT_CONFIG.name)
        shutil.copyfile(PARENT_CELLS, spec / PARENT_CELLS.name)
        # Run the loaded implementations against byte-identical copies of their
        # source files so receipt paths refer to the temporary project.
        source = Path(inputs.__file__).with_name("jdrt_ext_runtime.py")
        (cls.root / "scripts").mkdir()
        shutil.copyfile(source, cls.root / "scripts" / source.name)
        for module in (inputs, inputs.jdrt_ext_hazard, inputs.jdrt_ext_cells,
                       inputs.jdrt_ext_depth_series, inputs.jdrt_ext_depth_speed,
                       inputs.jdrt_ext_params, inputs.jdrt_ext_ready_dataset):
            source = Path(module.__file__).resolve()
            target = cls.root / source.relative_to(PROJECT)
            target.parent.mkdir(exist_ok=True)
            shutil.copyfile(source, target)
            cls.enterClassContext(patch.object(module, "__file__", str(target)))
        # Generation and verification hash exactly EXT_IMPLEMENTATION, resolved under the project root.
        for name in inputs.EXT_IMPLEMENTATION:
            target = cls.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(PROJECT.parent / name, target)
        cls.parent = cls.root / "spec/registered01"
        cls.parent_cfg_path = cls.root / "spec/jdrt_realtime_choice_corrected_v1.json"
        cls.parent_cfg = json.loads(cls.parent_cfg_path.read_bytes())
        cls.parent_cells = json.loads((cls.parent / "cells.json").read_bytes())
        cls.parent_manifest = json.loads((cls.parent / "manifest.json").read_bytes())

    def arm_files(self, arm, overrides=None):
        directory = self.work / arm
        directory.mkdir(exist_ok=True)
        config = directory / "config.json"
        cells = directory / "cells.json"
        identity = {
            "series_id": f"joso_jdrt_ext_v1_{arm}",
            "registration_id": f"joso_jdrt_ext_v1_{arm}",
            "workspace": directory.relative_to(self.root).as_posix(),
            "record_directory": f"records/joso_jdrt_ext_v1_{arm}",
            "input_directory": "inputs/ext01",
            "cell_file": cells.relative_to(self.root).as_posix(),
            "pap": "docs/child-pap.md",
            "registry_document": "docs/child-registry.md",
        }
        write_json(cells, build_cells(arm, self.parent_cells))
        write_json(config, derive_config(self.parent_cfg, overrides or {}, identity, arm=arm))
        return config, cells

    def assert_rebuild(self, args, output, **kwargs):
        kwargs["allow_test_spec"] = True
        first = inputs.build_ext_inputs(*args, output, root=self.root, **kwargs)
        self.assertEqual(inputs.verify_ext_inputs(*args, output, root=self.root, **kwargs), first)
        second = output.with_name(output.name + "-again")
        self.assertEqual(inputs.build_ext_inputs(*args, second, root=self.root, **kwargs), first)
        self.assertEqual({p.name for p in output.iterdir()}, {p.name for p in second.iterdir()})
        for name in (*first["artifacts"], "manifest.json"):
            self.assertEqual((output / name).read_bytes(), (second / name).read_bytes(), name)
        self.assertEqual(first["registered_cells"], 15)
        self.assertIs(first["technical_ready"], False)
        self.assertIs(first["research_adoption_permitted"], False)
        self.assertEqual(first["parent_binding"]["input_manifest"]["sha256"], sha(self.parent / "manifest.json"))
        for name in first["copied_from_parent"]:
            self.assertEqual(sha(output / name), self.parent_manifest["artifacts"][name])
        for policy in ("fixed_reference", "facility_first"):
            name = f"destinations_{policy}.csv"
            self.assertIn(name, first["copied_from_parent"])
            self.assertEqual((output / name).read_bytes(), (self.parent / name).read_bytes())
        return first

    def test_base_and_walk_rebuild(self):
        arms = (("base", {}), ("walk050", {"population.walk_mps.type4": 0.5}),
                ("walk100", {"population.walk_mps.type4": 1.0}))
        for arm, overrides in arms:
            with self.subTest(arm=arm):
                cfg, cells = self.arm_files(arm, overrides)
                manifest = self.assert_rebuild((arm, self.parent, cfg, cells), cfg.parent / "input")
                self.assertEqual(set(manifest["changed_artifacts"]), {"cells.json"})
                self.assertEqual(len(manifest["copied_from_parent"]), 23)
                self.assertEqual(manifest["derivation_receipts"], {})

    @unittest.skipUnless(HDF.is_file(), "水理結果がこの環境にありません")
    def test_depth_rebuild_from_original_hdf(self):
        dataset = self.work / "registered-depth"
        hdf = self.work / "Calibrated.hdf"
        shutil.copyfile(HDF, hdf)
        build_depth_series(self.root, self.parent, hdf, self.parent_cfg_path, dataset)
        threshold = limit_depth_m()
        cfg, cells = self.arm_files("depth", {
            "hazard.pedestrian_depth_m": threshold,
            "population.walk_depth_speed": {
                "model": "asai_2009_still_water",
                "edge_depth_series": inputs.DEPTH_CSV,
                "person_types": ["type3", "type4"],
            },
        })
        output = cfg.parent / "input"
        manifest = self.assert_rebuild(
            ("depth", self.parent, cfg, cells), output, depth_series=dataset,
        )
        parent_hazard = self.parent / "hazard.csv"
        original = parent_hazard.read_bytes()
        series = dataset / inputs.DEPTH_CSV
        self.assertEqual(derive_hazard(parent_hazard, series, 0.1), original)
        child_hazard = output / "hazard.csv"
        verify_hazard(parent_hazard, series, threshold, child_hazard)
        child = child_hazard.read_bytes()
        self.assertNotEqual(child, original)
        self.assertEqual([line for line in child.splitlines(keepends=True) if b",passenger," in line],
                         [line for line in original.splitlines(keepends=True) if b",passenger," in line])
        self.assertEqual(manifest["physical_artifacts_sha256"]["hazard.csv"], sha(child_hazard))
        self.assertEqual((output / inputs.DEPTH_MANIFEST).read_bytes(), (dataset / "manifest.json").read_bytes())
        self.assertEqual(manifest["derivation_receipts"]["depth"]["sha256"], sha(dataset / "manifest.json"))

    def test_ready_rebuild_from_synthetic_static_parent(self):
        static = self.work / "synthetic-static"
        static.mkdir()
        names = {f"common_realization_seed{seed}.csv": seed for seed in self.parent_cfg["seeds"]}
        for name in names:
            shutil.copyfile(self.parent / name, static / name)
        write_json(static / "manifest.json", {"artifacts": {name: sha(static / name) for name in names}})
        for arm, high in (("ready0600", 600), ("ready18000", 18000)):
            with self.subTest(arm=arm):
                dataset = self.work / f"static-{arm}"
                # Use inherited Windows ACLs for the existing generator's staging area.
                with patch.object(inputs.jdrt_ext_ready_dataset, "tempfile",
                                  SimpleNamespace(TemporaryDirectory=lambda *, dir: _temporary_directory(dir))):
                    derive_dataset(static, (0, high), dataset, root=self.root, config=self.parent_cfg_path)
                receipt = dataset / "manifest.json"
                ref = {"path": receipt.relative_to(self.root).as_posix(), "sha256": sha(receipt)}
                cfg, cells = self.arm_files(arm, {
                    "population.ready_interval_sec": [0, high],
                    "static_registration": {"dataset_id": arm, "ledger": "records/synthetic.jsonl",
                                            "manifest": ref},
                })
                output = cfg.parent / "input"
                manifest = self.assert_rebuild(
                    (arm, self.parent, cfg, cells), output, parent_static=dataset,
                )
                self.assertEqual(manifest["derivation_receipts"], {"ready": ref})
                self.assertEqual(set(manifest["changed_artifacts"]), set(names) | {"cells.json"})
                for name, seed in names.items():
                    self.assertEqual((output / name).read_bytes(), (dataset / name).read_bytes())
                    self.assertNotEqual(sha(output / name), self.parent_manifest["artifacts"][name])
                    with (output / name).open(encoding="utf-8", newline="") as stream:
                        for row in csv.DictReader(stream):
                            identity = row["vehicle_id"] or row["person_id"]
                            number = int(hashlib.sha256(f"{seed}|ready|{identity}".encode()).hexdigest(), 16)
                            self.assertEqual(int(row["ready_sec"]), number % (high + 1))

    def test_rejects_manifest_and_artifact_changes(self):
        cfg, cells = self.arm_files("base")
        output = cfg.parent / "tamper"
        args = ("base", self.parent, cfg, cells, output)
        inputs.build_ext_inputs(*args, root=self.root, allow_test_spec=True)
        path = output / "manifest.json"
        original = path.read_bytes()
        for mutation in ("sha", "key", "absolute", "backslash", "flag", "receipt"):
            with self.subTest(mutation=mutation):
                manifest = json.loads(original)
                if mutation == "sha":
                    manifest["artifacts"]["cells.json"] = "0" * 64
                elif mutation == "key":
                    del manifest["depot_edge"]
                elif mutation == "absolute":
                    manifest["parent_binding"]["config"]["path"] = "/spec/parent.json"
                elif mutation == "backslash":
                    name = cfg.relative_to(self.root).as_posix()
                    manifest["source_sha256"][name.replace("/", "\\")] = manifest["source_sha256"].pop(name)
                elif mutation == "flag":
                    manifest["technical_ready"] = 0
                else:
                    manifest["derivation_receipts"]["unexpected"] = {"path": "out/unbound"}
                write_json(path, manifest)
                with self.assertRaisesRegex(ValueError, "Child manifest differs"):
                    inputs.verify_ext_inputs(*args, root=self.root, allow_test_spec=True)
        path.write_bytes(original)
        name = "destinations_facility_first.csv"
        artifact = output / name
        artifact.write_bytes(artifact.read_bytes() + b"tampered")
        with self.assertRaisesRegex(ValueError, "Child artifact SHA-256 differs"):
            inputs.verify_ext_inputs(*args, root=self.root, allow_test_spec=True)
        manifest = json.loads(original)
        manifest["artifacts"][name] = sha(artifact)
        write_json(path, manifest)
        with self.assertRaisesRegex(ValueError, "Child manifest differs"):
            inputs.verify_ext_inputs(*args, root=self.root, allow_test_spec=True)

    def test_rejects_tampered_parent_and_wrong_arm_cells(self):
        cfg, cells = self.arm_files("base")
        # The staging copy is writable while the original remains read-only.
        parent = self.work / "tampered-parent"
        shutil.copytree(self.parent, parent)
        with (parent / "hazard.csv").open("ab") as stream:
            stream.write(b"tampered")
        with self.assertRaisesRegex(ValueError, "Parent artifact SHA-256 differs"):
            inputs.build_ext_inputs("base", parent, cfg, cells, self.work / "bad-parent",
                                    root=self.root, allow_test_spec=True)
        shutil.copyfile(self.parent / "hazard.csv", parent / "hazard.csv")
        manifest_path = parent / "manifest.json"
        manifest = json.loads(manifest_path.read_bytes())
        manifest["physical_artifacts_sha256"]["hazard.csv"] = "0" * 64
        write_json(manifest_path, manifest)
        with self.assertRaisesRegex(ValueError, "Parent fixed artifact SHA-256 differs"):
            inputs.build_ext_inputs("base", parent, cfg, cells, self.work / "bad-fixed",
                                    root=self.root, allow_test_spec=True)
        write_json(cells, build_cells("walk050", self.parent_cells))
        with self.assertRaisesRegex(ValueError, "Expected ext_base"):
            inputs.build_ext_inputs("base", self.parent, cfg, cells, self.work / "bad-cells",
                                    root=self.root, allow_test_spec=True)

    def test_no_overwrite_and_cleanup_on_failure(self):
        cfg, cells = self.arm_files("base")
        output = cfg.parent / "existing"
        output.mkdir()
        marker = output / "marker"
        marker.write_bytes(b"intact")
        with self.assertRaises(FileExistsError):
            inputs.build_ext_inputs("base", self.parent, cfg, cells, output,
                                    root=self.root, allow_test_spec=True)
        self.assertEqual(marker.read_bytes(), b"intact")
        output = cfg.parent / "failed"
        before = set(output.parent.iterdir())
        with patch.object(inputs, "_verify_output", side_effect=ValueError("forced staging failure")):
            with self.assertRaisesRegex(ValueError, "forced staging failure"):
                inputs.build_ext_inputs("base", self.parent, cfg, cells, output,
                                        root=self.root, allow_test_spec=True)
        self.assertEqual(set(output.parent.iterdir()), before)
        for action in (inputs.build_ext_inputs, inputs.verify_ext_inputs):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "under ROOT/out"):
                action("base", self.parent, cfg, cells, self.root / "outside",
                       root=self.root, allow_test_spec=True)

    def test_spec_config_requires_explicit_opt_in(self):
        cfg, cells = self.arm_files("base")
        output = cfg.parent / "opt-in"
        args = ("base", self.parent, cfg, cells, output)
        manifest = inputs.build_ext_inputs(*args, root=self.root, allow_test_spec=True)
        self.assertEqual(inputs.verify_ext_inputs(*args, root=self.root, allow_test_spec=True), manifest)
        for action, destination in ((inputs.build_ext_inputs, cfg.parent / "default"),
                                    (inputs.verify_ext_inputs, output)):
            with self.subTest(action=action):
                with self.assertRaises(FileNotFoundError) as error:
                    action("base", self.parent, cfg, cells, destination, root=self.root)
                self.assertEqual(Path(error.exception.filename), self.root / inputs.PARENT_CONFIG)


if __name__ == "__main__":
    unittest.main()
