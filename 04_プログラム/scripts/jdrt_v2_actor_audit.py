"""v1's actor-stream audit (`audit_actor_stream`, 10 checks) on v2 runs (JD-20261213-v2-verify1 item 4).

The body is v1's function (jdrt_realtime_choice_validate.py) copied unchanged except where marked
`# V2:`. The differences are the v2 behaviours that v1 never produced:
  1. background cars start and reroute with their own events (background_departure_requested /
     background_reroute) and carry no crew;
  2. a private car that ends at an exit by an overflow decision is stopped and removed by the
     controller, so its native arrival is the controller step itself (person arrival = tripinfo
     arrival), not the next step as for a native arrival; its last frame is in that same step, so its
     arrival tail is zero and may be negative only by the rounding of tripinfo arrivalPos;
  3. pooled DRT (P): boarding adds a member instead of replacing the single member, a pooled pickup
     (pool_pickup_added) makes the new rider the active person, a delivery route makes the first
     member active, a cancellation clears only the active person, and alighting removes members.
  4. 終了時刻に交差点内で止まっている歩行者（no_terminal_internal_pedestrian_stop）のうち、同じ交差点の
     内部辺で、歩行者が止まり始めた時刻以前から終了時刻まで続けて速さ0の車がいるものは、道路の
     グリッドロックに塞がれた歩行者（gridlock_blocked_pedestrian）として数え、無効にしない。
     グリッドロックは除外理由にしない、という基本方針による。塞ぐ車がいなければ v1 と同じく無効。
     判定は最終時刻の行の順に左右されないよう、全行を読んだ後に行う。
  5. （技術追補3）4 で塞ぐ車が見つからない歩行者だけを、もう一度調べる。前端は交差点の先の辺にあるが、
     車体の後ろがその交差点に残っている車（spillback）が、歩行者の横断歩道に関わり、歩行者が止まり始めた
     時刻以前から終了時刻まで続けて速さ0なら、spillback_blocked_terminal_pedestrians として数え、無効に
     しない。4 の一覧と件数は変えない。4 で足りる run の判定は、この規則に左右されない。
Every other condition, tolerance and check name is v1's.
"""
from collections import Counter, defaultdict
from decimal import Decimal
import json
import math
import re
import xml.etree.ElementTree as ET

from scripts.jdrt_realtime_choice_validate import (
    NATIVE_BRAKING_PATTERN, ROOT, arrival_tail_distance, internal_pedestrian_stop, native_arrival_topology,
    rows, squeeze_contract_present, stream_rows, walk_position_receipts,
)


