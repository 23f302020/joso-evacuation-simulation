"""JD-20261213-v2-five-adopted: Type3 table, household size, pooling hazard guard, start closures."""
import csv
from pathlib import Path
import tempfile
import unittest

from scripts.jdrt_v2_evidence import split_background, start_closed_edges
from scripts.jdrt_v2_policy import pool_hazard_clear
from scripts.jdrt_v2_population import check_rebuild, household_size, type3_rates
from scripts.jdrt_realtime_choice_validate import native_braking_receipt
from scripts.jdrt_v2_validate import (braking_frame_times, classify_native_log, stop_warning_evidence,
                                      walk_constructor_expectations, walk_constructor_multiset)


class FiveAdopted(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())

    def test_type3_rates_read_the_type3_column_of_named_rows(self):
        path = self.root / 'out.txt'
        path.write_text('note\n| level | a | Type3 | persons |\n| central | 0.7 | 0.0837 (8.37%) | 628 |\n'
                        '| low(home few) | 0.5 | 0.1165 (11.65%) | 874 |\n', encoding='utf-8')
        rates = type3_rates(path, {'central': 'central', 'home_low': 'low(home few)'})
        self.assertEqual(rates, {'central': 0.0837, 'home_low': 0.1165})
        with self.assertRaises(ValueError):
            type3_rates(path, {'home_high': 'high(home many)'})

    def test_household_size_apportions_towns_and_skips_missing_census_rows(self):
        path = self.root / 'towns.csv'
        with path.open('w', encoding='utf-8', newline='') as stream:
            writer = csv.writer(stream)
            writer.writerow(['TOWN', 'hh', 'persons', 'share'])
            writer.writerows([['a', '100', '300', '0.5'], ['b', '50', '100', '1.0'], ['c', '', '', '0.3']])
        sizes = household_size(path)
        self.assertEqual(sizes['towns'], 2)
        self.assertAlmostEqual(sizes['version_b'], (150 + 100) / (50 + 50))
        self.assertAlmostEqual(sizes['version_a'], 400 / 150)

    def test_rebuild_check_compares_with_the_evidence_row(self):
        path = self.root / 'cars.csv'
        with path.open('w', encoding='utf-8', newline='') as stream:
            writer = csv.writer(stream)
            writer.writerow(['area', 'size_label', 'nonowner_rate', 'households', 'nonowner', 'cars'])
            writer.writerow(['all', 'B', '0.039', '10', '1', '9'])
        totals = dict(households=10, non_owner_households=1, car_households=9)
        self.assertEqual(check_rebuild(path, 'all', 'B', 0.039, totals)['car_households'], 9)
        with self.assertRaises(ValueError):
            check_rebuild(path, 'all', 'B', 0.039, dict(totals, car_households=8))

    def test_pool_guard_needs_arrival_before_the_earliest_route_closure(self):
        closures = {'e2': 200, 'e3': 150}
        self.assertEqual(pool_hazard_clear(140, ['e1', 'e2', 'e3'], closures), (True, 150))
        self.assertEqual(pool_hazard_clear(150, ['e1', 'e2', 'e3'], closures), (False, 150))
        self.assertEqual(pool_hazard_clear(10_000, ['e1'], closures), (True, None))

    def test_start_closures_drop_rows_from_or_to_closed_ends(self):
        hazard = [dict(edge_id='h0', mode='passenger', closure_sec='0'),
                  dict(edge_id='h9', mode='passenger', closure_sec='900'),
                  dict(edge_id='p0', mode='pedestrian', closure_sec='0'),
                  dict(edge_id='hn', mode='passenger', closure_sec='')]
        admin = [dict(version='wide', section='R1', edge_id='a0', mode='passenger', closure_sec='0'),
                 dict(version='narrow', section='R1', edge_id='n0', mode='passenger', closure_sec='0'),
                 dict(version='wide', section='R3', edge_id='a6', mode='passenger', closure_sec='600')]
        closed = start_closed_edges(hazard, admin, 'wide')
        self.assertEqual(closed, {'h0': 'hazard', 'a0': 'admin:R1'})
        rows = [dict(entry_edge='h0', exit_edge='x', count=3), dict(entry_edge='y', exit_edge='a0', count=2),
                dict(entry_edge='y', exit_edge='h9', count=5)]
        kept, dropped = split_background(rows, closed)
        self.assertEqual([r['count'] for r in kept], [5])
        self.assertEqual([r['reason'] for r in dropped], ['entry_closed_at_start', 'exit_closed_at_start'])


