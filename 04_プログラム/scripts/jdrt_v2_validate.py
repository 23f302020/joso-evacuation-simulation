"""Read-only checks over v2 native artifacts and stored v1 reference results."""
from collections import Counter, defaultdict
import csv
import gzip
import json
import math
from xml.etree import ElementTree as ET

from scripts.jdrt_corrected_dynamic_inputs import read_json, verify_shas
from scripts.jdrt_realtime_choice_inputs import read_csv, sha
from scripts.jdrt_v2_inputs import ROOT, WORKSPACE
from scripts.jdrt_v2_runtime import checked_directory


RESULTS = ('common_realization.csv', 'person_results.csv', 'request_results.csv',
           'vehicle_results.csv', 'facility_results.csv')
REQUIRED = set(RESULTS) | {'actor_observations.csv.gz', 'candidates.csv.gz', 'dispatch_cycles.csv.gz',
    'edge_observations.csv.gz', 'events.jsonl', 'progress.json', 'snapshot_actor_observations.csv.gz',
    'sumo.log', 'sumo_errors.log', 'transitions.csv.gz', 'tripinfo.xml', 'types.rou.xml'}


def indexed(items, field):
    table = {row[field]: row for row in items}
    if len(table) != len(items):
        raise ValueError(f'Duplicate {field}')
    return table


def read_gzip_rows(path):
    with gzip.open(path, 'rt', encoding='utf-8', newline='') as stream:
        yield from csv.DictReader(stream)


def audit_facilities(facilities, people, capacities, initial, events):
    admissions = Counter(row['terminal_id'] for row in people.values() if row['status'] == 'admitted')
    checks = dict(known_facilities=set(facilities) == set(capacities) and admissions.keys() <= facilities.keys())
    if not checks['known_facilities']:
        return checks
    held, occupied, claims = Counter(), Counter(initial), {}
    counted = set()
    for event in events:
        kind = event['event']
        if kind == 'facility_reservation':
            vid, target = event['vehicle_id'], event['terminal_id']
            members = frozenset(event['person_ids'])
            expected = occupied[target] + held[target] + len(members) <= capacities[target]
            if vid in claims or not members or len(members) != len(event['person_ids']) or event['reserved'] != expected:
                return dict(checks, reservations=False)
            if expected:
                held[target] += len(members)
                claims[vid] = target, members
        elif kind in ('facility_claim_released', 'facility_claim_admitted'):
            target, members = claims.pop(event['vehicle_id'])
            held[target] -= len(members)
            if kind == 'facility_claim_admitted':
                if (target, members) != (event['terminal_id'], frozenset(event['person_ids'])) or members & counted:
                    return dict(checks, reservations=False)
                counted.update(members)
                occupied[target] += len(members)
        elif kind == 'person_terminal' and event['status'] == 'admitted':
            pid, target = event['person_id'], event['terminal_id']
            if pid not in counted:
                if occupied[target] + held[target] >= capacities[target]:
                    return dict(checks, reservations=False)
                counted.add(pid)
                occupied[target] += 1
    checks['reservations'] = counted == {pid for pid, row in people.items() if row['status'] == 'admitted'}
    checks['facility_accounting'] = all(
        int(row['capacity']) == capacities[target] and int(row['admitted']) == admissions[target]
        and int(row.get('initial_occupancy', 0)) == initial[target]
        and int(row.get('reserved_at_horizon', 0)) == held[target]
        and occupied[target] == initial[target] + admissions[target]
        and occupied[target] + held[target] <= capacities[target]
        for target, row in facilities.items())
    return checks