def audit_actor_stream(folder, manifest, cfg, events):
    """Single-pass actor cadence, membership, integral, route-index and VKT checks."""
    events = [v2_event(e) for e in events]  # V2: difference 1 (background start and reroute)
    controller_arrivals = controller_arrival_ids(events)  # V2: 2
    onboard = defaultdict(list)  # V2: difference 3 (boarding order of pooled riders)
    inputs = ROOT / manifest['input_directory']
    people = {r['person_id']: r for r in rows(folder / 'person_results.csv')}
    vehicles = {r['vehicle_id']: r for r in rows(folder / 'vehicle_results.csv')}
    input_manifest = json.loads((inputs / 'manifest.json').read_text(encoding='utf-8'))
    crews = defaultdict(list)
    for pid, p in people.items():
        if p['initial_mode'] == 'car':
            crews[p['vehicle_id']].append(pid)
    expected_members = {vid: set(crews[vid]) for vid in vehicles}
    active_person = {vid: '' for vid in vehicles}
    reentry_expected = {vid: False for vid in vehicles}
    routes = defaultdict(dict)
    for vid, v in vehicles.items():
        if v['kind'] == 'drt':
            routes[vid][0] = [input_manifest['depot_edge']]
    starts = {vid: 0. for vid, v in vehicles.items() if v['kind'] == 'drt'}
    ends, removal_times = {}, set()
    reroute_events = defaultdict(list)
    for e in events:
        if e['event'] == 'private_departure_requested':
            starts[e['vehicle_id']] = e['time_sec']
        elif e['event'] == 'walk_departure':
            starts[e['person_id']] = e['time_sec']
        elif e['event'] == 'actor_removed':
            ends[e['actor_id']] = e['time_sec']
            removal_times.add((e['actor_id'], e['time_sec']))
        elif e['event'] == 'walk_plan' and e['stage'] == 'reroute':
            reroute_events[(e['person_id'], e['time_sec'])].append(e)
    trips_list = [r.attrib for r in ET.parse(folder / 'tripinfo.xml').getroot().findall('tripinfo')]
    trips = {r['id']: r for r in trips_list}
    for vid, v in vehicles.items():
        if v['status'] == 'arrived':
            # Native vehicle tripinfo uses the start of its final movement step;
            # the controller receives its arrived ID after that step finishes.
            ends[vid] = float(trips[vid]['arrival'])
    for pid, p in people.items():
        if p['mode'] == 'walk' and p['arrival_sec'] != '':
            ends[pid] = float(p['arrival_sec']) - manifest['step_sec']
    errors, examples = Counter(), defaultdict(list)

    def fail(name, detail):
        errors[name] += 1
        if len(examples[name]) < 10:
            examples[name].append(detail)

    if len(trips) != len(trips_list) or set(trips) - set(vehicles):
        fail('backend_vkt', 'duplicate/unknown tripinfo vehicle')
    for vid, v in vehicles.items():
        if v['status'] == 'arrived':
            # V2: difference 2 -- a controller-removed overflow arrival ends in the controller step itself.
            expected = float(trips[vid]['arrival']) + (0 if vid in controller_arrivals else manifest['step_sec'])
            if any(people[pid]['arrival_sec'] == '' or float(people[pid]['arrival_sec']) != expected for pid in crews[vid]):
                fail('actor_arrival_clock', [vid, 'native_final_step/controller_arrival'])
    hazard = {(r['edge_id'], r['mode']): float(r['closure_sec']) for r in rows(inputs / 'hazard.csv') if r['closure_sec'] != ''}
    person_states = {pid: 'not_ready' for pid in people}
    last_actor, last_vehicle, removal_observations = {}, {}, {}
    braking_targets, braking_observations = defaultdict(set), defaultdict(list)
    for line in (folder / 'sumo_errors.log').read_text(encoding='utf-8').splitlines():
        match = re.fullmatch(NATIVE_BRAKING_PATTERN, line)
        if match:
            at = float(match[6])
            braking_targets[match[1]].update((at-manifest['step_sec'], at, at+manifest['step_sec']))
    counts, states = Counter(), Counter()
    integral, distance, empty = defaultdict(float), defaultdict(float), defaultdict(float)
    ever_valid = set()
    v7_pedestrian_gate = squeeze_contract_present(manifest)
    terminal_gate = TerminalPedestrianGate(manifest['step_sec'], manifest['end_sec'])  # V2: 4
    spillback_gate = SpillbackGate(manifest['step_sec'], manifest['end_sec'])  # V2: 5
    current_stops, longest_stops = {}, {}
    cursor, last_time, frame_actors, frame_members, actor_rows = 0, -1, set(), set(), 0
    for row in stream_rows(folder / 'actor_observations.csv.gz'):
        actor_rows += 1
        now, actor, kind = float(row['time_sec']), row['actor_id'], row['kind']
        if now in braking_targets.get(actor, ()):
            braking_observations[actor].append(dict(row))
        if not math.isfinite(now) or now <= 0 or now > manifest['end_sec'] or now % manifest['step_sec']:
            raise ValueError('Actor row outside step grid')
        if now < last_time:
            fail('actor_grid_completeness', [now, 'unordered'])
        if now != last_time:
            last_time, frame_actors, frame_members = now, set(), set()
            while cursor < len(events) and events[cursor]['time_sec'] < now:
                e = events[cursor]
                cursor += 1
                vid, pid = e.get('vehicle_id'), e.get('person_id')
                if e['event'] in ('private_departure_requested', 'private_reroute', 'drt_route', 'cancel_wait_route'):
                    routes[vid][e['route_version']] = e['route']
                if e['event'] == 'drt_route':
                    reentry_expected[vid] = e['reentry_expected']
                elif e['event'] == 'vehicle_reentry_observed':
                    reentry_expected[vid] = False
                if e['event'] == 'person_state':
                    person_states[pid] = e['after']
                if vid in vehicles:
                    # V2: difference 3 (pooled DRT); with a single rider this is v1's rule.
                    if e['event'] in ('request_accepted', 'pool_pickup_added'):
                        active_person[vid] = pid
                    elif e['event'] == 'drt_boarded':
                        onboard[vid].append(pid)
                        expected_members[vid] = set(onboard[vid])
                    elif e['event'] == 'drt_route' and onboard[vid]:
                        active_person[vid] = onboard[vid][0]
                    elif e['event'] == 'request_cancelled':
                        active_person[vid] = ''
                        expected_members[vid] = set(onboard[vid])
                    elif e['event'] == 'drt_alighted':
                        if pid in onboard[vid]:
                            onboard[vid].remove(pid)
                        if e.get('onboard_count', 0) == 0:
                            onboard[vid] = []
                        expected_members[vid] = set(onboard[vid])
                        if not onboard[vid]:
                            active_person[vid] = ''
        if actor in frame_actors or row['phase'] != 'after_step_before_control':
            fail('actor_phase_unique_membership', [now, actor, 'duplicate/phase'])
        frame_actors.add(actor)
        members = json.loads(row['members'])
        if len(set(members)) != len(members) or frame_members.intersection(members) or set(members).difference(people):  # V2 amendment 2: same result; avoids scanning all people per row
            fail('actor_phase_unique_membership', [now, actor, 'overlapping/unknown_members'])
        frame_members.update(members)
        if actor not in starts or now < starts[actor] + manifest['step_sec'] or now > ends.get(actor, manifest['end_sec']):
            fail('actor_grid_completeness', [now, actor, 'outside_lifetime'])
        previous = last_actor.get(actor)
        if (actor, now) in removal_times:
            removal_observations[actor] = {key: row[key] for key in (
                'time_sec', 'road_id', 'observation_kind', 'reentry_source_edge', 'status', 'stop_state')}
        if previous and now != float(previous['time_sec']) + manifest['step_sec']:
            fail('actor_grid_completeness', [now, actor, 'missing_step'])
        counts[actor] += 1
        state = row['observation_kind']
        states[state] += 1
        if state not in ('onroad', 'parked', 'departure_pending', 'reentry_pending'):
            fail('actor_observation_state', [now, actor, state])
        speed = float(row['speed_mps'])
        edge = row['road_id']
        if kind == 'walk':
            maximum = cfg['population']['walk_mps'][people[actor]['person_type']]
            if (members != [actor] or person_states[actor] != row['status'] or row['status'] != 'travelling_walk' or state != 'onroad'
                    or not math.isfinite(speed) or not 0 <= speed <= maximum + 1e-6):
                fail('actor_walk_integral_and_speed', [now, actor])
            if v7_pedestrian_gate:
                stop = internal_pedestrian_stop(edge, speed, row['status'], now, manifest['step_sec'],
                                                current_stops.get(actor))
                if stop is None:
                    current_stops.pop(actor, None)
                else:
                    current_stops[actor] = stop
                    if stop['duration_sec'] > longest_stops.get(actor, {}).get('duration_sec', 0):
                        longest_stops[actor] = stop
                    if now == manifest['end_sec']:
                        # V2: 4 -- 塞ぐ車の有無は全行を読んだ後に判定する。
                        terminal_gate.terminal_pedestrian(actor, edge, stop)
            integral[actor] += speed * manifest['step_sec']
            if previous and (actor, float(previous['time_sec'])) in reroute_events:
                replans = reroute_events[(actor, float(previous['time_sec']))]
                # Native striping reports longitudinal speed and moves laterally
                # separately. The next-step XY norm is not that speed integral.
                if len(replans) != 1 or not walk_position_receipts(replans[0], previous):
                    fail('reroute_position_continuity', [now, actor, 'same-call native receipts'])
        elif actor in vehicles and kind == vehicles[actor]['kind']:
            if v7_pedestrian_gate:
                terminal_gate.observe_vehicle(actor, edge, speed, state, now)  # V2: 4
                spillback_gate.observe_vehicle(actor, edge, speed, state, now, row)  # V2: 5
            if not math.isfinite(float(row['decel_mps2'])) or float(row['decel_mps2']) <= 0:
                fail('actor_observation_state', [now, actor, 'invalid_deceleration'])
            emergency = float(row.get('emergency_decel_mps2', 'nan'))
            if not math.isfinite(emergency) or emergency < float(row['decel_mps2']):
                fail('actor_observation_state', [now, actor, 'invalid_or_missing_emergency_deceleration'])
            if set(members) != expected_members[actor] or row['active_person'] != active_person[actor]:
                fail('actor_phase_unique_membership', [now, actor, 'control_membership'])
            version = int(row['route_version'])
            path = routes[actor].get(version, [])
            if not path:
                fail('actor_route_index', [now, actor, 'unknown_version'])
            if state == 'departure_pending':
                if actor in ever_valid or version != 0:
                    fail('actor_observation_state', [now, actor, 'late_departure_pending'])
            else:
                if state == 'reentry_pending' and not reentry_expected[actor]:
                    fail('actor_observation_state', [now, actor, 'unexplained_reentry'])
                value = float(row['distance_m'])
                if math.isfinite(value) and value >= 0:
                    increment = value - distance[actor]
                    if increment < -1e-8:
                        fail('actor_vehicle_distances', [now, actor, 'odometer_decrease'])
                    distance[actor] = max(value, distance[actor])
                    if not members:
                        empty[actor] += max(0, increment)
                    last_vehicle[actor] = row
                elif state != 'reentry_pending':
                    fail('actor_vehicle_distances', [now, actor, 'invalid_odometer'])
                if state == 'onroad':
                    ever_valid.add(actor)
                    index = int(row['route_index'])
                    if not 0 <= index < len(path) or (not edge.startswith(':') and path[index] != edge):
                        fail('actor_route_index', [now, actor, version, index])
                    if not math.isfinite(speed) or speed < 0:
                        fail('actor_observation_state', [now, actor, 'invalid_onroad_speed'])
                if bool(int(row['stop_state']) & 2) != (state == 'parked'):
                    fail('actor_observation_state', [now, actor, 'parking_bit'])
        else:
            fail('actor_observation_state', [now, actor, 'unknown_kind_or_id'])
        if state == 'onroad' and not all(math.isfinite(float(row[field])) for field in ('x', 'y', 'lane_position_m')):
            fail('actor_observation_state', [now, actor, 'invalid_position'])
        physical = 'pedestrian' if kind == 'walk' else 'passenger'
        if edge and not edge.startswith(':') and now >= hazard.get((edge, physical), math.inf):
            fail('actor_closed_external_edge', [now, actor, edge])
        last_actor[actor] = row
    # V2: 4 -- 塞ぐ車のいない終了時停止だけを、v1 と同じ名前・同じ中身で無効にする。
    blocked_pedestrians, unblocked_pedestrians = terminal_gate.classify()
    spillback_pedestrians = []
    if unblocked_pedestrians:  # V2: 5 -- 4 で塞ぐ車が見つからない歩行者だけ。
        topology = spillback_topology(ET.parse(inputs / 'bounded.net.xml').getroot())
        lengths = vehicle_type_lengths(ET.parse(folder / 'types.rou.xml').getroot())
        vehicle_lengths = {vid: lengths.get(trip.get('vType')) for vid, trip in trips.items()}
        depart_lanes = {vid: trip.get('departLane') for vid, trip in trips.items()}
        spillback_pedestrians, unblocked_pedestrians = spillback_gate.classify(
            unblocked_pedestrians, terminal_gate.terminal_stops, routes, vehicle_lengths, topology, depart_lanes)
    for stop in unblocked_pedestrians:
        fail('no_terminal_internal_pedestrian_stop', [stop['actor_id'], stop['edge'], manifest['end_sec']])
    for actor, start in starts.items():
        expected = max(0, round((ends.get(actor, manifest['end_sec']) - start) / manifest['step_sec']))
        if counts[actor] != expected:
            fail('actor_grid_completeness', [actor, counts[actor], expected])
    for pid, p in people.items():
        if (not math.isclose(float(p['walk_speed_integral_m']), integral[pid], rel_tol=0, abs_tol=1e-7)
                or integral[pid] > cfg['population']['walk_limit_m'] + 1e-7):
            fail('actor_walk_integral_and_speed', pid)
    vkt, arrival_topology = {}, None
    for vid, v in vehicles.items():
        if (not math.isclose(float(v['observed_distance_m']), distance[vid], rel_tol=0, abs_tol=1e-7)
                or not math.isclose(float(v['observed_empty_distance_m']), empty[vid], rel_tol=0, abs_tol=1e-7)):
            fail('actor_vehicle_distances', vid)
        if vid not in trips:
            if distance[vid] != 0 or v['distance_m'] != '':
                fail('backend_vkt', [vid, 'trip_missing'])
            continue
        trip, last = trips[vid], last_vehicle.get(vid)
        if last is None:
            fail('backend_vkt', [vid, 'no_distance_observation'])
            continue
        tail = 0
        tail_proof = None
        if v['status'] == 'arrived':
            path = routes[vid][int(last['route_version'])]
            if last['road_id'] != path[-1] or int(last['route_index']) != len(path) - 1:
                if arrival_topology is None:
                    arrival_topology = native_arrival_topology(ET.parse(inputs / 'bounded.net.xml').getroot())
                try:
                    tail_proof = arrival_tail_distance(*arrival_topology, path, last, trip)
                    tail = tail_proof['distance_m']
                except ValueError as error:
                    fail('backend_vkt', [vid, 'arrival_tail_not_provable', str(error)])
                    continue
            else:
                tail = float(trip['arrivalPos']) - float(last['lane_position_m'])
            # V2: difference 2 -- a controller-removed car is last seen in its removal step, so its tail is zero
            # up to the rounding of tripinfo arrivalPos; only that rounding may make it negative.
            same_step = vid in controller_arrivals and float(last['time_sec']) == float(trip['arrival'])
            if not arrival_tail_accepted(tail, same_step, trip['arrivalPos']):
                fail('backend_vkt', [vid, 'negative_tail'])
        quanta = [float(Decimal(1).scaleb(Decimal(trip[k]).as_tuple().exponent)) for k in ('arrivalPos', 'routeLength')]
        tolerance = .5 * sum(quanta) + 1e-7
        residual = float(trip['routeLength']) - distance[vid] - tail
        vkt[vid] = {'arrival_tail_m': tail, 'residual_m': residual, 'rounding_bound_m': tolerance}
        if tail_proof is not None:
            vkt[vid]['arrival_tail_proof'] = tail_proof
        if abs(residual) > tolerance or v['distance_m'] == '' or float(v['distance_m']) != float(trip['routeLength']):
            fail('backend_vkt', [vid, residual])
    if (states['departure_pending'] != manifest['summary']['counts']['departure_pending_frames']
            or states['reentry_pending'] != manifest['summary']['counts']['reentry_pending_frames']):
        fail('actor_observation_state', 'summary pending-frame mismatch')
    names = ('actor_grid_completeness', 'actor_arrival_clock', 'actor_phase_unique_membership', 'actor_observation_state',
             'actor_walk_integral_and_speed', 'actor_vehicle_distances', 'actor_route_index',
             'actor_closed_external_edge', 'reroute_position_continuity', 'backend_vkt')
    pedestrian_report = {}
    if v7_pedestrian_gate:
        names += ('no_terminal_internal_pedestrian_stop',)
        ranked = sorted(longest_stops.items(), key=lambda item: (-item[1]['duration_sec'], item[0]))
        pedestrian_report['longest_internal_pedestrian_stops'] = [
            {'actor_id': actor, **stop} for actor, stop in ranked[:10]]
        pedestrian_report['gridlock_blocked_terminal_pedestrians'] = blocked_pedestrians  # V2: 4
        pedestrian_report['gridlock_blocked_terminal_pedestrian_count'] = len(blocked_pedestrians)
        pedestrian_report['spillback_blocked_terminal_pedestrians'] = spillback_pedestrians  # V2: 5
        pedestrian_report['spillback_blocked_terminal_pedestrian_count'] = len(spillback_pedestrians)
    return {'status': 'PASS' if not errors else 'INVALID', 'checks': {k: not errors[k] for k in names},
            **pedestrian_report, 'errors': dict(errors), 'examples': dict(examples), 'actor_rows': actor_rows,
            'actor_count': len(counts), 'vkt': vkt, 'removal_observations': removal_observations,
            'native_braking_observations': dict(braking_observations),
            'core_adoption_permitted': False}