def frame(time, kind, lane, speed, distance, actor):
    return dict(time_sec=time, phase='after_step_before_control', actor_id=actor, kind=kind, lane_id=lane,
                speed_mps=speed, decel_mps2='4.5', emergency_decel_mps2='9.0', distance_m=distance,
                observation_kind='onroad')


# Recorded native frames of smoke sm11_N07-HH (private car) and sm11_N04 (background car), draft11.
CAR = 'scen_c_mesh_5439072914_0066'
CAR_LINE = (f"Warning: Vehicle '{CAR}' performs emergency braking on lane ':9000000000001_0_0' "
            "with decel=9.00, wished=4.50, severity=1.00, time=1135.00.")
CAR_FRAMES = [frame('1134.5', 'car', ':9000000000002_0_0', '3.60302285230937', '4437.591167720244', CAR),
              frame('1135.0', 'car', ':9000000000001_0_0', '4.90302285230937', '4440.042679146398', CAR),
              frame('1135.5', 'car', ':9000000000001_0_0', '0.40302285230936974', '4440.244190572553', CAR)]
BG = 'background_81_4'
BG_LINE = (f"Warning: Vehicle '{BG}' performs emergency braking on lane ':2087802417_9_0' "
           "with decel=9.00, wished=4.50, severity=1.00, time=1075.00.")
BG_FRAMES = [frame('1074.5', 'background', '11526#2_1', '6.889892744761968', '108.85527037211314', BG),
             frame('1075.0', 'background', ':2087802417_9_0', '8.079444933014063', '112.89499283862017', BG),
             frame('1075.5', 'background', ':2087802417_12_0', '3.579444933014063', '114.6847153051272', BG)]
SETTINGS = {'numerical_eps': 0.001, 'warning_threshold': 1.0, 'source_commit': 'fa7df22d7f1c4ae245192ecc32410a49f1ffb2a3'}


class BrakingRule(unittest.TestCase):
    """JD-20261213-v2-braking-rule: v1's native_emergency_braking_with_observed_limit, unchanged."""

    def test_matching_frames_are_classified(self):
        classified, unclassified = classify_native_log(CAR_LINE + '\n', {CAR: CAR_FRAMES}, 0.5, SETTINGS, True)
        self.assertEqual(unclassified, [])
        self.assertEqual(classified[0]['classification'], 'native_emergency_braking_with_observed_limit')
        self.assertEqual(classified[0]['consistency']['status'], 'DIAGNOSTIC_MATCH')
        self.assertIs(classified[0]['safety_or_unique_cause_proved'], False)
        self.assertEqual(braking_frame_times(CAR_LINE, 0.5)[CAR], {1134.5, 1135.0, 1135.5})

    def test_mismatching_or_unbound_warnings_stay_unclassified(self):
        slower = [dict(f) for f in CAR_FRAMES]
        slower[2]['speed_mps'] = '1.40302285230937'   # 7 m/s2: not the printed 9.00
        cases = [({CAR: slower}, SETTINGS, True), ({CAR: CAR_FRAMES[:2]}, SETTINGS, True),
                 ({CAR: CAR_FRAMES}, None, True), ({CAR: CAR_FRAMES}, SETTINGS, False)]
        for frames, settings, audit in cases:
            classified, unclassified = classify_native_log(CAR_LINE, frames, 0.5, settings, audit)
            self.assertEqual((classified, unclassified), ([], [CAR_LINE]))
        # The same line twice is not classified (v1: the line occurs once).
        self.assertEqual(classify_native_log(CAR_LINE + '\n' + CAR_LINE, {CAR: CAR_FRAMES}, 0.5, SETTINGS, True)[1],
                         [CAR_LINE, CAR_LINE])

    def test_v1_receipt_alone_still_rejects_background_frames(self):
        # The v1 function is unchanged: it admits only 'car' and 'drt' frames.
        self.assertIsNone(native_braking_receipt(BG_LINE, BG_FRAMES, 0.5, SETTINGS))

    def test_other_native_lines_are_never_classified(self):
        line = "Warning: Vehicle 'x' performs emergency stop on lane 'e_0'."
        self.assertEqual(classify_native_log(line, {}, 0.5, SETTINGS, True), ([], [line]))


