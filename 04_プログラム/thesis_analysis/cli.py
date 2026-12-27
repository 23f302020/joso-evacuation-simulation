"""コマンドライン。04_プログラム から `python -m thesis_analysis.cli <コマンド> ...` で呼ぶ。

  extract：run ディレクトリ群 → run_metrics.csv（試行別の表）
  judge  ：run_metrics.csv ＋ 比較設定 → 判定表（条件別）
  geh    ：C0 の run 群 ＋ 観測台数の表 → GEH 参考値

run のパスは必ず引数で受ける（このプログラムは runV2 の出力場所を知らない）。出力先は run の外だけ。
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import math
import traceback
from pathlib import Path

from . import geh, geh_inputs, judge, run_metrics, secondary
from .readonly import ensure_outside, open_text, read_json

log = logging.getLogger('thesis_analysis')


def write_csv(path: Path, rows: list[dict]) -> None:
    fields: list[str] = []
    for row in rows:
        fields.extend(k for k in row if k not in fields)
    with open(path, 'w', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def read_csv(path: Path) -> list[dict]:
    with open_text(path) as stream:
        return list(csv.DictReader(stream))


def find_runs(args) -> list[Path]:
    runs = [Path(p) for p in (args.run or [])]
    if args.runs_root:
        runs += sorted(p for p in Path(args.runs_root).iterdir() if (p / 'manifest.json').is_file())
    if not runs:
        raise SystemExit('run を --run か --runs-root で指定してください')
    if getattr(args, 'ledger', None):
        runs = accepted_runs(runs, Path(args.ledger))
    if getattr(args, 'setting', None):
        runs = [r for r in runs if read_json(r / 'manifest.json').get('setting') == args.setting]
        if not runs:
            raise SystemExit(f'条件 {args.setting} の run がありません')
    return runs


def accepted_runs(runs: list[Path], ledger: Path) -> list[Path]:
    """検証台帳（JSONL、読むだけ）で PASS と記録された run だけを、台帳の順に返す。足りなければ止める。"""
    with open_text(ledger) as stream:
        rows = [json.loads(line) for line in stream if line.strip()]
    if len({r['run_id'] for r in rows}) != len(rows) or len({r['cell_id'] for r in rows}) != len(rows):
        raise ValueError('台帳に同じ run か同じセルが2行以上あります')
    if not rows or any(r['validation_status'] != 'PASS' for r in rows):
        raise ValueError('台帳が空か、PASS でない行があります')
    folders = {r.name: r for r in runs}
    missing = [r['run_id'] for r in rows if r['run_id'] not in folders]
    if missing:
        raise ValueError(f'台帳にある run のフォルダがありません: {missing}')
    log.info('台帳の %d 件を使い、台帳に無い %d 件は使わない', len(rows), len(runs) - len(rows))
    return [folders[r['run_id']] for r in rows]


def prepare_out(out: str, runs: list[Path]) -> Path:
    path = ensure_outside(Path(out), runs)
    path.mkdir(parents=True, exist_ok=False)  # 既存のフォルダに上書きしない
    return path


def cmd_extract(args) -> None:
    config = json.loads(Path(args.config).read_text(encoding='utf-8'))
    runs = find_runs(args)
    labels = {}
    if args.label_map:  # run_id,setting,seed（v1 の動作確認など、manifest に setting が無いとき）
        labels = {r['run_id']: r for r in read_csv(Path(args.label_map))}
        runs = [r for r in runs if r.name in labels]
    out = prepare_out(args.out, runs)
    rows, skipped = [], []
    for run in runs:
        label = labels.get(run.name, {})
        try:
            manifest = read_json(run / 'manifest.json')
            if manifest.get('status') != 'COMPLETED':
                skipped.append({'run_dir': str(run), 'reason': f'status={manifest.get("status")}'})
                continue
            row = run_metrics.extract_run(run, config['integration'], label.get('setting'),
                                          int(label['seed']) if label.get('seed') else None)
            rows.append(row)
            log.info('extracted %s', run.name)
        except Exception as error:  # 1試行の失敗は記録して続ける（その条件は judge で未判定になる）
            skipped.append({'run_dir': str(run), 'reason': f'{type(error).__name__}: {error}',
                            'traceback': traceback.format_exc(limit=3)})
            log.error('failed %s: %s', run.name, error)
    write_csv(out / 'run_metrics.csv', rows)
    write_csv(out / 'skipped_runs.csv', skipped or [{'run_dir': '', 'reason': ''}])
    (out / 'extract_args.json').write_text(json.dumps(vars(args), ensure_ascii=False, indent=1, default=str),
                                           encoding='utf-8')


def cmd_judge(args) -> None:
    config = json.loads(Path(args.config).read_text(encoding='utf-8'))
    rows = read_csv(Path(args.metrics))
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=False)
    for name, table in judge.judge(rows, config).items():
        write_csv(out / name, table or [{}])
    (out / 'judge_args.json').write_text(json.dumps(vars(args), ensure_ascii=False, indent=1, default=str),
                                         encoding='utf-8')


def cmd_geh(args) -> None:
    runs = find_runs(args)
    out = prepare_out(args.out, runs)
    observed = geh.read_observed(Path(args.observed))
    class_map = geh.read_class_map(Path(args.class_map) if args.class_map else None)
    edges = {r['edge_id'] for r in observed}
    summary = []
    for run in runs:
        if class_map is not None:
            created = read_json(run / 'manifest.json')['background_counts']['created']
            if created != len(class_map):
                raise ValueError(f'背景車の数が対応表と違います: {run.name} {created} / {len(class_map)}')
        entries = geh.count_entries(run / 'actor_observations.csv.gz', edges, args.kind)
        rows = geh.geh_rows(observed, entries, class_map)
        write_csv(out / f'geh_{run.name}.csv', rows)
        share = geh.share_within(rows, args.geh_max)
        opened = [r for r in rows if str(r.get('closed_at_start', '')) == '0']  # 開始時に通れる区間だけ（並べて示す）
        summary.append({'run_dir': str(run), 'rows': len(rows), 'geh_max': args.geh_max,
                        'share_within': share,
                        'share_within_scaled': geh.share_within(rows, args.geh_max, 'geh_scaled'),
                        **{f'open_at_start_{k}': v for k, v in (
                            ('rows', len(opened)), ('share_within', geh.share_within(opened, args.geh_max)),
                            ('share_within_scaled', geh.share_within(opened, args.geh_max, 'geh_scaled')))},
                        'reference_only_meets_registered_share': '' if math.isnan(share) else share >= args.share_min,
                        'note': '参考値。合否・試行の除外に使わない（事前記録 §3-4）'})
    write_csv(out / 'geh_summary.csv', summary)


def cmd_geh_inputs(args) -> None:
    folder = Path(args.inputs)
    out = prepare_out(args.out, [folder])
    full, partial = geh_inputs.observed_rows(folder, args.closure_version, args.factor, args.end_sec)
    write_csv(out / 'observed.csv', full)
    write_csv(out / 'observed_partial_hours_excluded.csv', partial)
    write_csv(out / 'class_map.csv', geh_inputs.class_map(folder, args.closure_version, args.factor, args.end_sec))
    (out / 'geh_inputs_args.json').write_text(json.dumps(vars(args), ensure_ascii=False, indent=1, default=str),
                                              encoding='utf-8')


def cmd_secondary(args) -> None:
    config = json.loads(Path(args.config).read_text(encoding='utf-8'))
    runs = find_runs(args)
    out = prepare_out(args.out, runs)
    rows, reasons = [], []
    for run in runs:  # 記述だけの表なので、読めない run があれば止める（黙って抜かない）
        row, reason = secondary.extract(run)
        rows.append(row)
        reasons += reason
    write_csv(out / 'secondary_by_run.csv', rows)
    write_csv(out / 'secondary_reasons.csv', reasons)
    write_csv(out / 'secondary_by_setting.csv', secondary.by_setting(rows, config['seeds']))


def main(argv=None) -> None:
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    parser = argparse.ArgumentParser(prog='thesis_analysis')
    sub = parser.add_subparsers(dest='command', required=True)
    for name in ('extract', 'geh', 'secondary'):
        p = sub.add_parser(name)
        p.add_argument('--run', action='append', help='run ディレクトリ（複数可）')
        p.add_argument('--runs-root', help='run ディレクトリを並べたフォルダ（直下の manifest.json のあるもの）')
        p.add_argument('--out', required=True, help='出力フォルダ（新規。run の外）')
        p.add_argument('--ledger', help='検証台帳（JSONL）。PASS と記録された run だけを使う')
        p.add_argument('--setting', help='この条件の run だけを使う（geh は C0）')
    p = sub.choices['extract']
    p.add_argument('--config', required=True)
    p.add_argument('--label-map', help='run_id,setting,seed の CSV（manifest に setting が無い v1 用）')
    p.set_defaults(func=cmd_extract)
    p = sub.choices['geh']
    p.add_argument('--observed', required=True, help='edge_id,begin_sec,end_sec,observed[,class_id] の CSV')
    p.add_argument('--class-map', help='vehicle_id,class_id の CSV（観測に車種があるとき必須）')
    p.add_argument('--kind', default='background')
    p.add_argument('--geh-max', type=float, default=5.)
    p.add_argument('--share-min', type=float, default=.85)
    p.set_defaults(func=cmd_geh)
    p = sub.choices['secondary']
    p.add_argument('--config', required=True)
    p.set_defaults(func=cmd_secondary)
    p = sub.add_parser('geh-inputs')
    p.add_argument('--inputs', required=True, help='実験の入力フォルダ（inputs/<id>）')
    p.add_argument('--closure-version', required=True, help='行政の通行止めの版（C0 は wide）')
    p.add_argument('--factor', required=True, help='背景交通の係数（中央は 0.8）')
    p.add_argument('--end-sec', type=int, default=21600)
    p.add_argument('--out', required=True)
    p.set_defaults(func=cmd_geh_inputs)
    p = sub.add_parser('judge')
    p.add_argument('--metrics', required=True)
    p.add_argument('--config', required=True)
    p.add_argument('--out', required=True)
    p.set_defaults(func=cmd_judge)
    args = parser.parse_args(argv)
    args.func(args)


if __name__ == '__main__':
    main()
