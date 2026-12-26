"""Read-only checks over v2 native artifacts and stored v1 reference results."""
from collections import Counter, defaultdict
import csv
import gzip
import json
import math
import os
import re
from pathlib import Path
from xml.etree import ElementTree as ET

from scripts.jdrt_corrected_dynamic_inputs import read_json, verify_shas
from scripts.jdrt_realtime_choice_inputs import read_csv, sha
from scripts.jdrt_realtime_choice_validate import (
    NATIVE_BRAKING_PATTERN, native_braking_receipt, native_braking_settings,
    parked_current_closure_abort, native_walking_version_supported, walk_replacement_contract,  # V2 amendment 2
)
from scripts.jdrt_choice_toolchain import MANIFEST_ENV
from scripts.jdrt_v2_actor_audit import audit_actor_stream
from scripts.jdrt_v2_background import conserved as sampler_conserved, sampler_fit_passes
from scripts.jdrt_v2_evidence import FILES as EVIDENCE_FILES, split_background, start_closed_edges
from scripts.jdrt_v2_inputs import ROOT, WORKSPACE
from scripts.jdrt_v2_policy import fleet_classes, passenger_seats_bound, pool_hazard_clear, primary_outcome
from scripts.jdrt_v2_runtime import checked_directory, run_folder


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
    reporting = summary.get('type4_success_reporting', {})
    return (outcomes == Counter(summary['type4_outcomes']) and sum(outcomes.values()) == denominator
            == summary['type4_denominator']
            and reporting.get('admitted_only') == outcomes['admitted']
            and reporting.get('admitted_or_boundary_exit') == outcomes['admitted'] + outcomes['boundary_exit'])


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


def audit_exit_targets(events, eligible, classification, feet=frozenset()):
    """Every exit is eligible; K3 rules agree with the direction table (fallback only off-direction).

    Kinu bridge feet are allowed only as the directional exit of a west-bound car (2026-12-12);
    the K3 fallback and K4/W overflow re-routing use only the 13/4 eligible exits.
    """
    for event in events:
        if event['event'] != 'terminal_reassigned':
            continue
        target, reason = event['terminal_id'], event.get('reason')
        if reason not in EXIT_REASONS:
            return False
        if target in feet:
            if reason != 'directional_exit' or event.get('direction') != 'W':
                return False
        elif target not in eligible:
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


V1_REGISTRATION = 'joso_jdrt_corrected_dynamic_v1'
REFERENCE_KEYS = ('scenario', 'destination_policy', 'demand_level', 'seed', 'end_sec', 'step_sec')
CORE_ATTACHMENTS = ('preflight_ready.json', 'formal_registration.json')


def legacy_comparison_mode(decisions, setting):
    """How a B0/B1 core run is compared with v1, as the user decided (never chosen here).

    'pending' while the decision is open; a run with a pending decision is never adoptable.
    """
    if not setting['legacy']:
        return 'not_applicable'
    value = decisions['legacy_core_v1_comparison']['value']
    if value is None:
        return 'pending'
    if value == 'compare_invalid_on_mismatch':
        return 'compare'
    if value == 'not_compared':
        return 'not_compared'
    raise ValueError('Unknown legacy comparison decision: ' + str(value))


def find_v1_reference(workspace, keys):
    """The single completed v1 core run of the same cell and horizon in a v1 workspace."""
    matches = []
    for path in sorted(Path(workspace).glob('runs/*/manifest.json')):
        parent = read_json(path)
        if (parent.get('registration_id') == V1_REGISTRATION and parent.get('purpose') == 'core'
                and parent.get('status') == 'COMPLETED' and all(parent.get(k) == keys[k] for k in REFERENCE_KEYS)):
            matches.append(path.parent)
    if len(matches) != 1:
        raise ValueError(f'Expected exactly one matching v1 core run, found {len(matches)}')
    return matches[0]


def core_adoption(purpose, status, ready_current, pending_decisions):
    """Whether a validated run may enter the research record, and why not.

    Only a core PASS made under the current READY and formal registration, with no open user decision,
    is adoptable. Rehearsal, smoke and fixture runs never are.
    """
    reasons = []
    if purpose != 'core':
        reasons.append('not_a_core_run')
    if status != 'PASS':
        reasons.append('validation_not_pass')
    if not ready_current:
        reasons.append('ready_or_registration_not_current')
    reasons += ['pending_user_decision:' + name for name in pending_decisions]
    return not reasons, reasons


