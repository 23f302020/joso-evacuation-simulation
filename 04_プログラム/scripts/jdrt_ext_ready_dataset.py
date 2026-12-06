"""Derive and verify the EX-01 static dataset."""

import argparse
import csv
import hashlib
import io
import json
import re
import tempfile
from itertools import zip_longest
from pathlib import Path, PurePosixPath
from shutil import copyfile


CONFIG_NAME = "jdrt_realtime_choice_corrected_v1.json"
MANIFEST = "manifest.json"
STATUS = {
    "status": "PROVISIONAL_STATIC_INPUT",
    "technical_ready": False,
    "research_adoption_permitted": False,
}
DERIVATION = {
    "derived_dataset": True,
    "derivation_kind": "ready_interval_sensitivity",
}

# Match CSV fields as bytes so untouched fields retain their original spelling.
FIELD = rb'(?:"(?:[^"]|"")*"|[^",\r\n]*)'
RECORD = re.compile(rb"(" + FIELD + rb"(?:," + FIELD + rb")*)(\r\n|\r|\n|$)")
QUOTED_FIELD = re.compile(rb"(?:^|,)(" + FIELD + rb")")


def _interval(interval):
    try:
        low, high = interval
    except (TypeError, ValueError) as exc:
        raise ValueError("interval must contain two integers") from exc
    if type(low) is not int or type(high) is not int or not 0 <= low <= high:
        raise ValueError("interval must satisfy 0 <= low <= high with integer bounds")
    return low, high


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _inventory(directory):
    files = {}
    for path in directory.iterdir():
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Expected a regular dataset file: {path}")
        files[path.name] = path
    if MANIFEST not in files:
        raise ValueError(f"Missing {MANIFEST}: {directory}")
    return files


def _checked_parent(parent):
    try:
        files = _inventory(parent)
        manifest_bytes = files[MANIFEST].read_bytes()
        manifest = json.loads(manifest_bytes)
        artifacts = manifest.get("artifacts") if isinstance(manifest, dict) else None
        if not isinstance(artifacts, dict) or files.keys() - {MANIFEST} != artifacts.keys():
            raise ValueError("Parent file inventory differs from manifest artifacts")
        for name, expected in artifacts.items():
            if _sha(files[name]) != expected:
                raise ValueError(f"Parent artifact SHA-256 differs: {name}")
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"Cannot read parent dataset: {exc}") from exc
    return files, manifest, hashlib.sha256(manifest_bytes).hexdigest()


def _relative_path(path, root, label):
    if not path.is_relative_to(root):
        raise ValueError(f"{label} must be within ROOT")
    relative = path.relative_to(root).as_posix()
    if not _is_relative_posix(relative):
        raise ValueError(f"{label} must have a relative POSIX path")
    return relative


def _is_relative_posix(value):
    if not isinstance(value, str) or not value or "\\" in value or ":" in value:
        return False
    path = PurePosixPath(value)
    return not path.is_absolute() and ".." not in path.parts and value == path.as_posix()


def _load_config(root, config):
    if config is None:
        config = root / "config" / CONFIG_NAME
        if not config.exists():
            config = root / "spec" / CONFIG_NAME
    path = (root / config).resolve()
    relative = _relative_path(path, root, "Config")
    data = path.read_bytes()
    return json.loads(data), relative, hashlib.sha256(data).hexdigest()


def _generator_info():
    script = Path(__file__).resolve()
    return {"filename": script.name, "sha256": _sha(script)}


def _realizations(files, config):
    seeds = {f"common_realization_seed{seed}.csv": seed for seed in config["seeds"]}
    actual = {name for name in files if re.fullmatch(r"common_realization_seed.*\.csv", name)}
    if seeds.keys() != actual:
        raise ValueError("Realization files differ from the configured seeds")
    return seeds


def _records(data):
    pos = 0
    while pos < len(data):
        record = RECORD.match(data, pos)
        if record is None:
            raise ValueError("Malformed realization CSV")
        body, ending = record.groups()
        if b'"' in body:
            fields = [match[1] for match in QUOTED_FIELD.finditer(body)]
        else:
            fields = body.split(b",")
        yield fields, ending
        pos = record.end()


def _unquote(field):
    if field.startswith(b'"'):
        return field[1:-1].replace(b'""', b'"')
    return field


def _indices(header):
    names = [_unquote(field) for field in header]
    return tuple(names.index(name) for name in (b"ready_sec", b"vehicle_id", b"person_id"))


