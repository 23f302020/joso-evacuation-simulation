import csv
import getpass
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts.jdrt_ext_ready_dataset import derive_dataset, verify_dataset


ROOT = Path(__file__).resolve().parents[1]
PARENT = ROOT / "output/sumo/regions/08211/experiments/jdrt_corrected_coordinates_static_build02"
CONFIG = ROOT / "config" / "jdrt_realtime_choice_corrected_v1.json"
SCRIPT = ROOT / "scripts" / "jdrt_ext_ready_dataset.py"
MANIFEST = "manifest.json"
ALTERNATE = (17, 617)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@unittest.skipUnless(PARENT.is_dir(), "親の静的入力（git 管理外）がこの環境にありません")
class DatasetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        previous = Path.cwd()
        os.chdir(ROOT)  # 生成器の既定の root は cwd。どこから実行しても同じ結果にする
        cls.addClassCleanup(os.chdir, previous)
        cls.temp = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        (cls.temp / "config").mkdir()
        shutil.copyfile(CONFIG, cls.temp / "config" / CONFIG.name)
        cls.before = {p.name: sha(p) for p in PARENT.iterdir()}
        config = json.loads(CONFIG.read_bytes())
        cls.original_interval = config["population"]["ready_interval_sec"]
        cls.realizations = [f"common_realization_seed{seed}.csv" for seed in config["seeds"]]
        cls.alternate = cls.temp / "alternate"
        derive_dataset(PARENT, ALTERNATE, cls.alternate)

    @classmethod
    def tearDownClass(cls):
        after = {p.name: sha(p) for p in PARENT.iterdir()}
        if after != cls.before:
            raise AssertionError("Parent file hashes changed")

    def test_original_interval_reproduces_realizations_byte_for_byte(self):
        child = self.temp / "original-interval"
        manifest = derive_dataset(PARENT, self.original_interval, child)
        for name in self.realizations:
            with self.subTest(name=name):
                self.assertEqual((PARENT / name).read_bytes(), (child / name).read_bytes())
        self.assertEqual(manifest["changed_files"], [MANIFEST])
        verify_dataset(PARENT, child, self.original_interval)

    def test_alternate_intervals(self):
        wide_interval = (31, 17989)
        wide = self.temp / "wide"
        derive_dataset(PARENT, wide_interval, wide)
        for interval, child in ((ALTERNATE, self.alternate), (wide_interval, wide)):
            with self.subTest(interval=interval):
                verify_dataset(PARENT, child, interval)
                manifest = json.loads((child / MANIFEST).read_bytes())
                changed = {MANIFEST}
                for name in self.before.keys() - {MANIFEST}:
                    original = (PARENT / name).read_bytes()
                    derived = (child / name).read_bytes()
                    if name not in self.realizations:
                        self.assertEqual(original, derived, name)
                        continue
                    if original != derived:
                        changed.add(name)
                    ready = original.splitlines()[0].split(b",").index(b"ready_sec")

                    def without_ready(data):
                        header, *rows = data.splitlines(keepends=True)
                        return header, [
                            fields[:ready] + fields[ready + 1:]
                            for fields in (row.split(b",") for row in rows)
                        ]

                    self.assertEqual(without_ready(original), without_ready(derived), name)
                    times = {}
                    with (child / name).open(encoding="utf-8", newline="") as stream:
                        for row in csv.DictReader(stream):
                            value = int(row["ready_sec"])
                            self.assertTrue(interval[0] <= value <= interval[1], name)
                            vehicle = row["vehicle_id"]
                            if vehicle:
                                self.assertEqual(times.setdefault(vehicle, value), value, name)
                self.assertEqual(set(manifest["changed_files"]), changed)
                self.assertEqual(manifest["parent_manifest_sha256"], self.before[MANIFEST])

    def test_verifier_rejects_corruption(self):
        name = self.realizations[0]
        for corruption, error in (
            ("ready", "Unexpected ready_sec"),
            ("other-column", "outside ready_sec"),
            ("deleted-row", "row count differs"),
            ("copied-file", "Copied file differs"),
            ("artifact-sha", "artifact SHA-256"),
            ("parent-sha", "parent SHA-256"),
            ("outside-interval", "ready_sec outside interval"),
            ("crlf", "Realization bytes differ"),
            ("header", "Realization header differs"),
            ("status", "Manifest metadata differs"),
            ("ready_interval_sec", "Manifest metadata differs"),
            ("source_sha256", "Manifest metadata differs"),
            ("extra-file", "Child file inventory differs"),
        ):
            with self.subTest(corruption=corruption):
                child = self.temp / corruption
                shutil.copytree(self.alternate, child)
                manifest_path = child / MANIFEST
                manifest = json.loads(manifest_path.read_bytes())
                if corruption == "artifact-sha":
                    manifest["artifacts"][name] = "0" * 64
                elif corruption == "parent-sha":
                    manifest["parent_manifest_sha256"] = "0" * 64
                elif corruption == "status":
                    manifest["status"] = "ALTERED"
                elif corruption == "ready_interval_sec":
                    manifest["ready_interval_sec"][1] += 1
                elif corruption == "source_sha256":
                    manifest["source_sha256"].clear()
                elif corruption == "extra-file":
                    (child / "extra.txt").touch()
                elif corruption == "copied-file":
                    copied = child / "allocation_audit.json"
                    copied.write_bytes(copied.read_bytes() + b"\n")
                    manifest["artifacts"][copied.name] = sha(copied)
                else:
                    realization = child / name
                    rows = realization.read_bytes().splitlines(keepends=True)
                    if corruption == "deleted-row":
                        rows.pop()
                    elif corruption == "header":
                        rows[0] = rows[0].replace(b"ready_sec", b"changed_header")
                    elif corruption == "crlf":
                        self.assertFalse(rows[1].endswith(b"\r\n"))
                        rows[1] = rows[1][:-1] + b"\r\n"
                    else:
                        fields = rows[1].split(b",")
                        if corruption == "other-column":
                            fields[0] += b"_altered"
                        else:
                            ready = rows[0].split(b",").index(b"ready_sec")
                            lower, upper = ALTERNATE
                            value = upper + 1 if corruption == "outside-interval" else (
                                lower if int(fields[ready]) != lower else lower + 1
                            )
                            fields[ready] = str(value).encode("ascii")
                        rows[1] = b",".join(fields)
                    realization.write_bytes(b"".join(rows))
                    manifest["artifacts"][name] = sha(realization)
                manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, error):
                    verify_dataset(PARENT, child, ALTERNATE)

    def test_existing_and_overlapping_output_paths_are_rejected(self):
        before = sha(self.alternate / MANIFEST)
        with self.assertRaises(FileExistsError):
            derive_dataset(PARENT, ALTERNATE, self.alternate)
        self.assertEqual(sha(self.alternate / MANIFEST), before)
        for output in (PARENT, PARENT / "child", PARENT.parent):
            with self.subTest(output=output):
                with self.assertRaisesRegex(ValueError, "separate"):
                    derive_dataset(PARENT, ALTERNATE, output)

    def test_invalid_intervals(self):
        output = self.temp / "invalid-interval"
        for interval in ((-1, 5), (4, 3), (1.0, 3), (True, 5), (1,)):
            with self.subTest(interval=interval):
                with self.assertRaises(ValueError):
                    derive_dataset(PARENT, interval, output)
                with self.assertRaises(ValueError):
                    verify_dataset(PARENT, self.alternate, interval)
        self.assertFalse(output.exists())

    def test_quoted_fields_and_record_endings_are_preserved(self):
        parent = self.temp / "quoted-parent"
        child = self.temp / "quoted-child"
        shutil.copytree(PARENT, parent)
        name = self.realizations[0]
        fixture = (
            b'"person_id",vehicle_id,ready_sec,note\r\n'
            b'p1,"v,1","0","first\nsecond ""line"""\r\n'
            b'p2,"v,1",0,\n'
            b'p3,,0,"last"'
        )
        (parent / name).write_bytes(fixture)
        manifest_path = parent / MANIFEST
        manifest = json.loads(manifest_path.read_bytes())
        manifest["artifacts"][name] = sha(parent / name)
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        derive_dataset(parent, (127, 127), child, root=self.temp)
        self.assertEqual((child / name).read_bytes(), fixture.replace(b"0", b"127"))
        verify_dataset(parent, child, (127, 127), root=self.temp)

    def test_manifest_paths_and_relocated_parent(self):
        manifest_text = (self.alternate / MANIFEST).read_text(encoding="utf-8")
        manifest = json.loads(manifest_text)
        self.assertEqual(manifest["parent_dataset_path"], PARENT.relative_to(ROOT).as_posix())
        self.assertEqual(manifest["config_path"], CONFIG.relative_to(ROOT).as_posix())
        self.assertEqual(manifest["config_sha256"], sha(CONFIG))
        self.assertEqual(manifest["generated_by"], {"filename": SCRIPT.name, "sha256": sha(SCRIPT)})
        self.assertIs(manifest["derived_dataset"], True)
        self.assertEqual(manifest["derivation_kind"], "ready_interval_sensitivity")
        parent_manifest = json.loads((PARENT / MANIFEST).read_bytes())
        for key in ("derived_dataset", "derivation_kind"):
            self.assertNotIn(key, parent_manifest)
        for value in ("C:", "\\", str(ROOT), ROOT.as_posix(), getpass.getuser()):
            self.assertNotIn(value.casefold(), manifest_text.casefold())
        self.assertNotRegex(manifest_text, r'["\x27]/')

        parent = self.temp / "relocated-parent"
        shutil.copytree(PARENT, parent)
        verify_dataset(parent, self.alternate, ALTERNATE, root=self.temp)
        with self.assertRaisesRegex(ValueError, "Parent must be within ROOT"):
            derive_dataset(parent, ALTERNATE, self.temp / "outside-root")
        with self.assertRaisesRegex(ValueError, "Parent must be within ROOT"):
            verify_dataset(parent, self.alternate, ALTERNATE)

    def test_corrupt_parent_is_rejected_by_cli_and_verifier(self):
        for corruption, error in (
            ("changed", "Parent artifact SHA-256 differs"),
            ("missing", "Parent file inventory differs"),
            ("extra", "Parent file inventory differs"),
        ):
            with self.subTest(corruption=corruption):
                parent = self.temp / f"parent-{corruption}"
                shutil.copytree(PARENT, parent)
                people = parent / "people.csv"
                if corruption == "changed":
                    with people.open("ab") as stream:
                        stream.write(b"extra,row\n")
                elif corruption == "missing":
                    people.unlink()
                else:
                    (parent / "extra.csv").touch()
                output = self.temp / f"child-{corruption}"
                with self.assertRaisesRegex(ValueError, error):
                    verify_dataset(parent, self.alternate, ALTERNATE, root=self.temp)
                result = subprocess.run([
                    sys.executable, "-B", str(SCRIPT), "--root", str(self.temp),
                    "--parent", str(parent), "--output", str(output),
                    "--interval", *map(str, ALTERNATE),
                    "--parent-manifest-sha256", self.before[MANIFEST],
                ], capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"ValueError: {error}", result.stderr)
                self.assertFalse(output.exists())

    def test_staging_is_removed_when_verification_fails(self):
        output = self.temp / "unverified"
        before = set(self.temp.iterdir())
        with patch("scripts.jdrt_ext_ready_dataset.verify_dataset", side_effect=ValueError("forced failure")):
            with self.assertRaisesRegex(ValueError, "forced failure"):
                derive_dataset(PARENT, ALTERNATE, output)
        self.assertEqual(set(self.temp.iterdir()), before)

    def test_default_config_preference_and_config_hash(self):
        root = self.temp / "config-root"
        parent = root / "parent"
        shutil.copytree(PARENT, parent)
        preferred = root / "config" / CONFIG.name
        preferred.parent.mkdir()
        shutil.copyfile(CONFIG, preferred)
        output = root / "child"
        manifest = derive_dataset(parent, ALTERNATE, output, root=root)
        self.assertEqual(manifest["config_path"], f"config/{CONFIG.name}")
        verify_dataset(parent, output, ALTERNATE, root=root, config=preferred)
        custom = root / "custom.json"
        shutil.copyfile(preferred, custom)
        with self.assertRaisesRegex(ValueError, "Manifest config path or SHA-256 differs"):
            verify_dataset(parent, output, ALTERNATE, root=root, config=custom)
        with preferred.open("ab") as stream:
            stream.write(b"\n")
        with self.assertRaisesRegex(ValueError, "Manifest config path or SHA-256 differs"):
            verify_dataset(parent, output, ALTERNATE, root=root)

    def test_cli_checks_parent_hash_and_reports_verified_output(self):
        output = self.temp / "cli"
        custom_config = self.temp / "custom-config.json"
        shutil.copyfile(CONFIG, custom_config)
        parent = self.temp / "cli-parent"
        shutil.copytree(PARENT, parent)
        command = [
            sys.executable, "-B", str(SCRIPT), "--parent", str(parent),
            "--root", str(self.temp), "--config", custom_config.name,
            "--interval", "127", "127", "--output", str(output), "--parent-manifest-sha256",
        ]
        result = subprocess.run(command + ["0" * 64], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ValueError: Parent manifest SHA-256 differs", result.stderr)
        self.assertFalse(output.exists())

        result = subprocess.run(command + [self.before[MANIFEST].upper()], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        manifest = json.loads((output / MANIFEST).read_bytes())
        self.assertEqual(result.stdout.splitlines(), [
            "Changed files", *manifest["changed_files"], f"Manifest SHA-256  {sha(output / MANIFEST)}"
        ])
        self.assertEqual(manifest["ready_interval_sec"], [127, 127])
        self.assertEqual(manifest["config_path"], custom_config.name)
        verify_dataset(parent, output, (127, 127), root=self.temp, config=custom_config.name)


if __name__ == "__main__":
    unittest.main()
