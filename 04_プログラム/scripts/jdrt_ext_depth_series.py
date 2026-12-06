"""Build and verify the provisional EX-02 road depth series."""

import argparse
import csv
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta
import hashlib
import json
import math
from pathlib import Path
import shutil
import tempfile

import h5py
import numpy as np


HDF_PREFIX = "Results/Unsteady/Output/Output Blocks/Base Output/Unsteady Time Series/"
WATER_SURFACE = HDF_PREFIX + "2D Flow Areas/Joso Area/Water Surface"
TIME_STAMP = HDF_PREFIX + "Time Date Stamp"
CSV_NAME = "edge_depth_series.csv"
MANIFEST_NAME = "manifest.json"
DEPTH_ABS_TOL_M = 1e-9
STATUS = {
    "status": "PROVISIONAL_STATIC_INPUT",
    "technical_ready": False,
    "research_adoption_permitted": False,
}
MODE_THRESHOLDS = {
    "passenger": "vehicle_depth_m",
    "pedestrian": "pedestrian_depth_m",
}


def _paths(root, inputs, hdf, config, output):
    root = Path(root).resolve()
    inputs = (root / inputs).resolve()
    files = [
        (inputs / "road_samples.npz").resolve(),
        (inputs / "hazard.csv").resolve(),
        (root / hdf).resolve(),
        (root / config).resolve(),
        Path(__file__).resolve(),
    ]
    for path in files:
        _relative(path, root)
    return root, files, (root / output).resolve()


def _relative(path, root):
    if not path.is_relative_to(root):
        raise ValueError(f"Source must be within root: {path}")
    relative = path.relative_to(root).as_posix()
    if relative == "." or "\\" in relative or ":" in relative:
        raise ValueError(f"Invalid relative POSIX source path: {relative}")
    return relative


def _sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _source_hashes(root, files):
    return {_relative(path, root): _sha256(path) for path in files}


def _read_hazard(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    keys = [(row["edge_id"], row["mode"]) for row in rows]
    if len(keys) != len(set(keys)):
        raise ValueError("Duplicate edge and mode in hazard.csv")
    return rows


def _time_columns(seconds):
    return [f"t{second}" for second in seconds]


@contextmanager
def _temporary_directory(parent):
    # A normal mkdir inherits the parent ACL on Windows, unlike the 0o700
    # mkdir used by TemporaryDirectory on Python 3.13.
    with tempfile.NamedTemporaryFile(dir=parent, prefix=".depth-") as reservation:
        directory = Path(reservation.name + ".d")
    directory.mkdir()
    failure = None
    try:
        yield directory
    except BaseException as error:
        failure = error
        raise
    finally:
        try:
            if directory.exists():
                shutil.rmtree(directory)
        except OSError as error:
            if failure is None:
                raise
            failure.add_note(f"Could not remove temporary directory {directory}: {error}")


def _depth_series(samples_path, hdf_path, config, hazard):
    with np.load(samples_path, allow_pickle=False) as samples:
        edges, modes, cells, elevations, valid, native_sec = (
            samples[key]
            for key in ("edge_id", "mode", "cell_id", "elevation_m", "valid", "native_sec")
        )

    start = datetime.fromisoformat(config["simulation"]["start_jst"]).replace(tzinfo=None)
    duration = config["simulation"]["duration_sec"]
    end = start + timedelta(seconds=duration)
    with h5py.File(hdf_path, "r") as source:
        dates = [
            datetime.strptime(stamp.decode(), "%d%b%Y %H:%M:%S")
            for stamp in source[TIME_STAMP][:]
        ]
        time_ix = [i for i, date in enumerate(dates) if start <= date <= end]
        seconds = np.array([int((dates[i] - start).total_seconds()) for i in time_ix])
        if (
            not len(seconds)
            or seconds[0] != 0
            or seconds[-1] != duration
            or np.any(np.diff(seconds) <= 0)
            or not np.array_equal(seconds, native_sec)
        ):
            raise ValueError("HDF times differ from the expected native simulation times")
        wse = source[WATER_SURFACE][time_ix, :]

    bad_edges = set(edges[~valid])
    registered = {(row["edge_id"], row["mode"]) for row in hazard}
    if any(edge in bad_edges for edge, _ in registered):
        raise ValueError("hazard.csv registers an edge with an invalid road sample")
    groups = defaultdict(list)
    for i, key in enumerate(zip(edges, modes)):
        if key in registered:
            groups[key].append(i)

    yield _time_columns(seconds)
    for row in hazard:
        key = row["edge_id"], row["mode"]
        indexes = groups[key]
        if not indexes or len(indexes) != int(row["sample_count"]):
            raise ValueError(f"Road sample count differs from hazard.csv for {key}")
        cell_ids = cells[indexes]
        if np.any(cell_ids < 0) or np.any(cell_ids >= wse.shape[1]):
            raise ValueError(f"Hydraulic cell out of range for {key}")
        depth = np.maximum(wse[:, cell_ids] - elevations[indexes], 0).max(axis=1)
        yield [*key, *depth.tolist()]


def build_depth_series(root, inputs, hdf, config, output):
    """Write a verified dataset to a new directory under root/out and return its manifest."""
    requested = Path(root) / output
    root, files, destination = _paths(root, inputs, hdf, config, output)
    out = root / "out"
    if out.resolve() != out or out not in destination.parents:
        raise ValueError("Output must be a new directory within root/out")
    if destination.exists() or requested.is_symlink():
        raise FileExistsError(destination)

    source_hashes = _source_hashes(root, files)
    samples_path, hazard_path, hdf_path, config_path, _ = files
    settings = json.loads(config_path.read_text(encoding="utf-8"))
    hazard = _read_hazard(hazard_path)
    series = _depth_series(samples_path, hdf_path, settings, hazard)
    columns = next(series)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with _temporary_directory(destination.parent) as staged:
        csv_path = staged / CSV_NAME
        with csv_path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["edge_id", "mode", *columns])
            writer.writerows(series)
        manifest = {
            **STATUS,
            "source_sha256": source_hashes,
            "artifacts": {CSV_NAME: _sha256(csv_path)},
            "time_columns": columns,
            "row_count": len(hazard),
        }
        (staged / MANIFEST_NAME).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        verify_depth_series(root, inputs, hdf, config, staged)
        if destination.exists() or requested.is_symlink():
            raise FileExistsError(destination)
        staged.rename(destination)
    return manifest


