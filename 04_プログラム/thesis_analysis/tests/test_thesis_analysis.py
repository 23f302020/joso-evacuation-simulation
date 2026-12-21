"""thesis_analysis の単体テスト。期待値はすべて、ここで作る合成データから手計算できるものだけ。"""
from __future__ import annotations

import csv
import gzip
import json
import math
from pathlib import Path

import pytest

from thesis_analysis import geh, judge, pillar1, pillar2, run_metrics
from thesis_analysis.readonly import ensure_outside

SEEDS = [23423, 42, 1, 7, 101]


# ---------- 補助 ----------
def write_gz_csv(path: Path, header: list[str], rows: list[list]) -> None:
    with gzip.open(path, 'wt', encoding='utf-8', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(header)
        writer.writerows(rows)


def write_csv(path: Path, header: list[str], rows: list[list]) -> None:
    with open(path, 'w', encoding='utf-8', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(header)
        writer.writerows(rows)


EDGE_HEADER = ['time_sec', 'edge_id', 'mode', 'count', 'halting_count', 'traffic_halting_count']


def tripinfo_xml(trips: list[dict]) -> str:
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<tripinfos>']
    for t in trips:
        lines.append('<tripinfo id="{id}" depart="0" departDelay="{dd}" arrival="{arr}" duration="1" '
                     'routeLength="1" timeLoss="{tl}" vaporized="{vap}"/>'.format(**t))
    lines.append('<personinfo id="walker"><walk duration="5" timeLoss="999"/></personinfo>')
    lines.append('</tripinfos>')
    return '\n'.join(lines)


# ---------- 停止台数の時間積分（§2.4） ----------
def test_left_rectangle_uses_left_points_and_drops_last():
    series = {0.0: 1, 60.0: 2, 120.0: 4}
    # 2点（0, 60）だけを使う：(1 + 2) × 60 = 180。最後の点 120 の 4 は使わない
    assert pillar2.left_rectangle_integral(series, 0, 60, 2) == 180.0


def test_left_rectangle_missing_point_stops():
    with pytest.raises(ValueError):
        pillar2.left_rectangle_integral({0.0: 1, 120.0: 3}, 0, 60, 2)


def test_series_max_includes_last_point():
    series = {0.0: 1, 60.0: 2, 120.0: 4}
    assert pillar2.series_max(series, 0, 60, 3) == 4
    assert pillar2.series_max(series, 0, 60, 2) == 2


def test_halting_series_groups_modes_and_keeps_empty_times(tmp_path):
    path = tmp_path / 'edge_observations.csv.gz'
    write_gz_csv(path, EDGE_HEADER, [
        [0.0, 'e1', 'car', 2, 2, 1],
        [0.0, 'e2', 'background', 3, 3, 3],
        [0.0, 'e1', 'drt', 1, 1, 0],         # 駐車中の DRT：halting_count だけに入る
        [0.0, 'e1', 'walk', 5, 5, 5],        # 歩行者は数えない
        [60.0, 'e1', 'walk', 7, 7, 7],       # この時点には車の行が無い → 0
        [120.0, 'e1', 'car', 1, 1, 1],
    ])
    groups = {'main': ('car', 'background'), 'drt': ('drt',), 'main_with_drt': ('car', 'background', 'drt')}
    s = pillar2.halting_series(path, ('traffic_halting_count', 'halting_count'), groups, chunksize=2)
    assert s[('traffic_halting_count', 'main')] == {0.0: 4, 60.0: 0, 120.0: 1}
    assert s[('halting_count', 'main')] == {0.0: 5, 60.0: 0, 120.0: 1}
    assert s[('halting_count', 'main_with_drt')] == {0.0: 6, 60.0: 0, 120.0: 1}
    assert s[('traffic_halting_count', 'drt')] == {0.0: 0, 60.0: 0, 120.0: 0}


# ---------- 損失時間と記録外（§2.3） ----------
@pytest.fixture
def small_run(tmp_path):
    run = tmp_path / 'run_x'
    run.mkdir()
    trips = [
        dict(id='carA', tl=10, dd=2, arr=50, vap=''),
        dict(id='bgB', tl=5, dd=0, arr=-1, vap=''),        # 18:50 に走行中（arrival=-1）→ 含める
        dict(id='carC', tl=3, dd=1, arr=40, vap='traci'),  # 制御側が取り除いた → 含める
        dict(id='drtD', tl=100, dd=0, arr=-1, vap=''),     # DRT は別掲
    ]
    (run / 'tripinfo.xml').write_text(tripinfo_xml(trips), encoding='utf-8')
    write_csv(run / 'vehicle_results.csv', ['vehicle_id', 'kind', 'status'], [
        ['carA', 'car', 'arrived'], ['bgB', 'background', 'travelling'], ['carC', 'car', 'stranded'],
        ['drtD', 'drt', 'idle'],
        ['carE', 'car', 'pending'],         # (a) 入場待ちのまま
        ['bgF', 'background', 'stranded'],  # (b) background_not_inserted
        ['carG', 'car', 'stranded'],        # その他（経路が無く SUMO に入らなかった）
    ])
    events = [
        {'time_sec': 0.0, 'event': 'private_departure_requested', 'vehicle_id': 'carA'},
        {'time_sec': 0.0, 'event': 'background_departure_requested', 'vehicle_id': 'bgB'},
        {'time_sec': 0.0, 'event': 'private_departure_requested', 'vehicle_id': 'carC'},
        {'time_sec': 60.0, 'event': 'private_departure_requested', 'vehicle_id': 'carE'},
        {'time_sec': 30.0, 'event': 'background_not_inserted', 'vehicle_id': 'bgF', 'reason': 'no_open_path'},
        {'time_sec': 0.0, 'event': 'person_state', 'person_id': 'p1'},
    ]
    (run / 'events.jsonl').write_text('\n'.join(json.dumps(e) for e in events) + '\n', encoding='utf-8')
    write_gz_csv(run / 'edge_observations.csv.gz', EDGE_HEADER, [
        [0.0, 'e1', 'car', 1, 1, 1], [60.0, 'e1', 'background', 2, 3, 2], [120.0, 'e1', 'car', 9, 9, 9],
        [0.0, 'e1', 'drt', 1, 1, 0]])
    write_csv(run / 'person_results.csv', ['person_id', 'person_type', 'status'], [
        ['p1', 'type4', 'admitted'], ['p2', 'type4', 'boundary_exit'], ['p3', 'type4', 'evacuated_before_start'],
        ['p4', 'type4', 'time_limit'], ['p5', 'type4', 'undeparted'], ['p6', 'type3', 'time_limit']])
    (run / 'manifest.json').write_text(json.dumps({
        'run_id': 'run_x', 'setting': 'N07', 'seed': 42, 'status': 'COMPLETED', 'purpose': 'core',
        'end_sec': 120, 'snapshot_sec': 60,
        'summary': {'type4_denominator': 5, 'type4_outcomes': {
            'admitted': 1, 'boundary_exit': 1, 'evacuated_before_start': 1, 'left_behind': 2}}}),
        encoding='utf-8')
    return run


def test_timeloss_summary_main_and_unrecorded(small_run):
    trips = pillar2.read_tripinfo(small_run / 'tripinfo.xml')
    assert [t.vehicle_id for t in trips] == ['carA', 'bgB', 'carC', 'drtD']  # personinfo は読まない
    kinds = pillar2.read_vehicle_kinds(small_run / 'vehicle_results.csv')
    requested, missing = pillar2.read_vehicle_events(small_run / 'events.jsonl')
    s = pillar2.timeloss_summary(trips, kinds, pillar2.MAIN_KINDS, requested, missing, end_sec=120)
    assert s['timeloss_total_s'] == 18           # 10 + 5 + 3
    assert s['tripinfo_vehicles'] == 3
    assert s['timeloss_per_vehicle_s'] == 6
    assert s['departdelay_total_s'] == 3         # 2 + 0 + 1（損失時間には足さない）
    assert s['unfinished_arrival_minus1'] == 1
    assert s['vaporized_traci'] == 1
    assert s['unrecorded_pending_total'] == 1    # carE
    assert s['unrecorded_pending_car'] == 1
    assert s['unrecorded_pending_wait_total_s'] == 60   # 120 − 60
    assert s['unrecorded_background_not_inserted'] == 1  # bgF
    assert s['unrecorded_other_total'] == 1      # carG
    d = pillar2.timeloss_summary(trips, kinds, pillar2.DRT_KINDS, requested, missing, end_sec=120)
    assert d['timeloss_total_s'] == 100 and d['tripinfo_vehicles'] == 1


def test_extract_run_end_to_end(small_run):
    integ = {'start_sec': 0, 'step_sec': 60, 'integral_points': 2, 'max_points': 3}
    row = run_metrics.extract_run(small_run, integ)
    assert row['setting'] == 'N07' and row['seed'] == 42
    assert row['p2_main_timeloss_total_s'] == 18
    # 積分：t=0 → 1、t=60 → 2（background）。(1 + 2) × 60 = 180。t=120 の 9 は使わない
    assert row['p2_main_traffic_halting_integral_veh_s'] == 180
    assert row['p2_main_traffic_halting_max'] == 9
    # 参考 halting_count：t=0 → 1、t=60 → 3 → 240。DRT を含めると t=0 → 2 → 300
    assert row['p2_main_ref_halting_count_integral_veh_s'] == 240
    assert row['p2_main_with_drt_ref_halting_count_integral_veh_s'] == 300
    assert row['type4_left_behind_count'] == 2 and row['type4_denominator'] == 5
    assert row['type4_manifest_crosscheck'] == 'match'


def test_extract_run_rejects_mismatched_grid(small_run):
    with pytest.raises(ValueError):
        run_metrics.extract_run(small_run, {'start_sec': 0, 'step_sec': 60, 'integral_points': 360,
                                            'max_points': 361})


# ---------- 柱① ----------
def test_pillar1_classes_and_fixed_denominator(small_run):
    s = pillar1.type4_summary(small_run / 'person_results.csv')
    assert s['type4_denominator'] == 5           # 開始前に避難した人も分母に残す
    assert s['type4_admitted_count'] == 1
    assert s['type4_boundary_exit_count'] == 1
    assert s['type4_evacuated_before_start_count'] == 1
    assert s['type4_left_behind_count'] == 2     # time_limit と undeparted
    assert s['type4_left_behind_rate'] == pytest.approx(0.4)
    # 域外退出を除いた見方：逃げ遅れ2人＋域外1人、分母は5人のまま
    assert s['type4_left_behind_or_exit_count'] == 3
    assert s['type4_left_behind_or_exit_rate'] == pytest.approx(0.6)


# ---------- 判定規則（§1） ----------
def test_consistency_rules():
    assert judge.consistency([1, 2, 3, 4, 5]) == judge.INCREASE
    assert judge.consistency([-1, -2, -3, -4, -5]) == judge.DECREASE
    assert judge.consistency([1, -2, 3, 4, 5]) == judge.UNCLEAR
    assert judge.consistency([-1, -2, 0, -4, -5]) == judge.UNCLEAR  # 差 0 があれば一貫ではない
    assert judge.consistency([1, 2, math.nan, 4, 5]) == judge.UNJUDGED


def test_pillar2_verdict():
    D, I, U, N = judge.DECREASE, judge.INCREASE, judge.UNCLEAR, judge.UNJUDGED
    assert judge.pillar2_verdict(D, D) == judge.IMPROVED
    assert judge.pillar2_verdict(I, I) == judge.WORSENED
    assert judge.pillar2_verdict(D, I) == U
    assert judge.pillar2_verdict(D, U) == U
    assert judge.pillar2_verdict(D, N) == N


def _config():
    return {'seeds': SEEDS,
            'metrics': {'judged': [{'column': 'tl'}, {'column': 'hi'}], 'reference': []},
            'pillar2_rule': {'timeloss_column': 'tl', 'halting_column': 'hi'},
            'comparisons': [{'id': 'N07-C0', 'target': 'N07', 'base': 'C0', 'family': 'fleet'},
                            {'id': 'N04-C0', 'target': 'N04', 'base': 'C0', 'family': 'fleet'}],
            'rank_groups': [{'id': 'g', 'conditions': ['C0', 'N07']}]}


def _rows(cond, tl, hi, seeds=SEEDS):
    return [{'setting': cond, 'seed': str(s), 'tl': str(a), 'hi': str(b)} for s, a, b in zip(seeds, tl, hi)]


def test_judge_improved_and_unjudged_when_seed_missing():
    rows = (_rows('C0', [10] * 5, [100] * 5) + _rows('N07', [9, 8, 7, 9, 9], [90, 99, 50, 1, 2])
            + _rows('N04', [1] * 4, [1] * 4, seeds=SEEDS[:4]))  # N04 は4 seed だけ
    out = judge.judge(rows, _config())
    p2 = {r['comparison']: r['pillar2'] for r in out['pillar2_judgement.csv']}
    assert p2['N07-C0'] == judge.IMPROVED
    assert p2['N04-C0'] == judge.UNJUDGED
    row = next(r for r in out['comparison_judgement.csv'] if r['comparison'] == 'N07-C0' and r['metric'] == 'tl')
    assert row['mean_difference'] == pytest.approx(-1.6)   # (−1−2−3−1−1)/5
    assert row['n_negative'] == 5


def test_judge_duplicate_run_stops():
    rows = _rows('C0', [1] * 5, [1] * 5) + _rows('C0', [1], [1], seeds=[42])
    with pytest.raises(ValueError):
        judge.judge(rows, _config())


def test_ranking_swaps():
    values = {'A': {1: 1, 2: 5, 3: 1}, 'B': {1: 2, 2: 2, 3: 2}}
    r = judge.ranking(values, [1, 2, 3])
    # 平均 A=7/3, B=2 → 平均で最少は B。seed 1・3 は A が最少 → 入れ替わり 2回
    assert r['mean_min'] == ['B'] and r['swaps'] == 2
    assert r['seed_ranks'][2] == {'A': 2, 'B': 1}
    assert judge.ranking({'A': {1: 1}, 'B': {}}, [1])['complete'] is False


def test_ranking_tie_counts_as_swap():
    values = {'A': {1: 1, 2: 1}, 'B': {1: 2, 2: 1}}
    r = judge.ranking(values, [1, 2])
    assert r['mean_min'] == ['A'] and r['swaps'] == 1  # seed 2 は A・B が同順位


# ---------- GEH 参考値（§3） ----------
ACTOR_HEADER = ['time_sec', 'phase', 'actor_id', 'kind', 'road_id', 'observation_kind']


def test_count_entries_new_entries_without_duplicates(tmp_path):
    path = tmp_path / 'actor_observations.csv.gz'
    write_gz_csv(path, ACTOR_HEADER, [
        [0.5, 'p', 'b1', 'background', 'E1', 'departure_pending'],  # 道路上にいない → 使わない
        [1.0, 'p', 'b1', 'background', 'E1', 'onroad'],             # 最初の行 → E1 に入った
        [1.5, 'p', 'b1', 'background', 'E1', 'onroad'],
        [2.0, 'p', 'b1', 'background', ':j', 'onroad'],
        [2.5, 'p', 'b1', 'background', 'E2', 'onroad'],             # E2 に入った
        [3.0, 'p', 'b1', 'background', 'E1', 'onroad'],             # E1 に再び入るが重複なので数えない
        [3.0, 'p', 'c1', 'car', 'E1', 'onroad'],                    # 種類が違う
        [3600.5, 'p', 'b2', 'background', 'E2', 'onroad'],
    ])
    entries = geh.count_entries(path, {'E1', 'E2'}, 'background', chunksize=2)  # 小さい塊で持ち越しも確かめる
    assert entries == {('b1', 'E1'): 1.0, ('b1', 'E2'): 2.5, ('b2', 'E2'): 3600.5}
    observed = [{'edge_id': 'E1', 'begin_sec': 0., 'end_sec': 3600., 'observed': 1., 'class_id': ''},
                {'edge_id': 'E2', 'begin_sec': 0., 'end_sec': 3600., 'observed': 4., 'class_id': ''},
                {'edge_id': 'E2', 'begin_sec': 3600., 'end_sec': 7200., 'observed': 1., 'class_id': ''}]
    rows = geh.geh_rows(observed, entries, None)
    assert [r['run_passages'] for r in rows] == [1, 1, 1]
    assert rows[1]['geh'] == pytest.approx(math.sqrt(2 * 9 / 5))
    assert geh.share_within(rows, 5) == 1.0


def test_count_entries_stays_on_edge_across_chunk_boundary(tmp_path):
    path = tmp_path / 'a.csv.gz'
    write_gz_csv(path, ACTOR_HEADER, [
        [1.0, 'p', 'b1', 'background', 'E0', 'onroad'],
        [1.5, 'p', 'b1', 'background', 'E1', 'onroad'],   # 塊1の終わりで E1 に入った
        [2.0, 'p', 'b1', 'background', 'E1', 'onroad'],   # 塊2の始め：同じ辺のまま
    ])
    assert geh.count_entries(path, {'E1'}, 'background', chunksize=2) == {('b1', 'E1'): 1.5}


def test_geh_formula_and_class_requirement():
    assert geh.geh(0, 0) == 0
    assert geh.geh(100, 100) == 0
    assert geh.geh(4, 0) == pytest.approx(math.sqrt(8))
    with pytest.raises(ValueError):
        geh.geh_rows([{'edge_id': 'E', 'begin_sec': 0., 'end_sec': 1., 'observed': 1., 'class_id': '1'}], {}, None)


# ---------- 出力先の保護 ----------
def test_ensure_outside_blocks_run_and_runs_folder(tmp_path):
    run = tmp_path / 'runs' / 'r1'
    run.mkdir(parents=True)
    with pytest.raises(ValueError):
        ensure_outside(run / 'out', [run])
    with pytest.raises(ValueError):
        ensure_outside(tmp_path / 'runs' / 'analysis', [run])
    assert ensure_outside(tmp_path / 'elsewhere', [run]) == (tmp_path / 'elsewhere').resolve()


def test_pillar1_and_value_class():
    from thesis_analysis.judge import (pillar1_verdict, value_class, DECREASE, INCREASE, UNCLEAR, UNJUDGED,
                                       IMPROVED, WORSENED)
    assert pillar1_verdict(DECREASE) == IMPROVED
    assert pillar1_verdict(INCREASE) == WORSENED
    assert pillar1_verdict(UNCLEAR) == UNCLEAR
    assert pillar1_verdict(UNJUDGED) == UNJUDGED
    assert value_class(IMPROVED, IMPROVED) == '両面の改善'
    assert value_class(IMPROVED, UNCLEAR) == '避難支援だけ'
    assert value_class(UNCLEAR, IMPROVED) == '道路交通だけ'
    assert value_class(IMPROVED, WORSENED) == '両立が難しい'
    assert value_class(WORSENED, IMPROVED) == '両立が難しい'
    assert value_class(WORSENED, WORSENED) == '判断材料の不足'
    assert value_class(UNCLEAR, UNCLEAR) == '判断材料の不足'
    assert value_class(IMPROVED, UNJUDGED) == UNJUDGED
