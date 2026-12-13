"""JD-20261213-v2-five-adopted: Type3 table, household size, pooling hazard guard, start closures."""
import csv
from pathlib import Path
import tempfile
import unittest

from scripts.jdrt_v2_evidence import split_background, start_closed_edges
from scripts.jdrt_v2_policy import pool_hazard_clear
from scripts.jdrt_v2_population import check_rebuild, household_size, type3_rates
from scripts.jdrt_realtime_choice_validate import native_braking_receipt
from scripts.jdrt_v2_validate import braking_frame_times, classify_native_log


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


if __name__ == '__main__':
    unittest.main()
