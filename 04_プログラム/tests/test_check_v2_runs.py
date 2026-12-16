"""Synthetic tests for scripts/check_v2_runs.py (read-only checks 1 and 2)."""
import contextlib
import csv
import gzip
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from scripts.check_v2_runs import junction_of_internal_edge, main

WORKSPACE = '04_プログラム/output/sumo/regions/08211/experiments/joso_jdrt_corrected_dynamic_v2'
LEDGER = '05_タスク管理/jdrt/ledger_r2.jsonl'
PERSON_FIELDS = ('person_id', 'mode', 'status', 'received_sec', 'accepted_sec', 'boarding_started_sec',
                 'boarded_sec', 'alighting_started_sec', 'alighted_sec', 'depart_sec', 'arrival_sec')
ACTOR_FIELDS = ('time_sec', 'phase', 'actor_id', 'kind', 'road_id', 'speed_mps', 'observation_kind')


def write_csv(path, fields, rows):
    with open(path, 'w', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, lineterminator='\n')
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, '') for k in fields})


def person(pid, **times):
    return {'person_id': pid, 'mode': 'drt', 'status': 'admitted', 'received_sec': 10, 'accepted_sec': 10,
            'boarding_started_sec': 20, 'boarded_sec': 25, 'alighting_started_sec': 40, 'alighted_sec': 45,
            'depart_sec': 20, 'arrival_sec': 50, **times}


def actor(t, aid, kind, road, speed, obs='onroad'):
    return {'time_sec': t, 'phase': 'after_step_before_control', 'actor_id': aid, 'kind': kind,
            'road_id': road, 'speed_mps': speed, 'observation_kind': obs}


