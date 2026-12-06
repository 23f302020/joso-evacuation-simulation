import csv
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import gzip
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.test_jdrt_ext_depth_control import depth_settings, write_depths

import scripts

OUT = Path(__file__).resolve().parent
scripts.__path__.append(str(OUT))

from scripts import jdrt_corrected_dynamic_inputs as dynamic
from scripts import jdrt_corrected_run_validate as parent
from scripts import jdrt_corrected_runtime as runtime
from scripts import jdrt_ext_depth_validate as validate
from scripts import jdrt_realtime_choice_validate as choice
from scripts.jdrt_ext_depth_speed import limit_depth_m, speed_cap
from scripts.jdrt_ext_params import EXTENSION_FAMILY


TYPES = {'vClass': 'pedestrian', 'maxSpeed': '1.0', 'desiredMaxSpeed': '1.0'}


def contract_event(cap):
    return dict(enforced_stage_speed_mps=cap, person_type_max_mps=cap,
                person_speed_factor=0.8, person_max_mps=min(cap, 0.8))


def save_json(path, data):
    path.write_text(json.dumps(data), encoding='utf-8')
    return parent.file_sha(path)


class ContractTests(unittest.TestCase):
    def test_relaxed_contract(self):
        self.assertFalse(choice.walk_speed_contract(contract_event(0.6), 1.0, TYPES))
        self.assertTrue(validate.relaxed_walk_speed_contract(contract_event(0.6), 1.0, TYPES))
        for event in (contract_event(1.01), contract_event(0), contract_event(-0.1),
                      dict(contract_event(0.6), person_type_max_mps=0.7),
                      dict(contract_event(0.6), person_max_mps=0.5),
                      dict(contract_event(0.6), person_speed_factor=0.5)):
            with self.subTest(event=event):
                self.assertFalse(validate.relaxed_walk_speed_contract(event, 1.0, TYPES))
        for attributes in (dict(TYPES, vClass='passenger'), dict(TYPES, maxSpeed='0.9'),
                           dict(TYPES, desiredMaxSpeed='0.9')):
            self.assertFalse(validate.relaxed_walk_speed_contract(contract_event(0.6), 1.0, attributes))

    def test_patch_normal_exception_nested_and_reentered(self):
        original = choice.walk_speed_contract
        args = contract_event(0.6), 1.0, TYPES
        for _ in range(2):
            with validate.walk_speed_contract_patched():
                self.assertTrue(choice.walk_speed_contract(*args))
                with self.assertRaisesRegex(RuntimeError, 'inner'):
                    with validate.walk_speed_contract_patched():
                        self.assertTrue(choice.walk_speed_contract(*args))
                        raise RuntimeError('inner')
                self.assertTrue(choice.walk_speed_contract(*args))
            self.assertIs(choice.walk_speed_contract, original)
        with self.assertRaisesRegex(RuntimeError, 'outer'):
            with validate.walk_speed_contract_patched():
                raise RuntimeError('outer')
        self.assertIs(choice.walk_speed_contract, original)

    def test_patch_isolated_from_other_calls(self):
        original = choice.walk_speed_contract
        args = contract_event(0.6), 1.0, TYPES

        def other_validation():
            self.assertFalse(choice.walk_speed_contract(*args))
            with validate.walk_speed_contract_patched():
                self.assertTrue(choice.walk_speed_contract(*args))
            self.assertFalse(choice.walk_speed_contract(*args))

        with ThreadPoolExecutor(max_workers=1) as pool:
            with validate.walk_speed_contract_patched():
                pool.submit(other_validation).result(timeout=5)
                self.assertTrue(choice.walk_speed_contract(*args))
        self.assertIs(choice.walk_speed_contract, original)


