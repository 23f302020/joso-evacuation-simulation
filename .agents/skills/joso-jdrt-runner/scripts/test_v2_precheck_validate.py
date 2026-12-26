"""V2 amendment 2: the read-only validator precheck on a run-folder copy (artificial files, no SUMO)."""
import json
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import patch

import v2_precheck_validate as precheck


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')


def report(**changes):
    value = {'status': 'PASS', 'run_id': 'v2s1216c013', 'purpose': 'core', 'manifest_sha256': 'a' * 64,
             'core_adoption_permitted': True, 'core_adoption_blockers': [],
             'checks': {'current_implementation': True, 'ready_and_registration_current': True,
                        'actor_stream': True, 'native_and_subscription_gates': True},
             'native_log': {'classified': [{'raw': 'w1'}], 'unclassified': []},
             'vehicle_counts': {'drt': 21}, 'maximum_onboard': 4}
    value.update(changes)
    return value


class CompareTests(unittest.TestCase):
    def new_report(self, **changes):
        checks = dict(report()['checks'], current_implementation=False, ready_and_registration_current=False,
                      walk_constructor_warning_multiset=True)
        return report(status='INVALID', core_adoption_permitted=False, core_adoption_blockers=['x'],
                      checks=checks, **changes)

    def test_only_identity_fields_and_true_added_checks_may_differ(self):
        result = precheck.compare(report(), self.new_report())
        self.assertEqual((result['equal'], result['problems']), (True, []))
        self.assertEqual(result['added_checks'], ['walk_constructor_warning_multiset'])

    def test_count_list_or_check_changes_are_reported(self):
        cases = {'maximum_onboard': (self.new_report(maximum_onboard=5), 'changed: maximum_onboard'),
                 'native': (self.new_report(native_log={'classified': [{'raw': 'w2'}], 'unclassified': []}),
                            'changed: native_log.classified[0].raw'),
                 'manifest': (self.new_report(manifest_sha256='b' * 64), 'changed: manifest_sha256')}
        for name, (new, problem) in cases.items():
            with self.subTest(name):
                result = precheck.compare(report(), new)
                self.assertFalse(result['equal'])
                self.assertIn(problem, result['problems'])
        new = self.new_report()
        new['checks']['actor_stream'] = False
        self.assertIn('check actor_stream: True -> False', precheck.compare(report(), new)['problems'])
        new = self.new_report()
        new['checks']['walk_constructor_warning_multiset'] = False
        self.assertIn('added check not true: walk_constructor_warning_multiset',
                      precheck.compare(report(), new)['problems'])
        new = self.new_report()
        del new['checks']['actor_stream']
        self.assertIn('removed check: actor_stream', precheck.compare(report(), new)['problems'])
        new = self.new_report(extra=1)
        self.assertIn('added: extra', precheck.compare(report(), new)['problems'])

    def test_amendment3_fields_are_allowed_only_when_empty(self):
        old = report(actor_stream={'status': 'PASS'})
        actor = {'status': 'PASS', 'spillback_blocked_terminal_pedestrians': [],
                 'spillback_blocked_terminal_pedestrian_count': 0}
        self.assertEqual(precheck.compare(old, self.new_report(actor_stream=actor, revalidation={'x': 1}))['problems'], [])
        actor = dict(actor, spillback_blocked_terminal_pedestrian_count=1)
        self.assertEqual(precheck.compare(old, self.new_report(actor_stream=actor))['problems'],
                         ['not empty: actor_stream.spillback_blocked_terminal_pedestrian_count'])
        # Amendment 4: a field the old report already has is compared, not dropped.
        self.assertEqual(precheck.compare(report(actor_stream=actor, revalidation={'x': 1}),
                                          self.new_report(actor_stream=actor))['problems'], [])
        later = dict(actor, succession_blocked_terminal_pedestrian_count=1)
        self.assertEqual(precheck.compare(report(actor_stream=actor), self.new_report(actor_stream=later))['problems'],
                         ['not empty: actor_stream.succession_blocked_terminal_pedestrian_count'])

    def test_superseded_comparison_form_change_is_reported(self):
        old = report(superseded_comparison={'run_id': 'v001', 'ok': True})
        new = self.new_report(superseded_comparison=[{'run_id': 'v001', 'ok': True}])
        self.assertIn('changed: superseded_comparison', precheck.compare(old, new)['problems'])

    def test_main_compare_exit_code(self):
        with tempfile.TemporaryDirectory() as temp:
            old, new = Path(temp) / 'old.json', Path(temp) / 'new.json'
            write(old, report())
            write(new, self.new_report())
            with patch('builtins.print'):
                self.assertEqual(precheck.main(['compare', '--old', str(old), '--new', str(new)]), 0)
                write(new, self.new_report(maximum_onboard=9))
                self.assertEqual(precheck.main(['compare', '--old', str(old), '--new', str(new)]), 1)
                write(new, self.new_report(run_id='other'))
                with self.assertRaisesRegex(RuntimeError, 'different runs'):
                    precheck.main(['compare', '--old', str(old), '--new', str(new)])