def reference_comparison(folder, manifest, reference):
    parent = read_json(reference / 'manifest.json')
    replay = manifest['full_cohort_technical_replay'] or manifest['purpose'] == 'core'
    if (not manifest['operation_variant']['legacy'] or not replay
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


def superseded_comparison(folder, manifest, reference, root=ROOT):
    """Superseded records (2026-12-16, JD-20261216-v2-option-a-rerun-go).

    The rerun of a cell recorded under the earlier implementation must reproduce that run: only the validator
    changed. reference = {run_id, folder (root-relative), manifest_sha256} from the core gateway. Every
    structural problem of the reference is listed in 'problems' and makes 'ok' False; nothing is skipped.
    """
    result = dict(run_id=reference.get('run_id') if isinstance(reference, dict) else None, problems=[],
                  same_toolchain=False, table_byte_equality={})
    problems = result['problems']
    try:
        target = Path(root) / reference['folder']
        path = target / 'manifest.json'
        if target.resolve() == Path(folder).resolve():
            problems.append('reference_is_the_run_itself')
        if sha(path) != reference['manifest_sha256']:
            problems.append('manifest_sha256')
        parent = read_json(path)
        if parent.get('run_id') != reference['run_id']:
            problems.append('run_id')
        if parent.get('status') != 'COMPLETED':
            problems.append('status')
        if parent.get('purpose') != 'core':
            problems.append('purpose')
        problems += [key for key in ('cell_id', *REFERENCE_KEYS, 'input_manifest_sha256')
                     if parent.get(key) != manifest.get(key)]
        verify_shas(target, {name: parent['output_sha256'][name] for name in RESULTS})
        archive, current = parent['runtime_sha256'], manifest['runtime_sha256']
        result['same_toolchain'] = all(archive[key] == current[key]
                                       for key in ('sumo_binary', 'toolchain_manifest_sha256'))
        result['table_byte_equality'] = {name: sha(Path(folder) / name) == sha(target / name) for name in RESULTS}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        problems.append(f'{type(error).__name__}: {error}')
    result['ok'] = (not problems and result['same_toolchain'] and len(result['table_byte_equality']) == len(RESULTS)
                    and all(result['table_byte_equality'].values()))
    return result


def apply_superseded_comparison(checks, report, folder, manifest, context, root=ROOT):
    """Adds checks['superseded_comparison'] only when the gateway named a superseded run of the cell."""
    if context.get('superseded_reference') is None:
        return
    reference = context['superseded_reference']
    if isinstance(reference, list):
        # V2 amendment 2: several superseded runs of the cell (one per superseded record set); every one must
        # be reproduced. An empty list is a gateway error, so it fails instead of passing vacuously.
        comparisons = [superseded_comparison(folder, manifest, item, root) for item in reference]
        checks['superseded_comparison'] = bool(comparisons) and all(c['ok'] for c in comparisons)
        report['superseded_comparison'] = comparisons
        return
    comparison = superseded_comparison(folder, manifest, reference, root)
    checks['superseded_comparison'] = comparison['ok']
    report['superseded_comparison'] = comparison


def ready_and_registration_current(context, archived, manifest):
    """The copies made at start must be the READY receipt and registration that hold now. For a stored run
    validated again (technical amendment 3) they must be the registered ones it was started under, and the
    current READY must still hold for the validator."""
    started_under = context['revalidated_run'] if context.get('revalidated_run') is not None else context
    return (context.get('ready_verified') is True
            and None not in (started_under.get('ready_sha256'), started_under.get('formal_registration_sha256'))
            and archived['preflight_ready.json'] == manifest.get('preflight_ready_sha256')
            == started_under['ready_sha256']
            and archived['formal_registration.json'] == manifest.get('formal_registration_sha256')
            == started_under['formal_registration_sha256'])


def compare_figure40(binding, run_id):
    """Passages and space-mean speed per Figure 40 section, from the per-step actor frames.

    JD-20261213-v2-verify1 item 2. A passage is one stay of a car or background car on a flow's edges
    (consecutive frames, one step apart) that starts on an entry edge, ends on an exit edge and ends
    inside the window before the run ends. Its speed is the odometer distance between its first and
    last frame over the time between them; the space-mean speed of a site is the summed distance over
    the summed time. Edge-step records (the former count) are not used. Without a registered minimum
    number of passages (figure40_edges.min_passages) a site is reported as not comparable.
    """
    folder = checked_directory(WORKSPACE, 'smoke', run_id)
    manifest = read_json(folder / 'manifest.json')
    figure = json.loads((binding.inputs / EVIDENCE_FILES['figure40']).read_text(encoding='utf-8'))
    targets = figure['sites']
    if (not targets or manifest.get('setting') != 'C0' or manifest.get('status') != 'COMPLETED'
            or manifest.get('purpose') != 'smoke' or manifest.get('scenario') != 'R0'
            or manifest['implementation_sha256'] != binding.implementation
            or manifest['input_manifest_sha256'] != sha(binding.inputs / 'manifest.json')):
        raise ValueError('Figure 40 comparison requires a current C0 technical run and accepted observation mapping')
    check = validate_run(binding, run_id, 'smoke')
    if check['status'] != 'PASS':
        raise ValueError('C0 technical output must pass validation before comparison')
    step, run_end = manifest['step_sec'], manifest['end_sec']
    flows = [(target, flow) for target in targets for flow in target['flows']]
    edge_flows = defaultdict(list)
    for index, (_, flow) in enumerate(flows):
        for edge in flow['edges']:
            edge_flows[edge].append(index)
    stays, seen_at = {}, {}  # (flow index, actor) -> frames of the open stay / time last seen in it
    passages = [[] for _ in flows]
    rejected = [Counter() for _ in flows]

    def close(index, actor):
        frames = stays.pop((index, actor))
        seen_at.pop((index, actor))
        target, flow = flows[index]
        first, last = frames[0], frames[-1]
        at = float(last['time_sec'])
        if first['road_id'] not in flow['entry_edges'] or last['road_id'] not in flow['exit_edges']:
            rejected[index]['not_entry_to_exit'] += 1
        elif not target['window_start_sec'] <= at < target['window_end_sec']:
            rejected[index]['outside_window'] += 1
        elif at >= run_end:
            rejected[index]['open_at_run_end'] += 1
        elif at == float(first['time_sec']):
            rejected[index]['single_frame'] += 1
        else:
            passages[index].append(dict(actor_id=actor, kind=first['kind'], entry_sec=float(first['time_sec']),
                                        exit_sec=at, distance_m=float(last['distance_m']) - float(first['distance_m']),
                                        time_sec=at - float(first['time_sec'])))

    for row in read_gzip_rows(folder / 'actor_observations.csv.gz'):
        if row['kind'] not in ('car', 'background') or row['observation_kind'] != 'onroad':
            continue
        actor, now, road = row['actor_id'], float(row['time_sec']), row['road_id']
        if road.startswith(':'):
            # Inside a junction the stay continues; the junction frame itself is not a section frame.
            for key in [key for key in stays if key[1] == actor and seen_at[key] + step == now]:
                seen_at[key] = now
            continue
        for index in edge_flows.get(road, ()):
            if (index, actor) in stays and seen_at[(index, actor)] + step != now:
                close(index, actor)
            stays.setdefault((index, actor), []).append(row)
            seen_at[(index, actor)] = now
        for key in [key for key in stays if key[1] == actor and key[0] not in edge_flows.get(road, ())]:
            close(*key)
    for index, actor in list(stays):
        close(index, actor)
    minimum = binding.parameters['v2']['figure40_edges'].get('min_passages')
    results = []
    for target in targets:
        own = [(flow, passages[i], rejected[i]) for i, (t, flow) in enumerate(flows) if t is target]
        every = [p for _, found, _ in own for p in found]
        vehicles = len({p['actor_id'] for p in every})
        distance, time = sum(p['distance_m'] for p in every), sum(p['time_sec'] for p in every)
        status = ('NOT_COMPARABLE_NO_REGISTERED_MINIMUM' if minimum is None
                  else 'COMPARABLE' if vehicles >= minimum else 'NOT_COMPARABLE_TOO_FEW_PASSAGES')
        results.append(dict(
            site_id=target['site_id'], window_start_sec=target['window_start_sec'],
            window_end_sec=target['window_end_sec'], status=status, minimum_passages=minimum,
            passing_vehicles=vehicles, passages=len(every),
            space_mean_speed_kmh=3.6 * distance / time if time else None,
            flows=[dict(edges=flow['edges'], entry_edges=flow['entry_edges'], exit_edges=flow['exit_edges'],
                        passages=len(found), rejected_stays=dict(rejects),
                        space_mean_speed_kmh=(3.6 * sum(p['distance_m'] for p in found)
                                              / sum(p['time_sec'] for p in found)) if found else None,
                        passage_records=found) for flow, found, rejects in own]))
    comparable = all(r['status'] == 'COMPARABLE' for r in results)
    return dict(status='COMPARISON_PREPARED' if comparable else 'NOT_COMPARABLE', run_id=run_id,
                source_manifest_sha256=check['manifest_sha256'], research_adoption_permitted=False,
                excluded_edges=figure.get('excluded_edges', []), sites=results)


def validate_run(binding, run_id, purpose, reference=None, *, run_root=None, core_context=None):
    """Read-only checks of one run.

    core_context (core runs only): ready_verified, ready_sha256 and formal_registration_sha256 of the
    current READY receipt and registration, decisions (user_decisions of the core configuration),
    pending_decisions and the v1 reference workspace, if any.
    """
    # JD-20261213-v2-verify1 item 5: the braking rule binds the native build through the toolchain manifest
    # named by this variable; without it every braking warning would silently stay unclassified.
    if not os.environ.get(MANIFEST_ENV):
        raise ValueError(f'{MANIFEST_ENV} must name the toolchain manifest of the run before validation')
    if (purpose == 'core') != (core_context is not None):
        raise ValueError('Core validation needs the current READY context, and only core takes it')
    folder = run_folder(purpose, run_id, run_root)
    manifest = read_json(folder / 'manifest.json')
    report = dict(status='INVALID', run_id=run_id, purpose=purpose, research_adoption_permitted=False,
                  manifest_sha256=sha(folder / 'manifest.json'))
    if purpose in ('core', 'rehearsal'):
        report['core_adoption_permitted'] = False
    if manifest['status'] != 'COMPLETED':
        return dict(report, execution_status=manifest['status'])
    outputs = REQUIRED | (set(CORE_ATTACHMENTS) if purpose == 'core' else set())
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
            or manifest['protocol'] != binding.parameters['protocol']
            or outputs != set(manifest['output_sha256'])
            or outputs | {'manifest.json'} != {p.name for p in folder.iterdir() if p.is_file()}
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
    # Technical amendment 3: the gateway names a stored run whose sources differ from the current ones only in
    # the registered validator-side files; its output is validated again, never rerun.
    revalidated = (core_context or {}).get('revalidated_run')
    checks = dict(current_implementation=(manifest['implementation_sha256'] == binding.implementation
                                          or revalidated is not None),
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
    # JD-20261213 item 4: a pooled stop only if the people on board arrive before the route's hazard closure.
    hazard = {r['edge_id']: int(r['closure_sec']) for r in read_csv(inputs / 'hazard.csv')
              if r['mode'] == 'passenger' and r['closure_sec'] != ''}
    checks['pool_hazard_order'] = all(
        pool_hazard_clear(e['estimated_arrival_sec'], e['route_edges'], hazard) == (True, e['route_hazard_closure_sec'])
        for e in events if e['event'] == 'pool_pickup_added')
    checks['pool_hazard_rejections_valid'] = all(
        e['route_hazard_closure_sec'] is not None and e['estimated_arrival_sec'] >= e['route_hazard_closure_sec']
        for e in events if e['event'] == 'pool_pickup_rejected_hazard')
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
        # Kinu bridge feet are a separate exit kind, eligible in every exit version.
        feet = {r['terminal_id'] for r in read_csv(inputs / EVIDENCE_FILES['feet'])}
        directions = {r['terminal_id']: r['direction'] for r in read_csv(inputs / EVIDENCE_FILES['directions'])}
        checks['bridge_foot_exits'] = (bool(feet) and not feet & eligible
                                       and set(manifest['bridge_foot_exits']) == feet
                                       and all(directions.get(t) == 'W' for t in feet))
        checks['eligible_exit_targets'] = audit_exit_targets(events, eligible, directions, feet) and set(
            manifest['eligible_exits']) == eligible
        checks['evidence_versions'] = all(manifest.get(key) == setting[key] for key in (
            'departure_version', 'admin_closure_version', 'vehicle_type_version'))
        sampling = inputs / 'background_sampling' / 'summary.json'
        # A real-network run without the sampling record fails; it is never skipped silently.
        if sampling.exists():
            summary = json.loads(sampling.read_text(encoding='utf-8'))
            # routeSampler output = background_routes.csv rows (per class), before the setting's factor.
            checks['background_sampler_conservation'] = sampler_conserved(
                summary, read_csv(inputs / EVIDENCE_FILES['background']))
            # JD-20261213 item 5: rows from or to an end closed at the start are not generated.
            all_rows = [dict(entry_edge=r['entry_edge'], exit_edge=r['exit_edge'], class_id=r['class_id'],
                             count=int(r['count']), hour_start_sec=int(r['hour_start_sec']))
                        for r in read_csv(inputs / EVIDENCE_FILES['background'])]
            closed = start_closed_edges(read_csv(inputs / 'hazard.csv'), read_csv(inputs / EVIDENCE_FILES['admin']),
                                        setting['admin_closure_version'])
            kept, dropped = split_background(all_rows, closed)
            record = inputs / EVIDENCE_FILES['background_dropped']
            recorded = [r for r in read_csv(record) if r['admin_closure_version'] == setting['admin_closure_version']
                        ] if record.exists() else None
            checks['background_start_closure'] = (
                census_state['background']['registered'] == sum(r['count'] for r in kept)
                and census_state['background']['dropped_at_start'] == sum(r['count'] for r in dropped)
                and (purpose == 'fixture' or (recorded is not None and sorted(
                    (r['entry_edge'], r['exit_edge'], r['class_id'], int(r['hour_start_sec']), int(r['count']))
                    for r in recorded) == sorted((r['entry_edge'], r['exit_edge'], r['class_id'],
                                                  r['hour_start_sec'], r['count']) for r in dropped))))
            checks['background_sampler_fit'] = sampler_fit_passes(summary, v2['background_sampler'])
        else:
            checks['background_sampler_conservation'] = False
            checks['background_sampler_fit'] = False
        if purpose != 'fixture':
            # Background cars enter and leave only at the registered background endpoints (their own kind).
            ends = read_csv(inputs / EVIDENCE_FILES['endpoints']) if (inputs / EVIDENCE_FILES['endpoints']).exists() else []
            entries = {r['edge_id'] for r in ends if r['role'] == 'entry'}
            leaves = {r['edge_id'] for r in ends if r['role'] == 'exit'}
            exits = {r['terminal_id'] for r in read_csv(inputs / 'terminals.csv') if r['kind'] == 'boundary_exit'}
            checks['background_endpoints'] = bool(ends) and all(
                r['kind'] == v2['background_routes']['endpoint_kind'] and r['kind'] != 'boundary_exit'
                and r['end_id'] not in exits for r in ends) and all(
                r['entry_edge'] in entries and r['exit_edge'] in leaves
                for r in read_csv(inputs / EVIDENCE_FILES['background']))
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
    native_text = (folder / 'sumo_errors.log').read_text(encoding='utf-8')
    braking_targets = braking_frame_times(native_text, step)
    braking_frames = defaultdict(list)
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
    walk_targets, walk_rows = walk_reroute_targets(events), {}  # V2 amendment 2
    for row in read_gzip_rows(folder / 'actor_observations.csv.gz'):
        actor, kind = row['actor_id'], row['kind']
        if float(row['time_sec']) in braking_targets.get(actor, ()):
            braking_frames[actor].append(dict(row))
        if (actor, float(row['time_sec'])) in walk_targets:  # V2 amendment 2: same-time actor row
            walk_rows[actor, float(row['time_sec'])] = dict(row)
        actor_invalid |= (actor not in people if kind == 'walk'
                          else actor not in vehicles or vehicles[actor]['kind'] != kind)
        if (kind == 'drt' and row['road_id'] == source['depot_edge'] and row['observation_kind'] == 'parked'
                and int(row['stop_state']) & 2):
            parked_at_depot[row['time_sec']].add(actor)
    checks['known_actor_observations'] = not actor_invalid
    # JD-20261213-v2-verify1 item 4: v1's actor-stream audit (10 checks), with the v2 differences listed
    # in jdrt_v2_actor_audit.py. As in v1, a braking warning is classified only if this audit passed.
    actor_report = audit_actor_stream(folder, manifest, cfg, events)
    report['actor_stream'] = {k: v for k, v in actor_report.items()
                              if k not in ('vkt', 'removal_observations', 'native_braking_observations')}
    checks['actor_stream'] = actor_report['status'] == 'PASS'
    # JD-20261213-v2-braking-rule: the v1 registered classification, unchanged. A native log passes only
    # if every line is an emergency-braking warning that v1's receipt classifies (DIAGNOSTIC_MATCH).
    braking_settings = (native_braking_settings(manifest) if re.search(NATIVE_BRAKING_PATTERN, native_text)
                        else None)
    # V2 amendment 2 (案B): v1's gate "movement audit PASS" becomes actor_stream PASS + native getter version.
    walk_expected = {}
    if checks['actor_stream'] and walk_targets and native_walking_version_supported(manifest):
        edge_lengths = {edge.attrib['id']: float(edge.find('lane').attrib['length'])  # v1 line 1307
                        for edge in ET.parse(inputs / 'bounded.net.xml').getroot().findall('edge')}
        walk_expected = walk_constructor_expectations(events, walk_rows, edge_lengths)
    classified, unclassified = classify_native_log(
        native_text, braking_frames, step, braking_settings,
        checks['known_actor_observations'] and checks['actor_stream'],
        stop_evidence=stop_warning_evidence(events, actor_report['removal_observations']),  # V2 amendment 2
        walk_expected=walk_expected)  # V2 amendment 2
    # V2 amendment 5: only a run without a collision, a teleport, a missing subscription or a closed entry.
    if (unclassified and checks['known_actor_observations'] and checks['actor_stream']
            and checks['closures_and_transitions'] and all(census_state['counts'][key] == 0 for key in (
                'teleports', 'collisions', 'missing_vehicle_subscriptions', 'missing_person_subscriptions'))
            and any(re.fullmatch(CLOSURE_STOP_PATTERN, line) for line in unclassified)):
        stopped, unclassified = classify_closure_stops(
            unclassified, native_text, braking_frames, step, braking_settings, events,
            *lane_network(inputs / 'bounded.net.xml'))
        classified += stopped
    checks['walk_constructor_warning_multiset'] = walk_constructor_multiset(native_text, walk_expected)  # V2 amendment 2
    report['native_log'] = dict(classified=classified, unclassified=unclassified,
                                braking_settings_bound=braking_settings is not None)
    checks['native_and_subscription_gates'] = (not unclassified
        and all(census_state['counts'][key] == 0 for key in (
            'teleports', 'collisions', 'missing_vehicle_subscriptions', 'missing_person_subscriptions')))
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
        # K3: the fixture's south has no exit, so that car must fall back to the nearest one.
        checks['fixture_directional_fallback'] = any(
            e['event'] == 'outflow_destination' and e['rule'] == 'directional_fallback_nearest'
            and e['direction'] == 'S' and e['terminal_id'] for e in events) and any(
            e['event'] == 'terminal_reassigned' and e.get('reason') == 'directional_fallback_nearest' for e in events)
        # K3: the west-bound car takes the Kinu bridge foot and leaves the domain there.
        west = [e for e in events if e['event'] == 'outflow_destination' and e['direction'] == 'W']
        checks['fixture_bridge_foot'] = bool(west) and all(
            e['rule'] == 'directional_exit' and e['terminal_id'] in feet for e in west) and all(
            people[pid]['status'] == 'boundary_exit' for e in west for pid, row in people.items()
            if row['vehicle_id'] == e['vehicle_id'])
        # The south-drawn car and every capacity-overflow re-route go to non-foot exits.
        south = [e for e in events if e['event'] == 'outflow_destination' and e['direction'] == 'S']
        overflow = [e for e in events if e['event'] == 'terminal_reassigned' and e.get('reason') in (
            'private_capacity_overflow', 'drt_capacity_overflow')]
        checks['fixture_feet_west_only'] = bool(south) and all(
            e['terminal_id'] and e['terminal_id'] not in feet for e in south + overflow) and (
            bool(overflow) or branch != 'full')
        checks['fixture_background_reroute'] = any(e['event'] == 'background_reroute' for e in events)
        checks['fixture_background_scaled'] = census_state['background']['scaled'] == math.floor(
            census_state['background']['registered'] * census_state['background']['factor'] + .5)
        if setting['pool'] > 1 and not setting['type4_first'] and not recheck:
            # As before (old C4 only): with Q the pooled pickup jumps to the farther Type4 origin
            # on the one-way synthetic edge, so the Type3 request behind it cannot be reached.
            checks['fixture_three_onboard'] = max(maximum.values(), default=0) == max(
                int(row['passenger_capacity']) for row in vehicles.values() if row['kind'] == 'drt')
        if setting['pool'] > 1 and not setting['type4_first'] and recheck:
            # Recheck branches close the pickup edge at 180 s: one pooled stop is added, the next refused.
            checks['fixture_pool_hazard_guard'] = (
                any(e['event'] == 'pool_pickup_added' for e in events)
                and any(e['event'] == 'pool_pickup_rejected_hazard' for e in events))
        if setting['overflow_drt'] and branch == 'full':
            checks['fixture_drt_overflow'] = any(e['event'] == 'terminal_reassigned'
                and e.get('reason') == 'drt_capacity_overflow' for e in events) and any(
                kinds[e['vehicle_id']] == 'drt' for e in decided)
    if reference is not None:
        if purpose == 'core':
            raise ValueError('A core run takes its v1 reference from the registered decision only')
        comparison = reference_comparison(folder, manifest, reference)
        checks['v1_replay'] = comparison['same_toolchain'] and all(comparison['table_byte_equality'].values())
        report['v1_comparison'] = comparison
    pending = []
    if purpose == 'core':
        context = core_context
        checks['core_full_horizon'] = manifest['end_sec'] == cfg['simulation']['duration_sec']
        archived = {name: sha(folder / name) for name in CORE_ATTACHMENTS}
        ready_current = ready_and_registration_current(context, archived, manifest)
        if revalidated is not None:
            report['revalidation'] = dict(
                run_implementation='registered_validator_only_change', differing_files=revalidated['differing_files'],
                validator_implementation_sha256=binding.implementation,
                current_ready_sha256=context.get('ready_sha256'),
                current_formal_registration_sha256=context.get('formal_registration_sha256'),
                run_ready_sha256=revalidated['ready_sha256'],
                run_formal_registration_sha256=revalidated['formal_registration_sha256'])
        checks['ready_and_registration_current'] = ready_current
        pending = list(context.get('pending_decisions', []))
        mode = legacy_comparison_mode(context['decisions'], setting)
        report['legacy_comparison_mode'] = mode
        if mode == 'compare':
            workspace = context.get('reference_workspace')
            if not workspace:
                raise ValueError('Comparison with v1 was decided but no v1 workspace is registered')
            comparison = reference_comparison(folder, manifest, find_v1_reference(
                ROOT / workspace, {k: manifest[k] for k in REFERENCE_KEYS}))
            checks['v1_core_comparison'] = comparison['same_toolchain'] and all(
                comparison['table_byte_equality'].values())
            report['v1_comparison'] = comparison
        elif mode == 'pending' and 'legacy_core_v1_comparison' not in pending:
            pending.append('legacy_core_v1_comparison')
        # Superseded records (2026-12-16, JD-20261216-v2-option-a-rerun-go).
        apply_superseded_comparison(checks, report, folder, manifest, context)
    if purpose == 'rehearsal':
        checks['rehearsal_within_horizon'] = 0 < manifest['end_sec'] <= cfg['simulation']['duration_sec']
    if not setting['legacy']:
        # Also gated above (`arrival_without_decision_zero`).
        report['arrival_without_decision'] = census_state['counts']['arrival_without_decision']
        report['type4_outcomes'] = census_state['type4_outcomes']
    report.update(status='PASS' if all(checks.values()) else 'INVALID', checks=checks,
                  observed_simultaneous_depot_parking=simultaneous, vehicle_counts=dict(counts),
                  maximum_onboard=max(maximum.values(), default=0))
    if purpose == 'core':
        permitted, reasons = core_adoption(purpose, report['status'], checks['ready_and_registration_current'],
                                           sorted(set(pending)))
        report.update(core_adoption_permitted=permitted, core_adoption_blockers=reasons)
    elif purpose == 'rehearsal':
        report.update(core_adoption_permitted=False, research_record_permitted=False,
                      core_adoption_blockers=['rehearsal_is_technical_only'])
    return report


def braking_frame_times(text, step_sec):
    """Actor -> the three native frame times around each emergency-braking warning (as v1)."""
    targets = defaultdict(set)
    for line in text.splitlines():
        match = re.fullmatch(NATIVE_BRAKING_PATTERN, line)
        if match:
            at = float(match[6])
            targets[match[1]].update((at - step_sec, at, at + step_sec))
    return targets


SKIP_STOP_PATTERN = r"Warning: Vehicle '([^']+)' skips stop on lane '([^']+)' time=([0-9]+(?:\.[0-9]+)?)\."
ABORT_STOP_PATTERN = r"Warning: Vehicle '([^']+)' aborts stop\."
STOP_REMOVAL_REASONS = ('initial_or_current_closed', 'route_cut', 'stranded_drt')


def stop_warning_evidence(events, removal_observations):
    """V2 amendment 2: v1 `audit_native_logs` inputs of its skip/abort branch, from v2 records.

    v1 reads the native closure time from hazard.csv; v2's executor closes by hazard.csv merged with
    the setting's administrative closures and logs each as closure_applied with that scheduled time,
    so the v2 closure time is read from those events (as the transition check above does).
    """
    return {  # V2 amendment 2: same contents as v1's local variables
        'closure_sec': {(e['edge_id'], e['mode']): float(e['scheduled_sec'])
                        for e in events if e['event'] == 'closure_applied'},
        'removed': {e['actor_id']: e for e in events if e['event'] == 'actor_removed' and e['mode'] == 'passenger'},
        'removal_counts': Counter(e['actor_id'] for e in events if e['event'] == 'actor_removed'),
        'closure_receipts': {(e['edge_id'], e['time_sec']) for e in events
                             if e['event'] == 'closure_applied' and e['mode'] == 'passenger'},
        'receipts': removal_observations}


def classify_stop_warning(line, evidence, used, step_sec):
    """V2 amendment 2: v1's skip/abort-stop branch of `audit_native_logs`, conditions unchanged."""
    skip = re.fullmatch(SKIP_STOP_PATTERN, line)
    abort = re.fullmatch(ABORT_STOP_PATTERN, line)
    actor = skip[1] if skip else abort[1] if abort else None
    if actor is None or evidence is None:
        return None
    event, raw = evidence['removed'].get(actor), evidence['receipts'].get(actor)
    if event is None or raw is None or actor in used:
        return None
    at = event['time_sec']
    edge = skip[2].rsplit('_', 1)[0] if skip else raw['road_id'] or raw['reentry_source_edge']
    native = evidence['closure_sec'].get((edge, 'passenger'), math.inf)
    valid = (float(raw['time_sec']) == at and max(0, native - step_sec) <= at
             and event['reason'] in STOP_REMOVAL_REASONS)
    parked_abort = False
    if skip:
        valid &= float(skip[3]) == at
    elif raw['status'] not in ('boarding', 'alighting'):
        parked_abort = parked_current_closure_abort(event, raw, evidence['removal_counts'][actor], native,
                                                    evidence['closure_receipts'])
        valid &= parked_abort
    if not valid:
        return None
    used.add(actor)
    entry = {'raw': line, 'actor': actor, 'closure_native_sec': native,
             'removal_control_sec': event['time_sec'], 'evidence': raw}
    if parked_abort:
        entry['classification'] = 'parked_stop_current_closure_abort'
    return entry


WALK_CONSTRUCTOR_PATTERN = (r"Warning: Invalid departPos ([0-9]+\.[0-9]{2}) given for person '([^']+)' "
                            r"walking from edge '([^']+)'. Using edge end instead\.")  # V2 amendment 2: v1's


def walk_reroute_targets(events):
    """V2 amendment 2: (person, time) of each walking reroute plan, to keep its actor row."""
    return {(e['person_id'], e['time_sec']) for e in events if e['event'] == 'walk_plan' and e['stage'] == 'reroute'}


def walk_constructor_expectations(events, rows_at, edge_lengths):
    """V2 amendment 2 (案B): v1 `audit_movement_events` lines 1540-1547 on v2 records.

    As in v1, the person's old route is the route of its last walk_departure or walk_reroute event
    (v1 lines 1553-1562; walk_plan precedes walk_reroute at the same time), the actor row is the
    observation of the same time, and a receipt predicts a warning only if v1's
    `walk_replacement_contract` holds and its before.stage_arrival_pos_m exceeds the first-lane length
    of route[0] in bounded.net.xml. A missing row, route or edge, or a false contract predicts nothing.
    """
    routes, expected = {}, defaultdict(list)
    for e in events:
        if e['event'] in ('walk_departure', 'walk_reroute'):
            routes[e['person_id']] = e['route']
        elif e['event'] == 'walk_plan' and e['stage'] == 'reroute':
            pid, now = e['person_id'], e['time_sec']
            row, old_route = rows_at.get((pid, now)), routes.get(pid)
            if row is None or old_route is None or not e.get('route') or e['route'][0] not in edge_lengths:
                continue
            try:
                if not walk_replacement_contract(e, row, old_route):
                    continue
                for receipt in e['replacement_receipts']:
                    value = receipt['before']['stage_arrival_pos_m']
                    if value > edge_lengths[e['route'][0]]:
                        key = pid, e['route'][0], format(value, '.2f')
                        expected[key].append({'actor': pid, 'edge': e['route'][0], 'constructor_depart_pos_m': value,
                                              'time_sec': now, 'evidence': receipt})
            except (KeyError, TypeError, ValueError, IndexError):
                continue
    return dict(expected)


def walk_constructor_multiset(text, expected):
    """V2 amendment 2: v1 check walk_constructor_warning_multiset (observed lines == predictions)."""
    observed = Counter()
    for line in text.splitlines():
        match = re.fullmatch(WALK_CONSTRUCTOR_PATTERN, line)
        if match:
            observed[match[2], match[3], match[1]] += 1
    return observed == Counter({k: len(v) for k, v in (expected or {}).items()})


def classify_walk_warning(line, expected, observed_count):
    """V2 amendment 2: v1's walking-stage constructor branch of `audit_native_logs`, unchanged."""
    walk = re.fullmatch(WALK_CONSTRUCTOR_PATTERN, line)
    if walk is None:
        return None
    key = walk[2], walk[3], walk[1]
    proof = (expected or {}).get(key, [])
    if (len(proof) == observed_count[key] == 2
            and len({p['time_sec'] for p in proof}) == 1
            and [p['evidence']['purpose'] for p in proof] == ['old_remaining', 'new_route']):
        return {'raw': line, 'classification': 'native_walking_stage_constructor', 'evidence': proof}
    return None


def classify_native_log(text, frames_by_actor, step_sec, settings, actor_audit_passed, stop_evidence=None,
                        walk_expected=None):
    """v1 rule (`audit_native_logs` braking branch): classify a warning only with v1's receipt.

    Conditions kept from v1: the line occurs once, the actor audit passed, the supported native
    settings are bound, and three consecutive frames of the actor give DIAGNOSTIC_MATCH within the
    observed emergency limit. Any other line (errors, other warnings) stays unclassified.
    V2 amendment 2: with `stop_evidence`, a skip/abort-stop warning is classified by v1's
    removal/closure branch (`classify_stop_warning`); without it, it stays unclassified as before.
    """
    counts = Counter(text.splitlines())
    classified, unclassified = [], []
    used = set()  # V2 amendment 2: v1 classifies at most one stop warning per removed actor
    observed_walk = Counter()  # V2 amendment 2: v1's per-key count of walking constructor lines
    for line in text.splitlines():
        walk = re.fullmatch(WALK_CONSTRUCTOR_PATTERN, line)
        if walk:
            observed_walk[walk[2], walk[3], walk[1]] += 1
    for line in text.splitlines():
        match = re.fullmatch(NATIVE_BRAKING_PATTERN, line)
        if match is None:
            if re.fullmatch(WALK_CONSTRUCTOR_PATTERN, line):  # V2 amendment 2: v1 order, braking then walk
                walk = classify_walk_warning(line, walk_expected, observed_walk)
                if walk is None:
                    unclassified.append(line)
                else:
                    classified.append(walk)
                continue
            stop = classify_stop_warning(line, stop_evidence, used, step_sec)  # V2 amendment 2
            if stop is None:
                unclassified.append(line)
            else:
                classified.append(stop)
            continue
        at = float(match[6])
        frames = sorted((r for r in frames_by_actor.get(match[1], [])
                         if float(r['time_sec']) in (at - step_sec, at, at + step_sec)),
                        key=lambda r: float(r['time_sec']))
        receipt = (background_braking_receipt(line, frames, step_sec, settings)
                   if actor_audit_passed and counts[line] == 1 else None)
        if receipt is None:
            unclassified.append(line)
        else:
            classified.append({'raw': line, **receipt})
    return classified, unclassified


BACKGROUND_KIND = 'background'
# v1's consistency check admits only kinds ('car', 'drt'); background cars are passenger cars too.
V1_ADMITTED_PROXY_KIND = 'car'


def background_braking_receipt(line, frames, step_sec, settings):
    """v1 receipt, extended to background cars (JD-20261213-v2-braking-background-adopted).

    Frames whose kind is uniformly 'background' are copied with kind 'car' so that v1's
    unchanged physical conditions decide; the evidence keeps the recorded frames. Any other
    kind mix goes to v1 as recorded.
    """
    kinds = {row.get('kind') for row in frames}
    if kinds != {BACKGROUND_KIND}:
        return native_braking_receipt(line, frames, step_sec, settings)
    proxies = [{**row, 'kind': V1_ADMITTED_PROXY_KIND} for row in frames]
    receipt = native_braking_receipt(line, proxies, step_sec, settings)
    if receipt is None:
        return None
    return {**receipt, 'evidence': [dict(row) for row in frames], 'actor_kind': BACKGROUND_KIND,
            'scope_extension': 'v2_background_kind_admitted_v1_physics_unchanged'}


# V2 amendment 5 (2026-12-27, JD-20261227-v2-c072-emergency-stop): the registered contract says
# native_emergency_stop: not_newly_accepted. The user lifted it for one case only: a stop that the records
# show to be caused by the closure of the vehicle's next edge. Every other emergency stop stays INVALID.
CLOSURE_STOP_PATTERN = (r"Warning: Vehicle '([^']+)' performs emergency stop at the end of lane '([^']+)' "
                        r"because there is no connection to the next edge "
                        r"\(decel=(-?[0-9]+\.[0-9]{2}), offset=([0-9]+\.[0-9]{2})\), time=([0-9]+(?:\.[0-9]+)?)\.")
VEHICLE_ROUTE_EVENTS = ('background_departure_requested', 'private_departure_requested', 'background_reroute',
                        'private_reroute', 'drt_route', 'cancel_wait_route')
REROUTE_EVENTS = ('background_reroute', 'private_reroute', 'drt_route')


def lane_network(path):
    """V2 amendment 5: lane lengths, and lane -> [(next lane, next external edge)] of the run's network, only over
    connections into a lane that the network opens to passenger cars (the class every v2 vehicle has)."""
    lengths, links, refused = {}, defaultdict(list), set()
    for _, element in ET.iterparse(path):
        if element.tag == 'edge':
            lengths.update({lane.attrib['id']: float(lane.attrib['length']) for lane in element.findall('lane')})
            refused.update(lane.attrib['id'] for lane in element.findall('lane')
                           if 'passenger' in lane.attrib.get('disallow', '').split()
                           or not {'passenger', 'all'} & set(lane.attrib.get('allow', 'all').split()))
            element.clear()
        elif element.tag == 'connection':
            a = element.attrib
            if a['to'] + '_' + a['toLane'] in refused:
                continue
            links[a['from'] + '_' + a['fromLane']].append((a.get('via') or a['to'] + '_' + a['toLane'], a['to']))
            element.clear()
    return lengths, dict(links)


def distances_to_lane_end(lane, position, index, stop_lane, stop_index, route, lengths, links):
    """V2 amendment 5: distance from `position` on `lane` to the end of `stop_lane`, over every lane path that
    follows the route from its edge `index` to its edge `stop_index`."""
    found, open_paths = [], [(lane, index, lengths[lane] - position, frozenset([lane]))]
    while open_paths:
        current, at, distance, seen = open_paths.pop()
        if current == stop_lane and at == stop_index:
            found.append(distance)
            continue
        if at >= stop_index:
            continue
        for following, edge in links.get(current, ()):
            if edge == route[at + 1] and following not in seen:
                open_paths.append((following, at if following.startswith(':') else at + 1,
                                   distance + lengths[following], seen | {following}))
    return found


def closure_stop_receipt(stop_line, braking_line, frames, step_sec, settings, events, lengths, links):
    """V2 amendment 5: the proof that one emergency stop was caused by a closure, or None.

    SUMO (MSVehicle::executeMove, fa7df22d) moves the vehicle by its reduced speed, finds no connection to the
    next edge, prints `myAcceleration - mySpeed` and the overshoot, and puts it at the lane end with speed 0.
    The recorded frame after the step therefore shows the stop, not the braking. The braking warning is checked
    by the unchanged v1 receipt with the speed and distance SUMO had computed before it stopped the vehicle.
    """
    stop, braking = re.fullmatch(CLOSURE_STOP_PATTERN, stop_line), re.fullmatch(NATIVE_BRAKING_PATTERN, braking_line)
    if stop is None or braking is None or settings is None or len(frames) != 3:
        return None
    try:
        actor, stop_lane, at = stop[1], stop[2], float(stop[5])
        before, now, after = frames
        if (braking[1] != actor or float(braking[6]) != at
                or [float(row['time_sec']) for row in frames] != [at - step_sec, at, at + step_sec]):
            return None
        # The route in force during the step, by the version the frame carries; SUMO's index points into it.
        routes = {int(e.get('route_version', 0)): e['route'] for e in events
                  if e['event'] in VEHICLE_ROUTE_EVENTS and e['vehicle_id'] == actor and e['time_sec'] <= at}
        version, index, stop_index = int(now['route_version']), int(now['route_index']), int(after['route_index'])
        route, stop_edge = routes.get(version), stop_lane.rsplit('_', 1)[0]
        if (route is None or int(after['route_version']) != version or not 0 <= index <= stop_index < len(route) - 1
                or route[stop_index] != stop_edge):
            return None
        closed_edge = route[stop_index + 1]
        closures = [e for e in events if e['event'] == 'closure_applied' and e['mode'] == 'passenger'
                    and e['edge_id'] == closed_edge]
        if len(closures) != 1 or closures[0]['time_sec'] != at:
            return None
        # Before the closure this lane did lead to that edge; otherwise the closure is not what cut the way.
        if not any(edge == closed_edge for _, edge in links.get(stop_lane, ())):
            return None
        # The strongest braking of the vehicle, and what is left to the lane end.
        speed = float(now['speed_mps'])
        reduced = speed - float(now['emergency_decel_mps2']) * step_sec
        move = reduced * step_sec
        remaining = distances_to_lane_end(now['lane_id'], float(now['lane_position_m']), index, stop_lane, stop_index,
                                          route, lengths, links)
        if len(remaining) != 1 or remaining[0] < 0 or not move > remaining[0]:
            return None
        remaining = remaining[0]
        overshoot, printed_decel = move - remaining, (reduced - speed) / step_sec - reduced
        # Printed with two decimals: strict rounding cells, as in v1's braking receipt.
        if (not abs(printed_decel - float(stop[3])) < .5 * 10**-2
                or not abs(overshoot - float(stop[4])) < .5 * 10**-2):
            return None
        # Rounding of the recorded doubles only, as in v1's distance check.
        distance, travelled = float(now['distance_m']), float(after['distance_m'])
        roundoff = 32 * max(math.ulp(distance), math.ulp(travelled), math.ulp(lengths[stop_lane]))
        if (after['lane_id'] != stop_lane or float(after['speed_mps']) != 0
                or abs(float(after['lane_position_m']) - lengths[stop_lane]) > roundoff
                or not abs(travelled - distance - remaining) <= roundoff):
            return None
        unstopped = {**after, 'speed_mps': reduced, 'distance_m': distance + move}
        receipt = background_braking_receipt(braking_line, [before, now, unstopped], step_sec, settings)
        if receipt is None:
            return None
        # In the control pass right after the stop the vehicle leaves the closed edge out, or is removed.
        control = at + step_sec
        handled = [e for e in events if e['time_sec'] == control and (
            (e['event'] in REROUTE_EVENTS and e['vehicle_id'] == actor and e['source_edge'] == stop_edge
             and closed_edge not in e['requested_remaining_route'])
            or (e['event'] == 'actor_removed' and e['actor_id'] == actor and e['mode'] == 'passenger'
                and e['reason'] == 'route_cut'))]
        if len(handled) != 1:
            return None
        return {'classification': 'emergency_stop_caused_by_closure', 'actor': actor, 'actor_kind': now['kind'],
                'closed_edge': closed_edge, 'closure': closures[0], 'stop_lane': stop_lane,
                'remaining_m': remaining, 'move_at_emergency_decel_m': move, 'overshoot_m': overshoot,
                'printed_decel_mps2': printed_decel, 'after_stop': handled[0]['event'],
                'evidence': [dict(row) for row in frames], 'braking_consistency': receipt['consistency'],
                'registered_ban_lifted_by': 'technical_amendment_5'}
    except (KeyError, TypeError, ValueError, IndexError):
        return None


def classify_closure_stops(unclassified, text, frames_by_actor, step_sec, settings, events, lengths, links):
    """V2 amendment 5: (classified, unclassified) of the lines the earlier rules left. A stop is accepted only
    together with the one braking warning of the same vehicle and time; both lines occur once in the log."""
    counts, pairs = Counter(text.splitlines()), defaultdict(lambda: ([], []))
    for line in unclassified:
        for place, pattern, time_group in ((0, CLOSURE_STOP_PATTERN, 5), (1, NATIVE_BRAKING_PATTERN, 6)):
            match = re.fullmatch(pattern, line)
            if match:
                pairs[match[1], float(match[time_group])][place].append(line)
    accepted = {}
    for (actor, at), (stops, brakings) in pairs.items():
        if len(stops) != 1 or len(brakings) != 1 or counts[stops[0]] != 1 or counts[brakings[0]] != 1:
            continue
        frames = sorted((r for r in frames_by_actor.get(actor, [])
                         if float(r['time_sec']) in (at - step_sec, at, at + step_sec)),
                        key=lambda r: float(r['time_sec']))
        receipt = closure_stop_receipt(stops[0], brakings[0], frames, step_sec, settings, events, lengths, links)
        if receipt is not None:
            accepted[stops[0]] = {'raw': stops[0], **receipt}
            accepted[brakings[0]] = {'raw': brakings[0], 'classification': 'braking_before_emergency_stop_caused_by_closure',
                                     'actor': actor, 'stop': stops[0]}
    return ([accepted[line] for line in unclassified if line in accepted],
            [line for line in unclassified if line not in accepted])