class BackgroundBraking(unittest.TestCase):
    """JD-20261213-v2-braking-background-adopted: background cars under v1's physical conditions."""

    def test_matching_background_frames_are_classified(self):
        classified, unclassified = classify_native_log(BG_LINE, {BG: BG_FRAMES}, 0.5, SETTINGS, True)
        self.assertEqual(unclassified, [])
        receipt = classified[0]
        self.assertEqual(receipt['consistency']['status'], 'DIAGNOSTIC_MATCH')
        self.assertIs(receipt['safety_or_unique_cause_proved'], False)
        self.assertEqual(receipt['actor_kind'], 'background')
        self.assertEqual({row['kind'] for row in receipt['evidence']}, {'background'})
        self.assertEqual(BG_FRAMES[0]['kind'], 'background')   # recorded frames are not mutated

    def test_mismatching_short_duplicated_or_unbound_background_warnings_stay_unclassified(self):
        slower = [dict(f) for f in BG_FRAMES]
        slower[2]['speed_mps'] = '4.579444933014063'   # 7 m/s2: not the printed 9.00
        mixed = [dict(f) for f in BG_FRAMES]
        mixed[0]['kind'] = 'person'
        cases = [({BG: slower}, SETTINGS, True), ({BG: BG_FRAMES[:2]}, SETTINGS, True),
                 ({BG: BG_FRAMES}, None, True), ({BG: BG_FRAMES}, SETTINGS, False), ({BG: mixed}, SETTINGS, True)]
        for frames, settings, audit in cases:
            self.assertEqual(classify_native_log(BG_LINE, frames, 0.5, settings, audit), ([], [BG_LINE]))
        self.assertEqual(classify_native_log(BG_LINE + '\n' + BG_LINE, {BG: BG_FRAMES}, 0.5, SETTINGS, True)[1],
                         [BG_LINE, BG_LINE])


def stop_records(reason='route_cut', status='driving', kind='onroad', stop_state='0', road='e1', scheduled=1200.0,
                 removals=1):
    """Synthetic v2 events and removal observation for one car removed at 1200 s."""
    events = [dict(event='closure_applied', time_sec=1200.0, edge_id='e1', mode='passenger',
                   scheduled_sec=scheduled)]
    events += [dict(event='actor_removed', time_sec=1200.0, actor_id='car1', mode='passenger', reason=reason)
               for _ in range(removals)]
    observation = dict(time_sec='1200.0', road_id=road, observation_kind=kind, reentry_source_edge='',
                       status=status, stop_state=stop_state)
    return stop_warning_evidence(events, {'car1': observation})


SKIP_LINE = "Warning: Vehicle 'car1' skips stop on lane 'e1_0' time=1200.00."
ABORT_LINE = "Warning: Vehicle 'car1' aborts stop."