def audit_passengers(requests, people, vehicles, events, setting, end):
    onboard, maximum, accepted, boarded = defaultdict(set), Counter(), set(), set()
    for event in events:
        pid = event.get('person_id')
        vid = event.get('vehicle_id')
        kind = event['event']
        if kind in ('request_accepted', 'pool_pickup_added'):
            if pid in accepted or pid not in requests or vid not in vehicles:
                return False, {}
            if kind == 'pool_pickup_added' and (
                    onboard[vid] != set(event['current_members'])
                    or not event['time_sec'] <= event['estimated_pickup_sec'] < float(requests[pid]['deadline_sec'])
                    or not event['estimated_completion_sec'] <= end):
                return False, {}
            accepted.add(pid)
        elif kind == 'drt_boarded':
            if pid in boarded or pid not in accepted or requests[pid]['vehicle_id'] != vid:
                return False, {}
            boarded.add(pid)
            onboard[vid].add(pid)
            maximum[vid] = max(maximum[vid], len(onboard[vid]))
            if event['onboard_count'] != len(onboard[vid]) or len(onboard[vid]) > setting['pool']:
                return False, {}
        elif kind == 'drt_alighted':
            if pid not in onboard[vid]:
                return False, {}
            onboard[vid].remove(pid)
            if event['onboard_count'] != len(onboard[vid]):
                return False, {}
        elif kind == 'actor_removed':
            onboard.pop(event['actor_id'], None)
    for pid, request in requests.items():
        person = people[pid]
        if (request['person_final_status'] != person['status'] or request['person_final_mode'] != person['mode']
                or request['terminal_id'] != person['terminal_id']
                or bool(request['accepted_sec']) != (pid in accepted)
                or bool(request['boarded_sec']) != (pid in boarded)):
            return False, {}
        if request['boarding_started_sec'] and not (
                float(request['received_sec']) <= float(request['accepted_sec']) <= float(request['boarding_started_sec'])
                < float(request['deadline_sec'])):
            return False, {}
    return all(int(v['maximum_onboard']) == maximum[vid] for vid, v in vehicles.items()), maximum


def reference_comparison(folder, manifest, reference):
    parent = read_json(reference / 'manifest.json')
    if (not manifest['operation_variant']['legacy'] or not manifest['full_cohort_technical_replay']
            or parent['registration_id'] != 'joso_jdrt_corrected_dynamic_v1'
            or parent['status'] != 'COMPLETED' or parent.get('purpose') != 'core'
            or any(parent[key] != manifest[key] for key in (
                'scenario', 'destination_policy', 'demand_level', 'seed', 'end_sec', 'step_sec'))):
        raise ValueError('Reference must be a matching v1 full-horizon result')
    archive = parent['runtime_sha256']
    current = manifest['runtime_sha256']
    same_runtime = all(archive[key] == current[key] for key in ('sumo_binary', 'toolchain_manifest_sha256'))
    verify_shas(reference, {name: parent['output_sha256'][name] for name in RESULTS})
    return dict(run_id=parent['run_id'], same_toolchain=same_runtime,
                source_input_manifest_sha256=parent['input_manifest_sha256'],
                table_byte_equality={name: sha(folder / name) == sha(reference / name) for name in RESULTS})


def compare_figure40(binding, run_id):
    folder = checked_directory(WORKSPACE, 'smoke', run_id)
    manifest = read_json(folder / 'manifest.json')
    targets = binding.parameters['v2']['figure40_edges']
    if (not targets or manifest.get('setting') != 'C0' or manifest.get('status') != 'COMPLETED'
            or manifest.get('purpose') != 'smoke' or manifest.get('scenario') != 'R0'
            or manifest['implementation_sha256'] != binding.implementation
            or manifest['input_manifest_sha256'] != sha(binding.inputs / 'manifest.json')):
        raise ValueError('Figure 40 comparison requires a current C0 technical run and accepted observation mapping')
    check = validate_run(binding, run_id, 'smoke')
    if check['status'] != 'PASS':
        raise ValueError('C0 technical output must pass validation before comparison')
    by_edge = defaultdict(list)
    metrics = {}
    for target in targets:
        key = target['site_id'], target['window_start_sec'], target['window_end_sec']
        if (key in metrics or not key[1] < key[2] or not target['edges']
                or len(target['edges']) != len(set(target['edges']))):
            raise ValueError('Invalid Figure 40 site/time/edge mapping')
        metrics[key] = {'target': target, 'records': 0, 'samples': 0, 'speed_sum_mps': 0.,
                        'closed_records': 0, 'first_sec': None, 'last_sec': None}
        for edge in target['edges']:
            by_edge[edge].append(key)
    for row in read_gzip_rows(folder / 'edge_observations.csv.gz'):
        if row['mode'] not in ('car', 'background'):
            continue
        at = float(row['time_sec'])
        for key in by_edge.get(row['edge_id'], ()):
            if not key[1] <= at < key[2]:
                continue
            metric = metrics[key]
            metric['records'] += 1
            if row['closed'] == 'True':
                metric['closed_records'] += 1
                continue
            count = int(row['traffic_count'])
            if count:
                metric['samples'] += count
                metric['speed_sum_mps'] += count * float(row['traffic_mean_speed_mps'])
                metric['first_sec'] = at if metric['first_sec'] is None else min(metric['first_sec'], at)
                metric['last_sec'] = at if metric['last_sec'] is None else max(metric['last_sec'], at)
    results = []
    for metric in metrics.values():
        total = metric.pop('speed_sum_mps')
        metric['model_speed_kmh'] = 3.6 * total / metric['samples'] if metric['samples'] else None
        results.append(metric)
    return dict(status='COMPARISON_PREPARED', run_id=run_id, source_manifest_sha256=check['manifest_sha256'],
                research_adoption_permitted=False, site_windows=results)


