"""EX-02 walking-speed factors and pedestrian edge depths."""

import csv
import math
from pathlib import Path


_STEP_SEC = 300
_GRID_SEC = range(0, 21600 + 1, _STEP_SEC)
_HEADER = ["edge_id", "mode", *(f"t{second}" for second in _GRID_SEC)]

# 浅井ほか (2009)、高齢男性の避難困難限界。M0=u²h/g+h²/2 に u=0 を代入する。
_DIFFICULT_EVACUATION_M0 = 0.200


def speed_factor(depth_m):
    """Return V(h) / V(0) for still water. The caller handles closure."""
    h_squared = max(depth_m, 0.0) ** 2
    return (0.48 * math.exp(-60 * h_squared) - 0.51 * h_squared + 0.72) / 1.20


def limit_depth_m():
    """Return the still-water depth at which evacuation becomes difficult."""
    return math.sqrt(2 * _DIFFICULT_EVACUATION_M0)


def speed_cap(base_mps, depth_m):
    """Scale the registered walking speed by the depth factor."""
    return base_mps * speed_factor(depth_m)


class DepthSeries:
    """Read pedestrian rows from the EX-02 edge_depth_series.csv grid."""

    def __init__(self, csv_path):
        self._depths = {}
        with Path(csv_path).open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.reader(stream, strict=True)
            if next(reader, None) != _HEADER:
                raise ValueError("Unexpected depth CSV header: expected edge_id, mode, t0, t300, ..., t21600")
            for row in reader:
                if len(row) != len(_HEADER) or not row[0].strip():
                    raise ValueError(f"Invalid depth CSV row at line {reader.line_num}")
                edge_id, mode, *values = row
                if mode != "pedestrian":
                    continue
                if edge_id in self._depths:
                    raise ValueError(f"Duplicate pedestrian edge {edge_id!r} at line {reader.line_num}")
                try:
                    depths = tuple(float(value) for value in values)
                except ValueError as error:
                    raise ValueError(f"Non-numeric depth for edge {edge_id!r} at line {reader.line_num}") from error
                if any(not math.isfinite(depth) for depth in depths):
                    raise ValueError(f"Non-finite depth for edge {edge_id!r} at line {reader.line_num}")
                self._depths[edge_id] = depths

    def depth(self, edge_id, t_sec):
        """Return the last sampled depth at or before t_sec, clamped at the ends."""
        clamped_sec = min(max(t_sec, _GRID_SEC[0]), _GRID_SEC[-1])
        return self._depths[edge_id][int(clamped_sec // _STEP_SEC)]

    def closure_time(self, edge_id, threshold_m):
        """Return the first grid time at or above the threshold, or None."""
        return next(
            (second for second, depth in zip(_GRID_SEC, self._depths[edge_id]) if depth >= threshold_m),
            None,
        )
