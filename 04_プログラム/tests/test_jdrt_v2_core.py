"""v2 core gateway (jdrt_v2_core): artificial workspaces only; no SUMO, no research files."""
from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import jdrt_v2_core as core

IMPLEMENTATION = {'04_プログラム/scripts/jdrt_v2_artificial.py': 'a' * 64}
# The identities an artificial READY receipt binds; rows must carry the same ones (review H1).
READY_BINDING = {'parameter_sha256': '1' * 64, 'input_manifest_sha256': 'b' * 64,
                 'formal_registration_sha256': '5' * 64}


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')


def cells(count=3):
    return tuple(dict(cell_id=f'S{i}_seed1', setting=f'S{i}', seed=1, scenario='R0',
                      destination_policy='facility_first', demand_level=None) for i in range(count))


def make_series(root, name='v2', count=3):
    experiments = root / 'exp'
    if name == 'v2':
        return core.Series(name='v2', root=root, protocol='artificial_v2', registration_id='artificial_v2',
                           purpose='core', research=True, workspace=experiments / 'ws',
                           record_files=(root / 'rec/record.md', root / 'rec/ledger.jsonl'),
                           cells=cells(count), end_sec=None, input_id='in1')
    plan = experiments / 'reh' / 'p1'
    return core.Series(name='rehearsal', root=root, protocol='artificial_v2_rehearsal',
                       registration_id='artificial_v2_rehearsal', purpose='rehearsal', research=False,
                       workspace=plan, record_files=(plan / 'records/record.md', plan / 'records/ledger.jsonl'),
                       cells=cells(count), end_sec=300, input_id='in1', plan_id='p1')


CORE_CONFIG = {'storage': {'headroom_factor': 2, 'margin_bytes': 10}, 'user_decisions': {}}


class FakeController(core.CoreController):
    """Hooks replaced: no processes, no SUMO, no heavy validator."""

    def __init__(self, series, ready=True, reserve=0):
        super().__init__(series, CORE_CONFIG)
        self.is_ready, self.reserve = ready, reserve
        self.spawned, self.validation = [], {}
        self.current = dict(IMPLEMENTATION)
        if series.research:
            write(series.workspace / 'preflight_ready.json',
                  {'status': 'READY', 'input_id': 'in1', 'storage': {'one_run_reserve_bytes': reserve},
                   **READY_BINDING})

    def implementation(self):
        return dict(self.current)

    def process_inventory(self):
        return []

    def ready_state(self):
        receipt = core.read_json(self.series.workspace / 'preflight_ready.json') if self.series.research else None
        return self.is_ready, receipt

    def spawn(self, command, stdout, stderr):
        self.spawned.append(command)
        return 999999

    def run_validator(self, run_id, folder, manifest):
        report = dict(status='PASS', run_id=run_id, purpose=manifest['purpose'],
                      manifest_sha256=core.file_sha(folder / 'manifest.json'),
                      core_adoption_permitted=self.series.research, checks={'artificial': True},
                      type4_outcomes={'admitted': 1})
        report.update(self.validation)
        return report


def complete_run(series, run_id, cell, status='COMPLETED', implementation=None, pid=None):
    manifest = dict(run_id=run_id, purpose=series.purpose, protocol=series.protocol,
                    registration_id=series.registration_id, status=status, pid=pid or 999999,
                    implementation_sha256=implementation or IMPLEMENTATION,
                    input_manifest_sha256='b' * 64, summary={'states': {'admitted': 1}}, **cell)
    write(series.workspace / 'runs' / run_id / 'manifest.json', manifest)
    return manifest


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.series = make_series(self.root)
        self.gate = FakeController(self.series)


class StatusTests(Base):
    def test_empty_series_offers_the_first_registered_cell(self):
        state = self.gate.status(with_ready=True)
        self.assertEqual(state['recorded_cells'], 0)
        self.assertEqual(state['next_cell'], self.series.cells[0])
        self.assertTrue(state['core_ready'] and state['core_start_available'])
        self.assertTrue(state['research_series'])
        for key in core.HOLDS:
            self.assertEqual(state[key], [], key)

    def test_holds_block_start(self):
        complete_run(self.series, 'r001', self.series.cells[0], status='RUNNING', pid=os.getpid())
        state = self.gate.status(with_ready=True)
        self.assertEqual(state['running'], ['r001'])
        self.assertFalse(state['core_start_available'])
        with self.assertRaisesRegex(RuntimeError, 'blocks'):
            self.gate.launch('r002')

    def test_failed_core_without_diagnosis_is_unresolved(self):
        complete_run(self.series, 'r001', self.series.cells[0], status='FAILED')
        self.assertEqual(self.gate.status()['unresolved_failures'], ['r001'])

    def test_foreign_running_manifest_in_another_workspace_blocks(self):
        other = make_series(self.root, 'rehearsal')
        complete_run(other, 'x001', other.cells[0], status='RUNNING')
        self.assertTrue(self.gate.status()['foreign_running_manifests'])


class LaunchTests(Base):
    def test_launch_requires_ready(self):
        self.gate.is_ready = False
        with self.assertRaisesRegex(RuntimeError, 'READY'):
            self.gate.launch('r001')
        self.assertEqual(self.gate.spawned, [])

    def test_launch_requires_storage_reserve(self):
        gate = FakeController(self.series, reserve=10 ** 30)
        with self.assertRaisesRegex(RuntimeError, 'storage'):
            gate.launch('r001')

    def test_launch_reserves_state_then_spawns_the_next_cell(self):
        result = self.gate.launch('r001')
        self.assertEqual((result['status'], result['cell_id']), ('STARTED', 'S0_seed1'))
        state = core.read_json(self.series.workspace / 'driver_logs/r001.state.json')
        self.assertEqual((state['status'], state['purpose'], state['series']), ('LAUNCHED', 'core', 'v2'))
        self.assertEqual(state['ready_sha256'], core.file_sha(self.series.workspace / 'preflight_ready.json'))
        command = self.gate.spawned[0]
        self.assertIn('execute', command)
        self.assertEqual(command[command.index('--series') + 1], 'v2')
        # A reserved but unexecuted launch now holds further starts.
        self.assertEqual(self.gate.status()['unresolved_launches'], ['r001'])

    def test_run_id_must_be_new_and_simple(self):
        for bad in ('', 'a/b', 'x' * 41):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.gate.launch(bad)
        (self.series.workspace / 'runs/r001').mkdir(parents=True)
        with self.assertRaisesRegex(RuntimeError, 'already been used'):
            self.gate.launch('r001')

    def test_writer_lock_and_recovery_lock_are_exclusive(self):
        with core.single_writer(self.series.workspace):
            with self.assertRaises(FileExistsError):
                self.gate.launch('r001')
        (self.series.workspace / 'driver_logs/recovery.lock').write_text('{}', encoding='utf-8')
        with self.assertRaisesRegex(RuntimeError, 'recovery'):
            self.gate.launch('r001')

    def test_all_recorded_returns_without_start(self):
        gate = FakeController(make_series(self.root, count=0))
        self.assertEqual(gate.launch('r001')['status'], 'ALL_RECORDED')

    def test_run_ids_use_three_digits(self):
        self.assertEqual(core.run_id_for('cv2a', 7, 3), 'cv2a007')
        self.assertEqual(core.run_id_for('cv2a', 115, 3), 'cv2a115')
        with self.assertRaises(ValueError):
            core.run_id_for('cv2a', 1000, 3)


