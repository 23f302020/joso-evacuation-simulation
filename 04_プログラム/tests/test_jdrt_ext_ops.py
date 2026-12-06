"""Exercise the child CLI with T4 inputs and without native execution."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
import json
from pathlib import Path
import shutil
import sys
import unittest
from unittest.mock import Mock, patch


PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / 'tests'))
import test_jdrt_ext_runtime as t4
import scripts

if (Path(__file__).parent / 'jdrt_ext_ops.py').is_file():
    scripts.__path__.append(str(Path(__file__).resolve().parent))

from scripts import jdrt_ext_ops as ext


class ExtensionOpsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.addClassCleanup(t4.ExtensionBindingTest.doClassCleanups)
        t4.ExtensionBindingTest.setUpClass()
        cls.data = t4.ExtensionBindingTest()
        cls.root = cls.data.root
        cls.parent = cls.data.parent
        cls.data.copy(Path(ext.__file__), ext.OPS_IMPLEMENTATION)
        cls.make_depth()

    @classmethod
    def make_depth(cls):
        cfg, cells = cls.data.arm_files('depth', {
            'hazard.pedestrian_depth_m': t4.limit_depth_m(),
            'population.walk_depth_speed': {'model': 'asai_2009_still_water',
                                            'edge_depth_series': t4.inputs.DEPTH_CSV,
                                            'person_types': ['type3', 'type4']},
            'acceptance_gates': {ext.DEPTH_GATE: 'Depth audit passes'},
        })
        directory = cls.data.input_dirs['depth']
        shutil.copytree(cls.data.input_dirs['base'], directory)
        manifest = t4.read(directory / 'manifest.json')
        manifest.update({key: cfg[key] for key in ('series_id', 'registration_id', 'arm')})
        base_cfg = cls.data.configs['base']
        for old, new in ((base_cfg, cls.data.configs['depth']),
                         (base_cfg.with_name(f'{base_cfg.stem}_cells.json'), cells)):
            del manifest['source_sha256'][old.relative_to(cls.root).as_posix()]
            manifest['source_sha256'][new.relative_to(cls.root).as_posix()] = t4.sha(new)
        shutil.copyfile(cells, directory / 'cells.json')
        (directory / t4.inputs.DEPTH_CSV).write_bytes(b'edge_id,depth_m\n')
        t4.write_json(directory / t4.inputs.DEPTH_MANIFEST, {})
        with (directory / 'hazard.csv').open('ab') as stream:
            stream.write(b'depth fixture\n')
        for name in ('cells.json', 'hazard.csv', t4.inputs.DEPTH_CSV, t4.inputs.DEPTH_MANIFEST):
            digest = t4.sha(directory / name)
            manifest['artifacts'][name] = manifest['changed_artifacts'][name] = digest
        manifest['copied_from_parent'].remove('hazard.csv')
        manifest['physical_artifacts_sha256']['hazard.csv'] = manifest['artifacts']['hazard.csv']
        manifest['derivation_receipts'] = {
            'depth': {'path': 'out/depth-dataset/manifest.json',
                      'sha256': manifest['artifacts'][t4.inputs.DEPTH_MANIFEST]},
        }
        t4.write_json(directory / 'manifest.json', manifest)

    def setUp(self):
        for module in (t4.corrected, t4.corrected_inputs, ext.ops, ext.technical, ext.validation):
            self.enterContext(patch.object(module, 'ROOT', self.root))
        self.native = self.enterContext(patch.object(ext.technical, 'resolve_choice_toolchain', autospec=True))
        for module in (t4.corrected, ext.ops, ext.technical, ext.executor):
            self.enterContext(patch.object(module, 'load_binding', side_effect=AssertionError('Parent fallback')))
        self.run_fake = self.enterContext(patch.object(ext.executor, 'run', autospec=True))
        for module in (ext.ops, ext.technical):
            self.enterContext(patch.object(module, 'run', side_effect=AssertionError('Unscoped executor')))

    def cli(self, arm, command, *args, code=0):
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            if code == 2:
                with self.assertRaises(SystemExit) as stopped:
                    ext.main(['--arm', arm, command, *args], parent_binding=self.parent)
                self.assertEqual(stopped.exception.code, 2)
                return stderr.getvalue()
            self.assertEqual(ext.main(['--arm', arm, command, *args], parent_binding=self.parent), code)
        return json.loads(stdout.getvalue())

    def register(self, arm='base'):
        base = self.data.load(arm)
        binding = ext.ext_technical_binding(base)
        binding.records.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, binding.records)
        formal = binding.records / 'formal_registration.json'
        t4.write_json(formal, dict(status='REGISTERED_DYNAMIC_EXPERIMENT',
                                  registration_id=binding.parameters['registration_id'],
                                  implementation_sha256=binding.implementation,
                                  config_sha256=binding.parameter_sha256,
                                  input_manifest_sha256=binding.input_manifest_sha256))
        receipt = dict(status='AUTHORIZED', registration_id=binding.parameters['registration_id'],
                       formal_registration_sha256=t4.sha(formal), implementation_sha256=binding.implementation,
                       input_manifest_sha256=binding.input_manifest_sha256, parameter_sha256=binding.parameter_sha256,
                       technical_enabled=True, core_enabled=True)
        t4.write_json(binding.records / 'execution_authorization.json', receipt)
        return base, binding, receipt

    def parent_snapshot(self):
        roots = (self.parent.workspace, self.parent.records)
        return (t4.runtime.parent_sha_set(self.root),
                {path: t4.sha(path) for root in roots for path in root.rglob('*') if path.is_file()})

    def test_read_only_cli(self):
        before = self.data.snapshot()
        parent = self.parent_snapshot()
        status = self.cli('base', 'status')
        self.assertEqual(status['series_id'], 'joso_jdrt_ext_v1_base')
        self.assertFalse(status['formal_registration_record_present'])
        plan = self.cli('base', 'plan')
        self.assertEqual(plan['status'], 'OFFLINE_PLAN')
        self.assertFalse(plan['simulation_started'])
        self.assertEqual(len(plan['smokes']), 3)
        self.assertEqual(len(plan['fixtures']), len(ext.technical.fixtures.CASES))
        self.assertIn('nodes.xml', plan['fixtures'][0]['geometry'])
        preview = self.cli('base', 'plan-run', '--run-id', 'preview', '--cell-id', status['first_cell'])
        self.assertEqual(preview['status'], 'EXECUTION_PLAN')
        self.assertIn('No corrected-series', self.cli('base', 'check', '--run-id', 'preview', code=2))
        self.assertEqual(self.data.snapshot(), before)
        self.assertEqual(self.parent_snapshot(), parent)
        self.native.assert_not_called()
        self.run_fake.assert_not_called()

    def test_cli_requires_valid_arm(self):
        for argv in (['status'], ['--arm', 'depththr', 'status']):
            with self.subTest(argv=argv), redirect_stderr(StringIO()), self.assertRaises(SystemExit) as stopped:
                ext.main(argv, parent_binding=self.parent)
            self.assertEqual(stopped.exception.code, 2)

    def test_parent_activity_blocks_every_execution_command(self):
        cases = (('runs/parent_run/manifest.json', 'RUNNING'),
                 ('smoke/batches/orphan/manifest.json', 'RUNNING'),
                 ('record_transactions/pending/journal.json', 'PREPARED'))
        for name, status in cases:
            path = self.parent.workspace / name
            path.parent.mkdir(parents=True)
            t4.write_json(path, {'status': status})
            try:
                before = self.data.snapshot()
                for command in ('fixture', 'smoke', 'start-next', 'record', 'preflight'):
                    with self.subTest(name=name, command=command):
                        flags = ('--fixture-id', 'f', '--smoke-id', 's') if command == 'preflight' else ('--run-id', 'trial')
                        message = self.cli('base', command, *flags, code=2)
                        self.assertRegex(message, 'Unresolved recording transaction|active or unresolved')
                self.assertEqual(self.data.snapshot(), before)
            finally:
                shutil.rmtree(path.parent)
        self.native.assert_not_called()
        self.run_fake.assert_not_called()

    def test_rejects_missing_foreign_and_overlapping_bindings(self):
        base = self.data.load()
        candidates = [None, self.parent, self.data.load('walk050'),
                      replace(base, parameter_path=self.parent.parameter_path)]
        for key in ('workspace', 'records'):
            for parent in (self.parent.workspace, self.parent.records):
                for path in (parent, parent / 'child'):
                    candidates.append(replace(base, **{key: path}))
        before = self.data.snapshot()
        for candidate in candidates:
            with self.subTest(binding_path=candidate and candidate.parameter_path), \
                    patch.object(ext, 'load_ext_binding', return_value=candidate) as loader:
                self.cli('base', 'start-next', '--run-id', 'trial', code=2)
                loader.assert_called_once_with('base', parent_binding=self.parent)
        self.assertEqual(self.data.snapshot(), before)
        self.native.assert_not_called()
        self.run_fake.assert_not_called()

    def test_authorization_checks_child_formal_record_and_receipt(self):
        base, binding, receipt = self.register()
        self.assertEqual(set(binding.implementation),
                         set(base.implementation) | set(ext.technical.EXTENSION) | {ext.OPS_IMPLEMENTATION})
        self.assertEqual(binding.parameters['record_files'],
                         [(binding.records / name).relative_to(self.root).as_posix()
                          for name in ext.technical.RECORD_NAMES])
        self.assertTrue(self.cli('base', 'status')['formal_registration_record_present'])
        path = binding.records / 'execution_authorization.json'
        for key, value in dict(registration_id=self.parent.parameters['registration_id'], status='PENDING',
                               formal_registration_sha256='0', implementation_sha256={},
                               input_manifest_sha256='0', parameter_sha256='0', technical_enabled=1,
                               core_enabled=False).items():
            with self.subTest(key=key):
                t4.write_json(path, dict(receipt, **{key: value}))
                with self.assertRaisesRegex(ValueError, 'Invalid corrected-series execution authorization'):
                    ext.ext_authorization(base, binding, 'core')
        self.native.assert_not_called()
        self.assertTrue(ext.ext_authorization(base, binding, 'technical').parameters['simulation_authorized'])
        t4.write_json(path, receipt)
        self.assertTrue(ext.ext_authorization(base, binding, 'core').parameters['simulation_authorized'])
        self.assertFalse(binding.parameters['simulation_authorized'])
        formal = binding.records / 'formal_registration.json'
        t4.write_json(formal, dict(t4.read(formal), registration_id=self.parent.parameters['registration_id']))
        t4.write_json(path, dict(receipt, formal_registration_sha256=t4.sha(formal)))
        with self.assertRaisesRegex(ValueError, 'formal registration'):
            ext.ext_authorization(base, binding, 'core')

    def test_depth_gate_checks_each_report_before_ready(self):
        _, binding, _ = self.register('depth')
        fixture, smoke = ext.technical.batch_manifests(binding, 'f', 's')
        reports = binding.workspace / 'validation_reports'
        for directory in (fixture.parent, smoke.parent, reports, binding.workspace / 'driver_logs'):
            self.addCleanup(shutil.rmtree, directory, True)
        reports.mkdir()
        f_path, s_path = reports / 'f.json', reports / 's.json'
        for batch, path in ((fixture, f_path), (smoke, s_path)):
            batch.parent.mkdir(parents=True)
            t4.write_json(batch, {'status': 'COMPLETED', 'validations': [path.relative_to(self.root).as_posix()]})
        t4.write_json(f_path, {ext.DEPTH_GATE: {'status': 'PASS'}})
        with patch.object(ext.technical, 'prepare_ready', return_value={'status': 'READY'}) as ready:
            for report in (None, {}, {ext.DEPTH_GATE: {'status': 'FAIL'}}):
                if report is not None:
                    t4.write_json(s_path, report)
                before = self.data.snapshot()
                result = self.cli('depth', 'preflight', '--fixture-id', 'f', '--smoke-id', 's', code=1)
                self.assertEqual(result['missing_gate'], ext.DEPTH_GATE)
                self.assertEqual(self.data.snapshot(), before)
            ready.assert_not_called()
            self.native.assert_not_called()
            t4.write_json(s_path, {ext.DEPTH_GATE: {'status': 'PASS'}})
            self.assertEqual(self.cli('depth', 'preflight', '--fixture-id', 'f', '--smoke-id', 's')['status'], 'READY')
            ready.assert_called_once()
            no_gate = dict(binding.parameters, acceptance_gates={})
            self.assertFalse(ext._depth_gate_passes(replace(binding, parameters=no_gate), (fixture, smoke)))
        ordinary = self.cli('base', 'preflight', '--fixture-id', 'f', '--smoke-id', 's', code=1)
        self.assertNotIn('missing_gate', ordinary)

    def test_smoke_delegates_with_child_binding_and_only_writes_in_child_workspace(self):
        _, binding, _ = self.register()
        for directory in ('driver_logs', 'smoke'):
            self.addCleanup(shutil.rmtree, binding.workspace / directory, True)
        before = self.parent_snapshot()

        def validate(active, child, purpose):
            self.assertEqual(purpose, 'smoke')
            self.assertEqual(active.workspace, binding.workspace)
            return {'status': 'PASS', 'core_adoption_permitted': False, 'validation_report': f'{child}.json'}

        with patch.object(ext.validation, 'validate_run', side_effect=validate):
            result = self.cli('base', 'smoke', '--run-id', 'trial')
        self.assertEqual(result['status'], 'COMPLETED')
        self.assertEqual(len(result['validations']), 3)
        self.assertEqual(len(self.run_fake.call_args_list), 3)
        for call in self.run_fake.call_args_list:
            self.assertTrue(call.kwargs['binding'].parameters['simulation_authorized'])
            self.assertEqual(call.kwargs['binding'].records, binding.records)
        self.assertTrue((binding.workspace / 'smoke/batches/trial/manifest.json').is_file())
        self.assertEqual(self.parent_snapshot(), before)

    def test_record_transaction_uses_child_destinations(self):
        _, binding, _ = self.register()
        for name in ('driver_logs', 'record_transactions', 'validation_reports'):
            self.addCleanup(shutil.rmtree, binding.workspace / name, True)
        cell = binding.parameters['cells'][0]
        manifest = {**cell, 'purpose': 'core', 'run_id': 'trial',
                    'registration_id': binding.parameters['registration_id'],
                    'protocol': binding.parameters['protocol'],
                    'implementation_sha256': binding.implementation,
                    'input_manifest_sha256': binding.input_manifest_sha256}
        report = binding.workspace / 'validation_reports/trial.json'
        report.parent.mkdir()
        proof = {**manifest, 'status': 'PASS', 'core_adoption_permitted': True,
                 'historical_diagnostic': False, 'checks': {'core_preflight_provenance': True},
                 'components': {name: {'status': 'PASS'} for name in ext.validation.RUN_COMPONENTS},
                 'manifest_sha256': '0' * 64, 'validation_report': report.relative_to(self.root).as_posix()}
        t4.write_json(report, proof)
        parent = self.parent_snapshot()
        with patch.object(ext.validation, 'validate_run', return_value=proof), \
                patch.object(ext.technical, 'bind_run', return_value=manifest):
            self.cli('base', 'record', '--run-id', 'trial')
            self.assertEqual(self.cli('base', 'record', '--run-id', 'trial')['status'], 'ALREADY_RECORDED')
        for name in ext.technical.RECORD_NAMES:
            self.assertIn('trial', (binding.records / name).read_text(encoding='utf-8'))
        journals = list((binding.workspace / 'record_transactions').glob('*/journal.json'))
        self.assertEqual(len(journals), 1)
        self.assertEqual(self.parent_snapshot(), parent)
        self.run_fake.assert_not_called()

    def test_execution_wrapper_rejects_unbound_parent_and_other_arm_calls(self):
        self.register()
        for candidate in (None, self.parent, self.data.load('walk050')):
            with self.subTest(candidate=candidate and candidate.parameter_path), patch.object(
                    ext.technical, 'start_core', side_effect=lambda binding, run_id: ext.technical.run(
                        'cell', run_id, binding=candidate)):
                self.assertIn('authorized binding', self.cli('base', 'start-next', '--run-id', 'trial', code=2))
        self.run_fake.assert_not_called()

    def test_executor_context_restores_after_nested_calls_and_exceptions(self):
        old = ext.ops.run, ext.technical.run
        outer = ext.executor_for('walk050')
        inner = Mock()
        self.assertIs(outer, self.run_fake)
        def current(expected):
            self.assertEqual((ext.ops.run, ext.technical.run), (expected, expected))
        with ext._use_executor(outer):
            current(outer)
            with ext._use_executor(outer):
                current(outer)
            with self.assertRaisesRegex(RuntimeError, 'nested'):
                with ext._use_executor(inner):
                    current(inner)
                    raise RuntimeError('nested')
            current(outer)
        self.assertEqual((ext.ops.run, ext.technical.run), old)
        with self.assertRaisesRegex(RuntimeError, 'outer'):
            with ext._use_executor(inner):
                raise RuntimeError('outer')
        self.assertEqual((ext.ops.run, ext.technical.run), old)

    def test_depth_executor_missing_or_selected_without_parent_fallback(self):
        with patch.object(ext, 'import_module', side_effect=ModuleNotFoundError(name=ext._DEPTH_EXECUTOR)):
            with self.assertRaises(ext.DepthExecutorUnavailable):
                ext.executor_for('depth')
        module = Mock()
        with patch.object(ext, 'import_module', return_value=module) as importer:
            self.assertIs(ext.executor_for('depth'), module.run)
            importer.assert_called_once_with(ext._DEPTH_EXECUTOR)
        self.run_fake.assert_not_called()


if __name__ == '__main__':
    unittest.main()