def controller_arrival_ids(events):
    """Cars stopped and removed by the controller after an overflow decision (V2 difference 2)."""
    return {e['vehicle_id'] for e in events if e['event'] == 'private_overflow_arrival'}


def arrival_tail_accepted(tail, controller_same_step, arrival_pos):
    """v1 rejects a negative arrival tail. V2 difference 2: a controller-removed car last seen in its
    removal step has a zero tail, which may be negative only by the rounding of tripinfo arrivalPos
    (half its last decimal, e.g. 0.005 m for '34.30')."""
    if tail >= 0:
        return True
    quantum = float(Decimal(1).scaleb(Decimal(arrival_pos).as_tuple().exponent))
    return controller_same_step and tail >= -.5 * quantum - 1e-7


def v2_event(e):
    """V2: difference 1 -- background cars start and reroute like private cars without a crew."""
    if e['event'] == 'background_departure_requested':
        return dict(e, event='private_departure_requested', route_version=0, members=[])
    if e['event'] == 'background_reroute':
        return dict(e, event='private_reroute')
    return e


def junction_of_internal_edge(edge):
    """V2: 4 -- SUMO の内部辺 ID（':<交差点ID>_<番号>'、歩行域 '_w<番号>'、横断歩道 '_c<番号>'）から交差点 ID を返す。

    交差点 ID 自体に '_' を含むことがある（例 'cluster_1_2'）ので、最後の '_' だけで切る。
    内部辺でない、または形が合わない ID には None を返す（塞ぐ車は見つからず、v1 と同じく無効になる）。
    """
    if not edge.startswith(':'):
        return None
    junction, separator, suffix = edge[1:].rpartition('_')
    return junction if separator and junction and suffix else None