class StopWarningRule(unittest.TestCase):
    """V2 amendment 2: v1's skip/abort-stop branch of `audit_native_logs`, conditions unchanged."""

    def test_skip_matching_removal_and_closure_is_classified(self):
        classified, unclassified = classify_native_log(SKIP_LINE, {}, 0.5, None, True, stop_records())
        self.assertEqual(unclassified, [])
        self.assertEqual((classified[0]['actor'], classified[0]['closure_native_sec'],
                          classified[0]['removal_control_sec']), ('car1', 1200.0, 1200.0))

    def test_skip_without_matching_evidence_stays_unclassified(self):
        cases = [stop_records(reason='walk_limit'), stop_records(scheduled=1800.0),
                 stop_warning_evidence([], {})]
        for evidence in cases:
            self.assertEqual(classify_native_log(SKIP_LINE, {}, 0.5, None, True, evidence), ([], [SKIP_LINE]))
        other_time = SKIP_LINE.replace('1200.00', '1199.50')
        self.assertEqual(classify_native_log(other_time, {}, 0.5, None, True, stop_records())[1], [other_time])
        # No evidence passed: unchanged behaviour (unclassified).
        self.assertEqual(classify_native_log(SKIP_LINE, {}, 0.5, None, True), ([], [SKIP_LINE]))

    def test_one_stop_warning_per_removed_actor(self):
        classified, unclassified = classify_native_log(SKIP_LINE + '\n' + ABORT_LINE, {}, 0.5, None, True,
                                                       stop_records(status='boarding'))
        self.assertEqual((len(classified), unclassified), (1, [ABORT_LINE]))

    def test_abort_while_boarding_is_classified_without_parked_proof(self):
        classified, unclassified = classify_native_log(ABORT_LINE, {}, 0.5, None, True,
                                                       stop_records(status='boarding'))
        self.assertEqual(unclassified, [])
        self.assertNotIn('classification', classified[0])

    def test_parked_abort_needs_v1_current_closure_proof(self):
        evidence = stop_records(reason='initial_or_current_closed', kind='parked', stop_state='1')
        classified, unclassified = classify_native_log(ABORT_LINE, {}, 0.5, None, True, evidence)
        self.assertEqual(unclassified, [])
        self.assertEqual(classified[0]['classification'], 'parked_stop_current_closure_abort')
        for bad in (stop_records(reason='route_cut', kind='parked', stop_state='1'),
                    stop_records(reason='initial_or_current_closed', kind='onroad', stop_state='1'),
                    stop_records(reason='initial_or_current_closed', kind='parked', stop_state='2'),
                    stop_records(reason='initial_or_current_closed', kind='parked', stop_state='1', removals=2)):
            self.assertEqual(classify_native_log(ABORT_LINE, {}, 0.5, None, True, bad), ([], [ABORT_LINE]))

    def test_braking_rule_unchanged_with_stop_evidence(self):
        classified, unclassified = classify_native_log(CAR_LINE, {CAR: CAR_FRAMES}, 0.5, SETTINGS, True,
                                                       stop_records())
        self.assertEqual((len(classified), unclassified), (1, []))
        self.assertEqual(classified[0]['classification'], 'native_emergency_braking_with_observed_limit')
        self.assertEqual(classify_native_log(CAR_LINE, {CAR: CAR_FRAMES}, 0.5, SETTINGS, False, stop_records()),
                         ([], [CAR_LINE]))


def walk_records(depart=9.46, arrival=33.03, at=3599.5):
    """Synthetic v2 walk reroute shaped like run c024: arrival 33.03 m on a 16.71 m edge."""
    snap = dict(edge_id='b', lane_position_m=depart, xy=[1.0, 2.0], stage_arrival_pos_m=arrival)
    before = dict(snap, stage_edges=['a', 'b', 'c'], stage_length_m=50.0)
    middle = dict(snap, stage_edges=['b', 'c'], stage_length_m=40.0)
    after = dict(snap, stage_edges=['b', 'd'], stage_length_m=30.0)
    common = dict(stage_index=1, requested_depart_pos_m=depart, requested_arrival_pos_m=arrival)
    receipts = [dict(common, purpose='old_remaining', requested_edges=['b', 'c'], before=before, after=middle),
                dict(common, purpose='new_route', requested_edges=['b', 'd'], before=dict(middle), after=after)]
    plan = dict(event='walk_plan', stage='reroute', person_id='p1', time_sec=at, route=['b', 'd'],
                depart_pos=depart, arrival_pos=arrival, old_remaining_m=40.0, sumo_plan_length_m=30.0,
                replacement_receipts=receipts)
    events = [dict(event='walk_departure', person_id='p1', time_sec=100.0, route=['a', 'b', 'c']), plan,
              dict(event='walk_reroute', person_id='p1', time_sec=at, route=['b', 'd'])]
    rows = {('p1', at): dict(time_sec=str(at), road_id='b', lane_position_m=str(depart), x='1.0', y='2.0')}
    return events, rows


