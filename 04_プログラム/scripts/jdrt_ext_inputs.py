"""Build and verify offline input directories for the JDRT extension arms."""

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
from shutil import copyfile

from scripts import (
    jdrt_ext_cells,
    jdrt_ext_depth_series,
    jdrt_ext_depth_speed,
    jdrt_ext_hazard,
    jdrt_ext_params,
    jdrt_ext_ready_dataset,
)


MANIFEST = "manifest.json"
ARMS = tuple(jdrt_ext_params.ARM_OVERRIDES)
READY_ARMS = {"ready0600", "ready18000"}
DEPTH_CSV = jdrt_ext_depth_series.CSV_NAME
DEPTH_MANIFEST = "edge_depth_series_manifest.json"
PARENT_CONFIG = "04_プログラム/config/jdrt_realtime_choice_corrected_v1.json"
CONTRACTS = (
    "protocol", "input_contract", "position_contract", "walking_distance_contract",
    "traffic_observation_contract", "native_diagnostic_observation_contract",
)
OFFLINE_STATUS = {
    "status": "PREPARED_OFFLINE",
    "technical_ready": False,
    "research_adoption_permitted": False,
}


def _sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result


def _json(data):
    return json.loads(data, object_pairs_hook=_unique_keys)


def _json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _posix(value):
    if (not isinstance(value, str) or "\\" in value or ":" in value or "\0" in value
            or any(part in ("", ".", "..") for part in value.split("/"))):
        raise ValueError(f"Expected a ROOT-relative POSIX path: {value!r}")
    return PurePosixPath(value)


def _relative(root, path):
    if not path.is_relative_to(root):
        raise ValueError(f"Path is outside ROOT: {path}")
    return _posix(path.relative_to(root).as_posix()).as_posix()


def _root_path(root, value):
    path = root / _posix(value)
    if path.resolve() != path:
        raise ValueError(f"Path must stay at its recorded location: {value}")
    return path


def _reference(root, path):
    return {"path": _relative(root, path), "sha256": _sha(path)}


def _inventory(directory):
    files = {}
    for path in directory.iterdir():
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"Expected a regular artifact: {path}")
        files[path.name] = path
    return files


def _parent(root, directory, *, allow_test_spec=False):
    files = _inventory(directory)
    manifest_path = directory / MANIFEST
    if MANIFEST not in files:
        raise ValueError("Parent manifest is missing")
    data = manifest_path.read_bytes()
    manifest = _json(data)
    artifacts = manifest["artifacts"]
    if files.keys() - {MANIFEST} != artifacts.keys():
        raise ValueError("Parent inventory differs from manifest artifacts")
    for name, digest in artifacts.items():
        if _sha(files[name]) != digest:
            raise ValueError(f"Parent artifact SHA-256 differs: {name}")
    # The corrected dynamic manifest embeds the static parent's fixed_artifacts
    # as physical_artifacts_sha256.
    for hashes in (manifest["physical_artifacts_sha256"], manifest.get("fixed_artifacts", {})):
        if any(artifacts.get(name) != digest or name not in artifacts
               for name, digest in hashes.items()):
            raise ValueError("Parent fixed artifact SHA-256 differs")

    source_hashes = manifest["source_sha256"]
    for value in (*source_hashes, *manifest["depot_source_paths"]):
        _posix(value)
    if (not isinstance(manifest["depot_edge"], str) or not manifest["depot_edge"]
            or not isinstance(manifest["counts"], dict)
            or not all(path in source_hashes for path in manifest["depot_source_paths"])):
        raise ValueError("Invalid parent depot or counts metadata")
    config_path = _root_path(root, PARENT_CONFIG)
    if allow_test_spec and not config_path.is_file():
        config_path = _root_path(root, f"spec/{PurePosixPath(PARENT_CONFIG).name}")
    config_data = config_path.read_bytes()
    config_sha = hashlib.sha256(config_data).hexdigest()
    if config_sha != source_hashes.get(PARENT_CONFIG):
        raise ValueError("Parent configuration SHA-256 differs")
    cfg = _json(config_data)
    for key in (*CONTRACTS, "series_id", "registration_id", "static_registration"):
        if manifest.get(key) != cfg[key]:
            raise ValueError(f"Parent manifest differs from configuration: {key}")
    if (manifest.get("status") != OFFLINE_STATUS["status"]
            or manifest.get("technical_ready") is not False
            or manifest.get("research_adoption_permitted") is not False
            or manifest["historical_config"] != cfg["execution"]["reference_config"]
            or artifacts.get("cells.json") != source_hashes.get(cfg["cell_file"])):
        raise ValueError("Parent manifest metadata differs from the registration")
    # These artifacts contain the registered destinations and walk_route values.
    for name in ("destinations_facility_first.csv", "destinations_fixed_reference.csv"):
        if name not in artifacts:
            raise ValueError(f"Missing parent destination artifact: {name}")
    binding = {
        "config": {"path": _relative(root, config_path), "sha256": config_sha},
        "input_manifest": {
            "path": _relative(root, manifest_path),
            "sha256": hashlib.sha256(data).hexdigest(),
        },
    }
    return cfg, config_path, manifest, files, binding


