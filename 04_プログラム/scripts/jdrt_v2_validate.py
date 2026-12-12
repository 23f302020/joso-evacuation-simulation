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
from scripts.jdrt_v2_policy import fleet_classes, passenger_seats_bound, primary_outcome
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


def audit_type4(people, realized, summary):
    """Primary metric recomputed from person rows over the fixed all-Type4 denominator."""
    outcomes = Counter(primary_outcome(row['status']) for row in people.values() if row['person_type'] == 'type4')
    denominator = sum(1 for row in realized.values() if row['person_type'] == 'type4')
    return (outcomes == Counter(summary['type4_outcomes']) and sum(outcomes.values()) == denominator
            == summary['type4_denominator'])


def audit_background(vehicles, events, recorded):
    """Inserted = exited + remaining + removed; every created trip is inserted or refused once."""
    rows = {vid: row for vid, row in vehicles.items() if row['kind'] == 'background'}
    seen = defaultdict(list)
    for event in events:
        if event['event'] in ('background_departure_requested', 'background_not_inserted', 'background_exited'):
            seen[event['event']].append(event['vehicle_id'])
        elif event['event'] == 'actor_removed' and event['actor_id'] in rows:
            seen['removed'].append(event['actor_id'])
    if any(len(ids) != len(set(ids)) or not set(ids) <= rows.keys() for ids in seen.values()):
        return False
    inserted, refused = set(seen['background_departure_requested']), set(seen['background_not_inserted'])
    exited, removed = set(seen['background_exited']), set(seen['removed'])
    remaining = {vid for vid, row in rows.items() if row['status'] in ('pending', 'travelling')}
    never_due = {vid for vid, row in rows.items() if row['status'] == 'not_ready'}
    return (not inserted & refused and not exited & removed and not (exited | removed) & remaining
            and inserted == exited | removed | remaining
            and len(inserted) + len(refused) + len(never_due) == len(rows) == recorded['created']
            and recorded['created'] <= recorded['scaled']
            and all(rows[vid]['status'] == 'arrived' for vid in exited)
            and all(rows[vid]['status'] == 'stranded' for vid in removed | refused))


def audit_arrival_decisions(events, vehicle_ids):
    """K4/W: vehicle reservations happen only on the approach or at the arrival check."""
    anchors = set()
    for event in events:
        if event['event'] == 'facility_arrival_decision':
            length, index = event['route_length'], event['route_index']
            if not (0 <= index < length and index >= length - 2):
                return False
            anchors.add((event['time_sec'], event['vehicle_id']))
        elif event['event'] == 'facility_arrival_check':
            anchors.add((event['time_sec'], event['vehicle_id']))
    return all((event['time_sec'], event['vehicle_id']) in anchors for event in events
               if event['event'] == 'facility_reservation' and event['vehicle_id'] in vehicle_ids)


def audit_missed_decisions(recorded, events):
    """Gate (K4/W): no crew reaches a facility without its approach decision.

    `recorded` is the executor's counter; it must agree with the arrival-check events and be zero.
    """
    missed = sum(1 for event in events
                 if event['event'] == 'facility_arrival_check' and event.get('prior_decision') is None)
    return recorded == missed == 0


def audit_recheck_path(recorded, events):
    """Fixture with the approach decision skipped: every crew is decided by the arrival re-check.

    The executor's counter equals the re-check events without a prior decision, there is at least
    one, no approach decision exists, and each re-check is followed in the same tick by exactly
    one reservation for that crew.
    """
    checks = [e for e in events if e['event'] == 'facility_arrival_check']
    missed = [e for e in checks if e.get('prior_decision') is None]
    reservations = Counter((e['time_sec'], e['vehicle_id']) for e in events
                           if e['event'] == 'facility_reservation')
    return (recorded == len(missed) == len(checks) >= 1
            and not any(e['event'] == 'facility_arrival_decision' for e in events)
            and all(reservations[(e['time_sec'], e['vehicle_id'])] == 1 for e in checks)
            and sum(reservations.values()) == len(checks))


