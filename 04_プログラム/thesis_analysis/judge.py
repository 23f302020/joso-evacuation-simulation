"""判定規則（事前記録 §1）と柱②の判定（§2.5）。

- 差は同じ seed どうしの「対象 − 基準」（§1-1）。
- 5 seed すべてで符号が同じ → 一貫して増加／一貫して減少。差 0 の seed が1つでもあれば一貫ではない（§1-2）。
- 設定ファイルの seed がそろわない比較は「未判定」（§1-4）。値が欠けている（NaN）seed も、そろっていないとみなす。
- 「最も少ない条件」は5 seed 平均で示し、seed ごとの順位の入れ替わりの回数を併記（§1-3）。
- 有意性検定・信頼区間は出さない（§1-6）。
"""
from __future__ import annotations

import math
from statistics import mean

INCREASE, DECREASE, UNCLEAR, UNJUDGED = '一貫して増加', '一貫して減少', '判別できない', '未判定'
IMPROVED, WORSENED = '改善', '悪化'
BOTH, EVAC_ONLY, ROAD_ONLY, TRADEOFF, INSUFFICIENT = '両面の改善', '避難支援だけ', '道路交通だけ', '両立が難しい', '判断材料の不足'


def _value(values: dict, seed) -> float:
    v = values.get(seed)
    if v is None:
        return math.nan
    return float(v)


def seed_differences(target: dict, base: dict, seeds: list) -> list[tuple]:
    """[(seed, 対象の値, 基準の値, 差)]。どちらかが無ければ値は NaN。"""
    rows = []
    for seed in seeds:
        t, b = _value(target, seed), _value(base, seed)
        rows.append((seed, t, b, t - b))
    return rows


def consistency(diffs: list[float]) -> str:
    """§1-2。diffs は設定ファイルの全 seed ぶん。NaN があれば未判定。"""
    if not diffs or any(math.isnan(d) for d in diffs):
        return UNJUDGED
    if all(d > 0 for d in diffs):
        return INCREASE
    if all(d < 0 for d in diffs):
        return DECREASE
    return UNCLEAR  # 符号の混在、または差 0 の seed がある


def pillar2_verdict(timeloss_label: str, halting_label: str) -> str:
    """§2.5：両方が一貫して減少→改善、両方が一貫して増加→悪化、ほかは判別できない。

    片方でも未判定なら柱②も未判定（§1-4：そろう前に向きを結論しない）。
    """
    if UNJUDGED in (timeloss_label, halting_label):
        return UNJUDGED
    if timeloss_label == halting_label == DECREASE:
        return IMPROVED
    if timeloss_label == halting_label == INCREASE:
        return WORSENED
    return UNCLEAR


def pillar1_verdict(count_label: str) -> str:
    """§2.6：逃げ遅れ人数が一貫して減少→改善、一貫して増加→悪化、ほかは判別できない。"""
    if count_label == UNJUDGED:
        return UNJUDGED
    return {DECREASE: IMPROVED, INCREASE: WORSENED}.get(count_label, UNCLEAR)


def value_class(p1: str, p2: str) -> str:
    """§2.7：柱①・柱②の判定から5分類。片方でも未判定なら未判定。"""
    if UNJUDGED in (p1, p2):
        return UNJUDGED
    if p1 == IMPROVED and p2 == IMPROVED:
        return BOTH
    if (p1 == IMPROVED and p2 == WORSENED) or (p1 == WORSENED and p2 == IMPROVED):
        return TRADEOFF
    if p1 == IMPROVED:
        return EVAC_ONLY
    if p2 == IMPROVED:
        return ROAD_ONLY
    return INSUFFICIENT


def ranking(values: dict[str, dict], seeds: list) -> dict:
    """§1-3。values = {条件: {seed: 値}}。

    返り値：
      complete：全条件・全 seed の値があるか（無ければ以下は計算しない＝未判定）
      means：条件ごとの5 seed 平均
      mean_min：平均が最も少ない条件（同値なら複数）
      seed_ranks：{seed: {条件: 順位}}（小さい順、同値は同じ順位＝min 方式）
      swaps：seed ごとの最少の条件（同値なら集合）が、平均で最少の条件の集合と違う seed の数
    """
    conditions = list(values)
    complete = bool(conditions) and all(not math.isnan(_value(values[c], s)) for c in conditions for s in seeds)
    if not complete:
        return {'complete': False}
    means = {c: mean(_value(values[c], s) for s in seeds) for c in conditions}
    low = min(means.values())
    mean_min = sorted(c for c in conditions if means[c] == low)
    seed_ranks, swaps = {}, 0
    for s in seeds:
        row = {c: _value(values[c], s) for c in conditions}
        seed_ranks[s] = {c: 1 + sum(1 for o in conditions if row[o] < row[c]) for c in conditions}
        seed_low = min(row.values())
        if sorted(c for c in conditions if row[c] == seed_low) != mean_min:
            swaps += 1
    return {'complete': True, 'means': means, 'mean_min': mean_min, 'seed_ranks': seed_ranks, 'swaps': swaps}