class CheckTests(unittest.TestCase):
    """check() through a fake gateway: the copy replaces the run folder only during validation."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.workspace = self.root / 'ws'
        self.copy = self.root / 'copies' / 'v2s1216c024'
        write(self.copy / 'manifest.json', {'run_id': 'v2s1216c024', 'purpose': 'core'})
        (self.workspace / 'runs').mkdir(parents=True)
        self.calls = []
        self.validate = types.SimpleNamespace(run_folder=self.production_run_folder)
        test = self

        class Controller:
            def __init__(self, series, cfg):
                self.series = series

            def run_validator(self, run_id, folder, manifest):
                test.calls.append(test.validate.run_folder('core', run_id))
                checks = {'current_implementation': False, 'native_and_subscription_gates': True,
                          'walk_constructor_warning_multiset': True}
                return {'status': 'INVALID', 'run_id': run_id, 'checks': checks,
                        'native_log': {'classified': [{'raw': 'a'}, {'raw': 'b'}, {'raw': 'c'}, {
                            'raw': 'd', 'classification': 'emergency_stop_caused_by_closure', 'closed_edge': 'e',
                            'overshoot_m': 1.3, 'after_stop': 'background_reroute'}], 'unclassified': []}}

        self.core = types.SimpleNamespace(
            load_core_config=lambda root: {'record_files': ['rec/a.md', 'rec/a.jsonl']},
            series_view=lambda root, name, core_config=None: name, CoreController=Controller)
        gateway = patch.object(precheck, 'gateway', lambda: (self.core, self.validate, self.workspace,
                                                             self.root / 'reh'))
        gateway.start()
        self.addCleanup(gateway.stop)

    def production_run_folder(self, purpose, run_id, run_root=None):
        return self.workspace / 'runs' / run_id

    def test_check_validates_the_copy_and_writes_only_the_output(self):
        output = self.root / 'out' / 'c024_new.json'
        before = set(p.relative_to(self.root) for p in self.root.rglob('*'))
        result = precheck.check(self.copy, output, root=self.root)
        self.assertEqual(self.calls, [self.copy])
        self.assertEqual(self.validate.run_folder, self.production_run_folder)  # restored
        self.assertTrue(result['amendment2_gates_ok'])
        self.assertEqual((result['failed_checks'], result['failed_checks_besides_identity']),
                         (['current_implementation'], []))
        self.assertEqual(result['native_classified'], 4)
        self.assertEqual(result['closure_stops'], [{'raw': 'd', 'closed_edge': 'e', 'overshoot_m': 1.3,
                                                    'after_stop': 'background_reroute'}])
        after = set(p.relative_to(self.root) for p in self.root.rglob('*'))
        self.assertEqual(after - before, {Path('out'), Path('out/c024_new.json')})
        self.assertEqual(json.loads(output.read_text(encoding='utf-8'))['run_id'], 'v2s1216c024')

    def test_gates_not_ok_when_a_new_check_fails(self):
        self.core.CoreController.run_validator = lambda self_, run_id, folder, manifest: {
            'status': 'INVALID', 'run_id': run_id, 'checks': {'native_and_subscription_gates': False,
                                                              'walk_constructor_warning_multiset': True},
            'native_log': {'classified': [], 'unclassified': ['Warning: x']}}
        result = precheck.check(self.copy, self.root / 'o.json', root=self.root)
        self.assertFalse(result['amendment2_gates_ok'])
        self.assertEqual(result['native_unclassified'], ['Warning: x'])

    def test_refuses_unsafe_paths(self):
        inside_workspace = self.workspace / 'runs' / 'v2s1216c024'
        write(inside_workspace / 'manifest.json', {'run_id': 'v2s1216c024', 'purpose': 'core'})
        cases = {'copy in workspace': (inside_workspace, self.root / 'o1.json'),
                 'output in workspace': (self.copy, self.workspace / 'validation' / 'x.json'),
                 'output in record folder': (self.copy, self.root / 'rec' / 'x.json'),
                 'output in copy': (self.copy, self.copy / 'x.json')}
        for name, (copy, output) in cases.items():
            with self.subTest(name), self.assertRaises(RuntimeError):
                precheck.check(copy, output, root=self.root)
        existing = self.root / 'exists.json'
        existing.write_text('{}', encoding='utf-8')
        with self.assertRaisesRegex(RuntimeError, 'already exists'):
            precheck.check(self.copy, existing, root=self.root)
        self.assertEqual(self.calls, [])

    def test_refuses_a_copy_of_another_run_or_purpose(self):
        write(self.copy / 'manifest.json', {'run_id': 'other', 'purpose': 'core'})
        with self.assertRaisesRegex(RuntimeError, 'Not a core run copy'):
            precheck.check(self.copy, self.root / 'o.json', root=self.root)
        write(self.copy / 'manifest.json', {'run_id': 'v2s1216c024', 'purpose': 'smoke'})
        with self.assertRaisesRegex(RuntimeError, 'Not a core run copy'):
            precheck.check(self.copy, self.root / 'o.json', root=self.root)

    def test_patched_lookup_answers_only_the_copied_run(self):
        with precheck.copy_as_run_folder(self.validate, self.copy, 'v2s1216c024'):
            with self.assertRaisesRegex(RuntimeError, 'Unexpected'):
                self.validate.run_folder('core', 'v2s1216c023')
            with self.assertRaisesRegex(RuntimeError, 'Unexpected'):
                self.validate.run_folder('rehearsal', 'v2s1216c024', self.root)
        self.assertEqual(self.validate.run_folder, self.production_run_folder)


class RealGatewayTests(unittest.TestCase):
    def test_real_validator_module_exposes_the_patched_lookup(self):
        """The precheck relies on validate_run reading `run_folder` from its module globals."""
        core, validate, workspace, rehearsal = precheck.gateway()
        self.assertIn('run_folder', vars(validate))
        self.assertIn('run_folder(purpose, run_id, run_root)', Path(validate.__file__).read_text(encoding='utf-8'))
        self.assertTrue(hasattr(core.CoreController, 'run_validator'))
        self.assertTrue(workspace.is_absolute() and rehearsal.is_absolute())


if __name__ == '__main__':
    unittest.main()