def audit_reservation_pairing(events, people):
    """Each granted reservation ends once: admitted with the same crew at the same facility, or released.

    Returns (ok, counts). Admitted crews must end as `admitted` at that facility.
    """
    open_claims, counts = {}, Counter(reserved=0, admitted=0, released=0)
    for event in events:
        kind = event['event']
        if kind == 'facility_reservation' and event['reserved']:
            if event['vehicle_id'] in open_claims:
                return False, dict(counts)
            open_claims[event['vehicle_id']] = (event['terminal_id'], frozenset(event['person_ids']),
                                                event['time_sec'])
            counts['reserved'] += 1
        elif kind == 'facility_claim_admitted':
            claim = open_claims.pop(event['vehicle_id'], None)
            members = frozenset(event['person_ids'])
            if (claim is None or claim[:2] != (event['terminal_id'], members) or event['time_sec'] < claim[2]
                    or any(people.get(pid, {}).get('status') != 'admitted'
                           or people[pid]['terminal_id'] != event['terminal_id'] for pid in members)):
                return False, dict(counts)
            counts['admitted'] += 1
        elif kind == 'facility_claim_released':
            claim = open_claims.pop(event['vehicle_id'], None)
            if (claim is None or claim[0] != event.get('terminal_id')
                    or event['time_sec'] < claim[2]):
                return False, dict(counts)
            counts['released'] += 1
    counts['open_at_horizon'] = len(open_claims)
    return True, dict(counts)


def facility_peak_occupancy(events, initial):
    """Highest occupancy reached at each facility, replayed from admission events."""
    occupied, peak, via_claim = Counter(initial), Counter(initial), set()
    for event in events:
        if event['event'] == 'facility_claim_admitted':
            target = event['terminal_id']
            occupied[target] += len(event['person_ids'])
            via_claim.update(event['person_ids'])
        elif (event['event'] == 'person_terminal' and event['status'] == 'admitted'
              and event['person_id'] not in via_claim):
            target = event['terminal_id']
            occupied[target] += 1
        else:
            continue
        peak[target] = max(peak[target], occupied[target])
    return dict(peak)


EXIT_REASONS = {'directional_exit', 'directional_fallback_nearest',
                'private_capacity_overflow', 'drt_capacity_overflow'}


def audit_exit_targets(events, eligible, classification):
    """Every exit is eligible; K3 rules agree with the direction table (fallback only off-direction)."""
    for event in events:
        if event['event'] != 'terminal_reassigned':
            continue
        target, reason = event['terminal_id'], event.get('reason')
        if target not in eligible or reason not in EXIT_REASONS:
            return False
        direction = event.get('direction')
        if reason == 'directional_exit' and (not direction or classification.get(target) != direction):
            return False
        if reason == 'directional_fallback_nearest' and (not direction or classification.get(target) == direction):
            return False
    return True