class ExecuteTests(Base):
    def launch_state(self, **changes):
        state = dict(run_id='r001', cell_id='S0_seed1', purpose='core', series='v2', status='LAUNCHED',
                     pid=os.getpid(), implementation_sha256=IMPLEMENTATION,
                     ready_sha256=core.file_sha(self.series.workspace / 'preflight_ready.json'))
        state.update(changes)
        write(self.series.workspace / 'driver_logs/r001.state.json', state)

    def test_executor_runs_only_as_the_reserved_child_with_current_sources(self):
        calls = []
        self.gate.run_executor = lambda cell, run_id: calls.append((cell['cell_id'], run_id)) or {'status': 'COMPLETED'}
        self.launch_state()
        self.gate.execute('r001', 'S0_seed1')
        self.assertEqual(calls, [('S0_seed1', 'r001')])

    def test_changed_source_ready_or_cell_refuses(self):
        self.gate.run_executor = lambda cell, run_id: self.fail('must not run')
        for changes in ({'implementation_sha256': {'other.py': 'c' * 64}}, {'ready_sha256': 'd' * 64},
                        {'cell_id': 'S1_seed1'}, {'purpose': 'rehearsal'}):
            with self.subTest(changes=changes):
                self.launch_state(**changes)
                with self.assertRaisesRegex(RuntimeError, 'reserved child'):
                    self.gate.execute('r001', 'S0_seed1')


class ExecuteStateReadTests(Base):
    def test_execute_tolerates_a_transient_permission_error_on_the_launch_state(self):
        state = dict(run_id='r001', cell_id='S0_seed1', purpose='core', series='v2', status='LAUNCHED',
                     pid=os.getpid(), implementation_sha256=IMPLEMENTATION, plan_id=None,
                     ready_sha256=core.file_sha(self.series.workspace / 'preflight_ready.json'))
        path = self.series.workspace / 'driver_logs/r001.state.json'
        write(path, state)
        real, calls = core.read_json, []

        def flaky(target):
            if Path(target) == path and len(calls) < 2:
                calls.append(target)
                raise PermissionError('artificial replace in progress')
            return real(target)
        ran = []
        self.gate.run_executor = lambda cell, run_id: ran.append(run_id) or {'status': 'COMPLETED'}
        with patch.object(core, 'read_json', side_effect=flaky), patch.object(core.time, 'sleep'):
            self.gate.execute('r001', 'S0_seed1')
        self.assertEqual((len(calls), ran), (2, ['r001']))

    def test_execute_gives_up_after_a_bounded_wait(self):
        path = self.series.workspace / 'driver_logs/r001.state.json'
        write(path, {})
        with patch.object(core, 'read_json', side_effect=PermissionError('locked')), \
                patch.object(core.time, 'sleep'):
            with self.assertRaisesRegex(RuntimeError, 'launch state'):
                self.gate.execute('r001', 'S0_seed1')


class RecordTests(Base):
    def test_record_writes_two_files_once_and_counts_in_order(self):
        complete_run(self.series, 'r001', self.series.cells[0])
        result = self.gate.record('r001')
        self.assertEqual(result['status'], 'RECORDED')
        marker = core.marker(self.series, 'r001')
        self.assertEqual(self.series.record_files[0].read_text(encoding='utf-8').count(marker), 1)
        rows = [json.loads(x) for x in self.series.record_files[1].read_text(encoding='utf-8').splitlines()]
        self.assertEqual([r['run_id'] for r in rows], ['r001'])
        self.assertIs(rows[0]['core_adoption_permitted'], True)
        self.assertEqual(rows[0]['primary'], {'admitted': 1})  # copied from the report, never computed here
        state = self.gate.status()
        self.assertEqual((state['recorded_cells'], state['next_cell']), (1, self.series.cells[1]))
        self.assertEqual(self.gate.record('r001')['status'], 'ALREADY_RECORDED')

    def test_record_requires_pass_and_adoption(self):
        complete_run(self.series, 'r001', self.series.cells[0])
        for change in ({'status': 'INVALID'}, {'core_adoption_permitted': False}):
            with self.subTest(change=change):
                self.gate.validation = change
                with self.assertRaisesRegex(RuntimeError, 'PASS'):
                    self.gate.record('r001')
        self.assertFalse(self.series.record_files[1].exists())

    def test_record_refuses_out_of_order_cell(self):
        complete_run(self.series, 'r002', self.series.cells[1])
        with self.assertRaisesRegex(RuntimeError, 'order'):
            self.gate.record('r002')

    def test_failed_write_rolls_back_exact_bytes(self):
        complete_run(self.series, 'r001', self.series.cells[0])
        self.series.record_files[0].parent.mkdir(parents=True)
        self.series.record_files[0].write_text('# before\n', encoding='utf-8')
        original = self.series.record_files[0].read_bytes()
        with patch.object(core, 'verify_written', side_effect=RuntimeError('artificial verification failure')):
            with self.assertRaisesRegex(RuntimeError, 'artificial'):
                self.gate.record('r001')
        self.assertEqual(self.series.record_files[0].read_bytes(), original)
        self.assertFalse(self.series.record_files[1].exists())
        journal = next((self.series.workspace / 'record_transactions').glob('*/journal.json'))
        self.assertEqual(core.read_json(journal)['status'], 'ROLLED_BACK')

    def test_identity_change_after_record_is_reported(self):
        complete_run(self.series, 'r001', self.series.cells[0])
        self.gate.record('r001')
        self.gate.current = {'other.py': 'e' * 64}
        state = self.gate.status()
        self.assertEqual((state['recorded_cells'], state['record_identity_mismatch']), (0, ['r001']))

    def test_prepared_journal_blocks_and_recovery_restores(self):
        complete_run(self.series, 'r001', self.series.cells[0])
        transaction = self.series.workspace / 'record_transactions/r001_1'
        md, ledger = self.series.record_files
        md.parent.mkdir(parents=True)
        md.write_text('# before\n', encoding='utf-8')
        planned = b'# before\n\npartial'
        (transaction).mkdir(parents=True)
        (transaction / '0.before').write_bytes(md.read_bytes())
        (transaction / '0.planned').write_bytes(planned)
        (transaction / '1.planned').write_bytes(b'')
        files = [dict(path=md.relative_to(self.root).as_posix(), existed=True, backup='0.before',
                      sha256_before=core.file_sha(transaction / '0.before'), planned='0.planned',
                      sha256_planned=core.file_sha(transaction / '0.planned')),
                 dict(path=ledger.relative_to(self.root).as_posix(), existed=False, backup=None,
                      sha256_before=None, planned='1.planned', sha256_planned=core.file_sha(transaction / '1.planned'))]
        write(transaction / 'journal.json', dict(status='PREPARED', run_id='r001', pid=999999, files=files))
        md.write_bytes(planned)
        self.assertEqual(self.gate.status()['pending_record_journals'], ['r001_1'])
        with self.assertRaisesRegex(RuntimeError, 'blocks'):
            self.gate.record('r001')
        with self.assertRaises(ValueError):
            self.gate.recover_record('r001_1', ' ')
        result = self.gate.recover_record('r001_1', 'artificial crash')
        self.assertEqual(result['status'], 'RECOVERED_ROLLBACK')
        self.assertEqual(md.read_text(encoding='utf-8'), '# before\n')
        self.assertEqual(self.gate.status()['pending_record_journals'], [])


class ReadyBindingTests(Base):
    """Review H1: every row is bound to the READY input, parameters and registration it was recorded under."""

    def reissue_ready(self, **changes):
        path = self.series.workspace / 'preflight_ready.json'
        write(path, dict(core.read_json(path), **changes))

    def test_rows_carry_the_ready_binding(self):
        complete_run(self.series, 'r001', self.series.cells[0])
        self.gate.record('r001')
        row = json.loads(self.series.record_files[1].read_text(encoding='utf-8'))
        for key, value in READY_BINDING.items():
            self.assertEqual(row[key], value, key)
        self.assertEqual(row['ready_sha256'], core.file_sha(self.series.workspace / 'preflight_ready.json'))

    def test_reissued_ready_with_other_inputs_or_parameters_invalidates_old_rows(self):
        for key in READY_BINDING:
            with self.subTest(key=key):
                self.setUp()
                complete_run(self.series, 'r001', self.series.cells[0])
                self.gate.record('r001')
                self.reissue_ready(**{key: 'f' * 64})
                state = self.gate.status()
                self.assertEqual((state['recorded_cells'], state['record_identity_mismatch']), (0, ['r001']))
                complete_run(self.series, 'r002', self.series.cells[1])
                with self.assertRaises(RuntimeError):
                    self.gate.record('r002')
                self.assertEqual(len(self.series.record_files[1].read_text(encoding='utf-8').splitlines()), 1)

    def test_reissued_ready_with_the_same_binding_keeps_rows(self):
        complete_run(self.series, 'r001', self.series.cells[0])
        self.gate.record('r001')
        self.reissue_ready(test_source_sha256={'t.py': '9'})  # same inputs, parameters, registration
        self.assertEqual(self.gate.status()['recorded_cells'], 1)

    def test_record_refuses_a_run_built_from_another_input(self):
        complete_run(self.series, 'r001', self.series.cells[0])
        self.reissue_ready(input_manifest_sha256='c' * 64)
        with self.assertRaisesRegex(RuntimeError, 'READY'):
            self.gate.record('r001')
        self.assertFalse(self.series.record_files[1].exists())


