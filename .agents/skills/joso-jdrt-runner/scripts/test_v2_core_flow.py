"""v2 copies of the core sequence, finish, readback and monitor: artificial files only, no CLI process."""
import contextlib
from datetime import datetime, timezone
import copy
import io
import json
from hashlib import sha256
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import v2_core_sequence as sequence
import v2_finish_cell as finish
import v2_monitor as monitor
import v2_record_readback as readback
import v2_series

CORE_CONFIG = '04_プログラム/config/jdrt_corrected_dynamic_v2_core.json'


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def artificial_cfg(count=3):
    return {'protocol': 'art_v2', 'registration_id': 'art_v2', 'purpose': 'core', 'research': True,
            'cells': [{'cell_id': f'S{i}_seed1'} for i in range(count)]}


def proof(cfg, rows):
    return {'status': v2_series.READBACK_STATUS, 'run_id': rows[-1]['run_id'],
            'registration_id': cfg['registration_id'], 'recorded_cells': len(rows), 'formal_row': rows[-1],
            'record_single_marker': True, 'unique_current_registration_ledger': True, 'source_current': True,
            'all_status_holds_clear_at_finish': True, 'original_and_record_validation_checks_differ': []}


class SequenceGateTests(unittest.TestCase):
    def setUp(self):
        self.cfg = artificial_cfg()
        self.rows = [{'protocol': 'art_v2', 'registration_id': 'art_v2', 'cell_id': 'S0_seed1', 'run_id': 'a001'}]

    def test_readback_requires_the_ordered_two_file_record(self):
        sequence.require_readback(proof(self.cfg, self.rows), self.cfg, 1, self.rows)
        for key, value in [('status', 'RECORD7_PRIMARY_READBACK_PASS'), ('run_id', 'other'), ('recorded_cells', 2),
                           ('record_single_marker', False), ('source_current', False),
                           ('original_and_record_validation_checks_differ', ['actor_stream'])]:
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                sequence.require_readback(dict(proof(self.cfg, self.rows), **{key: value}), self.cfg, 1, self.rows)
        skipped = [dict(self.rows[0], cell_id='S2_seed1')]
        with self.assertRaises(RuntimeError):
            sequence.require_readback(proof(self.cfg, skipped), self.cfg, 1, skipped)
        foreign = [dict(self.rows[0], protocol='art_v2_reh')]
        with self.assertRaises(RuntimeError):
            sequence.require_readback(proof(self.cfg, foreign), self.cfg, 1, foreign)

    def test_finish_never_writes_shared_display_files(self):
        actions = []
        sequence.finish_order(lambda action, run: actions.append(action), 'a002')
        self.assertEqual(actions, ['finish', 'readback'])

    def test_one_cell_per_invocation_after_a_human_first_cell(self):
        sequence.require_scope(1, 1, 115)
        for args in ((0, 1, 115), (1, 2, 115), (115, 1, 115)):
            with self.subTest(args=args), self.assertRaises(RuntimeError):
                sequence.require_scope(*args)

    def test_observer_target_must_be_this_series_purpose(self):
        manifest = {'pid': 5, 'status': 'RUNNING'}
        target = {'target_id': 'a002', 'pid': 5, 'protocol': 'art_v2', 'purpose': 'core', 'flags': [],
                  'status': 'RUNNING', 'source': 'p'}
        sequence.require_target(target, 'a002', manifest, 'p', self.cfg)
        for key, value in [('purpose', 'rehearsal'), ('protocol', 'realtime_choice_v1'), ('flags', ['stalled']),
                           ('pid', 6), ('target_id', 'a003')]:
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                sequence.require_target(dict(target, **{key: value}), 'a002', manifest, 'p', self.cfg)

    def test_gateway_command_line_names_series_and_plan(self):
        owner = sequence.Sequence.__new__(sequence.Sequence)
        owner.root, owner.series, owner.plan_id = Path('R').resolve(), 'rehearsal', 'p1'
        argv = owner.gateway_arguments('start-next', '--run-id', 'x002')
        self.assertEqual(argv, ['core', '--series', 'rehearsal', '--plan-id', 'p1', 'start-next', '--run-id', 'x002'])
        self.assertEqual(sequence.GATEWAY, '04_プログラム/scripts/jdrt_v2_cli.py')


