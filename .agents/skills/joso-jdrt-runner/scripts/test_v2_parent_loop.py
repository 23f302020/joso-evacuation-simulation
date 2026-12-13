"""Parent loop series adapter (--series v2|rehearsal): artificial fake v2 sequence only.

The v1 behaviour is covered, unchanged, by test_choice_parent_loop.py.
"""
import json
from pathlib import Path
import tempfile
import unittest

import choice_parent_loop as parent
import v2_series

EXPECTED = {'status': 'COMPLETED_REGISTERED_SCOPE_PENDING_ANALYSIS', 'completed': 1, 'goal_complete': False}
CORE_CONFIG = '04_プログラム/config/jdrt_corrected_dynamic_v2_core.json'
CHECKPOINTS = [2, 23, 46, 69, 92]


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')


class V2World:
    """Temporary root with an artificial v2 core config, READY input cells and a fake v2 sequence."""

    def __init__(self, root, series='v2', cells=4, recorded=1):
        self.root, self.series = Path(root).resolve(), series
        cfg = {'schema': 'jdrt_v2_core_execution_v1', 'series_id': 'art_v2', 'protocol': 'art_v2',
               'registration_id': 'art_v2', 'workspace': 'exp/ws', 'run_id_digits': 3,
               'record_files': ['rec/v2.md', 'rec/v2.jsonl'],
               'rehearsal': {'protocol': 'art_v2_reh', 'registration_id': 'art_v2_reh_tech',
                             'workspace': 'exp/reh', 'default_cell_count': 3, 'default_end_sec': 1800}}
        write(self.root / CORE_CONFIG, cfg)
        cell_rows = [{'cell_id': f'S{i % 23}_seed{i // 23}', 'setting': f'S{i % 23}', 'seed': i // 23,
                      'scenario': 'R0', 'destination_policy': 'facility_first', 'demand_level': None}
                     for i in range(cells)]
        write(self.root / 'exp/ws/inputs/in1/cells.json', cell_rows)
        write(self.root / 'exp/ws/preflight_ready.json', {'status': 'READY', 'input_id': 'in1'})
        if series == 'rehearsal':
            write(self.root / 'exp/reh/p1/plan.json', {
                'schema': 'jdrt_v2_rehearsal_plan_v1', 'plan_id': 'p1', 'input_id': 'in1',
                'protocol': 'art_v2_reh', 'registration_id': 'art_v2_reh_tech', 'cells': cell_rows,
                'end_sec': 300, 'research_record_permitted': False})
        self.cfg = v2_series.view(self.root, series, 'p1' if series == 'rehearsal' else None)
        self.workspace = self.root / self.cfg['workspace']
        self.ledger_path = self.root / self.cfg['record_files'][-1]
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        self.ledger_path.write_text('', encoding='utf-8')
        for index in range(recorded):
            self.append_row(index, f'old{index + 1:03d}')
        self.prior = self.workspace / 'core_sequence_evidence/seed/seed_record2_readback.json'
        write(self.prior, self.proof(self.rows()))
        self.plan, self.calls = [], []

    def append_row(self, index, run_id):
        row = {'protocol': self.cfg['protocol'], 'registration_id': self.cfg['registration_id'],
               'purpose': self.cfg['purpose'], 'cell_id': self.cfg['cells'][index]['cell_id'], 'run_id': run_id,
               'validation_status': 'PASS'}
        with self.ledger_path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(row) + '\n')

    def rows(self):
        return [json.loads(x) for x in self.ledger_path.read_text(encoding='utf-8').splitlines() if x.strip()]

    def next_cell(self, count):
        return self.cfg['cells'][count] if count < len(self.cfg['cells']) else None

    def proof(self, rows):
        return {'status': v2_series.READBACK_STATUS, 'run_id': rows[-1]['run_id'],
                'registration_id': self.cfg['registration_id'], 'recorded_cells': len(rows),
                'formal_row': rows[-1], 'record_single_marker': True,
                'unique_current_registration_ledger': True, 'source_current': True,
                'all_status_holds_clear_at_finish': True,
                'original_and_record_validation_checks_differ': [], 'next_cell': self.next_cell(len(rows))}

    def runner(self, argv, stdout_path, stderr_path, cwd):
        self.calls.append(list(argv))
        mode = self.plan.pop(0) if self.plan else 'ok'
        sid = argv[argv.index('--sequence-id') + 1]
        prefix = argv[argv.index('--prefix') + 1]
        count = int(argv[argv.index('--expected-recorded') + 1])
        run_id = prefix + str(count + 1).zfill(3)
        operation = self.workspace / 'driver_logs/core_sequences' / sid
        evidence = self.workspace / 'core_sequence_evidence' / sid
        operation.mkdir(parents=True)
        evidence.mkdir(parents=True)
        Path(stderr_path).write_text('', encoding='utf-8')
        self.append_row(count, run_id)
        rows = self.rows()
        proof = self.proof(rows)
        if mode == 'bad_readback':
            proof['record_single_marker'] = False
        readback = evidence / (run_id + '_record2_readback.json')
        write(readback, proof)
        status = dict(registered_cells=len(self.cfg['cells']), recorded_cells=len(rows),
                      next_cell=self.next_cell(len(rows)), core_ready=True,
                      core_start_available=self.next_cell(len(rows)) is not None,
                      **{key: [] for key in v2_series.HOLDS})
        status_log = operation / '0040.stdout.log'
        write(status_log, status)
        write(operation / 'state.json', {
            'status': EXPECTED['status'], 'phase': 'readback', 'active': None, 'goal_complete': False,
            'completed': [{'run_id': run_id, 'cell': self.cfg['cells'][count], 'readback': readback.as_posix()}],
            'command': {'argv': ['python', 'jdrt_v2_cli.py', 'core', 'status'], 'stdout': status_log.as_posix(),
                        'exit_code': 0}})
        Path(stdout_path).write_text(json.dumps(EXPECTED) + '\n', encoding='utf-8')
        return 0


