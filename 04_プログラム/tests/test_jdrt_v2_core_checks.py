"""v2 core path: policy window, run folders, preflight additions, adoption rule, line endings."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from scripts import jdrt_v2_preflight as preflight
from scripts.jdrt_v2_inputs import ROOT, WORKSPACE
from scripts.jdrt_v2_policy import execution_window
from scripts.jdrt_v2_runtime import REHEARSAL_ROOT, run_folder
from scripts.jdrt_v2_validate import (RESULTS, apply_superseded_comparison, core_adoption, find_v1_reference,
                                     legacy_comparison_mode, ready_and_registration_current)
from scripts.jdrt_realtime_choice_inputs import sha


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')


class CoreWindowTests(unittest.TestCase):
    def test_core_is_always_the_full_horizon_and_takes_no_short_end(self):
        for legacy in (True, False):
            self.assertEqual(execution_window('core', legacy, False, None, 21600), 21600)
        for args in (('core', False, False, 1800, 21600), ('core', True, True, None, 21600)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                execution_window(*args)

    def test_rehearsal_may_run_short_or_full_but_never_a_replay(self):
        self.assertEqual(execution_window('rehearsal', False, False, 300, 21600), 300)
        self.assertEqual(execution_window('rehearsal', True, False, 21600, 21600), 21600)
        for args in (('rehearsal', False, False, 0, 21600), ('rehearsal', False, False, 21601, 21600),
                     ('rehearsal', True, True, 300, 21600), ('rehearsal', False, False, None, 21600)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                execution_window(*args)


class RunFolderTests(unittest.TestCase):
    def test_each_purpose_has_its_own_folder(self):
        self.assertEqual(run_folder('core', 'c001'), WORKSPACE / 'runs' / 'c001')
        self.assertEqual(run_folder('smoke', 's1'), WORKSPACE / 'smoke' / 's1')
        self.assertEqual(run_folder('fixture', 'f1'), WORKSPACE / 'technical' / 'f1' / 'execution')
        self.assertEqual(run_folder('rehearsal', 'x1', REHEARSAL_ROOT / 'p1'), REHEARSAL_ROOT / 'p1' / 'runs' / 'x1')

    def test_rehearsal_folder_must_be_inside_the_rehearsal_root(self):
        for root in (None, WORKSPACE, ROOT / 'elsewhere'):
            with self.subTest(root=root), self.assertRaises(ValueError):
                run_folder('rehearsal', 'x1', root)
        with self.assertRaises(ValueError):
            run_folder('core', 'c001', REHEARSAL_ROOT / 'p1')
        self.assertFalse(REHEARSAL_ROOT.is_relative_to(WORKSPACE))


class AdoptionTests(unittest.TestCase):
    def test_only_a_current_ready_core_pass_without_pending_decision_is_adoptable(self):
        self.assertEqual(core_adoption('core', 'PASS', True, []), (True, []))
        self.assertFalse(core_adoption('core', 'INVALID', True, [])[0])
        self.assertFalse(core_adoption('core', 'PASS', False, [])[0])
        permitted, reasons = core_adoption('core', 'PASS', True, ['legacy_core_v1_comparison'])
        self.assertFalse(permitted)
        self.assertIn('pending_user_decision:legacy_core_v1_comparison', reasons)
        for purpose in ('rehearsal', 'smoke', 'fixture'):
            with self.subTest(purpose=purpose):
                self.assertFalse(core_adoption(purpose, 'PASS', True, [])[0])

    def test_legacy_comparison_follows_the_pending_decision(self):
        legacy, modern = {'legacy': True}, {'legacy': False}
        decision = {'legacy_core_v1_comparison': {'value': None}}
        self.assertEqual(legacy_comparison_mode(decision, legacy), 'pending')
        self.assertEqual(legacy_comparison_mode(decision, modern), 'not_applicable')
        decision['legacy_core_v1_comparison']['value'] = 'compare_invalid_on_mismatch'
        self.assertEqual(legacy_comparison_mode(decision, legacy), 'compare')
        decision['legacy_core_v1_comparison']['value'] = 'not_compared'
        self.assertEqual(legacy_comparison_mode(decision, legacy), 'not_compared')
        decision['legacy_core_v1_comparison']['value'] = 'something_else'
        with self.assertRaises(ValueError):
            legacy_comparison_mode(decision, legacy)


class ReadyIdentityTests(unittest.TestCase):
    def archived(self, ready, formal):
        return ({'preflight_ready.json': ready, 'formal_registration.json': formal},
                {'preflight_ready_sha256': ready, 'formal_registration_sha256': formal})

    def test_a_stored_run_needs_the_registered_ready_and_a_new_run_the_current_one(self):
        context = dict(ready_verified=True, ready_sha256='new', formal_registration_sha256='newf')
        again = dict(context, revalidated_run=dict(ready_sha256='old', formal_registration_sha256='oldf'))
        for name, ctx, identity, expected in (
                ('new run', context, ('new', 'newf'), True), ('old run, not registered', context, ('old', 'oldf'), False),
                ('stored run', again, ('old', 'oldf'), True), ('stored run, other start', again, ('x', 'oldf'), False),
                ('stored run, other registration', again, ('old', 'x'), False),
                ('no READY now', dict(again, ready_verified=False), ('old', 'oldf'), False)):
            with self.subTest(name):
                self.assertIs(ready_and_registration_current(ctx, *self.archived(*identity)), expected)
        archived, manifest = self.archived('old', 'oldf')
        self.assertFalse(ready_and_registration_current(again, dict(archived, **{'preflight_ready.json': 'z'}), manifest))
        self.assertFalse(ready_and_registration_current(dict(ready_verified=True), *self.archived(None, None)))


class ReferenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name)
        self.keys = dict(scenario='R0', destination_policy='facility_first', demand_level=None, seed=42,
                         end_sec=21600, step_sec=.5)

    def add(self, run_id, **changes):
        manifest = dict(self.keys, run_id=run_id, purpose='core', status='COMPLETED',
                        registration_id='joso_jdrt_corrected_dynamic_v1')
        manifest.update(changes)
        write(self.workspace / 'runs' / run_id / 'manifest.json', manifest)

    def test_exactly_one_matching_v1_core_run(self):
        with self.assertRaises(ValueError):
            find_v1_reference(self.workspace, self.keys)
        self.add('other_seed', seed=7)
        self.add('smoke', purpose='smoke')
        self.add('match')
        self.assertEqual(find_v1_reference(self.workspace, self.keys), self.workspace / 'runs' / 'match')
        self.add('twin')
        with self.assertRaisesRegex(ValueError, 'one'):
            find_v1_reference(self.workspace, self.keys)


class SupersededComparisonTests(unittest.TestCase):
    """Superseded records (2026-12-16, JD-20261216-v2-option-a-rerun-go): the rerun reproduces the old run."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        keys = dict(scenario='R0', destination_policy='facility_first', demand_level=None, seed=42,
                    end_sec=21600, step_sec=.5, cell_id='B0_R0_seed42', input_manifest_sha256='b' * 64,
                    runtime_sha256={'sumo_binary': 's', 'toolchain_manifest_sha256': 't'})
        self.new = self.root / 'runs/r001'
        self.old = self.root / 'runs/v001'
        for folder in (self.new, self.old):
            for name in RESULTS:
                (folder / name).parent.mkdir(parents=True, exist_ok=True)
                (folder / name).write_bytes(name.encode())
        self.manifest = dict(keys, run_id='r001', purpose='core', status='COMPLETED')
        write(self.old / 'manifest.json', dict(keys, run_id='v001', purpose='core', status='COMPLETED',
                                                output_sha256={n: sha(self.old / n) for n in RESULTS}))
        self.reference = {'run_id': 'v001', 'folder': 'runs/v001', 'manifest_sha256': sha(self.old / 'manifest.json')}

    def compare(self, reference='default'):
        checks, report = {}, {}
        context = {} if reference is None else {
            'superseded_reference': self.reference if reference == 'default' else reference}
        apply_superseded_comparison(checks, report, self.new, self.manifest, context, root=self.root)
        return checks, report

    def test_equal_tables_pass(self):
        checks, report = self.compare()
        self.assertIs(checks['superseded_comparison'], True)
        self.assertEqual(report['superseded_comparison']['run_id'], 'v001')
        self.assertTrue(all(report['superseded_comparison']['table_byte_equality'].values()))

    def test_one_differing_table_fails(self):
        (self.new / RESULTS[2]).write_bytes(b'changed')
        checks, report = self.compare()
        self.assertIs(checks['superseded_comparison'], False)
        self.assertFalse(report['superseded_comparison']['table_byte_equality'][RESULTS[2]])

    def test_reference_manifest_sha_mismatch_fails(self):
        checks, report = self.compare(dict(self.reference, manifest_sha256='0' * 64))
        self.assertIs(checks['superseded_comparison'], False)
        self.assertIn('manifest_sha256', report['superseded_comparison']['problems'])

    def test_structural_problems_fail(self):
        (self.old / RESULTS[0]).write_bytes(b'tampered')
        self.assertIs(self.compare()[0]['superseded_comparison'], False)
        (self.old / RESULTS[0]).write_bytes(RESULTS[0].encode())
        self.manifest['seed'] = 7
        self.assertIs(self.compare()[0]['superseded_comparison'], False)
        self.manifest['seed'] = 42
        self.manifest['runtime_sha256'] = {'sumo_binary': 'other', 'toolchain_manifest_sha256': 't'}
        self.assertIs(self.compare()[0]['superseded_comparison'], False)
        self.assertIs(self.compare({'run_id': 'v001'})[0]['superseded_comparison'], False)

    def add_second_old(self, name='w001', tables=None):
        """V2 amendment 2: a second superseded run of the same cell (r2 set)."""
        second = self.root / 'runs' / name
        for table in RESULTS:
            (second / table).parent.mkdir(parents=True, exist_ok=True)
            (second / table).write_bytes((tables or {}).get(table, table.encode()))
        parent = json.loads((self.old / 'manifest.json').read_text(encoding='utf-8'))
        write(second / 'manifest.json', dict(parent, run_id=name,
                                             output_sha256={n: sha(second / n) for n in RESULTS}))
        return {'run_id': name, 'folder': 'runs/' + name, 'manifest_sha256': sha(second / 'manifest.json')}

    def test_several_references_all_must_match(self):
        """V2 amendment 2: every superseded run of the cell is compared; one differing run fails the check."""
        checks, report = self.compare([self.reference, self.add_second_old()])
        self.assertIs(checks['superseded_comparison'], True)
        self.assertEqual([c['run_id'] for c in report['superseded_comparison']], ['v001', 'w001'])
        bad = self.add_second_old('w002', {RESULTS[1]: b'other'})
        checks, report = self.compare([self.reference, bad])
        self.assertIs(checks['superseded_comparison'], False)
        self.assertEqual([c['ok'] for c in report['superseded_comparison']], [True, False])
        self.assertIs(self.compare([])[0]['superseded_comparison'], False)

    def test_no_reference_adds_no_check(self):
        checks, report = self.compare(None)
        self.assertEqual((checks, report), ({}, {}))


class PreflightAdditionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def full_run(self, folder, size, **changes):
        manifest = dict(status='COMPLETED', end_sec=21600, input_manifest_sha256='in', run_id=folder.name)
        manifest.update(changes)
        write(folder / 'manifest.json', manifest)
        (folder / 'payload.bin').write_bytes(b'x' * size)
        return sum(p.stat().st_size for p in folder.rglob('*') if p.is_file())

    def test_storage_reserve_comes_from_measured_full_horizon_runs_only(self):
        small = self.full_run(self.root / 'smoke/a', 100)
        large = self.full_run(self.root / 'smoke/b', 400)
        self.full_run(self.root / 'smoke/short', 10 ** 6, end_sec=1800)
        self.full_run(self.root / 'smoke/stale', 10 ** 6, input_manifest_sha256='old')
        self.full_run(self.root / 'smoke/failed', 10 ** 6, status='FAILED')
        report = preflight.storage_reserve([self.root / 'smoke'], 21600, 'in', headroom=3, margin=7,
                                           free_bytes=10 ** 9, remaining_runs=5)
        self.assertEqual(report['status'], 'PASS')
        self.assertEqual(report['one_run_reserve_bytes'], max(small, large) * 3 + 7)
        self.assertEqual(sorted(s['run_id'] for s in report['sources']), ['a', 'b'])
        self.assertEqual(report['remaining_projection_bytes'], report['one_run_reserve_bytes'] * 5)
        tight = preflight.storage_reserve([self.root / 'smoke'], 21600, 'in', headroom=3, margin=7,
                                          free_bytes=10, remaining_runs=5)
        self.assertEqual(tight['status'], 'FAIL')
        none = preflight.storage_reserve([self.root / 'empty'], 21600, 'in', headroom=3, margin=7,
                                         free_bytes=10 ** 9, remaining_runs=5)
        self.assertEqual((none['status'], none['sources']), ('FAIL', []))

    def test_formal_registration_binds_named_documents(self):
        path = '06/formal.json'
        self.assertFalse(preflight.formal_registration_check(self.root, path, 's')['ok'])
        doc = self.root / 'docs/pap.md'
        doc.parent.mkdir(parents=True)
        doc.write_bytes(b'pap\r\n')
        good = dict(schema=preflight.FORMAL_SCHEMA, series_id='s', status='FORMAL',
                    documents={'docs/pap.md': preflight.sha(doc)})
        write(self.root / path, good)
        result = preflight.formal_registration_check(self.root, path, 's')
        self.assertTrue(result['ok'])
        self.assertEqual(result['sha256'], preflight.sha(self.root / path))
        for change in ({'series_id': 'other'}, {'status': 'DRAFT'}, {'documents': {}},
                       {'documents': {'docs/pap.md': '0' * 64}}, {'documents': {'../x.md': '0' * 64}}):
            with self.subTest(change=change):
                write(self.root / path, dict(good, **change))
                self.assertFalse(preflight.formal_registration_check(self.root, path, 's')['ok'])

    def test_user_decisions_stay_pending_until_set(self):
        v2cfg = {'outside_safety': {'boundary_exit_counts_as_success': 'configured_value'}}
        decisions = {'legacy_core_v1_comparison': {'value': None, 'allowed': ['compare_invalid_on_mismatch', 'not_compared'],
                                                   'reference_workspace': None},
                     'boundary_exit_counts_as_success': {'value': None,
                                                         'must_equal_config_path': 'outside_safety.boundary_exit_counts_as_success'}}
        result = preflight.decisions_check({'user_decisions': decisions}, v2cfg)
        self.assertFalse(result['ok'])
        self.assertEqual(sorted(result['pending']), sorted(decisions))
        decisions['legacy_core_v1_comparison']['value'] = 'compare_invalid_on_mismatch'
        decisions['boundary_exit_counts_as_success']['value'] = 'a_different_value'
        result = preflight.decisions_check({'user_decisions': decisions}, v2cfg)
        self.assertFalse(result['ok'])
        self.assertTrue(result['problems'])  # comparison without reference, value differs from config
        decisions['legacy_core_v1_comparison']['value'] = 'not_compared'
        decisions['boundary_exit_counts_as_success']['value'] = 'configured_value'
        self.assertTrue(preflight.decisions_check({'user_decisions': decisions}, v2cfg)['ok'])

    def test_ready_is_refused_when_recorded_rows_have_other_inputs_or_parameters(self):
        """Review H1: a re-issued READY may not mix parameters or inputs into an existing ledger."""
        current = dict(parameter_sha256='p' * 64, input_manifest_sha256='i' * 64,
                       formal_registration_sha256='f' * 64)
        self.assertTrue(preflight.ledger_binding_check([], current)['ok'])
        rows = [dict(current, run_id='a001'), dict(current, run_id='a002')]
        self.assertTrue(preflight.ledger_binding_check(rows, current)['ok'])
        for key in current:
            with self.subTest(key=key):
                result = preflight.ledger_binding_check(rows + [dict(current, run_id='a003', **{key: 'x'})], current)
                self.assertFalse(result['ok'])
                self.assertEqual(result['mismatched_rows'], ['a003'])
        unbound = preflight.ledger_binding_check([{'run_id': 'a001'}], current)
        self.assertEqual((unbound['ok'], unbound['mismatched_rows']), (False, ['a001']))

    def test_unit_tests_bind_their_sources_and_fail_closed(self):
        tests = self.root / '04_プログラム/tests'
        tests.mkdir(parents=True)
        (tests / 'test_a.py').write_text('x = 1\n', encoding='utf-8')
        sources = preflight.test_source_sha256(self.root, ['tests.test_a'])
        self.assertEqual(sources, {'04_プログラム/tests/test_a.py': preflight.sha(tests / 'test_a.py')})
        passed = preflight.run_unit_tests(self.root, ['tests.test_a'],
                                          runner=lambda modules: (0, {'status': 'PASS', 'tests_run': 3}))
        self.assertEqual((passed['status'], passed['test_source_sha256']), ('PASS', sources))
        for runner in (lambda modules: (1, {'status': 'PASS', 'tests_run': 3}),
                       lambda modules: (0, {'status': 'FAIL', 'tests_run': 3}),
                       lambda modules: (0, {'status': 'PASS', 'tests_run': 0})):
            with self.subTest(runner=runner):
                self.assertEqual(preflight.run_unit_tests(self.root, ['tests.test_a'], runner=runner)['status'], 'FAIL')
        with self.assertRaises(ValueError):
            preflight.test_source_sha256(self.root, ['tests.missing'])


