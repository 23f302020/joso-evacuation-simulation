"""背景交通の再現の参考値（事前記録 §3）。合否・試行の除外には使わない（§3-4）。

通過台数（§3-3）：actor_observations.csv.gz（0.5秒ごとの車の位置）で、観測区間の辺に「新しく入った」車を
重複なく数える。
- 新しく入った＝その車の直前の行の road_id が別の値（交差点内部の辺 ':' を含む）か、その車の最初の行。
- 重複なく＝同じ車・同じ辺は1回だけ（最初に入った時刻の時台に数える）。
- 位置が無効な行（observation_kind が departure_pending・reentry_pending・missing）は、道路上にいないので
  使わない（その行で直前の辺も更新しない）。駐車中（parked）は辺の上にいるので使う。
- 時台は、観測台数の表の begin_sec ≤ 入った時刻 < end_sec（シミュレーションの時計の秒）。
GEH の式は入力作成時（fa060c9 `jdrt_v2_background.geh`）と同じ：sqrt(2(M−O)²/(M+O))、両方0なら0。
"""
from __future__ import annotations

import csv
import math
from collections import Counter
from pathlib import Path

from .readonly import open_text

OFFROAD = ('departure_pending', 'reentry_pending', 'missing')


def geh(observed: float, modelled: float) -> float:
    total = observed + modelled
    return 0. if total == 0 else math.sqrt(2 * (modelled - observed) ** 2 / total)


def count_entries(path: Path, edges: set[str], kind: str,
                  chunksize: int = 2_000_000) -> dict[tuple[str, str], float]:
    """{(actor_id, edge_id): 最初に入った時刻}。"""
    import pandas as pd

    last_road: dict[str, str] = {}
    first_entry: dict[tuple[str, str], float] = {}
    with open(path, 'rb') as raw:  # 読取りのみ
        reader = pd.read_csv(raw, compression='gzip' if str(path).endswith('.gz') else None,
                             usecols=['time_sec', 'actor_id', 'kind', 'road_id', 'observation_kind'],
                             chunksize=chunksize, dtype=str, keep_default_na=False)
        for chunk in reader:
            part = chunk[(chunk['kind'] == kind) & (~chunk['observation_kind'].isin(OFFROAD))]
            if part.empty:
                continue
            prev = part.groupby('actor_id', sort=False)['road_id'].shift()
            carried = part['actor_id'].map(last_road)
            prev = prev.where(prev.notna(), carried)
            entered = part[part['road_id'].isin(edges) & (part['road_id'] != prev)]
            for actor, road, time in zip(entered['actor_id'], entered['road_id'], entered['time_sec']):
                first_entry.setdefault((actor, road), float(time))
            last_road.update(part.groupby('actor_id', sort=False)['road_id'].last().to_dict())
    return first_entry


def read_observed(path: Path) -> list[dict]:
    with open_text(path) as stream:
        rows = list(csv.DictReader(stream))
    for row in rows:
        row['begin_sec'], row['end_sec'] = float(row['begin_sec']), float(row['end_sec'])
        row['observed'] = float(row['observed'])
        if row.get('observed_scaled'):
            row['observed_scaled'] = float(row['observed_scaled'])
        row['class_id'] = row.get('class_id', '') or ''
    return rows


def read_class_map(path: Path | None) -> dict[str, str] | None:
    if path is None:
        return None
    with open_text(path) as stream:
        return {row['vehicle_id']: row['class_id'] for row in csv.DictReader(stream)}


def geh_rows(observed: list[dict], entries: dict[tuple[str, str], float],
             class_map: dict[str, str] | None) -> list[dict]:
    """観測の各行（区間×時台［×車種］）に run の通過台数と GEH を付ける。

    観測に車種（class_id）があるのに車ごとの車種の対応表が無いときは止める（車種を合算して比べる、などの
    読み替えはしない）。
    """
    if any(r['class_id'] for r in observed) and class_map is None:
        raise ValueError('観測台数に車種があります。車ごとの車種の対応表（--class-map）が要ります')
    unknown = {actor for actor, _ in entries} - set(class_map) if class_map is not None else set()
    if unknown:
        raise ValueError(f'車種の対応表に無い車があります: {sorted(unknown)[:5]}')
    passages: Counter = Counter()
    for (actor, edge), time in entries.items():
        for index, r in enumerate(observed):
            if r['edge_id'] == edge and r['begin_sec'] <= time < r['end_sec']:
                if r['class_id'] and class_map.get(actor) != r['class_id']:
                    continue
                passages[index] += 1
    return [{'edge_id': r['edge_id'], 'begin_sec': r['begin_sec'], 'end_sec': r['end_sec'],
             'class_id': r['class_id'], 'observed': r['observed'], 'run_passages': passages[i],
             'geh': geh(r['observed'], passages[i]),
             **({'observed_scaled': r['observed_scaled'], 'geh_scaled': geh(r['observed_scaled'], passages[i]),
                 'closed_at_start': r.get('closed_at_start', '')} if r.get('observed_scaled') is not None else {})}
            for i, r in enumerate(observed)]


def share_within(rows: list[dict], geh_max: float, column: str = 'geh') -> float:
    values = [r[column] for r in rows if column in r]
    return sum(v <= geh_max for v in values) / len(values) if values else math.nan
