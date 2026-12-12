import unittest
from dataclasses import replace

from scripts.jdrt_v2_policy import (
    FacilityCapacity, Pickup, add_pickup, departure, merge_closures,
    priority_order, timed_departures,
)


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