class Harness(unittest.TestCase):
    series = 'v2'

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.events = []

    def world(self, **kwargs):
        self.w = V2World(self.temp.name, self.series, **kwargs)
        return self.w

    def loop(self, settings=None, prefix='cv2a'):
        loop = parent.ParentLoop(self.w.root, prefix, prior_readback=self.w.prior, settings_path=settings,
                                 runner=self.w.runner, event_writer=lambda k, t, e: self.events.append((k, t, e)) or 'x',
                                 monitor_check=lambda: {'observation_age_sec': 1},
                                 series=self.series, plan_id='p1' if self.series == 'rehearsal' else None)
        loop.mail_check = lambda: {'mail_path': 'ready'}
        return loop

    def stops(self):
        folder = self.w.workspace / parent.PARENT_DIR / 'stops'
        return [json.loads(p.read_text(encoding='utf-8')) for p in sorted(folder.glob('*.json'))
                if p.name.count('.') == 1] if folder.exists() else []


class V2SeriesTests(Harness):
    def test_runs_the_v2_sequence_with_three_digit_ids_until_complete(self):
        self.world()
        self.assertEqual(self.loop().run(), parent.EXIT_COMPLETE)
        self.assertEqual([r['run_id'] for r in self.w.rows()], ['old001', 'cv2a002', 'cv2a003', 'cv2a004'])
        argv = self.w.calls[0]
        self.assertTrue(argv[4].endswith('v2_core_sequence.py'))
        self.assertEqual(argv[argv.index('--series') + 1], 'v2')
        second = self.w.calls[1]
        self.assertTrue(second[second.index('--prior-readback') + 1].endswith('cv2a002_record2_readback.json'))
        self.assertEqual([e[0] for e in self.events], ['all_complete'])
        self.assertEqual(self.events[0][2]['registration_id'], 'art_v2')
        self.assertTrue((self.w.workspace / parent.PARENT_DIR / 'parent_complete.json').exists())

    def test_design_checkpoints_are_valid_for_115_cells_and_stop_at_two(self):
        self.world(cells=115, recorded=1)
        settings = Path(self.temp.name) / 'settings.json'
        write(settings, {'schema': parent.SETTINGS_SCHEMA, 'checkpoint_recorded_counts': CHECKPOINTS})
        self.assertEqual(self.loop(settings).run(), parent.EXIT_STOPPED)
        self.assertEqual([r['run_id'] for r in self.w.rows()][-1], 'cv2a002')
        stop = self.stops()[-1]
        self.assertEqual((stop['code'], stop['evidence']['recorded_cells']), ('CHECKPOINT_REACHED', 2))

    def test_the_115th_cell_completes_the_registered_scope(self):
        self.world(cells=115, recorded=114)
        self.assertEqual(self.loop().run(), parent.EXIT_COMPLETE)
        self.assertEqual(self.w.rows()[-1]['run_id'], 'cv2a115')
        self.assertEqual(len(self.w.calls), 1)

    def test_bad_v2_readback_stops_and_preserves(self):
        self.world()
        self.w.plan = ['bad_readback']
        self.assertEqual(self.loop().run(), parent.EXIT_STOPPED)
        self.assertEqual(self.stops()[-1]['code'], 'READBACK_MISMATCH')
        self.assertEqual(len(self.w.calls), 1)

    def test_missing_ready_is_a_usage_error_not_an_empty_completion(self):
        self.world()
        (self.w.workspace / 'preflight_ready.json').unlink()
        with self.assertRaises(parent.UsageError):
            self.loop()
        self.assertEqual(self.w.calls, [])

    def test_show_and_ack_use_the_v2_workspace(self):
        self.world()
        self.w.plan = ['bad_readback']
        self.loop().run()
        stop_id = self.stops()[-1]['stop_id']
        shown = parent.show(self.w.root, series='v2')
        self.assertEqual([s['stop_id'] for s in shown['stops']], [stop_id])
        parent.acknowledge(self.w.root, stop_id, 'artificial review', series='v2')
        self.assertEqual(parent.show(self.w.root, series='v2')['stops'][0]['acknowledged'], True)

    def test_v2_error_texts_get_detail_codes(self):
        """Review L4: v2 texts are classified; the v1 texts keep their codes."""
        self.assertEqual(parent.classify_sequence_error(
            'Previous complete two-file readback and actual ordered ledger required'), 'READBACK_MISMATCH')
        self.assertEqual(parent.classify_sequence_error(
            'Previous complete seven-file readback and actual ordered ledger required'), 'READBACK_MISMATCH')
        self.assertEqual(parent.classify_sequence_error('Registered v2 cells required'), 'REGISTRATION_CHANGED')
        self.assertEqual(parent.classify_sequence_error('Series v2 or rehearsal only'), 'SCOPE_REFUSED')

    def test_unknown_series_is_refused(self):
        self.world()
        with self.assertRaises(parent.UsageError):
            parent.series_adapter('v3')


class RehearsalSeriesTests(Harness):
    series = 'rehearsal'

    def test_rehearsal_runs_inside_its_plan_workspace(self):
        self.world(cells=3, recorded=1)
        self.assertEqual(self.loop().run(), parent.EXIT_COMPLETE)
        self.assertTrue(self.w.ledger_path.resolve().is_relative_to(self.w.workspace))
        self.assertEqual(self.w.workspace, (Path(self.temp.name) / 'exp/reh/p1').resolve())
        argv = self.w.calls[0]
        self.assertEqual((argv[argv.index('--series') + 1], argv[argv.index('--plan-id') + 1]), ('rehearsal', 'p1'))
        self.assertEqual(self.events[-1][2]['registration_id'], 'art_v2_reh_tech')
        self.assertFalse((Path(self.temp.name) / 'rec/v2.jsonl').exists())

    def test_missing_plan_is_a_usage_error(self):
        self.world(cells=3, recorded=1)
        with self.assertRaises(parent.UsageError):
            parent.ParentLoop(self.w.root, 'x', series='rehearsal', plan_id='nope')


if __name__ == '__main__':
    unittest.main()
