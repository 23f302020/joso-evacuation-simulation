"""JD-20261213-v2-verify1: per-town household size, Figure 40 sections, actor audit and toolchain guard."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import xml.etree.ElementTree as ET

from scripts.jdrt_v2_actor_audit import (SpillbackGate, TerminalPedestrianGate, arrival_tail_accepted,
                                         body_in_junctions, controller_arrival_ids, junction_of_internal_edge,
                                         spillback_topology, upstream_position, v2_event, vehicle_type_lengths)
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


# A(100 m) -> 交差点 J（内部 8 m）-> B(6 m) -> 交差点 K（内部 4+3 m）-> C(50 m)。
# J の横断歩道 c0 は B を、c1 は A を横切る。歩行域 w0 は c0、w1 は c1 につながる。w2 はどれにもつながらない。
SPILLBACK_NET = ET.fromstring("""<net>
<edge id=":J_0" function="internal"><lane id=":J_0_0" length="8"/></edge>
<edge id=":K_0" function="internal"><lane id=":K_0_0" length="4"/></edge>
<edge id=":K_1" function="internal"><lane id=":K_1_0" length="3"/></edge>
<edge id=":J_c0" function="crossing" crossingEdges="B D"><lane id=":J_c0_0" length="5"/></edge>
<edge id=":J_c1" function="crossing" crossingEdges="A"><lane id=":J_c1_0" length="5"/></edge>
<edge id=":K_c0" function="crossing" crossingEdges="B"><lane id=":K_c0_0" length="5"/></edge>
<edge id=":J_w0" function="walkingarea"><lane id=":J_w0_0" length="2"/></edge>
<edge id=":J_w1" function="walkingarea"><lane id=":J_w1_0" length="2"/></edge>
<edge id=":J_w2" function="walkingarea"><lane id=":J_w2_0" length="2"/></edge>
<edge id="A" from="I" to="J"><lane id="A_0" length="100"/></edge>
<edge id="B" from="J" to="K"><lane id="B_0" length="6"/></edge>
<edge id="C" from="K" to="L"><lane id="C_0" length="50"/></edge>
<connection from="A" to="B" fromLane="0" toLane="0" via=":J_0_0" dir="s"/>
<connection from="B" to="C" fromLane="0" toLane="0" via=":K_0_0" dir="r"/>
<connection from=":J_0" to="B" fromLane="0" toLane="0"/>
<connection from=":K_0" to="C" fromLane="0" toLane="0" via=":K_1_0"/>
<connection from=":K_1" to="C" fromLane="0" toLane="0"/>
<connection from=":J_w0" to=":J_c0" fromLane="0" toLane="0"/>
<connection from=":K_w0" to=":K_c0" fromLane="0" toLane="0"/>
<connection from=":J_c1" to=":J_w1" fromLane="0" toLane="0"/>
</net>""")


class SpillbackBlockedPedestrian(unittest.TestCase):
    """技術追補3: 前端は交差点の先、車体の後ろは交差点の中、という車に塞がれた歩行者。"""
    END, STEP = 10., 1.

    def setUp(self):
        self.topology = spillback_topology(SPILLBACK_NET)

    def row(self, edge='B', position=2., index=1, version=0, distance=500., lane=None):
        return dict(road_id=edge, lane_id=lane or edge + '_0', lane_position_m=str(position), distance_m=str(distance),
                    route_index=str(index), route_version=str(version))

    def body(self, length, routes=None, depart=None, topology=None, **row):
        return [(b['junction_id'], b['exit_edge'], b['entry_edge'], b['inside_m'], b['reaches_entry_edge'])
                for b in body_in_junctions(self.row(**row), length, routes or {0: ['A', 'B', 'C']},
                                           topology or self.topology, depart)]

    def classify(self, first=2., last=None, speed=0., pedestrian_edge=':J_w0', length=12., routes=None,
                 state='onroad', skip=(), depart=None, **row):
        """車1台は first から last まで毎秒止まる。歩行者は 6 秒から終了時刻まで止まる。"""
        gate, last = SpillbackGate(self.STEP, self.END), self.END if last is None else last
        for now in range(int(first), int(last) + 1):
            if now not in skip:
                gate.observe_vehicle('bg', row.get('edge', 'B'), speed, state, float(now), self.row(**row))
        stops = [dict(actor_id='p', edge=pedestrian_edge, stop=dict(first_sec=6., duration_sec=5.))]
        return gate.classify([dict(actor_id='p', edge=pedestrian_edge)], stops,
                             {'bg': routes or {0: ['A', 'B', 'C']}}, {'bg': length}, self.topology,
                             {'bg': depart})

    def test_topology_reads_chains_and_linked_crossings(self):
        self.assertEqual(self.topology['chains'], {('A', 'B'): 8., ('B', 'C'): 7.})
        self.assertEqual(self.topology['crossings_at'][':J_w0'], {':J_c0'})
        self.assertEqual(self.topology['crossings_at'][':J_w1'], {':J_c1'})
        self.assertNotIn(':J_w2', self.topology['crossings_at'])

    def test_body_is_traced_back_from_the_front(self):
        self.assertEqual(self.body(4.5, position=5.), [])          # 全部が B の上
        self.assertEqual(self.body(5., position=5.), [])           # 後端がちょうど辺の始まり
        self.assertEqual(self.body(6., position=5.), [('J', 'B', 'A', 1., False)])
        self.assertEqual(self.body(12., position=2.), [('J', 'B', 'A', 8., True)])

    def test_body_is_traced_over_a_short_edge(self):
        # C の 1 m に前端、12 m の車：K の内部 7 m、B の 4 m で終わる。15 m なら J まで届く。
        self.assertEqual(self.body(12., edge='C', index=2, position=1.), [('K', 'C', 'B', 7., True)])
        self.assertEqual(self.body(15., edge='C', index=2, position=1.),
                         [('K', 'C', 'B', 7., True), ('J', 'B', 'A', 1., False)])

    def test_front_inside_the_next_junction_reaches_back_to_the_previous_one(self):
        # 前端は K の2本目の内部車線の 1 m（K の入口から 5 m）。B は 6 m なので 12 m の車は J に 1 m 残る。
        self.assertEqual(self.body(12., edge=':K_1', lane=':K_1_0', position=1., index=1), [('J', 'B', 'A', 1., False)])
        self.assertEqual(self.body(10., edge=':K_1', lane=':K_1_0', position=1., index=1), [])

    def test_route_change_is_followed_into_the_earlier_version(self):
        self.assertEqual(self.body(12., version=1, index=0, routes={0: ['A', 'B', 'D'], 1: ['B', 'C']}),
                         [('J', 'B', 'A', 8., True)])
        self.assertEqual(upstream_position({0: ['A', 'B'], 1: ['B'], 2: ['B', 'C']}, 2, 0, 'B'), (0, 0, 'A'))

    def test_unknown_history_never_reaches_the_junction(self):
        for name, routes in {'no_earlier_version': {1: ['B', 'C']}, 'edge_not_in_earlier': {0: ['A', 'D'], 1: ['B']},
                             'ambiguous_entry': {0: ['A', 'B', 'X', 'B'], 1: ['B']}}.items():
            with self.subTest(name):
                self.assertEqual(self.body(12., version=1, index=0, routes=routes), [])
        self.assertEqual(self.body(12., routes={0: ['X', 'B', 'C']}), [])     # つながりのない手前の辺
        self.assertEqual(self.body(12., routes={0: ['A', 'C']}), [])           # 行と経路が合わない
        self.assertEqual(self.body(12., distance='nan'), [])

    def test_vehicle_that_departed_on_the_edge_lies_in_the_junction_behind_it(self):
        # c052 の形：B から発車し、車長の分を走っていない。後ろは手前の交差点 J に載る。
        here = dict(depart='B_0', routes={0: ['B', 'C']}, index=0, distance=2.9)
        self.assertEqual(self.body(12., position=5., **here), [('J', 'B', None, 7., False)])
        self.assertEqual(self.body(12., position=1., **here), [('J', 'B', None, 8., False)])   # A までは言わない
        self.assertEqual(self.body(5., position=5., **here), [])
        rerouted = dict(here, routes={0: ['B', 'D'], 1: ['B', 'C']}, version=1)
        self.assertEqual(self.body(12., position=5., **rerouted), [('J', 'B', None, 7., False)])
        # B から発車して C へ進んだ車：K を通り、B を越えて J に 1 m 残る。
        self.assertEqual(self.body(15., edge='C', position=1., **dict(here, index=1, distance=9.)),
                         [('K', 'C', 'B', 7., True), ('J', 'B', None, 1., False)])
        blocked, _ = self.classify(**dict(here, position=2.))
        self.assertEqual([v['crossings'] for v in blocked[0]['blocking_vehicles']], [[':J_c0']])
        self.assertEqual(self.classify(pedestrian_edge=':J_w1', **dict(here, position=2.))[0], [])  # 手前側の横断歩道

    def test_departure_is_not_assumed(self):
        here = dict(depart='B_0', routes={0: ['B', 'C']}, index=0, distance=2.9, position=5.)
        for name, change in {'unknown_lane': dict(depart=None), 'other_edge': dict(depart='A_0'),
                             'came_back': dict(routes={0: ['B', 'C', 'B']}), 'travelled': dict(distance=12.),
                             'no_distance': dict(distance='nan'), 'unknown_incoming': dict(depart='B_1')}.items():
            with self.subTest(name):
                self.assertEqual(self.body(12., **dict(here, **change)), [])

    def test_departure_lane_with_a_turnaround_is_left_out(self):
        text = ET.tostring(SPILLBACK_NET, encoding='unicode')
        turn = '<connection from="X" to="B" fromLane="0" toLane="0" via=":J_0_0" dir="{}"/></net>'
        here = dict(depart='B_0', routes={0: ['B', 'C']}, index=0, distance=2.9, position=5.)
        for direction, found in (('l', 1), ('t', 0), ('T', 0)):
            topology = spillback_topology(ET.fromstring(text.replace('</net>', turn.format(direction))))
            with self.subTest(direction):
                self.assertEqual(len(self.body(12., topology=topology, **here)), found)

    def test_spilled_vehicle_blocks_the_pedestrian_at_its_crossing(self):
        blocked, remaining = self.classify()
        self.assertEqual(remaining, [])
        self.assertEqual(blocked, [dict(
            actor_id='p', edge=':J_w0', junction_id='J', stop_start_sec=6., stop_duration_sec=5.,
            blocking_vehicles=[dict(vehicle_id='bg', length_m=12., front_edge='B', front_position_m=2.,
                                    stop_start_sec=2., crossings=[':J_c0'], junction_id='J', exit_edge='B',
                                    entry_edge='A', inside_m=8., reaches_entry_edge=True)])])
        self.assertEqual(len(self.classify(first=6)[0]), 1)                       # 同時に止まり始めた車
        self.assertEqual(len(self.classify(pedestrian_edge=':J_c0')[0]), 1)       # 横断歩道の上の歩行者

    def test_entry_crossing_counts_only_when_the_body_reaches_the_entry_edge(self):
        self.assertEqual(len(self.classify(pedestrian_edge=':J_w1')[0]), 1)
        self.assertEqual(len(self.classify(pedestrian_edge=':J_w1', length=9.)[0]), 0)

    def test_everything_else_stays_unblocked(self):
        cases = {'short_vehicle': dict(length=2.), 'unknown_length': dict(length=None),
                 'later_stop': dict(first=7), 'left_before_end': dict(last=9), 'moving': dict(speed=.1),
                 'missing_step': dict(skip=(7,)), 'not_onroad': dict(state='parked'),
                 'other_junction': dict(pedestrian_edge=':K_w0'), 'no_linked_crossing': dict(pedestrian_edge=':J_w2')}
        for name, case in cases.items():
            with self.subTest(name):
                blocked, remaining = self.classify(**case)
                self.assertEqual((blocked, len(remaining)), ([], 1))

    def test_moving_to_the_next_edge_restarts_the_stop(self):
        gate = SpillbackGate(self.STEP, self.END)
        for now in range(2, 11):
            edge = 'A' if now < 8 else 'B'
            gate.observe_vehicle('bg', edge, 0., 'onroad', float(now), self.row(edge=edge))
        self.assertEqual(gate.vehicle_stops['bg']['first_sec'], 8.)

    def test_type_lengths_come_from_the_run_types_file(self):
        root = ET.fromstring('<r><vType id="background_large" length="12"/><vType id="x"/></r>')
        self.assertEqual(vehicle_type_lengths(root), {'background_large': 12.})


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