class MonitorTests(unittest.TestCase):
    def test_anomaly_flags_cover_identity_accounting_and_native_errors(self):
        check = {'status': 'RUNNING', 'pid_alive': True, 'progress': {
            'people_states': {'a': 2, 'b': 1}, 'counts': {key: 0 for key in monitor.ZERO_COUNTS}}}
        self.assertEqual(monitor.anomaly_flags(check, {'x': True}, 3, 0, 0), [])
        bad = copy.deepcopy(check)
        bad['pid_alive'] = False
        bad['progress']['counts']['teleports'] = 1
        flags = monitor.anomaly_flags(bad, {'x': False}, 4, 2, 1)
        for flag in ('orphan_RUNNING', 'nonzero_teleports', 'whole_population_accounting_mismatch',
                     'input_or_implementation_or_READY_SHA_mismatch', 'native_SUMO_Error_lines',
                     'gateway_check_command_failure'):
            self.assertIn(flag, flags)


class SharedReadTests(unittest.TestCase):
    """2026-12-24 stop: a read that met the writer's replace (Windows Errno 13) ended the parent loop."""

    CHILD = ("import pathlib,sys; p=pathlib.Path(sys.argv[1]); n=int(p.read_text()) if p.exists() else 0; "
             "p.write_text(str(n+1)); fails,kind,out=int(sys.argv[2]),sys.argv[3],sys.argv[4]; "
             "print(out, end='') if n >= fails or out == 'partial' else None; "
             "sys.exit(0) if n >= fails else (_ for _ in ()).throw(getattr(__builtins__, kind)(13, 'artificial'))")

    def gateway(self, folder, fails, kind='PermissionError', out='{}'):
        waits = []
        command = [sys.executable, '-c', self.CHILD, str(Path(folder) / 'calls'), str(fails), kind, out]
        result = monitor.gateway_check(command, Path(folder) / 'report.json', cwd=folder, sleep=waits.append)
        return result, waits, int((Path(folder) / 'calls').read_text())

    def test_monitor_repeats_only_a_refused_read_and_keeps_every_log(self):
        with tempfile.TemporaryDirectory() as name:
            (code, stdout, refused), waits, calls = self.gateway(name, 2)
            self.assertEqual((code, refused, calls, len(waits)), (0, 2, 3, 2))
            self.assertEqual(json.loads(stdout.read_text(encoding='utf-8')), {})
            self.assertEqual(len(list(Path(name).glob('*.stderr.log'))), 3)

    def test_monitor_still_fails_when_every_read_is_refused(self):
        with tempfile.TemporaryDirectory() as name:
            (code, stdout, refused), waits, calls = self.gateway(name, 99)
            self.assertNotEqual(code, 0)
            self.assertEqual((refused, calls, stdout.read_bytes()), (3, 3, b''))

    def test_monitor_never_repeats_another_failure(self):
        for kind, out in (('ValueError', '{}'), ('PermissionError', 'partial')):
            with self.subTest(kind=kind, out=out), tempfile.TemporaryDirectory() as name:
                (code, _, refused), waits, calls = self.gateway(name, 99, kind, out)
                self.assertNotEqual(code, 0)
                self.assertEqual((refused, calls, waits), (0, 1, []))

    def test_sequence_reads_retry_a_refusal_then_give_up(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / 'state.json'
            write(path, {'n': 1})
            data, refusal = path.read_bytes(), PermissionError(13, 'artificial')
            for call, expected in ((sequence.read, {'n': 1}), (sequence.digest, digest(path))):
                with patch.object(sequence.time, 'sleep') as sleep:
                    with patch.object(Path, 'read_bytes', side_effect=[refusal, refusal, data]):
                        self.assertEqual(call(path), expected)
                    self.assertEqual(sleep.call_count, 2)
                    with patch.object(Path, 'read_bytes', side_effect=[refusal] * 3):
                        self.assertRaises(PermissionError, call, path)
                    with patch.object(Path, 'read_bytes', side_effect=FileNotFoundError()) as once:
                        self.assertRaises(FileNotFoundError, call, path)
                        self.assertEqual(once.call_count, 1)

    def test_monitor_survives_a_refused_manifest_read(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            path = root / 'ws/runs/a001/manifest.json'
            write(root / 'inputs/manifest.json', {})
            write(root / 'ws/driver_logs/a001.stderr.log', '')
            write(path, {'protocol': 'art_v2', 'purpose': 'core', 'run_id': 'a001', 'cell_id': 'S0', 'pid': 5,
                         'input_directory': 'inputs', 'implementation_sha256': {},
                         'input_manifest_sha256': digest(root / 'inputs/manifest.json')})
            write(root / 'check.log', {'status': 'RUNNING', 'pid_alive': True})
            cfg = {'workspace': 'ws', 'protocol': 'art_v2', 'purpose': 'core', 'research': False}
            for refused_call in (1, 2):  # the first read, then the closing SHA
                real, calls = Path.open, []

                def refusing(target, *args, **kwargs):
                    if target == path:
                        calls.append(1)
                        if len(calls) == refused_call:
                            raise PermissionError(13, 'artificial')
                    return real(target, *args, **kwargs)
                with self.subTest(refused_call=refused_call), patch.object(monitor, 'ROOT', root), \
                        patch.object(monitor, 'view', return_value=cfg), \
                        patch.object(monitor, 'gateway_check', return_value=(0, root / 'check.log', 0)), \
                        patch.object(sys, 'argv', ['m', '--run-id', 'a001', '--series', 'v2']), \
                        patch.object(monitor.time, 'sleep') as sleep, patch.object(Path, 'open', refusing), \
                        contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(monitor.main(), 0)
                    self.assertEqual(sleep.call_count, 1)

    def test_observer_judges_the_same_manifest_bytes_it_hashed(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            path = root / 'runs/a001/manifest.json'
            running = {'pid': 5, 'status': 'RUNNING'}
            write(path, running)
            process = {'state': 'alive', 'pid': 5, 'created': 1}
            target = {'target_id': 'a001', 'pid': 5, 'protocol': 'art_v2', 'purpose': 'core', 'flags': [],
                      'status': 'RUNNING', 'source': str(path), 'state_sha256': digest(path), 'process': process,
                      'command_verified_binding': {'kind': 'direct', 'command_target_id': 'a001'},
                      'observed_at_utc': datetime.now(timezone.utc).isoformat()}
            write(root / 'state.json', {'monitor_source_sha256': 'w', 'monitor_identity': 'i',
                                        'targets': {str(path): target}})
            owner = sequence.Sequence.__new__(sequence.Sequence)
            owner.workspace, owner.cfg, owner.pins = root, artificial_cfg(), {sequence.WATCH: 'w'}
            owner.state = {'observer_identity': 'i', 'active': {}}
            owner.command = lambda *a, **k: {'runtime': name, 'monitor_process': 'i'}
            owner.save = lambda: None
            real = Path.read_bytes

            def completed_right_after_the_read(target_path):
                data = real(target_path)
                if target_path == path:
                    write(path, dict(running, status='COMPLETED'))
                return data
            with patch.object(sequence, 'require_observer'), \
                    patch.object(Path, 'read_bytes', completed_right_after_the_read):
                self.assertTrue(owner.observer('a001'))
                self.assertFalse(owner.observer('a001'))  # the replaced manifest: polled again, no stop


class ReadyIntegrityTests(unittest.TestCase):
    """Review L6: the monitor compares the archived READY with the current one, not only with the manifest."""

    def test_archived_ready_must_still_be_the_current_ready(self):
        with tempfile.TemporaryDirectory() as name:
            workspace = Path(name)
            folder = workspace / 'runs/a001'
            write(workspace / 'preflight_ready.json', {'status': 'READY', 'n': 1})
            write(folder / 'preflight_ready.json', {'status': 'READY', 'n': 1})
            write(folder / 'formal_registration.json', {'status': 'FORMAL'})
            manifest = {'preflight_ready_sha256': digest(folder / 'preflight_ready.json'),
                        'formal_registration_sha256': digest(folder / 'formal_registration.json')}
            self.assertEqual(monitor.ready_integrity(folder, workspace, manifest),
                             {'archived_READY': True, 'archived_registration': True, 'archived_READY_is_current': True})
            write(workspace / 'preflight_ready.json', {'status': 'READY', 'n': 2})  # re-issued after the start
            self.assertFalse(monitor.ready_integrity(folder, workspace, manifest)['archived_READY_is_current'])
            (workspace / 'preflight_ready.json').unlink()
            self.assertFalse(monitor.ready_integrity(folder, workspace, manifest)['archived_READY_is_current'])


class SequenceStopTests(unittest.TestCase):
    """Review L7: a failing log write while stopping never hides the original error."""

    def test_original_error_survives_failing_state_and_event_writes(self):
        with tempfile.TemporaryDirectory() as name:
            owner = sequence.Sequence.__new__(sequence.Sequence)
            owner.cells, owner.state = 1, {'sequence_id': 's', 'completed': []}
            owner.prior_readback = Path(name) / 'broken.json'
            owner.prior_readback.write_text('not json', encoding='utf-8')

            def broken(*args, **kwargs):
                raise PermissionError('artificial log failure')
            owner.save, owner.event = broken, broken
            with self.assertRaises(ValueError):
                owner.run()
            self.assertEqual(owner.state['status'], 'FAILED_PRESERVED')


class FinishAndReadbackTests(unittest.TestCase):
    """Fake gateway: writes the same files the real gateway would, then the copies read them back."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        write(self.root / CORE_CONFIG, {
            'schema': 'jdrt_v2_core_execution_v1', 'series_id': 'art_v2', 'protocol': 'art_v2',
            'registration_id': 'art_v2', 'workspace': 'exp/ws', 'run_id_digits': 3,
            'record_files': ['rec/v2.md', 'rec/v2.jsonl'],
            'rehearsal': {'protocol': 'r', 'registration_id': 'r', 'workspace': 'exp/reh',
                          'default_cell_count': 3, 'default_end_sec': 1800}})
        self.ws = self.root / 'exp/ws'
        write(self.ws / 'inputs/in1/cells.json', [{'cell_id': 'S0_seed1'}, {'cell_id': 'S1_seed1'}])
        write(self.ws / 'inputs/in1/manifest.json', {'series_id': 'art_v2'})
        self.binding = {'parameter_sha256': 'p' * 64, 'formal_registration_sha256': 'f' * 64}
        write(self.ws / 'preflight_ready.json', {'status': 'READY', 'input_id': 'in1', **self.binding,
                                                 'input_manifest_sha256': digest(self.ws / 'inputs/in1/manifest.json')})
        (self.root / 'impl').mkdir()
        (self.root / 'impl/a.py').write_text('a = 1\n', encoding='utf-8')
        self.implementation = {'impl/a.py': digest(self.root / 'impl/a.py')}
        write(self.ws / 'runs/a001/manifest.json', {
            'run_id': 'a001', 'purpose': 'core', 'protocol': 'art_v2', 'registration_id': 'art_v2',
            'status': 'COMPLETED', 'cell_id': 'S0_seed1', 'implementation_sha256': self.implementation,
            'input_directory': 'exp/ws/inputs/in1', 'input_manifest_sha256': digest(self.ws / 'inputs/in1/manifest.json'),
            'pid': 999999})
        self.cfg = v2_series.view(self.root, 'v2')

    def fake_cli(self, root, operation, run_id, command, series, plan_id):
        manifest_path = self.ws / 'runs/a001/manifest.json'
        report = dict(run_id=run_id, purpose='core', status='PASS', core_adoption_permitted=True,
                      manifest_sha256=digest(manifest_path), implementation_sha256=self.implementation,
                      input_manifest_sha256=digest(self.ws / 'inputs/in1/manifest.json'), checks={'artificial': True})
        if command == 'check':
            value = {'run_id': run_id, 'status': 'COMPLETED', 'pid_alive': False}
        elif command == 'validate':
            path = self.ws / 'validation/core_a001_1.json'
            write(path, report)
            value = dict(report, validation_report=path.relative_to(self.root).as_posix())
        elif command == 'record':
            formal = self.ws / 'validation/core_a001_2.json'
            write(formal, report)
            md, ledger = self.root / 'rec/v2.md', self.root / 'rec/v2.jsonl'
            md.parent.mkdir(parents=True, exist_ok=True)
            md.write_text('# v2\n\n' + v2_series.marker(self.cfg, run_id) + '\nartificial\n', encoding='utf-8')
            row = dict(protocol='art_v2', registration_id='art_v2', purpose='core', run_id=run_id, cell_id='S0_seed1',
                       validation_status='PASS', validation_report=formal.relative_to(self.root).as_posix(),
                       validation_report_sha256=digest(formal), manifest_sha256=report['manifest_sha256'],
                       input_manifest_sha256=report['input_manifest_sha256'],
                       implementation_sha256=self.implementation, core_adoption_permitted=True,
                       ready_sha256=digest(self.ws / 'preflight_ready.json'), **self.binding)
            ledger.write_text(json.dumps(row) + '\n', encoding='utf-8')
            journal = self.ws / 'record_transactions/a001_1/journal.json'
            write(journal, {'status': 'COMMITTED', 'run_id': run_id,
                            'sha256_after': {p.relative_to(self.root).as_posix(): digest(p) for p in (md, ledger)}})
            value = {'status': 'RECORDED', 'run_id': run_id,
                     'transaction': journal.parent.relative_to(self.root).as_posix()}
        else:
            value = dict(recorded_cells=1, registered_cells=2, next_cell={'cell_id': 'S1_seed1'},
                         **{key: [] for key in v2_series.HOLDS})
        (operation / (command + '.stdout.log')).write_text(json.dumps(value), encoding='utf-8')
        return value

    def finish(self):
        with patch.object(finish, 'call_cli', self.fake_cli), \
                patch.object(finish, 'other_validation_owner', return_value=False):
            return finish.finish(self.root, 'a001', 'v2')

    def test_finish_records_two_files_then_readback_passes(self):
        result = self.finish()
        self.assertEqual(result['status'], 'RECORDED_VERIFIED')
        state = json.loads((self.ws / 'driver_logs/a001.finish/operation.json').read_text(encoding='utf-8'))
        self.assertEqual(len(state['record_files_sha256']), 2)
        audit = readback.audit(self.root, 'a001', 'v2')
        self.assertEqual(audit['status'], v2_series.READBACK_STATUS)
        self.assertEqual(audit['recorded_cells'], 1)
        sequence.require_readback(audit, self.cfg, 1, [json.loads(
            (self.root / 'rec/v2.jsonl').read_text(encoding='utf-8'))])

    def test_changed_record_bytes_fail_the_readback(self):
        self.finish()
        with (self.root / 'rec/v2.md').open('a', encoding='utf-8') as stream:
            stream.write('edited by hand\n')
        with self.assertRaisesRegex(RuntimeError, 'changed'):
            readback.audit(self.root, 'a001', 'v2')

    def test_readback_refuses_rows_bound_to_another_ready(self):
        """Review H1: a READY re-issued with other parameters invalidates the rows recorded before it."""
        self.finish()
        receipt = json.loads((self.ws / 'preflight_ready.json').read_text(encoding='utf-8'))
        write(self.ws / 'preflight_ready.json', dict(receipt, parameter_sha256='q' * 64))
        with self.assertRaisesRegex(RuntimeError, 'READY'):
            readback.audit(self.root, 'a001', 'v2')

    def test_rolled_back_attempts_do_not_count_as_record_transactions(self):
        self.finish()
        write(self.ws / 'record_transactions/a001_0/journal.json',
              {'status': 'ROLLED_BACK', 'run_id': 'a001', 'rollback_verified': True})
        self.assertEqual(readback.audit(self.root, 'a001', 'v2')['status'], v2_series.READBACK_STATUS)

    def test_finish_refuses_an_existing_operation_or_unfinished_run(self):
        (self.ws / 'driver_logs/a001.finish').mkdir(parents=True)
        with self.assertRaisesRegex(RuntimeError, 'Existing finish'):
            self.finish()
        manifest = json.loads((self.ws / 'runs/a001/manifest.json').read_text(encoding='utf-8'))
        write(self.ws / 'runs/a002/manifest.json', dict(manifest, run_id='a002', status='RUNNING'))
        with patch.object(finish, 'call_cli', self.fake_cli):
            with self.assertRaisesRegex(RuntimeError, 'completed'):
                finish.finish(self.root, 'a002', 'v2')

    def test_gateway_arguments_for_finish(self):
        self.assertEqual(finish.gateway_argv(Path('R'), 'validate', 'a001', 'rehearsal', 'p1')[-8:],
                         ['core', '--series', 'rehearsal', '--plan-id', 'p1', 'validate', '--run-id', 'a001'])



class RevalidationReadbackTests(unittest.TestCase):
    """V2 amendment 3: `core revalidate --record` -> readback -> the proof the sequence and parent accept."""

    def setUp(self):
        program = str(v2_series.ROOT / '04_プログラム')
        if program not in sys.path:
            sys.path.insert(0, program)
        from tests import test_jdrt_v2_core as gateway_tests
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        series = gateway_tests.revalidation_workspace(self.root)
        sources = {}
        for name in gateway_tests.NEW_SOURCES:
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(name, encoding='utf-8')
            sources[name] = digest(self.root / name)
        gate = gateway_tests.RevalidationController(series)
        gate.current = sources
        for path in series.workspace.glob('runs/*/manifest.json'):
            manifest = json.loads(path.read_text(encoding='utf-8'))
            manifest['implementation_sha256'] = {**sources, gateway_tests.VALIDATOR: 'a' * 64}
            write(path, manifest)
        ledger = series.revalidation['record_files'][1]
        rows = [json.loads(line) for line in ledger.read_text(encoding='utf-8').splitlines()]
        for row in rows:
            row['manifest_sha256'] = digest(series.workspace / 'runs' / row['run_id'] / 'manifest.json')
            proof = self.root / row['validation_report']
            write(proof, dict(json.loads(proof.read_text(encoding='utf-8')), manifest_sha256=row['manifest_sha256']))
            row['validation_report_sha256'] = digest(proof)
        ledger.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')
        self.series, self.gate = series, gate

    def test_the_proof_is_accepted_for_the_next_cell(self):
        result = self.gate.revalidate(2, record=True)
        self.assertEqual(result['status'], 'RECORDED')
        proof = readback.audit_revalidation(self.root, self.root / result['summary'])
        cfg = v2_series.view(self.root, 'v2')
        rows = [json.loads(line) for line in self.series.record_files[1].read_text(encoding='utf-8').splitlines()]
        sequence.require_readback(proof, cfg, 3, rows)
        self.assertEqual((proof['run_id'], proof['next_cell']), ('c003', cfg['cells'][3]))

    def test_the_proof_holds_after_an_interrupted_recording(self):
        self.gate.record('c001')
        self.gate.validate('c001')  # a newer report than the recorded one
        ready = self.series.workspace / 'preflight_ready.json'
        write(ready, dict(json.loads(ready.read_text(encoding='utf-8')), note='issued again'))
        result = self.gate.revalidate(2, record=True)
        self.assertEqual((result['status'], result['validated_now']), ('RECORDED', 2))
        self.assertEqual(readback.audit_revalidation(self.root, self.root / result['summary'])['recorded_cells'], 3)

    def test_unrecorded_or_changed_evidence_is_refused(self):
        summary = self.root / self.gate.revalidate(2)['summary']
        with self.assertRaisesRegex(RuntimeError, 'not completely recorded'):
            readback.audit_revalidation(self.root, summary)
        summary = self.root / self.gate.revalidate(2, record=True)['summary']
        for path in (self.series.record_files[0], self.series.revalidation['record_files'][0],
                     self.series.workspace / 'runs/c001/manifest.json', self.series.workspace / 'preflight_ready.json',
                     next(iter(sorted((self.root / '04_プログラム/scripts').glob('*validate.py'))))):
            with self.subTest(path.name):
                original = path.read_bytes()
                path.write_bytes(original.replace(b'READY', b'OTHER') if path.name == 'preflight_ready.json'
                                 else original + b' ')
                with self.assertRaises(RuntimeError):
                    readback.audit_revalidation(self.root, summary)
                path.write_bytes(original)
        readback.audit_revalidation(self.root, summary)


if __name__ == '__main__':
    unittest.main()
