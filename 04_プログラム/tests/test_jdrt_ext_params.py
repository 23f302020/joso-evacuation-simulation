import ast
import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
IMPLEMENTATION = ROOT / "scripts" / "jdrt_ext_params.py"
from scripts import jdrt_ext_params
from scripts.jdrt_ext_depth_speed import limit_depth_m
from scripts.jdrt_ext_params import (
    ALLOWED_OVERRIDES, ARM_LEVELS, ARM_OVERRIDES, changed_paths, derive_config, verify_derived,
    verify_sibling_isolation, write_derived,
)


OUT = Path(tempfile.gettempdir())
PARENT = ROOT / "config" / "jdrt_realtime_choice_corrected_v1.json"
PROJECT_SCRIPTS = ROOT / "scripts"
WALK = "population.walk_mps.type4"
CLI_IDENTITY = {
    "series_id": "test-series",
    "registration_id": "test_registration",
    "record_directory": "records/test",
    "workspace": "work/test",
    "input_directory": "inputs/test",
    "cell_file": "config/test.json",
}


class ParentConfigTestCase(unittest.TestCase):
    def setUp(self):
        self.raw = PARENT.read_bytes()
        self.parent = json.loads(self.raw)

    def temporary_json(self):
        path = OUT / f"test_ext_params_{uuid4().hex}.json"
        self.addCleanup(path.unlink, missing_ok=True)
        return path

    def tearDown(self):
        self.assertEqual(PARENT.read_bytes(), self.raw)


