"""Exercise T4 against T3 outputs and the registered parent input bytes."""

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch


PROJECT = Path(__file__).resolve().parents[1]
VENV_PROJECT = Path(sys.executable).resolve().parents[2]
sys.path.insert(0, str(PROJECT))
if (VENV_PROJECT / "scripts/jdrt_choice_policy.py").is_file():
    sys.path.append(str(VENV_PROJECT))

import scripts

if (Path(__file__).parent / "jdrt_ext_runtime.py").is_file():
    scripts.__path__.append(str(Path(__file__).resolve().parent))

from scripts import jdrt_corrected_dynamic_inputs as corrected_inputs
from scripts import jdrt_corrected_runtime as corrected
from scripts import jdrt_ext_inputs as inputs
from scripts import jdrt_ext_runtime as runtime
from scripts.jdrt_corrected_technical import EXTENSION
from scripts.jdrt_ext_cells import build_cells
from scripts.jdrt_ext_depth_speed import limit_depth_m
from scripts.jdrt_ext_params import derive_config


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


@contextmanager
def restore(path):
    original = path.read_bytes()
    try:
        yield
    finally:
        path.write_bytes(original)


class ExtensionBindingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = cls.enterClassContext(inputs.jdrt_ext_depth_series._temporary_directory(tempfile.gettempdir()))
        fixture = PROJECT / "spec"
        parent_config_source = fixture / Path(corrected.CONFIG).name
        parent_inputs = fixture / "registered01"
        parent_source_root = VENV_PROJECT.parent
        if not parent_config_source.is_file():
            parent_source_root = corrected.ROOT
            parent_config_source = parent_source_root / corrected.CONFIG
            cfg = read(parent_config_source)
            parent_inputs = parent_source_root / cfg["workspace"] / cfg["input_directory"]
        cls.parent_cfg = read(parent_config_source)
        cls.parent_path = cls.copy(parent_config_source, corrected.CONFIG)
        cells_name = cls.parent_cfg["cell_file"]
        cells_source = fixture / Path(cells_name).name
        if not cells_source.is_file():
            cells_source = parent_source_root / cells_name
        cls.parent_cells = read(cls.copy(cells_source, cells_name))
        parent_workspace = cls.root / cls.parent_cfg["workspace"]
        parent_directory = parent_workspace / cls.parent_cfg["input_directory"]
        shutil.copytree(parent_inputs, parent_directory)
        parent_manifest_path = parent_directory / "manifest.json"

        for name in (*corrected.IMPLEMENTATION, *EXTENSION):
            source = PROJECT / name.removeprefix("04_プログラム/")
            if not source.is_file():
                source = parent_source_root / name
            cls.copy(source, name)
        cls.ledger = cls.parent_cfg["static_registration"]["ledger"]
        ledger_source = parent_source_root / cls.ledger
        if ledger_source.is_file():
            cls.copy(ledger_source, cls.ledger)
        parent_implementation = {name: sha(cls.root / name) for name in corrected.IMPLEMENTATION}
        cls.parent = corrected.SeriesBinding(
            cls.parent_path, parent_workspace, parent_directory,
            cls.root / cls.parent_cfg["record_directory"],
            dict(cls.parent_cfg, cells=cls.parent_cells), read(parent_manifest_path),
            parent_implementation, frozenset(parent_implementation), sha(cls.parent_path), sha(parent_manifest_path),
        )

        modules = (runtime, inputs, inputs.jdrt_ext_cells, inputs.jdrt_ext_params, inputs.jdrt_ext_hazard,
                   inputs.jdrt_ext_depth_series, inputs.jdrt_ext_depth_speed, inputs.jdrt_ext_ready_dataset)
        for module in modules:
            source = Path(module.__file__)
            target = cls.copy(source, f"04_プログラム/scripts/{source.name}")
            if module is not runtime:
                cls.enterClassContext(patch.object(module, "__file__", str(target)))

        cls.configs = {}
        cls.input_dirs = {}
        for arm, overrides in (("base", {}), ("walk050", {"population.walk_mps.type4": 0.5})):
            _, cells_path = cls.arm_files(arm, overrides)
            destination = cls.input_dirs[arm]
            manifest = inputs.build_ext_inputs(arm, parent_directory, cls.configs[arm], cells_path,
                                               destination, root=cls.root)
            cls.bind_runtime_source(destination, manifest)

    @classmethod
    def copy(cls, source, relative):
        target = cls.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        return target

    @classmethod
    def arm_files(cls, arm, overrides):
        name = f"jdrt_ext_v1_{arm}"
        config = cls.parent_path.with_name(f"{name}.json")
        cells = config.with_name(f"{name}_cells.json")
        identity = {
            "series_id": f"joso_{name}", "registration_id": f"joso_{name}",
            "workspace": f"out/{name}", "input_directory": "inputs/ext01",
            "record_directory": f"06_研究結果/jdrt/joso_{name}",
            "cell_file": cells.relative_to(cls.root).as_posix(),
        }
        cfg = derive_config(cls.parent_cfg, overrides, identity, arm=arm)
        write_json(config, cfg)
        write_json(cells, build_cells(arm, cls.parent_cells))
        cls.configs[arm] = config
        cls.input_dirs[arm] = cls.root / cfg["workspace"] / cfg["input_directory"]
        return cfg, cells

    @classmethod
    def bind_runtime_source(cls, destination, manifest):
        # T3 predates T4 and records only the seven implementations it loads.
        name = "04_プログラム/scripts/jdrt_ext_runtime.py"
        manifest["source_sha256"][name] = sha(cls.root / name)
        write_json(destination / "manifest.json", manifest)

    def load(self, arm="base", **kwargs):
        return runtime.load_ext_binding(arm, root=self.root, parent_binding=self.parent, **kwargs)

    def snapshot(self):
        return {p.relative_to(self.root): (p.stat().st_mtime_ns, sha(p)) if p.is_file() else None
                for p in self.root.rglob("*")}

    def test_valid_bindings_work_with_parent_helpers_without_writes(self):
        before = self.snapshot()
        parent_shas = runtime.parent_sha_set(self.root)
        expected = {*corrected.IMPLEMENTATION, *EXTENSION, corrected.CONFIG, self.parent_cfg["cell_file"]}
        if (self.root / self.ledger).is_file():
            expected.add(self.ledger)
        self.assertEqual(set(parent_shas), expected)
        unused = Mock(side_effect=AssertionError("Parent loader must not run with an injected binding"))
        with patch.object(corrected, "load_binding", unused), patch.object(corrected, "ROOT", self.root), \
                patch.object(corrected_inputs, "ROOT", self.root), \
                patch.object(inputs, "verify_ext_inputs", side_effect=AssertionError("Offline verification rerun")):
            for arm in ("base", "walk050"):
                with self.subTest(arm=arm):
                    binding = self.load(arm, parent_loader=unused)
                    self.assertIsInstance(binding, corrected.SeriesBinding)
                    self.assertEqual(binding.parameter_path, self.configs[arm])
                    self.assertEqual(binding.inputs, self.input_dirs[arm])
                    self.assertEqual(binding.workspace, self.input_dirs[arm].parents[1])
                    self.assertEqual(binding.records, self.root / f"06_研究結果/jdrt/joso_jdrt_ext_v1_{arm}")
                    self.assertEqual(binding.parameter_sha256, sha(binding.parameter_path))
                    self.assertEqual(binding.input_manifest_sha256, sha(binding.inputs / "manifest.json"))
                    self.assertEqual(binding.input_manifest, read(binding.inputs / "manifest.json"))
                    self.assertEqual(binding.parameters["execution"]["implementation_files"], list(binding.implementation))
                    self.assertEqual(binding.implementation, {
                        **self.parent.implementation,
                        **{name: sha(self.root / name) for name in runtime.EXT_IMPLEMENTATION},
                    })
                    self.assertTrue(binding.input_manifest["source_sha256"].keys() <= binding.evidence_sources)
                    cell = binding.parameters["cells"][0]
                    self.assertEqual(corrected.select_cell(binding, cell["cell_id"]), cell)
                    self.assertEqual(corrected.output_directory(binding, "trial", "core"), binding.workspace / "runs/trial")
                    with self.assertRaisesRegex(ValueError, "execution is disabled"):
                        runtime.require_execution_authorization(binding)
        unused.assert_not_called()
        self.assertEqual(runtime.parent_sha_set(self.root), parent_shas)
        self.assertEqual(self.snapshot(), before)

    def test_parent_loader_fallbacks(self):
        loader = Mock(return_value=self.parent)
        with patch.object(corrected, "load_binding", side_effect=AssertionError("Unexpected default loader")):
            runtime.load_ext_binding("base", root=self.root, parent_loader=loader)
        loader.assert_called_once_with()
        with patch.object(corrected, "ROOT", self.root), patch.object(corrected, "load_binding", return_value=self.parent) as default:
            runtime.load_ext_binding("walk050")
        default.assert_called_once_with()

    def test_rejects_parent_configuration_parent_inputs_and_wrong_arm(self):
        with self.assertRaisesRegex(ValueError, "Unsupported extension arm"):
            self.load("unknown")
        config = self.configs["base"]
        child = read(config)
        parent_inputs = dict(child, workspace=self.parent_cfg["workspace"],
                             input_directory=self.parent_cfg["input_directory"])
        for invalid in (self.parent_cfg, parent_inputs, read(self.configs["walk050"])):
            with self.subTest(arm=invalid.get("arm"), workspace=invalid["workspace"]), restore(config):
                write_json(config, invalid)
                with self.assertRaises(ValueError):
                    self.load()
        with self.assertRaisesRegex(ValueError, "points to the parent configuration"):
            runtime.load_ext_binding("base", root=self.root, parent_binding=replace(self.parent, parameter_path=config))

    def test_rejects_manifest_changes(self):
        path = self.input_dirs["base"] / "manifest.json"
        original = read(path)
        source = "04_プログラム/scripts/jdrt_ext_runtime.py"
        zero = "0" * 64
        mutations = {
            **{(key,): "changed" for key in (*inputs.CONTRACTS, "series_id", "registration_id",
                                          "extension_family", "arm", "status", "depot_edge")},
            ("technical_ready",): 0,
            ("research_adoption_permitted",): True,
            ("source_sha256", source): zero,
            ("static_registration", "ledger"): "out/ledger.jsonl",
            ("counts", "people"): 0,
            ("depot_source_paths",): [],
            ("historical_config", "sha256"): zero,
            ("registered_cells",): 70,
            ("artifacts", "cells.json"): zero,
            ("copied_from_parent",): [],
            ("parent_binding", "config", "sha256"): zero,
            ("parent_binding", "input_manifest", "sha256"): zero,
            ("parent_binding", "input_manifest", "path"): "out/other.json",
        }
        with restore(path):
            for keys, value in mutations.items():
                with self.subTest(keys=keys):
                    manifest = deepcopy(original)
                    section = manifest
                    for key in keys[:-1]:
                        section = section[key]
                    section[keys[-1]] = value
                    write_json(path, manifest)
                    with self.assertRaises(ValueError):
                        self.load()
            del original["source_sha256"][source]
            write_json(path, original)
            with self.assertRaisesRegex(ValueError, "source SHA-256"):
                self.load()

    def test_rejects_stale_injected_parent_sha(self):
        for field in ("parameter_sha256", "input_manifest_sha256"):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "parent_binding"):
                runtime.load_ext_binding("base", root=self.root, parent_binding=replace(self.parent, **{field: "0" * 64}))

    def test_rejects_missing_and_extra_input_files(self):
        directory = self.input_dirs["base"]
        extra = directory / "extra"
        extra.touch()
        try:
            with self.assertRaisesRegex(ValueError, "artifact set"):
                self.load()
        finally:
            extra.unlink()
        artifact = directory / "keep_edges.txt"
        with restore(artifact):
            artifact.unlink()
            with self.assertRaisesRegex(ValueError, "artifact set"):
                self.load()
        manifest = directory / "manifest.json"
        with restore(manifest):
            manifest.unlink()
            with self.assertRaisesRegex(ValueError, "manifest is missing"):
                self.load()

    def test_rejects_artifacts_with_rewritten_hashes(self):
        directory = self.input_dirs["base"]
        manifest_path = directory / "manifest.json"
        for name, message in (("destinations_facility_first.csv", "Copied parent SHA"), ("cells.json", "cells differ")):
            with self.subTest(artifact=name), restore(manifest_path), restore(directory / name):
                artifact = directory / name
                if name == "cells.json":
                    write_json(artifact, self.parent_cells)
                else:
                    with artifact.open("ab") as stream:
                        stream.write(b"tampered")
                manifest = read(manifest_path)
                manifest["artifacts"][name] = sha(artifact)
                if name in manifest["changed_artifacts"]:
                    manifest["changed_artifacts"][name] = sha(artifact)
                write_json(manifest_path, manifest)
                with self.assertRaisesRegex(ValueError, message):
                    self.load()

    def test_rejects_replaced_depth_hazard(self):
        cfg, cells_path = self.arm_files("depth", {
            "hazard.pedestrian_depth_m": limit_depth_m(),
            "population.walk_depth_speed": {"model": "asai_2009_still_water",
                                            "edge_depth_series": inputs.DEPTH_CSV,
                                            "person_types": ["type3", "type4"]},
        })
        directory = self.input_dirs["depth"]
        shutil.copytree(self.input_dirs["base"], directory)
        manifest = read(directory / "manifest.json")
        # Assemble the T3 depth receipt shape without running the HDF derivation.
        manifest.update({key: cfg[key] for key in ("series_id", "registration_id", "arm")})
        base_cfg = self.configs["base"]
        paths = manifest["source_sha256"]
        for old, new in ((base_cfg, self.configs["depth"]),
                         (base_cfg.with_name(f"{base_cfg.stem}_cells.json"), cells_path)):
            del paths[old.relative_to(self.root).as_posix()]
            paths[new.relative_to(self.root).as_posix()] = sha(new)
        shutil.copyfile(cells_path, directory / "cells.json")
        (directory / inputs.DEPTH_CSV).write_bytes(b"edge_id,depth_m\n")
        write_json(directory / inputs.DEPTH_MANIFEST, {})
        hazard = directory / "hazard.csv"
        with hazard.open("ab") as stream:
            stream.write(b"depth fixture\n")
        for name in ("cells.json", "hazard.csv", inputs.DEPTH_CSV, inputs.DEPTH_MANIFEST):
            manifest["artifacts"][name] = manifest["changed_artifacts"][name] = sha(directory / name)
        manifest["copied_from_parent"].remove("hazard.csv")
        manifest["physical_artifacts_sha256"]["hazard.csv"] = sha(hazard)
        manifest["derivation_receipts"] = {
            "depth": {"path": "out/depth-dataset/manifest.json", "sha256": sha(directory / inputs.DEPTH_MANIFEST)},
        }
        write_json(directory / "manifest.json", manifest)
        self.assertEqual(self.load("depth").inputs, directory)
        shutil.copyfile(self.parent.inputs / "hazard.csv", hazard)
        with self.assertRaisesRegex(ValueError, "Child artifact SHA differs: hazard.csv"):
            self.load("depth")


if __name__ == "__main__":
    unittest.main()
