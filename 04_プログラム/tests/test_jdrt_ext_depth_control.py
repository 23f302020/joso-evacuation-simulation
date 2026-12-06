import csv
from pathlib import Path
import sys
import tempfile
import unittest


PROJECT = Path(__file__).resolve().parents[1]
VENV_PROJECT = Path(sys.executable).resolve().parents[2]
sys.path.insert(0, str(PROJECT))
if (VENV_PROJECT / 'scripts/jdrt_choice_policy.py').is_file():
    sys.path.append(str(VENV_PROJECT))

import scripts

STAGING = Path(__file__).resolve().parent
if (STAGING / 'jdrt_ext_depth_control.py').is_file():
    scripts.__path__.append(str(STAGING))
else:
    STAGING = None

from scripts.jdrt_ext_depth_control import (
    WALK_DEPTH_SPEED_CONTRACT, WalkSpeedCapError, tick_reference_edge,
    verify_walk_depth_speed, walk_speed_cap_event, walking_cap,
    hold_internal_tick_cap, tick_walk_cap,
)
from scripts.jdrt_ext_depth_speed import DepthSeries, limit_depth_m, speed_factor


def depth_settings():
    return {'model': 'asai_2009_still_water', 'edge_depth_series': 'edge_depth_series.csv',
            'person_types': ['type3', 'type4']}


def write_depths(path, **depths):
    with path.open('w', encoding='utf-8', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(['edge_id', 'mode', *(f't{sec}' for sec in range(0, 21601, 300))])
        for edge, (initial, later) in depths.items():
            writer.writerow([edge, 'pedestrian', initial, *([later] * 72)])


class WalkingControlTest(unittest.TestCase):
    def setUp(self):
        stream = self.enterContext(tempfile.NamedTemporaryFile(dir=STAGING, delete_on_close=False))
        stream.close()
        path = Path(stream.name)
        write_depths(path, a=(0, 0.2), b=(0.4, limit_depth_m()), c=(0.7, 0.7))
        self.depths = DepthSeries(path)

    def test_initial_and_reroute_share_the_cap_calculation(self):
        for registered in (1.0, 0.58):
            with self.subTest(registered=registered):
                self.assertEqual(walking_cap(self.depths, 'a', 0, registered, set()), (0, registered))
                depth, cap = walking_cap(self.depths, 'a', 300, registered, set())
                self.assertEqual(depth, 0.2)
                self.assertAlmostEqual(cap, registered * speed_factor(0.2))
                depth, cap = walking_cap(self.depths, 'b', 299.5, registered, set())
                self.assertEqual(depth, 0.4)
                self.assertAlmostEqual(cap, registered * speed_factor(0.4))

    def test_r2_grid_edge_and_internal_edges(self):
        self.assertIsNone(tick_reference_edge('a', 'b', 'a', 0, 299.5))
        self.assertEqual(tick_reference_edge('a', 'b', 'a', 0, 300), 'a')
        self.assertEqual(tick_reference_edge('b', 'a', 'a', 300, 300.5), 'b')
        self.assertIsNone(tick_reference_edge(':int', 'a', 'a', 0, 299.5))
        self.assertEqual(tick_reference_edge(':int', 'a', 'a', 0, 300), 'a')
        self.assertEqual(tick_reference_edge(':int', 'b', 'a', 0, 299.5), 'b')
        for road in ('', ':int'):
            with self.subTest(road=road), self.assertRaises(WalkSpeedCapError):
                tick_reference_edge(road, '', 'a', 0, 300)

    def test_junction_behind_closed_or_limit_edge_holds_the_previous_cap(self):
        prior = {'time_sec': 0, 'edge_id': 'a'}
        # On a junction the parent treats a closed previous edge as clear: hold, do not raise.
        self.assertTrue(hold_internal_tick_cap(self.depths, ':j', 'a', 300, {'a'}))
        self.assertTrue(hold_internal_tick_cap(self.depths, ':j', 'b', 300, set()))
        self.assertFalse(hold_internal_tick_cap(self.depths, ':j', 'a', 300, set()))
        self.assertFalse(hold_internal_tick_cap(self.depths, 'a', 'a', 300, {'a'}))
        self.assertIsNone(tick_walk_cap(self.depths, ':j', 'a', prior, 300, 0.58, {'a'}))
        self.assertIsNone(tick_walk_cap(self.depths, ':j', 'b', prior, 300, 0.58, set()))
        # Holding must not hide a missing or closed external road: R4 still applies.
        with self.assertRaises(WalkSpeedCapError):
            tick_walk_cap(self.depths, 'a', 'a', prior, 300, 0.58, {'a'})
        with self.assertRaises(WalkSpeedCapError):
            tick_walk_cap(self.depths, 'b', 'b', prior, 300, 0.58, set())
        with self.assertRaises(WalkSpeedCapError):
            tick_walk_cap(self.depths, ':j', 'a', None, 300, 0.58, set())
        edge, depth, cap = tick_walk_cap(self.depths, ':j', 'a', prior, 300, 0.58, set())
        self.assertEqual((edge, depth), ('a', 0.2))
        self.assertAlmostEqual(cap, 0.58 * speed_factor(0.2))

    def test_r4_limit_and_already_closed_before_the_grid(self):
        for edge, time, closed in [('b', 300, set()), ('c', 0, set()), ('b', 299.5, {'b'}),
                                   ('missing', 0, set()), (':int', 0, set())]:
            with self.subTest(edge=edge, time=time), self.assertRaises(WalkSpeedCapError):
                walking_cap(self.depths, edge, time, 0.58, closed)

    def test_event(self):
        self.assertEqual(walk_speed_cap_event(300, 'p', 'b', 0.2, 0.58, 0.36, 'tick'), {
            'time_sec': 300, 'event': 'walk_speed_cap', 'person_id': 'p', 'edge_id': 'b',
            'depth_m': 0.2, 'registered_mps': 0.58, 'cap_mps': 0.36, 'trigger': 'tick',
        })


class SettingsTest(unittest.TestCase):
    def test_registered_model_and_supported_type_lists(self):
        self.assertEqual(WALK_DEPTH_SPEED_CONTRACT, {'model': str, 'edge_depth_series': str, 'person_types': list})
        for person_types in (['type3', 'type4'], ['type4', 'type3'], ['type4']):
            settings = dict(depth_settings(), person_types=person_types)
            self.assertEqual(verify_walk_depth_speed({'population': {'walk_depth_speed': settings}}), settings)

    def test_invalid_settings(self):
        for config in ({}, {'population': []}, {'population': {}}):
            with self.subTest(config=config), self.assertRaises(ValueError):
                verify_walk_depth_speed(config)
        for key, values in {
            'model': [False, 'other'],
            'edge_depth_series': [False, '../edge_depth_series.csv'],
            'person_types': [('type4',), [], [4], ['type3'], ['type4', 'type4'], ['type4', 'car']],
        }.items():
            missing_key = depth_settings()
            del missing_key[key]
            for settings in [missing_key, *(dict(depth_settings(), **{key: value}) for value in values)]:
                with self.subTest(settings=settings), self.assertRaises(ValueError):
                    verify_walk_depth_speed({'population': {'walk_depth_speed': settings}})
        with self.assertRaises(ValueError):
            verify_walk_depth_speed({'population': {'walk_depth_speed': dict(depth_settings(), extra=True)}})
