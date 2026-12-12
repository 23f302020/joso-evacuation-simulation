import unittest
from dataclasses import replace

from scripts.jdrt_v2_policy import (
    FacilityCapacity, Pickup, add_pickup, combine_type4, departure, execution_window, fleet_classes,
    merge_closures, outflow_exit, passenger_seats_bound, primary_outcome, priority_order, scale_background,
    scale_counts, timed_departures,
)


class OutcomeTests(unittest.TestCase):
    def test_pre_start_is_its_own_class_and_everything_else_is_left_behind(self):
        for status in ('admitted', 'boundary_exit', 'evacuated_before_start'):
            self.assertEqual(primary_outcome(status), status)
        for status in ('capacity_rejected', 'undeparted', 'time_limit', 'no_route', 'stranded_drt',
                       'pre_start_excluded'):
            self.assertEqual(primary_outcome(status), 'left_behind')


class ScalingTests(unittest.TestCase):
    def test_total_is_rounded_half_up_and_ties_follow_input_order(self):
        self.assertEqual(scale_counts([1, 1, 1], .5), [1, 1, 0])
        self.assertEqual(sum(scale_counts([3, 7, 11], .8)), 17)
        self.assertEqual(scale_counts([5, 0], 1), [5, 0])
        for counts, factor in (([1.5], .5), ([-1], .5), ([1], -.1)):
            with self.subTest(counts=counts, factor=factor), self.assertRaises(ValueError):
                scale_counts(counts, factor)

    def test_background_rows_are_scaled_within_each_hour_and_not_mutated(self):
        rows = [dict(hour_start_sec=0, count=3), dict(hour_start_sec=0, count=3), dict(hour_start_sec=3600, count=5)]
        scaled = scale_background(rows, .5)
        self.assertEqual([r['count'] for r in scaled], [2, 1, 3])
        self.assertEqual([r['registered_count'] for r in scaled], [3, 3, 5])
        self.assertEqual([r['count'] for r in rows], [3, 3, 5])