def index_metrics(rows: list[dict], metric: str) -> dict[str, dict]:
    """run_metrics の行から {条件: {seed: 値}} を作る。同じ（条件, seed）が2件あれば止める。"""
    table: dict[str, dict] = {}
    for row in rows:
        cond, seed = row['setting'], int(row['seed'])
        if seed in table.setdefault(cond, {}):
            raise ValueError(f'同じ条件・seed の run が複数あります: {cond} seed {seed}')
        raw = row.get(metric, '')
        table[cond][seed] = float(raw) if raw not in ('', None) else math.nan
    return table


def judge(rows: list[dict], config: dict) -> dict[str, list[dict]]:
    """判定表を作る。返り値は CSV の名前 → 行のリスト。"""
    seeds = [int(s) for s in config['seeds']]
    metrics = config['metrics']
    judged = [m['column'] for m in metrics['judged']]
    reference = [m['column'] for m in metrics.get('reference', [])]
    tables = {m: index_metrics(rows, m) for m in judged + reference}
    diff_rows, judge_rows, p2_rows = [], [], []
    for comp in config['comparisons']:
        labels = {}
        for metric in judged + reference:
            target = tables[metric].get(comp['target'], {})
            base = tables[metric].get(comp['base'], {})
            diffs = seed_differences(target, base, seeds)
            for seed, t, b, d in diffs:
                diff_rows.append({'comparison': comp['id'], 'target': comp['target'], 'base': comp['base'],
                                  'metric': metric, 'seed': seed, 'target_value': t, 'base_value': b,
                                  'difference': d})
            values = [d for *_, d in diffs]
            label = consistency(values) if metric in judged else '参考（判定しない）'
            labels[metric] = label
            ok = not any(math.isnan(v) for v in values)
            judge_rows.append({
                'comparison': comp['id'], 'family': comp['family'], 'target': comp['target'],
                'base': comp['base'], 'metric': metric,
                'seeds_complete': ok, 'n_positive': sum(v > 0 for v in values if not math.isnan(v)),
                'n_negative': sum(v < 0 for v in values if not math.isnan(v)),
                'n_zero': sum(v == 0 for v in values if not math.isnan(v)),
                'judgement': label,
                'mean_difference': mean(values) if ok else math.nan,
                'mean_target': mean(_value(target, s) for s in seeds) if ok else math.nan,
                'mean_base': mean(_value(base, s) for s in seeds) if ok else math.nan,
                'reading_note': comp.get('reading_note', '')})
        p2 = config['pillar2_rule']
        p1_label = pillar1_verdict(labels[config['pillar1_rule']['count_column']]) if 'pillar1_rule' in config else ''
        p2_label = pillar2_verdict(labels[p2['timeloss_column']], labels[p2['halting_column']])
        p2_rows.append({'comparison': comp['id'], 'family': comp['family'], 'target': comp['target'],
                        'base': comp['base'],
                        'pillar1': p1_label,
                        'value_class': value_class(p1_label, p2_label) if p1_label else '',
                        'timeloss_judgement': labels[p2['timeloss_column']],
                        'halting_integral_judgement': labels[p2['halting_column']],
                        'pillar2': pillar2_verdict(labels[p2['timeloss_column']], labels[p2['halting_column']]),
                        'reading_note': comp.get('reading_note', '')})
    rank_rows, rank_seed_rows = [], []
    for group in config.get('rank_groups', []):
        for metric in judged:
            values = {c: tables[metric].get(c, {}) for c in group['conditions']}
            result = ranking(values, seeds)
            if not result['complete']:
                rank_rows.append({'group': group['id'], 'metric': metric, 'complete': False,
                                  'mean_min_conditions': UNJUDGED, 'rank_swaps': '', 'means': ''})
                continue
            rank_rows.append({'group': group['id'], 'metric': metric, 'complete': True,
                              'mean_min_conditions': ' '.join(result['mean_min']), 'rank_swaps': result['swaps'],
                              'means': ' '.join(f'{c}={result["means"][c]:.6g}' for c in group['conditions'])})
            for seed, ranks in result['seed_ranks'].items():
                for cond, rank in ranks.items():
                    rank_seed_rows.append({'group': group['id'], 'metric': metric, 'seed': seed,
                                           'condition': cond, 'rank': rank,
                                           'value': _value(values[cond], seed)})
    return {'seed_differences.csv': diff_rows, 'comparison_judgement.csv': judge_rows,
            'pillar2_judgement.csv': p2_rows, 'ranking_summary.csv': rank_rows,
            'ranking_by_seed.csv': rank_seed_rows}