WALK_LINE = "Warning: Invalid departPos 33.03 given for person 'p1' walking from edge 'b'. Using edge end instead."
LENGTHS = {'a': 20.0, 'b': 16.71, 'c': 20.0, 'd': 20.0}


class WalkConstructorRule(unittest.TestCase):
    """V2 amendment 2 (案B): v1's native_walking_stage_constructor rule and multiset check."""

    def expected(self, events=None, rows=None, lengths=LENGTHS):
        default_events, default_rows = walk_records()
        return walk_constructor_expectations(events or default_events, default_rows if rows is None else rows,
                                             lengths)

    def test_c024_shape_is_predicted_and_classified(self):
        expected = self.expected()
        self.assertEqual([p['evidence']['purpose'] for p in expected['p1', 'b', '33.03']],
                         ['old_remaining', 'new_route'])
        text = WALK_LINE + '\n' + WALK_LINE
        classified, unclassified = classify_native_log(text, {}, 0.5, None, True, walk_expected=expected)
        self.assertEqual(unclassified, [])
        self.assertEqual([c['classification'] for c in classified], ['native_walking_stage_constructor'] * 2)
        self.assertTrue(walk_constructor_multiset(text, expected))

    def test_wrong_line_count_stays_unclassified_and_fails_multiset(self):
        expected = self.expected()
        for text in (WALK_LINE, '\n'.join([WALK_LINE] * 3)):
            classified, unclassified = classify_native_log(text, {}, 0.5, None, True, walk_expected=expected)
            self.assertEqual(classified, [])
            self.assertEqual(len(unclassified), text.count('\n') + 1)
            self.assertFalse(walk_constructor_multiset(text, expected))

    def test_wrong_purpose_order_or_different_times_stay_unclassified(self):
        proof = self.expected()['p1', 'b', '33.03']
        swapped = {('p1', 'b', '33.03'): [proof[1], proof[0]]}
        split = {('p1', 'b', '33.03'): [proof[0], dict(proof[1], time_sec=5099.5)]}
        text = WALK_LINE + '\n' + WALK_LINE
        for expected in (swapped, split):
            self.assertEqual(classify_native_log(text, {}, 0.5, None, True, walk_expected=expected),
                             ([], [WALK_LINE, WALK_LINE]))

    def test_predicted_but_missing_fails_multiset(self):
        self.assertFalse(walk_constructor_multiset('', self.expected()))
        self.assertTrue(walk_constructor_multiset('', {}))

    def test_unpredicted_warning_fails(self):
        text = WALK_LINE + '\n' + WALK_LINE
        events, rows = walk_records()
        bad_xy = {k: dict(v, x='1.5') for k, v in rows.items()}
        swapped_events, _ = walk_records()
        receipts = swapped_events[1]['replacement_receipts']
        receipts[0]['purpose'], receipts[1]['purpose'] = 'new_route', 'old_remaining'
        cases = [self.expected(lengths=dict(LENGTHS, b=40.0)),   # arrival does not exceed the edge
                 self.expected(rows={}),                          # no same-time actor row
                 self.expected(rows=bad_xy),                      # v1 contract false
                 self.expected(events=events[1:]),                # old route cannot be rebuilt
                 self.expected(events=swapped_events),            # v1 contract false (purpose order)
                 self.expected(lengths={})]                       # edge missing from the net
        for expected in cases:
            self.assertEqual(expected, {})
            self.assertEqual(classify_native_log(text, {}, 0.5, None, True, walk_expected=expected),
                             ([], [WALK_LINE, WALK_LINE]))
            self.assertFalse(walk_constructor_multiset(text, expected))

    def test_old_route_is_the_last_departure_or_reroute_route(self):
        events, rows = walk_records()
        earlier = dict(event='walk_reroute', person_id='p1', time_sec=200.0, route=['x', 'b'])
        self.assertEqual(self.expected(events=[events[0], earlier] + events[1:]), {})
        again = dict(event='walk_reroute', person_id='p1', time_sec=300.0, route=['a', 'b', 'c'])
        self.assertEqual(len(self.expected(events=[events[0], earlier, again] + events[1:])['p1', 'b', '33.03']), 2)


if __name__ == '__main__':
    unittest.main()