class TerminalPedestrianGate:
    """V2: 4 -- 終了時刻に交差点内で止まった歩行者を、道路のグリッドロックに塞がれたものとそれ以外に分ける。

    停止の基準は歩行者と同じ internal_pedestrian_stop の基準（内部辺の上で速さがちょうど0）。
    車は 'onroad' の行で、同じ交差点の内部辺の上で速さ0が1歩ずつ途切れずに続いた区間を持つ。
    交差点の中で内部辺が替わっても、同じ交差点なら続いたものとみなす。
    分類は classify で全行を読んだ後に行うので、同じ時刻の行の順には左右されない。
    """

    def __init__(self, step_sec, end_sec):
        self.step_sec, self.end_sec = step_sec, end_sec
        self.vehicle_stops, self.terminal_stops = {}, []

    def observe_vehicle(self, vehicle_id, edge, speed, observation_kind, now):
        junction = junction_of_internal_edge(edge) if observation_kind == 'onroad' and speed == 0 else None
        previous = self.vehicle_stops.pop(vehicle_id, None)
        if junction is None:
            return
        if previous and previous['junction_id'] == junction and previous['last_sec'] + self.step_sec == now:
            self.vehicle_stops[vehicle_id] = {**previous, 'last_sec': now}
        else:
            self.vehicle_stops[vehicle_id] = {'junction_id': junction, 'first_sec': now, 'last_sec': now}

    def terminal_pedestrian(self, actor_id, edge, stop):
        self.terminal_stops.append({'actor_id': actor_id, 'edge': edge, 'stop': stop})

    def classify(self):
        """(塞がれた歩行者, 塞ぐ車のいない歩行者) を歩行者 ID の順で返す。"""
        blocked, unblocked = [], []
        for item in sorted(self.terminal_stops, key=lambda item: item['actor_id']):
            junction, stop = junction_of_internal_edge(item['edge']), item['stop']
            blockers = {} if junction is None else {
                vid: s['first_sec'] for vid, s in sorted(self.vehicle_stops.items())
                if s['junction_id'] == junction and s['last_sec'] == self.end_sec
                and s['first_sec'] <= stop['first_sec']}
            if not blockers:
                unblocked.append({'actor_id': item['actor_id'], 'edge': item['edge']})
                continue
            blocked.append({'actor_id': item['actor_id'], 'edge': item['edge'], 'junction_id': junction,
                            'stop_start_sec': stop['first_sec'], 'stop_duration_sec': stop['duration_sec'],
                            'blocking_vehicle_ids': list(blockers), 'blocking_vehicle_stop_start_sec': blockers})
        return blocked, unblocked