class DurableRecordTests(Base):
    """Review M2/L1/L2: append-only ledger, fsync, exact rollback, unverified rollback is a hold."""

    def seed_records(self):
        md, ledger = self.series.record_files
        md.parent.mkdir(parents=True, exist_ok=True)
        md.write_bytes(b'# record\r\nkept bytes\n')
        return md, ledger

    def test_ledger_is_appended_not_rewritten_and_everything_is_fsynced(self):
        complete_run(self.series, 'r001', self.series.cells[0])
        complete_run(self.series, 'r002', self.series.cells[1])
        self.gate.record('r001')
        ledger = self.series.record_files[1]
        before = ledger.read_bytes()
        appended, synced = [], []
        real_append, real_fsync = core.append_bytes, os.fsync
        with patch.object(core, 'append_bytes', side_effect=lambda path, data: appended.append(
                (path, data)) or real_append(path, data)), \
                patch.object(core.os, 'fsync', side_effect=lambda fd: synced.append(fd) or real_fsync(fd)):
            self.gate.record('r002')
        after = ledger.read_bytes()
        self.assertTrue(after.startswith(before))
        tails = {path: data for path, data in appended}
        self.assertEqual(tails[ledger], after[len(before):])
        self.assertEqual(json.loads(tails[ledger])['run_id'], 'r002')
        # backups (2 before + 2 planned), journal twice, two targets at least
        self.assertGreaterEqual(len(synced), 8)

    def test_failed_append_restores_exact_original_bytes_of_both_files(self):
        md, ledger = self.seed_records()
        complete_run(self.series, 'r001', self.series.cells[0])
        self.gate.record('r001')
        original = {md: md.read_bytes(), ledger: ledger.read_bytes()}
        complete_run(self.series, 'r002', self.series.cells[1])
        with patch.object(core, 'verify_written', side_effect=RuntimeError('artificial verification failure')):
            with self.assertRaisesRegex(RuntimeError, 'artificial'):
                self.gate.record('r002')
        self.assertEqual({p: p.read_bytes() for p in original}, original)
        journal = sorted((self.series.workspace / 'record_transactions').glob('r002_*/journal.json'))[0]
        self.assertEqual((core.read_json(journal)['status'], core.read_json(journal)['rollback_verified']),
                         ('ROLLED_BACK', True))
        self.assertEqual(self.gate.status()['pending_record_journals'], [])

    def test_unconfirmed_rollback_blocks_writes_until_recovered(self):
        md, ledger = self.seed_records()
        original = md.read_bytes()
        complete_run(self.series, 'r001', self.series.cells[0])
        with patch.object(core, 'verify_written', side_effect=RuntimeError('artificial')), \
                patch.object(core, 'restore_exact', side_effect=OSError('artificial restore failure')):
            with self.assertRaises(RuntimeError):
                self.gate.record('r001')
        name = next((self.series.workspace / 'record_transactions').glob('r001_*')).name
        journal = core.read_json(self.series.workspace / 'record_transactions' / name / 'journal.json')
        self.assertEqual((journal['status'], journal['rollback_verified']), ('ROLLED_BACK', False))
        self.assertEqual(self.gate.status()['pending_record_journals'], [name])
        with self.assertRaisesRegex(RuntimeError, 'blocks'):
            self.gate.record('r001')
        result = self.gate.recover_record(name, 'artificial unconfirmed rollback')
        self.assertEqual(result['status'], 'RECOVERED_ROLLBACK')
        self.assertEqual(md.read_bytes(), original)
        self.assertFalse(ledger.exists())
        self.assertEqual(self.gate.status()['pending_record_journals'], [])

    def test_transaction_without_journal_is_a_named_hold_with_a_safe_recovery(self):
        md, _ = self.seed_records()
        folder = self.series.workspace / 'record_transactions/r001_1'
        folder.mkdir(parents=True)
        (folder / '0.before').write_bytes(md.read_bytes())
        state = self.gate.status()
        self.assertEqual(state['pending_record_journals'], ['r001_1'])
        self.assertIn('r001_1', state['record_journal_problems'])
        self.assertIn('journal.json', state['record_journal_problems']['r001_1'])
        md.write_bytes(b'changed afterwards')
        with self.assertRaisesRegex(RuntimeError, 'journal'):
            self.gate.recover_record('r001_1', 'artificial')
        md.write_bytes((folder / '0.before').read_bytes())
        result = self.gate.recover_record('r001_1', 'artificial crash before the journal')
        self.assertEqual(result['status'], 'ABANDONED_BEFORE_JOURNAL')
        self.assertEqual(self.gate.status()['pending_record_journals'], [])


class ForbiddenRecordPathTests(Base):
    """Review L5: the research series never writes v1 record files or the older JDRT-v2_* files."""

    def entry(self, series):
        return dict(purpose='core', validation_status='PASS', protocol=series.protocol,
                    registration_id=series.registration_id, run_id='r001', cell_id='S0_seed1',
                    core_adoption_permitted=True)

    def test_older_v2_series_files_are_refused(self):
        moved = core.Series(**{**self.series.__dict__,
                               'record_files': (self.root / 'rec/JDRT-v2_full実験記録.md',
                                                self.root / 'rec/JDRT-v2_セル検証台帳.jsonl')})
        with self.assertRaisesRegex(ValueError, 'older'):
            core.record_two_files(moved, self.entry(moved), 'text')
        self.assertFalse((self.root / 'rec').exists())

    def test_v1_record_files_are_refused(self):
        write(self.root / core.V1_CONFIG, {'record_files': ['rec/record.md', 'other/v1.jsonl']})
        with self.assertRaisesRegex(ValueError, 'v1'):
            core.record_two_files(self.series, self.entry(self.series), 'text')
        with self.assertRaisesRegex(ValueError, 'v1'):
            core.refuse_foreign_record_paths(self.root, self.series.record_files)