class DeriveConfigTests(ParentConfigTestCase):
    def setUp(self):
        super().setUp()
        self.output = self.temporary_json()

    def test_identity_only_is_byte_preserving(self):
        label = "作業/試験系列"
        paths, digest = write_derived(PARENT, {}, {"workspace": label}, self.output)
        old_line = f'  "workspace": "{self.parent["workspace"]}",'.encode()
        new_line = f'  "workspace": "{label}",'.encode()
        expected = self.raw.replace(old_line, new_line, 1)
        self.assertEqual(self.output.read_bytes(), expected)
        self.assertEqual(paths, ["workspace"])
        self.assertEqual(digest, hashlib.sha256(expected).hexdigest())

    def test_true_flags_reset_with_bom_and_crlf(self):
        raw = self.raw.replace(b"\n", b"\r\n")
        raw = b"\xef\xbb\xbf" + raw
        expected = raw
        flags = ("technical_ready", "simulation_authorized")
        for key in flags:
            raw = raw.replace(f'"{key}": false'.encode(), f'"{key}": true'.encode())
        parent_path = self.temporary_json()
        parent_path.write_bytes(raw)
        paths, _ = write_derived(parent_path, {}, {}, self.output)
        self.assertEqual(paths, list(flags))
        self.assertEqual(self.output.read_bytes(), expected)
        self.assertEqual(parent_path.read_bytes(), raw)

    def test_only_type4_and_identity_change(self):
        identity = {"series_id": "test-series"}
        child = derive_config(self.parent, {WALK: 0.73}, identity)
        self.assertEqual(changed_paths(self.parent, child), [WALK, "series_id"])
        self.assertEqual(child["population"]["walk_mps"]["type4"], 0.73)
        self.assertEqual(child["population"]["walk_mps"]["type3"],
                         self.parent["population"]["walk_mps"]["type3"])
        self.assertEqual(self.parent, json.loads(self.raw))
        verify_derived(self.parent, child)

    def test_nested_identity_changes_only_touch_changed_value(self):
        registration = deepcopy(self.parent["static_registration"])
        old_id = registration["dataset_id"]
        registration["dataset_id"] = '試験"系列'
        paths, _ = write_derived(
            PARENT, {}, {"static_registration": registration}, self.output
        )
        expected = self.raw.replace(
            json.dumps(old_id).encode(),
            json.dumps(registration["dataset_id"], ensure_ascii=False).encode(),
            1,
        )
        self.assertEqual(paths, ["static_registration.dataset_id"])
        self.assertEqual(self.output.read_bytes(), expected)

    def test_invalid_overrides_and_identity(self):
        for value in (0, -1, float("nan"), float("inf"), -float("inf"), 3.01, True, "1"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                derive_config(self.parent, {WALK: value}, {})
        with self.assertRaises(ValueError):
            derive_config(self.parent, {"population.walk_mps.type3": 0.73}, {})
        for key in ("technical_ready", "seeds", "protocol"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "not allowed"):
                derive_config(self.parent, {}, {key: "x"})

    def test_override_accepts_upper_bound(self):
        child = derive_config(self.parent, {WALK: 3.0}, {})
        verify_derived(self.parent, child)
        self.assertEqual(child["population"]["walk_mps"]["type4"], 3.0)

    def test_verifier_requires_both_flags_to_be_false(self):
        for key in ("technical_ready", "simulation_authorized"):
            parent = deepcopy(self.parent)
            parent[key] = True
            child = derive_config(parent, {}, {})
            verify_derived(parent, child)
            for value in (True, 0, None):
                with self.subTest(key=key, value=value), self.assertRaisesRegex(ValueError, key):
                    verify_derived(parent, {**child, key: value})
            del child[key]
            with self.assertRaisesRegex(ValueError, key):
                verify_derived(parent, child)

    def test_verifier_rejects_invalid_override_values(self):
        for value in (0, -1, 3.01, float("nan"), float("inf"), "1", True):
            child = deepcopy(self.parent)
            child["population"]["walk_mps"]["type4"] = value
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "type4"):
                verify_derived(self.parent, child)

    def test_invalid_identity_values(self):
        bad_manifest = deepcopy(self.parent["static_registration"])
        bad_manifest["manifest"]["path"] = ["config/test.json"]
        for key, value in (
            ("static_registration", "test"), ("static_registration", bad_manifest),
            ("workspace", 1), ("workspace", "/absolute"), ("workspace", "C:/absolute"),
            ("workspace", "C:relative"), ("workspace", "work/../test"),
            ("workspace", "work\\test"), ("series_id", "試験"),
            ("registration_id", "test.registration"),
        ):
            with self.subTest(key=key, value=value):
                with self.assertRaisesRegex(ValueError, key):
                    derive_config(self.parent, {}, {key: value})
                with self.assertRaisesRegex(ValueError, key):
                    verify_derived(self.parent, {**self.parent, key: value})

    def test_distinct_identity_verification_is_optional(self):
        verify_derived(self.parent, self.parent)
        child = derive_config(self.parent, {}, CLI_IDENTITY)
        verify_derived(self.parent, child, require_distinct_identity=True)
        for key in CLI_IDENTITY:
            with self.subTest(key=key):
                with self.assertRaisesRegex(ValueError, key):
                    verify_derived(self.parent, {**child, key: self.parent[key]},
                                   require_distinct_identity=True)
                missing = child.copy()
                del missing[key]
                with self.assertRaisesRegex(ValueError, key):
                    verify_derived(self.parent, missing, require_distinct_identity=True)

    def test_path_identity_rejects_aliases_in_verifier_and_cli(self):
        key = "input_directory"
        path = self.parent[key]
        digest = hashlib.sha256(self.raw).hexdigest()
        for value in (path + "/", "./" + path, path.replace("/", "//", 1),
                      path.upper(), "", ".", path + "\0"):
            with self.subTest(value=value):
                identity = {**CLI_IDENTITY, key: value}
                with self.assertRaisesRegex(ValueError, key):
                    verify_derived(self.parent, {**self.parent, **identity},
                                   require_distinct_identity=True)
                if "\0" in value:
                    # The OS cannot pass an embedded NUL in a process argument.
                    with patch.object(sys, "argv", self.cli_args(identity, digest)):
                        with patch("sys.stderr") as stderr, self.assertRaises(SystemExit) as error:
                            jdrt_ext_params.main()
                        self.assertEqual(error.exception.code, 1)
                        stderr.write.assert_called_once()
                        self.assertIn(key, stderr.write.call_args.args[0])
                else:
                    result = self.run_cli(identity, digest)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(key, result.stderr)
                self.assertFalse(self.output.exists())

    def test_other_identity_paths_reject_invalid_components(self):
        registration = deepcopy(self.parent["static_registration"])
        registration["manifest"]["path"] = "config/./manifest.json"
        for key, value in (("pap", "docs//pap.md"), ("registry_document", "docs/"),
                           ("static_registration", registration)):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                derive_config(self.parent, {}, {key: value})

    def test_distinct_path_cannot_match_another_parent_key(self):
        identity = {**CLI_IDENTITY, "cell_file": self.parent["record_directory"].upper()}
        child = derive_config(self.parent, {}, identity)
        with self.assertRaisesRegex(ValueError, "cell_file.*record_directory"):
            verify_derived(self.parent, child, require_distinct_identity=True)
        result = self.run_cli(identity, hashlib.sha256(self.raw).hexdigest())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("record_directory", result.stderr)
        self.assertFalse(self.output.exists())

    def test_integer_override_is_written_as_float(self):
        write_derived(PARENT, {WALK: 1}, {}, self.output)
        data = self.output.read_bytes()
        self.assertIn(b'"type4": 1.0', data)
        self.assertIs(type(json.loads(data)["population"]["walk_mps"]["type4"]), float)

    def test_override_equal_to_parent_is_rejected(self):
        speed = self.parent["population"]["walk_mps"]["type4"]
        with self.assertRaisesRegex(ValueError, "must differ"):
            derive_config(self.parent, {WALK: speed}, {})

    def test_diff_paths_and_verifier(self):
        child = deepcopy(self.parent)
        child["seeds"][1] = -1
        child["seeds"].append(-2)
        self.assertEqual(changed_paths(self.parent, child),
                         ["seeds[1]", f"seeds[{len(self.parent['seeds'])}]"])
        with self.assertRaises(ValueError):
            verify_derived(self.parent, child)

        child = deepcopy(self.parent)
        child[WALK] = 0.73
        with self.assertRaises(ValueError):
            verify_derived(self.parent, child)

        child = derive_config(self.parent, {WALK: 0.73}, {})
        with self.assertRaises(ValueError):
            verify_derived(self.parent, child, allowed_overrides=set())

    def test_existing_output_is_preserved(self):
        self.output.write_bytes(b"existing")
        with self.assertRaises(FileExistsError):
            write_derived(PARENT, {WALK: 0.73}, {}, self.output)
        self.assertEqual(self.output.read_bytes(), b"existing")

    def test_failed_saved_verification_leaves_no_output(self):
        original_render = jdrt_ext_params._render_child

        def invalid_render(*args):
            return original_render(*args).replace('"technical_ready": false',
                                                  '"technical_ready": true', 1)

        with patch("scripts.jdrt_ext_params._render_child", side_effect=invalid_render):
            with self.assertRaisesRegex(ValueError, "technical_ready"):
                write_derived(PARENT, {WALK: 0.73}, {}, self.output)
        self.assertFalse(self.output.exists())

    def test_failed_render_comparison_leaves_no_output(self):
        original_render = jdrt_ext_params._render_child

        def wrong_render(source, parent, child):
            saved = deepcopy(child)
            saved["population"]["walk_mps"]["type4"] = 0.91
            return original_render(source, parent, saved)

        with patch("scripts.jdrt_ext_params._render_child", side_effect=wrong_render):
            with self.assertRaisesRegex(ValueError, "Rendered JSON does not match"):
                write_derived(PARENT, {WALK: 0.73}, {}, self.output)
        self.assertFalse(self.output.exists())

    def cli_args(self, identity, parent_sha256):
        args = [str(IMPLEMENTATION),
                "--parent", str(PARENT), "--override", f"{WALK}=0.73",
                "--out", str(self.output)]
        if parent_sha256 is not None:
            args.extend(["--parent-sha256", parent_sha256])
        for key, value in identity.items():
            args.extend(["--identity", f"{key}={value}"])
        return args

    def run_cli(self, identity, parent_sha256=None):
        return subprocess.run([sys.executable, "-B", *self.cli_args(identity, parent_sha256)],
                              capture_output=True, text=True)

    def test_cli_reports_paths_and_sha256(self):
        parent_sha256 = hashlib.sha256(self.raw).hexdigest()
        identity = {**CLI_IDENTITY, "status": "TEST"}
        result = self.run_cli(identity, parent_sha256)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = self.output.read_bytes()
        child = json.loads(data)
        expected_paths = [WALK, *(key for key in self.parent if key in identity)]
        self.assertEqual(changed_paths(self.parent, child), expected_paths)
        self.assertEqual(child["population"]["walk_mps"]["type4"], 0.73)
        old_token = f'"type4": {json.dumps(self.parent["population"]["walk_mps"]["type4"])}'
        expected = self.raw.replace(old_token.encode(), b'"type4": 0.73', 1)
        for key in identity:
            old = f'"{key}": {json.dumps(self.parent[key], ensure_ascii=False)}'.encode()
            new = f'"{key}": {json.dumps(child[key])}'.encode()
            expected = expected.replace(old, new, 1)
        self.assertEqual(data, expected)
        paths, sha256, reported_parent_sha256 = result.stdout.splitlines()
        self.assertEqual(json.loads(paths.removeprefix("changed_paths=")),
                         expected_paths)
        self.assertEqual(sha256, "sha256=" + hashlib.sha256(data).hexdigest())
        self.assertEqual(reported_parent_sha256, "parent_sha256=" + parent_sha256)

    def test_cli_keeps_identity_values_as_text(self):
        identity = {**CLI_IDENTITY, "series_id": "2026", "status": '"TEST"',
                    "workspace": "true", "input_directory": "null"}
        result = self.run_cli(identity, hashlib.sha256(self.raw).hexdigest())
        self.assertEqual(result.returncode, 0, result.stderr)
        child = json.loads(self.output.read_bytes())
        self.assertEqual({key: child[key] for key in identity}, identity)

    def test_cli_accepts_uppercase_parent_sha256(self):
        digest = hashlib.sha256(self.raw).hexdigest()
        result = self.run_cli(CLI_IDENTITY, digest.upper())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("parent_sha256=" + digest, result.stdout.splitlines())

    def test_cli_requires_all_distinct_identity_keys(self):
        parent_sha256 = hashlib.sha256(self.raw).hexdigest()
        for key in CLI_IDENTITY:
            missing = {name: value for name, value in CLI_IDENTITY.items() if name != key}
            same = {**CLI_IDENTITY, key: self.parent[key]}
            for identity in (missing, same):
                with self.subTest(key=key, identity=identity):
                    result = self.run_cli(identity, parent_sha256)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(key, result.stderr)
                    self.assertFalse(self.output.exists())

    def test_cli_requires_matching_parent_sha256(self):
        for digest, error in ((None, "--parent-sha256"), ("0" * 64, "SHA-256 mismatch")):
            with self.subTest(digest=digest):
                result = self.run_cli(CLI_IDENTITY, digest)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(error, result.stderr)
                self.assertFalse(self.output.exists())