def vehicle_type_lengths(root):
    """V2: 5 -- run の types.rou.xml にある車種ごとの車長。"""
    return {t.get('id'): float(t.get('length')) for t in root.iter('vType') if t.get('length') is not None}


def spillback_topology(root):
    """V2: 5 -- 車体をさかのぼるのに要る道路網の情報。

    chains[(手前の辺, 先の辺)] は、交差点の内部の長さ（車線の組ごとの値のうち最大）。長い方で引くので、
    車体が手前まで届くという判断は厳しい側になる。crossings_at は、歩行域につながる横断歩道。
    departure_inner[車線] は、その車線の始まりで発車した車の後ろが載る内部の車線の長さ（候補のうち最小）。
    SUMO は入ってくる内部の車線から1本を選び、それが転回なら後ろを載せない（MSVehicle::computeFurtherLanes）。
    どれを選ぶかは写さず、転回の接続が1本も無い車線だけを入れる。
    """
    lane_lengths, edge_lengths, edge_from, crossing_edges = {}, {}, {}, {}
    for edge in root.findall('edge'):
        name = edge.get('id')
        for lane in edge.findall('lane'):
            lane_lengths[lane.get('id')] = float(lane.get('length'))
        if edge.get('function') == 'crossing':
            crossing_edges[name] = frozenset(edge.get('crossingEdges', '').split())
        elif not name.startswith(':'):
            edge_from[name] = edge.get('from')
            edge_lengths[name] = max(float(lane.get('length')) for lane in edge.findall('lane'))
    following, entries, crossings_at = defaultdict(set), [], defaultdict(set)
    arriving = defaultdict(set)
    for link in root.findall('connection'):
        source, target, via = link.get('from'), link.get('to'), link.get('via')
        if source in crossing_edges or target in crossing_edges:
            for crossing, other in ((source, target), (target, source)):
                if crossing in crossing_edges:
                    crossings_at[other].add(crossing)
        elif via and source.startswith(':'):
            following[f"{source}_{link.get('fromLane')}"].add(via)
        elif via:
            entries.append((source, target, via))
            arriving[f"{target}_{link.get('toLane')}"].add((link.get('dir'), via))

    def chain(lane, seen=()):
        if lane in seen:
            raise ValueError('Cyclic internal lanes: ' + lane)
        return lane_lengths[lane] + max((chain(n, (*seen, lane)) for n in following.get(lane, ())), default=0.)
    chains = {}
    for source, target, via in entries:
        chains[source, target] = max(chains.get((source, target), 0.), chain(via))
    departure_inner = {lane: min(lane_lengths[via] for _, via in links) for lane, links in arriving.items()
                       if all(direction is not None and direction not in 'tT' for direction, _ in links)}
    return dict(departure_inner=departure_inner, lane_lengths=lane_lengths, edge_lengths=edge_lengths, edge_from=edge_from, chains=chains,
                crossing_edges=crossing_edges, crossings_at={k: frozenset(v) for k, v in crossings_at.items()})


