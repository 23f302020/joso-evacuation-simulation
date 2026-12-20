"""柱②（道路交通への影響）の1試行ぶんの値（事前記録 §2.1〜§2.4）。

対象の車（§2.2）：主＝自家用車 car ＋背景交通 background。DRT（drt）は別掲。歩行者は含めない。
車の種類は vehicle_results.csv の kind で決める（実装仕様 5.3「vehicle_results.csv の kind と結ぶのが確実」）。
"""
from __future__ import annotations

import csv
import json
import math
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree as ET

from .readonly import open_text

MAIN_KINDS = ('car', 'background')
DRT_KINDS = ('drt',)
DEPARTURE_REQUEST_EVENTS = ('private_departure_requested', 'background_departure_requested')
NOT_INSERTED_EVENT = 'background_not_inserted'


@dataclass(frozen=True)
class Trip:
    vehicle_id: str
    time_loss: float
    depart_delay: float
    arrival: float
    vaporized: str


def read_tripinfo(path: Path) -> list[Trip]:
    """tripinfo.xml の <tripinfo> 要素だけを読む（<personinfo> は歩行者なので読まない。§2.2）。"""
    trips = []
    with open(path, 'rb') as stream:  # 読取りのみ
        for _, element in ET.iterparse(stream, events=('end',)):
            if element.tag == 'tripinfo':
                a = element.attrib
                trips.append(Trip(a['id'], float(a['timeLoss']), float(a['departDelay']),
                                  float(a['arrival']), a.get('vaporized', '')))
            if element.tag in ('tripinfo', 'personinfo'):
                element.clear()
    return trips


def read_vehicle_kinds(path: Path) -> dict[str, str]:
    with open_text(path) as stream:
        return {row['vehicle_id']: row['kind'] for row in csv.DictReader(stream)}


def read_vehicle_events(path: Path) -> tuple[dict[str, float], set[str]]:
    """events.jsonl から、SUMO に入れた時刻（最初の出発要求）と、入れなかった背景車の ID を読む。"""
    requested: dict[str, float] = {}
    not_inserted: set[str] = set()
    with open_text(path) as stream:
        for line in stream:
            # 速さのため、関係する行だけ JSON として読む
            if '_departure_requested' not in line and NOT_INSERTED_EVENT not in line:
                continue
            record = json.loads(line)
            name = record.get('event')
            if name in DEPARTURE_REQUEST_EVENTS:
                requested.setdefault(record['vehicle_id'], float(record['time_sec']))
            elif name == NOT_INSERTED_EVENT:
                not_inserted.add(record['vehicle_id'])
    return requested, not_inserted


def timeloss_summary(trips: list[Trip], kinds: dict[str, str], wanted: tuple[str, ...],
                     requested: dict[str, float], not_inserted: set[str], end_sec: float) -> dict:
    """§2.3 の1〜5。

    - 総量：対象の車の tripinfo の timeLoss の合計（18:50 に走行中の arrival=-1 も、vaporized="traci" も含める）。
    - 1台あたり：総量 ÷ tripinfo に書かれた対象の車の台数（参考）。
    - departDelay：tripinfo の値の別合計（損失時間には含めない）。
    - 記録外（tripinfo に無い対象の車）：
        (a) 入場待ちのまま：出発要求（events.jsonl の *_departure_requested）があるのに tripinfo に無い車。
            待ち時間は end_sec − 出発要求の時刻 の合計（解釈。README「解釈を選んだ点」）。
        (b) background_not_inserted の背景車。
        その他：(a)(b) のどちらでもない車（例：経路が無く SUMO に入れなかった私有車）。事前記録 3' の
            2種に無いので、別の列にして数えるだけにする（判定には使わない）。
    """
    selected = [t for t in trips if kinds.get(t.vehicle_id) in wanted]
    in_trip = {t.vehicle_id for t in trips}
    total = sum(t.time_loss for t in selected)
    out = {
        'timeloss_total_s': total,
        'tripinfo_vehicles': len(selected),
        'timeloss_per_vehicle_s': total / len(selected) if selected else math.nan,
        'departdelay_total_s': sum(t.depart_delay for t in selected),
        'unfinished_arrival_minus1': sum(1 for t in selected if t.arrival == -1),
        'vaporized_traci': sum(1 for t in selected if t.vaporized == 'traci'),
    }
    pending, pending_wait, missing_bg, other = Counter(), 0.0, 0, Counter()
    for vid, kind in kinds.items():
        if kind not in wanted or vid in in_trip:
            continue
        if vid in requested:
            pending[kind] += 1
            pending_wait += end_sec - requested[vid]
        elif vid in not_inserted:
            missing_bg += 1
        else:
            other[kind] += 1
    for kind in wanted:
        out[f'unrecorded_pending_{kind}'] = pending[kind]
        out[f'unrecorded_other_{kind}'] = other[kind]
    out['unrecorded_pending_total'] = sum(pending.values())
    out['unrecorded_pending_wait_total_s'] = pending_wait
    out['unrecorded_background_not_inserted'] = missing_bg
    out['unrecorded_other_total'] = sum(other.values())
    return out