def _replace_ready(data, seed, low, high):
    rows = _records(data)
    header, ending = next(rows, ([], b""))
    ready, vehicle, person = _indices(header)
    result = bytearray(b",".join(header) + ending)
    seed_prefix = f"{seed}|ready|".encode("utf-8")
    for fields, ending in rows:
        if len(fields) != len(header):
            raise ValueError("Malformed realization row")
        identity = _unquote(fields[vehicle]) or _unquote(fields[person])
        number = int(hashlib.sha256(seed_prefix + identity).hexdigest(), 16)
        value = str(low + number % (high - low + 1)).encode("ascii")
        if fields[ready].startswith(b'"'):
            value = b'"' + value + b'"'
        fields[ready] = value
        result.extend(b",".join(fields) + ending)
    return result


def derive_dataset(parent_dir, interval, output_dir, *, root=None, config=None):
    """Create a dataset in a new directory and return its manifest."""
    low, high = _interval(interval)
    root = Path(root or Path.cwd()).resolve()
    parent = Path(parent_dir).resolve()
    parent_path = _relative_path(parent, root, "Parent")
    output = Path(output_dir)
    destination = output.resolve()
    if destination == parent or parent in destination.parents or destination in parent.parents:
        raise ValueError("Output must be separate from the parent dataset")

    files, manifest, parent_sha = _checked_parent(parent)
    settings, config_path, config_sha = _load_config(root, config)
    realizations = _realizations(files, settings)
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    with tempfile.TemporaryDirectory(dir=destination.parent) as staging:
        staged = Path(staging)
        manifest.update(
            STATUS,
            **DERIVATION,
            ready_interval_sec=[low, high],
            parent_dataset_path=parent_path,
            parent_manifest_sha256=parent_sha,
            config_path=config_path,
            config_sha256=config_sha,
            generated_by=_generator_info(),
        )
        _write_dataset(staged, files, realizations, low, high, manifest)
        verify_dataset(parent, staged, (low, high), root=root, config=config)
        if output.exists() or output.is_symlink():
            raise FileExistsError(output)
        staged.rename(destination)
    return manifest


def _write_dataset(output, files, realizations, low, high, manifest):
    artifacts = {}
    changed_files = [MANIFEST]
    for name in sorted(files.keys() - {MANIFEST}):
        source = files[name]
        target = output / name
        if name in realizations:
            original = source.read_bytes()
            derived = _replace_ready(original, realizations[name], low, high)
            target.write_bytes(derived)
            if derived != original:
                changed_files.append(name)
        else:
            copyfile(source, target)
        artifacts[name] = _sha(target)

    manifest.update(
        artifacts=artifacts,
        changed_files=sorted(changed_files),
    )
    (output / MANIFEST).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )


def _verification_rows(data):
    with io.StringIO(data.decode("utf-8"), newline="") as stream:
        reader = csv.reader(stream, strict=True)
        start = 0
        for fields in reader:
            end = stream.tell()
            stream.seek(start)
            raw = stream.read(end - start)
            yield fields, raw
            start = end


def _verify_realization(original, derived, seed, low, high, name):
    parent_rows = _verification_rows(original)
    child_rows = _verification_rows(derived)
    header, raw_header = next(parent_rows, ([], ""))
    if next(child_rows, None) != (header, raw_header):
        raise ValueError(f"Realization header differs: {name}")
    ready, vehicle, person = (header.index(key) for key in ("ready_sec", "vehicle_id", "person_id"))
    # Locate the raw token independently of the parsed values to check the exact record bytes.
    field = r'(?:"(?:[^"]|"")*"|[^",\r\n]*)'
    ready_token = re.compile(rf"(?:{field},){{{ready}}}({field})(?=,|\r|\n|$)")
    vehicle_times = {}
    for line, (parent_row, child_row) in enumerate(zip_longest(parent_rows, child_rows), 2):
        where = f"{name}, record {line}"
        if parent_row is None or child_row is None:
            raise ValueError(f"Realization row count differs: {where}")
        before, before_raw = parent_row
        after, after_raw = child_row
        if (len(before) != len(header) or len(after) != len(header)
                or before[:ready] != after[:ready] or before[ready + 1:] != after[ready + 1:]):
            raise ValueError(f"Realization differs outside ready_sec: {where}")
        token = after[ready]
        if not token.isascii() or not token.isdecimal():
            raise ValueError(f"Invalid ready_sec: {where}")
        ready_sec = int(token)
        if not low <= ready_sec <= high:
            raise ValueError(f"ready_sec outside interval: {where}")
        vehicle_id = after[vehicle]
        identity = vehicle_id or after[person]
        digest = hashlib.sha256(f"{seed}|ready|{identity}".encode("utf-8")).digest()
        expected = low + int.from_bytes(digest, "big") % (high - low + 1)
        if ready_sec != expected:
            raise ValueError(f"Unexpected ready_sec: {where}")
        match = ready_token.match(before_raw)
        if match is None:
            raise ValueError(f"Malformed realization row: {where}")
        start, end = match.span(1)
        expected_field = f'"{expected}"' if match[1].startswith('"') else str(expected)
        if after_raw != before_raw[:start] + expected_field + before_raw[end:]:
            raise ValueError(f"Realization bytes differ outside the ready_sec digits: {where}")
        if vehicle_id and vehicle_times.setdefault(vehicle_id, ready_sec) != ready_sec:
            raise ValueError(f"Vehicle has multiple ready times: {where}")