@unittest.skipUnless(shutil.which('git'), 'git is required to read .gitattributes')
class LineEndingTests(unittest.TestCase):
    PATHS = ['04_プログラム/config/jdrt_corrected_dynamic_v2.json',
             '04_プログラム/config/jdrt_corrected_dynamic_v2_core.json',
             '05_タスク管理/jdrt/JDRT-正規座標v2_full実験記録.md',
             '05_タスク管理/jdrt/JDRT-正規座標v2_セル検証台帳.jsonl',
             '05_タスク管理/jdrt/JDRT-正規座標v2_full実験記録_r4.md',
             '05_タスク管理/jdrt/JDRT-正規座標v2_セル検証台帳_r4.jsonl',
             '05_タスク管理/jdrt/JDRT-正規座標v2_full実験記録_r5.md',
             '05_タスク管理/jdrt/JDRT-正規座標v2_セル検証台帳_r5.jsonl',
             '05_タスク管理/jdrt/JDRT-正規座標v2_full実験記録_r6.md',
             '05_タスク管理/jdrt/JDRT-正規座標v2_セル検証台帳_r6.jsonl',
             '03_研究設計文書/jdrt/常総市JDRT_正規座標別系列_v2_技術追補5_通行止めによる強制停止_20261227.md',
             '03_研究設計文書/jdrt/常総市JDRT_正規座標別系列_v2_技術追補4_塞ぐ車の入れ替わり_20261226.md',
             '03_研究設計文書/jdrt/常総市JDRT_正規座標別系列_v2_技術追補3_はみ出した車に塞がれた歩行者と再検証_20261225.md',
             '06_研究結果/jdrt/joso_jdrt_corrected_dynamic_v2/formal_registration.json',
             '03_研究設計文書/jdrt/常総市JDRT_正規座標別系列_動的実験_PAP_v2.md',
             '03_研究設計文書/jdrt/常総市JDRT_正規座標別系列_動的実験_ParameterRegistry_v2.md']

    def test_sha_bound_v2_files_are_never_converted(self):
        result = subprocess.run(['git', '-c', 'core.quotepath=false', 'check-attr', 'text', '--', *self.PATHS],
                                cwd=ROOT, capture_output=True, text=True, encoding='utf-8')
        if result.returncode:
            self.skipTest('not a git work tree')
        values = dict(line.rsplit(': text: ', 1) for line in result.stdout.splitlines())
        self.assertEqual(values, {path: 'unset' for path in self.PATHS})


