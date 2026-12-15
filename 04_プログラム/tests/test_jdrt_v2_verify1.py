"""JD-20261213-v2-verify1: per-town household size, Figure 40 sections, actor audit and toolchain guard."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from scripts.jdrt_v2_actor_audit import (TerminalPedestrianGate, arrival_tail_accepted, controller_arrival_ids,
                                         junction_of_internal_edge, v2_event)
from scripts.jdrt_v2_evidence import figure40_sites
from scripts.jdrt_v2_population import (allocate_households_by_town, check_crew_bound, city_household_size,
                                        own_town_households, town_household_targets)
from scripts.jdrt_v2_preflight import figure40_check, passing_reports
from scripts import jdrt_v2_validate


class Households(unittest.TestCase):
    def test_each_origin_uses_its_own_town_size_and_a_secret_town_has_none(self):
        rows = [dict(origin_id='a', KEY_CODE='1', total_pop='30'), dict(origin_id='b', KEY_CODE='2', total_pop='20'),
                dict(origin_id='c', KEY_CODE='3', total_pop='9')]
        households, totals = allocate_households_by_town(rows, 0.1, {'a': 3.0, 'b': 2.0, 'c': None})
        self.assertEqual([r['households'] for r in households], [10, 10, 0])
        self.assertEqual(totals['households'], 20)
        # Non-owner households follow households (2 of 20), not population.
        self.assertEqual([r['non_owner_households'] for r in households], [1, 1, 0])
        self.assertEqual(totals['car_households'], 18)

    def test_targets_are_read_from_the_hh_calc_output(self):
        text = ('===== all391: 起点391 =====\n  起点ごとに自分の町丁の平均人員で割った世帯数(確認用) 6,704\n'
                '===== dom151: 起点151 =====\n  起点ごとに自分の町丁の平均人員で割った世帯数(確認用) 3,929\n')
        path = Path(tempfile.mkdtemp()) / 'out.txt'
        path.write_text(text, encoding='utf-8')
        self.assertEqual(town_household_targets(path), {'all391': 6704, 'dom151': 3929})


class Node:
    def __init__(self, x):
        self.x = x

    def getCoord(self):
        return (self.x, 0.)


class Edge:
    def __init__(self, edge_id, x0, x1):
        self.id, self.start, self.end = edge_id, Node(x0), Node(x1)
        self.outgoing, self.incoming = [], []

    def getID(self):
        return self.id

    def getLength(self):
        return abs(self.end.x - self.start.x)

    def getShape(self):
        return [(self.start.x, 0.), (self.end.x, 0.)]

    def getFromNode(self):
        return self.start

    def getToNode(self):
        return self.end

    def getOutgoing(self):
        return self.outgoing

    def getIncoming(self):
        return self.incoming


class Net:
    def __init__(self, edges):
        self.edges = {e.id: e for e in edges}

    def hasEdge(self, edge_id):
        return edge_id in self.edges

    def getEdge(self, edge_id):
        return self.edges[edge_id]


def link(a, b):
    a.outgoing.append(b)
    b.incoming.append(a)


class Figure40Sections(unittest.TestCase):
    def test_dead_end_no_incoming_and_short_end_edges_are_excluded(self):
        up, short, main, after, dead, orphan = (Edge('up', -10, 0), Edge('short', 0, 0.2), Edge('main', 0.2, 100),
                                                Edge('after', 100, 200), Edge('dead', 200, 260), Edge('orphan', 300, 400))
        link(up, short), link(short, main), link(main, after), link(after, dead), link(orphan, main)
        orphan.incoming.clear()
        net = Net([up, short, main, after, dead, orphan])
        root = Path(tempfile.mkdtemp())
        (root / 'edges.csv').write_text('corridor,edge_id,stub,length_m\n' + ''.join(
            f'C,{e},False,1\n' for e in ('short', 'main', 'after', 'dead', 'orphan')), encoding='utf-8')
        spec = dict(source='edges.csv', corridors=['C'], min_length_m=5, max_turn_deg=60, min_flow_east_m=50,
                    window_clock=['14:00', '15:00'], not_comparable={})
        result = figure40_sites(root, spec, net, '12:50')
        flow, = result['sites'][0]['flows']
        self.assertEqual(flow['edges'], ['after', 'main'])
        self.assertEqual((flow['entry_edges'], flow['exit_edges']), (['main'], ['after']))
        self.assertEqual({e['edge_id']: e['reasons'][0] for e in result['excluded_edges']},
                         {'dead': 'dead_end_no_outgoing_edge', 'orphan': 'no_incoming_edge',
                          'short': 'short_end_edge_shorter_than_min_length_m'})


class ActorAudit(unittest.TestCase):
    def test_background_events_read_as_crewless_private_starts_and_reroutes(self):
        start = v2_event(dict(event='background_departure_requested', vehicle_id='b', route=['e'], time_sec=1.0))
        self.assertEqual((start['event'], start['route_version'], start['members']),
                         ('private_departure_requested', 0, []))
        self.assertEqual(v2_event(dict(event='background_reroute', route_version=2))['event'], 'private_reroute')
        other = dict(event='drt_boarded')
        self.assertIs(v2_event(other), other)


class GridlockBlockedPedestrian(unittest.TestCase):
    """終了時刻に交差点内で止まった歩行者を、同じ交差点内で先に止まった車が塞いでいれば無効にしない。"""
    END, STEP = 10., 1.

    def gate(self, vehicles, pedestrians=(('p', ':J_w3', 6.),), pedestrian_first=True):
        """vehicles: (id, [(時刻, 辺, 速さ, 状態)]) の並び。pedestrians: (id, 辺, 停止開始) の並び。
        最終時刻の行の順を pedestrian_first で入れ替えられる。"""
        gate = TerminalPedestrianGate(self.STEP, self.END)
        def final_pedestrians():
            for actor, edge, first in pedestrians:
                gate.terminal_pedestrian(actor, edge, {'road_id': edge, 'first_sec': first, 'last_sec': self.END,
                                                       'duration_sec': self.END - first + self.STEP})
        times = sorted({t for _, track in vehicles for t, *_ in track})
        for now in times:
            if now == self.END and pedestrian_first:
                final_pedestrians()
            for vid, track in vehicles:
                for t, edge, speed, state in track:
                    if t == now:
                        gate.observe_vehicle(vid, edge, speed, state, now)
            if now == self.END and not pedestrian_first:
                final_pedestrians()
        if self.END not in times:
            final_pedestrians()
        return gate.classify()

    def stopped(self, edge, first, last=None, speed=0.):
        """first から last まで毎秒、辺 edge で速さ0。last の行だけ速さ speed。"""
        last = self.END if last is None else last
        return [(float(t), edge, speed if t == last else 0., 'onroad') for t in range(int(first), int(last) + 1)]

    def test_junction_is_the_internal_id_without_its_last_suffix(self):
        self.assertEqual(junction_of_internal_edge(':546648486_w3'), '546648486')
        self.assertEqual(junction_of_internal_edge(':546648486_11'), '546648486')
        self.assertEqual(junction_of_internal_edge(':cluster_1_2_c0'), 'cluster_1_2')
        for edge in ('546648486', ':', ':J', ':_3', ':J_'):
            self.assertIsNone(junction_of_internal_edge(edge))

    def test_no_vehicle_leaves_the_pedestrian_unblocked(self):
        blocked, unblocked = self.gate([])
        self.assertEqual((blocked, [u['actor_id'] for u in unblocked]), ([], ['p']))

    def test_vehicle_stopped_earlier_in_the_same_junction_blocks(self):
        blocked, unblocked = self.gate([('car', self.stopped(':J_11', 2.))])
        self.assertEqual(unblocked, [])
        self.assertEqual(blocked, [{'actor_id': 'p', 'edge': ':J_w3', 'junction_id': 'J', 'stop_start_sec': 6.,
                                    'stop_duration_sec': 5., 'blocking_vehicle_ids': ['car'],
                                    'blocking_vehicle_stop_start_sec': {'car': 2.}}])
        # 同時刻に止まり始めた車も、先に止まったものとして数える。
        blocked, unblocked = self.gate([('car', self.stopped(':J_11', 6.))])
        self.assertEqual(([b['actor_id'] for b in blocked], unblocked), (['p'], []))

    def test_vehicle_in_another_junction_does_not_block(self):
        for edge in (':K_11', ':JJ_11', 'J_11', ':J_11_x'):
            with self.subTest(edge=edge):
                blocked, unblocked = self.gate([('car', self.stopped(edge, 2.))])
                self.assertEqual((blocked, len(unblocked)), ([], 1))

    def test_moving_or_later_vehicle_does_not_block(self):
        cases = {
            'moving_at_end': self.stopped(':J_11', 2., speed=.1),
            'stopped_after_pedestrian': self.stopped(':J_11', 7.),
            # 途中で一度動いたら、止まり始めはその後に数え直す。
            'restarted_after_pedestrian': [*self.stopped(':J_11', 2., 7., speed=.3), *self.stopped(':J_11', 8.)],
            # 観測が1歩抜けたら、続いた停止とはみなさない。
            'missing_step': [*self.stopped(':J_11', 2., 4.), *self.stopped(':J_11', 7.)],
            'not_onroad': [(t, e, s, 'parked') for t, e, s, _ in self.stopped(':J_11', 2.)],
            'left_before_end': self.stopped(':J_11', 2., 9.),
        }
        for name, track in cases.items():
            with self.subTest(name):
                blocked, unblocked = self.gate([('car', track)])
                self.assertEqual((blocked, len(unblocked)), ([], 1))

    def test_stop_moving_between_internal_edges_of_the_same_junction_stays_continuous(self):
        track = [*self.stopped(':J_10', 2., 4.), *self.stopped(':J_11', 5.)]
        blocked, _ = self.gate([('car', track)])
        self.assertEqual(blocked[0]['blocking_vehicle_stop_start_sec'], {'car': 2.})

    def test_row_order_in_the_final_frame_does_not_matter(self):
        vehicles = [('a', self.stopped(':J_11', 2.)), ('b', self.stopped(':J_12', 9.)),
                    ('c', self.stopped(':K_1', 1.))]
        pedestrians = (('p', ':J_w3', 6.), ('q', ':J_c0', 9.5), ('r', ':K_w0', 3.), ('s', ':L_w0', 1.))
        results = [self.gate(order, pedestrians, first) for order in (vehicles, vehicles[::-1]) for first in (True, False)]
        for result in results[1:]:
            self.assertEqual(result, results[0])
        blocked, unblocked = results[0]
        self.assertEqual({b['actor_id']: b['blocking_vehicle_ids'] for b in blocked},
                         {'p': ['a'], 'q': ['a', 'b'], 'r': ['c']})
        self.assertEqual([u['actor_id'] for u in unblocked], ['s'])


class ToolchainGuard(unittest.TestCase):
    def test_validation_stops_without_the_toolchain_manifest(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, 'JDRT_CHOICE_TOOLCHAIN_MANIFEST'):
                jdrt_v2_validate.validate_run(None, 'any', 'smoke')



class Verify2(unittest.TestCase):
    """JD-20261213-v2-verify2 items 1, 3, 4 and 5."""

    def test_city_mean_is_read_from_the_census_row(self):
        path = Path(tempfile.mkdtemp()) / 'census.txt'
        path.write_text('KEY_CODE,CITYNAME,T000850001,T000850007\n,,世帯,人員\n08201,水戸市,10,25\n08211,常総市,20,59\n',
                        encoding='cp932')
        city = city_household_size(path, '08211', 'T000850001', 'T000850007')
        self.assertEqual((city['households'], city['persons'], city['household_size']), (20, 59, 2.95))

    def test_own_town_check_leaves_out_filled_origins(self):
        rows = [dict(origin_id='a', total_pop=30, household_size=3.0, size_source='own_town'),
                dict(origin_id='b', total_pop=25, household_size=2.0, size_source='own_town'),
                dict(origin_id='c', total_pop=36, household_size=2.9, size_source='city_mean_for_redacted_town')]
        self.assertEqual(own_town_households(rows), 23)  # 10 + 12.5 rounded half up
        self.assertEqual(own_town_households(rows, {'a'}), 10)
        households, totals = allocate_households_by_town(
            [dict(origin_id=r['origin_id'], KEY_CODE='1', total_pop=str(r['total_pop'])) for r in rows], 0.,
            {r['origin_id']: r['household_size'] for r in rows})
        self.assertGreater(households[2]['households'], 0)

    def test_in_domain_crew_is_at_most_five(self):
        self.assertEqual(check_crew_bound(5, 5), 5)
        with self.assertRaises(ValueError):
            check_crew_bound(6, 5)

    def test_any_failing_report_fails_its_run(self):
        reports = [('a1', dict(run_id='a', purpose='smoke', status='PASS')),
                   ('a2', dict(run_id='a', purpose='smoke', status='INVALID')),
                   ('b1', dict(run_id='b', purpose='smoke', status='PASS')),
                   ('c1', dict(run_id='c', purpose='fixture', status='FAIL')),
                   ('c2', dict(run_id='c', purpose='fixture', status='PASS'))]
        self.assertEqual([i for i, _ in passing_reports(reports)], ['b1'])
        self.assertEqual([i for i, _ in passing_reports(reversed(reports))], ['b1'])

    def test_negative_tail_tolerance_is_only_rounding_of_a_controller_arrival(self):
        self.assertTrue(arrival_tail_accepted(-0.0036, True, '34.30'))
        self.assertFalse(arrival_tail_accepted(-0.006, True, '34.30'))
        self.assertFalse(arrival_tail_accepted(-0.0036, False, '34.30'))
        self.assertTrue(arrival_tail_accepted(0.2, False, '34.30'))
        events = [dict(event='private_overflow_arrival', vehicle_id='car_a'),
                  dict(event='drt_alighted', vehicle_id='drt_b'), dict(event='private_arrival', vehicle_id='car_c')]
        self.assertEqual(controller_arrival_ids(events), {'car_a'})



class Figure40Disposition(unittest.TestCase):
    """JD-20261213-v2-fig40-noncomparable: preflight check 5."""
    registered = dict(disposition='registered_non_comparable_network_limit',
                      disposition_ledger='JD-20261213-v2-fig40-noncomparable')

    def test_registered_disposition_meets_check_five_and_says_so(self):
        met, way = figure40_check(dict(report_id='f', status='NOT_COMPARABLE'), self.registered)
        self.assertEqual((met, way), (True, 'registered_non_comparable_network_limit'))

    def test_not_comparable_without_disposition_fails(self):
        for spec in ({}, dict(self.registered, disposition_ledger='other'), dict(self.registered, disposition=None)):
            self.assertEqual(figure40_check(dict(report_id='f', status='NOT_COMPARABLE'), spec),
                             (False, 'not_comparable_without_registered_disposition'))

    def test_missing_report_fails_and_a_comparison_is_named_as_such(self):
        self.assertEqual(figure40_check(None, self.registered), (False, 'no_current_C0_figure40_report'))
        self.assertEqual(figure40_check(dict(report_id='f', status='COMPARISON_PREPARED'), {}),
                         (True, 'comparison_prepared'))


if __name__ == '__main__':
    unittest.main()