def upstream_position(routes, version, index, edge):
    """V2: 5 -- 経路上で edge の1つ手前の (経路の版, 番号, 辺)。分からなければ None。

    経路の変更のあとは今の辺が先頭になるので、先頭にいるときは1つ前の版で同じ辺の手前を探す。
    同じ辺が何度も出て手前の辺が1つに決まらないときは、決めない。
    """
    if index > 0:
        return version, index - 1, routes[version][index - 1]
    for older in sorted((v for v in routes if v < version), reverse=True):
        places = [i for i, name in enumerate(routes[older]) if name == edge]
        if not places:
            return None
        before = {routes[older][i - 1] if i else None for i in places}
        if len(before) != 1:
            return None
        if before != {None}:
            return older, places[-1] - 1, before.pop()
    return None


def departed_at(routes, edge, depart_lane):
    """V2: 5 -- 車が edge から発車し、経路の初めの版で edge を1度しか通らないなら True。"""
    first = routes.get(min(routes), []) if routes else []
    return (bool(depart_lane) and depart_lane.rsplit('_', 1)[0] == edge
            and first[:1] == [edge] and first.count(edge) == 1)


def body_in_junctions(row, length, routes, topology, depart_lane=None):
    """V2: 5 -- 前端が row の位置にある車の車体が残っている交差点の一覧（前端のいる交差点は除く）。

    前端から車長だけ経路をさかのぼる。続きが分からないところで止める（届くとは言わない）。
    発車した辺まで戻っても車体が余るときは、SUMO はその辺の手前の交差点に後ろを載せる。通った辺は無いので
    entry_edge は None とし、その先へはさかのぼらない。
    """
    edge, front, travelled = row['road_id'], float(row['lane_position_m']), float(row['distance_m'])
    if not travelled >= 0:
        return []
    version, index = int(row['route_version']), int(row['route_index'])
    path = routes.get(version, [])
    if not 0 <= index < len(path):
        return []
    remaining = length - front
    if edge.startswith(':'):
        # 前端が次の交差点の中：手前の辺の終わりまで戻る（route_index は手前の辺を指す）。
        inner = topology['chains'].get((path[index], path[index + 1])) if index + 1 < len(path) else None
        lane = topology['lane_lengths'].get(row['lane_id'])
        if inner is None or lane is None:
            return []
        edge = path[index]
        remaining -= max(0., inner - lane) + topology['edge_lengths'][edge]
    elif path[index] != edge:
        return []
    found = []
    while remaining > 0 and edge in topology['edge_from']:
        previous = upstream_position(routes, version, index, edge)
        if previous is None and travelled < length and departed_at(routes, edge, depart_lane):
            inner = topology['departure_inner'].get(depart_lane)
            if inner is not None:
                found.append(dict(junction_id=topology['edge_from'][edge], exit_edge=edge, entry_edge=None,
                                  inside_m=round(min(remaining, inner), 2), reaches_entry_edge=False))
            break
        entry = previous[2] if previous else None
        inner = topology['chains'].get((entry, edge)) if entry else None
        if inner is None:
            break  # どの内部の辺を通ったか分からない。
        found.append(dict(junction_id=topology['edge_from'][edge], exit_edge=edge, entry_edge=entry,
                          inside_m=round(min(remaining, inner), 2), reaches_entry_edge=remaining > inner))
        version, index, edge = previous
        remaining -= inner + topology['edge_lengths'][edge]
    return found


