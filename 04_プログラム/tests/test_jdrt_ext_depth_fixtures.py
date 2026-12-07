import csv
import gzip
from io import StringIO
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from scripts import jdrt_ext_depth_fixtures as fixtures
from scripts.jdrt_ext_depth_control import WalkSpeedCapError, walking_cap
from scripts.jdrt_ext_depth_series import _temporary_directory
from scripts.jdrt_ext_depth_speed import DepthSeries, _GRID_SEC, _HEADER, limit_depth_m, speed_factor
from scripts.jdrt_realtime_choice import sha, write_csv


class DepthFixturesTest(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(_temporary_directory(tempfile.gettempdir()))
        self.binding = SimpleNamespace(parameters={}, workspace=self.root)
        self.parents = {}
        self.enterContext(patch.object(fixtures.technical, 'output_directory', side_effect=self.output_directory))
        self.enterContext(patch.object(fixtures.technical, 'relative', side_effect=lambda p: p.relative_to(self.root).as_posix()))
        self.enterContext(patch.object(fixtures.technical.validation, 'squeeze_contract_present', return_value=True))
        self.enterContext(patch.object(fixtures.parent, 'prepare', side_effect=self.prepare_parent))
        self.enterContext(patch.object(fixtures.parent.subprocess, 'run', side_effect=AssertionError('Native process')))
        self.enterContext(patch.object(fixtures.parent, 'load_choice_traci', side_effect=AssertionError('TraCI')))

    def output_directory(self, binding, run_id, purpose):
        self.assertEqual(purpose, 'fixture')
        return binding.workspace / 'technical' / run_id / 'execution'

    def prepare_parent(self, case, run_id, binding):
        path = self.output_directory(binding, run_id, 'fixture').parent / 'fixture_inputs'
        fixtures.parent.write_geometry(case, path)
        edges = [edge.attrib['id'] for edge in ET.parse(path / 'edges.xml').getroot()]
        # Real corrected prepare creates these keys by inspecting allowed lanes in bounded.net.xml.
        graphs = {mode: {'nodes': {edge: {} for edge in edges}} for mode in ('passenger', 'pedestrian')}
        (path / 'graphs.json').write_text(json.dumps(graphs), encoding='utf-8')
        config = dict(cells=[{'cell_id': 'fixture_' + case}], simulation={'duration_sec': 5000}, seeds=[1])
        (path / 'fixture_parameters.json').write_text(json.dumps(config), encoding='utf-8')
        for name in ('people.csv', 'common_realization_seed1.csv'):
            write_csv(path / name, [{'person_id': 'p', 'person_type': 'type3'}])
        write_csv(path / 'hazard.csv', [dict(edge_id=edge, mode=mode, closure_sec='') for mode in graphs for edge in edges])
        manifest = dict(fixture_case=case, artifacts={p.name: sha(p) for p in path.iterdir()})
        (path / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
        self.parents[path] = {p.name: p.read_bytes() for p in path.iterdir()}
        return path

    def test_all_32_zero_depth_cases_match_geometry_and_preserve_parent_bytes(self):
        first = fixtures.ext_plan(self.binding, 'first')
        second = fixtures.ext_plan(self.binding, 'second')
        self.assertEqual(len(first), 32 + len(fixtures.EXT_CASES))
        self.assertEqual([p['case'] for p in first[:32]], list(fixtures.parent.CASES))
        self.assertEqual([p['geometry'] for p in first], [p['geometry'] for p in second])
        for item in first[:32]:
            case = item['case']
            with self.subTest(case=case):
                directory = fixtures.prepare_ext(case, item['child_run_id'], self.binding)
                original = self.parents[directory]
                self.assertEqual({name: (directory / name).read_bytes() for name in original}, original)
                path = directory / 'edge_depth_series.csv'
                rows = list(csv.reader(StringIO(path.read_text(encoding='utf-8'))))
                self.assertEqual(rows[0], _HEADER)
                graphs = json.loads(original['graphs.json'])
                self.assertCountEqual([tuple(r[:2]) for r in rows[1:]],
                                      [(edge, mode) for mode, graph in graphs.items() for edge in graph['nodes']])
                self.assertTrue(all(row[2:] == ['0'] * len(_GRID_SEC) for row in rows[1:]))
                self.assertEqual(sha(path), item['geometry'][path.name])
                self.assertEqual(fixtures.fixture_depth_path(directory, json.loads(original['manifest.json'])), path)
        self.assertEqual(speed_factor(0), 1)

    def test_dedicated_depths_r4_inputs_and_sha(self):
        plan = fixtures.ext_plan(self.binding, 'depth')
        batch = fixtures.batch_plan(self.binding, 'depth')
        self.assertNotEqual(len(plan), len(batch))
        for item in plan[32:]:
            case = item['case']
            with self.subTest(case=case):
                offline = self.root / 'offline' / case
                fixtures.write_offline_fixture(case, offline)
                self.assertEqual({p.name: sha(p) for p in offline.iterdir()}, item['geometry'])
                directory = fixtures.prepare_ext(case, item['child_run_id'], self.binding)
                manifest = fixtures.technical.read(directory / 'manifest.json')
                self.assertEqual(manifest['fixture_case'], case)
                self.assertEqual(fixtures.technical.read(directory / 'fixture_parameters.json')['cells'][0]['cell_id'],
                                 'fixture_' + case)
                path = fixtures.fixture_depth_path(directory, manifest)
                self.assertEqual(sha(path), item['geometry'][path.name])
                self.assertEqual(sha(directory / 'hazard.csv'), item['geometry']['hazard.csv'])
                depths = DepthSeries(path)
                with path.open(encoding='utf-8', newline='') as stream:
                    for row in csv.reader(stream):
                        if row[1] == 'pedestrian':
                            for value in map(float, row[2:]):
                                if case == 'depth_limit_error' and row[0] == 'long':
                                    self.assertGreaterEqual(value, limit_depth_m())
                                else:
                                    self.assertTrue(0.2 <= value < limit_depth_m())
                self.assertFalse(any(row.startswith(':') for row in path.read_text().splitlines()))
                if case == 'depth_edge_and_internal':
                    self.assertEqual((depths.depth('e0', 0), depths.depth('e1', 0)), (0.2, 0.4))
                elif case == 'depth_time_grid':
                    self.assertEqual((depths.depth('long', 299.5), depths.depth('long', 300)), (0.2, 0.4))
                else:
                    with (directory / 'hazard.csv').open(encoding='utf-8', newline='') as stream:
                        closed = {row['edge_id'] for row in csv.DictReader(stream)
                                  if row['mode'] == 'pedestrian' and row['closure_sec'] == '0'}
                    reason = 'depth limit' if case == 'depth_limit_error' else 'Unavailable'
                    with self.assertRaisesRegex(WalkSpeedCapError, reason):
                        walking_cap(depths, 'long', 0, 0.58, closed)
        for path, before in self.parents.items():
            self.assertEqual({p.name: p.read_bytes() for p in path.iterdir()}, before)

    def test_zero_depth_sha_rejects_changed_csv_or_graph(self):
        directory = fixtures.prepare_ext('walk_reroute', 'zero', self.binding)
        manifest = fixtures.technical.read(directory / 'manifest.json')
        path = fixtures.fixture_depth_path(directory, manifest)
        path.write_bytes(path.read_bytes() + b'\n')
        with self.assertRaisesRegex(ValueError, 'CSV SHA'):
            fixtures.fixture_depth_path(directory, manifest)
        (directory / 'graphs.json').write_text('{}', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'Unbound'):
            fixtures.fixture_depth_path(directory, manifest)

    def test_dedicated_evaluator_requires_edge_grid_and_internal_evidence(self):
        def event(edge, time, depth, trigger):
            return dict(event='walk_speed_cap', edge_id=edge, time_sec=time, trigger=trigger,
                        depth_m=depth, registered_mps=0.58, cap_mps=0.58 * speed_factor(depth))

        def save_events(*events):
            (self.root / 'events.jsonl').write_text(
                ''.join(json.dumps(row) + '\n' for row in events), encoding='utf-8')

        case = 'depth_edge_and_internal'
        save_events(event('e0', 0, 0.2, 'initial'), event('e1', 220, 0.4, 'tick'))
        observations = self.root / 'actor_observations.csv.gz'
        with gzip.open(observations, 'wt', encoding='utf-8') as stream:
            stream.write('kind,road_id\nwalk,e0\nwalk,e1\n')
        self.assertEqual(fixtures.evaluate(case, self.root, {})['status'], 'FAIL')
        with gzip.open(observations, 'wt', encoding='utf-8') as stream:
            stream.write('kind,road_id\nwalk,e0\nwalk,:B_w0\nwalk,e1\n')
        self.assertEqual(fixtures.evaluate(case, self.root, {})['status'], 'PASS')

        case = 'depth_time_grid'
        save_events(event('long', 0, 0.2, 'initial'), event('long', 299.5, 0.4, 'tick'))
        self.assertEqual(fixtures.evaluate(case, self.root, {})['status'], 'FAIL')
        save_events(event('long', 0, 0.2, 'initial'), event('long', 300, 0.4, 'tick'))
        self.assertEqual(fixtures.evaluate(case, self.root, {})['status'], 'PASS')


class EvidenceBatchTest(unittest.TestCase):
    # Reuse the fixture harness without re-running its tests.
    setUp = DepthFixturesTest.setUp
    output_directory = DepthFixturesTest.output_directory
    prepare_parent = DepthFixturesTest.prepare_parent

    def run_batch(self, failures):
        from contextlib import nullcontext
        binding = SimpleNamespace(parameters={'protocol': 'p', 'registration_id': 'r'}, workspace=self.root,
                                  implementation={'x': 'y'})
        calls = []

        def fake_run(cell, child, purpose, fixture_directory=None, binding=None):
            calls.append(cell)
            case = cell.removeprefix('fixture_')
            if case in fixtures.FAILURE_CASES:
                raise WalkSpeedCapError(failures[case])
            return {}

        validate = lambda b, child, purpose: dict(status='PASS', core_adoption_permitted=False,
                                                  validation_report=f'validation_reports/{child}.json')
        t = fixtures.technical
        helper = SimpleNamespace(single_writer=lambda ws: nullcontext())
        for name in ('require_execution_authorization', 'require_idle'):
            self.enterContext(patch.object(t, name, return_value=None))
        self.enterContext(patch.object(t, 'record_helper', return_value=helper))
        self.enterContext(patch.object(t, 'run', side_effect=fake_run, create=True))
        self.enterContext(patch.object(t.validation, 'validate_run', side_effect=validate))
        self.enterContext(patch.object(fixtures, 'evaluate', side_effect=lambda case, d, r: dict(case=case, status='PASS', checks={})))
        return binding, calls

    def test_expected_r4_failures_are_recorded_and_everything_else_is_bound(self):
        binding, calls = self.run_batch({'depth_limit_error': 'Pedestrian edge reaches the depth limit at 0 s',
                                         'depth_closed_error': 'Unavailable pedestrian edge at 0 s'})
        summary = fixtures.execute_ext_batch(binding, 'e')
        self.assertEqual(summary['status'], 'COMPLETED')
        self.assertEqual([c['case'] for c in summary['cases']], list(fixtures.EXT_CASES))
        self.assertEqual(len(summary['validations']), 2)
        self.assertEqual(summary['kind'], 'ext_depth_evidence')
        self.assertEqual(len(calls), 4)
        self.assertEqual(fixtures.technical.read(self.root / 'technical' / 'e' / 'manifest.json')['status'],
                         'COMPLETED')
        with self.assertRaisesRegex(ValueError, 'Reused'):
            fixtures.execute_ext_batch(binding, 'e')

    def test_wrong_r4_error_fails_the_batch(self):
        binding, _ = self.run_batch({'depth_limit_error': 'something else',
                                     'depth_closed_error': 'Unavailable pedestrian edge at 0 s'})
        with self.assertRaisesRegex(ValueError, 'Unexpected R4 failure'):
            fixtures.execute_ext_batch(binding, 'e')
        self.assertEqual(fixtures.technical.read(self.root / 'technical' / 'e' / 'manifest.json')['status'],
                         'FAILED')

    def test_unexpected_success_and_other_errors_fail_the_batch(self):
        binding, _ = self.run_batch({})
        with patch.object(fixtures.technical, 'run', return_value={}):
            with self.assertRaisesRegex(ValueError, 'did not occur'):
                fixtures.execute_ext_batch(binding, 'e1')
        binding, _ = self.run_batch({})
        with patch.object(fixtures.technical, 'run', side_effect=ValueError('Unavailable pedestrian edge')):
            with self.assertRaises(ValueError) as stopped:   # not a WalkSpeedCapError: never accepted as R4
                fixtures.execute_ext_batch(binding, 'e2')
        self.assertNotIn('Expected R4', str(stopped.exception))
        self.assertEqual(fixtures.technical.read(self.root / 'technical' / 'e2' / 'manifest.json')['status'],
                         'FAILED')

    def test_failed_validation_fails_the_batch(self):
        binding, _ = self.run_batch({'depth_limit_error': 'Pedestrian edge reaches the depth limit',
                                     'depth_closed_error': 'Unavailable pedestrian edge'})
        with patch.object(fixtures.technical.validation, 'validate_run',
                          return_value=dict(status='INVALID', core_adoption_permitted=False)):
            with self.assertRaisesRegex(ValueError, 'validation failed'):
                fixtures.execute_ext_batch(binding, 'e3')

