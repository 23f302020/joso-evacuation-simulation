"""集計の準備（GEH の入力表・副指標・合格 run の選択）の単体テスト。合成データだけを使う。"""
import csv
import json
import math

import pytest

from thesis_analysis import cli, geh, geh_inputs, secondary


def table(path, rows):
    with open(path, 'w', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def inputs(folder):
    table(folder / 'hazard.csv', [
        dict(edge_id='wet', mode='passenger', closure_sec='0'), dict(edge_id='late', mode='passenger', closure_sec='60'),
        dict(edge_id='a', mode='pedestrian', closure_sec='0'), dict(edge_id='b', mode='passenger', closure_sec='')])
    table(folder / 'admin_closures.csv', [
        dict(version='wide', mode='passenger', edge_id='adm', closure_sec='0'),
        dict(version='narrow', mode='passenger', edge_id='a', closure_sec='0')])
    table(folder / 'background_routes.csv', [
        dict(entry_edge=e, exit_edge=x, class_id=c, hour_start_sec=h, count=n) for e, x, c, h, n in [
            ('wet', 'b', 'small', 600, 9), ('a', 'b', 'large', 600, 3), ('a', 'adm', 'small', 600, 9),
            ('late', 'b', 'small', 600, 3), ('a', 'b', 'small', -3000, 6)]])
    (folder / 'background_sampling').mkdir()
    fit = [dict(edge_id='adm', begin_sec=b, observed=10, unit='1', census_direction='1') for b in (-3000, 600, 18600)]
    (folder / 'background_sampling' / 'summary.json').write_text(json.dumps({'classes': {'small': {'fit': fit}}}))


def test_class_map_numbers_rows_after_dropping_closed_ends(tmp_path):
    inputs(tmp_path)
    got = {r['vehicle_id']: r['class_id'] for r in geh_inputs.class_map(tmp_path, 'wide', '0.5', 21600)}
    # 600秒台は 3+3=6 台の半分で3台。端数が同じなので、先の行に2台、次の行に1台。
    # -3000秒台は3台（-2400・-1200・0秒発）で、0秒以後に出るのは1台だけ。
    assert got == {'background_0_0': 'large', 'background_0_1': 'large', 'background_1_0': 'small',
                   'background_2_0': 'small'}


def test_observed_rows_keep_full_hours_and_mark_closed(tmp_path):
    inputs(tmp_path)
    full, partial = geh_inputs.observed_rows(tmp_path, 'wide', '0.8', 21600)
    assert [r['begin_sec'] for r in full] == [600] and [r['begin_sec'] for r in partial] == [-3000, 18600]
    assert full[0]['observed'] == 10 and full[0]['observed_scaled'] == 8 and full[0]['closed_at_start'] == 1


def test_geh_rows_report_both_and_stop_on_unknown_vehicle():
    observed = [dict(edge_id='e', begin_sec=0, end_sec=3600, class_id='small', observed=10., observed_scaled=8.)]
    row = geh.geh_rows(observed, {('v', 'e'): 5.}, {'v': 'small'})[0]
    assert row['geh'] == geh.geh(10, 1) and row['geh_scaled'] == geh.geh(8, 1)
    with pytest.raises(ValueError):
        geh.geh_rows(observed, {('x', 'e'): 5.}, {'v': 'small'})


def person(kind, status, arrival='', admitted=''):
    return dict(person_type=kind, status=status, arrival_sec=arrival, admitted_sec=admitted)


def test_people_metrics_keep_unfinished_people_as_censored():
    row, reasons = secondary.people_metrics([
        person('type3', 'admitted', '90', '100'), person('type3', 'boundary_exit', '200'),
        person('type3', 'time_limit'), person('type3', 'capacity_rejected', '50'),
        person('type4', 'evacuated_before_start')])
    assert row['type3_completion_n'] == 4 and row['type3_completion_censored'] == 2
    assert row['type3_completion_median_sec'] == 200 and row['type3_completion_p90_sec'] == ''
    assert row['type4_completion_n'] == 0 and row['type4_completion_median_sec'] == ''
    assert row['all_left_behind_count'] == 2 and row['all_evacuated_before_start_count'] == 1
    assert {(r['group'], r['reason']) for r in reasons if r['group'] == 'type3'} == {
        ('type3', 'time_limit'), ('type3', 'capacity_rejected')}


def request(status, received, start='', board='', off='', alighted='', reason=''):
    return dict(status=status, received_sec=received, boarding_started_sec=start, boarded_sec=board,
                alighting_started_sec=off, alighted_sec=alighted, cancel_reason=reason)


def test_request_and_distance_metrics():
    row, failed = secondary.request_metrics([
        request('served', '0', '100', '160', '460', '500'), request('expired', '10', reason='timeout'),
        request('horizon', '0', '300', '360')])
    assert (row['drt_requests'], row['drt_not_boarded'], row['drt_transported_people']) == (3, 1, 1)
    assert row['drt_wait_mean_sec'] == 200 and row['drt_ride_mean_sec'] == 300
    assert {r['reason']: r['count'] for r in failed} == {'timeout': 1, 'status:horizon': 1}
    got = secondary.distance_metrics([dict(kind='drt', observed_distance_m='100', observed_empty_distance_m='40'),
                                      dict(kind='car', observed_distance_m='9', observed_empty_distance_m='0')])
    assert got['drt_loaded_distance_m'] == 60 and got['drt_empty_share'] == .4
    assert secondary.request_metrics([])[0]['drt_wait_mean_sec'] == ''


def test_by_setting_needs_every_seed():
    rows = [dict(run_id=str(s), setting='C0', seed=s, m=s) for s in (1, 2)]
    assert secondary.by_setting(rows, [1, 2])[0]['mean'] == 1.5
    assert secondary.by_setting(rows, [1, 2, 3])[0]['mean'] == ''
    with pytest.raises(ValueError):
        secondary.by_setting(rows + rows[:1], [1, 2])


def test_accepted_runs_follow_the_ledger(tmp_path):
    runs = [tmp_path / n for n in ('r1', 'r2', 'r3')]
    ledger = tmp_path / 'ledger.jsonl'

    def write(*rows):
        ledger.write_text(''.join(json.dumps(dict(run_id=r, cell_id=c, validation_status=s)) + '\n'
                                  for r, c, s in rows), encoding='utf-8')
    write(('r3', 'b', 'PASS'), ('r1', 'a', 'PASS'))
    assert [r.name for r in cli.accepted_runs(runs, ledger)] == ['r3', 'r1']
    for bad in ([('r1', 'a', 'INVALID')], [('r9', 'a', 'PASS')], [('r1', 'a', 'PASS'), ('r2', 'a', 'PASS')], []):
        write(*bad)
        with pytest.raises(ValueError):
            cli.accepted_runs(runs, ledger)


def test_nearest_rank_does_not_interpolate():
    assert secondary.nearest_rank([1, 2, math.inf, 4], .5) == 2


def test_geh_command_reads_the_built_tables(tmp_path):
    """入力表の作成から GEH の要約まで通す。閉じた区間を含む割合と、通れる区間だけの割合が並ぶ。"""
    folder, run = tmp_path / 'source' / 'inputs', tmp_path / 'runs' / 'r1'
    folder.mkdir(parents=True)
    run.mkdir(parents=True)
    inputs(folder)
    summary = json.loads((folder / 'background_sampling' / 'summary.json').read_text())
    summary['classes']['small']['fit'].append(
        dict(edge_id='b', begin_sec=600, observed=1, unit='2', census_direction='1'))
    (folder / 'background_sampling' / 'summary.json').write_text(json.dumps(summary))
    cli.main(['geh-inputs', '--inputs', str(folder), '--closure-version', 'wide', '--factor', '0.5',
              '--out', str(tmp_path / 'tables')])
    (run / 'manifest.json').write_text(json.dumps(dict(setting='C0', background_counts=dict(created=4))))
    import gzip
    with gzip.open(run / 'actor_observations.csv.gz', 'wt', encoding='utf-8', newline='') as stream:
        stream.write('time_sec,actor_id,kind,road_id,observation_kind\n700,background_1_0,background,b,onroad\n')
    args = ['geh', '--runs-root', str(tmp_path / 'runs'), '--setting', 'C0', '--observed',
            str(tmp_path / 'tables' / 'observed.csv'), '--class-map', str(tmp_path / 'tables' / 'class_map.csv')]
    cli.main(args + ['--geh-max', '1', '--out', str(tmp_path / 'geh')])
    row = next(csv.DictReader(open(tmp_path / 'geh' / 'geh_summary.csv', encoding='utf-8')))
    assert (row['rows'], row['share_within'], row['open_at_start_rows'], row['open_at_start_share_within']) == (
        '2', '0.5', '1', '1.0')
    (run / 'manifest.json').write_text(json.dumps(dict(setting='C0', background_counts=dict(created=5))))
    with pytest.raises(ValueError):
        cli.main(args + ['--out', str(tmp_path / 'geh2')])
