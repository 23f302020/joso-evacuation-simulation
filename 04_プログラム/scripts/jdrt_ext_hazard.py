"""Derive EX-02 pedestrian closures while preserving the registered CSV bytes."""

from codecs import BOM_UTF8
import math
from pathlib import Path
from scripts.jdrt_ext_depth_speed import DepthSeries, _STEP_SEC
from scripts.jdrt_ext_ready_dataset import _records, _unquote


HEADER = (
    b"edge_id,mode,closure_sec,lower_sec,upper_sec,initial_depth_m,max_depth_m,"
    b"sample_count,threshold_m"
).split(b",")


def derive_hazard(parent_hazard_csv, depth_series_csv, threshold_m_pedestrian):
    """Return the derived hazard CSV as bytes."""
    if (type(threshold_m_pedestrian) not in (float, int)
            or not 0 <= threshold_m_pedestrian < math.inf):
        raise ValueError("Pedestrian threshold must be a finite nonnegative number")

    depths = DepthSeries(depth_series_csv)
    parent = Path(parent_hazard_csv).read_bytes()
    bom = BOM_UTF8 if parent.startswith(BOM_UTF8) else b""
    rows = _records(parent[len(bom):])
    header, ending = next(rows, ([], b""))
    names = [_unquote(field) for field in header]
    if names != HEADER:
        raise ValueError("Unexpected hazard.csv header")
    result = bytearray(bom + b",".join(header) + ending)
    seen = set()
    pedestrians = set()
    for fields, ending in rows:
        if len(fields) != len(HEADER):
            raise ValueError("Malformed hazard.csv row")
        edge, mode = (_unquote(field).decode("utf-8") for field in fields[:2])
        key = edge, mode
        if not edge or mode not in ("pedestrian", "passenger") or key in seen:
            raise ValueError(f"Invalid or duplicate hazard row: {key}")
        seen.add(key)
        if mode == "pedestrian":
            pedestrians.add(edge)
            if edge not in depths._depths:
                raise ValueError(f"Missing pedestrian depth row: {edge}")
            closure = depths.closure_time(edge, threshold_m_pedestrian)
            times = ("", "", "") if closure is None else (
                str(closure), str(max(0, closure - _STEP_SEC)), str(closure),
            )
            for index, value in zip((2, 3, 4, 8), (*times, repr(float(threshold_m_pedestrian)))):
                token = value.encode("ascii")
                fields[index] = b'"' + token + b'"' if fields[index].startswith(b'"') else token
        result.extend(b",".join(fields) + ending)
    if pedestrians != depths._depths.keys():
        raise ValueError("Pedestrian edge coverage differs between hazard and depth CSV")
    return bytes(result)


def verify_hazard(parent_hazard_csv, depth_series_csv, threshold_m_pedestrian, hazard_csv):
    """Raise ValueError unless the child CSV matches the byte-preserving derivation."""
    expected = derive_hazard(parent_hazard_csv, depth_series_csv, threshold_m_pedestrian)
    if Path(hazard_csv).read_bytes() != expected:
        raise ValueError("Hazard CSV differs from the expected derivation")
