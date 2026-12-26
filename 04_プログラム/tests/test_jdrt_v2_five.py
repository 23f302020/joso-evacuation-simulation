"""JD-20261213-v2-five-adopted: Type3 table, household size, pooling hazard guard, start closures."""
import csv
from pathlib import Path
import tempfile
import unittest

from scripts.jdrt_v2_evidence import split_background, start_closed_edges
from scripts.jdrt_v2_policy import pool_hazard_clear
from scripts.jdrt_v2_population import check_rebuild, household_size, type3_rates
from scripts.jdrt_realtime_choice_validate import native_braking_receipt
from scripts.jdrt_v2_validate import (braking_frame_times, classify_closure_stops, classify_native_log,
                                      lane_network, stop_warning_evidence,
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



# Cell 72 (v2s1226d072, C0_seed7): recorded values of the vehicle, reported by the school PC on 2026-12-27.
STOPPED = 'background_772_2'
STOP_BRAKING = (f"Warning: Vehicle '{STOPPED}' performs emergency braking on lane ':9000000005960_2_0' "
                "with decel=9.00, wished=4.50, severity=1.00, time=599.50.")
STOP_LINE = (f"Warning: Vehicle '{STOPPED}' performs emergency stop at the end of lane '6657#4_1' because there is "
             "no connection to the next edge (decel=-12.40, offset=1.33), time=599.50.")
STOP_NETWORK = """<net>
<edge id=":9000000005960_2" function="internal"><lane id=":9000000005960_2_0" index="0" length="2.26"/></edge>
<edge id="6657#3"><lane id="6657#3_1" index="1" length="5.00"/></edge>
<edge id="6657#4"><lane id="6657#4_1" index="1" length="0.20"/></edge>
<edge id="1458#0"><lane id="1458#0_1" index="1" length="50.00"/></edge>
<connection from="6657#3" to="6657#4" fromLane="1" toLane="1" via=":9000000005960_2_0" dir="s" state="M"/>
<connection from="6657#4" to="1458#0" fromLane="1" toLane="1" via=":1429490858_15_0" dir="r" state="m"/>
<connection from=":9000000005960_2" to="6657#4" fromLane="0" toLane="1" dir="s" state="M"/>
</net>"""


def stop_frames(**changes):
    """The three frames; `changes` maps '<frame>__<field>' to another value."""
    rows = [('599.0', '6657#3_1', '1.808', '6.945', '1270.927740146758', '0'),
            ('599.5', ':9000000005960_2_0', '2.0880026467577766', '7.900525', '1274.878002646758', '0'),
            ('600.0', '6657#4_1', '0.2', '0.0', '1275.2500000000002', '1')]
    result = [dict(frame(at, 'background', lane, speed, distance, STOPPED), lane_position_m=position, route_index=index,
                   route_version='0') for at, lane, position, speed, distance, index in rows]
    for name, value in changes.items():
        row, _, field = name.partition('__')
        result[int(row[1:])][field] = value
    return result


def stop_events(closed='1458#0', closed_at=599.5, mode='passenger', after='reroute', after_at=600.0,
                new_route=('6657#4', '1460#0'), reason='route_cut'):
    events = [dict(event='background_departure_requested', time_sec=400.0, vehicle_id=STOPPED,
                   route=['6657#3', '6657#4', '1458#0', 'x']),
              dict(event='closure_applied', time_sec=closed_at, edge_id=closed, mode=mode, scheduled_sec=600.0)]
    if after == 'reroute':
        events.append(dict(event='background_reroute', time_sec=after_at, vehicle_id=STOPPED, source_edge='6657#4',
                           route=list(new_route), requested_remaining_route=list(new_route), route_version=1))
    elif after == 'removed':
        events.append(dict(event='actor_removed', time_sec=after_at, actor_id=STOPPED, mode='passenger', reason=reason))
    return events


class ClosureStopRule(unittest.TestCase):
    """Technical amendment 5: an emergency stop passes only when the records show that a closure caused it."""

    def setUp(self):
        path = Path(tempfile.mkdtemp()) / 'net.xml'
        path.write_text(STOP_NETWORK, encoding='utf-8')
        self.network = lane_network(path)

    def classify(self, lines=(STOP_BRAKING, STOP_LINE), frames=None, events=None, settings=SETTINGS, network=None):
        frames = stop_frames() if frames is None else frames
        return classify_closure_stops(list(lines), '\n'.join(lines) + '\n', {STOPPED: frames}, 0.5, settings,
                                      stop_events() if events is None else events, *(network or self.network))

    def test_the_stop_of_cell_72_is_classified_with_its_proof(self):
        classified, unclassified = self.classify()
        self.assertEqual(unclassified, [])
        self.assertEqual([c['raw'] for c in classified], [STOP_BRAKING, STOP_LINE])
        proof = classified[1]
        self.assertEqual((proof['classification'], proof['closed_edge'], proof['after_stop'], proof['actor_kind']),
                         ('emergency_stop_caused_by_closure', '1458#0', 'background_reroute', 'background'))
        self.assertAlmostEqual(proof['remaining_m'], 0.3719973532, places=9)
        self.assertAlmostEqual(proof['overshoot_m'], 1.3282651468, places=9)
        self.assertAlmostEqual(proof['printed_decel_mps2'], -12.400525, places=9)
        self.assertEqual([row['speed_mps'] for row in proof['evidence']], ['6.945', '7.900525', '0.0'])  # as recorded

    def test_removal_right_after_the_stop_is_the_other_accepted_outcome(self):
        self.assertEqual(self.classify(events=stop_events(after='removed'))[1], [])

    def test_the_earlier_rules_still_leave_both_lines(self):
        text = STOP_BRAKING + '\n' + STOP_LINE
        self.assertEqual(classify_native_log(text, {STOPPED: stop_frames()}, 0.5, SETTINGS, True),
                         ([], [STOP_BRAKING, STOP_LINE]))

    def test_any_missing_event_evidence_refuses_both_lines(self):
        other_vehicle = [dict(e, vehicle_id='y') if e['event'] == 'background_reroute' else e for e in stop_events()]
        for name, events in (
                ('another edge closed', stop_events(closed='x')), ('closed one step later', stop_events(closed_at=600.0)),
                ('closed earlier', stop_events(closed_at=599.0)), ('closed for walking', stop_events(mode='pedestrian')),
                ('closed twice', stop_events() + stop_events(closed_at=300.0)[1:2]), ('no closure', stop_events()[::2]),
                ('nothing after the stop', stop_events(after=None)), ('late reroute', stop_events(after_at=600.5)),
                ('reroute into the closure', stop_events(new_route=('6657#4', '1458#0'))),
                ('reroute of another vehicle', other_vehicle),
                ('removed for another reason', stop_events(after='removed', reason='initial_or_current_closed')),
                ('no route', stop_events()[1:])):
            with self.subTest(name):
                self.assertEqual(self.classify(events=events), ([], [STOP_BRAKING, STOP_LINE]))

    def test_any_other_motion_refuses_both_lines(self):
        for name, changes in (
                ('could have stopped', dict(f1__lane_position_m='0.2')),
                ('other overshoot', dict(f1__lane_position_m='2.1')), ('other speed', dict(f1__speed_mps='7.92')),
                ('still moving', dict(f2__speed_mps='0.1')), ('not at the lane end', dict(f2__lane_position_m='0.1')),
                ('other lane', dict(f2__lane_id='6657#4_2')), ('jumped', dict(f2__distance_m='1276.5782651467581')),
                ('missing frame time', dict(f0__time_sec='598.5')), ('parked', dict(f1__observation_kind='parked')),
                ('unknown limit', dict(f1__emergency_decel_mps2='')), ('limit changed', dict(f2__emergency_decel_mps2='8.0')),
                ('route changed', dict(f2__route_version='1')), ('other route position', dict(f2__route_index='2')),
                ('braking already', dict(f0__speed_mps='12.400525'))):
            with self.subTest(name):
                self.assertEqual(self.classify(frames=stop_frames(**changes)), ([], [STOP_BRAKING, STOP_LINE]))
        self.assertEqual(self.classify(frames=stop_frames()[:2])[0], [])
        self.assertEqual(self.classify(settings=None)[0], [])

    def test_the_two_lines_must_be_one_unrepeated_pair(self):
        other = STOP_BRAKING.replace(STOPPED, 'background_1_1')
        for lines in ([STOP_LINE], [STOP_BRAKING], [STOP_BRAKING, STOP_LINE, STOP_LINE], [other, STOP_LINE],
                      [STOP_BRAKING, STOP_BRAKING, STOP_LINE], [STOP_BRAKING.replace('599.50', '599.00'), STOP_LINE],
                      [STOP_BRAKING, STOP_LINE.replace('there is no connection to the next edge', 'of a red traffic light')],
                      [STOP_BRAKING, STOP_LINE.replace('offset=1.33', 'offset=1.34')],
                      [STOP_BRAKING, STOP_LINE.replace('decel=-12.40', 'decel=-12.41')],
                      [STOP_BRAKING.replace('decel=9.00', 'decel=8.99'), STOP_LINE]):
            with self.subTest(lines=lines):
                self.assertEqual(self.classify(lines=lines), ([], lines))
        unknown = 'Warning: something else.'
        self.assertEqual(self.classify(lines=[unknown, STOP_BRAKING, STOP_LINE])[1], [unknown])

    def test_a_connection_into_a_lane_closed_to_cars_in_the_network_does_not_count(self):
        for rule in ('disallow="bus passenger"', 'allow="pedestrian"'):
            path = Path(tempfile.mkdtemp()) / 'net.xml'
            path.write_text(STOP_NETWORK.replace('<lane id="1458#0_1"', f'<lane id="1458#0_1" {rule}'), encoding='utf-8')
            self.assertEqual(self.classify(network=lane_network(path)), ([], [STOP_BRAKING, STOP_LINE]))

    def test_the_distance_follows_the_route_through_the_network(self):
        lengths, links = self.network
        self.assertEqual(links['6657#3_1'], [(':9000000005960_2_0', '6657#4')])
        self.assertEqual(self.classify(network=(lengths, {})), ([], [STOP_BRAKING, STOP_LINE]))
        # The stop lane never led to the closed edge: the closure is not the cause.
        for other in ([], [(':1429490858_16_0', '1460#0')]):
            self.assertEqual(self.classify(network=(lengths, {**links, '6657#4_1': other})),
                             ([], [STOP_BRAKING, STOP_LINE]))
        # Two lane paths to the same lane end: the distance is not decided.
        twice = {**links, ':9000000005960_2_0': links[':9000000005960_2_0'] * 2}
        self.assertEqual(self.classify(network=(lengths, twice))[0], [])


if __name__ == '__main__':
    unittest.main()
