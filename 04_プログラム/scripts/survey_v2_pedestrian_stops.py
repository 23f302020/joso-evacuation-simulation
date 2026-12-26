"""Read-only survey (technical amendment 4): would the terminal-pedestrian rules explain every long stop of a run?

The validator judges only pedestrians still standing at the end. This tool asks the same question for every
long stop inside a junction, also those that ended earlier, so that a kind of blocking the rules do not know
shows up before a cell stops on it. It reads one run folder (or a copy) and prints counts, IDs, places and
times only: no result value. It writes nothing and is not part of the bound implementation.

Rule 5 (one spilled-back vehicle) is not applied, so a stop only rule 5 explains is listed too.
A stop that ended is judged up to MARGIN_SEC before its end: the last seconds belong to the restart.
"""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import sys
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import jdrt_v2_actor_audit as audit  # noqa: E402

MARGIN_SEC = 15.


def read_routes(folder, inputs):
    routes, events = defaultdict(dict), []
    with (folder / 'events.jsonl').open(encoding='utf-8') as stream:
        for line in stream:
            e = audit.v2_event(json.loads(line))
            if e['event'] == 'walk_plan':
                events.append(e)
            if e['event'] in ('private_departure_requested', 'private_reroute', 'drt_route', 'cancel_wait_route'):
                routes[e['vehicle_id']][e['route_version']] = e['route']
    depot = json.loads((inputs / 'manifest.json').read_text(encoding='utf-8'))['depot_edge']
    for row in audit.rows(folder / 'vehicle_results.csv'):
        if row['kind'] == 'drt':
            routes[row['vehicle_id']].setdefault(0, [depot])
    return routes, audit.walk_plans(events)


def pedestrian_stops(folder, step_sec, end_sec, walk_mps, minimum_sec):
    """Every stop inside a junction of at least minimum_sec, on its last edge."""
    current, stops = {}, []

    def close(actor):
        edge, stop, last = current.pop(actor)
        if last - stop['first_sec'] >= minimum_sec:
            stops.append(dict(actor_id=actor, edge=edge, first_sec=stop['first_sec'], ended_sec=last,
                              last_sec=last if last == end_sec else last - MARGIN_SEC, walk_mps=walk_mps[actor]))
    for row in audit.stream_rows(folder / 'actor_observations.csv.gz'):
        if row['kind'] != 'walk':
            continue
        now, actor = float(row['time_sec']), row['actor_id']
        before = current.get(actor)
        stop = audit.internal_pedestrian_stop(row['road_id'], float(row['speed_mps']), row['status'], now, step_sec,
                                              before and before[1])
        if before and (stop is None or stop['first_sec'] != before[1]['first_sec'] or before[0] != row['road_id']):
            close(actor)
        if stop is not None:
            current[actor] = (row['road_id'], stop, now)
    for actor in list(current):
        close(actor)
    return stops


def survey(folder, minimum_sec=60.):
    folder = Path(folder).resolve()
    manifest = json.loads((folder / 'manifest.json').read_text(encoding='utf-8'))
    inputs, step = audit.ROOT / manifest['input_directory'], manifest['step_sec']
    types = {t.get('id'): t.attrib for t in ET.parse(folder / 'types.rou.xml').getroot().iter('vType')}
    walk = {r['person_id']: float(types.get('walk_' + r['person_type'], {}).get('maxSpeed', 1.))
            for r in audit.rows(folder / 'person_results.csv')}
    stops = pedestrian_stops(folder, step, manifest['end_sec'], walk, max(minimum_sec, 2 * MARGIN_SEC))
    result = dict(run_id=manifest['run_id'], minimum_sec=max(minimum_sec, 2 * MARGIN_SEC), long_stops=len(stops))
    if not stops:
        return dict(result, one_standing_vehicle=0, occupied_crossing=0, unexplained=[])
    root = ET.parse(inputs / 'bounded.net.xml').getroot()
    topology = audit.spillback_topology(root)
    lengths = {k: float(v['length']) for k, v in types.items() if 'length' in v}
    trips = {t.get('id'): t.attrib for t in ET.parse(folder / 'tripinfo.xml').getroot().findall('tripinfo')}
    routes, plans = read_routes(folder, inputs)
    gate = audit.OccupiedCrossingGate(stops, root, topology, step, plans)
    wanted = {audit.junction_of_internal_edge(s['edge']) for s in stops}
    standing, intervals = {}, defaultdict(list)  # rule 4: one vehicle standing inside the junction all the time
    for row in audit.stream_rows(folder / 'actor_observations.csv.gz'):
        if row['kind'] == 'walk':
            gate.observe_walk(row)
            continue
        vid, now = row['actor_id'], float(row['time_sec'])
        trip = trips.get(vid, {})
        gate.observe_vehicle(vid, row, lengths.get(trip.get('vType')), routes.get(vid, {}), trip.get('departLane'))
        junction = (audit.junction_of_internal_edge(row['road_id'])
                    if row['observation_kind'] == 'onroad' and float(row['speed_mps']) == 0 else None)
        old = standing.get(vid)
        if old and (junction != old[0] or now != old[2] + step):
            intervals[old[0]].append(standing.pop(vid))
        if junction in wanted:
            standing[vid] = (junction, standing.get(vid, (0, now))[1], now)
    for old in standing.values():
        intervals[old[0]].append(old)
    one, crossing, unexplained = 0, 0, []
    for stop, found in zip(stops, gate.classify()):
        if any(first <= stop['first_sec'] and last >= stop['last_sec']
               for _, first, last in intervals[audit.junction_of_internal_edge(stop['edge'])]):
            one += 1
        elif found is not None and found['accepted']:
            crossing += 1
        else:
            unexplained.append(dict({k: stop[k] for k in ('actor_id', 'edge', 'first_sec', 'ended_sec')}, rule_6=found))
    return dict(result, one_standing_vehicle=one, occupied_crossing=crossing, unexplained=unexplained)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--run', type=Path, required=True, help='run folder or a copy; only read')
    parser.add_argument('--minimum-sec', type=float, default=60.)
    args = parser.parse_args()
    print(json.dumps(survey(args.run, args.minimum_sec), ensure_ascii=False, indent=2))