def _ready_files(root, parent_cfg, parent_config, parent_files, cfg, parent_static):
    ref = cfg["static_registration"]["manifest"]
    derived_manifest = _root_path(root, ref["path"])
    if _reference(root, derived_manifest) != ref:
        raise ValueError("Ready derivation does not match the child static registration")
    derived = _json(derived_manifest.read_bytes())
    original = _root_path(root, derived["parent_dataset_path"])
    if parent_static is not None and parent_static not in (original, derived_manifest.parent):
        raise ValueError("Ready dataset directory differs from the registered derivation")
    interval = cfg["population"]["ready_interval_sec"]
    jdrt_ext_ready_dataset.verify_dataset(
        original, derived_manifest.parent, interval, root=root, config=parent_config,
    )
    low, high = parent_cfg["population"]["ready_interval_sec"]
    files = {}
    for seed in parent_cfg["seeds"]:
        name = f"common_realization_seed{seed}.csv"
        data = parent_files[name].read_bytes()
        if (original / name).read_bytes() != data:
            raise ValueError(f"Static and registered realizations differ: {name}")
        jdrt_ext_ready_dataset._verify_realization(data, data, seed, low, high, name)
        files[name] = derived_manifest.parent / name
    return files, ref


def _depth_files(root, parent, parent_config, depth_series, parent_cfg, cfg):
    files = _inventory(depth_series)
    if files.keys() != {DEPTH_CSV, MANIFEST}:
        raise ValueError("Unexpected depth dataset inventory")
    sources = _json(files[MANIFEST].read_bytes())["source_sha256"]
    known = {
        _relative(root, path) for path in (
            parent / "road_samples.npz", parent / "hazard.csv", parent_config,
            Path(jdrt_ext_depth_series.__file__).resolve(),
        )
    }
    other = sources.keys() - known
    if len(other) != 1 or not known <= sources.keys():
        raise ValueError("Unexpected depth source inventory")
    hdf = _root_path(root, next(iter(other)))
    jdrt_ext_depth_series.verify_depth_series(root, parent, hdf, parent_config, depth_series)
    original = parent / "hazard.csv"
    parent_hazard = jdrt_ext_hazard.derive_hazard(
        original, files[DEPTH_CSV], parent_cfg["hazard"]["pedestrian_depth_m"],
    )
    if parent_hazard != original.read_bytes():
        raise ValueError("Depth data cannot reproduce the parent hazard CSV")
    hazard = jdrt_ext_hazard.derive_hazard(original, files[DEPTH_CSV], cfg["hazard"]["pedestrian_depth_m"])
    return {DEPTH_CSV: files[DEPTH_CSV], DEPTH_MANIFEST: files[MANIFEST]}, hazard


def _prepare(arm, parent, child_config, child_cells, root, parent_static, depth_series, *, allow_test_spec):
    if arm not in ARMS:
        raise ValueError(f"Unsupported extension arm: {arm!r}")
    if (parent_static is not None and arm not in READY_ARMS
            or depth_series is not None and arm != "depth"):
        raise ValueError("Derivation dataset does not apply to this arm")
    parent_cfg, parent_config, manifest, parent_files, binding = _parent(
        root, parent, allow_test_spec=allow_test_spec,
    )
    cfg = _json(child_config.read_bytes())
    jdrt_ext_params.verify_derived(parent_cfg, cfg, arm=arm, require_distinct_identity=True)
    if _root_path(root, cfg["cell_file"]) != child_cells:
        raise ValueError("Child cells path differs from the child configuration")
    cells = _json(child_cells.read_bytes())
    parent_cells = _json(parent_files["cells.json"].read_bytes())
    if (manifest["registered_cells"] != len(parent_cells)
            or list(dict.fromkeys(cell["seed"] for cell in parent_cells)) != parent_cfg["seeds"]):
        raise ValueError("Parent cell inventory differs from the configuration")
    jdrt_ext_cells.verify_cells(arm, cells, parent_cells)

    receipts = {}
    replacements = {"cells.json": child_cells}
    generated = {}
    if arm in READY_ARMS:
        ready_files, receipts["ready"] = _ready_files(
            root, parent_cfg, parent_config, parent_files, cfg, parent_static,
        )
        replacements.update(ready_files)
    if arm == "depth":
        if depth_series is None:
            raise ValueError("The depth arm requires a depth dataset")
        depth_files, generated["hazard.csv"] = _depth_files(
            root, parent, parent_config, depth_series, parent_cfg, cfg,
        )
        replacements.update(depth_files)
        receipts["depth"] = _reference(root, depth_files[DEPTH_MANIFEST])

    artifacts = manifest["artifacts"].copy()
    changed = {name: _sha(path) for name, path in replacements.items()}
    changed.update({name: hashlib.sha256(data).hexdigest() for name, data in generated.items()})
    artifacts.update(changed)
    copied = sorted(parent_files.keys() - {MANIFEST} - changed.keys())
    manifest.update({key: cfg[key] for key in (
        *CONTRACTS, "series_id", "registration_id", "extension_family", "arm", "static_registration",
    )})
    scripts = (
        Path(__file__).resolve(),
        Path(__file__).resolve().with_name("jdrt_ext_runtime.py"),
        *(Path(module.__file__).resolve() for module in (
            jdrt_ext_hazard, jdrt_ext_cells, jdrt_ext_depth_series,
            jdrt_ext_depth_speed, jdrt_ext_params, jdrt_ext_ready_dataset,
        )),
    )
    source_hashes = {
        _relative(root, path): _sha(path)
        for path in (child_config, child_cells, parent_config, *scripts)
    }
    manifest.update(
        OFFLINE_STATUS,
        registered_cells=len(cells),
        artifacts=artifacts,
        parent_binding=binding,
        copied_from_parent=copied,
        changed_artifacts=changed,
        derivation_receipts=receipts,
        source_sha256=source_hashes,
    )
    for key in ("physical_artifacts_sha256", "fixed_artifacts"):
        if key in manifest:
            manifest[key] = {name: artifacts[name] for name in manifest[key]}
    return manifest, {**{name: parent_files[name] for name in copied}, **replacements}, generated