class ExecutionWindowTests(unittest.TestCase):
    def test_full_horizon_is_limited_to_fixture_and_legacy_replay(self):
        self.assertEqual(execution_window('fixture', False, False, 1800, 480), 480)
        self.assertEqual(execution_window('smoke', True, True, 1800, 21600), 21600)
        self.assertEqual(execution_window('smoke', False, False, 1800, 21600), 1800)
        for args in (('smoke', False, True, 1800, 21600), ('smoke', False, False, 21600, 21600),
                     ('smoke', True, False, 0, 21600), ('fixture', False, True, 1800, 480),
                     ('core', True, False, 1800, 21600)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                execution_window(*args)


class OutflowExitTests(unittest.TestCase):
    def test_direction_first_then_nearest_eligible_exit(self):
        searched = []

        def fallback():
            searched.append(True)
            return [(900, 'exit_b', ['b']), (300, 'exit_c', ['c'])]
        directional = [(500, 'exit_z', ['z']), (500, 'exit_a', ['a'])]
        self.assertEqual(outflow_exit(directional, fallback), ('exit_a', ['a'], 'directional_exit'))
        self.assertEqual(searched, [])  # no fallback search when the direction has an open exit
        self.assertEqual(outflow_exit([], fallback), ('exit_c', ['c'], 'directional_fallback_nearest'))
        self.assertEqual(outflow_exit([], list), ('', [], 'no_eligible_exit'))


class FleetTests(unittest.TestCase):
    def test_mixed_fleet_closes_and_seats_assume_driver_while_open(self):
        mix = {'7': {'wagon': 3, 'sedan': 4}, '5': {'wagon': 3, 'sedan': 3}}
        self.assertEqual(fleet_classes(mix, 7), ['wagon'] * 3 + ['sedan'] * 4)
        self.assertEqual(fleet_classes(mix, 0), [])
        with self.assertRaises(ValueError):
            fleet_classes(mix, 5)
        classes = {'wagon': {'seating_capacity': 9}, 'sedan': {'seating_capacity': 4}}
        self.assertEqual(passenger_seats_bound(classes, None), {'wagon': 8, 'sedan': 3})
        self.assertEqual(passenger_seats_bound(classes, False), {'wagon': 9, 'sedan': 4})


class PopulationTests(unittest.TestCase):
    def test_type4_swap_keeps_elderly_and_rejects_other_bases(self):
        base = [dict(origin_id='o', total_pop=10, elderly_pop=4, type2_car_elderly_pop=3, type4_no_car_elderly_pop=1,
                     type1_car_non_elderly_pop=5, type3_no_car_non_elderly_pop=1)]
        other = [dict(base[0], type2_car_elderly_pop=2, type4_no_car_elderly_pop=2, type3_no_car_non_elderly_pop=0)]
        combined = combine_type4(base, other)
        self.assertEqual((combined[0]['type2_car_elderly_pop'], combined[0]['type4_no_car_elderly_pop'],
                          combined[0]['type3_no_car_non_elderly_pop']), (2, 2, 1))
        self.assertEqual(base[0]['type4_no_car_elderly_pop'], 1)
        for bad in ([dict(other[0], elderly_pop=5)], [dict(other[0], origin_id='x')], other * 2):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                combine_type4(base, bad)


class DepartureTests(unittest.TestCase):
    def setUp(self):
        self.curve = [(-60, .1), (0, .25), (60, .5)]

    def test_before_start_and_horizon_boundary(self):
        base = dict(curve=self.curve, eventual_fraction=.8, horizon=60)
        cutoff = self.curve[1][1] * base['eventual_fraction']
        self.assertEqual(departure(cutoff / 2, **base)[0], 'evacuated_before_start')
        self.assertEqual(departure(cutoff, **base), ('ready', 0))
        self.assertEqual(departure(.5 * .8, **base), ('ready', 60))
        self.assertEqual(departure(.6, **base)[0], 'after_horizon')
        self.assertEqual(departure(.9, **base)[0], 'non_evacuee')

    def test_curve_requires_order_and_bounded_probability(self):
        for curve in ([(0, .5), (0, .7)], [(0, .5), (60, .4)], [(0, .5), (60, 1.1)]):
            with self.subTest(curve=curve), self.assertRaises(ValueError):
                departure(.3, curve, .8, 60)


class TrafficTests(unittest.TestCase):
    def test_closures_keep_earliest_by_mode(self):
        flood = {('a', 'passenger'): 15, ('a', 'pedestrian'): 10}
        authority = {('a', 'passenger'): -30, ('b', 'passenger'): 4}
        self.assertEqual(merge_closures(flood, authority), {
            ('a', 'passenger'): 0, ('a', 'pedestrian'): 10, ('b', 'passenger'): 4,
        })

    def test_partial_hours_keep_full_hour_spacing_without_inflation(self):
        count, start, hour = 6, 1500, 3600
        complete = timed_departures(count, hour, 0, hour)
        clipped = timed_departures(count, hour, start, hour)
        self.assertEqual(clipped, [t for t in complete if start <= t < hour])
        self.assertEqual(len(complete), count)


class CapacityAndDispatchTests(unittest.TestCase):
    def test_reserved_seats_protect_whole_crew_and_are_released(self):
        initial, total, crew = 1, 4, ('a', 'b')
        book = FacilityCapacity({'s': total}, {'s': initial})
        self.assertTrue(book.reserve('car', 's', crew))
        self.assertFalse(book.reserve('other', 's', ('c', 'd')))
        self.assertTrue(book.reserve('walker', 's', ('e',)))
        self.assertFalse(book.reserve('failed', 's', ('f',)))
        book.release('car')
        self.assertTrue(book.reserve('other', 's', ('c', 'd')))
        book.admit('other', 's', ('c', 'd'))
        self.assertEqual(book.occupied['s'], initial + len(crew))
        with self.assertRaises(ValueError):
            book.admit('other', 's', ('c', 'd'))

    def test_type4_tier_is_lexicographic(self):
        rows = [dict(person_id='a', vehicle_id='v', vulnerability=0, score=100),
                dict(person_id='b', vehicle_id='v', vulnerability=1, score=1)]
        self.assertEqual(priority_order(rows, True)[0]['person_id'], 'b')
        self.assertEqual(priority_order(rows, False)[0]['person_id'], 'a')

    def test_pool_requires_shared_terminal_and_strict_individual_deadlines(self):
        base = Pickup('a', 's', 8, 10)
        second = Pickup('b', 's', 14, 15)
        self.assertEqual(add_pickup([base], second, 2, 25, 25), [base, second])
        for invalid in (replace(second, deadline=14), replace(second, terminal_id='other'),
                        replace(second, person_id=base.person_id)):
            self.assertIsNone(add_pickup([base], invalid, 2, 25, 25))
        self.assertIsNone(add_pickup([base], second, 1, 25, 25))
        self.assertIsNone(add_pickup([base], second, 2, 26, 25))