class RecoveryTests(Base):
    def test_orphan_running_is_preserved_as_failed_with_diagnosis(self):
        complete_run(self.series, 'r001', self.series.cells[0], status='RUNNING')
        with self.assertRaises(ValueError):
            self.gate.recover_run('r001', '')
        self.assertEqual(self.gate.recover_run('r001', 'artificial orphan')['status'], 'FAILED_PRESERVED')
        self.assertTrue((self.series.workspace / 'driver_logs/r001.diagnosis.json').exists())
        state = self.gate.status()
        self.assertEqual((state['running'], state['unresolved_failures']), ([], []))

    def test_reject_requires_a_stopped_unrecorded_run(self):
        complete_run(self.series, 'r001', self.series.cells[0])
        self.assertEqual(self.gate.recover_run('r001', 'artificial', reject=True)['status'], 'INVALID_PRESERVED')
        complete_run(self.series, 'r002', self.series.cells[0])
        self.gate.record('r002')
        with self.assertRaisesRegex(RuntimeError, 'accepted'):
            self.gate.recover_run('r002', 'artificial', reject=True)

    def test_orphan_technical_run_of_the_research_workspace_is_a_hold_until_recovered(self):
        write(self.series.workspace / 'smoke/s1/manifest.json',
              dict(run_id='s1', purpose='smoke', status='RUNNING', pid=999999))
        self.assertEqual(self.gate.status()['running'], ['s1'])
        with self.assertRaisesRegex(RuntimeError, 'blocks'):
            self.gate.launch('r001')
        with self.assertRaises(ValueError):
            self.gate.recover_run('s1', 'artificial', reject=True)  # reject is for core runs only
        self.assertEqual(self.gate.recover_run('s1', 'artificial orphan')['status'], 'FAILED_PRESERVED')
        self.assertEqual(self.gate.status()['running'], [])

    def test_launch_hold_is_released_only_by_explicit_recovery(self):
        write(self.series.workspace / 'driver_logs/r001.state.json',
              dict(run_id='r001', status='PREPARED', pid=None, parent_pid=999999))
        self.assertEqual(self.gate.status()['unresolved_launches'], ['r001'])
        with patch.object(core, 'pid_alive', return_value=False):
            self.gate.recover_launch('r001', 'artificial launcher crash')
        self.assertEqual(self.gate.status()['unresolved_launches'], [])

    def test_orphan_writer_is_preserved(self):
        write(self.series.workspace / 'driver_logs/writer.lock', {'pid': 999999})
        with patch.object(core, 'pid_alive', return_value=False):
            result = self.gate.recover_writer('artificial')
        self.assertEqual(result['status'], 'ORPHAN_WRITER_PRESERVED')
        self.assertFalse((self.series.workspace / 'driver_logs/writer.lock').exists())


class RehearsalTests(Base):
    def setUp(self):
        super().setUp()
        self.rehearsal = make_series(self.root, 'rehearsal')
        self.practice = FakeController(self.rehearsal)

    def test_rehearsal_records_stay_in_its_workspace_and_never_count_as_research(self):
        complete_run(self.rehearsal, 'x001', self.rehearsal.cells[0])
        self.assertEqual(self.practice.record('x001')['status'], 'RECORDED')
        rows = [json.loads(x) for x in self.rehearsal.record_files[1].read_text(encoding='utf-8').splitlines()]
        self.assertEqual(rows[0]['protocol'], 'artificial_v2_rehearsal')
        self.assertIs(rows[0]['core_adoption_permitted'], False)
        self.assertIs(rows[0]['research_record'], False)
        self.assertTrue(self.rehearsal.record_files[1].resolve().is_relative_to(self.rehearsal.workspace))
        self.assertEqual(self.practice.status()['recorded_cells'], 1)
        research = self.gate.status()
        self.assertEqual(research['recorded_cells'], 0)
        self.assertFalse(self.series.record_files[1].exists())
        with self.assertRaises(ValueError):
            self.gate.record('x001')  # a rehearsal run is not a run of the research series

    def test_rehearsal_never_accepts_adoption(self):
        complete_run(self.rehearsal, 'x001', self.rehearsal.cells[0])
        self.practice.validation = {'core_adoption_permitted': True}
        with self.assertRaisesRegex(RuntimeError, 'rehearsal'):
            self.practice.record('x001')

    def test_record_files_outside_the_rehearsal_workspace_are_refused(self):
        moved = core.Series(**{**self.rehearsal.__dict__,
                               'record_files': (self.root / 'rec/record.md', self.root / 'rec/ledger.jsonl')})
        entry = dict(purpose='rehearsal', validation_status='PASS', protocol=moved.protocol,
                     registration_id=moved.registration_id, run_id='x001', cell_id='S0_seed1',
                     core_adoption_permitted=False)
        with self.assertRaisesRegex(ValueError, 'workspace'):
            core.record_two_files(moved, entry, 'text')

    def test_research_ledger_rejects_a_rehearsal_row(self):
        row = dict(protocol='artificial_v2_rehearsal', registration_id='artificial_v2', purpose='rehearsal',
                   run_id='x001', cell_id='S0_seed1', validation_status='PASS', core_adoption_permitted=False)
        self.series.record_files[1].parent.mkdir(parents=True)
        self.series.record_files[1].write_text(json.dumps(row) + '\n', encoding='utf-8')
        with self.assertRaisesRegex(RuntimeError, 'foreign'):
            self.gate.status()

    def test_rehearsal_launch_passes_plan_and_needs_no_research_ready(self):
        self.practice.launch('x001')
        command = self.practice.spawned[0]
        self.assertEqual(command[command.index('--plan-id') + 1], 'p1')
        state = core.read_json(self.rehearsal.workspace / 'driver_logs/x001.state.json')
        self.assertEqual((state['purpose'], state['ready_sha256']), ('rehearsal', None))


OLD_IMPLEMENTATION = {'04_プログラム/scripts/jdrt_v2_artificial.py': 'c' * 64}


