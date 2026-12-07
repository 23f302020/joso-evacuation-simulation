import json
from pathlib import Path
import shutil
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_jdrt_ext_ops as t5
import test_jdrt_ext_runtime as t4
from scripts import jdrt_ext_registration as registration


class RegistrationCandidateTest(unittest.TestCase):
    # Same temporary project as the ops tests (parent registration, copied implementation files).
    setUpClass = t5.ExtensionOpsTest.__dict__['setUpClass']
    make_depth = t5.ExtensionOpsTest.__dict__['make_depth']
    setUp = t5.ExtensionOpsTest.setUp

    def build(self, arm='base', **kwargs):
        return registration.build_candidate(arm, root=self.root, parent_binding=self.parent, **kwargs)

    def test_candidate_binds_sha_sets_without_writing_or_authorizing(self):
        before = self.data.snapshot()
        candidate, base = self.build()
        self.assertEqual(self.data.snapshot(), before)
        self.assertEqual(candidate['status'], 'CANDIDATE')
        for flag in ('formal_registration_issued', 'execution_authorized', 'simulation_started'):
            self.assertIs(candidate[flag], False)
        self.assertEqual(candidate['parent_sha256'], dict(sorted(t4.runtime.parent_sha_set(self.root).items())))
        self.assertEqual(set(candidate['ext_implementation']), set(registration.EXT_IMPLEMENTATION))
        self.assertIn(registration.corrected.IMPLEMENTATION[0], candidate['implementation_sha256'])
        self.assertIn(t5.ext.OPS_IMPLEMENTATION, candidate['implementation_sha256'])
        self.assertEqual(candidate['config_sha256'], base.parameter_sha256)
        self.assertEqual(candidate['capacity']['cells'], len(base.parameters['cells']))
        self.assertIsNone(candidate['capacity']['per_cell_bytes_measured'])
        self.assertTrue(candidate['open_judgments'] and all(j['status'] == 'OPEN' for j in candidate['open_judgments']))
        again = self.build()[0]
        self.assertEqual(candidate['candidate_sha256'], again['candidate_sha256'])
        self.assertIn('free_bytes_at_workspace', candidate['observed_unhashed'])

    def test_depth_candidate_includes_the_depth_files(self):
        candidate, _ = self.build('depth')
        for name in t5.ext._DEPTH_IMPLEMENTATION:
            self.assertIn(name, candidate['implementation_sha256'])

    def test_unexpected_parent_change_and_unknown_arm_are_refused(self):
        expected = dict(t4.runtime.parent_sha_set(self.root))
        key = next(iter(expected))
        with self.assertRaisesRegex(ValueError, 'Parent SHA set differs'):
            self.build(expected_parent=dict(expected, **{key: '0' * 64}))
        self.assertTrue(self.build(expected_parent=expected)[0]['parent_compared_to_expected'])
        with self.assertRaisesRegex(ValueError, 'Unsupported'):
            self.build('nonsense')

    def test_write_needs_explicit_request_stays_in_child_records_and_never_overwrites(self):
        base = self.data.load('base')
        records = base.records
        self.addCleanup(shutil.rmtree, records, True)
        parent_before = (t4.runtime.parent_sha_set(self.root),
                         {p: t4.sha(p) for r in (self.parent.workspace, self.parent.records)
                          for p in r.rglob('*') if p.is_file()})
        with self.assertRaisesRegex(ValueError, 'explicit'):
            registration.write_candidate('base', root=self.root, parent_binding=self.parent)
        self.assertFalse((records / registration.CANDIDATE_NAME).exists())
        written = registration.write_candidate('base', explicit=True, root=self.root, parent_binding=self.parent)
        target = records / registration.CANDIDATE_NAME
        self.assertEqual(json.loads(target.read_text(encoding='utf-8')), written)
        self.assertEqual(sorted(p.name for p in records.iterdir()), [registration.CANDIDATE_NAME])
        for name in registration.FORBIDDEN_NAMES:
            self.assertFalse((records / name).exists())
        before = target.read_bytes()
        with self.assertRaisesRegex(ValueError, 'already exists'):
            registration.write_candidate('base', explicit=True, root=self.root, parent_binding=self.parent)
        self.assertEqual(target.read_bytes(), before)
        parent_after = (t4.runtime.parent_sha_set(self.root),
                        {p: t4.sha(p) for r in (self.parent.workspace, self.parent.records)
                         for p in r.rglob('*') if p.is_file()})
        self.assertEqual(parent_after, parent_before)


if __name__ == '__main__':
    unittest.main()