def audit_fleet(vehicles, setting, composition):
    drt = [row for row in vehicles.values() if row['kind'] == 'drt']
    if not drt:
        return setting['fleet'] == 0
    seats = passenger_seats_bound(composition['classes'], composition['capacity_includes_driver'])
    return (Counter(row['vehicle_class'] for row in drt) == Counter(fleet_classes(composition['mix'], len(drt)))
            and all(int(row['passenger_capacity']) == min(setting['pool'], seats[row['vehicle_class']])
                    for row in drt))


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
        for pid, row in people.items() if row['status'] in ('evacuated_before_start', 'undeparted'))
    caps = {r['terminal_id']: int(r['capacity']) for r in read_csv(inputs / 'terminals.csv') if r['kind'] == 'facility'}
    v2 = cfg['v2']
    initial = (dict.fromkeys(caps, 0) if setting['legacy']
               else v2['initial_occupancy']['levels'][setting['occupancy']])
    checks.update(audit_facilities(facilities, people, caps, initial, events))
    checks['passenger_accounting'], maximum = audit_passengers(requests, people, vehicles, events, setting, end)
    counts = Counter(row['kind'] for row in vehicles.values())
    checks['fleet_count'] = counts['drt'] == setting['fleet']
    branch = source.get('capacity_branch', 'full') if purpose == 'fixture' else None
    recheck = branch is not None and branch.startswith('recheck')
    # The fixture-only switch that skips approach decisions never reaches a smoke or core run.
    checks['fixture_switch_scope'] = (
        manifest.get('fixture_skip_approach_decision', False) is recheck
        and (purpose == 'fixture' or 'fixture_skip_approach_decision' not in v2))
    if not setting['legacy']:
        version = setting['exit_version']
        version_rows = read_csv(inputs / v2['outside_safety']['version_file'])
        eligible = {r['terminal_id'] for r in version_rows if r['eligible_' + version] == 'True'}
        basis = {r['terminal_id'] for r in read_csv(inputs / v2['outside_safety']['classification_file'])
                 if r['eligible_destination'] == 'True'}
        unbuffered = [name for name, spec in v2['outside_safety']['exit_versions'].items()
                      if spec['max_buffer_m'] == 0]
        checks['exit_version'] = (manifest['exit_version'] == version and bool(eligible) and len(unbuffered) == 1
                                  and basis == {r['terminal_id'] for r in version_rows
                                                if r['eligible_' + unbuffered[0]] == 'True'})
        expected = f"pop_{setting['warning_home']}_common_realization_seed{manifest['seed']}.csv"
        source_people = {r['person_id']: r['person_type'] for r in read_csv(inputs / expected)}
        checks['population_file'] = (manifest['population_file'] == expected
                                     and source_people == {pid: row['person_type'] for pid, row in realized.items()})
        checks['type4_fixed_denominator'] = audit_type4(people, realized, census_state)
        checks['background_conservation'] = audit_background(vehicles, events, census_state['background'])
        checks['arrival_decisions'] = audit_arrival_decisions(
            events, {vid for vid, row in vehicles.items() if row['kind'] in ('car', 'drt')})
        checks['eligible_exit_targets'] = audit_exit_targets(
            events, eligible, v2['outflow']['accepted_boundary_classification'] or {}) and set(
            manifest['eligible_exits']) == eligible
        checks['fleet_composition'] = audit_fleet(vehicles, setting, v2['fleet_composition'])
        # Gate for fixtures, real-network smokes and core runs alike: a missed approach decision fails.
        if recheck:
            # Only the re-check fixture expects missed approach decisions, all decided on arrival.
            checks['fixture_arrival_recheck_path'] = audit_recheck_path(
                census_state['counts']['arrival_without_decision'], events)
        else:
            checks['arrival_without_decision_zero'] = audit_missed_decisions(
                census_state['counts']['arrival_without_decision'], events)
        checks['reservation_arrival_pairing'], pairs = audit_reservation_pairing(events, people)
        report['reservation_pairs'] = pairs
        peak = facility_peak_occupancy(events, initial)
        checks['occupancy_within_capacity'] = all(peak.get(key, 0) <= cap for key, cap in caps.items())
        report['peak_occupancy'] = peak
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
        decided = [e for e in events if e['event'] == 'facility_arrival_decision' and e['decision'] == 'full_to_exit']
        kinds = {vid: row['kind'] for vid, row in vehicles.items()}
        checks['fixture_depot_fleet'] = simultaneous == setting['fleet']
        report['fixture_capacity_branch'] = branch
        if branch == 'full':
            checks['fixture_private_overflow'] = any(e['event'] == 'terminal_reassigned'
                and e.get('reason') == 'private_capacity_overflow' for e in events)
            # The full shelter is found on the approach edge, never at the origin.
            checks['fixture_private_on_approach'] = any(kinds[e['vehicle_id']] == 'car' and e['route_index'] >= 1
                                                        for e in decided)
            checks['fixture_private_exit_arrival'] = any(
                e['event'] == 'private_overflow_arrival' for e in events) and all(
                people[pid]['status'] == 'boundary_exit' for pid, row in realized.items() if row['base_mode'] == 'car')
        elif branch == 'open':
            # The shelter has room: reserved on the approach, then admitted on arrival, one to one.
            granted = [e for e in events if e['event'] == 'facility_arrival_decision'
                       and e['decision'] == 'reserved' and e['route_index'] >= 1]
            admitted = {e['vehicle_id']: e for e in events if e['event'] == 'facility_claim_admitted'}

            def accepted(kind):
                return any(kinds[e['vehicle_id']] == kind and e['vehicle_id'] in admitted
                           and all(people[pid]['status'] == 'admitted'
                                   for pid in admitted[e['vehicle_id']]['person_ids']) for e in granted)
            checks['fixture_open_private_reserved_admitted'] = accepted('car')
            checks['fixture_open_pairs_closed'] = (pairs['reserved'] == pairs['admitted'] >= 1
                                                   and pairs['released'] == pairs['open_at_horizon'] == 0)
            checks['fixture_open_no_private_overflow'] = not any(
                e['event'] == 'terminal_reassigned' and e.get('reason') == 'private_capacity_overflow'
                for e in events)
            if setting['overflow_drt']:
                checks['fixture_open_drt_reserved_admitted'] = accepted('drt')
        elif recheck:
            # Arrival re-check end to end: no rerouting; admitted with room, rejected when full.
            rechecked = [e for e in events if e['event'] == 'facility_arrival_check']
            crews = {(e['time_sec'], e['vehicle_id']): e for e in events if e['event'] == 'facility_reservation'}
            expected_kinds = {'car', 'drt'} if setting['overflow_drt'] and setting['fleet'] else {'car'}

            def settled(e):
                # A crew granted on arrival is admitted; a refused crew is rejected as one party.
                crew = crews[e['time_sec'], e['vehicle_id']]
                outcome = 'admitted' if crew['reserved'] else 'capacity_rejected'
                return all(people[pid]['status'] == outcome for pid in crew['person_ids'])
            granted_kinds = {kinds[e['vehicle_id']] for e in rechecked if crews[e['time_sec'], e['vehicle_id']]['reserved']}
            checks['fixture_recheck_crews'] = (
                {kinds[e['vehicle_id']] for e in rechecked} == expected_kinds and all(map(settled, rechecked))
                and granted_kinds == (expected_kinds if branch == 'recheck_open' else set()))
            checks['fixture_recheck_no_reroute'] = not any(
                e['event'] == 'terminal_reassigned' and e.get('reason') in (
                    'private_capacity_overflow', 'drt_capacity_overflow') for e in events)
            checks['fixture_recheck_pairs'] = (
                pairs['reserved'] == pairs['admitted'] == sum(crews[e['time_sec'], e['vehicle_id']]['reserved'] for e in rechecked)
                and pairs['released'] == pairs['open_at_horizon'] == 0)
        else:
            raise ValueError('Unknown fixture capacity branch')
        # K3: the fixture's drawn direction has no exit, so the car must fall back to the nearest one.
        checks['fixture_directional_fallback'] = any(
            e['event'] == 'outflow_destination' and e['rule'] == 'directional_fallback_nearest'
            and e['terminal_id'] for e in events) and any(
            e['event'] == 'terminal_reassigned' and e.get('reason') == 'directional_fallback_nearest' for e in events)
        checks['fixture_background_reroute'] = any(e['event'] == 'background_reroute' for e in events)
        checks['fixture_background_scaled'] = census_state['background']['scaled'] == math.floor(
            census_state['background']['registered'] * census_state['background']['factor'] + .5)
        if setting['pool'] > 1 and not setting['type4_first']:
            # As before (old C4 only): with Q the pooled pickup jumps to the farther Type4 origin
            # on the one-way synthetic edge, so the Type3 request behind it cannot be reached.
            checks['fixture_three_onboard'] = max(maximum.values(), default=0) == max(
                int(row['passenger_capacity']) for row in vehicles.values() if row['kind'] == 'drt')
        if setting['overflow_drt'] and branch == 'full':
            checks['fixture_drt_overflow'] = any(e['event'] == 'terminal_reassigned'
                and e.get('reason') == 'drt_capacity_overflow' for e in events) and any(
                kinds[e['vehicle_id']] == 'drt' for e in decided)
    if reference is not None:
        comparison = reference_comparison(folder, manifest, reference)
        checks['v1_replay'] = comparison['same_toolchain'] and all(comparison['table_byte_equality'].values())
        report['v1_comparison'] = comparison
    if not setting['legacy']:
        # Also gated above (`arrival_without_decision_zero`).
        report['arrival_without_decision'] = census_state['counts']['arrival_without_decision']
        report['type4_outcomes'] = census_state['type4_outcomes']
    report.update(status='PASS' if all(checks.values()) else 'INVALID', checks=checks,
                  observed_simultaneous_depot_parking=simultaneous, vehicle_counts=dict(counts),
                  maximum_onboard=max(maximum.values(), default=0))
    return report