def verify_depth_series(root, inputs, hdf, config, output):
    """Check provenance and compare CSV data with HDF and hazard.csv."""
    root, files, output = _paths(root, inputs, hdf, config, output)
    samples_path, hazard_path, hdf_path, config_path, _ = files
    manifest = json.loads((output / MANIFEST_NAME).read_text(encoding="utf-8"))
    if manifest.keys() - (STATUS.keys() | {"source_sha256", "artifacts", "time_columns", "row_count"}):
        raise ValueError("Unknown manifest keys")
    if manifest.get("source_sha256") != _source_hashes(root, files):
        raise ValueError("Manifest source paths or SHA-256 values differ from expected inputs")
    if (
        manifest.get("status") != STATUS["status"]
        or manifest.get("technical_ready") is not False
        or manifest.get("research_adoption_permitted") is not False
    ):
        raise ValueError("Invalid manifest status")

    hazard = _read_hazard(hazard_path)
    settings = json.loads(config_path.read_text(encoding="utf-8"))
    thresholds = {
        mode: settings["hazard"][field] for mode, field in MODE_THRESHOLDS.items()
    }
    seconds, expected_depths = _recompute_depths(samples_path, hdf_path, settings, hazard)
    columns = _time_columns(seconds)
    if manifest.get("time_columns") != columns or manifest.get("row_count") != len(hazard):
        raise ValueError("Manifest time columns or row count differ from expected values")

    max_initial_diff = max_depth_diff = 0.0
    closed_count = 0
    csv_path = output / CSV_NAME
    with csv_path.open(encoding="utf-8", newline="") as stream:
        reader = csv.reader(stream)
        if next(reader, None) != ["edge_id", "mode", *columns]:
            raise ValueError("Unexpected depth CSV header")
        for registered, expected in zip(hazard, expected_depths):
            edge, mode = registered["edge_id"], registered["mode"]
            if float(registered["threshold_m"]) != thresholds[mode]:
                raise ValueError(f"Hazard threshold differs from config for {(edge, mode)}")
            row = next(reader, [])
            if len(row) != len(columns) + 2 or row[:2] != [edge, mode]:
                raise ValueError(f"Unexpected or missing depth CSV row for {(edge, mode)}")
            depths = [float(value) for value in row[2:]]
            if any(not math.isfinite(depth) or depth < 0 for depth in depths):
                raise ValueError(f"Invalid depth for {(edge, mode)}")
            closure = next(
                (second for second, depth in zip(seconds, depths) if depth >= thresholds[mode]),
                None,
            )
            expected_closure = (
                int(registered["closure_sec"]) if registered["closure_sec"] else None
            )
            if closure != expected_closure:
                raise ValueError(f"Closure time differs for {(edge, mode)}")
            closed_count += closure is not None
            initial = float(registered["initial_depth_m"])
            peak = float(registered["max_depth_m"])
            if not math.isclose(depths[0], initial, rel_tol=0, abs_tol=DEPTH_ABS_TOL_M):
                raise ValueError(f"Initial depth differs for {(edge, mode)}")
            if not math.isclose(max(depths), peak, rel_tol=0, abs_tol=DEPTH_ABS_TOL_M):
                raise ValueError(f"Maximum depth differs for {(edge, mode)}")
            max_initial_diff = max(max_initial_diff, abs(depths[0] - initial))
            max_depth_diff = max(max_depth_diff, abs(max(depths) - peak))
            for column, actual, recomputed in zip(columns, depths, expected.tolist()):
                if repr(actual) != repr(recomputed):
                    raise ValueError(f"Recomputed depth differs for {(edge, mode)} at {column}")
        if next(reader, None) is not None:
            raise ValueError("Unexpected extra depth CSV row")

    if manifest.get("artifacts") != {CSV_NAME: _sha256(csv_path)}:
        raise ValueError("Manifest depth CSV SHA-256 differs from file")
    return {
        "row_count": len(hazard),
        "closure_matches": len(hazard),
        "closed_count": closed_count,
        "depth_values_matched": len(hazard) * len(seconds),
        "max_initial_diff_m": max_initial_diff,
        "max_depth_diff_m": max_depth_diff,
    }


