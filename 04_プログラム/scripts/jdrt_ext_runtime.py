"""Verify offline extension inputs and bind them to the corrected runtime."""

import hashlib
from pathlib import Path

from scripts import jdrt_corrected_runtime as corrected
from scripts.jdrt_corrected_runtime import (
    SeriesBinding, output_directory, require_execution_authorization, select_cell,
)
from scripts.jdrt_ext_cells import verify_cells
from scripts.jdrt_ext_inputs import (
    CONTRACTS, DEPTH_CSV, DEPTH_MANIFEST, MANIFEST, READY_ARMS,
    _inventory, _json, _reference, _relative, _root_path, _sha,
)
from scripts.jdrt_ext_params import ARM_OVERRIDES, verify_derived


EXT_IMPLEMENTATION = (
    "04_プログラム/scripts/jdrt_ext_runtime.py",
    "04_プログラム/scripts/jdrt_ext_params.py",
    "04_プログラム/scripts/jdrt_ext_cells.py",
    "04_プログラム/scripts/jdrt_ext_inputs.py",
    "04_プログラム/scripts/jdrt_ext_hazard.py",
    "04_プログラム/scripts/jdrt_ext_depth_series.py",
    "04_プログラム/scripts/jdrt_ext_depth_speed.py",
    "04_プログラム/scripts/jdrt_ext_ready_dataset.py",
)

_PARENT_METADATA = ("counts", "depot_edge", "depot_source_paths")
_OTHER_PARENT_METADATA = (
    "people", "origins",
    "population_counts", "facilities", "boundary_exits", "static_walk_alias",
)
_ARTIFACT_HASH_SETS = ("physical_artifacts_sha256", "fixed_artifacts")


def _read_bound(path):
    data = path.read_bytes()
    return _json(data), hashlib.sha256(data).hexdigest()


def _verify_artifacts(root, arm, cfg, manifest, parent_manifest, files):
    artifacts = manifest["artifacts"]
    parent_artifacts = parent_manifest["artifacts"]
    replacements = {"cells.json"}
    expected_files = set(parent_artifacts)
    receipts = manifest["derivation_receipts"]
    receipt_paths = set()
    if arm in READY_ARMS:
        replacements.update(f"common_realization_seed{seed}.csv" for seed in cfg["seeds"])
        ref = cfg["static_registration"]["manifest"]
        receipt = _root_path(root, ref["path"])
        corrected.check(receipts == {"ready": ref} and _reference(root, receipt) == ref,
                        "Ready derivation receipt differs")
        receipt_paths.add(ref["path"])
    elif arm == "depth":
        expected_files.update((DEPTH_CSV, DEPTH_MANIFEST))
        replacements.update(("hazard.csv", DEPTH_CSV, DEPTH_MANIFEST))
        ref = receipts.get("depth", {})
        corrected.check(receipts.keys() == {"depth"} and ref.keys() == {"path", "sha256"},
                        "Depth derivation receipt differs")
        receipt = _root_path(root, ref["path"])
        corrected.check(receipt.name == MANIFEST and ref["sha256"] == artifacts.get(DEPTH_MANIFEST),
                        "Depth derivation receipt differs from the copied manifest")
    else:
        corrected.check(receipts == {}, "Unexpected derivation receipts")

    corrected.check(artifacts.keys() == expected_files and files.keys() == expected_files | {MANIFEST},
                    "Child input artifact set differs")
    copied = expected_files - replacements
    corrected.check(manifest["copied_from_parent"] == sorted(copied)
                    and manifest["changed_artifacts"] == {name: artifacts[name] for name in replacements},
                    "Child artifact provenance differs")
    for name in copied:
        corrected.check(artifacts[name] == parent_artifacts[name], f"Copied parent SHA differs: {name}")
    for key in _ARTIFACT_HASH_SETS:
        if key in parent_manifest:
            corrected.check(manifest.get(key) == {name: artifacts[name] for name in parent_manifest[key]},
                            f"Child {key} differs")
        else:
            corrected.check(key not in manifest, f"Unexpected child {key}")
    for name, digest in artifacts.items():
        corrected.check(_sha(files[name]) == digest, f"Child artifact SHA differs: {name}")
    return receipt_paths


