"""PAP v2 の副指標のうち柱②以外（記述だけ。判定・順位には使わない）。

定義の正本：03_研究設計文書/jdrt/常総市JDRT_正規座標別系列_v2_副指標の集計定義_事前記録_20261227.md
"""
from __future__ import annotations

import csv
import math
from collections import Counter, defaultdict
from pathlib import Path

from .pillar1 import ADMITTED, BEFORE_START, CLASSES, EXITED, LEFT_BEHIND, outcome
from .readonly import open_text, read_json

GROUPS = {'type3': ('type3',), 'type4': ('type4',), 'all': None}


def _rows(path: Path) -> list[dict]:
    with open_text(path) as stream:
        return list(csv.DictReader(stream))


def nearest_rank(values: list[float], share: float) -> float:
    """小さい順に並べた ceil(share×n) 番目の値。補間しない（未完了＝無限大を混ぜられるように）。"""
    return sorted(values)[max(1, math.ceil(share * len(values))) - 1] if values else math.nan


def _finite(value: float) -> float | str:
    return value if math.isfinite(value) else ''


def completion_sec(person: dict) -> float:
    """12:50 からの秒。避難所は受け入れられた時刻、域外は出口に着いた時刻。それ以外は未完了（打切り）。"""
    if person['status'] == ADMITTED:
        return float(person['admitted_sec'])
    if person['status'] == EXITED:
        return float(person['arrival_sec'])
    return math.inf


def people_metrics(people: list[dict]) -> tuple[dict, list[dict]]:
    row, reasons = {}, []
    for group, types in GROUPS.items():
        part = [p for p in people if types is None or p['person_type'] in types]
        counts = Counter(outcome(p['status']) for p in part)
        row[f'{group}_denominator'] = len(part)
        for name in CLASSES:
            row[f'{group}_{name}_count'] = counts[name]
            row[f'{group}_{name}_rate'] = counts[name] / len(part) if part else ''
        times = [completion_sec(p) for p in part if p['status'] != BEFORE_START]
        row[f'{group}_completion_n'] = len(times)
        row[f'{group}_completion_censored'] = sum(math.isinf(t) for t in times)
        for label, share in (('median', .5), ('p90', .9)):  # 空欄＝その割合の人が18:50までに完了していない
            row[f'{group}_completion_{label}_sec'] = _finite(nearest_rank(times, share))
        left = Counter(p['status'] for p in part if outcome(p['status']) == LEFT_BEHIND)
        reasons += [{'kind': 'left_behind_status', 'group': group, 'reason': k, 'count': n}
                    for k, n in sorted(left.items())]
    return row, reasons


def _duration(prefix: str, values: list[float]) -> dict:
    if any(v < 0 for v in values):
        raise ValueError(f'{prefix} が負の人がいます')
    return {f'{prefix}_n': len(values), f'{prefix}_mean_sec': sum(values) / len(values) if values else '',
            f'{prefix}_median_sec': _finite(nearest_rank(values, .5)), f'{prefix}_max_sec': max(values, default='')}


def request_metrics(requests: list[dict]) -> tuple[dict, list[dict]]:
    boarded = [r for r in requests if r['boarded_sec'] != '']
    alighted = [r for r in boarded if r['alighted_sec'] != '']
    row = {'drt_requests': len(requests), 'drt_not_boarded': len(requests) - len(boarded),
           'drt_transported_people': len(alighted)}
    row |= _duration('drt_wait', [float(r['boarding_started_sec']) - float(r['received_sec']) for r in boarded])
    row |= _duration('drt_ride', [float(r['alighting_started_sec']) - float(r['boarded_sec']) for r in alighted])
    failed = Counter(r['cancel_reason'] or 'status:' + r['status'] for r in requests if r['alighted_sec'] == '')
    return row, [{'kind': 'drt_not_transported', 'group': 'request', 'reason': k, 'count': n}
                 for k, n in sorted(failed.items())]


def distance_metrics(vehicles: list[dict]) -> dict:
    drt = [v for v in vehicles if v['kind'] == 'drt']
    total = sum(float(v['observed_distance_m']) for v in drt)
    empty = sum(float(v['observed_empty_distance_m']) for v in drt)
    return {'drt_vehicles': len(drt), 'drt_distance_m': total, 'drt_empty_distance_m': empty,
            'drt_loaded_distance_m': total - empty, 'drt_empty_share': empty / total if total else ''}


def extract(run_dir: Path) -> tuple[dict, list[dict]]:
    manifest = read_json(run_dir / 'manifest.json')
    if manifest.get('status') != 'COMPLETED':
        raise ValueError(f'COMPLETED でない run です: {run_dir.name}')
    key = {'run_id': manifest['run_id'], 'setting': manifest['setting'], 'seed': int(manifest['seed'])}
    people, reasons = people_metrics(_rows(run_dir / 'person_results.csv'))
    requests, failed = request_metrics(_rows(run_dir / 'request_results.csv'))
    row = key | people | requests | distance_metrics(_rows(run_dir / 'vehicle_results.csv'))
    return row, [key | r for r in reasons + failed]


def by_setting(rows: list[dict], seeds: list[int]) -> list[dict]:
    """条件×指標の5 seed の平均・最小・最大。seed が欠ける条件は値を出さない（事前記録 §1-4）。"""
    groups = defaultdict(dict)
    for r in rows:
        if r['seed'] in groups[r['setting']]:
            raise ValueError(f'同じ条件・seed の run が2件以上あります: {r["setting"]} {r["seed"]}')
        groups[r['setting']][r['seed']] = r
    out = []
    for setting, runs in sorted(groups.items()):
        complete = set(runs) == set(seeds)
        for metric in (k for k in next(iter(runs.values())) if k not in ('run_id', 'setting', 'seed')):
            values = [r[metric] for r in runs.values() if r[metric] != '']
            usable = complete and len(values) == len(seeds)
            out.append({'setting': setting, 'metric': metric, 'seeds_with_value': len(values),
                        'state': 'ok' if usable else 'seed不足' if not complete else '値のないseedあり',
                        'mean': sum(values) / len(values) if usable else '',
                        'min': min(values) if usable else '', 'max': max(values) if usable else ''})
    return out
