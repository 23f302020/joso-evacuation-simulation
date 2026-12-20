"""1試行（run ディレクトリ）から柱①・柱②の値を1行にまとめる。run は読むだけ。"""
from __future__ import annotations

from pathlib import Path

from . import pillar1, pillar2
from .readonly import read_json

# 列名の接頭辞：p2_main＝自家用車＋背景交通（主判定）、p2_drt＝DRT（別掲）、
# ref_halting_count＝付録D の参考（halting_count。駐車中の DRT を含む版は main_with_drt）
HALTING_GROUPS = {'main': pillar2.MAIN_KINDS, 'drt': pillar2.DRT_KINDS,
                  'main_with_drt': pillar2.MAIN_KINDS + pillar2.DRT_KINDS}


def extract_run(run_dir: Path, integration: dict, setting: str | None = None, seed: int | None = None) -> dict:
    run_dir = Path(run_dir)
    manifest = read_json(run_dir / 'manifest.json')
    if manifest.get('status') != 'COMPLETED':
        raise ValueError(f'COMPLETED でない run です: {run_dir.name} ({manifest.get("status")})')
    end_sec = float(manifest['end_sec'])
    start, step = float(integration['start_sec']), float(integration['step_sec'])
    n_int, n_max = int(integration['integral_points']), int(integration['max_points'])
    # 事前記録 §2.4 の点（0〜21,540 の360点、最大は 0〜21,600 の361点）と run の設定が合うか確かめる
    if (float(manifest['snapshot_sec']) != step or start + n_int * step != end_sec
            or start + (n_max - 1) * step != end_sec):
        raise ValueError(f'観測の間隔・終了時刻が積分の設定と合いません: {run_dir.name}')
    row = {'run_id': manifest['run_id'], 'run_dir': str(run_dir),
           'setting': setting if setting is not None else manifest.get('setting', ''),
           'seed': seed if seed is not None else manifest['seed'],
           'purpose': manifest.get('purpose', ''), 'registration_id': manifest.get('registration_id', ''),
           'end_sec': end_sec}
    # 柱①
    p1 = pillar1.type4_summary(run_dir / 'person_results.csv')
    row.update(p1)
    row['type4_manifest_crosscheck'] = pillar1.manifest_crosscheck(p1, manifest)
    # 柱②：損失時間（§2.3）
    trips = pillar2.read_tripinfo(run_dir / 'tripinfo.xml')
    kinds = pillar2.read_vehicle_kinds(run_dir / 'vehicle_results.csv')
    requested, not_inserted = pillar2.read_vehicle_events(run_dir / 'events.jsonl')
    unknown = {t.vehicle_id for t in trips} - set(kinds)
    row['tripinfo_ids_not_in_vehicle_results'] = len(unknown)
    row['kinds_present'] = ' '.join(sorted(set(kinds.values())))
    for prefix, wanted in (('p2_main', pillar2.MAIN_KINDS), ('p2_drt', pillar2.DRT_KINDS)):
        summary = pillar2.timeloss_summary(trips, kinds, wanted, requested, not_inserted, end_sec)
        row.update({f'{prefix}_{k}': v for k, v in summary.items()})
    # 柱②：停止台数（§2.4）
    series = pillar2.halting_series(run_dir / 'edge_observations.csv.gz',
                                    ('traffic_halting_count', 'halting_count'), HALTING_GROUPS)
    for (column, group), values in series.items():
        name = {'traffic_halting_count': 'traffic_halting', 'halting_count': 'ref_halting_count'}[column]
        row[f'p2_{group}_{name}_integral_veh_s'] = pillar2.left_rectangle_integral(values, start, step, n_int)
        row[f'p2_{group}_{name}_max'] = pillar2.series_max(values, start, step, n_max)
    return row