def load_ext_binding(arm, *, root=None, parent_binding=None, parent_loader=None):
    """Read and verify one arm's inputs, returning a corrected SeriesBinding."""
    corrected.check(isinstance(arm, str) and arm in ARM_OVERRIDES, f"Unsupported extension arm: {arm!r}")
    root = Path(corrected.ROOT if root is None else root).resolve()
    parameter_name = f"04_プログラム/config/jdrt_ext_v1_{arm}.json"
    parameter_path = _root_path(root, parameter_name)
    cfg, parameter_sha = _read_bound(parameter_path)

    if parent_binding is None:
        parent_binding = (corrected.load_binding if parent_loader is None else parent_loader)()
    parent_path = _root_path(root, _relative(root, parent_binding.parameter_path))
    parent_inputs = _root_path(root, _relative(root, parent_binding.inputs))
    parent_manifest_path = _root_path(root, _relative(root, parent_inputs / MANIFEST))
    corrected.check(parameter_path != parent_path, "Child configuration points to the parent configuration")
    parent_cfg, parent_sha = _read_bound(parent_path)
    verify_derived(parent_cfg, cfg, arm=arm, require_distinct_identity=True)

    workspace = _root_path(root, cfg["workspace"])
    inputs = _root_path(root, f"{cfg['workspace']}/{cfg['input_directory']}")
    records = _root_path(root, cfg["record_directory"])
    for child in (workspace, records):
        corrected.check(all(not child.is_relative_to(parent) and not parent.is_relative_to(child)
                            for parent in (parent_binding.workspace, parent_inputs, parent_binding.records)),
                        "Child workspace or records overlap the parent binding")

    files = _inventory(inputs)
    corrected.check(MANIFEST in files, "Child input manifest is missing")
    manifest, manifest_sha = _read_bound(files[MANIFEST])
    parent_manifest, parent_manifest_sha = _read_bound(parent_manifest_path)
    parent_manifest_name = _relative(root, parent_manifest_path)
    parent_name = _relative(root, parent_path)
    corrected.check(parent_sha == parent_binding.parameter_sha256
                    and parent_manifest_sha == parent_binding.input_manifest_sha256
                    and manifest["parent_binding"] == {
                        "config": {"path": parent_name, "sha256": parent_sha},
                        "input_manifest": {"path": parent_manifest_name, "sha256": parent_manifest_sha},
                    }, "Child parent_binding paths or SHAs differ")

    for key in (*CONTRACTS, "series_id", "registration_id", "extension_family", "arm", "static_registration"):
        corrected.check(manifest[key] == cfg[key], f"Child manifest differs from configuration: {key}")
    corrected.check(manifest["status"] == "PREPARED_OFFLINE"
                    and manifest["technical_ready"] is False
                    and manifest["research_adoption_permitted"] is False, "Invalid child offline status")
    for key in (*_PARENT_METADATA, *(key for key in _OTHER_PARENT_METADATA if key in parent_manifest)):
        corrected.check(manifest[key] == parent_manifest[key], f"Child manifest differs from parent: {key}")
    corrected.check(manifest["historical_config"] == cfg["execution"]["reference_config"],
                    "Child historical_config differs")

    cells, cells_sha = _read_bound(_root_path(root, cfg["cell_file"]))
    ext_implementation = {name: _sha(_root_path(root, name)) for name in EXT_IMPLEMENTATION}
    sources = {
        parameter_name: parameter_sha,
        cfg["cell_file"]: cells_sha,
        parent_name: parent_sha,
        **ext_implementation,
    }
    corrected.check(manifest["source_sha256"] == sources, "Child source SHA-256 map differs")
    receipt_paths = _verify_artifacts(root, arm, cfg, manifest, parent_manifest, files)
    corrected.check(type(manifest["registered_cells"]) is int and manifest["registered_cells"] == len(cells)
                    and manifest["artifacts"]["cells.json"] == cells_sha, "Child input cells differ from registry")
    parent_cells, parent_cells_sha = _read_bound(_root_path(root, _relative(root, parent_inputs / "cells.json")))
    corrected.check(parent_cells_sha == parent_manifest["artifacts"]["cells.json"], "Parent input cells SHA differs")
    verify_cells(arm, cells, parent_cells)

    implementation = {**parent_binding.implementation, **ext_implementation}
    parameters = dict(cfg, cells=cells, execution=dict(cfg["execution"], implementation_files=list(implementation)))
    return SeriesBinding(
        parameter_path, workspace, inputs, records, parameters, manifest, implementation,
        frozenset(sources.keys() | implementation.keys() | {parent_manifest_name} | receipt_paths),
        parameter_sha, manifest_sha,
    )


def parent_sha_set(root=None):
    """Read the SHAs of the parent registration and implementation files."""
    from scripts.jdrt_corrected_technical import EXTENSION

    root = Path(corrected.ROOT if root is None else root).resolve()
    cfg = _json(_root_path(root, corrected.CONFIG).read_bytes())
    names = (*corrected.IMPLEMENTATION, *EXTENSION, corrected.CONFIG, cfg["cell_file"])
    result = {name: _sha(_root_path(root, name)) for name in names}
    ledger = cfg["static_registration"]["ledger"]
    path = _root_path(root, ledger)
    if path.is_file():
        result[ledger] = _sha(path)
    return result