class ExtensionArmTests(ParentConfigTestCase):
    def ready_registration(self):
        return {"dataset_id": "ready", "ledger": "records/ready.jsonl",
                "manifest": {"path": "data/ready/manifest.json", "sha256": "a" * 64}}

    def identity(self, arm):
        series = f"joso_jdrt_ext_v1_{arm}"
        return {**CLI_IDENTITY, "series_id": series, "registration_id": series,
                "workspace": f"work/{arm}", "record_directory": f"records/{arm}",
                "input_directory": "inputs/ext01", "cell_file": f"config/{series}_cells.json",
                "pap": "docs/child-pap.md", "registry_document": "docs/child-registry.md"}

    def derive(self, arm, overrides=None, **changes):
        defaults = deepcopy(ARM_LEVELS[arm])
        if arm.startswith("ready"):
            defaults["static_registration"] = self.ready_registration()
        defaults.update(overrides or {})
        if "static_registration" in changes:
            defaults.pop("static_registration", None)
        return derive_config(self.parent, defaults, {**self.identity(arm), **changes}, arm=arm)

    def test_allowed_overrides_by_arm(self):
        registration = deepcopy(self.parent["static_registration"])
        registration["dataset_id"] += "_ready"
        registration["manifest"] = {"path": "data/ready/manifest.json", "sha256": "a" * 64}
        registration["ledger"] = "records/ready.jsonl"
        cases = {
            "base": {},
            "walk050": {WALK: 0.5},
            "walk100": {WALK: 1},
            "ready0600": {"population.ready_interval_sec": [0, 600], "static_registration": registration},
            "ready18000": {"population.ready_interval_sec": [0, 18000], "static_registration": registration},
              "depth": {"hazard.pedestrian_depth_m": limit_depth_m(), "population.walk_depth_speed": {"type4": True},
                      "acceptance_gates": {"depth_speed_cap_audit": "PASS"}},
        }
        self.assertEqual(ARM_OVERRIDES, {arm: set(overrides) for arm, overrides in cases.items()})
        for arm, overrides in cases.items():
            with self.subTest(arm=arm):
                child = self.derive(arm, overrides)
                verify_derived(self.parent, child, arm=arm)
                self.assertEqual(child["extension_family"], "joso_jdrt_corrected_ext_v1")
                self.assertEqual(child["arm"], arm)
                self.assertEqual(child["series_id"], child["registration_id"])
                for key, value in overrides.items():
                    actual = child
                    for part in key.split("."):
                        actual = actual[part]
                    if key == "acceptance_gates":
                        value = {**self.parent[key], **value}
                    self.assertEqual(actual, value)
        self.assertEqual(self.parent, json.loads(self.raw))

    def test_arm_cannot_use_another_arm_override(self):
        ready = "population.ready_interval_sec"
        for arm, key, value in (("walk050", ready, [0, 600]), ("ready0600", WALK, 0.5),
                                ("base", WALK, 0.5), ("depth", ready, [0, 600])):
            with self.subTest(arm=arm, key=key):
                with self.assertRaisesRegex(ValueError, "not allowed"):
                    self.derive(arm, {key: value})
                child = self.derive(arm)
                target = child
                *sections, leaf = key.split(".")
                for section in sections:
                    target = target[section]
                target[leaf] = value
                with self.assertRaisesRegex(ValueError, "Unexpected changes"):
                    verify_derived(self.parent, child, allowed_overrides={key}, arm=arm)

    def test_static_registration_cannot_bypass_arm_via_identity(self):
        registration = self.ready_registration()
        child = self.derive("ready0600", static_registration=registration)
        self.assertEqual(child["static_registration"], registration)
        for arm in ("base", "walk050", "depth"):
            with self.subTest(arm=arm):
                with self.assertRaisesRegex(ValueError, "static_registration"):
                    self.derive(arm, static_registration=registration)
                child = {**self.derive(arm), "static_registration": registration}
                with self.assertRaisesRegex(ValueError, "static_registration"):
                    verify_derived(self.parent, child, arm=arm)

    def test_ready_static_registration_shape_and_manifest(self):
        registration = self.parent["static_registration"]
        for value in ({}, {**registration, "manifest": {}},
                      {**registration, "manifest": {"path": "manifest.json", "sha256": "invalid"}},
                      {**registration, "ledger": "../ledger.jsonl"}):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "static_registration"):
                self.derive("ready0600", {"static_registration": value})

    def test_invalid_interval_and_depth_threshold(self):
        for arm, key, values in (
            ("ready0600", "population.ready_interval_sec", (600, [600, 0], [False, 600], [0, 1, 600])),
            ("depth", "hazard.pedestrian_depth_m", (-0.1, "0.2", True, float("inf"), float("nan"))),
        ):
            for value in values:
                with self.subTest(arm=arm, value=value), self.assertRaisesRegex(ValueError, key):
                    self.derive(arm, {key: value})

    def test_extension_metadata_is_required_and_exact(self):
        arm = "base"
        child = self.derive(arm)
        for key, bad in (("extension_family", "other"), ("arm", "unknown"), ("arm", "depth")):
            with self.subTest(key=key, value=bad):
                missing = child.copy()
                del missing[key]
                for invalid in (missing, {**child, key: bad}):
                    with self.assertRaisesRegex(ValueError, key):
                        verify_derived(self.parent, invalid, arm=arm)
                with self.assertRaisesRegex(ValueError, key):
                    derive_config(self.parent, {}, {**self.identity(arm), key: bad}, arm=arm)
        for invalid_arm in ("unknown", 1, []):
            with self.subTest(arm=invalid_arm), self.assertRaisesRegex(ValueError, "arm"):
                derive_config(self.parent, {}, self.identity(arm), arm=invalid_arm)

    def test_series_and_registration_ids_must_match_arm(self):
        arm = "base"
        child = self.derive(arm)
        other = "joso_jdrt_ext_v1_walk100"
        for changes in ({"series_id": other}, {"registration_id": other},
                        {"series_id": other, "registration_id": other}):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "series_id.*registration_id"):
                verify_derived(self.parent, {**child, **changes}, arm=arm)
        for key in ("series_id", "registration_id"):
            missing = child.copy()
            del missing[key]
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                verify_derived(self.parent, missing, arm=arm)

    def test_parent_workspace_and_record_paths_must_be_separate(self):
        for key in ("workspace", "record_directory"):
            old = self.parent[key]
            for value in (old, old.upper(), old + "/nested", old.rsplit("/", 1)[0]):
                with self.subTest(key=key, value=value):
                    with self.assertRaisesRegex(ValueError, key):
                        self.derive("base", **{key: value})
                    with self.assertRaisesRegex(ValueError, key):
                        verify_derived(self.parent, {**self.derive("base"), key: value}, arm="base")
            self.derive("base", **{key: old + "_sibling"})
        for key, parent_key in (("workspace", "record_directory"), ("record_directory", "workspace")):
            with self.subTest(key=key, parent_key=parent_key), self.assertRaisesRegex(
                    ValueError, rf"Child {key} and parent {parent_key} paths must be separate"):
                self.derive("base", **{key: self.parent[parent_key] + "/nested"})

    def test_input_directory_must_differ_from_parent(self):
        for value in ("inputs/registered01", "INPUTS/REGISTERED01"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "input_directory"):
                self.derive("base", input_directory=value)

    def test_sibling_paths_must_be_separate(self):
        first = self.derive("base")
        second = self.derive("walk050")
        verify_sibling_isolation(iter([first, second]))
        for key in ("workspace", "record_directory"):
            old = first[key]
            for value in (old, old.upper(), old + "/nested", old.rsplit("/", 1)[0]):
                with self.subTest(key=key, value=value), self.assertRaisesRegex(ValueError, key):
                    verify_sibling_isolation([first, {**second, key: value}])
            verify_sibling_isolation([first, {**second, key: old + "_sibling"}])

    def test_depth_speed_value_must_be_a_dict(self):
        key = "population.walk_depth_speed"
        for value in (0.5, [], "mapping", None):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "walk_depth_speed.*dict"):
                    self.derive("depth", {key: value})
                child = self.derive("depth")
                child["population"]["walk_depth_speed"] = value
                with self.assertRaisesRegex(ValueError, "walk_depth_speed.*dict"):
                    verify_derived(self.parent, child, arm="depth")

    def test_depth_can_only_add_acceptance_gates(self):
        with self.assertRaisesRegex(ValueError, "acceptance_gates"):
            self.derive("depth", {"acceptance_gates": {"teleports": 0}})
        for gates in ({}, {**self.parent["acceptance_gates"], "teleports": 1}):
            with self.subTest(gates=gates), self.assertRaisesRegex(ValueError, "acceptance_gates"):
                verify_derived(self.parent, {**self.derive("depth"), "acceptance_gates": gates}, arm="depth")
        with self.assertRaisesRegex(ValueError, "acceptance_gates"):
            self.derive("base", {"acceptance_gates": {"depth_speed_cap_audit": "PASS"}})
        with self.assertRaisesRegex(ValueError, "may only add the depth_speed_cap_audit gate"):
            self.derive("depth", {"acceptance_gates": {"arbitrary_gate": "PASS"}})

    def test_ready_registration_cannot_reference_parent_documents(self):
        parent = self.parent["static_registration"]
        for patch, field in (
            ({"ledger": parent["ledger"].upper()}, "ledger"),
            ({"manifest": {**self.ready_registration()["manifest"], "path": parent["manifest"]["path"]}},
             "manifest.path"),
        ):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, rf"static_registration\.{field} must differ"):
                self.derive("ready0600", {"static_registration": {**self.ready_registration(), **patch}})

    def test_arm_levels_are_required_and_exact(self):
        self.assertEqual(ARM_LEVELS["depth"]["hazard.pedestrian_depth_m"], limit_depth_m())
        for arm, key, wrong in (
            ("walk050", WALK, 1.0), ("walk100", WALK, 0.5),
            ("ready0600", "population.ready_interval_sec", [0, 18000]),
            ("ready18000", "population.ready_interval_sec", [0, 600]),
            ("depth", "hazard.pedestrian_depth_m", 0.2),
        ):
            registration = {"static_registration": self.ready_registration()} if arm.startswith("ready") else {}
            for overrides in (registration, {**registration, key: wrong}):
                with self.subTest(arm=arm, overrides=overrides), self.assertRaisesRegex(
                        ValueError, rf"{key} must be overridden"):
                    derive_config(self.parent, overrides, self.identity(arm), arm=arm)

    def test_child_workspace_and_records_cannot_be_nested(self):
        for workspace, records in (("child/work", "child/work/records"), ("child/records/work", "child/records")):
            with self.subTest(workspace=workspace, records=records), self.assertRaisesRegex(
                    ValueError, "Child workspace and record_directory paths must be separate"):
                self.derive("base", workspace=workspace, record_directory=records)

    def test_child_pap_and_registry_must_differ_from_parent(self):
        for key in ("pap", "registry_document"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, rf"{key} must differ"):
                self.derive("base", **{key: self.parent[key].upper()})

    def test_omitting_arm_keeps_legacy_behavior(self):
        self.assertEqual(ALLOWED_OVERRIDES, {WALK})
        child = derive_config(self.parent, {WALK: 1}, {"series_id": "legacy"})
        verify_derived(self.parent, child)
        self.assertEqual(changed_paths(self.parent, child), [WALK, "series_id"])
        self.assertEqual(child["workspace"], self.parent["workspace"])
        with self.assertRaisesRegex(ValueError, "not allowed"):
            derive_config(self.parent, {"population.ready_interval_sec": [0, 600]}, {})

    def test_cli_arm_writes_verified_json_with_new_keys(self):
        arm = "depth"
        digest = hashlib.sha256(self.raw).hexdigest()
        output = self.temporary_json()
        command = [sys.executable, "-B", str(IMPLEMENTATION), "--arm", arm,
                   "--parent", str(PARENT), "--parent-sha256", digest, "--out", str(output),
                   "--override", f"hazard.pedestrian_depth_m={limit_depth_m()}",
                   "--override", 'population.walk_depth_speed={"type4":true}',
                   "--override", 'acceptance_gates={"depth_speed_cap_audit":"PASS"}']
        for key, value in self.identity(arm).items():
            command.extend(["--identity", f"{key}={value}"])
        result = subprocess.run(command, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = output.read_bytes()
        child = json.loads(data)
        verify_derived(self.parent, child, arm=arm, require_distinct_identity=True)
        self.assertEqual(child["population"]["walk_depth_speed"], {"type4": True})
        self.assertEqual(child["acceptance_gates"]["depth_speed_cap_audit"], "PASS")
        paths, sha256, _ = result.stdout.splitlines()
        self.assertEqual(json.loads(paths.removeprefix("changed_paths=")), changed_paths(self.parent, child))
        self.assertEqual(sha256, "sha256=" + hashlib.sha256(data).hexdigest())

    def test_arm_serialization_preserves_bom_crlf_and_unaffected_values(self):
        arm = "base"
        raw = b"\xef\xbb\xbf" + self.raw.replace(b"\n", b"\r\n")
        parent_path = self.temporary_json()
        legacy_path = self.temporary_json()
        output = self.temporary_json()
        parent_path.write_bytes(raw)
        write_derived(parent_path, {}, self.identity(arm), legacy_path)
        write_derived(parent_path, {}, self.identity(arm), output, arm=arm)
        before, suffix = legacy_path.read_bytes().rsplit(b"\r\n}", 1)
        extension = (b',\r\n  "extension_family": "joso_jdrt_corrected_ext_v1",'
                     b'\r\n  "arm": "base"')
        self.assertEqual(output.read_bytes(), before + extension + b"\r\n}" + suffix)
        self.assertEqual(parent_path.read_bytes(), raw)


def ast_shapes(nodes):
    return Counter(ast.dump(node) for node in nodes)


class WalkingSpeedReadTests(unittest.TestCase):
    def test_speed_reads_and_uses(self):
        parent = json.loads(PARENT.read_bytes())
        registered_type4_speed = parent["population"]["walk_mps"]["type4"]
        files = {
            "jdrt_corrected_executor.py": "parameters",
            "jdrt_realtime_choice.py": "parameters",
            "jdrt_realtime_choice_validate.py": "cfg",
        }
        for filename, config in files.items():
            with self.subTest(file=filename):
                path = ROOT / "scripts" / filename
                if not path.is_file():
                    path = PROJECT_SCRIPTS / filename
                source = path.read_text(encoding="utf-8")
                nodes = list(ast.walk(ast.parse(source, filename)))
                table = f"{config}['population']['walk_mps']"
                table_reads = [
                    node for node in nodes
                    if isinstance(node, ast.Subscript)
                    and isinstance(node.slice, ast.Constant) and node.slice.value == "walk_mps"
                ]
                if config == "cfg":
                    actor_speed = f"{table}[people[actor]['person_type']]"
                    pid_speed = f"{table}[people[pid]['person_type']]"
                    bounds = [actor_speed, pid_speed, pid_speed, f"{pid_speed} * dt",
                              f"{pid_speed} * dt"]
                    count = 5
                else:
                    speed = f"{table}[p['person_type']]"
                    bounds = [speed, f"{speed} * manifest['step_sec']"]
                    count = 8
                    self.assert_runtime_speed_sites(nodes, table, speed)
                self.assertEqual(ast_shapes(table_reads),
                                 ast_shapes([ast.parse(table, mode="eval").body] * count))
                assignments = [
                    node.value for node in nodes if isinstance(node, ast.Assign)
                    and any(isinstance(target, ast.Name) and target.id in {"step_bound", "maximum"}
                            for target in node.targets)
                ]
                self.assertEqual(ast_shapes(assignments),
                                 ast_shapes(ast.parse(expr, mode="eval").body for expr in bounds))
                self.assertFalse(any(
                    isinstance(node, ast.Constant) and type(node.value) is float
                    and node.value == registered_type4_speed for node in nodes
                ))

    def assert_runtime_speed_sites(self, nodes, table, speed):
        def expected(expression, count):
            return ast_shapes([ast.parse(expression, mode="eval").body] * count)

        methods = {
            "appendWalkingStage": lambda call: [
                kw.value for kw in call.keywords if kw.arg == "speed"
            ],
            "setSpeed": lambda call: call.args[1:2],
        }
        for method, speed_arguments in methods.items():
            calls = [
                node for node in nodes if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute) and node.func.attr == method
                and ast.dump(node.func.value) == ast.dump(ast.parse("t.person", mode="eval").body)
            ]
            self.assertEqual(len(calls), 1 if method == "appendWalkingStage" else 2)
            self.assertTrue(all(ast_shapes(speed_arguments(call)) == expected(speed, 1)
                                for call in calls))
        logged = [
            node.value for node in nodes if isinstance(node, ast.keyword)
            and node.arg == "enforced_stage_speed_mps"
        ]
        self.assertEqual(ast_shapes(logged), expected(speed, 2))

        type_loops = [
            node for node in nodes if isinstance(node, ast.For)
            and ast.dump(node.iter) == ast.dump(ast.parse(f"{table}.items()", mode="eval").body)
        ]
        self.assertEqual(len(type_loops), 1)
        expected_loop = ast.parse("for typ, speed in table: pass").body[0]
        self.assertEqual(ast.dump(type_loops[0].target), ast.dump(expected_loop.target))
        self.assertEqual(ast_shapes(
            value for node in ast.walk(type_loops[0]) if isinstance(node, ast.Dict)
            for key, value in zip(node.keys, node.values)
            if isinstance(key, ast.Constant) and key.value == "maxSpeed"
        ), expected("str(speed)", 1))


class ImplementationSetTest(unittest.TestCase):
    def test_generation_and_verification_share_one_implementation_list(self):
        from scripts import jdrt_ext_inputs, jdrt_ext_runtime
        from scripts import jdrt_ext_params as params
        self.assertIs(jdrt_ext_inputs.EXT_IMPLEMENTATION, params.EXT_IMPLEMENTATION)
        self.assertIs(jdrt_ext_runtime.EXT_IMPLEMENTATION, params.EXT_IMPLEMENTATION)
        root = Path(__file__).resolve().parents[2]
        self.assertEqual(len(set(params.EXT_IMPLEMENTATION)), len(params.EXT_IMPLEMENTATION))
        for name in params.EXT_IMPLEMENTATION:
            self.assertTrue((root / name).is_file(), name)


if __name__ == "__main__":
    unittest.main()