def _verify_output(directory, expected):
    files = _inventory(directory)
    if files.keys() != expected["artifacts"].keys() | {MANIFEST}:
        raise ValueError("Child inventory differs from manifest artifacts")
    actual = _json(files[MANIFEST].read_bytes())
    if _json_bytes(actual) != _json_bytes(expected):
        raise ValueError("Child manifest differs from the expected derivation")
    for name, digest in expected["artifacts"].items():
        if _sha(files[name]) != digest:
            raise ValueError(f"Child artifact SHA-256 differs: {name}")


def _locations(root, parent_inputs, child_config, child_cells, output, parent_static, depth_series):
    root = Path(root).resolve()
    requested = root / output
    paths = tuple((root / path).resolve() if path is not None else None
                  for path in (parent_inputs, child_config, child_cells, parent_static, depth_series))
    for path in paths:
        if path is not None:
            _relative(root, path)
    destination = requested.resolve()
    out = root / "out"
    under_out = out.resolve() == out and out in destination.parents
    if not under_out:
        cfg = _json(paths[1].read_bytes())
        configured = _root_path(root, f"{cfg['workspace']}/{cfg['input_directory']}")
    if ((not under_out and destination != configured) or requested.is_symlink()
            or any(path is not None and (path == destination or path in destination.parents)
                   for path in paths)):
        raise ValueError("Output must be a separate directory under ROOT/out or the configured child input directory")
    return root, requested, destination, paths


def build_ext_inputs(arm, parent_inputs, child_config, child_cells, output, *,
                     root, parent_static=None, depth_series=None, allow_test_spec=False):
    """Build a verified child directory and return its manifest."""
    root, requested, destination, paths = _locations(
        root, parent_inputs, child_config, child_cells, output, parent_static, depth_series,
    )
    if destination.exists():
        raise FileExistsError(destination)
    parent, config, cells, ready, depth = paths
    manifest, copies, generated = _prepare(
        arm, parent, config, cells, root, ready, depth, allow_test_spec=allow_test_spec,
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    with jdrt_ext_depth_series._temporary_directory(destination.parent) as staged:
        for name, source in copies.items():
            copyfile(source, staged / name)
        for name, data in generated.items():
            (staged / name).write_bytes(data)
        (staged / MANIFEST).write_bytes(_json_bytes(manifest))
        _verify_output(staged, manifest)
        if destination.exists() or requested.is_symlink():
            raise FileExistsError(destination)
        staged.rename(destination)
    return manifest


def verify_ext_inputs(arm, parent_inputs, child_config, child_cells, output, *,
                      root, parent_static=None, depth_series=None, allow_test_spec=False):
    """Verify source receipts, expected metadata, and every artifact on disk."""
    root, _, destination, paths = _locations(
        root, parent_inputs, child_config, child_cells, output, parent_static, depth_series,
    )
    parent, config, cells, ready, depth = paths
    manifest, _, _ = _prepare(
        arm, parent, config, cells, root, ready, depth, allow_test_spec=allow_test_spec,
    )
    _verify_output(destination, manifest)
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("build", "verify"))
    parser.add_argument("--arm", required=True, choices=ARMS)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--parent-inputs", type=Path, required=True)
    parser.add_argument("--child-config", type=Path, required=True)
    parser.add_argument("--child-cells", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--parent-static", type=Path, help="Original or derived ready static dataset directory")
    parser.add_argument("--depth-series", type=Path, help="Verified depth dataset directory")
    args = parser.parse_args()
    action = build_ext_inputs if args.action == "build" else verify_ext_inputs
    try:
        manifest = action(
            args.arm, args.parent_inputs, args.child_config, args.child_cells, args.output,
            root=args.root, parent_static=args.parent_static, depth_series=args.depth_series,
        )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.error(str(exc))
    print(f"{manifest['series_id']}: {args.action} OK ({len(manifest['artifacts'])} artifacts)")


if __name__ == "__main__":
    main()