class AuditTests(unittest.TestCase):
    def setUp(self):
        # mkdtemp uses restrictive ACLs on this Windows runtime. A tempfile
        # supplies the name while mkdir inherits the out/ ACL.
        with tempfile.NamedTemporaryFile() as name:
            root = Path(name.name)
        root.mkdir()
        self.addCleanup(self._remove_tree, root)
        for module in (parent, runtime, dynamic):
            self.enterContext(patch.object(module, 'ROOT', root))

        self.purpose = 'smoke'
        self.workspace = root / 'child'
        self.inputs = self.workspace / 'registered01'
        self.inputs.mkdir(parents=True)
        self.parameter = root / 'child.json'
        self.depth_path = self.inputs / 'edge_depth_series.csv'
        self.hazard_path = self.inputs / 'hazard.csv'
        self.run = self.workspace / 'smoke' / 'run-a'
        self.run.mkdir(parents=True)
        self.cfg = dict(arm='depth', extension_family=EXTENSION_FAMILY, workspace='child',
                        series_id='joso_jdrt_ext_v1_depth', registration_id='joso_jdrt_ext_v1_depth',
                        population=dict(walk_depth_speed=depth_settings(), walk_mps={'type3': 1.0, 'type4': 0.58}))
        self.impl = {'executor.py': 'a' * 64}
        self.events = [
            self.cap(298.5, 'a', 0.1, 'initial'),
            dict(time_sec=298.5, event='walk_plan', person_id='p', stage='initial', route=['a', 'b'],
                 enforced_stage_speed_mps=speed_cap(1.0, 0.1)),
            dict(time_sec=298.5, event='walk_departure', person_id='p'),
            self.cap(299.5, 'b', 0.2, 'tick'),
            self.cap(300, 'b', 0.3, 'tick'),
        ]
        self.fields = ['time_sec', 'kind', 'actor_id', 'road_id', 'phase', 'observation_kind', 'speed_mps']
        self.rows = [(299, 'a', 0.7), (299.5, 'b', 0.7), (300, ':junction', 0.6), (300.5, 'b', 0.55)]
        self.depths = dict(a=(0.1, 0.1), b=(0.2, 0.3))
        self.closures = dict(a='', b='')
        self.manifest_overrides = {}

    @staticmethod
    def _remove_tree(root):
        import shutil

        shutil.rmtree(root)

    @staticmethod
    def cap(time, edge, depth, trigger):
        return dict(time_sec=time, event='walk_speed_cap', person_id='p', edge_id=edge, depth_m=depth,
                    registered_mps=1.0, cap_mps=speed_cap(1.0, depth), trigger=trigger)

    def write_run(self):
        write_depths(self.depth_path, **self.depths)
        self.hazard_path.write_text('edge_id,mode,closure_sec\n' + ''.join(
            f'{edge},pedestrian,{closure}\n' for edge, closure in self.closures.items()), encoding='utf-8')
        base_sha = save_json(self.inputs / 'manifest.json', dict(artifacts={
            path.name: parent.file_sha(path) for path in (self.depth_path, self.hazard_path)}))
        config_sha = save_json(self.parameter, self.cfg)
        self.binding = runtime.SeriesBinding(self.parameter, self.workspace, self.inputs, self.workspace / 'records',
                                             self.cfg, {}, self.impl, frozenset(), config_sha, base_sha)
        run_inputs, parameter, input_sha = self.inputs, self.parameter, base_sha
        if self.purpose == 'fixture':
            run_inputs = self.run.parent / 'fixture_inputs'
            run_inputs.mkdir(exist_ok=True)
            parameter = run_inputs / 'fixture_parameters.json'
            config_sha = save_json(parameter, self.cfg)
            hazard = run_inputs / 'hazard.csv'
            hazard.write_bytes(self.hazard_path.read_bytes())
            depth = run_inputs / self.depth_path.name
            depth.write_bytes(self.depth_path.read_bytes())
            input_sha = save_json(run_inputs / 'manifest.json', dict(
                fixture_case='depth_edge_and_internal',
                artifacts={path.name: parent.file_sha(path) for path in (depth, hazard)}))
        (self.run / 'events.jsonl').write_text(''.join(json.dumps(e) + '\n' for e in self.events), encoding='utf-8')
        with gzip.open(self.run / 'actor_observations.csv.gz', 'wt', encoding='utf-8', newline='') as stream:
            writer = csv.writer(stream)
            writer.writerow(self.fields)
            for now, road, speed in self.rows:
                writer.writerow([now, 'walk', 'p', road, 'after_step_before_control', 'onroad', speed])
        (self.run / 'common_realization.csv').write_text('person_id,person_type\np,type3\n', encoding='utf-8')
        manifest = dict(run_id='run-a', purpose=self.purpose, status='COMPLETED', step_sec=0.5, end_sec=300.5,
                        registration_id=self.cfg['registration_id'], implementation_sha256=self.impl,
                        parameter_path=parameter.relative_to(parent.ROOT).as_posix(), parameter_sha256=config_sha,
                        input_directory=run_inputs.relative_to(parent.ROOT).as_posix(), input_manifest_sha256=input_sha,
                        output_sha256={name: parent.file_sha(self.run / name) for name in (
                            'events.jsonl', 'actor_observations.csv.gz', 'common_realization.csv')})
        manifest.update(self.manifest_overrides)
        self.manifest_sha = save_json(self.run / 'manifest.json', manifest)
        return manifest

    def audit(self):
        self.write_run()
        return validate.audit_depth_speed_cap(self.binding, 'run-a', self.purpose)

    def rejected(self, check):
        report = self.audit()
        self.assertEqual(report['status'], 'INVALID', report)
        self.assertIs(report['checks'][check], False, report)
        self.assertIn(check, report['errors'])

    def test_pass_across_edge_and_grid(self):
        report = self.audit()
        self.assertEqual(report['status'], 'PASS', report)
        self.assertEqual(report['run_id'], 'run-a')
        self.assertEqual(report['implementation_sha256'], self.impl)
        self.assertEqual(report['input_manifest_sha256'], self.binding.input_manifest_sha256)

    def test_registered_speed_exceeded(self):
        # Smaller than the formula tolerance, so the hard bound must reject it.
        self.depths['a'] = (0, 0)
        cap = 1.0 + 1e-10
        self.events[0].update(depth_m=0, cap_mps=cap)
        self.events[1]['enforced_stage_speed_mps'] = cap
        self.rejected('registered_bound')

    def test_formula_mismatch(self):
        self.events[-1]['cap_mps'] += 0.01
        self.rejected('depth_formula')

    def test_external_edge_update_omitted(self):
        del self.events[-2]
        self.rejected('updates')

    def test_grid_update_omitted_on_internal_edge(self):
        self.events.pop()
        self.rejected('updates')

    def test_junction_behind_closed_edge_holds_without_event(self):
        # The parent treats a closed previous road as clear while the walker is on a junction.
        self.closures['a'] = '300'
        self.events = self.events[:3]
        self.rows = [(299, 'a', 0.7), (299.5, ':junction', 0.6), (300, ':junction', 0.6), (300.5, ':junction', 0.6)]
        report = self.audit()
        self.assertEqual(report['status'], 'PASS', report)

    def test_hold_cannot_hide_a_missing_update_on_an_external_edge(self):
        self.closures['a'] = '300'
        self.events = self.events[:3]
        self.rows = [(299, 'a', 0.7), (299.5, ':junction', 0.6), (300, 'b', 0.6), (300.5, 'b', 0.6)]
        report = self.audit()
        self.assertEqual(report['status'], 'INVALID', report)
        self.assertIs(report['checks']['updates'], False, report)

    def test_observation_above_immediately_preceding_cap(self):
        self.rows[-1] = (300.5, 'b', self.events[-1]['cap_mps'] + 1.1e-6)
        self.rejected('observed_speed')

    def test_observation_at_tolerance(self):
        self.rows[-1] = (300.5, 'b', self.events[-1]['cap_mps'] + 1e-6)
        self.assertEqual(self.audit()['status'], 'PASS')

    def test_closed_before_step(self):
        self.closures['b'] = '300'
        self.rejected('open_edge')
        self.assertEqual(self.audit()['errors']['open_edge'], ['p', 299.5, 'b'])

    def test_depth_at_limit_without_closure(self):
        self.depths['b'] = (0.2, limit_depth_m())
        self.events[-1] = self.cap(300, 'b', limit_depth_m(), 'tick')
        self.rows[-1] = (300.5, 'b', 0.4)
        self.rejected('open_edge')

    def test_first_plan_mismatch(self):
        self.events[1]['enforced_stage_speed_mps'] += 0.01
        self.rejected('plan_cap')

    def test_reroute_and_arrival(self):
        self.events[3]['trigger'] = 'reroute'
        self.events.insert(4, dict(self.events[1], time_sec=299.5, stage='reroute', route=['b'],
                                   enforced_stage_speed_mps=self.events[3]['cap_mps']))
        self.events.append(dict(time_sec=300.5, event='person_terminal', person_id='p'))
        self.rows.pop()
        self.assertEqual(self.audit()['status'], 'PASS')

    def test_type3_exempt_keeps_registered_speed(self):
        self.cfg['population']['walk_depth_speed']['person_types'] = ['type4']
        self.events = [e for e in self.events if e['event'] != 'walk_speed_cap']
        self.events[0]['enforced_stage_speed_mps'] = 1.0
        self.assertEqual(self.audit()['status'], 'PASS')
        self.events[0]['enforced_stage_speed_mps'] = 0.9
        self.rejected('plan_cap')

    def test_fixture_reads_hazard_and_depth_from_fixture(self):
        self.purpose = 'fixture'
        self.run = self.workspace / 'technical' / 'run-a' / 'execution'
        self.run.mkdir(parents=True)
        self.write_run()
        # Different registered depths and closures may not affect the fixture.
        self.hazard_path.write_text('edge_id,mode,closure_sec\nb,pedestrian,0\n', encoding='utf-8')
        base = json.loads((self.inputs / 'manifest.json').read_text(encoding='utf-8'))
        base['artifacts']['hazard.csv'] = parent.file_sha(self.hazard_path)
        write_depths(self.depth_path, a=(0.6, 0.6), b=(0.6, 0.6))
        base['artifacts'][self.depth_path.name] = parent.file_sha(self.depth_path)
        digest = save_json(self.inputs / 'manifest.json', base)
        self.binding = replace(self.binding, input_manifest_sha256=digest)
        report = validate.audit_depth_speed_cap(self.binding, 'run-a', 'fixture')
        self.assertEqual(report['status'], 'PASS', report)
        self.assertNotEqual(report['input_manifest_sha256'], digest)
        fixture_depth = self.run.parent / 'fixture_inputs' / self.depth_path.name
        fixture_depth.write_bytes(self.depth_path.read_bytes())
        rejected = validate.audit_depth_speed_cap(self.binding, 'run-a', 'fixture')
        self.assertEqual(rejected['status'], 'INVALID')
        self.assertFalse(rejected['checks']['bound_evidence'])

    def test_run_manifest_identity(self):
        for key, wrong in {'run_id': 'run-b', 'implementation_sha256': {'executor.py': 'b' * 64},
                           'input_manifest_sha256': '0' * 64, 'purpose': 'core'}.items():
            with self.subTest(key=key):
                self.manifest_overrides = {key: wrong}
                self.rejected('run_identity')

    def test_evidence_sha(self):
        self.write_run()
        (self.run / 'events.jsonl').write_text('', encoding='utf-8')
        report = validate.audit_depth_speed_cap(self.binding, 'run-a', 'smoke')
        self.assertEqual(report['status'], 'INVALID', report)
        self.assertFalse(report['checks']['bound_evidence'])

    def test_integration_preserves_parent_reports_and_propagates_status(self):
        manifest = self.write_run()
        reports = self.workspace / 'validation_reports'
        reports.mkdir()
        old = reports / 'depth_validate_run-a_existing.json'
        old.write_bytes(b'older report')
        parent_file = reports / 'validate_run-a_parent.json'
        parent_report = {key: manifest[key] for key in ('run_id', 'purpose', 'implementation_sha256',
                                                       'input_manifest_sha256')}
        parent_report.update(status='PASS', manifest_sha256=self.manifest_sha,
                             core_adoption_permitted=False, technical_ready=False,
                             validation_report=parent_file.relative_to(parent.ROOT).as_posix())
        calls = []
        original = choice.walk_speed_contract
        audit = validate.audit_depth_speed_cap

        def parent_call(binding, run_id, purpose):
            self.assertTrue(choice.walk_speed_contract(contract_event(0.6), 1.0, TYPES))
            calls.append(('parent', binding, run_id, purpose))
            save_json(parent_file, parent_report)
            return parent_report

        def audit_call(binding, run_id, purpose):
            self.assertIs(choice.walk_speed_contract, original)
            calls.append(('audit', binding, run_id, purpose))
            return audit(binding, run_id, purpose)

        with patch.object(parent, 'validate_run', parent_call), patch.object(validate, 'audit_depth_speed_cap', audit_call):
            first = validate.validate_depth_run(self.binding, 'run-a', 'smoke')
            self.assertEqual(calls, [(name, self.binding, 'run-a', 'smoke') for name in ('parent', 'audit')])
            self.assertEqual(first['status'], 'PASS')
            self.assertEqual(first['depth_speed_cap_audit']['status'], 'PASS')
            first_path = parent.ROOT / first['validation_report']
            first_bytes = first_path.read_bytes()
            self.assertEqual(json.loads(first_bytes), first)
            self.assertEqual(json.loads(parent_file.read_bytes()), parent_report)

            self.events.pop()
            self.write_run()
            parent_report['manifest_sha256'] = self.manifest_sha
            invalid = validate.validate_depth_run(self.binding, 'run-a', 'smoke')
            self.assertEqual(invalid['status'], 'INVALID')
            self.assertEqual(invalid['depth_speed_cap_audit']['status'], 'INVALID')
            self.assertEqual(first_path.read_bytes(), first_bytes)
            self.assertEqual(old.read_bytes(), b'older report')
            self.assertNotEqual(first['validation_report'], invalid['validation_report'])
            for report in (first, invalid):
                self.assertIs(report['core_adoption_permitted'], False)
                self.assertIs(report['technical_ready'], False)

    def test_parent_report_identity_mismatch(self):
        manifest = self.write_run()
        good = dict(manifest, manifest_sha256=self.manifest_sha, status='PASS',
                    core_adoption_permitted=True, technical_ready=False)
        for key in ('run_id', 'purpose', 'implementation_sha256', 'input_manifest_sha256', 'manifest_sha256'):
            with self.subTest(key=key), patch.object(parent, 'validate_run', return_value=dict(good, **{key: 'wrong'})):
                report = validate.validate_depth_run(self.binding, 'run-a', 'smoke')
                self.assertEqual(report['status'], 'INVALID')
                self.assertFalse(report['core_adoption_permitted'])
                self.assertEqual(report['depth_speed_cap_audit']['status'], 'INVALID')
                self.assertEqual(report['depth_speed_cap_audit']['errors']['parent_report_identity'], [key])

    def test_parent_invalid_or_incomplete_propagates(self):
        manifest = self.write_run()
        for status in ('INVALID', 'INCOMPLETE'):
            result = dict(manifest, manifest_sha256=self.manifest_sha, status=status,
                          core_adoption_permitted=False, technical_ready=False)
            with self.subTest(status=status), patch.object(parent, 'validate_run', return_value=result):
                report = validate.validate_depth_run(self.binding, 'run-a', 'smoke')
                self.assertEqual(report['status'], status)
                self.assertEqual(report['depth_speed_cap_audit']['status'], 'PASS')

    def test_rejects_non_depth_binding_and_unavailable_parent(self):
        self.write_run()
        with self.assertRaisesRegex(ValueError, 'depth extension binding'):
            validate.validate_depth_run(replace(self.binding, parameters=dict(self.cfg, arm='base')), 'run-a', 'smoke')
        with patch.object(parent, 'validate_run', None), self.assertRaisesRegex(RuntimeError, 'unavailable'):
            validate.validate_depth_run(self.binding, 'run-a', 'smoke')


if __name__ == '__main__':
    unittest.main()
