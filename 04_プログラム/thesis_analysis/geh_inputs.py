"""GEH 参考値（事前記録 §3）に渡す2つの表を、実験の入力フォルダから作る。run の出力は読まない。

- 観測台数の表：background_count_sites.csv（区間・方向→辺）と background_sampling/summary.json の fit（観測台数）。
- 背景車ごとの車種の対応表：実行器（jdrt_v2_executor）の車両 ID `background_<行>_<番号>` を同じ規則で作り直す。
  行＝開始時に入口か出口が閉じている行を除いた後の番号、番号＝その行の1時間の出発の中の番号。
  scripts/ は import せず同じ規則を書く。一致は tests と、実行器の関数との照合（README）で確かめた。
"""
from __future__ import annotations

import csv
import math
from fractions import Fraction
from pathlib import Path

from .readonly import open_text, read_json


def _rows(path: Path) -> list[dict]:
    with open_text(path) as stream:
        return list(csv.DictReader(stream))


def start_closed_edges(hazard: list[dict], admin: list[dict], version: str) -> set[str]:
    """開始時（closure_sec ≤ 0）に車が通れない辺。浸水と、その版の行政の通行止め。"""
    closed = {r['edge_id'] for r in hazard
              if r['mode'] == 'passenger' and r['closure_sec'] != '' and int(r['closure_sec']) <= 0}
    return closed | {r['edge_id'] for r in admin
                     if r['version'] == version and r['mode'] == 'passenger' and int(r['closure_sec']) <= 0}


def scale_counts(counts: list[int], factor: str) -> list[int]:
    """合計を四捨五入し、端数の大きい順（同じなら行の順）に1台ずつ配る。"""
    exact = [Fraction(c) * Fraction(factor) for c in counts]
    floors = [math.floor(x) for x in exact]
    target = math.floor(sum(exact, Fraction(0)) + Fraction(1, 2))
    order = sorted(range(len(counts)), key=lambda i: (-(exact[i] - floors[i]), i))
    extra = set(order[:target - sum(floors)])
    return [n + (i in extra) for i, n in enumerate(floors)]


def class_map(folder: Path, closure_version: str, factor: str, end_sec: int) -> list[dict]:
    closed = start_closed_edges(_rows(folder / 'hazard.csv'), _rows(folder / 'admin_closures.csv'), closure_version)
    kept = [r for r in _rows(folder / 'background_routes.csv')
            if r['entry_edge'] not in closed and r['exit_edge'] not in closed]
    hours: dict[int, list[int]] = {}
    for index, row in enumerate(kept):
        hours.setdefault(int(row['hour_start_sec']), []).append(index)
    out = []
    scaled = {}
    for indices in hours.values():
        scaled.update(zip(indices, scale_counts([int(kept[i]['count']) for i in indices], factor)))
    for index, row in enumerate(kept):
        hour, n = int(row['hour_start_sec']), scaled[index]
        departures = [hour + 3600 * (2 * i + 1) / (2 * n) for i in range(n)]
        for trip, _ in enumerate(t for t in departures if 0 <= t < end_sec):
            out.append({'vehicle_id': f'background_{index}_{trip}', 'class_id': row['class_id']})
    return out


def observed_rows(folder: Path, closure_version: str, factor: str, end_sec: int) -> tuple[list[dict], list[dict]]:
    """（丸1時間の行, 除いた行）。除くのは、シミュレーションの時間に一部しか入らない時台だけ。

    observed は観測台数のまま。observed_scaled は水準の係数を掛けた台数（run に入れる量の目標）で、並べて示す。
    観測区間の辺が開始時に閉じている行も除かず、closed_at_start で分かるようにする。
    """
    closed = start_closed_edges(_rows(folder / 'hazard.csv'), _rows(folder / 'admin_closures.csv'), closure_version)
    summary = read_json(folder / 'background_sampling' / 'summary.json')
    full, partial = [], []
    for class_id, block in sorted(summary['classes'].items()):
        for r in block['fit']:
            begin, end = int(r['begin_sec']), int(r['begin_sec']) + 3600
            row = {'edge_id': r['edge_id'], 'begin_sec': begin, 'end_sec': end, 'class_id': class_id,
                   'observed': r['observed'], 'observed_scaled': float(Fraction(r['observed']) * Fraction(factor)),
                   'unit': r['unit'], 'census_direction': r['census_direction'],
                   'closed_at_start': int(r['edge_id'] in closed)}
            (full if begin >= 0 and end <= end_sec else partial).append(row)
    return full, partial