class SpillbackGate:
    """V2: 5（技術追補3）-- 交差点の先で止まり、車体の後ろが交差点に残った車に塞がれた歩行者を見つける。

    TerminalPedestrianGate が塞ぐ車を見つけられなかった歩行者だけに使う。時刻の条件は同じ：歩行者が
    止まり始めた時刻以前から終了時刻まで、同じ辺で速さ0が1歩も途切れない。
    """

    def __init__(self, step_sec, end_sec):
        self.step_sec, self.end_sec = step_sec, end_sec
        self.vehicle_stops = {}

    def observe_vehicle(self, vehicle_id, edge, speed, observation_kind, now, row):
        if observation_kind != 'onroad' or speed != 0:
            self.vehicle_stops.pop(vehicle_id, None)
            return
        stop = self.vehicle_stops.get(vehicle_id)
        if stop and stop['edge'] == edge and stop['last_sec'] + self.step_sec == now:
            stop['last_sec'], stop['row'] = now, row
        else:
            self.vehicle_stops[vehicle_id] = {'edge': edge, 'first_sec': now, 'last_sec': now, 'row': row}

    def classify(self, unblocked, terminal_stops, routes, vehicle_lengths, topology, depart_lanes):
        """(はみ出した車に塞がれた歩行者, 残りの歩行者)。順は unblocked のまま。"""
        stops = {(s['actor_id'], s['edge']): s['stop'] for s in terminal_stops}
        by_junction = defaultdict(list)
        for vid, stop in sorted(self.vehicle_stops.items()):
            length = vehicle_lengths.get(vid)
            if stop['last_sec'] != self.end_sec or length is None:
                continue
            for part in body_in_junctions(stop['row'], length, routes.get(vid, {}), topology,
                                          depart_lanes.get(vid)):
                by_junction[part['junction_id']].append((vid, length, stop, part))
        blocked, remaining = [], []
        for item in unblocked:
            edge, stop = item['edge'], stops[item['actor_id'], item['edge']]
            junction = junction_of_internal_edge(edge)
            own = ({edge} if edge in topology['crossing_edges'] else topology['crossings_at'].get(edge, frozenset()))
            vehicles = []
            for vid, length, vehicle_stop, part in by_junction.get(junction, ()):
                if vehicle_stop['first_sec'] > stop['first_sec']:
                    continue
                body_edges = {part['exit_edge']} | ({part['entry_edge']} if part['reaches_entry_edge'] else set())
                crossings = sorted(c for c in own if topology['crossing_edges'][c] & body_edges)
                if crossings:
                    vehicles.append(dict(vehicle_id=vid, length_m=length, front_edge=vehicle_stop['edge'],
                                         front_position_m=float(vehicle_stop['row']['lane_position_m']),
                                         stop_start_sec=vehicle_stop['first_sec'], crossings=crossings, **part))
            if vehicles:
                blocked.append(dict(actor_id=item['actor_id'], edge=edge, junction_id=junction,
                                    stop_start_sec=stop['first_sec'], stop_duration_sec=stop['duration_sec'],
                                    blocking_vehicles=vehicles))
            else:
                remaining.append(item)
        return blocked, remaining
