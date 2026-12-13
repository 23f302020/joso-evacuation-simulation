"""Evidence tables (2026-12-12 adoption) and routeSampler conservation, on synthetic rows."""
import csv
from pathlib import Path
import tempfile
import unittest

from scripts.jdrt_v2_background import conserved, geh, sampler_fit_passes
from scripts.jdrt_v2_evidence import (
    admin_closure_table, clock_sec, departure_tables, foot_position, sector, start_clock, stop_dwell,
)
from scripts.jdrt_v2_validate import audit_exit_targets
from scripts.jdrt_v2_policy import departure


def write(path, header, rows):
    with Path(path).open('w', encoding='utf-8', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(header)
        writer.writerows(rows)


class EvidenceTables(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())

    def test_clock_is_relative_to_registered_start(self):
        start = start_clock('2015-09-10T12:50:00+09:00')
        self.assertEqual(start, '12:50')
        self.assertEqual(clock_sec('12:50', start), 0)
        self.assertEqual(clock_sec('13:00', start), 600)
        self.assertEqual(clock_sec('18:50', start), 21600)
        self.assertEqual(clock_sec('12:00', start), -3000)

    def test_sector_wraps_through_north(self):
        sectors = {'N': [315, 45], 'E': [45, 135], 'S': [135, 225], 'W': [225, 315]}
        self.assertEqual(sector(5.0, sectors), 'N')
        self.assertEqual(sector(350.0, sectors), 'N')
        self.assertEqual(sector(45.0, sectors), 'E')
        self.assertEqual(sector(224.9, sectors), 'S')

    def test_stop_dwell_v1_first_plus_additional(self):
        spec = dict(additional_person_sec=10)
        self.assertEqual(stop_dwell(spec, 1, 300), 300)
        self.assertEqual(stop_dwell(spec, 3, 300), 320)
        with self.assertRaises(ValueError):
            stop_dwell(spec, 0, 300)

    def test_foot_position_is_one_metre_before_end(self):
        self.assertAlmostEqual(foot_position(16.22), 15.22)
        self.assertEqual(foot_position(0.5), 0.)

    def spec(self):
        write(self.root / 'zones.csv', ['origin_id', 'zone'], [['o1', 'Z'], ['o2', 'Z']])
        write(self.root / 'curves.csv', ['curve', 'version', 'denominator', 'V_end', '12:50', '13:00', '18:50'],
              [['Z', 'end', 'cond', '90', '10.0', '20.0', '50.0'], ['Z', 'end', 'raw', '90', '9', '19', '45'],
               ['Z', 'mid', 'cond', '90', '12.0', '25.0', '55.0'], ['Z', 'plot', 'cond', '90', '1', '2', '3']])
        write(self.root / 'apply.csv', ['curve_version', 'time_denominator', 'evac_missing', 'zone', 'evac_share'],
              [['end', 'cond', 'drop', 'Z', '75.0'], ['mid', 'cond', 'drop', 'Z', '75.0'],
               ['end', 'cond', 'as_nonevac', 'Z', '70.0']])
        return dict(zones=dict(source='zones.csv', column='zone'),
                    curves=dict(source='curves.csv', versions={'end': 'basis', 'mid': 'sensitivity'}),
                    denominator_and_missing_policy=dict(source='apply.csv', time_denominator='cond', evac_missing='drop'))

    def test_departure_curves_keep_pre_start_class(self):
        zones, curves = departure_tables(self.root, self.spec(), ['o1', 'o2'], 21600, '12:50')
        self.assertEqual([z['source_row'] for z in zones], [2, 3])
        end = [c for c in curves if c['version'] == 'end']
        self.assertEqual([c['time_sec'] for c in end], [-1, 0, 600, 21600])
        self.assertEqual({c['eventual_fraction'] for c in end}, {0.75})
        points = [[c['time_sec'], c['probability']] for c in end]
        self.assertEqual(departure(0.05, points, 0.75, 21600), ('evacuated_before_start', None))
        state, at = departure(0.1, points, 0.75, 21600)
        self.assertEqual(state, 'ready')
        self.assertTrue(0 < at <= 600)
        self.assertEqual(departure(0.5, points, 0.75, 21600), ('after_horizon', None))
        self.assertEqual(departure(0.8, points, 0.75, 21600), ('non_evacuee', None))
        self.assertEqual({c['version'] for c in curves}, {'end', 'mid'})

    def test_departure_zones_must_cover_origins(self):
        with self.assertRaises(ValueError):
            departure_tables(self.root, self.spec(), ['o1', 'o2', 'o3'], 21600, '12:50')

    def admin_spec(self):
        write(self.root / 'k7.csv', ['section', 'admin_sec', 'version', 'edge_id'],
              [['R1', '0', 'wide', 'a'], ['R3', '600', 'wide', 'b'], ['R3', '600', 'narrow', 'b'],
               ['R1', '0', 'narrow', 'c'], ['R3', '600', 'wide', 'm']])
        return dict(source='k7.csv', mode='passenger', versions={
            'wide': dict(version='wide', sections=['R1', 'R3']), 'narrow': dict(version='narrow', sections=['R1', 'R3']),
            'wide_without_1300': dict(version='wide', sections=['R1'])})

    def test_admin_versions_select_sections_and_drop_missing_edges(self):
        spec = self.admin_spec()
        graph = dict(nodes={'a': {}, 'b': {}, 'c': {}}, edges=[['b', 'b2', {}]])
        rows, dropped, sections = admin_closure_table(self.root, spec, graph, {'m': 'native_cell_or_terrain_missing'},
                                                      {'b': {'m'}})
        by = {name: sorted((r['edge_id'], r['closure_sec']) for r in rows if r['version'] == name) for name in spec['versions']}
        self.assertEqual(by['wide'], [('a', 0), ('b', 600)])
        self.assertEqual(by['narrow'], [('b', 600), ('c', 0)])
        self.assertEqual(by['wide_without_1300'], [('a', 0)])
        self.assertEqual([(d['version'], d['edge_id'], d['reason'], d['source_row']) for d in dropped],
                         [('wide', 'm', 'native_cell_or_terrain_missing', 6)])
        r3 = next(s for s in sections if (s['version'], s['section']) == ('wide', 'R3'))
        self.assertEqual((r3['listed'], r3['kept'], r3['dropped'], r3['listed_groups'], r3['kept_groups']), (2, 1, 1, 1, 1))

    def test_admin_section_without_frozen_edge_stops(self):
        spec = self.admin_spec()
        spec['versions']['wide']['sections'].append('R4')
        with self.assertRaises(ValueError):
            admin_closure_table(self.root, spec, dict(nodes={'a': {}, 'b': {}, 'c': {}}, edges=[]), {}, {})


class ExitTargets(unittest.TestCase):
    def event(self, target, reason, direction=None):
        return dict(event='terminal_reassigned', terminal_id=target, reason=reason, direction=direction)

    def test_feet_only_for_west_directional_exit(self):
        classes = {'e1': 'E', 'foot': 'W'}
        ok = [self.event('foot', 'directional_exit', 'W'), self.event('e1', 'directional_fallback_nearest', 'S'),
              self.event('e1', 'private_capacity_overflow')]
        self.assertTrue(audit_exit_targets(ok, {'e1'}, classes, {'foot'}))
        for bad in (self.event('foot', 'directional_fallback_nearest', 'S'),
                    self.event('foot', 'private_capacity_overflow'), self.event('foot', 'drt_capacity_overflow')):
            self.assertFalse(audit_exit_targets([bad], {'e1'}, classes, {'foot'}))

class SamplerConservation(unittest.TestCase):
    def summary(self, sampled, rows):
        return {'classes': {'small': dict(sampled_vehicles=sampled, row_total=rows)}}

    def test_rows_must_match_sampler_output(self):
        rows = [dict(class_id='small', count='20'), dict(class_id='small', count='10')]
        self.assertTrue(conserved(self.summary(30, 30), rows))
        self.assertFalse(conserved(self.summary(31, 30), rows))
        self.assertFalse(conserved(self.summary(30, 30), rows[:1]))
        self.assertFalse(conserved(self.summary(30, 30), rows + [dict(class_id='large', count='1')]))
        self.assertFalse(conserved({'classes': {}}, []))

    def test_geh_rule_counts_rows_within_limit(self):
        self.assertEqual(geh(0, 0), 0.)
        self.assertAlmostEqual(geh(100, 150), 4.472, places=3)
        spec = dict(geh_max=5, geh_share_min=0.85)
        fit = [dict(geh=1.0)] * 17 + [dict(geh=9.0)] * 3
        self.assertTrue(sampler_fit_passes({'classes': {'small': dict(fit=fit)}}, spec))
        self.assertFalse(sampler_fit_passes({'classes': {'small': dict(fit=fit[1:] + [dict(geh=9.0)])}}, spec))
        self.assertFalse(sampler_fit_passes({'classes': {'small': dict(fit=[])}}, spec))


if __name__ == '__main__':
    unittest.main()
