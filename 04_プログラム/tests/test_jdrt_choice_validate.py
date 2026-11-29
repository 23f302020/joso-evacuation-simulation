"""Independent sparse verifier contracts, without research outcome constants."""
import math
import random
import unittest
import json
import tempfile
import csv
import gzip
import hashlib
from pathlib import Path
from copy import deepcopy
from unittest.mock import patch

import networkx as nx

from scripts.jdrt_realtime_choice_validate import IndependentCarTimes, independent_number, audit_run_tables
from scripts import jdrt_realtime_choice_validate as validator


def v7_contract():
    return dict(pedestrian_squeeze='disabled_jamtime_and_crossing_nonpositive_jammed_warning_unclassified',
                pedestrian_striping_jamtime_sec=-1, pedestrian_striping_jamtime_crossing_sec=-1)


def jam_options():
    return ['--pedestrian.striping.jamtime', '-1', '--pedestrian.striping.jamtime.crossing', '-1']


class SparseVerifierContracts(unittest.TestCase):
    def test_braking_settings_require_motion_identity_and_bound_config(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / '018_config.h'
            config.write_text('#define NUMERICAL_EPS 0.001\n', encoding='utf-8')
            pair = root / 'native_pair.json'
            pair.write_text(json.dumps({'schema': 'isolated_native_pair_v1',
                'source_commit': 'fa7df22d7f1c4ae245192ecc32410a49f1ffb2a3',
                'builds': {'patched': {'metadata': {'src/config.h': {
                    'sha256': hashlib.sha256(config.read_bytes()).hexdigest()}}}}}), encoding='utf-8')
            names = ['--net-file', '--route-files', '--step-length', '--seed', '--begin', '--end',
                     '--time-to-teleport', '--collision.action', '--step-method.ballistic',
                     '--emergencydecel.warning-threshold', '--no-step-log', '--duration-log.disable',
                     '--error-log', '--log', '--tripinfo-output', '--tripinfo-output.write-unfinished', '--remote-port']
            values = ['net.xml', 'types.xml', '.25', '1', '0', '11', '-1', 'teleport', 'false',
                      '1', 'true', 'true', 'errors.log', 'sumo.log', 'trip.xml', 'true', '12345']
            manifest = {'step_sec': .25, 'owned_native_process': {'pid': 123, 'popen_args':
                        ['sumo', *[part for pair in zip(names, values) for part in pair]]},
                        'native_diagnostic_observation_contract': {'raw_vehicle_emergency_deceleration_required': True,
                            'motion_integrator': 'semi_implicit_euler_explicit_same_as_prior_native_default',
                            'emergency_warning_threshold': 1.},
                        'runtime_sha256': {'sumo_binary_path': 'sumo', 'toolchain_manifest_path': str(root / 'toolchain.json'),
                            'toolchain_files_sha256': {'018_config.h': hashlib.sha256(config.read_bytes()).hexdigest(),
                                                      'native_pair.json': hashlib.sha256(pair.read_bytes()).hexdigest()},
                            'toolchain_provenance': {'source_commit': 'fa7df22d7f1c4ae245192ecc32410a49f1ffb2a3',
                                                    'native_pair': 'native_pair.json', 'role': 'patched'}}}
            with patch.object(validator, 'native_walking_version_supported', return_value=True):
                self.assertIsNotNone(validator.native_braking_settings(manifest))
                v7 = deepcopy(manifest)
                v7['native_diagnostic_observation_contract'].update(v7_contract())
                v7['owned_native_process']['popen_args'].extend(jam_options())
                self.assertIsNotNone(validator.native_braking_settings(v7))
                v7['owned_native_process']['popen_args'][-1] = '10'
                self.assertIsNone(validator.native_braking_settings(v7))
                changed = deepcopy(manifest)
                changed['native_diagnostic_observation_contract']['motion_integrator'] = 'ballistic'
                self.assertIsNone(validator.native_braking_settings(changed))
                changed = deepcopy(manifest)
                changed['owned_native_process']['pid'] = 0
                self.assertIsNone(validator.native_braking_settings(changed))
                changed = deepcopy(manifest)
                changed['runtime_sha256']['toolchain_provenance']['role'] = 'control'
                self.assertIsNone(validator.native_braking_settings(changed))
                changed = deepcopy(manifest)
                changed['runtime_sha256']['toolchain_files_sha256']['native_pair.json'] = 'unbound'
                self.assertIsNone(validator.native_braking_settings(changed))
                config.write_text('#define NUMERICAL_EPS 0.002\n', encoding='utf-8')
                self.assertIsNone(validator.native_braking_settings(manifest))

    def test_braking_receipt_requires_direct_native_emergency_frames(self):
        line = ("Warning: Vehicle 'synthetic' performs emergency braking on lane 'a_1' "
                "with decel=7.00, wished=3.00, severity=1.00, time=4.00.")
        frames = [dict(time_sec=3.75, speed_mps=4.5, distance_m=98.75),
                  dict(time_sec=4., speed_mps=5., distance_m=100.),
                  dict(time_sec=4.25, speed_mps=3.25, distance_m=100.8125)]
        for row in frames:
            row.update(actor_id='synthetic', lane_id='a_1', kind='car',
                       phase='after_step_before_control', decel_mps2=3.,
                       emergency_decel_mps2=7., observation_kind='onroad')
        settings = {'numerical_eps': .001, 'warning_threshold': 1.}
        self.assertIsNotNone(validator.native_braking_receipt(line, frames, .25, settings))
        for field, value in [('emergency_decel_mps2', ''), ('emergency_decel_mps2', 6.),
                             ('emergency_decel_mps2', math.inf), ('lane_id', 'b_1'),
                             ('observation_kind', 'reentry_pending'), ('kind', 'walk')]:
            altered = deepcopy(frames)
            altered[1][field] = value
            with self.subTest(field=field, value=value):
                self.assertIsNone(validator.native_braking_receipt(line, altered, .25, settings))
        self.assertIsNone(validator.native_braking_receipt(line, frames, .25, None))

    def test_partial_edges_backward_cycle_closed_and_unreachable(self):
        graph = {'nodes': {'a': {'length': 100, 'free_sec': 10},
                           'b': {'length': 200, 'free_sec': 20},
                           'c': {'length': 10, 'free_sec': 1}},
                 'edges': [('a', 'b', {}), ('b', 'a', {})]}
        audit = IndependentCarTimes(graph, set(), {}, ['a'], ['a', 'b', 'c'])
        self.assertEqual(audit.optimal('a', 'b', 80, 30, 'pickup'), 5)
        self.assertAlmostEqual(audit.optimal('a', 'a', 80, 20, 'pickup'), 24)
        self.assertAlmostEqual(audit.optimal('a', 'a', 20, 80, 'delivery'), 6)
        self.assertGreater(audit.optimal('a', 'a', 20, 21, 'pickup', 5), 20)
        self.assertTrue(math.isinf(audit.optimal('a', 'c', 20, 5, 'delivery')))
        closed = IndependentCarTimes(graph, {'b'}, {}, ['a'], ['a', 'b'])
        self.assertTrue(math.isinf(closed.optimal('a', 'a', 80, 20, 'pickup')))
        self.assertTrue(math.isinf(closed.optimal('a', 'b', 20, 30, 'delivery')))

    def test_compiled_paths_match_exhaustive_forward_oracle(self):
        randomizer = random.Random(6819)
        for iteration in range(6):
            names = [str(i) for i in range(12)]
            nodes = {name: {'length': randomizer.uniform(10, 500), 'free_sec': randomizer.uniform(1, 40)} for name in names}
            arcs = [(a, b, {}) for a in names for b in names if a != b and randomizer.random() < .25]
            closed = set(randomizer.sample(names, 2))
            observed = {name: (randomizer.uniform(.01, 25), 1) for name in names[::2]}
            audit = IndependentCarTimes({'nodes': nodes, 'edges': arcs}, closed, observed, names, names)
            graph = nx.DiGraph()
            graph.add_nodes_from(set(names) - closed)
            graph.add_edges_from((a, b) for a, b, _ in arcs if a not in closed and b not in closed)
            for mode in ('pickup', 'delivery'):
                weights = {name: nodes[name]['length'] / max(observed[name][0], .1)
                           if mode == 'pickup' and name in observed else nodes[name]['free_sec'] for name in names}
                for start in graph:
                    distance = nx.single_source_dijkstra_path_length(graph, start, weight=lambda a, b, d: weights[b])
                    for target in graph:
                        begin, end = nodes[start]['length'] * .8, nodes[target]['length'] * .2
                        if start == target:
                            # Enumerate every first arc, then a separate forward return search.
                            options = []
                            for neighbor in graph[start]:
                                back = nx.single_source_dijkstra_path_length(graph, neighbor, weight=lambda a, b, d: weights[b])
                                options.append(weights[neighbor] + back.get(start, math.inf))
                            base = min(options, default=math.inf)
                        else:
                            base = distance.get(target, math.inf)
                        expected = base + weights[start] * .2 - weights[target] * .8
                        actual = audit.optimal(start, target, begin, end, mode)
                        if math.isfinite(expected):
                            self.assertAlmostEqual(actual, expected, places=9)
                        else:
                            self.assertTrue(math.isinf(actual))

    def test_numeric_missingness_and_nonfinite_rejected(self):
        for kind, value in [('finite', ''), ('finite', 'nan'), ('finite', 'inf'),
                            ('infinite', '0'), ('not_applicable', 'nan'), ('unknown', '')]:
            with self.assertRaises(ValueError):
                independent_number({'x_kind': kind, 'x_sec': value}, 'x')
        self.assertIsNone(independent_number({'x_kind': 'not_applicable', 'x_sec': ''}, 'x'))
        self.assertEqual(independent_number({'x_kind': 'infinite', 'x_sec': ''}, 'x'), math.inf)

    def test_historical_core_and_path_traversal_rejected(self):
        with self.assertRaisesRegex(ValueError, 'Historical'):
            audit_run_tables('not_started', purpose='core', require_current=False)
        for identifier in ('../outside', '.', '..', ''):
            with self.assertRaises(ValueError):
                audit_run_tables(identifier, purpose='fixture')


class TechnicalValidationBoundary(unittest.TestCase):
    def proof(self):
        return {'status': 'INCOMPLETE', 'historical_diagnostic': False, 'checks': {'owned_proof': True},
                'components': {name: {'status': 'PASS'} for name in ('person_tables', 'candidate_tables',
                    'road_snapshots', 'actor_stream', 'movement_events', 'native_logs', 'native_fixture_boundaries')},
                'pending': ['unimplemented_core_adoption']}

    def invoke(self, proof, purpose):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            param = root / 'parameters.json'
            param.write_text(json.dumps({'workspace': 'owned'}), encoding='utf-8')
            with patch.object(validator, 'ROOT', root), patch.object(validator, 'PARAM', param), patch.object(
                    validator, 'audit_run_tables', return_value=deepcopy(proof)):
                result = validator.validate_run('owned', purpose)
            saved = json.loads((root / result['validation_report']).read_text(encoding='utf-8'))
            self.assertEqual(saved, result)
            return result

    def test_complete_technical_pass_never_authorizes_core(self):
        for purpose in ('fixture', 'smoke'):
            result = self.invoke(self.proof(), purpose)
            self.assertEqual(result['status'], 'PASS')
            self.assertFalse(result['core_adoption_permitted'])
            self.assertFalse(result['technical_ready'])
        core = self.invoke(self.proof(), 'core')
        self.assertEqual(core['status'], 'INCOMPLETE')
        self.assertFalse(core['core_adoption_permitted'])

    def test_empty_historical_or_partial_proofs_fail_closed(self):
        for change in ({'checks': {}}, {'components': {}}, {'historical_diagnostic': True},
                       {'checks': {'owned_proof': False}}, {'components': {'person_tables': {'status': 'PASS'}}}):
            self.assertEqual(self.invoke({**self.proof(), **change}, 'smoke')['status'], 'INVALID')

    def test_core_needs_complete_integrity_and_archived_preflight_provenance(self):
        proof = self.proof()
        proof['checks']['core_preflight_provenance'] = True
        result = self.invoke(proof, 'core')
        self.assertEqual(result['status'], 'PASS')
        self.assertTrue(result['core_adoption_permitted'])
        proof['checks']['core_preflight_provenance'] = False
        self.assertEqual(self.invoke(proof, 'core')['status'], 'INVALID')


class NativeWalkingContracts(unittest.TestCase):
    def test_native_lateral_step_is_not_an_instantaneous_replacement_jump(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder, manifest, cfg, events = self.fixture(root, maximum=1., factor=1.)
            def table(path, records):
                opener = gzip.open if path.suffix == '.gz' else open
                with opener(path, 'wt', encoding='utf-8', newline='') as stream:
                    writer = csv.DictWriter(stream, fieldnames=list(records[0]))
                    writer.writeheader()
                    writer.writerows(records)
            person = validator.rows(folder / 'person_results.csv')[0]
            person['walk_speed_integral_m'] = str(.96 * 1.5)
            table(folder / 'person_results.csv', [person])
            positions = [(.2, 0.), (.68, .2), (1.16, .2)]
            actors = [{'time_sec': str(t), 'actor_id': 'walker', 'kind': 'walk', 'road_id': 'a',
                       'observation_kind': 'onroad', 'lane_position_m': str(x), 'x': str(x), 'y': str(y),
                       'speed_mps': '.96', 'phase': 'after_step_before_control',
                       'status': 'travelling_walk', 'members': '["walker"]'}
                      for t, (x, y) in zip((.5, 1., 1.5), positions)]
            table(folder / 'actor_observations.csv.gz', actors)
            manifest['summary']['counts'].update(departure_pending_frames=0, reentry_pending_frames=0)
            events = [{'event': 'person_state', 'person_id': 'walker', 'time_sec': 0., 'after': 'travelling_walk'}, *events]
            # Constructed native-axis example: vx=.96, vy=.4, norm>1, exact replan receipts.
            self.assertGreater(math.dist(positions[0], positions[1]), .5)
            with patch.object(validator, 'ROOT', root):
                result = validator.audit_actor_stream(folder, manifest, cfg, events)
            self.assertEqual(result['status'], 'PASS', result)
            changed = deepcopy(events)
            replan = next(e for e in changed if e.get('stage') == 'reroute')
            jump = math.nextafter(.2, math.inf)
            replan['replacement_receipts'][0]['after']['xy'][0] = jump
            replan['replacement_receipts'][1]['before']['xy'][0] = jump
            with patch.object(validator, 'ROOT', root):
                result = validator.audit_actor_stream(folder, manifest, cfg, changed)
            self.assertFalse(result['checks']['reroute_position_continuity'])

            manifest['native_diagnostic_observation_contract'] = v7_contract()
            actors[-1].update(road_id=':cross', speed_mps='0')
            table(folder / 'actor_observations.csv.gz', actors)
            with patch.object(validator, 'ROOT', root):
                result = validator.audit_actor_stream(folder, manifest, cfg, events)
            self.assertFalse(result['checks']['no_terminal_internal_pedestrian_stop'])
            self.assertEqual(result['longest_internal_pedestrian_stops'][0]['duration_sec'], .5)
            actors[-1]['road_id'] = 'a'
            table(folder / 'actor_observations.csv.gz', actors)
            with patch.object(validator, 'ROOT', root):
                result = validator.audit_actor_stream(folder, manifest, cfg, events)
            self.assertTrue(result['checks']['no_terminal_internal_pedestrian_stop'])

    def test_single_ulp_instantaneous_receipt_jump_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder, manifest, cfg, events = self.fixture(root)
            reroute = events[2]
            jump = math.nextafter(.2, math.inf)
            reroute['replacement_receipts'][0]['after']['xy'][0] = jump
            reroute['replacement_receipts'][1]['before']['xy'][0] = jump
            with patch.object(validator, 'ROOT', root):
                result = validator.audit_movement_events(folder, manifest, cfg, events)
            self.assertFalse(result['checks']['walk_stage_budget_recurrence'])

    def fixture(self, root, maximum=1., factor=.8):
        folder, inputs = root / 'run', root / 'inputs'
        folder.mkdir()
        inputs.mkdir()
        def table(path, records, fields=None):
            opener = gzip.open if path.suffix == '.gz' else open
            with opener(path, 'wt', encoding='utf-8', newline='') as stream:
                writer = csv.DictWriter(stream, fieldnames=fields or list(records[0]))
                writer.writeheader()
                writer.writerows(records)
        (inputs / 'manifest.json').write_text(json.dumps({'depot_edge': 'a'}))
        (inputs / 'graphs.json').write_text(json.dumps({'passenger': {'nodes': {'a': {}, 'b': {}}, 'edges': [['a', 'b', {}]]}}))
        (inputs / 'bounded.net.xml').write_text('<net><edge id="a"><lane id="a_0" length="1" allow="pedestrian"/></edge><edge id="b"><lane id="b_0" length="30" allow="pedestrian"/></edge></net>')
        (folder / 'types.rou.xml').write_text('<routes><vType id="walk_type4" vClass="pedestrian" maxSpeed="' + str(maximum) + '"/></routes>')
        (folder / 'tripinfo.xml').write_text('<tripinfos><personinfo id="walker" type="walk_type4@walker" speedFactor="' + format(factor, '.2f') + '"/></tripinfos>')
        table(inputs / 'hazard.csv', [], ['edge_id', 'mode', 'closure_sec'])
        table(inputs / 'place_positions.csv', [{'kind': 'terminal', 'place_id': 'destination', 'pedestrian_pos_m': '20'}])
        table(inputs / 'terminals.csv', [{'terminal_id': 'destination', 'edge_id': 'b'}])
        table(inputs / 'origins.csv', [], ['origin_id', 'edge_id'])
        person = {'person_id': 'walker', 'person_type': 'type4', 'terminal_id': 'destination', 'initial_mode': 'walk',
                  'mode': 'walk', 'arrival_sec': '', 'walk_model_passed_m': '.2', 'walk_plan_length_m': '8', 'walk_budget_lead_m': '0'}
        table(folder / 'person_results.csv', [person])
        table(folder / 'vehicle_results.csv', [], ['vehicle_id', 'kind', 'status'])
        actors = [{'time_sec': str(t), 'actor_id': 'walker', 'kind': 'walk', 'road_id': 'a',
                   'observation_kind': 'onroad', 'lane_position_m': str(.2 + (t - .5) * .4),
                   'x': str(.2 + (t - .5) * .4), 'y': '0', 'speed_mps': '.4'} for t in (.5, 1., 1.5)]
        table(folder / 'actor_observations.csv.gz', actors)
        table(folder / 'transitions.csv.gz', [], ['time_upper_sec'])
        speed = {'enforced_stage_speed_mps': maximum, 'person_type_max_mps': maximum,
                 'person_max_mps': min(maximum, maximum * factor), 'person_speed_factor': factor,
                 'person_type_id': 'walk_type4@walker'}
        initial = {'event': 'walk_plan', 'person_id': 'walker', 'time_sec': 0., 'stage': 'initial',
                   'route': ['a', 'b'], 'depart_pos': 0., 'arrival_pos': 20., 'sumo_plan_length_m': 9.,
                   'model_passed_m': 0., 'speed_integral_m': 0., **speed}
        reroute = {**initial, 'time_sec': .5, 'stage': 'reroute', 'depart_pos': .2,
                   'sumo_plan_length_m': 8., 'previous_plan_m': 9., 'old_remaining_m': 8.8,
                   'signed_progress_m': 9. - 8.8, 'model_passed_m': 9. - 8.8, 'speed_integral_m': .2}
        def snapshot(length):
            return {'edge_id': 'a', 'lane_position_m': .2, 'xy': [.2, 0.], 'stage_edges': ['a', 'b'],
                    'stage_arrival_pos_m': 20., 'stage_length_m': length}
        reroute['replacement_receipts'] = [{'purpose': purpose, 'stage_index': 0, 'requested_edges': ['a', 'b'],
            'requested_depart_pos_m': .2, 'requested_arrival_pos_m': 20., 'before': snapshot(before), 'after': snapshot(after)}
            for purpose, before, after in [('old_remaining', 9., 8.8), ('new_route', 8.8, 8.)]]
        events = [initial, {'event': 'walk_departure', 'person_id': 'walker', 'time_sec': 0., 'route': ['a', 'b'], 'length_m': 9.},
                  reroute, {'event': 'walk_reroute', 'person_id': 'walker', 'time_sec': .5, 'route': ['a', 'b']}]
        warning = "Warning: Invalid departPos 20.00 given for person 'walker' walking from edge 'a'. Using edge end instead.\n"
        (folder / 'sumo_errors.log').write_text(warning * 2)
        counts = {k: 0 for k in ('transition_rows', 'closed_entry_rows', 'ambiguous_transitions', 'teleports', 'collisions',
                                 'missing_vehicle_subscriptions', 'missing_person_subscriptions')}
        manifest = {'input_directory': 'inputs', 'step_sec': .5, 'end_sec': 1.5, 'sumo_version': [22, 'SUMO 1.26.0'],
                    'summary': {'counts': counts, 'sumo_errors': {'bytes': (folder / 'sumo_errors.log').stat().st_size,
                    'warning_count': 2, 'error_count': 0, 'handled_route_rejection_count': 0, 'unhandled_error_count': 0,
                    'collision_teleport_count': 0, 'gridlock_teleport_count': 0}}}
        return folder, manifest, {'population': {'walk_mps': {'type4': maximum}, 'walk_limit_m': 100}}, events

    def test_native_getter_factor_below_equal_above_one_and_type_speeds(self):
        for maximum in (.58, 1.):
            for factor in (.8, 1., 1.2):
                with self.subTest(maximum=maximum, factor=factor), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    folder, manifest, cfg, events = self.fixture(root, maximum, factor)
                    with patch.object(validator, 'ROOT', root):
                        report = validator.audit_movement_events(folder, manifest, cfg, events)
                    self.assertEqual(report['status'], 'PASS', report)

    def test_independent_stage_type_getter_factor_and_integral_tampering_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder, manifest, cfg, events = self.fixture(root)
            changes = [('person_max_mps', .9), ('person_type_max_mps', 2.), ('person_speed_factor', .9),
                       ('enforced_stage_speed_mps', 2.), ('speed_integral_m', 0.), ('old_remaining_m', 7.)]
            for key, value in changes:
                altered = deepcopy(events)
                altered[2][key] = value
                with self.subTest(key=key), patch.object(validator, 'ROOT', root):
                    self.assertEqual(validator.audit_movement_events(folder, manifest, cfg, altered)['status'], 'INVALID')
            (folder / 'types.rou.xml').write_text('<routes><vType id="walk_type4" vClass="pedestrian" maxSpeed="1" desiredMaxSpeed=".9"/></routes>')
            with patch.object(validator, 'ROOT', root):
                self.assertFalse(validator.audit_movement_events(folder, manifest, cfg, events)['checks']['walk_native_speed_contract'])

    def test_replacement_receipt_step_route_position_length_and_count_reject(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder, manifest, cfg, events = self.fixture(root)
            for mutate in (lambda e: e['replacement_receipts'].pop(),
                           lambda e: e['replacement_receipts'][0]['after'].__setitem__('xy', [0., 0.]),
                           lambda e: e['replacement_receipts'][1]['after'].__setitem__('stage_length_m', 7.),
                           lambda e: e['replacement_receipts'][1].__setitem__('requested_edges', ['a']),
                           lambda e: e.__setitem__('time_sec', 1.)):
                altered = deepcopy(events)
                mutate(altered[2])
                with patch.object(validator, 'ROOT', root):
                    self.assertFalse(validator.audit_movement_events(folder, manifest, cfg, altered)['checks']['walk_stage_budget_recurrence'])

    def test_live_native_length_is_distinct_from_installed_budget_anchor(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder, manifest, cfg, events = self.fixture(root)
            for ratio in (.5, 1.5):
                altered = deepcopy(events)
                altered[2]['replacement_receipts'][0]['before']['stage_length_m'] *= ratio
                # Native walkDistance switches from all endpoint estimates to
                # completed internal paths. The registered budget anchor stays
                # the length installed at the preceding plan event.
                with self.subTest(ratio=ratio), patch.object(validator, 'ROOT', root):
                    report = validator.audit_movement_events(folder, manifest, cfg, altered)
                    self.assertEqual(report['status'], 'PASS', report)
                    self.assertTrue(report['checks']['walk_stage_budget_recurrence'])
                    native = validator.audit_native_logs(folder, manifest, altered,
                                                        {'removal_observations': {}}, report)
                    self.assertEqual(native['status'], 'PASS', native)

    def test_live_length_nonfinite_or_negative_and_reanchored_budget_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder, manifest, cfg, events = self.fixture(root)
            for value in (math.nan, math.inf, -math.inf, -1.):
                altered = deepcopy(events)
                altered[2]['replacement_receipts'][0]['before']['stage_length_m'] = value
                with self.subTest(value=value), patch.object(validator, 'ROOT', root):
                    report = validator.audit_movement_events(folder, manifest, cfg, altered)
                    self.assertFalse(report['checks']['walk_stage_budget_recurrence'])
            altered = deepcopy(events)
            reroute = altered[2]
            live = reroute['previous_plan_m'] / 2
            reroute['replacement_receipts'][0]['before']['stage_length_m'] = live
            reroute['previous_plan_m'] = live
            reroute['signed_progress_m'] = live - reroute['old_remaining_m']
            reroute['model_passed_m'] = max(0, reroute['signed_progress_m'])
            with patch.object(validator, 'ROOT', root):
                report = validator.audit_movement_events(folder, manifest, cfg, altered)
                self.assertFalse(report['checks']['walk_stage_budget_recurrence'])

    def test_warning_requires_exact_receipts_native_version_and_count(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder, manifest, cfg, events = self.fixture(root)
            with patch.object(validator, 'ROOT', root):
                movement = validator.audit_movement_events(folder, manifest, cfg, events)
                audit = lambda m=manifest, proof=movement: validator.audit_native_logs(folder, m, events, {'removal_observations': {}}, proof)
                self.assertEqual(audit()['status'], 'PASS')
                self.assertEqual(audit(proof=None)['status'], 'INVALID')
                self.assertEqual(audit(m={**manifest, 'sumo_version': [22, 'SUMO 1.25.0']})['status'], 'INVALID')
                original = (folder / 'sumo_errors.log').read_text()
                for text in (original.splitlines()[0] + '\n', original + original,
                             original.replace("edge 'a'", "edge 'b'"), original.replace('20.00', '19.99'),
                             original + "Warning: Vehicle 'car' performs emergency braking.\n",
                             original + "Warning: Vehicle 'car' performs emergency stop.\n"):
                    (folder / 'sumo_errors.log').write_text(text)
                    self.assertFalse(audit()['checks']['all_warnings_evidence_classified'])

    def test_vehicle_first_turn_recomputed_from_lane_actor_graph_and_closure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder, manifest, cfg, _ = self.fixture(root)
            inputs = root / 'inputs'
            (inputs / 'graphs.json').write_text(json.dumps({'passenger': {'nodes': {'a': {}, 'b': {}, 'c': {}},
                'edges': [['a', 'b', {}], ['a', 'c', {}], ['c', 'b', {}]]}}))
            (inputs / 'bounded.net.xml').write_text('<net><edge id="a"><lane id="a_0" length="10" allow="pedestrian"/>'
                '<lane id="a_1" length="10" allow="passenger"/><lane id="a_2" length="10" allow="passenger"/></edge>'
                '<edge id="b"><lane id="b_1" length="30" allow="passenger"/></edge>'
                '<edge id="c"><lane id="c_1" length="20" allow="passenger"/></edge>'
                '<connection from="a" to="b" fromLane="2" toLane="1"/>'
                '<connection from="a" to="c" fromLane="1" toLane="1"/>'
                '<connection from="c" to="b" fromLane="1" toLane="1"/></net>')
            def table(path, records):
                opener = gzip.open if path.suffix == '.gz' else open
                with opener(path, 'wt', encoding='utf-8', newline='') as stream:
                    writer = csv.DictWriter(stream, fieldnames=list(records[0]))
                    writer.writeheader()
                    writer.writerows(records)
            table(folder / 'person_results.csv', [{'person_id': 'driver', 'vehicle_id': 'car', 'terminal_id': 'destination',
                'initial_mode': 'car', 'mode': 'car', 'arrival_sec': '', 'walk_model_passed_m': '0',
                'walk_plan_length_m': '0', 'walk_budget_lead_m': '0'}])
            table(folder / 'vehicle_results.csv', [{'vehicle_id': 'car', 'kind': 'car', 'status': 'time_limit'}])
            table(inputs / 'place_positions.csv', [{'kind': 'terminal', 'place_id': 'destination', 'car_pos_m': '20'}])
            actors = [{'time_sec': str(t), 'actor_id': 'car', 'kind': 'car', 'road_id': 'a', 'lane_id': 'a_1',
                'observation_kind': 'onroad', 'route_index': '0', 'lane_position_m': '9',
                'speed_mps': '4', 'decel_mps2': '2', 'stop_state': '0'} for t in (.5, 1., 1.5)]
            table(folder / 'actor_observations.csv.gz', actors)
            feasibility = {'event': 'vehicle_route_feasibility', 'vehicle_id': 'car', 'time_sec': .5,
                'source_kind': 'onroad_lane', 'source_reference_lane_id': 'a_1', 'native_parking_stop': None,
                'native_source': {'road_id': 'a', 'lane_id': 'a_1', 'lane_position_m': 9., 'speed_mps': 4.,
                    'decel_mps2': 2., 'stop_state': 0, 'route': ['a', 'b'], 'route_index': 0},
                'source_edge': 'a', 'source_lane_id': 'a_1', 'source_lane_position_m': 9., 'source_lane_length_m': 10.,
                'remaining_lane_m': 1., 'source_speed_mps': 4., 'source_decel_mps2': 2., 'step_sec': .5,
                'stopped': False, 'braking_room_m': 7., 'first_turn_constrained': True,
                'open_lane_successors': ['c'], 'requested_remaining_route': ['a', 'c', 'b'],
                'target_edge': 'b', 'target_position_m': 20.}
            events = [{'event': 'private_departure_requested', 'vehicle_id': 'car', 'time_sec': 0., 'route': ['a', 'b']},
                feasibility, {'event': 'private_reroute', 'vehicle_id': 'car', 'time_sec': .5, 'route': ['a', 'c', 'b'],
                'requested_remaining_route': ['a', 'c', 'b'], 'source_edge': 'a', 'source_lane_position': 9.}]
            with patch.object(validator, 'ROOT', root):
                baseline = validator.audit_movement_events(folder, manifest, cfg, events)
                self.assertEqual(baseline['status'], 'PASS', baseline)
                for key, value in [('first_turn_constrained', False), ('open_lane_successors', ['b', 'c']),
                                   ('braking_room_m', 0.), ('source_speed_mps', 0.), ('target_edge', 'c'),
                                   ('target_position_m', 19.), ('source_decel_mps2', 0.)]:
                    changed = deepcopy(events)
                    changed[1][key] = value
                    with self.subTest(key=key):
                        self.assertFalse(validator.audit_movement_events(folder, manifest, cfg, changed)['checks']['vehicle_first_turn_feasibility'])
                for omit, route in [(True, None), (False, ['a', 'b']), (False, [])]:
                    changed = deepcopy(events)
                    if omit:
                        changed.pop(1)
                    else:
                        changed[1]['requested_remaining_route'] = route
                        changed[2]['route'] = changed[2]['requested_remaining_route'] = route
                        if not route:
                            changed[2] = {'event': 'actor_removed', 'actor_id': 'car', 'mode': 'passenger',
                                          'reason': 'route_cut', 'time_sec': .5}
                    self.assertFalse(validator.audit_movement_events(folder, manifest, cfg, changed)['checks']['vehicle_first_turn_feasibility'])
                table(inputs / 'hazard.csv', [{'edge_id': 'c', 'mode': 'passenger', 'closure_sec': '1'}])
                self.assertFalse(validator.audit_movement_events(folder, manifest, cfg, events)['checks']['vehicle_first_turn_feasibility'])

    def test_parked_source_recomputed_from_actor_stop_net_and_prior_stop_target(self):
        actor = {'time_sec': '3', 'road_id': 'a', 'lane_id': '', 'lane_position_m': '9.95',
                 'speed_mps': '0', 'decel_mps2': '4.5', 'stop_state': '3', 'route_index': '1',
                 'observation_kind': 'parked', 'native_stop_lane_id': 'a_1',
                 'native_stop_start_pos_m': '9.9', 'native_stop_end_pos_m': '10', 'native_stop_flags': '1'}
        event = {'time_sec': 3., 'source_lane_id': '', 'source_kind': 'parked_stop',
                 'source_reference_lane_id': 'a_1', 'native_source': {'road_id': 'a', 'lane_id': '',
                     'lane_position_m': 9.95, 'speed_mps': 0., 'decel_mps2': 4.5,
                     'stop_state': 3, 'route': ['old', 'a'], 'route_index': 1},
                 'native_parking_stop': {'lane_id': 'a_1', 'start_pos_m': 9.9, 'end_pos_m': 10., 'flags': 1}}
        lanes = {'a_1': ('a', {'length': '10', 'allow': 'passenger'})}
        audit = lambda e=event, a=actor, pos=10.: validator.vehicle_source_contract(e, a, lanes, ['old', 'a'], pos)
        self.assertTrue(audit())
        for key, value in [('lane_id', 'a_1'), ('stop_state', '1'), ('speed_mps', '.1'),
                           ('native_stop_lane_id', 'unknown'), ('native_stop_flags', '0'),
                           ('native_stop_end_pos_m', '9.9'), ('lane_position_m', '10.1'),
                           ('observation_kind', 'missing')]:
            with self.subTest(key=key):
                self.assertFalse(audit(a={**actor, key: value}))
        self.assertFalse(audit(pos=9.))
        self.assertFalse(audit(e={**event, 'native_parking_stop': None}))
        self.assertFalse(audit(e={**event, 'source_reference_lane_id': 'unknown'}))
        for key, value in [('stop_state', 1), ('speed_mps', .1), ('lane_position_m', 9.8)]:
            changed = deepcopy(event)
            changed['native_source'][key] = value
            self.assertFalse(audit(changed, {**actor, key: str(value)}))
        changed = deepcopy(event)
        changed['native_parking_stop']['start_pos_m'] = 9.99
        changed_actor = {**actor, 'native_stop_start_pos_m': '9.99'}
        self.assertFalse(audit(changed, changed_actor))


class PinnedNativeWalkingContracts(unittest.TestCase):
    fixture = NativeWalkingContracts.fixture
    def pinned(self, root, manifest):
        custom = '1.26.0-jdrt-choice-synthetic-contract'
        bundle = root / 'bundle'
        bundle.mkdir()
        proof = bundle / 'native.json'
        proof.write_text(json.dumps({'schema': 'isolated_native_provenance_v1',
            'custom_version': custom, 'role': 'control', 'source_commit': 'a' * 40,
            'state': {'custom_version': custom, 'status': 'COMPILED_VERSION_CHECKED_NOT_SIMULATED'}}))
        manifest['sumo_version'] = [22, 'SUMO ' + custom]
        runtime = {'toolchain_manifest_path': str(bundle / 'toolchain.json'),
            'toolchain_manifest_sha256': 'b' * 64,
            'toolchain_files_sha256': {'native.json': validator.file_sha(proof)},
            'toolchain_provenance': {'native_provenance': 'native.json', 'role': 'control',
                                     'source_commit': 'a' * 40}}
        manifest['runtime_sha256'] = runtime
        return runtime, proof

    def test_pinned_custom_version_uses_the_same_speed_and_warning_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder, manifest, cfg, events = self.fixture(root)
            runtime, _ = self.pinned(root, manifest)
            with patch.object(validator, 'ROOT', root), patch.object(validator, 'runtime_fingerprint', return_value=runtime):
                movement = validator.audit_movement_events(folder, manifest, cfg, events)
                self.assertEqual(movement['status'], 'PASS', movement)
                native = validator.audit_native_logs(folder, manifest, events, {'removal_observations': {}}, movement)
                self.assertEqual(native['status'], 'PASS', native)

    def test_custom_version_requires_current_runtime_and_matching_bound_proof(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder, manifest, cfg, events = self.fixture(root)
            runtime, proof = self.pinned(root, manifest)
            original = deepcopy(manifest)
            def check(candidate, current=runtime):
                with patch.object(validator, 'ROOT', root), patch.object(validator, 'runtime_fingerprint', return_value=current):
                    report = validator.audit_movement_events(folder, candidate, cfg, events)
                self.assertFalse(report['checks']['walk_native_speed_contract'])
            check({**manifest, 'runtime_sha256': {}})
            check(manifest, {**runtime, 'toolchain_manifest_sha256': 'c' * 64})
            for key, value in [('custom_version', '1.26.0-jdrt-choice-other'), ('role', 'patched'),
                               ('source_commit', 'd' * 40), ('schema', 'unverified')]:
                raw = proof.read_text()
                changed = json.loads(raw)
                changed[key] = value
                proof.write_text(json.dumps(changed))
                # Rebind bytes so rejection tests semantic disagreement, not only a stale hash.
                manifest = deepcopy(original)
                manifest['runtime_sha256']['toolchain_files_sha256']['native.json'] = validator.file_sha(proof)
                with self.subTest(key=key):
                    check(manifest, manifest['runtime_sha256'])
                proof.write_text(raw)
            manifest = deepcopy(original)
            proof.write_text('{}')
            check(manifest)
            proof.unlink()
            check(manifest)

    def test_unbound_or_different_native_family_stays_unsupported(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder, manifest, cfg, events = self.fixture(root)
            for version in ([22, 'SUMO 1.26.0-arbitrary'], [22, 'SUMO 1.27.0'],
                            [22, 'SUMO 1.26.0-jdrt-choice-unbound'], [21, 'SUMO 1.26.0-jdrt-choice-wrong-api']):
                with self.subTest(version=version), patch.object(validator, 'ROOT', root):
                    report = validator.audit_movement_events(folder, {**manifest, 'sumo_version': version}, cfg, events)
                self.assertFalse(report['checks']['walk_native_speed_contract'])

    def test_pinned_version_does_not_relax_raw_warning_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder, manifest, cfg, events = self.fixture(root)
            runtime, _ = self.pinned(root, manifest)
            with patch.object(validator, 'ROOT', root), patch.object(validator, 'runtime_fingerprint', return_value=runtime):
                movement = validator.audit_movement_events(folder, manifest, cfg, events)
                original = (folder / 'sumo_errors.log').read_text()
                for text in (original.splitlines()[0] + '\n', original + original,
                             original.replace("edge 'a'", "edge 'b'"), original.replace('20.00', '19.99'),
                             original + 'Warning: Unrelated native diagnostic.\n'):
                    (folder / 'sumo_errors.log').write_text(text)
                    manifest['summary']['sumo_errors']['bytes'] = (folder / 'sumo_errors.log').stat().st_size
                    with self.subTest(text=text):
                        proof = validator.audit_native_logs(folder, manifest, events, {'removal_observations': {}}, movement)
                        self.assertFalse(proof['checks']['all_warnings_evidence_classified'])


class PreflightProvenance(unittest.TestCase):
    def evidence(self, root):
        def save(name, value):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(value), encoding='utf-8')
            return name
        cfg = {'protocol': 'owned', 'workspace': 'ws', 'input_directory': 'inputs', 'seeds': [1],
               'acceptance_gates': {'accounting': 0}, 'execution': {'implementation_files': ['owned.py']},
               'cells': [{'cell_id': 'owned_cell', 'seed': 1}]}
        param = root / 'parameters.json'
        save('parameters.json', cfg)
        save('owned.py', {})
        implementation = {'owned.py': validator.file_sha(root / 'owned.py')}
        save('ws/inputs/manifest.json', {'artifacts': {}, 'source_sha256': {}})
        inputs_sha = validator.file_sha(root / 'ws/inputs/manifest.json')
        factory = '04_プログラム/scripts/jdrt_choice_fixtures.py'
        counter_script = '06_研究結果/jdrt/goal_20261017/G4_正式検証器_表会計候補試験.py'
        save(factory, {})
        save(counter_script, {})
        source = save('owned_test.py', {})
        evidence = {'input': save('input.json', {'status': 'PASS', 'checks': {'owned': True},
                    'input_manifest_sha256': inputs_sha, 'validator_sha256': validator.file_sha(Path(validator.__file__))}),
                    'unit': save('unit.json', {'status': 'PASS', 'tests_run': 2, 'skipped': [],
                    'test_ids': ['owned.SixFileRecordContracts.commit', 'owned.LifecycleContracts.start'],
                    'implementation_sha256': implementation, 'test_source_sha256': {source: validator.file_sha(root / source)}}),
                    'storage': save('storage.json', {'status': 'PASS', 'implementation_sha256': implementation,
                    'parameter_sha256': validator.file_sha(param), 'free_bytes': 1000, 'one_run_reserve_bytes': 100,
                    'writer_checks_pass': True}), 'fixture_validations': [], 'smoke_validations': []}
        cases, baselines = [], []
        for index, case in enumerate((*validator.REQUIRED_FIXTURE_CASES, 'smoke')):
            purpose = 'smoke' if case == 'smoke' else 'fixture'
            run_id = 'owned' + str(index)
            directory = 'ws/smoke/' + run_id if purpose == 'smoke' else 'ws/technical/' + run_id + '/execution'
            save(directory + '/actor.csv', {'owned': 'raw'})
            save(directory + '/implementation/owned.py', {})
            m = {'status': 'COMPLETED', 'purpose': purpose, 'fixture_case': case, 'cell_id': 'owned_cell',
                 'parameter_path': 'parameters.json', 'parameter_sha256': validator.file_sha(param),
                 'input_directory': 'ws/inputs', 'input_manifest_sha256': inputs_sha,
                 'implementation_sha256': implementation,
                 'output_sha256': {'actor.csv': validator.file_sha(root / directory / 'actor.csv')}}
            mp = save(directory + '/manifest.json', m)
            proof = {'status': 'PASS', 'purpose': purpose, 'run_id': run_id, 'core_adoption_permitted': False,
                     'historical_diagnostic': False, 'implementation_sha256': implementation,
                     'runtime_sha256': {'owned': 'runtime', 'toolchain_manifest_sha256': 'synthetic-pinned-proof'}, 'verifier_dependencies': {'owned': 'dependency'},
                     'manifest_sha256': validator.file_sha(root / mp), 'parameter_sha256': validator.file_sha(param),
                     'input_manifest_sha256': inputs_sha, 'checks': {'owned': True},
                     'components': {k: {'status': 'PASS'} for k in validator.RUN_COMPONENTS}}
            name = save(run_id + '.json', proof)
            evidence[purpose + '_validations'].append(name)
            if purpose == 'fixture':
                cases.append({'case': case, 'child_run_id': run_id, 'status': 'PASS'})
                baselines.append(proof)
        evidence['fixture_manifest'] = save('suite.json', {'run_id': 'owned_suite', 'status': 'COMPLETED',
            'research_adoption_permitted': False, 'factory_sha256': validator.file_sha(root / factory), 'cases': cases})
        evidence['counterexamples'] = save('counter.json', {'status': 'PASS', 'suite': 'owned_suite',
            'historical_diagnostic': False, 'primary_outputs_unchanged': True, 'counterexamples': [{'pass': True}],
            'fixture_components': baselines, 'validator_sha256': validator.file_sha(Path(validator.__file__)),
            'test_sha256': validator.file_sha(root / counter_script)})
        receipt = {'status': 'READY', 'protocol': cfg['protocol'], 'checks': {k: True for k in
            ('accounting', 'unit_tests', 'six_file_record_transaction', 'storage_and_single_writer')},
            'implementation_sha256': implementation, 'parameter_sha256': validator.file_sha(param),
            'input_manifest_sha256': inputs_sha, 'runtime_sha256': {'owned': 'runtime', 'toolchain_manifest_sha256': 'synthetic-pinned-proof'},
            'verifier_dependencies': {'owned': 'dependency'}, 'evidence': evidence,
            'evidence_sha256': {p.relative_to(root).as_posix(): validator.file_sha(p) for p in root.rglob('*') if p.is_file()}}
        return cfg, param, receipt

    def test_current_chain_accepts_and_changed_or_missing_evidence_rejects(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cfg, param, receipt = self.evidence(root)
            with patch.object(validator, 'ROOT', root), patch.object(validator, 'PARAM', param), patch.object(
                    validator, 'runtime_fingerprint', return_value=receipt['runtime_sha256']), patch.object(
                    validator, 'verifier_dependencies', return_value=receipt['verifier_dependencies']):
                checks = validator.verify_preflight_receipt(receipt, cfg)
                self.assertTrue(all(checks.values()), checks)
                modified = deepcopy(receipt)
                modified['runtime_sha256'].pop('toolchain_manifest_sha256')
                with patch.object(validator, 'runtime_fingerprint', return_value=modified['runtime_sha256']):
                    self.assertFalse(validator.verify_preflight_receipt(modified, cfg)['current_metadata'])
                for key in ('unit', 'counterexamples', 'fixture_manifest'):
                    modified = deepcopy(receipt)
                    modified['evidence_sha256'].pop(modified['evidence'][key])
                    self.assertFalse(all(validator.verify_preflight_receipt(modified, cfg).values()))
                modified = deepcopy(receipt)
                modified['evidence']['smoke_validations'] = []
                self.assertFalse(all(validator.verify_preflight_receipt(modified, cfg).values()))
                (root / ('ws/smoke/owned' + str(len(validator.REQUIRED_FIXTURE_CASES))) / 'actor.csv').write_text('changed raw evidence')
                self.assertFalse(all(validator.verify_preflight_receipt(receipt, cfg).values()))


    def test_v7_requires_crossing_case_and_jam_counterexamples(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cfg, param, receipt = self.evidence(root)
            cfg['registration_id'] = 'choice_nopedjam_v7_test'
            with patch.object(validator, 'ROOT', root), patch.object(validator, 'PARAM', param), patch.object(
                    validator, 'runtime_fingerprint', return_value=receipt['runtime_sha256']), patch.object(
                    validator, 'verifier_dependencies', return_value=receipt['verifier_dependencies']):
                checks = validator.verify_preflight_receipt(receipt, cfg)
            self.assertFalse(checks['complete_native_fixture_suite'])
            self.assertFalse(checks['current_crossing_independent_PASS'])
            self.assertFalse(checks['current_counterexamples_PASS'])


class RouteHistoryFixtureContracts(unittest.TestCase):
    def audit(self, mutation=None):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            inputs, folder = root / 'inputs', root / 'run'
            inputs.mkdir()
            folder.mkdir()
            (inputs / 'manifest.json').write_text(json.dumps({
                'fixture_case': 'delivery_past_closure'}), encoding='utf-8')
            hazard = [{'edge_id': 'g0', 'mode': 'passenger', 'closure_sec': 120}]
            requests = [{'vehicle_id': 'bus', 'status': 'served',
                         'boarding_started_sec': 70, 'boarded_sec': 370}]
            actors = [dict(actor_id='bus', time_sec=61, road_id='g0',
                           lane_position_m=50, distance_m=50, route_index=0, route_version=1),
                      dict(actor_id='bus', time_sec=370.5, road_id='e0',
                           lane_position_m=20, distance_m=100, route_index=0, route_version=2)]
            events = [dict(event='drt_route', time_sec=60, vehicle_id='bus',
                           route=['g0', 'e0'], requested_remaining_route=['g0', 'e0']),
                      dict(event='drt_route', time_sec=370, vehicle_id='bus',
                           source_edge='e0', source_lane_position=20, source_distance_m=100,
                           route=['e0', 'e1', 'e2'], requested_remaining_route=['e0', 'e1', 'e2'],
                           source_route_index=0, route_version=2)]
            if mutation:
                mutation(hazard, requests, actors, events)
            for path, data in [(inputs / 'hazard.csv', hazard),
                               (folder / 'request_results.csv', requests)]:
                with path.open('w', encoding='utf-8', newline='') as stream:
                    writer = csv.DictWriter(stream, fieldnames=list(data[0]))
                    writer.writeheader()
                    writer.writerows(data)
            with gzip.open(folder / 'actor_observations.csv.gz', 'wt', encoding='utf-8', newline='') as stream:
                writer = csv.DictWriter(stream, fieldnames=list(actors[0]))
                writer.writeheader()
                writer.writerows(actors)
            with patch.object(validator, 'ROOT', root):
                return validator.audit_fixture_timing(folder,
                    {'purpose': 'fixture', 'input_directory': 'inputs', 'step_sec': .5},
                    {'operation': {'boarding_sec': 300}}, events)

    def test_registered_suite_requires_past_closure_delivery(self):
        self.assertIn('delivery_past_closure', validator.REQUIRED_FIXTURE_CASES)

    def test_actual_history_and_remaining_delivery_are_required(self):
        result = self.audit()
        self.assertTrue(result['applicable'])
        self.assertEqual(result['status'], 'PASS')

    def test_closure_outside_boarding_is_rejected(self):
        result = self.audit(lambda h, q, a, e: h[0].update(closure_sec=500))
        self.assertEqual(result['status'], 'INVALID')

    def test_retained_closed_prefix_is_rejected(self):
        result = self.audit(lambda h, q, a, e: e[-1].update(route=['g0', 'e0', 'e1', 'e2']))
        self.assertEqual(result['status'], 'INVALID')

    def test_reentry_position_and_distance_jump_is_rejected(self):
        result = self.audit(lambda h, q, a, e: a[-1].update(distance_m=400, lane_position_m=80))
        self.assertEqual(result['status'], 'INVALID')


class ParkedAbortStopContracts(unittest.TestCase):
    """v6 candidate: an aborted parked stop removed by its current-road closure.

    Synthetic values only. The closure is T on one external road; the removal
    and closure_applied share the control step T - step (controller loop: apply
    due closures, then remove vehicles on a closed current road, same `now`).
    """
    STEP, CLOSURE, EDGE, ACTOR = .5, 100, 'd0', 'drt'
    LINE = "Warning: Vehicle 'drt' aborts stop."

    def base(self):
        at = self.CLOSURE - self.STEP
        return {'hazard': [{'edge_id': self.EDGE, 'mode': 'passenger', 'closure_sec': self.CLOSURE}],
                'events': [dict(event='closure_applied', time_sec=at, edge_id=self.EDGE, mode='passenger'),
                           dict(event='actor_removed', time_sec=at, actor_id=self.ACTOR, mode='passenger',
                                reason='initial_or_current_closed')],
                'receipt': {'time_sec': str(at), 'road_id': self.EDGE, 'observation_kind': 'parked',
                            'reentry_source_edge': '', 'status': 'idle', 'stop_state': '3'},
                'log': [self.LINE]}

    def audit(self, mutation=None):
        case = self.base()
        if mutation:
            mutation(case)
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            inputs, folder = root / 'inputs', root / 'run'
            inputs.mkdir()
            folder.mkdir()
            with (inputs / 'hazard.csv').open('w', encoding='utf-8', newline='') as stream:
                writer = csv.DictWriter(stream, fieldnames=['edge_id', 'mode', 'closure_sec'])
                writer.writeheader()
                writer.writerows(case['hazard'])
            text = ''.join(line + '\n' for line in case['log'])
            (folder / 'sumo_errors.log').write_text(text, encoding='utf-8')
            manifest = {'input_directory': 'inputs', 'step_sec': self.STEP, 'summary': {
                'counts': {'teleports': 0, 'collisions': 0, 'missing_vehicle_subscriptions': 0,
                           'missing_person_subscriptions': 0},
                'sumo_errors': {'bytes': (folder / 'sumo_errors.log').stat().st_size,
                                'warning_count': sum(line.startswith('Warning:') for line in case['log']),
                                'error_count': 0, 'handled_route_rejection_count': 0, 'unhandled_error_count': 0,
                                'collision_teleport_count': 0, 'gridlock_teleport_count': 0}}}
            receipts = {self.ACTOR: case['receipt']} if case['receipt'] is not None else {}
            with patch.object(validator, 'ROOT', root):
                return validator.audit_native_logs(folder, manifest, case['events'],
                                                   {'status': 'PASS', 'removal_observations': receipts})

    def accepted(self, report):
        return (report['status'] == 'PASS' and report['checks']['all_warnings_evidence_classified']
                and len(report['classified_warnings']) == 1)

    def rejected(self, report):
        return (report['status'] == 'INVALID' and not report['checks']['all_warnings_evidence_classified']
                and report['unknown'] == [self.LINE])

    # Accepted (P1-P4)
    def test_p1_idle_parked_stop_on_closed_current_road(self):
        report = self.audit()
        self.assertTrue(self.accepted(report))
        self.assertEqual(report['classified_warnings'][0]['classification'], 'parked_stop_current_closure_abort')
        self.assertEqual(report['classified_warnings'][0]['evidence']['stop_state'], '3')

    def test_p2_pending_idle_and_p3_cancel_wait_are_not_status_gated(self):
        for status in ('pending_idle', 'cancel_wait'):
            with self.subTest(status=status):
                self.assertTrue(self.accepted(self.audit(lambda c, s=status: c['receipt'].update(status=s))))

    def test_p4_existing_boarding_alighting_branch_unchanged(self):
        def legacy(status, reason):
            def mutate(c):
                c['receipt'].update(status=status, observation_kind='onroad', stop_state='0')
                c['events'] = [e for e in c['events'] if e['event'] != 'closure_applied']
                c['events'][0]['reason'] = reason
            return mutate
        for status in ('boarding', 'alighting'):
            for reason in ('initial_or_current_closed', 'route_cut', 'stranded_drt'):
                with self.subTest(status=status, reason=reason):
                    report = self.audit(legacy(status, reason))
                    self.assertTrue(self.accepted(report))
                    self.assertNotIn('classification', report['classified_warnings'][0])

    # Rejected (N1-N11 and extra)
    def test_n1_onroad_removal(self):
        self.assertTrue(self.rejected(self.audit(lambda c: c['receipt'].update(observation_kind='onroad'))))

    def test_n2_stop_bit_zero_or_missing(self):
        for value in ('2', '0', ''):
            with self.subTest(stop_state=value):
                self.assertTrue(self.rejected(self.audit(lambda c, v=value: c['receipt'].update(stop_state=v))))

    def test_n3_route_cut_and_stranded_reasons_not_in_new_branch(self):
        for reason in ('route_cut', 'stranded_drt'):
            with self.subTest(reason=reason):
                self.assertTrue(self.rejected(self.audit(
                    lambda c, r=reason: c['events'][1].update(reason=r))))

    def test_n4_no_removal_event_or_receipt(self):
        self.assertTrue(self.rejected(self.audit(lambda c: c['events'].pop(1))))
        self.assertTrue(self.rejected(self.audit(lambda c: c.update(receipt=None))))

    def test_n5_observation_time_mismatch(self):
        self.assertTrue(self.rejected(self.audit(
            lambda c: c['receipt'].update(time_sec=str(self.CLOSURE - 2 * self.STEP)))))

    def test_n6_removal_before_closure_window(self):
        early = self.CLOSURE - 2 * self.STEP
        def mutate(c):
            for e in c['events']:
                e['time_sec'] = early
            c['receipt']['time_sec'] = str(early)
        self.assertTrue(self.rejected(self.audit(mutate)))

    def test_n7_missing_shifted_or_foreign_closure_applied(self):
        mutations = (lambda c: c['events'].pop(0),
                     lambda c: c['events'][0].update(time_sec=self.CLOSURE - 2 * self.STEP),
                     lambda c: c['events'][0].update(edge_id='other'),
                     lambda c: c['events'][0].update(mode='pedestrian'))
        for index, mutate in enumerate(mutations):
            with self.subTest(index=index):
                self.assertTrue(self.rejected(self.audit(mutate)))

    def test_n8_road_without_registered_closure(self):
        self.assertTrue(self.rejected(self.audit(lambda c: c['hazard'][0].update(closure_sec=''))))
        self.assertTrue(self.rejected(self.audit(lambda c: c['hazard'][0].update(mode='pedestrian'))))

    def test_n9_same_warning_twice(self):
        report = self.audit(lambda c: c['log'].append(self.LINE))
        self.assertEqual(report['status'], 'INVALID')
        self.assertEqual(len(report['classified_warnings']), 1)
        self.assertEqual(report['unknown'], [self.LINE])

    def test_n10_internal_lane(self):
        def mutate(c):
            c['receipt']['road_id'] = ':B_1'
            c['hazard'].append({'edge_id': ':B_1', 'mode': 'passenger', 'closure_sec': self.CLOSURE})
            c['events'][0]['edge_id'] = ':B_1'
        self.assertTrue(self.rejected(self.audit(mutate)))

    def test_n11_pedestrian_removal(self):
        self.assertTrue(self.rejected(self.audit(lambda c: c['events'][1].update(mode='pedestrian'))))

    def test_duplicate_removal_events_rejected(self):
        self.assertTrue(self.rejected(self.audit(lambda c: c['events'].append(dict(c['events'][1])))))

    def test_registered_suite_requires_parked_closure_fixture_last(self):
        from scripts import jdrt_choice_fixtures as fixtures
        self.assertEqual(validator.REQUIRED_FIXTURE_CASES[-1], 'drt_parked_current_closure')
        self.assertEqual(fixtures.CASES[:-1], validator.REQUIRED_FIXTURE_CASES)
        self.assertEqual(fixtures.CASES[-1], 'pedestrian_crossing_blocked_by_minor_left')


class V7PedestrianContracts(unittest.TestCase):
    def test_controller_requires_two_finite_nonpositive_config_values(self):
        from scripts.jdrt_realtime_choice import pedestrian_squeeze_options
        self.assertEqual(pedestrian_squeeze_options(v7_contract()), jam_options())
        self.assertEqual(pedestrian_squeeze_options({}), [])
        for bad in (True, None, 10, float('-inf'), float('nan')):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                pedestrian_squeeze_options({**v7_contract(), 'pedestrian_striping_jamtime_sec': bad})

    def test_crossing_proof_uses_the_rear_and_rejects_a_vacuous_pass(self):
        import xml.etree.ElementTree as ET
        from scripts import jdrt_choice_fixtures as fixtures

        net = ET.fromstring('''<net>
          <edge id="n_in"><lane id="n_in_1" length="10" shape="0,0 10,0"/></edge>
          <edge id=":turn" function="internal"><lane id=":turn_0" length="10" shape="10,0 20,0"/></edge>
          <edge id="e_out"><lane id="e_out_1" length="10" shape="20,0 30,0"/></edge>
          <edge id=":cross" function="crossing">
            <lane id=":cross_0" outlineShape="10,-3 12,-3 12,3 10,3"/>
          </edge>
          <connection from="n_in" to="e_out" fromLane="1" toLane="1" via=":turn_0"/>
          <connection from=":turn" to="e_out" fromLane="0" toLane="1"/>
        </net>''')
        types = ET.fromstring('''<routes><vType id="car" length="4.5"/>
                                 <vType id="walk_type3"/></routes>''')

        def frame(actor, t, road, speed, x, y, pos, lane=''):
            return dict(actor_id=actor, time_sec=t, road_id=road, speed_mps=speed,
                        x=x, y=y, lane_position_m=pos, lane_id=lane)

        blocker, walker = fixtures.CROSSING_BLOCKER, fixtures.CROSSING_WALKER
        actors = [frame(blocker, 1.0, ':turn', 0, 13, 0, 3, ':turn_0'),
                  frame(blocker, 1.5, ':turn', 1, 17, 0, 7, ':turn_0'),
                  frame(blocker, 2.0, ':turn', 2, 18, 0, 8, ':turn_0'),
                  frame(walker, 1.0, ':cross', 0, 11, 2, 2),
                  frame(walker, 1.5, ':cross', 0, 11, 2, 2),
                  frame(walker, 2.0, ':cross', 1, 11, 1.5, 2.5),
                  frame(walker, 2.5, 'w_out', 1, 11, -3, 0),
                  frame('fixture_priority_0', 1.0, ':through', 4, 0, 0, 0)]
        proof = fixtures.crossing_body_proof(net, types, actors, .5)
        self.assertGreater(proof['rear_margin_before_resume_m'], 0)
        self.assertGreater(proof['body_to_walker_at_resume_m'], proof['walker_radius_m'])
        self.assertTrue(proof['left_crossing_after_resume'])
        self.assertNotIn('blocked_at_sec', fixtures.crossing_body_proof(net, types, actors[:-1], .5))
        self.assertNotIn('resumed_at_sec', fixtures.crossing_body_proof(
            net, types, [row for row in actors if row is not actors[4]], .5))
        actors[1].update(x=16, lane_position_m=6)
        proof = fixtures.crossing_body_proof(net, types, actors, .5)
        self.assertLessEqual(proof['rear_margin_before_resume_m'], 0)
        actors[5].update(x=16, y=0)
        proof = fixtures.crossing_body_proof(net, types, actors, .5)
        self.assertLessEqual(proof['body_to_walker_at_resume_m'], proof['walker_radius_m'])

    def test_formal_fixture_validation_requires_crossing_evidence(self):
        from scripts import jdrt_choice_fixtures as fixtures
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / 'manifest.json').write_text(json.dumps({'fixture_case': fixtures.CROSSING_CASE}))
            manifest = {'purpose': 'fixture', 'input_directory': ''}
            for closed in (False, True):
                with self.subTest(closed=closed), patch.object(validator, 'ROOT', folder), patch.object(
                        fixtures, 'audit_crossing_fixture', return_value=({'body_clear': closed}, {'measured': True})):
                    report = validator.audit_fixture_timing(folder, manifest, {}, [])
                self.assertIs(report['applicable'], True)
                self.assertIs(report['core_adoption_permitted'], False)
                self.assertEqual(report['status'], 'PASS' if closed else 'INVALID')

    def test_warning_free_log_requires_exact_v7_arguments_and_jammed_stays_invalid(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / 'hazard.csv').write_text('edge_id,mode,closure_sec\n', encoding='utf-8')
            log = folder / 'sumo_errors.log'
            sumo_log = folder / 'sumo.log'
            sumo_log.touch()
            manifest = {'registration_id': 'choice_nopedjam_v7_test', 'input_directory': '',
                        'native_diagnostic_observation_contract': v7_contract(),
                        'owned_native_process': {'popen_args': ['sumo', *jam_options()]},
                        'summary': {'counts': dict(teleports=0, collisions=0, missing_vehicle_subscriptions=0,
                                                   missing_person_subscriptions=0)}}

            def audit(m, raw=''):
                log.write_bytes(raw.encode())
                m['summary']['sumo_errors'] = dict(bytes=log.stat().st_size, warning_count=int(bool(raw)),
                    error_count=0, handled_route_rejection_count=0, unhandled_error_count=0,
                    collision_teleport_count=0, gridlock_teleport_count=0)
                with patch.object(validator, 'ROOT', folder):
                    return validator.audit_native_logs(folder, m, [], {'removal_observations': {}})

            self.assertEqual(audit(manifest)['status'], 'PASS')
            for arguments in ([], jam_options()[:2], [*jam_options(), *jam_options()[:2]],
                              [*jam_options()[:-1], '10']):
                altered = deepcopy(manifest)
                altered['owned_native_process']['popen_args'] = ['sumo', *arguments]
                report = audit(altered)
                self.assertFalse(report['checks']['pedestrian_squeeze_disabled_args'])
                self.assertEqual(report['status'], 'INVALID')
            altered = deepcopy(manifest)
            altered['native_diagnostic_observation_contract'] = {}
            self.assertEqual(audit(altered)['status'], 'INVALID')
            line = "Warning: Person 'walker' is jammed on edge ':cross', time=9."
            report = audit(manifest, line)
            self.assertEqual(report['unknown'], [line])
            self.assertEqual(report['status'], 'INVALID')
            sumo_log.write_text(line, encoding='utf-8')
            report = audit(manifest)
            self.assertFalse(report['checks']['no_jammed_in_sumo_log'])
            self.assertEqual(report['status'], 'INVALID')


if __name__ == '__main__':
    unittest.main()