def verify_dataset(parent_dir, child_dir, interval, *, root=None, config=None):
    """Raise ValueError if the child differs from the requested derivation."""
    low, high = _interval(interval)
    root = Path(root or Path.cwd()).resolve()
    parent = Path(parent_dir).resolve()
    try:
        _relative_path(parent, root, "Parent")
        parent_files, parent_manifest, parent_sha = _checked_parent(parent)
        child_files = _inventory(Path(child_dir))
        if parent_files.keys() != child_files.keys():
            raise ValueError("Child file inventory differs from parent")
        settings, config_path, config_sha = _load_config(root, config)
        realizations = {}
        for name in parent_files:
            match = re.fullmatch(r"common_realization_seed(.*)\.csv", name)
            if match:
                realizations[name] = match[1]
        if set(realizations.values()) != {str(seed) for seed in settings["seeds"]}:
            raise ValueError("Realization files differ from the configured seeds")
        child_manifest = json.loads(child_files[MANIFEST].read_bytes())
        changed_files = [MANIFEST]
        artifacts = {}
        for name in sorted(parent_files.keys() - {MANIFEST}):
            original = parent_files[name].read_bytes()
            derived = child_files[name].read_bytes()
            if name in realizations:
                _verify_realization(original, derived, realizations[name], low, high, name)
                if original != derived:
                    changed_files.append(name)
            elif original != derived:
                raise ValueError(f"Copied file differs from parent: {name}")
            artifacts[name] = hashlib.sha256(derived).hexdigest()

        if not isinstance(child_manifest, dict) or child_manifest.get("artifacts") != artifacts:
            raise ValueError("Manifest artifact SHA-256 values differ")
        if child_manifest.get("parent_manifest_sha256") != parent_sha:
            raise ValueError("Manifest parent SHA-256 differs")
        # Keep the recorded origin path when verifying a byte-identical relocated parent.
        parent_path = child_manifest.get("parent_dataset_path")
        if not _is_relative_posix(parent_path):
            raise ValueError("Manifest parent path must be a relative POSIX path")
        if (child_manifest.get("config_path"), child_manifest.get("config_sha256")) != (config_path, config_sha):
            raise ValueError("Manifest config path or SHA-256 differs")
        if _interval(child_manifest.get("ready_interval_sec")) != (low, high):
            raise ValueError("Manifest metadata differs from the requested derivation")
        parent_manifest.update(
            STATUS,
            **DERIVATION,
            artifacts=artifacts,
            ready_interval_sec=[low, high],
            parent_dataset_path=parent_path,
            parent_manifest_sha256=parent_sha,
            config_path=config_path,
            config_sha256=config_sha,
            generated_by=_generator_info(),
            changed_files=sorted(changed_files),
        )
        if child_manifest != parent_manifest or any(
            child_manifest[key] is not False for key in ("technical_ready", "research_adoption_permitted")
        ) or child_manifest["derived_dataset"] is not True:
            raise ValueError("Manifest metadata differs from the requested derivation")
    except (OSError, UnicodeError, csv.Error) as exc:
        raise ValueError(f"Cannot read dataset: {exc}") from exc


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--config", type=Path, help="Config file, relative to ROOT if specified as a relative path")
    parser.add_argument("--parent", type=Path, required=True)
    parser.add_argument("--interval", type=int, nargs=2, metavar=("LOW", "HIGH"), required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--parent-manifest-sha256", required=True)
    args = parser.parse_args()
    parent = args.parent.resolve()
    _relative_path(parent, args.root.resolve(), "Parent")
    try:
        parent_sha = _sha(parent / MANIFEST)
    except OSError as exc:
        raise ValueError(f"Cannot read parent manifest: {exc}") from exc
    if parent_sha != args.parent_manifest_sha256.lower():
        raise ValueError("Parent manifest SHA-256 differs from the supplied value")

    manifest = derive_dataset(args.parent, args.interval, args.output, root=args.root, config=args.config)
    print("Changed files")
    print(*manifest["changed_files"], sep="\n")
    print(f"Manifest SHA-256  {_sha(args.output / MANIFEST)}")


if __name__ == "__main__":
    main()