def halting_series(path: Path, columns: tuple[str, ...], mode_groups: dict[str, tuple[str, ...]],
                   chunksize: int = 2_000_000) -> dict[tuple[str, str], dict[float, int]]:
    """edge_observations.csv.gz の各時点で、mode の組ごとに全辺の値を合計する（§2.4 の1）。

    返り値：{(列名, 組の名前): {time_sec: 合計}}。対象 mode の行が無い時点も 0 として残す
    （ファイルに現れた時点はすべて残す。ファイルに無い時点は残さず、積分の側で欠けとして止める）。
    """
    import pandas as pd

    totals: dict[tuple[str, str], dict[float, int]] = {
        (c, g): defaultdict(int) for c in columns for g in mode_groups}
    with open(path, 'rb') as raw:  # 読取りのみ
        reader = pd.read_csv(raw, compression='gzip' if str(path).endswith('.gz') else None,
                             usecols=['time_sec', 'mode', *columns], chunksize=chunksize,
                             dtype={'mode': 'string'})
        for chunk in reader:
            times = [float(t) for t in chunk['time_sec'].unique()]
            for key in totals:
                for time in times:
                    totals[key][time] += 0
            for group, modes in mode_groups.items():
                part = chunk[chunk['mode'].isin(modes)]
                if part.empty:
                    continue
                sums = part.groupby('time_sec')[list(columns)].sum()
                for column in columns:
                    for time, value in sums[column].items():
                        totals[(column, group)][float(time)] += int(value)
    return {key: dict(value) for key, value in totals.items()}


def required_times(start_sec: float, step_sec: float, n_points: int) -> list[float]:
    return [start_sec + i * step_sec for i in range(n_points)]


def _check(series: dict[float, int], times: list[float]) -> None:
    missing = [t for t in times if t not in series]
    if missing:
        raise ValueError(f'観測時点が欠けています（{len(missing)}点、最初 {missing[0]}）')


def left_rectangle_integral(series: dict[float, int], start_sec: float, step_sec: float, n_points: int) -> float:
    """§2.4 の2：t = start, start+step, …（n_points 点）で「停止台数 × step」を足す（左端の長方形）。

    runV2 では t = 0, 60, …, 21,540 の360点。最終の 21,600秒の点は使わない。
    必要な点が欠けていれば止める（0 で補わない）。単位は台・秒。
    """
    times = required_times(start_sec, step_sec, n_points)
    _check(series, times)
    return float(sum(series[t] * step_sec for t in times))


def series_max(series: dict[float, int], start_sec: float, step_sec: float, n_points: int) -> int:
    """§2.1：最大同時停止台数。n_points 点（runV2 では 0〜21,600秒の361点）の中の最大値。"""
    times = required_times(start_sec, step_sec, n_points)
    _check(series, times)
    return max(series[t] for t in times)