if __name__ == '__main__':
    unittest.main()


class CoreConfigurationTests(unittest.TestCase):
    def test_core_configuration_names_the_runtime_folders_and_existing_tests(self):
        from scripts.jdrt_v2_core import load_core_config
        from scripts.jdrt_v2_inputs import SERIES
        cfg = load_core_config(ROOT)
        self.assertEqual((cfg['series_id'], cfg['protocol'], cfg['registration_id']), (SERIES,) * 3)
        self.assertEqual(ROOT / cfg['workspace'], WORKSPACE)
        self.assertEqual(ROOT / cfg['rehearsal']['workspace'], REHEARSAL_ROOT)
        self.assertNotEqual(cfg['rehearsal']['protocol'], SERIES)
        self.assertNotEqual(cfg['rehearsal']['registration_id'], SERIES)
        self.assertTrue(preflight.test_source_sha256(ROOT, cfg['unit_test_modules']))

    def test_registration_and_revalidation_hold_for_the_stored_files(self):
        from scripts import jdrt_v2_core as core
        from scripts.jdrt_v2_runtime import implementation_shas
        cfg = core.load_core_config(ROOT)
        formal = preflight.formal_registration_check(ROOT, cfg['formal_registration'], cfg['series_id'])
        self.assertEqual(formal['problems'], [])
        records = [ROOT / name for name in cfg['record_files']]
        spec = core.revalidation_spec(ROOT, cfg, records, core.superseded_record_sets(ROOT, cfg, records))
        current = implementation_shas()
        for version in spec['versions']:
            run = {**current, **version['differing_files']}
            self.assertIs(core.validator_only_change(run, current, spec), version)
        self.assertNotIn(formal['sha256'], [v['formal_registration_sha256'] for v in spec['versions']])
        # The user decided both on 2026-12-14 (ledger JD-20261214-v2-three-decisions); the code never chooses them.
        self.assertEqual({k: v['value'] for k, v in cfg['user_decisions'].items()},
                         {'legacy_core_v1_comparison': 'compare_invalid_on_mismatch',
                          'boundary_exit_counts_as_success': 'separate_class_success_safety_unconfirmed'})
        self.assertTrue(all(v.get('decided') for v in cfg['user_decisions'].values()))
