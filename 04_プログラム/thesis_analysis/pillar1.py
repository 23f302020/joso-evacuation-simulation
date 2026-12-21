"""柱①（Type4 の逃げ遅れ）の1試行ぶんの値（PAP v2「Type4 と分母」）。

PAP v2 の定義：
- 主指標＝Type4 のうち、18:50 の時点で「避難所に入った」でも「域外へ出た」でもない人数と割合。
- 分母はその人口水準の Type4 全員で固定（開始前に避難した人も分母に残す）。
- 報告は4区分：避難所に入った／域外へ出た／開始前に避難済み／逃げ遅れ。
person_results.csv の status との対応は、fa060c9 の `jdrt_v2_policy.primary_outcome`
（admitted・boundary_exit・evacuated_before_start 以外はすべて left_behind）と同じ。
scripts/ を import せず、同じ規則をここに書く（実行中の作業ツリーの版に依存しないため）。
"""
from __future__ import annotations

import csv
import math
from collections import Counter
from pathlib import Path

from .readonly import open_text

ADMITTED, EXITED, BEFORE_START, LEFT_BEHIND = 'admitted', 'boundary_exit', 'evacuated_before_start', 'left_behind'
CLASSES = (ADMITTED, EXITED, BEFORE_START, LEFT_BEHIND)


def outcome(status: str) -> str:
    return status if status in (ADMITTED, EXITED, BEFORE_START) else LEFT_BEHIND


def type4_summary(person_results: Path, person_type: str = 'type4') -> dict:
    counts: Counter = Counter()
    with open_text(person_results) as stream:
        for row in csv.DictReader(stream):
            if row['person_type'] == person_type:
                counts[outcome(row['status'])] += 1
    return summarize(counts)


def summarize(counts: Counter) -> dict:
    denominator = sum(counts.values())
    out = {'type4_denominator': denominator}
    for name in CLASSES:
        out[f'type4_{name}_count'] = counts.get(name, 0)
        out[f'type4_{name}_rate'] = counts.get(name, 0) / denominator if denominator else math.nan
    # 域外退出を除いた見方（事前記録 §2.6）：分母に残し、避難できた人に数えない。参考列で、判定には使わない
    not_counted = counts.get(LEFT_BEHIND, 0) + counts.get(EXITED, 0)
    out['type4_left_behind_or_exit_count'] = not_counted
    out['type4_left_behind_or_exit_rate'] = not_counted / denominator if denominator else math.nan
    return out


def manifest_crosscheck(summary: dict, manifest: dict) -> str:
    """manifest.summary.type4_outcomes（v2 だけにある）と数え直した値を照らす。無ければ 'not_available'。"""
    recorded = (manifest.get('summary') or {}).get('type4_outcomes')
    if recorded is None:
        return 'not_available'
    same = all(int(recorded.get(name, 0)) == summary[f'type4_{name}_count'] for name in CLASSES)
    same = same and int(manifest['summary'].get('type4_denominator', -1)) == summary['type4_denominator']
    return 'match' if same else 'MISMATCH'