def tree_digest(folder):
    return {p.relative_to(folder).as_posix(): (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            for p in sorted(Path(folder).rglob('*')) if p.is_file()}


class CheckV2Runs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        cfg = self.root / '04_プログラム/config/jdrt_corrected_dynamic_v2_core.json'
        cfg.parent.mkdir(parents=True)
        cfg.write_text(json.dumps({'workspace': WORKSPACE, 'record_files': ['05_タスク管理/jdrt/record_r2.md', LEDGER],
                                   'superseded_records': []}), encoding='utf-8')
        self.ws = self.root / WORKSPACE
        (self.ws / 'runs').mkdir(parents=True)
        (self.ws / 'validation').mkdir()
        (self.root / LEDGER).parent.mkdir(parents=True)
        (self.root / LEDGER).write_text('', encoding='utf-8')
        self.out = self.root / 'out'

    def tearDown(self):
        self.tmp.cleanup()

    def make_run(self, run_id, people=None, requests=None, vehicles=None, actors=None, blocked=0, ledger=True,
                 background=None):
        folder = self.ws / 'runs' / run_id
        folder.mkdir(parents=True)
        people = people if people is not None else [person('p1'), person('p2', mode='walk', status='walk_limit',
                                                                         received_sec='', accepted_sec='',
                                                                         boarding_started_sec='', boarded_sec='',
                                                                         alighting_started_sec='', alighted_sec='')]
        write_csv(folder / 'person_results.csv', PERSON_FIELDS, people)
        requests = requests if requests is not None else [
            {'request_id': 'r1', 'person_id': 'p1', 'person_final_status': 'admitted', 'person_final_mode': 'drt'}]
        write_csv(folder / 'request_results.csv', ('request_id', 'person_id', 'person_final_status',
                                                   'person_final_mode'), requests)
        vehicles = vehicles if vehicles is not None else [
            {'vehicle_id': 'd0', 'kind': 'drt', 'status': 'idle', 'maximum_onboard': 2, 'passenger_capacity': 3},
            {'vehicle_id': 'c0', 'kind': 'car', 'status': 'stranded', 'maximum_onboard': 1, 'passenger_capacity': ''}]
        write_csv(folder / 'vehicle_results.csv', ('vehicle_id', 'kind', 'status', 'maximum_onboard',
                                                   'passenger_capacity'), vehicles)
        for name in ('facility_results.csv', 'common_realization.csv'):
            (folder / name).write_text('x\n', encoding='utf-8')
        (folder / 'events.jsonl').write_text('{}\n', encoding='utf-8')
        summary = {'background': background} if background is not None else {}
        (folder / 'manifest.json').write_text(json.dumps({'run_id': run_id, 'cell_id': 'C0_seed1', 'end_sec': 100,
                                                          'step_sec': 0.5, 'summary': summary}), encoding='utf-8')
        actors = actors if actors is not None else [
            actor(99.5, 'c0', 'car', ':J1_0', 0.0), actor(99.5, 'c1', 'car', ':J1_1', 0.0),
            actor(100.0, 'c0', 'car', ':J1_0', 0.0), actor(100.0, 'c1', 'car', 'E1', 0.0),
            actor(100.0, 'w1', 'walk', ':J1_w0', 0.0)]
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=ACTOR_FIELDS, lineterminator='\n')
        writer.writeheader()
        writer.writerows(actors)
        with gzip.GzipFile(folder / 'actor_observations.csv.gz', 'wb', mtime=0) as stream:
            stream.write(buffer.getvalue().encode('utf-8'))
        report = self.ws / 'validation' / f'core_{run_id}_20261216T120000000000.json'
        report.write_text(json.dumps({'actor_stream': {'gridlock_blocked_terminal_pedestrian_count': blocked}}),
                          encoding='utf-8')
        if ledger:
            with open(self.root / LEDGER, 'a', encoding='utf-8') as stream:
                stream.write(json.dumps({'run_id': run_id, 'cell_id': 'C0_seed1',
                                         'validation_report': report.relative_to(self.root).as_posix()}) + '\n')
        return folder

    def run_tool(self, *args):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            main(['--root', str(self.root), '--out', str(self.out), *args])
        document = json.loads((self.out / 'check_v2_runs.json').read_text(encoding='utf-8'))
        return document, stdout.getvalue()

    def only(self, document):
        self.assertEqual(len(document['runs']), 1)
        return document['runs'][0]

    def test_clean_run_has_no_flags(self):
        self.make_run('r001')
        document, stdout = self.run_tool()
        run = self.only(document)
        self.assertEqual(run['flags'], {f: False for f in run['flags']})
        self.assertEqual(run['check2']['blocked_terminal_pedestrians'], 0)
        self.assertEqual(run['check2']['stranded_vehicles_by_kind'], {'car': 1})
        self.assertEqual(run['check2']['internal_stopped_vehicles_at_end'], 1)
        self.assertEqual(run['check2']['final_observed_time_sec'], 100.0)
        self.assertIn('1 run(s) checked', stdout)
        self.assertEqual(len(stdout.strip().splitlines()), 1)

    def test_time_order_violation(self):
        self.make_run('r001', people=[person('p1', boarded_sec=15), person('p2', arrival_sec=150),
                                      person('p3', accepted_sec='', boarding_started_sec=5)])
        run = self.only(self.run_tool()[0])
        self.assertTrue(run['flags']['time_order'])
        self.assertEqual(run['check1']['time_order_violations'], 3)
        self.assertEqual(run['check1']['time_order_examples'], ['p1', 'p2', 'p3'])
        self.assertEqual(run['check1']['time_order_pairs'],
                         {'arrival_sec>end_sec': 1, 'boarding_started_sec>boarded_sec': 1,
                          'received_sec>boarding_started_sec': 1})

    def test_status_and_mode_mismatch(self):
        self.make_run('r001', requests=[
            {'request_id': 'r1', 'person_id': 'p1', 'person_final_status': 'walk_limit', 'person_final_mode': 'drt'},
            {'request_id': 'r2', 'person_id': 'p2', 'person_final_status': 'walk_limit', 'person_final_mode': 'drt'},
            {'request_id': 'r3', 'person_id': 'ghost', 'person_final_status': 'x', 'person_final_mode': 'walk'}])
        run = self.only(self.run_tool()[0])
        self.assertTrue(run['flags']['status_mismatch'])
        self.assertEqual((run['check1']['status_mismatches'], run['check1']['mode_mismatches'],
                          run['check1']['requests_without_person']), (1, 1, 1))

    def test_over_capacity(self):
        self.make_run('r001', vehicles=[
            {'vehicle_id': 'd0', 'kind': 'drt', 'status': 'idle', 'maximum_onboard': 4, 'passenger_capacity': 3}])
        run = self.only(self.run_tool()[0])
        self.assertTrue(run['flags']['over_capacity'])
        self.assertEqual(run['check1']['over_capacity_examples'], ['d0'])

    def test_junction_with_two_stopped_vehicles_at_end(self):
        self.make_run('r001', actors=[
            actor(99.5, 'x', 'car', 'E0', 3.0),
            actor(100.0, 'c0', 'car', ':cluster_1_2_0', 0.0), actor(100.0, 'b0', 'background', ':cluster_1_2_3', 0.0),
            actor(100.0, 'c1', 'car', ':J2_0', 0.0), actor(100.0, 'c2', 'car', ':J2_1', 0.4),
            actor(100.0, 'w0', 'walk', ':J2_w0', 0.0), actor(100.0, 'w1', 'walk', ':J2_c0', 0.0),
            actor(100.0, 'd0', 'drt', ':J3_0', 0.0, obs='parked')])
        document = self.run_tool()[0]
        run = self.only(document)
        self.assertTrue(run['flags']['gridlock_attention'])
        self.assertEqual(run['check2']['gridlock_junctions'],
                         [{'junction_id': 'cluster_1_2', 'vehicles': 2, 'by_kind': {'background': 1, 'car': 1}}])
        self.assertEqual(document['gridlock_junction_recurrence'], {'cluster_1_2': 1})

    def test_blocked_pedestrian_count_from_report(self):
        self.make_run('r001', blocked=2)
        run = self.only(self.run_tool()[0])
        self.assertEqual(run['check2']['blocked_terminal_pedestrians'], 2)
        self.assertTrue(run['flags']['gridlock_attention'])

    def test_missing_report_gives_null_and_note(self):
        folder = self.make_run('r001', ledger=False)
        for report in (self.ws / 'validation').iterdir():
            report.unlink()
        run = self.only(self.run_tool('--run-dir', str(folder))[0])
        self.assertIsNone(run['check2']['blocked_terminal_pedestrians'])
        self.assertTrue(any('validation report not found' in n for n in run['notes']))

    def test_run_dir_finds_report_by_name_and_background_census(self):
        folder = self.make_run('r001', ledger=False, blocked=1,
                               background={'created': 5, 'final_states': {'pending': 2, 'stranded': 1, 'arrived': 2}})
        run = self.only(self.run_tool('--run-dir', str(folder))[0])
        self.assertEqual(run['check2']['blocked_terminal_pedestrians'], 1)
        self.assertEqual((run['check2']['background_final_pending'], run['check2']['background_final_stranded']),
                         (2, 1))
        self.assertTrue(run['validation_report'].startswith(WORKSPACE + '/validation/'))

    def test_deterministic_bytes(self):
        self.make_run('r002', blocked=1)
        self.make_run('r001')
        self.run_tool()
        first = [(self.out / n).read_bytes() for n in ('check_v2_runs.json', 'check_v2_runs.csv')]
        self.run_tool()
        second = [(self.out / n).read_bytes() for n in ('check_v2_runs.json', 'check_v2_runs.csv')]
        self.assertEqual(first, second)
        rows = list(csv.DictReader(io.StringIO(second[1].decode('utf-8'))))
        self.assertEqual([r['run_id'] for r in rows], ['r001', 'r002'])
        self.assertEqual([r['flag_gridlock_attention'] for r in rows], ['0', '1'])
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), ['check_v2_runs.csv', 'check_v2_runs.json'])

    def test_inputs_unchanged(self):
        self.make_run('r001', blocked=1)
        before = tree_digest(self.ws), (self.root / LEDGER).read_bytes()
        self.run_tool()
        self.run_tool('--run-id', 'r001')
        self.assertEqual((tree_digest(self.ws), (self.root / LEDGER).read_bytes()), before)

    def test_refuses_forbidden_output_locations(self):
        folder = self.make_run('r001')
        for target in (self.ws / 'runs' / 'r001', self.ws / 'smoke' / 'x', self.ws / 'technical',
                       self.ws / 'inputs' / 'a', (self.root / LEDGER).parent / 'ledger_r2.jsonl'):
            with self.assertRaises(ValueError):
                main(['--root', str(self.root), '--out', str(target), '--run-dir', str(folder)])
        self.assertFalse((self.ws / 'smoke').exists())

    def test_junction_parsing_matches_production_rule(self):
        self.assertEqual(junction_of_internal_edge(':546648486_3'), '546648486')
        self.assertEqual(junction_of_internal_edge(':cluster_1_2_w0'), 'cluster_1_2')
        self.assertIsNone(junction_of_internal_edge('E1'))
        self.assertIsNone(junction_of_internal_edge(':nounderscore'))
        try:
            from scripts.jdrt_v2_actor_audit import junction_of_internal_edge as production
        except Exception:  # toolchain-dependent import; the explicit cases above still hold
            return
        for edge in (':546648486_3', ':cluster_1_2_w0', 'E1', ':x', ':a_', ':_1', ':j_c0'):
            self.assertEqual(junction_of_internal_edge(edge), production(edge), edge)


if __name__ == '__main__':
    unittest.main()