def validate_run(binding, run_id, purpose, reference=None):
    folder = checked_directory(WORKSPACE, 'smoke' if purpose == 'smoke' else 'technical', run_id)
    if purpose == 'fixture':
        folder /= 'execution'
    manifest = read_json(folder / 'manifest.json')
    report = dict(status='INVALID', run_id=run_id, purpose=purpose, research_adoption_permitted=False,
                  manifest_sha256=sha(folder / 'manifest.json'))
    if manifest['status'] != 'COMPLETED':
        return dict(report, execution_status=manifest['status'])
    inputs = ROOT / manifest['input_directory']
    parameter = ROOT / manifest['parameter_path']
    expected_inputs = folder.parent / 'fixture_inputs' if purpose == 'fixture' else binding.inputs
    source = read_json(expected_inputs / 'manifest.json')
    if (inputs.resolve() != expected_inputs or not parameter.resolve().is_relative_to(ROOT)
            or parameter != (expected_inputs / 'fixture_parameters.json' if purpose == 'fixture'
                             else binding.parameter_path)
            or sha(parameter) != manifest['parameter_sha256']
            or sha(inputs / 'manifest.json') != manifest['input_manifest_sha256']
            or manifest['research_adoption_permitted'] is not False
            or manifest['run_id'] != run_id or manifest['purpose'] != purpose
            or manifest['runtime_sha256']['toolchain_manifest_sha256'] != binding.input_manifest['toolchain_manifest_sha256']
            or REQUIRED != set(manifest['output_sha256'])
            or REQUIRED | {'manifest.json'} != {p.name for p in folder.iterdir() if p.is_file()}
            or manifest['implementation_sha256'] != manifest['implementation_archive_sha256']):
        raise ValueError('Run manifest, output set, toolchain or input binding mismatch')
    verify_shas(inputs, source['artifacts'])
    verify_shas(folder, manifest['output_sha256'])
    cfg = read_json(parameter) if purpose == 'fixture' else binding.parameters
    for name, digest in manifest['implementation_archive_sha256'].items():
        path = folder / 'implementation' / name
        if name not in binding.implementation or not path.resolve().is_relative_to(folder) or sha(path) != digest:
            raise ValueError('Implementation archive mismatch')
    setting = cfg['v2']['settings'][manifest['setting']]
    checks = dict(current_implementation=manifest['implementation_sha256'] == binding.implementation,
                  bound_setting=setting == manifest['operation_variant'])
    realized = indexed(read_csv(folder / RESULTS[0]), 'person_id')
    people = indexed(read_csv(folder / RESULTS[1]), 'person_id')
    requests = indexed(read_csv(folder / RESULTS[2]), 'person_id')
    vehicles = indexed(read_csv(folder / RESULTS[3]), 'vehicle_id')
    facilities = indexed(read_csv(folder / RESULTS[4]), 'terminal_id')
    trips = indexed([trip.attrib for trip in ET.parse(folder / 'tripinfo.xml').getroot().findall('tripinfo')], 'id')
    events = [json.loads(line) for line in (folder / 'events.jsonl').read_text(encoding='utf-8').splitlines()]
    census_state = manifest['summary']
    end, step = manifest['end_sec'], manifest['step_sec']
    checks['people_accounting'] = (people.keys() == realized.keys()
        and requests.keys() <= people.keys()
        and Counter(p['status'] for p in people.values()) == census_state['states']
        and Counter(p['person_type'] for p in realized.values()) == census_state['type_counts']
        and all(people[pid]['person_type'] == p['person_type'] for pid, p in realized.items()))
    checks['eligibility_clock'] = all(
        pid not in requests and not row['depart_sec']
        for pid, row in people.items() if row['status'] in ('pre_start_excluded', 'undeparted'))
    caps = {r['terminal_id']: int(r['capacity']) for r in read_csv(inputs / 'terminals.csv') if r['kind'] == 'facility'}
    initial = dict.fromkeys(caps, 0) if setting['legacy'] else cfg['v2']['initial_occupancy']
    checks.update(audit_facilities(facilities, people, caps, initial, events))
    checks['passenger_accounting'], maximum = audit_passengers(requests, people, vehicles, events, setting, end)
    counts = Counter(row['kind'] for row in vehicles.values())
    checks['fleet_count'] = counts['drt'] == setting['fleet']
    checks['native_tripinfo'] = (trips.keys() <= vehicles.keys() and all(
        math.isclose(float(trip['routeLength']), float(vehicles[vid]['distance_m']), rel_tol=0, abs_tol=1e-6)
        and 'teleport' not in trip.get('vaporized', '').lower()
        for vid, trip in trips.items()))
    checks['native_and_subscription_gates'] = ((folder / 'sumo_errors.log').stat().st_size == 0
        and all(census_state['counts'][key] == 0 for key in (
            'teleports', 'collisions', 'missing_vehicle_subscriptions', 'missing_person_subscriptions')))
    checks['simulation_clock'] = (census_state['counts']['steps'] == end / step
        and all(0 <= event['time_sec'] <= end for event in events)
        and all(a['time_sec'] <= b['time_sec'] for a, b in zip(events, events[1:])))
    closure = {(e['edge_id'], e['mode']): e['scheduled_sec'] for e in events if e['event'] == 'closure_applied'}
    transition_count = 0
    closed_entry, ambiguous = False, False
    for row in read_gzip_rows(folder / 'transitions.csv.gz'):
        transition_count += 1
        at = closure.get((row['to_edge'], row['mode']))
        closed_entry |= row['kind'] == 'closed_entry' or (at is not None and float(row['time_upper_sec']) >= at)
        ambiguous |= row['ambiguous'] != 'False'
    checks['closures_and_transitions'] = (not closed_entry and not ambiguous
                                          and transition_count == census_state['counts']['transition_rows'])
    parked_at_depot = defaultdict(set)
    actor_invalid = False
    for row in read_gzip_rows(folder / 'actor_observations.csv.gz'):
        actor, kind = row['actor_id'], row['kind']
        actor_invalid |= (actor not in people if kind == 'walk'
                          else actor not in vehicles or vehicles[actor]['kind'] != kind)
        if (kind == 'drt' and row['road_id'] == source['depot_edge'] and row['observation_kind'] == 'parked'
                and int(row['stop_state']) & 2):
            parked_at_depot[row['time_sec']].add(actor)
    checks['known_actor_observations'] = not actor_invalid
    simultaneous = max(map(len, parked_at_depot.values()), default=0)
    if purpose == 'fixture':
        checks['fixture_depot_fleet'] = simultaneous == setting['fleet']
        checks['fixture_private_overflow'] = any(e['event'] == 'terminal_reassigned'
            and e.get('reason') == 'private_capacity_overflow' for e in events)
        checks['fixture_background_reroute'] = any(e['event'] == 'background_reroute' for e in events)
        if manifest['setting'] == 'C4':
            checks['fixture_three_onboard'] = max(maximum.values(), default=0) == setting['pool']
        if setting['overflow_drt']:
            checks['fixture_drt_overflow'] = any(e['event'] == 'terminal_reassigned'
                and e.get('reason') == 'drt_capacity_overflow' for e in events)
    if reference is not None:
        comparison = reference_comparison(folder, manifest, reference)
        checks['v1_replay'] = comparison['same_toolchain'] and all(comparison['table_byte_equality'].values())
        report['v1_comparison'] = comparison
    report.update(status='PASS' if all(checks.values()) else 'INVALID', checks=checks,
                  observed_simultaneous_depot_parking=simultaneous, vehicle_counts=dict(counts),
                  maximum_onboard=max(maximum.values(), default=0))
    return report