class SupersededRecordTests(unittest.TestCase):
    """Superseded records (2026-12-16, JD-20261216-v2-option-a-rerun-go)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.old = (self.root / 'old/record.md', self.root / 'old/ledger.jsonl')
        self.series = replace(make_series(self.root), superseded_records=(self.old,))
        self.gate = FakeController(self.series)
        self.old[0].parent.mkdir(parents=True)
        self.old[0].write_bytes(b'# old\n')
        self.old[1].write_bytes(b'')

    def supersede(self, run_id, cell, implementation=None, row_changes=None, status='COMPLETED'):
        complete_run(self.series, run_id, cell, status=status, implementation=implementation or OLD_IMPLEMENTATION)
        path = self.series.workspace / 'runs' / run_id / 'manifest.json'
        row = dict(run_id=run_id, cell_id=cell['cell_id'], manifest_sha256=core.file_sha(path),
                   implementation_sha256=implementation or OLD_IMPLEMENTATION, validation_status='PASS')
        row.update(row_changes or {})
        with self.old[1].open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(row, ensure_ascii=False) + '\n')
        return path

    def test_old_completed_run_is_excluded_without_hold(self):
        self.supersede('v001', self.series.cells[0])
        before = {p: p.read_bytes() for p in self.old}
        state = self.gate.status(with_ready=True)
        self.assertEqual(state['superseded_runs'], ['v001'])
        for key in core.HOLDS:
            self.assertEqual(state[key], [], key)
        self.assertTrue(state['core_start_available'])
        # Never an accepted cell: the first cell is still next.
        self.assertEqual((state['recorded_cells'], state['next_cell']), (0, self.series.cells[0]))
        self.assertEqual(self.gate.launch('r001')['cell_id'], self.series.cells[0]['cell_id'])
        self.assertEqual(before, {p: p.read_bytes() for p in self.old})

    def test_rerun_records_only_in_current_files(self):
        self.supersede('v001', self.series.cells[0])
        before = {p: p.read_bytes() for p in self.old}
        complete_run(self.series, 'r001', self.series.cells[0])
        self.assertEqual(self.gate.record('r001')['status'], 'RECORDED')
        state = self.gate.status()
        self.assertEqual((state['recorded_cells'], state['superseded_runs']), (1, ['v001']))
        self.assertEqual(before, {p: p.read_bytes() for p in self.old})

    def test_manifest_sha_mismatch_is_a_hold(self):
        path = self.supersede('v001', self.series.cells[0])
        manifest = core.read_json(path)
        manifest['note'] = 'changed'
        write(path, manifest)
        state = self.gate.status()
        self.assertEqual(state['superseded_mismatch'], ['v001'])
        self.assertEqual(state['unrecorded'], ['v001'])
        with self.assertRaisesRegex(RuntimeError, 'superseded_mismatch'):
            self.gate.launch('r001')

    def test_same_implementation_as_current_is_a_hold(self):
        self.supersede('v001', self.series.cells[0], implementation=IMPLEMENTATION)
        self.assertEqual(self.gate.status()['superseded_mismatch'], ['v001'])

    def test_missing_manifest_or_not_completed_is_a_hold(self):
        with self.old[1].open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(dict(run_id='v009', cell_id='S0_seed1', manifest_sha256='0' * 64,
                                         implementation_sha256=OLD_IMPLEMENTATION)) + '\n')
        self.supersede('v002', self.series.cells[1], status='FAILED')
        self.assertEqual(self.gate.status()['superseded_mismatch'], ['v009', 'v002'])

    def test_missing_superseded_ledger_is_a_hold(self):
        self.old[1].unlink()
        state = self.gate.status()
        self.assertEqual(state['superseded_mismatch'], ['missing:old/ledger.jsonl'])
        with self.assertRaisesRegex(RuntimeError, 'superseded_mismatch'):
            self.gate.launch('r001')

    def test_recover_and_reject_refuse_a_superseded_run(self):
        path = self.supersede('v001', self.series.cells[0])
        original = path.read_bytes()
        for reject in (False, True):
            with self.subTest(reject=reject), self.assertRaisesRegex(RuntimeError, 'preserved as evidence'):
                self.gate.recover_run('v001', 'test', reject=reject)
        self.assertEqual(path.read_bytes(), original)

    def test_superseded_reference_names_the_same_cell_only(self):
        path = self.supersede('v001', self.series.cells[0])
        complete_run(self.series, 'r001', self.series.cells[0])
        complete_run(self.series, 'r002', self.series.cells[1])
        self.assertEqual(self.gate.superseded_reference('r001', {'cell_id': 'S0_seed1'}),
                         {'run_id': 'v001', 'folder': path.parent.relative_to(self.root).as_posix(),
                          'manifest_sha256': core.file_sha(path)})
        self.assertIsNone(self.gate.superseded_reference('r002', {'cell_id': 'S1_seed1'}))
        self.assertIsNone(self.gate.superseded_reference('v001', {'cell_id': 'S0_seed1'}))

    def test_superseded_reference_refuses_when_rows_do_not_verify(self):
        self.supersede('v001', self.series.cells[0], implementation=IMPLEMENTATION)
        with self.assertRaisesRegex(RuntimeError, 'do not verify'):
            self.gate.superseded_reference('r001', {'cell_id': 'S0_seed1'})

    def add_second_set(self):
        """V2 amendment 2: a second superseded record set (r2), as after technical amendment 2."""
        self.old2 = (self.root / 'old2/record.md', self.root / 'old2/ledger.jsonl')
        self.old2[0].parent.mkdir(parents=True)
        self.old2[0].write_bytes(b'# old2\n')
        self.old2[1].write_bytes(b'')
        self.series = replace(self.series, superseded_records=(self.old, self.old2))
        self.gate = FakeController(self.series)

    def supersede2(self, run_id, cell, implementation=None):
        complete_run(self.series, run_id, cell, implementation=implementation or OLD_IMPLEMENTATION)
        path = self.series.workspace / 'runs' / run_id / 'manifest.json'
        row = dict(run_id=run_id, cell_id=cell['cell_id'], manifest_sha256=core.file_sha(path),
                   implementation_sha256=implementation or OLD_IMPLEMENTATION, validation_status='PASS')
        with self.old2[1].open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(row, ensure_ascii=False) + '\n')
        return path

    def test_two_sets_reference_every_superseded_run_of_the_cell(self):
        """V2 amendment 2: a cell superseded in both sets gives both references, never an error or a skip."""
        self.add_second_set()
        old = self.supersede('v001', self.series.cells[0])
        newer = self.supersede2('w001', self.series.cells[0], implementation={'x.py': 'd' * 64})
        self.supersede2('w002', self.series.cells[1])
        complete_run(self.series, 'r001', self.series.cells[0])
        self.assertEqual(self.gate.superseded_reference('r001', {'cell_id': 'S0_seed1'}), [
            {'run_id': 'v001', 'folder': old.parent.relative_to(self.root).as_posix(),
             'manifest_sha256': core.file_sha(old)},
            {'run_id': 'w001', 'folder': newer.parent.relative_to(self.root).as_posix(),
             'manifest_sha256': core.file_sha(newer)}])
        # One match keeps the single form of amendment 1.
        self.assertEqual(self.gate.superseded_reference('r002', {'cell_id': 'S1_seed1'})['run_id'], 'w002')
        # A superseded run validated under its own ID (a precheck copy) never references itself.
        self.assertEqual(self.gate.superseded_reference('w001', {'cell_id': 'S0_seed1'})['run_id'], 'v001')

    def test_two_sets_status_and_unrecorded_invalid_run(self):
        """V2 amendment 2: both sets count as superseded; an INVALID run in no ledger (like c024) stays a hold
        until rejected, and reject is allowed for it but not for a superseded run."""
        self.add_second_set()
        self.supersede('v001', self.series.cells[0])
        self.supersede2('w001', self.series.cells[0], implementation={'x.py': 'd' * 64})
        self.supersede2('w002', self.series.cells[1])
        complete_run(self.series, 'w024', self.series.cells[2], status='INVALID')
        before = {p: p.read_bytes() for p in (*self.old, *self.old2)}
        state = self.gate.status(with_ready=True)
        self.assertEqual(state['superseded_runs'], ['v001', 'w001', 'w002'])
        self.assertEqual(state['superseded_mismatch'], [])
        self.assertEqual(state['unresolved_failures'], ['w024'])
        self.assertEqual((state['recorded_cells'], state['next_cell']), (0, self.series.cells[0]))
        self.assertEqual(self.gate.superseded_run_ids(), {'v001', 'w001', 'w002'})
        with self.assertRaisesRegex(RuntimeError, 'preserved as evidence'):
            self.gate.recover_run('w001', 'test', reject=True)
        self.assertEqual(self.gate.recover_run('w024', 'native warning', reject=True)['status'], 'INVALID_PRESERVED')
        state = self.gate.status(with_ready=True)
        self.assertEqual(state['unresolved_failures'], [])
        self.assertTrue(state['core_start_available'])
        self.assertEqual(before, {p: p.read_bytes() for p in (*self.old, *self.old2)})

    def test_two_sets_same_run_in_both_is_a_hold(self):
        """V2 amendment 2: a run ID named by both superseded ledgers is a mismatch, not silently merged."""
        self.add_second_set()
        self.supersede('v001', self.series.cells[0])
        self.old2[1].write_bytes(self.old[1].read_bytes())
        self.assertEqual(self.gate.status()['superseded_mismatch'], ['v001'])
        with self.assertRaisesRegex(RuntimeError, 'do not verify'):
            self.gate.superseded_reference('r001', {'cell_id': 'S0_seed1'})

    def test_series_view_refuses_a_superseded_path_equal_to_a_current_record_file(self):
        cfg = {'protocol': 'pv2', 'registration_id': 'pv2', 'workspace': 'exp/view', 'run_id_digits': 3,
               'record_files': ['rec/a.md', 'rec/a.jsonl'],
               'superseded_records': [{'record_files': ['old/a.md', 'rec/a.jsonl'], 'reason': 'r', 'decided': 'd'}]}
        with self.assertRaisesRegex(ValueError, 'current record file'):
            core.series_view(self.root, 'v2', core_config=cfg)
        cfg['superseded_records'][0]['record_files'] = ['old/a.md', 'old/a.jsonl']
        view = core.series_view(self.root, 'v2', core_config=cfg)
        self.assertEqual(view.superseded_records, ((self.root / 'old/a.md', self.root / 'old/a.jsonl'),))
        cfg['superseded_records'][0]['reason'] = ' '
        with self.assertRaisesRegex(ValueError, 'reason'):
            core.series_view(self.root, 'v2', core_config=cfg)


VALIDATOR = '04_プログラム/scripts/jdrt_v2_validate.py'
EXECUTOR = '04_プログラム/scripts/jdrt_v2_executor.py'
RUN_SOURCES = {VALIDATOR: 'a' * 64, EXECUTOR: 'e' * 64}
NEW_SOURCES = {VALIDATOR: 'b' * 64, EXECUTOR: 'e' * 64}


class RevalidationController(FakeController):
    """Fake validator that behaves like the real one for stored runs; no processes."""
    blocked = {}

    def __init__(self, series):
        super().__init__(series)
        self.current, self.validated = dict(NEW_SOURCES), []

    def run_validator(self, run_id, folder, manifest):
        report = super().run_validator(run_id, folder, manifest)
        if self.is_revalidated(manifest, self.current):
            binding = self.record_binding()
            report['revalidation'] = dict(validator_implementation_sha256=self.current,
                                          current_ready_sha256=binding['ready_sha256'],
                                          current_formal_registration_sha256=binding['formal_registration_sha256'])
        else:
            report['checks'] = {'current_implementation': manifest['implementation_sha256'] == self.current}
        blocked = self.blocked.get(run_id, [])
        report['actor_stream'] = dict(status='PASS', spillback_blocked_terminal_pedestrians=blocked,
                                      spillback_blocked_terminal_pedestrian_count=len(blocked))
        return report

    def validate_parallel(self, run_ids, workers):
        self.validated = list(run_ids)
        outcomes = {}
        for run_id in run_ids:
            try:
                outcomes[run_id] = self.validate(run_id)['validation_report']
            except RuntimeError as error:
                outcomes[run_id] = error
        return outcomes


def revalidation_workspace(root, recorded=2, count=4):
    """`recorded` runs in the earlier ledger and one more completed run that the earlier validator refused."""
    cfg = {'protocol': 'art', 'registration_id': 'art', 'workspace': 'exp/ws', 'run_id_digits': 3,
           'record_files': ['rec/r4.md', 'rec/r4.jsonl'], 'user_decisions': {},
           'storage': {'headroom_factor': 2, 'margin_bytes': 10},
           'revalidation': {'record_files': ['rec/r3.md', 'rec/r3.jsonl'], 'versions': [
                                {'differing_files': {VALIDATOR: 'a' * 64}, 'ready_sha256': '7' * 64,
                                 'formal_registration_sha256': '8' * 64},
                                {'differing_files': {VALIDATOR: '9' * 64}, 'ready_sha256': '6' * 64,
                                 'formal_registration_sha256': '4' * 64}],
                            'older_record_files': [['rec/r2.md', 'rec/r2.jsonl']],
                            'earlier_recorded_runs': recorded,
                            'runs_without_earlier_record': [f'c{recorded + 1:03d}'], 'reason': 'r', 'decided': 'd'}}
    write(root / core.CORE_CONFIG, cfg)
    workspace = root / 'exp/ws'
    write(workspace / 'inputs/in1/cells.json', list(cells(count)))
    write(workspace / 'preflight_ready.json', {'status': 'READY', 'input_id': 'in1', **READY_BINDING,
                                               'storage': {'one_run_reserve_bytes': 0}})
    series = core.series_view(root, 'v2')
    rows = []
    for i in range(recorded + 1):
        run_id = f'c{i + 1:03d}'
        folder = workspace / 'runs' / run_id
        folder.mkdir(parents=True)
        (folder / 'actor_observations.csv.gz').write_bytes(b'x' * (i + 1))
        manifest = complete_run(series, run_id, series.cells[i], implementation=RUN_SOURCES)
        manifest.update(preflight_ready_sha256='7' * 64, formal_registration_sha256='8' * 64, output_sha256={
            'actor_observations.csv.gz': core.file_sha(folder / 'actor_observations.csv.gz')})
        write(folder / 'manifest.json', manifest)
        if i < recorded:
            report = dict(status='PASS', run_id=run_id, purpose='core', checks={'artificial': True},
                          manifest_sha256=core.file_sha(folder / 'manifest.json'), core_adoption_permitted=True,
                          type4_outcomes={'admitted': 1}, actor_stream={'status': 'PASS'})
            proof = workspace / 'validation' / f'core_{run_id}_20260101T000000000000.json'
            write(proof, report)
            rows.append(dict(run_id=run_id, cell_id=series.cells[i]['cell_id'], protocol='art', registration_id='art',
                             purpose='core', validation_status='PASS', core_adoption_permitted=True,
                             implementation_sha256=RUN_SOURCES, manifest_sha256=report['manifest_sha256'],
                             validation_report=proof.relative_to(root).as_posix(),
                             validation_report_sha256=core.file_sha(proof)))
    ledger = root / 'rec/r3.jsonl'
    ledger.parent.mkdir(parents=True)
    ledger.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')
    (root / 'rec/r3.md').write_text('# r3\n', encoding='utf-8')
    return series


class RevalidationTests(unittest.TestCase):
    """Technical amendment 3: stored output validated again by a changed validator, never rerun."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.series = revalidation_workspace(self.root)
        self.gate = RevalidationController(self.series)
        self.gate.blocked = {'c003': [{'actor_id': 'p'}]}
        self.r3 = {p: p.read_bytes() for p in self.series.revalidation['record_files']}

    def rows(self):
        return core._ledger_rows(self.series.record_files[1])

    def rewrite_earlier_report(self, run_id, **changes):
        """An earlier report with other values, correctly bound by the earlier ledger."""
        ledger = self.series.revalidation['record_files'][1]
        rows = core._ledger_rows(ledger)
        row = next(r for r in rows if r['run_id'] == run_id)
        proof = self.root / row['validation_report']
        write(proof, dict(core.read_json(proof), **changes))
        row['validation_report_sha256'] = core.file_sha(proof)
        ledger.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')

    def test_only_the_registered_difference_is_accepted(self):
        spec = self.series.revalidation
        self.assertEqual(core.validator_only_change(RUN_SOURCES, NEW_SOURCES, spec), spec['versions'][0])
        second = core.validator_only_change({**RUN_SOURCES, VALIDATOR: '9' * 64}, NEW_SOURCES, spec)
        self.assertEqual((second['ready_sha256'], second['formal_registration_sha256']), ('6' * 64, '4' * 64))
        for name, run, current in (
                ('executor differs too', {**RUN_SOURCES, EXECUTOR: 'f' * 64}, NEW_SOURCES),
                ('another earlier validator', {**RUN_SOURCES, VALIDATOR: 'c' * 64}, NEW_SOURCES),
                ('source added', RUN_SOURCES, {**NEW_SOURCES, 'x.py': '1' * 64}),
                ('source removed', {**RUN_SOURCES, 'x.py': '1' * 64}, NEW_SOURCES),
                ('nothing differs', NEW_SOURCES, NEW_SOURCES), ('not a mapping', None, NEW_SOURCES)):
            with self.subTest(name):
                self.assertIsNone(core.validator_only_change(run, current, spec))
        self.assertIsNone(core.validator_only_change(RUN_SOURCES, NEW_SOURCES, None))

    def test_registration_refuses_execution_files_and_shared_record_files(self):
        cfg = core.load_core_config(self.root)
        first, second = cfg['revalidation']['versions']
        for name, change in (('execution file', {'versions': [first, dict(second, differing_files={EXECUTOR: 'a' * 64})]}),
                             ('empty', {'versions': [dict(first, differing_files={})]}), ('none', {'versions': []}),
                             ('short SHA', {'versions': [dict(first, ready_sha256='abc')]}),
                             ('same version twice', {'versions': [first, dict(first, ready_sha256='1' * 64)]}),
                             ('older is current', {'older_record_files': [cfg['record_files']]}),
                             ('older is earlier', {'older_record_files': [cfg['revalidation']['record_files']]}),
                             ('current record files', {'record_files': cfg['record_files']}), ('reason', {'reason': ' '})):
            with self.subTest(name), self.assertRaises(ValueError):
                core.series_view(self.root, 'v2', core_config=dict(cfg, revalidation={**cfg['revalidation'], **change}))

    def test_every_validator_side_file_exists_and_none_is_imported_by_the_executor(self):
        root = Path(core.__file__).resolve().parents[2]
        for name in core.VALIDATOR_SIDE:
            self.assertTrue((root / name).is_file(), name)
        import subprocess
        import sys
        code = ('import sys; import scripts.jdrt_v2_executor; '
                'print("\\n".join(m for m in sys.modules if m.startswith("scripts.")))')
        loaded = subprocess.run([sys.executable, '-B', '-c', code], cwd=root / '04_プログラム', check=True,
                                stdin=subprocess.DEVNULL, capture_output=True, text=True).stdout.split()
        self.assertIn('scripts.jdrt_v2_policy', loaded)
        for name in core.VALIDATOR_SIDE:
            self.assertNotIn('scripts.' + Path(name).stem, loaded)

    def test_all_runs_are_revalidated_and_recorded_without_touching_the_earlier_files(self):
        with self.assertRaisesRegex(RuntimeError, 'unrecorded'):
            self.gate.launch('c004')
        result = self.gate.revalidate(2, record=True)
        self.assertEqual((result['status'], result['recorded_cells']), ('RECORDED', 3))
        self.assertEqual(self.gate.validated, ['c003', 'c002', 'c001'])  # largest first
        rows = self.rows()
        self.assertEqual([r['run_id'] for r in rows], ['c001', 'c002', 'c003'])
        for row in rows:
            self.assertEqual((row['implementation_sha256'], row['validator_implementation_sha256']),
                             (RUN_SOURCES, NEW_SOURCES))
            self.assertEqual((row['run_ready_sha256'], row['formal_registration_sha256']), ('7' * 64, '5' * 64))
        self.assertEqual([r['earlier_record'] for r in rows], ['rec/r3.jsonl', 'rec/r3.jsonl', None])
        self.assertEqual(self.r3, {p: p.read_bytes() for p in self.r3})
        text = self.series.record_files[0].read_text(encoding='utf-8')
        self.assertEqual(text.count('シミュレーションは再実行していない'), 3)
        self.assertEqual(self.gate.launch('c004')['cell_id'], 'S3_seed1')

    def test_runs_of_two_earlier_versions_are_revalidated_together(self):
        """Technical amendment 4: c003 was started under a later version than c001 and c002."""
        path = self.gate.workspace / 'runs/c003/manifest.json'
        sources = {**RUN_SOURCES, VALIDATOR: '9' * 64}
        write(path, dict(core.read_json(path), implementation_sha256=sources, preflight_ready_sha256='6' * 64,
                         formal_registration_sha256='4' * 64))
        self.assertEqual(self.gate.revalidate(2, record=True)['status'], 'RECORDED')
        self.assertEqual([(r['run_ready_sha256'], r['implementation_sha256'][VALIDATOR]) for r in self.rows()],
                         [('7' * 64, 'a' * 64)] * 2 + [('6' * 64, '9' * 64)])
        self.assertEqual(self.gate.status()['record_identity_mismatch'], [])

    def test_an_earlier_report_that_was_itself_a_revalidation_is_compared(self):
        blocked = [{'actor_id': 'p'}]
        actor = {'status': 'PASS', 'spillback_blocked_terminal_pedestrians': blocked,
                 'spillback_blocked_terminal_pedestrian_count': 1}
        self.rewrite_earlier_report('c001', revalidation={'validator_implementation_sha256': 'old'}, actor_stream=actor)
        result = self.gate.revalidate(2, record=True)  # the new report no longer finds the vehicle
        self.assertEqual(result['runs'][0]['problems'],
                         ['changed:actor_stream.spillback_blocked_terminal_pedestrian_count',
                          'changed:actor_stream.spillback_blocked_terminal_pedestrians'])
        self.gate.blocked = {'c001': blocked, 'c003': blocked}
        self.assertEqual(core.report_differences({'actor_stream': actor}, {'actor_stream': dict(
            actor, succession_blocked_terminal_pedestrians=[], succession_blocked_terminal_pedestrian_count=0)}), [])
        self.assertEqual(core.report_differences({'actor_stream': actor}, {'actor_stream': dict(
            actor, succession_blocked_terminal_pedestrians=blocked, succession_blocked_terminal_pedestrian_count=1)}),
            ['not_empty:actor_stream.succession_blocked_terminal_pedestrians',
             'not_empty:actor_stream.succession_blocked_terminal_pedestrian_count'])

    def test_a_new_run_after_the_revalidation_is_recorded_as_usual(self):
        self.gate.revalidate(1, record=True)
        complete_run(self.series, 'c004', self.series.cells[3], implementation=NEW_SOURCES)
        self.assertEqual(self.gate.record('c004')['status'], 'RECORDED')
        self.assertNotIn('validator_implementation_sha256', self.rows()[-1])
        self.assertEqual(self.gate.status()['recorded_cells'], 4)

    def test_without_record_nothing_is_written_and_the_reports_are_reused(self):
        self.assertEqual(self.gate.revalidate(2)['status'], 'ALL_PASS_NOT_RECORDED')
        self.assertFalse(self.series.record_files[1].exists())
        result = self.gate.revalidate(2, record=True)
        self.assertEqual((result['status'], result['validated_now']), ('RECORDED', 0))

    def test_interrupted_recording_resumes(self):
        self.gate.revalidate(2)
        report = core.read_json(max(self.gate.workspace.glob('validation/revalidation_*.json')))['runs'][0]
        self.gate.record('c001', report['validation_report'])
        result = self.gate.revalidate(2, record=True)
        self.assertEqual([r['record'] for r in result['runs']], ['ALREADY_RECORDED', 'RECORDED', 'RECORDED'])

    def test_a_changed_validator_or_ready_does_not_reuse_reports(self):
        self.gate.revalidate(2)
        receipt = self.gate.workspace / 'preflight_ready.json'
        write(receipt, dict(core.read_json(receipt), note='issued again'))
        self.assertEqual(self.gate.revalidate(2)['validated_now'], 3)
        self.gate.current = {**NEW_SOURCES, VALIDATOR: 'd' * 64}
        self.assertEqual(self.gate.revalidate(2)['validated_now'], 3)

    def test_any_difference_from_the_earlier_report_records_nothing(self):
        for name, change, problem in (
                ('value', dict(type4_outcomes={'admitted': 2}), 'changed:type4_outcomes.admitted'),
                ('missing field', dict(extra=1), 'removed:extra'),
                ('type', dict(checks={'artificial': 1}), 'changed:checks.artificial')):
            with self.subTest(name):
                self.rewrite_earlier_report('c002', **change)
                result = self.gate.revalidate(2, record=True)
                self.assertEqual(result['status'], 'STOPPED_NOTHING_RECORDED')
                self.assertEqual([r['problems'] for r in result['runs']], [[], [problem], []])
                self.assertFalse(self.series.record_files[1].exists())
                self.rewrite_earlier_report('c002', type4_outcomes={'admitted': 1}, checks={'artificial': True})
                proof = self.gate.workspace / 'validation/core_c002_20260101T000000000000.json'
                clean = core.read_json(proof)
                clean.pop('extra', None)
                write(proof, clean)
                self.rewrite_earlier_report('c002')

    def test_a_new_spillback_in_an_already_passed_run_stops(self):
        self.gate.blocked = {'c001': [{'actor_id': 'p'}]}
        result = self.gate.revalidate(2, record=True)
        self.assertEqual(result['status'], 'STOPPED_NOTHING_RECORDED')
        self.assertIn('not_empty:actor_stream.spillback_blocked_terminal_pedestrians', result['runs'][0]['problems'])
        with self.assertRaisesRegex(RuntimeError, 'differs from the earlier report'):
            self.gate.record('c001')

    def test_an_invalid_or_crashed_validation_records_nothing(self):
        self.gate.validation = {'status': 'INVALID', 'checks': {'artificial': False}, 'core_adoption_permitted': False}
        result = self.gate.revalidate(2, record=True)
        self.assertEqual(result['status'], 'STOPPED_NOTHING_RECORDED')
        self.assertIn('check:artificial', result['runs'][2]['problems'])
        self.gate.validation = {}
        with patch.object(self.gate, 'validate_parallel',
                          return_value={r: MemoryError('worker') for r in ('c001', 'c002', 'c003')}):
            write(self.gate.workspace / 'preflight_ready.json', dict(
                core.read_json(self.gate.workspace / 'preflight_ready.json'), note='x'))
            result = self.gate.revalidate(2, record=True)
        self.assertEqual(result['runs'][0]['problems'], ['MemoryError: worker'])
        self.assertFalse(self.series.record_files[1].exists())

    def test_changed_output_or_foreign_report_is_never_recorded(self):
        self.gate.revalidate(2)
        runs = core.read_json(max(self.gate.workspace.glob('validation/revalidation_*.json')))['runs']
        with self.assertRaisesRegex(RuntimeError, 'another run'):
            self.gate.record('c001', runs[1]['validation_report'])
        with self.assertRaisesRegex(RuntimeError, 'validation folder'):
            self.gate.record('c001', 'exp/ws/runs/c001/manifest.json')
        (self.gate.workspace / 'runs/c001/actor_observations.csv.gz').write_bytes(b'changed')
        with self.assertRaisesRegex(RuntimeError, 'output changed'):
            self.gate.record('c001', runs[0]['validation_report'])
        self.assertFalse(self.series.record_files[1].exists())

    def test_an_empty_or_cut_earlier_ledger_refuses_everywhere(self):
        ledger = self.series.revalidation['record_files'][1]
        self.gate.blocked = {'c002': [{'actor_id': 'p'}]}
        for data in (b'', ledger.read_bytes().splitlines(True)[0]):
            ledger.write_bytes(data)
            for call in (lambda: self.gate.revalidate(2, record=True), lambda: self.gate.record('c001')):
                with self.subTest(len(data)), self.assertRaisesRegex(RuntimeError, 'registered: 2'):
                    call()
        self.assertFalse(self.series.record_files[1].exists())

    def test_the_run_without_an_earlier_record_must_be_the_registered_one(self):
        manifest = self.gate.workspace / 'runs/c003/manifest.json'
        write(manifest, dict(core.read_json(manifest), status='INVALID'))
        with self.assertRaisesRegex(RuntimeError, 'without an earlier record'):
            self.gate.revalidation_targets()

    def test_a_refused_validation_is_made_again(self):
        self.gate.validation = {'status': 'INVALID', 'core_adoption_permitted': False}
        self.assertEqual(self.gate.revalidate(2)['status'], 'STOPPED_NOTHING_RECORDED')
        self.gate.validation = {}
        result = self.gate.revalidate(2, record=True)
        self.assertEqual((result['status'], result['validated_now']), ('RECORDED', 3))

    def test_missing_run_or_disordered_cells_refuse(self):
        manifest = self.gate.workspace / 'runs/c002/manifest.json'
        original = manifest.read_bytes()
        write(manifest, dict(core.read_json(manifest), implementation_sha256={**RUN_SOURCES, EXECUTOR: '0' * 64}))
        with self.assertRaisesRegex(RuntimeError, 'c002'):
            self.gate.revalidation_targets()
        manifest.write_bytes(original)
        third = self.gate.workspace / 'runs/c003/manifest.json'
        write(third, dict(core.read_json(third), cell_id='S3_seed1'))
        with self.assertRaisesRegex(RuntimeError, 'registered prefix'):
            self.gate.revalidation_targets()

    def test_ready_and_worker_bounds_are_required(self):
        for workers in (0, core.MAXIMUM_WORKERS + 1, True):
            with self.subTest(workers), self.assertRaises(ValueError):
                self.gate.revalidate(workers)
        self.gate.is_ready = False
        with self.assertRaisesRegex(RuntimeError, 'READY'):
            self.gate.revalidate(1)

    def test_saved_report_also_binds_a_new_run(self):
        self.gate.revalidate(1, record=True)
        manifest = complete_run(self.series, 'c004', self.series.cells[3], implementation=NEW_SOURCES)
        binding = self.gate.record_binding()
        manifest.update(preflight_ready_sha256=binding['ready_sha256'], output_sha256={},
                        formal_registration_sha256=binding['formal_registration_sha256'])
        write(self.gate.workspace / 'runs/c004/manifest.json', manifest)
        report = self.gate.validate('c004')['validation_report']
        self.assertEqual(self.gate.record('c004', report)['status'], 'RECORDED')

    def test_real_worker_processes_return_their_errors(self):
        gate = core.CoreController(self.series, core.load_core_config(self.root))
        outcomes = gate.validate_parallel(['c001', 'missing'], 2)
        self.assertEqual(set(outcomes), {'c001', 'missing'})
        self.assertTrue(all(isinstance(v, Exception) for v in outcomes.values()), outcomes)
        self.assertIn('missing', str(outcomes['missing']))


class ViewAndPlanTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.cfg = {'protocol': 'pv2', 'registration_id': 'pv2', 'workspace': 'exp/ws', 'run_id_digits': 3,
                    'record_files': ['rec/a.md', 'rec/a.jsonl'],
                    'rehearsal': {'protocol': 'pv2_reh', 'registration_id': 'pv2_reh_tech', 'workspace': 'exp/reh',
                                  'default_cell_count': 2, 'default_end_sec': 1800}}
        write(self.root / 'exp/ws/inputs/in1/cells.json', list(cells(4)))

    def test_research_view_takes_cells_from_the_ready_input(self):
        self.assertEqual(core.series_view(self.root, 'v2', core_config=self.cfg).cells, ())
        write(self.root / 'exp/ws/preflight_ready.json', {'status': 'READY', 'input_id': 'in1'})
        view = core.series_view(self.root, 'v2', core_config=self.cfg)
        self.assertEqual((len(view.cells), view.purpose, view.research, view.input_id), (4, 'core', True, 'in1'))
        self.assertEqual(core.parent_view(view)['workspace'], 'exp/ws')

    def test_plan_is_unique_bounded_and_isolated(self):
        available = list(cells(4))
        plan = core.create_plan(self.root, self.cfg, 'p1', 'in1', available, end_sec=300, duration=21600)
        self.assertEqual([c['cell_id'] for c in plan['cells']], ['S0_seed1', 'S1_seed1'])
        self.assertIs(plan['research_record_permitted'], False)
        view = core.series_view(self.root, 'rehearsal', 'p1', core_config=self.cfg)
        self.assertEqual((view.protocol, view.purpose, view.research, view.end_sec), ('pv2_reh', 'rehearsal', False, 300))
        self.assertTrue(view.record_files[0].is_relative_to(view.workspace))
        # The parent loop reads the ledger before the first cell: the plan creates it empty.
        self.assertEqual(view.record_files[-1].read_bytes(), b'')
        with self.assertRaises(FileExistsError):
            core.create_plan(self.root, self.cfg, 'p1', 'in1', available, duration=21600)
        for kwargs in ({'end_sec': 0}, {'end_sec': 21601}, {'cell_ids': ['missing']}, {'cell_count': 0}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                core.create_plan(self.root, self.cfg, 'p2', 'in1', available, duration=21600, **kwargs)
        with self.assertRaises(ValueError):
            core.create_plan(self.root, self.cfg, '../p', 'in1', available, duration=21600)


class ReadyReceiptTests(unittest.TestCase):
    def setUp(self):
        self.current = dict(series_id='s', input_id='in1', parameter_sha256='1', input_manifest_sha256='2',
                            implementation_sha256={'a.py': '3'}, core_config_sha256='4',
                            formal_registration_sha256='5', test_source_sha256={'t.py': '6'})
        self.receipt = dict(self.current, status='READY', ready_issued=True, ready_checks_all_pass=True)

    def test_every_bound_identity_must_match(self):
        self.assertTrue(all(core.verify_ready_receipt(self.receipt, self.current).values()))
        for key in self.current:
            with self.subTest(key=key):
                checks = core.verify_ready_receipt(dict(self.receipt, **{key: 'changed'}), self.current)
                self.assertFalse(all(checks.values()))
        for key, value in (('status', 'INCOMPLETE'), ('ready_issued', False), ('ready_checks_all_pass', False)):
            with self.subTest(key=key):
                self.assertFalse(all(core.verify_ready_receipt(dict(self.receipt, **{key: value}), self.current).values()))
        self.assertFalse(all(core.verify_ready_receipt(None, self.current).values()))


if __name__ == '__main__':
    unittest.main()