def _recompute_depths(samples_path, hdf_path, settings, hazard):
    row_indexes = {(row["edge_id"], row["mode"]): index for index, row in enumerate(hazard)}
    with np.load(samples_path, allow_pickle=False) as samples:
        edges, modes, valid = samples["edge_id"], samples["mode"], samples["valid"]
        invalid_edges = set(edges[~valid])
        if any(edge in invalid_edges for edge, _ in row_indexes):
            raise ValueError("hazard.csv registers an edge with an invalid road sample")
        sample_rows = np.array(
            [row_indexes.get(key, -1) for key in zip(edges, modes)], dtype=np.intp
        )
        included = valid & (sample_rows >= 0)
        groups = sample_rows[included]
        cells = samples["cell_id"][included]
        elevations = samples["elevation_m"][included]
        seconds = samples["native_sec"].tolist()

    counts = np.bincount(groups, minlength=len(hazard))
    for row, count in zip(hazard, counts):
        if count == 0 or count != int(row["sample_count"]):
            raise ValueError(f"Road sample count differs from hazard.csv for {(row['edge_id'], row['mode'])}")

    simulation = settings["simulation"]
    start = datetime.fromisoformat(simulation["start_jst"]).replace(tzinfo=None)
    duration = simulation["duration_sec"]
    with h5py.File(hdf_path, "r") as source:
        selected = []
        for index, stamp in enumerate(source[TIME_STAMP][:]):
            elapsed = (datetime.strptime(stamp.decode(), "%d%b%Y %H:%M:%S") - start).total_seconds()
            if 0 <= elapsed <= duration:
                selected.append((index, int(elapsed)))
        hdf_seconds = [second for _, second in selected]
        if (
            not hdf_seconds
            or hdf_seconds[0] != 0
            or hdf_seconds[-1] != duration
            or any(a >= b for a, b in zip(hdf_seconds, hdf_seconds[1:]))
            or hdf_seconds != seconds
        ):
            raise ValueError("HDF times differ from the expected native simulation times")

        water_surface = source[WATER_SURFACE]
        if np.any(cells < 0) or np.any(cells >= water_surface.shape[1]):
            raise ValueError("Hydraulic cell out of range")
        depths = np.zeros((len(hazard), len(seconds)))
        for column, (index, _) in enumerate(selected):
            water_levels = water_surface[index, :]
            sample_depths = np.maximum(water_levels[cells] - elevations, 0)
            np.maximum.at(depths[:, column], groups, sample_depths)
    return seconds, depths


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--inputs", type=Path, default=Path("spec/inputs"))
    parser.add_argument("--hdf", type=Path, default=Path("spec/hydraulic/Calibrated.hdf"))
    parser.add_argument(
        "--config", type=Path, default=Path("spec/jdrt_realtime_choice_corrected_v1.json")
    )
    parser.add_argument("--output", type=Path, default=Path("out/depth_series"))
    args = parser.parse_args()
    manifest = build_depth_series(args.root, args.inputs, args.hdf, args.config, args.output)
    print(f"Verified {manifest['row_count']} rows in {args.output}")


if __name__ == "__main__":
    main()
