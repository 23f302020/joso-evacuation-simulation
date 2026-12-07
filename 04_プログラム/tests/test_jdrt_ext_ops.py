"""Exercise the child CLI with T4 inputs and without native execution."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
import tempfile
from types import SimpleNamespace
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
        for name in ext._DEPTH_IMPLEMENTATION:
            cls.data.copy(t4.PROJECT / 'scripts' / Path(name).name, name)
        cls.make_depth()

    @classmethod
    def make_depth(cls):
        cls.data.build_depth_arm({"acceptance_gates": {ext.DEPTH_GATE: "Depth audit passes"}})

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
        base, _, _ = self.register()
        invalid = 'verified binding for the selected extension arm'
        candidates = [(None, invalid), (self.parent, invalid), (self.data.load('walk050'), invalid),
                      (replace(base, parameter_path=self.parent.parameter_path), invalid)]
        for key in ('workspace', 'records'):
            for parent in (self.parent.workspace, self.parent.records):
                for path in (parent, parent / 'child'):
                    candidates.append((replace(base, **{key: path}), 'overlap the parent binding'))
        before = self.data.snapshot()
        for candidate, expected in candidates:
            with self.subTest(binding=candidate and candidate.parameter_path, expected=expected), \
                    patch.object(ext, 'load_ext_binding', return_value=candidate) as loader:
                message = self.cli('base', 'start-next', '--run-id', 'trial', code=2)
                self.assertIn(expected, message)
                loader.assert_called_once_with('base', parent_binding=self.parent)
        self.assertEqual(self.data.snapshot(), before)
        self.native.assert_not_called()
        self.run_fake.assert_not_called()

    def test_parent_writer_lock_blocks_preflight(self):
        lock = self.parent.workspace / 'driver_logs/writer.lock'
        lock.parent.mkdir()
        self.addCleanup(shutil.rmtree, lock.parent)
        lock.write_text('parent run\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'Parent series has an active writer lock'):
            ext.require_parent_idle(self.parent)
        message = self.cli('base', 'preflight', '--fixture-id', 'f', '--smoke-id', 's', code=2)
        self.assertIn('Parent series has an active writer lock', message)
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
        base, binding, _ = self.register('depth')
        fixture, smoke = ext.technical.batch_manifests(binding, 'f', 's')
        reports = binding.workspace / 'validation_reports'
        for directory in (fixture.parent, smoke.parent, reports, binding.workspace / 'driver_logs'):
            self.addCleanup(shutil.rmtree, directory, True)
        reports.mkdir()
        f_path, s_path = reports / 'f.json', reports / 's.json'
        proofs = {}
        for purpose, batch, path, run_id in (('fixture', fixture, f_path, 'f_c01'),
                                             ('smoke', smoke, s_path, 's_s01')):
            batch.parent.mkdir(parents=True)
            t4.write_json(batch, {'status': 'COMPLETED', 'validations': [path.relative_to(self.root).as_posix()]})
            folder = ext.technical.output_directory(binding, run_id, purpose)
            folder.mkdir(parents=True)
            self.addCleanup(shutil.rmtree, folder.parent if purpose == 'fixture' else folder, True)
            inputs = binding.inputs
            parameter = binding.parameter_path
            if purpose == 'fixture':
                inputs = folder.parent / 'fixture_inputs'
                inputs.mkdir()
                parameter = inputs / 'fixture_parameters.json'
                t4.write_json(parameter, binding.parameters)
                t4.write_json(inputs / 'manifest.json', {'fixture_case': 'walk_reroute'})
            identity = dict(run_id=run_id, purpose=purpose, implementation_sha256=binding.implementation,
                            input_manifest_sha256=t4.sha(inputs / 'manifest.json'))
            manifest = folder / 'manifest.json'
            t4.write_json(manifest, dict(identity, status='COMPLETED',
                                         registration_id=binding.parameters['registration_id'],
                                         input_directory=inputs.relative_to(self.root).as_posix(),
                                         parameter_path=parameter.relative_to(self.root).as_posix()))
            identity['manifest_sha256'] = t4.sha(manifest)
            proofs[purpose] = dict(identity, status='PASS', **{ext.DEPTH_GATE: dict(identity, status='PASS')})
        t4.write_json(f_path, proofs['fixture'])
        with patch.object(ext.technical, 'prepare_ready', return_value={'status': 'READY'}) as ready, \
             patch.object(ext, 'write_ext_ready', return_value={'status': 'READY'}) as ext_ready, \
             patch.object(ext, '_ext_evidence', return_value={}):
            for report in (None, {}, {ext.DEPTH_GATE: {'status': 'FAIL'}}):
                if report is not None:
                    t4.write_json(s_path, report)
                before = self.data.snapshot()
                result = self.cli('depth', 'preflight', '--fixture-id', 'f', '--smoke-id', 's', '--ext-id', 'e', code=1)
                self.assertEqual(result['missing_gate'], ext.DEPTH_GATE)
                self.assertEqual(self.data.snapshot(), before)
            ready.assert_not_called()
            self.native.assert_not_called()
            smoke_proof = proofs['smoke']
            for key, value in (('run_id', 'another_run'), ('implementation_sha256', {}),
                               ('input_manifest_sha256', '0' * 64)):
                with self.subTest(key=key):
                    t4.write_json(s_path, dict(smoke_proof, **{
                        ext.DEPTH_GATE: dict(smoke_proof[ext.DEPTH_GATE], **{key: value})}))
                    result = self.cli('depth', 'preflight', '--fixture-id', 'f', '--smoke-id', 's', '--ext-id', 'e', code=1)
                    self.assertEqual(result['missing_gate'], ext.DEPTH_GATE)
            forged = dict(smoke_proof, input_manifest_sha256='0' * 64, **{
                ext.DEPTH_GATE: dict(smoke_proof[ext.DEPTH_GATE], input_manifest_sha256='0' * 64)})
            t4.write_json(s_path, forged)
            self.assertFalse(ext._depth_gate_passes(binding, forged, forged[ext.DEPTH_GATE], 'smoke'))
            ready.assert_not_called()
            t4.write_json(s_path, smoke_proof)
            self.assertEqual(self.cli('depth', 'preflight', '--fixture-id', 'f', '--smoke-id', 's',
                                      code=1)['status'], 'NOT_READY')  # no --ext-id: EX-02 evidence missing
            ext_ready.assert_not_called()
            ready.reset_mock()
            self.assertEqual(self.cli('depth', 'preflight', '--fixture-id', 'f', '--smoke-id', 's',
                                      '--ext-id', 'e')['status'], 'READY')
            ready.assert_called_once()
            ext_ready.assert_called_once()
            no_gate = dict(binding.parameters, acceptance_gates={})
            result = ext._preflight(base, replace(binding, parameters=no_gate), self.parent, 'f', 's', 'e')
            self.assertEqual(result['missing_gate'], ext.DEPTH_GATE)
            gates = {**binding.parameters['acceptance_gates'], 'another_audit': 'PASS'}
            extra = replace(binding, parameters=dict(binding.parameters, acceptance_gates=gates))
            with patch.object(ext, 'ext_authorization', return_value=extra):
                result = ext._preflight(base, extra, self.parent, 'f', 's', 'e')
            self.assertEqual(result['status'], 'NOT_READY')
            self.assertEqual(result['missing_gate'], 'another_audit')
        ordinary = self.cli('base', 'preflight', '--fixture-id', 'f', '--smoke-id', 's', '--ext-id', 'e', code=1)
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

    def test_status_shows_depth_not_ready_without_the_child_receipt(self):
        _, binding, _ = self.register('depth')
        with patch.object(ext.ops, 'status', side_effect=lambda b: {'technical_ready': True}):
            status = self.cli('depth', 'status')
            self.assertIs(status['ext_ready'], False)
            self.assertIs(status['technical_ready'], False)
            with patch.object(ext, 'require_ext_ready', return_value={}):
                status = self.cli('depth', 'status')
            self.assertIs(status['ext_ready'], True)
            self.assertIs(status['technical_ready'], True)
            self.assertNotIn('ext_ready', self.cli('base', 'status'))


class DepthOpsWiringTest(unittest.TestCase):
    cli = ExtensionOpsTest.cli

    def setUp(self):
        self.root = self.enterContext(t4.inputs.jdrt_ext_depth_series._temporary_directory(tempfile.gettempdir()))
        cfg = t4.read(PROJECT / 'config/jdrt_realtime_choice_corrected_v1.json')
        self.parent = object()
        self.bindings = {}
        for arm in ('base', 'depth'):
            workspace = self.root / arm
            self.bindings[arm] = SimpleNamespace(parameters=dict(cfg, arm=arm), workspace=workspace,
                                                 implementation={'depth.py': 'a' * 64})
        for module in (ext.corrected, ext.technical, ext.validation, t4.corrected_inputs):
            self.enterContext(patch.object(module, 'ROOT', self.root))
        self.enterContext(patch.object(ext, 'load_ext_binding', side_effect=lambda arm, **_: self.bindings[arm]))
        self.enterContext(patch.object(ext, 'ext_technical_binding', side_effect=lambda binding: binding))
        self.enterContext(patch.object(ext, 'ext_authorization', side_effect=lambda base, binding, scope: binding))
        for name in ('_require_isolated', '_check_write_paths', 'require_parent_idle'):
            self.enterContext(patch.object(ext, name))
        self.enterContext(patch.object(ext.technical, 'smoke_plan', return_value=[]))
        self.native = self.enterContext(patch.object(ext.technical, 'resolve_choice_toolchain', autospec=True))

    def test_depth_plan_has_all_cases_and_writes_nothing(self):
        before = list(self.root.rglob("*"))
        plan = self.cli('depth', 'plan')
        expected = (*ext.depth_fixtures.parent.CASES, *ext.depth_fixtures.EXT_CASES)
        self.assertEqual([row['case'] for row in plan['fixtures']], list(expected))
        self.assertEqual(len(plan['fixtures']), 32 + len(ext.depth_fixtures.EXT_CASES))
        self.assertFalse(plan['simulation_started'])
        self.assertEqual(list(self.root.rglob("*")), before)
        self.native.assert_not_called()

    def test_validate_routes_only_depth_to_child_validator(self):
        for arm in ('depth', 'base'):
            binding = self.bindings[arm]
            with patch.object(ext.depth_validate, 'validate_depth_run', return_value={'status': 'PASS'}) as depth, \
                 patch.object(ext.validation, 'validate_run', return_value={'status': 'PASS'}) as parent:
                self.assertEqual(self.cli(arm, 'validate', '--run-id', 'a')['status'], 'PASS')
                called, unused = (depth, parent) if arm == 'depth' else (parent, depth)
                called.assert_called_once_with(binding, 'a', 'core')
                unused.assert_not_called()

    def test_depth_batch_dispatch_restores_parent_interfaces(self):
        originals = ext.technical.fixtures, ext.technical.fixture_plan, ext.technical.validation

        def batch(binding, kind, run_id):
            self.assertIs(ext.technical.fixtures.prepare, ext.depth_fixtures.prepare_ext)
            self.assertIs(ext.technical.fixtures.write_geometry, ext.depth_fixtures.write_geometry_ext)
            self.assertIs(ext.technical.fixtures.reference.evaluate, ext.depth_fixtures.evaluate)
            self.assertIs(ext.technical.validation.validate_run, ext.depth_validate.validate_depth_run)
            self.assertIs(ext.technical.fixture_plan, ext.depth_fixtures.batch_plan)
            for nested_arm in ('base', 'depth'):
                with ext._use_batch(nested_arm):
                    expected = originals[0] if nested_arm == 'base' else ext.depth_fixtures
                    self.assertIs(ext.technical.fixtures, expected)
                self.assertIs(ext.technical.fixtures, ext.depth_fixtures)
            self.assertIs(binding, self.bindings['depth'])
            if kind == 'fixture':
                raise RuntimeError('fake batch failure')
            return {'status': 'COMPLETED'}

        with patch.object(ext, 'executor_for'), patch.object(ext.technical, 'execute_batch', side_effect=batch):
            for kind in ('smoke', 'fixture', 'smoke'):
                self.cli('depth', kind, '--run-id', 'a', code=2 if kind == 'fixture' else 0)
                self.assertEqual((ext.technical.fixtures, ext.technical.fixture_plan,
                                  ext.technical.validation), originals)

    def test_gate_binds_nested_identity_to_current_fixture_or_smoke(self):
        workspace = self.bindings['depth'].workspace
        inputs = workspace / 'inputs'
        inputs.mkdir(parents=True)
        parameter = workspace / 'cfg.json'
        registration = 'child'
        t4.write_json(inputs / 'manifest.json', {'role': 'smoke'})
        binding = SimpleNamespace(workspace=workspace, inputs=inputs, parameter_path=parameter,
                                  implementation=self.bindings['depth'].implementation,
                                  input_manifest_sha256=t4.sha(inputs / 'manifest.json'),
                                  parameters={'registration_id': registration})
        for purpose in ('fixture', 'smoke'):
            with self.subTest(purpose=purpose):
                folder = ext.technical.output_directory(binding, 'sample', purpose)
                folder.mkdir(parents=True)
                source, cfg = inputs, parameter
                if purpose == 'fixture':
                    source = folder.parent / 'fixture_inputs'
                    source.mkdir()
                    cfg = source / 'fixture_parameters.json'
                    t4.write_json(cfg, {})
                    t4.write_json(source / 'manifest.json', {'role': 'fixture'})
                identity = dict(run_id='sample', purpose=purpose, implementation_sha256=binding.implementation,
                                input_manifest_sha256=t4.sha(source / 'manifest.json'))
                manifest = folder / 'manifest.json'
                t4.write_json(manifest, dict(identity, registration_id=registration, status='COMPLETED',
                                             input_directory=source.relative_to(self.root).as_posix(),
                                             parameter_path=cfg.relative_to(self.root).as_posix()))
                audit = dict(identity, status='PASS', manifest_sha256=t4.sha(manifest))
                report = dict(audit)
                self.assertTrue(ext._depth_gate_passes(binding, report, audit, purpose))
                for key, value in (('run_id', 'foreign'), ('implementation_sha256', {}),
                                   ('input_manifest_sha256', '0' * 64)):
                    self.assertFalse(ext._depth_gate_passes(binding, report, dict(audit, **{key: value}), purpose))
                t4.write_json(source / 'manifest.json', {'role': 'changed'})
                self.assertFalse(ext._depth_gate_passes(binding, report, audit, purpose))


class DepthRecordGateTest(DepthOpsWiringTest):
    """S2: recording a depth core run must pass the child audit inside the batch swap."""

    def run_record(self, arm, validator_result=None, recorded=None):
        originals = ext.technical.fixtures, ext.technical.fixture_plan, ext.technical.validation
        seen = {}

        def record(binding, run_id):
            seen['validate'] = ext.technical.validation.validate_run
            if arm == 'depth':
                seen['result'] = ext.technical.validation.validate_run(binding, run_id)
            return recorded or {'status': 'RECORDED'}

        with patch.object(ext.technical, 'record_core', side_effect=record), \
             patch.object(ext.depth_validate, 'validate_depth_run',
                          return_value=validator_result) as depth:
            result = self.cli(arm, 'record', '--run-id', 'a', code=2 if validator_result is None
                              and arm == 'depth' else 0)
        self.assertEqual((ext.technical.fixtures, ext.technical.fixture_plan,
                          ext.technical.validation), originals)
        return result, seen, depth

    def test_depth_record_runs_inside_the_swap_and_needs_a_passing_audit(self):
        binding = self.bindings['depth']
        report = {'run_id': 'a', 'status': 'PASS', 'depth_speed_cap_audit': {'status': 'PASS'}}
        with patch.object(ext, '_depth_gate_passes', return_value=True) as gate, \
             patch.object(ext, 'require_ext_ready') as receipt:
            result, seen, depth = self.run_record('depth', report)
        receipt.assert_called_once()
        self.assertEqual(result['status'], 'RECORDED')
        self.assertIsNot(seen['validate'], ext.validation.validate_run)
        depth.assert_called_once_with(binding, 'a', 'core')
        self.assertEqual(gate.call_args.args[-1], 'core')

    def test_depth_record_is_refused_when_the_audit_does_not_pass(self):
        report = {'run_id': 'a', 'status': 'PASS', 'depth_speed_cap_audit': {'status': 'INVALID'}}
        with patch.object(ext, '_depth_gate_passes', return_value=False), \
             patch.object(ext, 'require_ext_ready'):
            originals = ext.technical.fixtures, ext.technical.fixture_plan, ext.technical.validation
            with patch.object(ext.technical, 'record_core',
                              side_effect=lambda b, r: ext.technical.validation.validate_run(b, r)), \
                 patch.object(ext.depth_validate, 'validate_depth_run', return_value=report):
                self.cli('depth', 'record', '--run-id', 'a', code=2)
            self.assertEqual((ext.technical.fixtures, ext.technical.fixture_plan,
                              ext.technical.validation), originals)

    def test_non_depth_record_keeps_the_parent_validator(self):
        with patch.object(ext.depth_validate, 'validate_depth_run') as depth:
            result, seen, _ = self.run_record('base', {'status': 'PASS'})
        self.assertEqual(result['status'], 'RECORDED')
        self.assertIs(seen['validate'], ext.validation.validate_run)
        depth.assert_not_called()


class ExtReadyReceiptTest(DepthOpsWiringTest):
    """M1 案A: parent-format READY has 32 cases; EX-02 evidence is a separate, re-verified receipt."""

    def test_ready_suite_is_the_parents_32_cases(self):
        binding = self.bindings['depth']
        plan = ext.depth_fixtures.batch_plan(binding, 'r')
        self.assertEqual([row['case'] for row in plan], list(ext.depth_fixtures.parent.CASES))
        self.assertEqual(tuple(ext.depth_fixtures.CASES), tuple(ext.depth_fixtures.parent.CASES))
        evidence = ext.depth_fixtures.evidence_plan(binding, 'e')
        self.assertEqual([row['case'] for row in evidence], list(ext.depth_fixtures.EXT_CASES))
        self.assertEqual(len({row['child_run_id'] for row in (*plan, *evidence)}), len(plan) + len(evidence))

    def test_non_depth_arm_needs_no_receipt_and_has_no_ext_fixture(self):
        self.assertIsNone(ext.require_ext_ready(self.bindings['base']))
        self.assertIn('depth arm', self.cli('base', 'ext-fixture', '--run-id', 'e', code=2))

    def test_missing_or_stale_receipt_is_refused(self):
        binding = self.bindings['depth']
        binding.workspace.mkdir(parents=True, exist_ok=True)
        target = binding.workspace / ext.EXT_READY_NAME
        self.addCleanup(lambda: target.unlink(missing_ok=True))
        with self.assertRaisesRegex(ValueError, 'EX-02 READY receipt is required'):
            ext.require_ext_ready(binding)
        ready = binding.workspace / 'preflight_ready.json'
        self.addCleanup(lambda: ready.unlink(missing_ok=True))
        t4.write_json(ready, {'status': 'READY'})
        receipt = dict(status='READY', registration_id=binding.parameters['registration_id'],
                       ext_batch_id='e', implementation_sha256=binding.implementation,
                       ready_sha256=t4.sha(ready), evidence_sha256={})
        for key, value in (('ready_sha256', '0' * 64), ('implementation_sha256', {}),
                           ('registration_id', 'other'), ('status', 'NOT_READY')):
            t4.write_json(target, dict(receipt, **{key: value}))
            with self.assertRaisesRegex(ValueError, 'stale'):
                ext.require_ext_ready(binding)

    def test_evidence_changes_after_the_receipt_are_refused(self):
        binding = self.bindings['depth']
        binding.workspace.mkdir(parents=True, exist_ok=True)
        target = binding.workspace / ext.EXT_READY_NAME
        ready = binding.workspace / 'preflight_ready.json'
        for path in (target, ready):
            self.addCleanup(lambda p=path: p.unlink(missing_ok=True))
        t4.write_json(ready, {'status': 'READY'})
        t4.write_json(target, dict(status='READY', registration_id=binding.parameters['registration_id'],
                                   ext_batch_id='e', implementation_sha256=binding.implementation,
                                   ready_sha256=t4.sha(ready), evidence_sha256={'a': '1' * 64}))
        with patch.object(ext, '_ext_evidence', return_value={self.root / 'a': '2' * 64}), \
             patch.object(ext.technical, 'relative', side_effect=lambda p: 'a'):
            with self.assertRaisesRegex(ValueError, 'changed after the receipt'):
                ext.require_ext_ready(binding)

    def test_receipt_is_never_overwritten_and_needs_the_parent_ready(self):
        binding = self.bindings['depth']
        binding.workspace.mkdir(parents=True, exist_ok=True)
        target = binding.workspace / ext.EXT_READY_NAME
        ready = binding.workspace / 'preflight_ready.json'
        for path in (target, ready):
            self.addCleanup(lambda p=path: p.unlink(missing_ok=True))
        with self.assertRaisesRegex(ValueError, 'Parent-format READY is required'):
            ext.write_ext_ready(binding, 'e')
        t4.write_json(ready, {'status': 'READY'})
        t4.write_json(target, {'status': 'READY'})
        with self.assertRaisesRegex(ValueError, 'already exists'):
            ext.write_ext_ready(binding, 'e')

    def make_evidence(self, ext_id='e'):
        binding = self.bindings['depth']
        batch = ext._ext_manifest_path(binding, ext_id)
        self.addCleanup(shutil.rmtree, batch.parent, True)
        batch.parent.mkdir(parents=True)
        reports = binding.workspace / 'validation_reports'
        reports.mkdir(parents=True, exist_ok=True)
        cases, names = [], []
        for index, case in enumerate(ext.depth_fixtures.EXT_CASES, 1):
            child = f'{ext_id}_x{index:02d}'
            cases.append(dict(case=case, status='PASS', child_run_id=child))
            if case in ext.depth_fixtures.FAILURE_CASES:
                continue
            inputs = ext.technical.output_directory(binding, child, 'fixture').parent / 'fixture_inputs'
            inputs.mkdir(parents=True)
            self.addCleanup(shutil.rmtree, inputs.parent, True)
            t4.write_json(inputs / 'manifest.json', {'fixture_case': case})
            report = reports / f'{child}.json'
            self.addCleanup(lambda p=report: p.unlink(missing_ok=True))
            t4.write_json(report, {'run_id': child, ext.DEPTH_GATE: {'status': 'PASS'}})
            names.append(report.relative_to(self.root).as_posix())
        good = dict(kind='ext_depth_evidence', status='COMPLETED', purpose='fixture', run_id=ext_id,
                    registration_id=binding.parameters['registration_id'],
                    implementation_sha256=binding.implementation,
                    depth_factory_sha256=ext.technical.sha(Path(ext.depth_fixtures.__file__)),
                    cases=cases, validations=names)
        t4.write_json(batch, good)
        return binding, batch, good

    def test_evidence_batch_must_be_complete_and_bound(self):
        binding, batch, good = self.make_evidence()
        with patch.object(ext, '_depth_gate_passes', return_value=True):
            self.assertEqual(len(ext._ext_evidence(binding, 'e')), 3)  # the unchanged batch passes
            cases = good['cases']
            for key, value in (('status', 'FAILED'), ('kind', 'x'), ('run_id', 'z'), ('purpose', 'smoke'),
                               ('registration_id', 'other'), ('implementation_sha256', {}),
                               ('depth_factory_sha256', '0' * 64), ('cases', cases[:3]),
                               ('cases', [dict(c, status='FAIL') for c in cases]),
                               ('cases', [dict(c, child_run_id='f_x') for c in cases]),
                               ('validations', good['validations'][:1]),
                               ('validations', [good['validations'][0]] * 2)):
                with self.subTest(key=key):
                    t4.write_json(batch, dict(good, **{key: value}))
                    with self.assertRaisesRegex(ValueError, 'incomplete or not bound'):
                        ext._ext_evidence(binding, 'e')
            t4.write_json(batch, dict(good, validations=good['validations'][::-1]))
            with self.assertRaisesRegex(ValueError, 'not bound to its case'):
                ext._ext_evidence(binding, 'e')
            t4.write_json(batch, good)
            with patch.object(ext, '_depth_gate_passes', return_value=False):
                with self.assertRaisesRegex(ValueError, 'depth_speed_cap_audit'):
                    ext._ext_evidence(binding, 'e')

    def test_preflight_checks_evidence_before_writing_the_parent_ready(self):
        binding = base = self.bindings['depth']
        with patch.object(ext, '_preflight_parent_format') as parent_ready:
            self.assertEqual(ext._preflight(base, binding, self.parent, 'f', 's')['missing'], 'ext_id')
            result = ext._preflight(base, binding, self.parent, 'f', 's', 'missing_batch')
            self.assertEqual((result['status'], result['missing']), ('NOT_READY', 'ext_evidence'))
            parent_ready.assert_not_called()


if __name__ == '__main__':
    unittest.main()
