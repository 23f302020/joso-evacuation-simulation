"""Technical-only v2 controller, copied from the corrected v1 executor."""
from collections import Counter, defaultdict
import csv
import gzip
import json
import math
import os
from pathlib import Path
import time
import traceback
import xml.etree.ElementTree as ET

import networkx as nx

from scripts.jdrt_choice_toolchain import resolve_choice_toolchain, load_choice_traci, choice_runtime_fingerprint
from scripts.jdrt.full_run import summarize_sumo_error_log
from scripts.jdrt_realtime_choice_inputs import read_csv, sha
from scripts.jdrt_choice_policy import candidate_checks, hash_number, request_transition, unboarded_expired
from scripts.jdrt_v2_evidence import foot_position, load_for_setting, stop_dwell
from scripts.jdrt_v2_inputs import ROOT, SERIES, WORKSPACE
from scripts.jdrt_v2_policy import (
    FacilityCapacity, Pickup, add_pickup, departure, execution_window, fleet_classes, merge_closures,
    outflow_exit, passenger_seats_bound, pool_hazard_clear, primary_outcome, priority_order, scale_background, timed_departures,
)
from scripts.jdrt_v2_runtime import checked_directory, run_folder
from scripts.jdrt_realtime_choice import (
    FINAL, allocate_arrivals, apply_remaining_route, atomic_json, cancel_vehicle_to_wait, clear_vehicle_stops,
    closure_timing, dispatch_forecast, lane_constrained_car_route, load_graphs,
    native_parking_stop, observed_emergency_deceleration, passenger_transition_links,
    passenger_transition_source, pedestrian_closure_action, pedestrian_endpoint_topology,
    pedestrian_squeeze_options, positioned_car_route, positioned_walk_route, rank_candidates,
    remove_sumo_actor, replace_walk_stage_receipt, set_vehicle_route, stamp, technical_ready_times,
    traffic_observation_state, vehicle_closure_action, vehicle_path_source, write_csv,
)


# A core run carries a copy of the READY receipt and the formal registration it started under.
CORE_ATTACHMENTS = ('preflight_ready.json', 'formal_registration.json')


def run_directory(purpose, run_id, run_root, protocol, attachments):
    """Folder of a run, after the identity rules for core and rehearsal runs (pure; no writes)."""
    if purpose in ('core', 'rehearsal'):
        if (purpose == 'core') != (protocol == SERIES):
            raise ValueError('Core runs carry the research protocol; rehearsal runs never do')
        if purpose == 'core' and set(attachments or {}) != set(CORE_ATTACHMENTS):
            raise ValueError('A core run needs its READY receipt and formal registration')
        if purpose == 'rehearsal' and attachments:
            raise ValueError('A rehearsal run carries no READY receipt or registration')
        return run_folder(purpose, run_id, run_root)
    if run_root is not None or attachments:
        raise ValueError('Only core and rehearsal runs take a plan folder or attachments')
    return checked_directory(WORKSPACE, 'smoke' if purpose == 'smoke' else 'technical', run_id)


def run(cell_id, run_id, *, binding, purpose='smoke', smoke_end=1800, full_cohort=False,
        fixture_directory=None, run_root=None, attachments=None):
    if purpose not in ('smoke', 'fixture', 'core', 'rehearsal'):
        raise ValueError('Unknown v2 execution purpose')
    cell = next(item for item in binding.parameters['cells'] if item['cell_id'] == cell_id)
    run_dir = run_directory(purpose, run_id, run_root, binding.parameters['protocol'], attachments)
    parameters, directory, input_manifest = binding.parameters, binding.inputs, binding.input_manifest
    parameter_path = binding.parameter_path
    if purpose == 'fixture':
        if fixture_directory != run_dir / 'fixture_inputs':
            raise ValueError('Fixture must use its own uniquely allocated technical directory')
        directory = fixture_directory
        input_manifest = json.loads((directory / 'manifest.json').read_text(encoding='utf-8'))
        if input_manifest.get('research_adoption_permitted') is not False:
            raise ValueError('Invalid fixture identity')
        for name, digest in input_manifest['artifacts'].items():
            if Path(name).name != name or sha(directory / name) != digest:
                raise ValueError('Invalid fixture artifact ' + name)
        run_dir /= 'execution'
    elif fixture_directory is not None:
        raise ValueError('Fixture cannot enter smoke')
    v2 = parameters['v2']
    setting = v2['settings'][cell['setting']]
    modern = not setting['legacy']
    # The executor itself refuses full horizons outside fixtures and the B0/B1 archival replay.
    end = execution_window(purpose, setting['legacy'], full_cohort, smoke_end,
                           parameters['simulation']['duration_sec'])
    if modern and purpose == 'smoke' and input_manifest['pending_evidence']:
        raise ValueError('Registered-style smoke requires supported v2 inputs')
    if purpose in ('core', 'rehearsal') and input_manifest['pending_evidence']:
        raise ValueError('Core and rehearsal runs require inputs without pending evidence')
    parameters = dict(parameters, operation=dict(
        parameters['operation'], fleet_count=setting['fleet'],
        passenger_capacity=(setting['pool'] if modern else parameters['operation']['passenger_capacity'])))
    # In the native fixture, dwell times describe synthetic service only.
    board_time = parameters['operation']['boarding_sec']
    alight_time = parameters['operation']['alighting_sec']

    def alight_duration(people):
        return alight_time * people
    if modern and setting['pool'] > 1:
        # P (2026-12-12, JD-20261212-v2-dwell-census-direction): each stop costs the v1 first-person
        # time (300 s) plus the time of each further person. A pickup serves one person; the
        # drop-off at the shelter serves the whole crew at once.
        board_time = stop_dwell(v2['pool_dwell'], 1, board_time)

        def alight_duration(people):
            return stop_dwell(v2['pool_dwell'], people, alight_time)
    implementation = binding.implementation
    pedestrian_options = pedestrian_squeeze_options(parameters['native_diagnostic_observation_contract'])
    if not pedestrian_options:
        raise ValueError('Both pedestrian jamtime options are required')
    native_contract = parameters['native_diagnostic_observation_contract']
    if pedestrian_squeeze_options(native_contract) != pedestrian_options:
        raise ValueError('Run pedestrian contract differs from the corrected series')
    if (native_contract['raw_vehicle_emergency_deceleration_required'] is not True
            or native_contract['motion_integrator'] != 'semi_implicit_euler_explicit_same_as_prior_native_default'
            or native_contract['emergency_warning_threshold'] != 1.):
        raise ValueError('Unsupported native diagnostic observation contract')
    run_dir.mkdir(parents=True, exist_ok=False)
    attached = {}
    for name, source in sorted((attachments or {}).items()):
        (run_dir / name).write_bytes(Path(source).read_bytes())
        attached[name.replace('.json', '_sha256')] = sha(run_dir / name)
    scenario, seed = cell['scenario'], cell['seed']
    manifest = {'protocol': parameters['protocol'], 'registration_id': parameters['registration_id'],
                'native_diagnostic_observation_contract': parameters['native_diagnostic_observation_contract'],
                'run_id': run_id, **cell, 'purpose': purpose,
                'pid': os.getpid(), 'status': 'RUNNING', 'started_at_jst': stamp(),
                'parameter_sha256': sha(parameter_path),
                'parameter_path': parameter_path.relative_to(ROOT).as_posix(),
                'input_manifest_sha256': sha(directory / 'manifest.json'),
                'input_directory': directory.relative_to(ROOT).as_posix(),
                'implementation_sha256': implementation, 'execution_contract': parameters['execution'],
                'end_sec': end, 'step_sec': parameters['simulation']['step_sec'],
                'snapshot_sec': parameters['simulation']['snapshot_sec'],
                'operation_variant': setting, 'research_adoption_permitted': False,
                'full_cohort_technical_replay': full_cohort, **attached}
    if purpose == 'rehearsal':
        manifest['rehearsal_plan_id'] = run_dir.parent.parent.name
    if purpose == 'fixture':
        manifest.update(research_adoption_permitted=False, fixture_case=input_manifest['fixture_case'])
    atomic_json(run_dir / 'manifest.json', manifest)
    connection, handles = None, []
    try:
        manifest['implementation_archive_sha256'] = {}
        for name, expected in implementation.items():
            archived = run_dir / 'implementation' / name
            archived.parent.mkdir(parents=True, exist_ok=True)
            archived.write_bytes((ROOT / name).read_bytes())
            if sha(archived) != expected:
                raise ValueError('Implementation changed during source archival: ' + name)
            manifest['implementation_archive_sha256'][name] = sha(archived)
        atomic_json(run_dir / 'manifest.json', manifest)
        origins = {r['origin_id']: r for r in read_csv(directory / 'origins.csv')}
        destinations = {r['origin_id']: r for r in read_csv(directory / ('destinations_' + cell['destination_policy'] + '.csv'))}
        terminals = {r['terminal_id']: r for r in read_csv(directory / 'terminals.csv')}
        positions = {(r['kind'], r['place_id']): r for r in read_csv(directory / 'place_positions.csv')}
        hazards = read_csv(directory / 'hazard.csv')
        # Legacy B0/B1 keep the v1 population; modern settings read their warning-home population.
        population_prefix = f"pop_{setting['warning_home']}_" if modern else ''
        realized = read_csv(directory / f'{population_prefix}common_realization_seed{seed}.csv')
        eligible_exits, foot_exits = None, set()
        if modern:
            # The setting's exit version (basis or a buffered sensitivity) names the eligible column.
            version = setting['exit_version']
            if version not in v2['outside_safety']['exit_versions']:
                raise ValueError('Unknown exit version ' + version)
            eligible_exits = {r['terminal_id'] for r in read_csv(
                directory / v2['outside_safety']['version_file']) if r['eligible_' + version] == 'True'}
            if not eligible_exits:
                raise ValueError('Exit version has no eligible exit')
            # Evidence tables of this setting (departure, K7, K3 directions, Kinu bridge feet, K2).
            evidence = load_for_setting(directory, v2, setting)
            graph_lengths = json.loads((directory / 'graphs.json').read_text(encoding='utf-8'))['passenger']['nodes']
            for foot in evidence['feet']:
                # Bridge feet are a separate exit kind, eligible in every exit version; closure follows hazard.
                if foot['terminal_id'] in terminals or foot['edge_id'] not in graph_lengths:
                    raise ValueError('Invalid Kinu bridge foot ' + foot['terminal_id'])
                terminals[foot['terminal_id']] = dict(terminal_id=foot['terminal_id'], kind='boundary_exit',
                                                      edge_id=foot['edge_id'], exit_kind=foot['exit_kind'])
                positions['terminal', foot['terminal_id']] = dict(
                    car_pos_m=foot_position(graph_lengths[foot['edge_id']]['length']), pedestrian_pos_m='')
                # Feet are destinations for west-bound cars only (2026-12-12): never part of the
                # 13/4-exit list used by the K3 fallback and by K4/W overflow re-routing.
                foot_exits.add(foot['terminal_id'])
            manifest.update(departure_version=setting['departure_version'],
                            admin_closure_version=setting['admin_closure_version'],
                            vehicle_type_version=setting['vehicle_type_version'],
                            bridge_foot_exits=sorted(f['terminal_id'] for f in evidence['feet']))
            initial_occupancy = v2['initial_occupancy']['levels'][setting['occupancy']]
            home = v2['warning_home']['levels'][setting['warning_home']]
            manifest.update(population_file=f'{population_prefix}common_realization_seed{seed}.csv',
                            warning_home=dict(level=setting['warning_home'], **home),
                            initial_occupancy=dict(level=setting['occupancy'], **initial_occupancy),
                            exit_version=version, eligible_exits=sorted(eligible_exits))
        # Fixture-only switch: skip the approach decision so the arrival re-check runs end to end.
        skip_approach = v2.get('fixture_skip_approach_decision', False)
        if skip_approach is not False and (purpose != 'fixture' or skip_approach is not True):
            raise ValueError('Skipping the approach decision is restricted to technical fixtures')
        if purpose == 'fixture':
            manifest['fixture_skip_approach_decision'] = skip_approach
        readiness = {}
        for p in realized:
            p['ready_sec'] = int(p['ready_sec'])
            p['terminal_id'] = destinations[p['origin_id']]['terminal_id']
            p['selected_jdrt'] = scenario != 'R0' and p['intent_' + str(cell['demand_level'])] == 'True'
            if modern:
                key = p['vehicle_id'] or p['person_id']
                zone = evidence['zones'][p['origin_id']]
                curve = evidence['curves'][zone]
                if key not in readiness:
                    fraction = (hash_number(seed, key, 'ready') >> 203) / (1 << 53)
                    readiness[key] = departure(fraction, curve['points'], curve['eventual_fraction'],
                                               parameters['simulation']['duration_sec'])
                state, when = readiness[key]
                p.update(departure_class=state, ready_sec=when if when is not None else '')
        if purpose == 'smoke' and not modern and not full_cohort:
            eligible = [p for p in realized if p['terminal_id']
                        and destinations[p['origin_id']]['car_route'] != '[]'
                        and destinations[p['origin_id']]['walk_route'] != '[]']
            eligible.sort(key=lambda p: (float(destinations[p['origin_id']]['walk_length_m'] or math.inf), p['person_id']))
            vehicle_ids = sorted({p['vehicle_id'] for p in eligible if p['base_mode'] == 'car'})[:3]
            chosen = {p['person_id'] for p in realized if p['vehicle_id'] in vehicle_ids and p['vehicle_id']}
            for typ in ('type3', 'type4'):
                for column in ('intent_u05', 'intent_u50'):
                    chosen.update(p['person_id'] for p in [p for p in eligible
                                  if p['person_type'] == typ and p[column] == 'True'][:3])
                chosen.update(p['person_id'] for p in [p for p in eligible if p['person_type'] == typ][:3])
            future = {r['edge_id']: int(r['closure_sec']) for r in hazards
                      if r['mode'] == 'passenger' and r['closure_sec'] != '' and int(r['closure_sec']) > 0}
            # A technical cohort must exercise finite forecast branches, not only dry short walks.
            future_cases = []
            for typ in ('type3', 'type4'):
                for column in ('intent_u05', 'intent_u50'):
                    affected = []
                    for p in eligible:
                        if p['person_type'] != typ or p[column] != 'True':
                            continue
                        at = min((future.get(n, math.inf) for n in json.loads(
                            destinations[p['origin_id']]['car_route'])), default=math.inf)
                        if math.isfinite(at):
                            affected.append((at, p['person_id']))
                    selected = sorted(affected)[:2]
                    chosen.update(pid for at, pid in selected)
                    future_cases.append({'person_type': typ, 'intent_column': column,
                                         'available': len(affected), 'selected': selected})
            realized = [p for p in realized if p['person_id'] in chosen]
            smoke_ready = technical_ready_times(realized)
            for p in realized:
                p['ready_sec'] = smoke_ready[p['person_id']]
            manifest['smoke_fixture'] = {'basis': 'complete_private_crews_short_walks_and_future_closure_requests',
                'future_closure_cases': future_cases, 'people': len(realized),
                'readiness_override': 'first_group_index_mod_10_shared_private_crew_technical_only', 'core_adoption_permitted': False}
        write_csv(run_dir / 'common_realization.csv', realized)
        time_fields = ['received_sec', 'accepted_sec', 'boarding_started_sec', 'boarded_sec',
                       'alighting_started_sec', 'alighted_sec', 'cancel_sec', 'fallback_sec',
                       'depart_sec', 'arrival_sec', 'admitted_sec']
        people = {}
        for p in realized:
            mode = 'drt' if p['selected_jdrt'] else p['base_mode']
            state = 'not_ready'
            if modern and p['departure_class'] == 'evacuated_before_start':
                # Kept in the fixed Type4 denominator as its own class, never as left behind.
                state = 'evacuated_before_start'
            elif modern and p['departure_class'] != 'ready':
                state = 'undeparted'
            people[p['person_id']] = {**p, 'initial_mode': mode, 'mode': mode, 'status': state,
                **{key: '' for key in time_fields}, 'cancel_reason': '', 'fallback_reason': '',
                'deadline_sec': p['ready_sec'] + parameters['request_policy']['max_unboarded_wait_sec']
                    if p['selected_jdrt'] and state == 'not_ready' else '',
                'origin_ped_closed_wait_sec': 0., 'origin_vehicle_closed_wait_sec': 0.,
                'walk_model_passed_m': 0., 'walk_plan_length_m': 0.,
                'walk_speed_integral_m': 0., 'walk_budget_lead_m': 0.}
        graphs = load_graphs(directory)
        for node, attrs in graphs['passenger'].nodes(data=True):
            attrs['travel_sec'] = attrs['free_sec']
        original_nodes = {mode: set(g) for mode, g in graphs.items()}
        true_times = {(r['edge_id'], r['mode']): int(r['closure_sec']) for r in hazards if r['closure_sec'] != ''}
        # Pooling guard (JD-20261213 item 4) reads the hazard closures only, as registered.
        hazard_passenger = {edge: at for (edge, mode), at in true_times.items() if mode == 'passenger'}
        if modern:
            authority = {}
            for row in evidence['admin']:
                key = row['edge_id'], row['mode']
                authority[key] = min(authority.get(key, math.inf), row['closure_sec'])
            if any(edge not in original_nodes[mode] for edge, mode in authority):
                raise ValueError('Administrative closure has no eligible registered edge')
            true_times = merge_closures(true_times, authority)
        closure_events = defaultdict(lambda: defaultdict(set))
        for (edge, mode), at in true_times.items():
            closure_events[at][mode].add(edge)
        control_times = {at: closure_timing(at, manifest['step_sec']) for at in closure_events}
        forecast = dispatch_forecast(scenario, hazards, parameters)
        crews = defaultdict(list)
        for pid, p in people.items():
            if p['mode'] == 'car' and p['status'] == 'not_ready':
                crews[p['vehicle_id']].append(pid)
        vehicles = {vid: {'kind': 'car', 'members': members, 'origin_id': people[members[0]]['origin_id'],
            'terminal_id': people[members[0]]['terminal_id'], 'ready_sec': people[members[0]]['ready_sec'],
            'status': 'not_ready', 'route': [], 'distance_m': 0., 'empty_distance_m': 0.,
            'route_version': 0, 'active_person': '', 'reentry_expected': False} for vid, members in crews.items()}
        fleet_size = parameters['operation']['fleet_count'] if scenario != 'R0' else 0
        drt_types = {}
        if modern:
            # Mixed wagon/sedan fleet; seats stay conservative while the driver question is open.
            composition = v2['fleet_composition']
            classes = fleet_classes(composition['mix'], fleet_size)
            seats = passenger_seats_bound(composition['classes'], composition['capacity_includes_driver'])
            drt_types = {name: min(setting['pool'], seats[name]) for name in sorted(set(classes))}
        for i in range(fleet_size):
            vehicles[f'choice_drt_{i}'] = {'kind': 'drt', 'members': [], 'origin_id': '', 'terminal_id': '',
                'ready_sec': 0, 'status': 'pending_idle', 'route': [input_manifest['depot_edge']],
                'distance_m': 0., 'empty_distance_m': 0., 'route_version': 0, 'active_person': '', 'reentry_expected': False}
            if modern:
                vehicles[f'choice_drt_{i}'].update(vehicle_class=classes[i], capacity=drt_types[classes[i]])
        background_counts = {}
        if modern:
            if evidence['background'] is None:
                raise ValueError('Background routes are pending evidence')
            background_rows = scale_background(evidence['background'], home['background_factor'])
            background_counts = dict(factor=home['background_factor'],
                                     registered=sum(r['registered_count'] for r in background_rows),
                                     scaled=sum(r['count'] for r in background_rows), created=0,
                                     dropped_at_start=sum(r['count'] for r in evidence['background_dropped']))
            for index, row in enumerate(background_rows):
                inbound, outbound = row['entry_edge'], row['exit_edge']
                if inbound not in graphs['passenger'] or outbound not in graphs['passenger'] or inbound == outbound:
                    raise ValueError('Invalid background entry/exit pair')
                if row['class_id'] not in evidence['vehicle_types']:
                    raise ValueError('Unregistered background vehicle class')
                # Hour start uses the simulation clock, so the first incomplete hour can start below zero.
                hour_start = row['hour_start_sec']
                for trip, clock in enumerate(timed_departures(
                        row['count'], 3600, max(0, -hour_start), min(3600, end - hour_start))
                        if hour_start < end and hour_start + 3600 > 0 else []):
                    vid = f'background_{index}_{trip}'
                    vehicles[vid] = dict(kind='background', members=[], origin_id='', terminal_id='',
                        entry_edge=inbound, exit_edge=outbound, ready_sec=hour_start + clock,
                        class_id=row['class_id'], status='not_ready', route=[], distance_m=0., empty_distance_m=0.,
                        route_version=0, active_person='', reentry_expected=False)
                    background_counts['created'] += 1
            manifest['background_counts'] = background_counts
        toolchain = resolve_choice_toolchain(require_manifest=True)
        if toolchain['manifest_sha256'] != binding.input_manifest['toolchain_manifest_sha256']:
            raise ValueError('Technical runtime differs from the bound toolchain')
        binary = toolchain['sumo']
        traci = load_choice_traci(toolchain)
        tc = traci.constants
        manifest['runtime_sha256'] = choice_runtime_fingerprint(toolchain, traci)
        atomic_json(run_dir / 'manifest.json', manifest)
        route_xml = ET.Element('routes')
        ET.SubElement(route_xml, 'vType', id='car', vClass='passenger',
                      length=str(parameters['operation']['vehicle_length_m']), minGap=str(parameters['operation']['min_gap_m']))
        if modern:
            # Vehicle length stays at the v1 value for both classes (no class-specific evidence registered).
            for name, capacity in drt_types.items():
                ET.SubElement(route_xml, 'vType', id='drt_' + name, vClass='passenger',
                              length=str(parameters['operation']['vehicle_length_m']),
                              minGap=str(parameters['operation']['min_gap_m']), personCapacity=str(capacity))
        else:
            ET.SubElement(route_xml, 'vType', id='drt', vClass='passenger',
                          length=str(parameters['operation']['vehicle_length_m']), minGap=str(parameters['operation']['min_gap_m']),
                          personCapacity=str(parameters['operation']['passenger_capacity']))
        if modern:
            for key, attributes in evidence['vehicle_types'].items():
                if not attributes.keys() <= {'length', 'minGap', 'maxSpeed', 'speedFactor'}:
                    raise ValueError('Unexpected background vehicle attributes')
                ET.SubElement(route_xml, 'vType', id='background_' + key, vClass='passenger',
                              **{name: str(value) for name, value in attributes.items()})
        for typ, speed in parameters['population']['walk_mps'].items():
            attributes = {'id': 'walk_' + typ, 'vClass': 'pedestrian', 'maxSpeed': str(speed)}
            if purpose == 'fixture' and 'technical_walk_speed_factors' in parameters:
                attributes['speedFactor'] = str(parameters['technical_walk_speed_factors'][typ])
                attributes['speedDev'] = '0'
            ET.SubElement(route_xml, 'vType', **attributes)
        ET.ElementTree(route_xml).write(run_dir / 'types.rou.xml', encoding='utf-8', xml_declaration=True)
        command = [str(binary), '--net-file', os.path.relpath(directory / 'bounded.net.xml', run_dir),
            '--route-files', 'types.rou.xml', '--step-length', str(manifest['step_sec']), '--seed', str(seed),
            '--begin', '0', '--end', str(end + 1), '--time-to-teleport', '-1', '--collision.action', 'teleport',
            *pedestrian_options, '--step-method.ballistic', 'false', '--emergencydecel.warning-threshold',
            str(parameters['native_diagnostic_observation_contract']['emergency_warning_threshold']),
            '--no-step-log', 'true', '--duration-log.disable', 'true', '--error-log', 'sumo_errors.log',
            '--log', 'sumo.log', '--tripinfo-output', 'tripinfo.xml', '--tripinfo-output.write-unfinished', 'true']
        previous_directory = Path.cwd()
        try:
            os.chdir(run_dir)
            traci.start(command, label=run_id, doSwitch=False, verbose=False)
            connection = traci.getConnection(run_id)
        finally:
            os.chdir(previous_directory)
        t = connection
        manifest['owned_native_process'] = {'pid': t._process.pid, 'popen_args': list(t._process.args)}
        manifest['sumo_version'] = list(t.getVersion())
        atomic_json(run_dir / 'manifest.json', manifest)
        import sumolib
        net = sumolib.net.readNet(str(directory / 'bounded.net.xml'), withInternal=True)
        walk_topology = pedestrian_endpoint_topology(net, original_nodes['pedestrian'])
        transition_links = passenger_transition_links(ET.parse(directory / 'bounded.net.xml').getroot())
        lane_info, lanes_by_edge = {}, defaultdict(list)
        for edge in net.getEdges():
            name = edge.getID()
            if name.startswith(':'):
                continue
            for lane in edge.getLanes():
                lanes_by_edge[name].append(lane.getID())
                if lane.allows('passenger') and name not in lane_info:
                    lane_info[name] = (int(lane.getID().rsplit('_', 1)[1]), lane.getLength())
            if name not in original_nodes['passenger'] and name not in original_nodes['pedestrian']:
                for lane in lanes_by_edge[name]:
                    t.lane.setDisallowed(lane, sorted(set(t.lane.getDisallowed(lane)) | {'passenger'}))
        vehicle_vars = [tc.VAR_ROAD_ID, tc.VAR_LANE_ID, tc.VAR_SPEED, tc.VAR_DECEL, tc.VAR_EMERGENCY_DECEL, tc.VAR_DISTANCE, tc.VAR_ROUTE_INDEX,
                        tc.VAR_POSITION, tc.VAR_LANEPOSITION, tc.VAR_STOPSTATE]
        person_vars = [tc.VAR_ROAD_ID, tc.VAR_SPEED, tc.VAR_POSITION, tc.VAR_LANEPOSITION]
        for vid, vehicle in vehicles.items():
            if vehicle['kind'] == 'drt':
                depot = input_manifest['depot_edge']
                t.route.add('initial_' + vid, [depot])
                t.vehicle.add(vid, 'initial_' + vid, typeID='drt_' + vehicle['vehicle_class'] if modern else 'drt',
                              depart='now')
                lane, length = lane_info[depot]
                t.vehicle.setStop(vid, depot, pos=length - 1, laneIndex=lane, duration=end + 1, flags=tc.STOP_PARKING)
                t.vehicle.subscribe(vid, vehicle_vars)
        def gz_writer(name, fields):
            stream = gzip.open(run_dir / name, 'wt', encoding='utf-8', newline='', compresslevel=1)
            handles.append(stream)
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            return writer
        roads = gz_writer('edge_observations.csv.gz', ['time_sec', 'edge_id', 'mode', 'count',
            'mean_speed_mps', 'halting_count', 'traffic_count', 'traffic_mean_speed_mps',
            'traffic_halting_count', 'parked_count', 'reentry_pending_count', 'unplaced_reentry_count',
            'closed', 'observation_status'])
        actors = gz_writer('actor_observations.csv.gz', ['time_sec', 'phase', 'actor_id', 'kind', 'road_id', 'lane_id',
            'lane_position_m', 'x', 'y', 'speed_mps', 'decel_mps2', 'emergency_decel_mps2', 'distance_m', 'route_index', 'route_version', 'stop_state', 'status',
            'active_person', 'members', 'observation_kind', 'reentry_source_edge',
            'native_stop_lane_id', 'native_stop_start_pos_m', 'native_stop_end_pos_m', 'native_stop_flags'])
        snapshot_actors = gz_writer('snapshot_actor_observations.csv.gz', ['time_sec', 'phase', 'actor_id',
            'kind', 'road_id', 'speed_mps', 'observation_kind', 'stop_state',
            'reentry_source_edge', 'native_edge_contains_vehicle'])
        transitions = gz_writer('transitions.csv.gz', ['time_lower_sec', 'time_upper_sec', 'actor_id',
            'mode', 'from_edge', 'to_edge', 'kind', 'closure_sec', 'ambiguous'])
        candidate_fields = ['cycle', 'stage', 'time_sec', 'vehicle_id', 'person_id', 'pickup_sec', 'delivery_sec',
            'waiting_sec', 'vulnerability', 'forecast_remaining_sec', 'required_sec', 'pickup_kind', 'delivery_kind',
            'forecast_remaining_kind', 'required_kind', 'pickup_route', 'delivery_route',
            'source_edge', 'source_pos_m', 'source_speed_mps', 'source_decel_mps2', 'minimum_advance_m',
            'pickup_pos_m', 'terminal_pos_m', 'pickup_path', 'delivery_path',
            'pickup_before_deadline',
            'completion_within_horizon', 'gate_applicable', 'gate_pass', 'urgency', 'score', 'decision', 'reason']
        candidates_writer = gz_writer('candidates.csv.gz', candidate_fields)
        cycles = gz_writer('dispatch_cycles.csv.gz', ['cycle', 'time_sec', 'free_start', 'pending_start', 'stages', 'candidate_rows', 'accepted'])
        events = (run_dir / 'events.jsonl').open('w', encoding='utf-8')
        handles.append(events)
        def event(now, kind, **data):
            events.write(json.dumps({'time_sec': now, 'event': kind, **data}, ensure_ascii=False) + '\n')
        def person_state(pid, state, now, reason=''):
            old_state = people[pid]['status']
            if old_state != state:
                event(now, 'person_state', person_id=pid, before=old_state, after=state, reason=reason)
                people[pid]['status'] = state
        requests, waiting = {}, set()
        closed = {mode: set() for mode in graphs}
        applied, occupancy, last, walking_routes, route_cache = set(), Counter(), {}, {}, {}
        book = None
        if modern:
            book = FacilityCapacity({key: int(row['capacity']) for key, row in terminals.items()
                                     if row['kind'] == 'facility'}, initial_occupancy)
            occupancy = book.occupied
        final_states = FINAL | {'evacuated_before_start', 'undeparted'}
        exits = sorted(key for key, row in terminals.items() if row['kind'] == 'boundary_exit')
        if modern:
            if not eligible_exits <= set(exits):
                raise ValueError('Exit classification names an unknown boundary exit')
            # K3/K4/W destinations are limited to exits outside the estimated flood extent.
            exits = [key for key in exits if key in eligible_exits]
            if foot_exits & set(exits):
                raise ValueError('A Kinu bridge foot is listed as an eligible exit')
        arrival_claims = {}
        latest_v, latest_p, pending_arrivals = {}, {}, []
        cycle, route_counter = 0, 0
        counts = {key: 0 for key in ['steps', 'controller_ticks', 'snapshots', 'teleports', 'collisions',
            'transition_rows', 'closed_entry_rows', 'ambiguous_transitions', 'candidate_rows', 'dispatch_cycles',
            'missing_vehicle_subscriptions', 'missing_person_subscriptions', 'reentry_pending_frames',
            'departure_pending_frames', 'snapshot_actor_rows', 'arrival_decisions', 'arrival_without_decision']}
        def destination(pid):
            return terminals[people[pid]['terminal_id']]['edge_id']
        def point(kind, identifier, mode):
            return float(positions[kind, identifier]['car_pos_m' if mode == 'passenger' else 'pedestrian_pos_m'])
        def walking_path(start, target, position, target_position):
            return positioned_walk_route(walk_topology, start, target, position, target_position)
        def vehicle_path(vid, target, target_position, weight='free_sec', trace=True):
            lane, source_receipt = vehicle_path_source(t, vid, net)
            raw = source_receipt['native_source']
            current, position, speed = raw['road_id'], raw['lane_position_m'], raw['speed_mps']
            successors = [link.getToLane().getEdge().getID() for link in lane.getOutgoing()
                          if link.getToLane().allows('passenger')]
            path, travel, receipt = lane_constrained_car_route(graphs['passenger'], current,
                target, position, target_position, lane.getLength(), successors, speed,
                raw['decel_mps2'], manifest['step_sec'], bool(raw['stop_state'] & 1), weight)
            if trace:
                event(now, 'vehicle_route_feasibility', vehicle_id=vid, source_lane_id=raw['lane_id'],
                      target_edge=target, target_position_m=target_position, **source_receipt, **receipt)
            return path, travel
        def exit_candidates(path_to, keys):
            """(length, terminal_id, path) for each listed exit that has an open route."""
            choices = []
            for target in keys:
                path, length = path_to(target)
                if path:
                    choices.append((length, target, path))
            return choices

        def closest_exit(path_to):
            # K4/W overflow: nearest eligible exit regardless of direction.
            choices = exit_candidates(path_to, exits)
            if not choices:
                return '', []
            _, target, path = min(choices, key=lambda c: (c[0], c[1]))
            return target, path

        def reassign(vid, target, members, reason, **extra):
            old = vehicles[vid]['terminal_id']
            vehicles[vid]['terminal_id'] = target
            for pid in members:
                people[pid]['terminal_id'] = target
                if pid in requests:
                    requests[pid]['terminal_id'] = target
            event(now, 'terminal_reassigned', vehicle_id=vid, person_ids=list(members),
                  previous_terminal_id=old, terminal_id=target, reason=reason, **extra)

        def reserve(vid, target, members):
            reserved = book.reserve(vid, target, members)
            event(now, 'facility_reservation', vehicle_id=vid, terminal_id=target,
                  person_ids=list(members), reserved=reserved)
            return reserved

        def finish_vehicle_arrival(vid, members):
            v = vehicles[vid]
            facility = v['terminal_id']
            if (book and members and vid not in book.claims
                    and terminals.get(facility, {}).get('kind') == 'facility'
                    and (v['kind'] == 'car' or setting['overflow_drt'])):
                # The crew is decided as one party; a missed approach window is counted, not hidden.
                counts['arrival_without_decision'] += v.get('arrival_decision') is None
                event(now, 'facility_arrival_check', vehicle_id=vid, terminal_id=facility,
                      prior_decision=v.get('arrival_decision'))
                if not reserve(vid, facility, members):
                    for pid in members:
                        people[pid]['arrival_sec'] = now
                        person_state(pid, 'capacity_rejected', now, 'party_full_on_arrival')
                        event(now, 'person_terminal', person_id=pid, status='capacity_rejected', terminal_id=facility)
                    return
            if book and vid in book.claims:
                book.admit(vid, facility, members)
                arrival_claims.update((pid, facility) for pid in members)
                event(now, 'facility_claim_admitted', vehicle_id=vid, terminal_id=facility,
                      person_ids=list(members))
            pending_arrivals.extend(members)

        def arrival_decision(vid, now):
            """K4/W: decide fullness on the approach (pre-terminal or terminal edge), before removal."""
            v = vehicles[vid]
            data = latest_v.get(vid, {})
            current = data.get(tc.VAR_ROAD_ID, '')
            if not current or current.startswith(':') or v.get('reentry_expected'):
                return
            index, route = int(data.get(tc.VAR_ROUTE_INDEX, -1)), v['route']
            if not 0 <= index < len(route) or index < len(route) - 2:
                return
            facility = v['terminal_id']
            counts['arrival_decisions'] += 1
            receipt = dict(route_index=index, route_length=len(route), source_edge=current)
            if reserve(vid, facility, v['members']):
                v['arrival_decision'] = 'reserved'
                event(now, 'facility_arrival_decision', vehicle_id=vid, terminal_id=facility,
                      decision='reserved', **receipt)
                return
            target, path = closest_exit(lambda key: vehicle_path(
                vid, terminals[key]['edge_id'], point('terminal', key, 'passenger'), 'length', trace=False))
            event(now, 'facility_arrival_decision', vehicle_id=vid, terminal_id=facility,
                  decision='full_to_exit' if target else 'full_no_exit', exit_id=target, **receipt)
            v['arrival_decision'] = 'full_to_exit' if target else 'full_no_exit'
            if not target:
                return
            reason = 'private_capacity_overflow' if v['kind'] == 'car' else 'drt_capacity_overflow'
            reassign(vid, target, v['members'], reason)
            target_position = point('terminal', target, 'passenger')
            path, _ = vehicle_path(vid, terminals[target]['edge_id'], target_position)
            if not path:
                raise RuntimeError('Selected overflow exit lost its route within the same tick')
            if v['kind'] == 'drt':
                bus_route(vid, path, now, target_position)
                return
            # TraCI cannot move a private car's arrival position, so the exit is a parking stop
            # and the controller completes the trip when the car is stopped there.
            actual = set_vehicle_route(t, vid, path, lane_info, end + 1, stop_pos=target_position)
            source_index = len(actual) - len(path)
            if source_index < 0 or actual[source_index:] != path:
                raise RuntimeError('Private overflow route does not retain its remaining suffix')
            v.update(route=actual, route_version=v['route_version'] + 1, overflow_stop=True,
                     target_position_m=target_position)
            last[vid] = (current, now, source_index)
            event(now, 'private_reroute', vehicle_id=vid, route=actual, requested_remaining_route=path,
                  source_edge=current, source_lane_position=t.vehicle.getLanePosition(vid),
                  target_position_m=target_position, route_version=v['route_version'], reason=reason)

        def overflow_stop_arrival(vid, now):
            v = vehicles[vid]
            data = latest_v.get(vid, {})
            if not int(data.get(tc.VAR_STOPSTATE, 0)) & 1 or data.get(tc.VAR_ROAD_ID) != v['route'][-1]:
                return
            observe_transition(vid, 'passenger', v['route'][-1], now, v['route'],
                               observed_index=len(v['route']) - 1)
            event(now, 'private_overflow_arrival', vehicle_id=vid, terminal_id=v['terminal_id'])
            # Release the exit stop first so SUMO does not report an aborted stop on removal.
            clear_vehicle_stops(t, vid)
            remove_sumo_actor(t, vid, 'passenger')
            finish_vehicle_arrival(vid, v['members'])
            v['status'] = 'arrived'
            last.pop(vid, None)
        def current_walk_stage(pid):
            for index in range(t.person.getRemainingStages(pid)):
                stage = t.person.getStage(pid, index)
                if stage.type == tc.STAGE_WALKING:
                    return index, stage
            raise RuntimeError('Active walker lacks a walking stage')
        def request_event(pid, trigger, now, **data):
            q = requests[pid]
            previous = q['status']
            q['status'] = request_transition(previous, trigger)
            event(now, 'request_state', person_id=pid, request_id=q['request_id'], before=previous,
                  after=q['status'], trigger=trigger, **data)
        def start_walk(pid, now, fallback=False):
            p = people[pid]
            origin = origins[p['origin_id']]['edge_id']
            if fallback:
                p['fallback_sec'] = now
                p['mode'] = 'walk'
                person_state(pid, 'fallback_pending', now)
                event(now, 'fallback_attempt', person_id=pid, origin_edge=origin, terminal_id=p['terminal_id'])
            origin_position = point('origin', p['origin_id'], 'pedestrian') if origin else 0
            target_position = point('terminal', p['terminal_id'], 'pedestrian') if p['terminal_id'] else 0
            path, estimate = walking_path(origin, destination(pid), origin_position, target_position) if origin and p['terminal_id'] else ([], math.inf)
            reason = ('no_origin_connection' if not origin else 'no_route' if not p['terminal_id']
                      else 'initial_or_current_closed' if origin in closed['pedestrian'] else 'no_route' if not path else '')
            if reason:
                p['fallback_reason'] = reason if fallback else ''
                person_state(pid, reason, now)
                return
            if pid in t.person.getIDList():
                raise RuntimeError('Duplicate walking actor: ' + pid)
            t.person.add(pid, origin, pos=origin_position, typeID='walk_' + p['person_type'])
            t.person.appendWalkingStage(pid, path, arrivalPos=target_position,
                                        speed=parameters['population']['walk_mps'][p['person_type']])
            t.person.setSpeed(pid, parameters['population']['walk_mps'][p['person_type']])
            _, stage = current_walk_stage(pid)
            length = stage.length
            event(now, 'walk_plan', person_id=pid, stage='initial', route=path, depart_pos=origin_position,
                  arrival_pos=target_position, endpoint_estimate_m=estimate, sumo_plan_length_m=length,
                  model_passed_m=p['walk_model_passed_m'], speed_integral_m=p['walk_speed_integral_m'],
                  enforced_stage_speed_mps=parameters['population']['walk_mps'][p['person_type']],
                  person_type_id=t.person.getTypeID(pid),
                  person_type_max_mps=t.vehicletype.getMaxSpeed(t.person.getTypeID(pid)),
                  person_max_mps=t.person.getMaxSpeed(pid), person_speed_factor=t.person.getSpeedFactor(pid))
            if not math.isfinite(length) or length < 0:
                raise RuntimeError('Invalid SUMO planned walking distance')
            if length > parameters['population']['walk_limit_m']:
                t.person.remove(pid)
                p['fallback_reason'] = 'walk_limit' if fallback else ''
                person_state(pid, 'walk_limit', now)
                return
            p['walk_plan_length_m'] = length
            t.person.subscribe(pid, person_vars)
            walking_routes[pid] = path
            p['depart_sec'] = now
            person_state(pid, 'travelling_walk', now)
            event(now, 'walk_departure', person_id=pid, fallback=fallback, route=path, length_m=length)
        def cancel_request(pid, now, trigger, vehicle_id='', park=True):
            p, q = people[pid], requests[pid]
            request_event(pid, trigger, now, vehicle_id=vehicle_id)
            q['cancel_sec'] = p['cancel_sec'] = now
            q['cancel_reason'] = p['cancel_reason'] = trigger
            waiting.discard(pid)
            event(now, 'request_cancelled', person_id=pid, vehicle_id=vehicle_id, reason=trigger)
            if vehicle_id:
                v = vehicles[vehicle_id]
                v['active_person'] = ''
                if park:
                    v['status'] = 'pool_cancel_pending' if v['members'] else 'cancel_pending'
            start_walk(pid, now, fallback=True)
        def remove_actor(actor, mode, reason, now):
            event(now, 'actor_removed', actor_id=actor, mode=mode, reason=reason)
            remove_sumo_actor(t, actor, mode)
            if mode == 'pedestrian':
                person_state(actor, reason, now)
                walking_routes.pop(actor, None)
            else:
                v = vehicles[actor]
                pid = v['active_person']
                if book and actor in book.claims:
                    claimed_facility = book.claims[actor][0]
                    book.release(actor)
                    event(now, 'facility_claim_released', vehicle_id=actor, terminal_id=claimed_facility)
                if pid and pid not in v['members']:
                    if people[pid]['status'] == 'assigned_origin':
                        cancel_request(pid, now, 'vehicle_failed', actor, park=False)
                    else:
                        request_event(pid, 'vehicle_failed', now, vehicle_id=actor)
                        person_state(pid, 'stranded_drt', now, reason)
                for member in v['members']:
                    if v['kind'] == 'drt':
                        request_event(member, 'vehicle_failed', now, vehicle_id=actor)
                    person_state(member, reason if v['kind'] == 'car' else 'stranded_drt', now)
                v.update(status='stranded', members=[], active_person='')
            last.pop(actor, None)
        def bus_route(vid, path, now, target_position):
            v = vehicles[vid]
            current = t.vehicle.getRoadID(vid)
            position = t.vehicle.getLanePosition(vid)
            distance = t.vehicle.getDistance(vid)
            actual_path = set_vehicle_route(t, vid, path, lane_info, end + 1, stop_pos=target_position)
            v['route'], v['route_version'] = actual_path, v['route_version'] + 1
            v['reentry_expected'] = t.vehicle.getPosition(vid)[0] == tc.INVALID_DOUBLE_VALUE
            v['reentry_source_edge'], v['target_position_m'] = current, target_position
            source_index = len(actual_path) - len(path)
            if source_index < 0 or actual_path[source_index:] != path:
                raise RuntimeError('Native route does not retain the requested remaining suffix')
            last[vid] = (current, now, source_index)
            event(now, 'drt_route', vehicle_id=vid, route=actual_path, requested_remaining_route=path, source_edge=current,
                  source_lane_position=position, source_distance_m=distance, target_position_m=target_position,
                  route_version=v['route_version'], source_route_index=source_index,
                  reentry_expected=v['reentry_expected'])

        def start_delivery(vid, now):
            v = vehicles[vid]
            members = v['members']
            v['active_person'] = members[0]
            target = people[members[0]]['terminal_id']
            v['terminal_id'] = target
            # W decides fullness on the approach, like K4, so a new trip starts undecided.
            v['arrival_decision'] = None
            target_position = point('terminal', target, 'passenger')
            path, _ = vehicle_path(vid, terminals[target]['edge_id'], target_position)
            if not path:
                remove_actor(vid, 'passenger', 'stranded_drt', now)
                return
            bus_route(vid, path, now, target_position)
            v['status'] = 'delivery'

        def pooled_pickup(vid, now):
            v = vehicles[vid]
            if len(v['members']) >= v['capacity']:
                return False
            terminal = people[v['members'][0]]['terminal_id']
            pick_records = v['pool_pickups']
            options = []
            for pid in sorted(waiting):
                p = people[pid]
                if p['terminal_id'] != terminal:
                    continue
                origin = origins[p['origin_id']]['edge_id']
                origin_pos = point('origin', p['origin_id'], 'passenger')
                path, pickup = vehicle_path(vid, origin, origin_pos, 'travel_sec', trace=False)
                delivery_path, delivery = positioned_car_route(graphs['passenger'], origin, destination(pid), origin_pos,
                    point('terminal', terminal, 'passenger'), 'travel_sec')
                arrival = now + pickup + board_time + delivery
                completion = arrival + alight_duration(len(v['members']) + 1)
                # People already on board must be expected to arrive before any hazard closure on the route.
                route_edges = list(path) + list(delivery_path)
                clear, earliest = pool_hazard_clear(arrival, route_edges, hazard_passenger)
                if not clear:
                    event(now, 'pool_pickup_rejected_hazard', person_id=pid, vehicle_id=vid,
                          estimated_arrival_sec=arrival, route_hazard_closure_sec=earliest)
                    continue
                proposed = Pickup(pid, terminal, now + pickup, p['deadline_sec'])
                if add_pickup(pick_records, proposed, v['capacity'], completion, end) is not None:
                    key = (-int(setting['type4_first'] and p['person_type'] == 'type4'),
                           p['ready_sec'], pickup, pid)
                    options.append((key, pid, origin_pos, proposed, completion, arrival, earliest, route_edges))
            if not options:
                return False
            _, pid, origin_pos, proposed, completion, arrival, earliest, route_edges = min(options)
            path, _ = vehicle_path(vid, origins[people[pid]['origin_id']]['edge_id'], origin_pos, 'travel_sec')
            bus_route(vid, path, now, origin_pos)
            v.update(status='pickup', active_person=pid)
            requests[pid]['vehicle_id'] = vid
            request_event(pid, 'accepted', now, vehicle_id=vid, pooled=True)
            requests[pid]['accepted_sec'] = people[pid]['accepted_sec'] = now
            person_state(pid, 'assigned_origin', now)
            waiting.remove(pid)
            event(now, 'pool_pickup_added', person_id=pid, vehicle_id=vid, terminal_id=terminal,
                  current_members=list(v['members']), estimated_pickup_sec=proposed.start,
                  estimated_completion_sec=completion, deadline_sec=proposed.deadline,
                  estimated_arrival_sec=arrival, route_hazard_closure_sec=earliest, route_edges=route_edges)
            return True

        def observe_transition(actor, mode, edge, now, path, observed_index=None):
            prior = last.get(actor)
            if mode == 'passenger':
                index = (observed_index if observed_index is not None else
                         int(latest_v.get(actor, {}).get(tc.VAR_ROUTE_INDEX, len(path) - 1)))
            else:
                index = path.index(edge)
            if mode == 'passenger' and actor in vehicles and vehicles[actor]['status'] == 'arrived':
                index = len(path) - 1
            if prior and (prior[0] != edge or index > prior[2]):
                try:
                    lo, hi = (prior[2], index) if mode == 'passenger' else (path.index(prior[0]), index)
                    entered, ambiguous = (path[lo + 1:hi + 1] if hi > lo else [edge]), hi <= lo
                except ValueError:
                    entered, ambiguous = [edge], True
                for target in entered:
                    at = true_times.get((target, mode))
                    violation = at is not None and now >= at
                    transitions.writerow({'time_lower_sec': prior[1], 'time_upper_sec': now, 'actor_id': actor,
                        'mode': mode, 'from_edge': prior[0], 'to_edge': target, 'kind': 'closed_entry' if violation else 'transition',
                        'closure_sec': at if at is not None else '', 'ambiguous': ambiguous})
                    counts['transition_rows'] += 1
                    counts['closed_entry_rows'] += int(violation)
                    counts['ambiguous_transitions'] += int(ambiguous)
            last[actor] = (edge, now, index)
        wall_start = time.monotonic()
        while True:
            now = float(t.simulation.getTime())
            controller_tick = now % parameters['simulation']['controller_sec'] == 0
            if controller_tick:
                counts['controller_ticks'] += 1
            for pid in t.simulation.getArrivedPersonIDList():
                if pid in people and people[pid]['status'] not in final_states:
                    people[pid]['walk_model_passed_m'] += people[pid]['walk_plan_length_m']
                    people[pid]['walk_plan_length_m'] = 0.
                    path = walking_routes.pop(pid, [])
                    if path:
                        observe_transition(pid, 'pedestrian', path[-1], now, path)
                    pending_arrivals.append(pid)
                    last.pop(pid, None)
            for vid in t.simulation.getArrivedIDList():
                if vid in vehicles:
                    v = vehicles[vid]
                    if v['kind'] == 'drt' and v['status'] != 'stranded':
                        raise RuntimeError('DRT vehicle left controlled service: ' + vid)
                    if v['kind'] == 'car' and v['status'] not in ('stranded', 'arrived'):
                        observe_transition(vid, 'passenger', v['route'][-1], now, v['route'],
                                           observed_index=len(v['route']) - 1)
                        finish_vehicle_arrival(vid, v['members'])
                        v['status'] = 'arrived'
                        last.pop(vid, None)
                    if v['kind'] == 'background' and v['status'] not in ('stranded', 'arrived'):
                        observe_transition(vid, 'passenger', v['route'][-1], now, v['route'],
                                           observed_index=len(v['route']) - 1)
                        event(now, 'background_exited', vehicle_id=vid, edge_id=v['exit_edge'])
                        v['status'] = 'arrived'
                        last.pop(vid, None)
            due = [at for at in sorted(closure_events) if at <= end
                   and control_times[at]['control_call_sec'] <= now and at not in applied]
            for at in due:
                for mode, names in closure_events[at].items():
                    closed[mode].update(names)
                    graphs[mode].remove_nodes_from(names)
                    for name in sorted(names):
                        if mode == 'passenger':
                            for lane in lanes_by_edge[name]:
                                t.lane.setDisallowed(lane, sorted(set(t.lane.getDisallowed(lane)) | {'passenger'}))
                        elif (name, 0) in walk_topology:
                            walk_topology.remove_nodes_from([(name, 0), (name, 1)])
                        event(now, 'closure_applied', edge_id=name, mode=mode, **control_times[at])
                applied.add(at)
            if due:
                route_cache.clear()
            route_changed = set()
            for vid, v in vehicles.items():
                if v['status'] in ('not_ready', 'arrived', 'stranded'):
                    continue
                data = latest_v.get(vid, {})
                current = data.get(tc.VAR_ROAD_ID, '')
                if not current and v['reentry_expected'] and v['reentry_source_edge'] in closed['passenger']:
                    remove_actor(vid, 'passenger', 'initial_or_current_closed', now)
                    continue
                action, next_external = vehicle_closure_action(v['route'], current,
                    int(data.get(tc.VAR_ROUTE_INDEX, -1)), closed['passenger'])
                if action in ('clear', 'defer'):
                    continue
                if action in ('remove_current', 'remove_junction'):
                    remove_actor(vid, 'passenger', 'initial_or_current_closed' if action == 'remove_current' else 'route_cut', now)
                    continue
                target_position = (v['target_position_m'] if v['kind'] in ('drt', 'background')
                                   else point('terminal', v['terminal_id'], 'passenger'))
                replacement, _ = vehicle_path(vid, v['route'][-1], target_position)
                if not replacement:
                    remove_actor(vid, 'passenger', 'route_cut', now)
                elif v['kind'] == 'drt':
                    bus_route(vid, replacement, now, target_position)
                    route_changed.add(vid)
                else:
                    route_changed.add(vid)
                    apply_remaining_route(t, vid, replacement, 'reroute_' + vid + '_' + str(v['route_version'] + 1))
                    v['route'], v['route_version'] = list(t.vehicle.getRoute(vid)), v['route_version'] + 1
                    event(now, 'background_reroute' if v['kind'] == 'background' else 'private_reroute',
                          vehicle_id=vid, route=v['route'],
                          requested_remaining_route=replacement, source_edge=current,
                          source_lane_position=t.vehicle.getLanePosition(vid),
                          target_position_m=target_position, route_version=v['route_version'])
                    source_index = len(v['route']) - len(replacement)
                    if source_index < 0 or v['route'][source_index:] != replacement:
                        raise RuntimeError('Private route does not retain its remaining suffix')
                    last[vid] = (current, now, source_index)
            if modern:
                for vid, v in vehicles.items():
                    if vid in route_changed or v['status'] in ('not_ready', 'arrived', 'stranded'):
                        continue
                    if v['kind'] == 'car' and v.get('overflow_stop'):
                        overflow_stop_arrival(vid, now)
                    elif (not skip_approach and v.get('arrival_decision') is None and v['members']
                          and terminals.get(v['terminal_id'], {}).get('kind') == 'facility'
                          and (v['kind'] == 'car' or (v['kind'] == 'drt' and v['status'] == 'delivery'
                                                      and setting['overflow_drt']))):
                        arrival_decision(vid, now)
            for pid, path in list(walking_routes.items()):
                current = latest_p.get(pid, {}).get(tc.VAR_ROAD_ID, '')
                action, next_external = pedestrian_closure_action(path, current, last.get(pid, ('', 0))[0], closed['pedestrian'])
                if action in ('clear', 'defer'):
                    continue
                if action in ('remove_current', 'remove_junction'):
                    remove_actor(pid, 'pedestrian', 'initial_or_current_closed' if action == 'remove_current' else 'route_cut', now)
                    continue
                position = t.person.getLanePosition(pid)
                p = people[pid]
                target_position = point('terminal', p['terminal_id'], 'pedestrian')
                replacement, estimate = walking_path(current, destination(pid), position, target_position)
                if not replacement:
                    remove_actor(pid, 'pedestrian', 'route_cut', now)
                else:
                    index, stage = current_walk_stage(pid)
                    before_xy = t.person.getPosition(pid)
                    previous_plan = p['walk_plan_length_m']
                    stage.edges, stage.departPos = path[path.index(current):], position
                    stage.arrivalPos = target_position
                    replacement_receipts = [replace_walk_stage_receipt(t, pid, index, stage, 'old_remaining')]
                    _, remaining_stage = current_walk_stage(pid)
                    old_remaining = remaining_stage.length
                    passed = previous_plan - old_remaining
                    p['walk_model_passed_m'] += max(0, passed)
                    remaining_stage.edges, remaining_stage.departPos = replacement, position
                    replacement_receipts.append(replace_walk_stage_receipt(t, pid, index, remaining_stage, 'new_route'))
                    # Stage serialization has no walking-speed field; preserve the registered bound.
                    t.person.setSpeed(pid, parameters['population']['walk_mps'][p['person_type']])
                    _, new_stage = current_walk_stage(pid)
                    if t.person.getPosition(pid) != before_xy or t.person.getLanePosition(pid) != position:
                        raise RuntimeError('Walking stage replacement moved the person')
                    p['walk_plan_length_m'] = new_stage.length
                    spent = max(p['walk_model_passed_m'], p['walk_speed_integral_m'])
                    event(now, 'walk_plan', person_id=pid, stage='reroute', route=replacement,
                          depart_pos=position, arrival_pos=target_position, endpoint_estimate_m=estimate,
                          previous_plan_m=previous_plan, old_remaining_m=old_remaining,
                          signed_progress_m=passed, model_passed_m=p['walk_model_passed_m'],
                          speed_integral_m=p['walk_speed_integral_m'], sumo_plan_length_m=new_stage.length,
                          enforced_stage_speed_mps=parameters['population']['walk_mps'][p['person_type']],
                          replacement_receipts=replacement_receipts,
                          person_type_id=t.person.getTypeID(pid),
                          person_type_max_mps=t.vehicletype.getMaxSpeed(t.person.getTypeID(pid)),
                          person_max_mps=t.person.getMaxSpeed(pid), person_speed_factor=t.person.getSpeedFactor(pid))
                    if not math.isfinite(new_stage.length) or new_stage.length < 0:
                        raise RuntimeError('Invalid SUMO rerouted walking distance')
                    if spent + new_stage.length > parameters['population']['walk_limit_m']:
                        remove_actor(pid, 'pedestrian', 'walk_limit', now)
                        continue
                    walking_routes[pid] = replacement
                    last[pid] = (current, now, 0)
                    event(now, 'walk_reroute', person_id=pid, route=replacement, depart_pos=position)
            if controller_tick:
                for pid, p in people.items():
                    if unboarded_expired(p['status'], now, p['deadline_sec'] if p['deadline_sec'] != '' else math.inf):
                        cancel_request(pid, now, 'timeout', requests[pid]['vehicle_id'])
            for vid, v in vehicles.items():
                if v['kind'] == 'background' and v['status'] == 'not_ready' and v['ready_sec'] <= now:
                    origin, target = v['entry_edge'], v['exit_edge']
                    origin_position = float(parameters['position_contract']['minimum_front_pos_m'])
                    # One metre before the end, as for exits; 0 m on edges shorter than 1 m (bridge gaps).
                    target_position = foot_position(graphs['passenger'].nodes[target]['length']) if target in graphs['passenger'] else 0
                    path, _ = positioned_car_route(graphs['passenger'], origin, target, origin_position, target_position)
                    if not path:
                        v['status'] = 'stranded'
                        event(now, 'background_not_inserted', vehicle_id=vid, reason='no_open_path')
                        continue
                    route_id = 'initial_' + vid
                    t.route.add(route_id, path)
                    t.vehicle.add(vid, route_id, typeID='background_' + v['class_id'], depart='now',
                                  departLane='best', departPos=str(origin_position), arrivalPos=str(target_position))
                    t.vehicle.subscribe(vid, vehicle_vars)
                    v.update(route=path, status='pending', target_position_m=target_position)
                    last[vid] = (path[0], now, 0)
                    event(now, 'background_departure_requested', vehicle_id=vid, route=path,
                          depart_pos=origin_position, arrival_pos=target_position)
                    continue
                if v['kind'] != 'car' or v['status'] != 'not_ready' or v['ready_sec'] > now:
                    continue
                origin = origins[v['origin_id']]['edge_id']
                origin_position = point('origin', v['origin_id'], 'passenger') if origin else 0
                target_position = point('terminal', v['terminal_id'], 'passenger') if v['terminal_id'] else 0
                path, _ = (positioned_car_route(graphs['passenger'], origin, terminals[v['terminal_id']]['edge_id'],
                            origin_position, target_position) if origin and v['terminal_id'] else ([], math.inf))
                if modern and origin in graphs['passenger']:
                    direction = None
                    draw = (hash_number(seed, vid, 'outside') >> 203) / (1 << 53)
                    if draw < v2['outflow']['car_fraction']:
                        weights = v2['outflow']['directions']
                        rank = (hash_number(seed, vid, 'outside_direction') >> 203) / (1 << 53)
                        cutoff = rank * sum(weights.values())
                        for direction, weight in weights.items():
                            cutoff -= weight
                            if cutoff < 0:
                                break
                    # K4: no reservation at departure; fullness is decided on the approach.
                    if direction:
                        def route_to(key):
                            return positioned_car_route(
                                graphs['passenger'], origin, terminals[key]['edge_id'], origin_position,
                                point('terminal', key, 'passenger'), 'length')
                        classification = evidence['directions']
                        in_direction = [key for key in exits if classification.get(key) == direction]
                        # West-bound cars may also take a Kinu bridge foot; no other direction does.
                        drawn = in_direction + sorted(k for k in foot_exits if classification.get(k) == direction)
                        # No open exit in the drawn direction -> nearest of the 13/4 exits in another direction.
                        target, path, rule = outflow_exit(
                            exit_candidates(route_to, drawn),
                            lambda: exit_candidates(route_to, [k for k in exits if k not in in_direction]))
                        event(now, 'outflow_destination', vehicle_id=vid, direction=direction, rule=rule,
                              terminal_id=target, open_in_direction=rule == 'directional_exit')
                        if target:
                            reassign(vid, target, v['members'], rule, direction=direction)
                            target_position = point('terminal', target, 'passenger')
                if not path:
                    reason = 'no_origin_connection' if not origin else 'initial_or_current_closed' if origin in closed['passenger'] else 'no_route'
                    for pid in v['members']:
                        person_state(pid, reason, now)
                    v['status'] = 'stranded'
                    continue
                route_counter += 1
                rid = 'private_' + str(route_counter)
                t.route.add(rid, path)
                t.vehicle.add(vid, rid, typeID='car', depart='now', departLane='best',
                              departPos=str(origin_position), arrivalPos=str(target_position))
                t.vehicle.subscribe(vid, vehicle_vars)
                v.update(route=path, status='pending')
                last[vid] = (path[0], now, 0)
                for pid in v['members']:
                    people[pid]['depart_sec'] = now
                    person_state(pid, 'travelling_car', now)
                event(now, 'private_departure_requested', vehicle_id=vid, members=v['members'], route=path, route_version=0,
                      depart_pos=origin_position, arrival_pos=target_position)
            for pid, p in people.items():
                if p['mode'] == 'car' or p['status'] != 'not_ready' or p['ready_sec'] > now:
                    continue
                event(now, 'person_ready', person_id=pid)
                if p['mode'] == 'walk':
                    start_walk(pid, now)
                    continue
                q = {'request_id': 'request_' + pid, 'person_id': pid, 'status': 'none', 'vehicle_id': '',
                     'terminal_id': p['terminal_id'], 'deadline_sec': p['deadline_sec'],
                     **{field: '' for field in time_fields}, 'cancel_reason': ''}
                requests[pid] = q
                request_event(pid, 'received', now)
                q['received_sec'] = p['received_sec'] = now
                event(now, 'request_received', person_id=pid, deadline_sec=p['deadline_sec'])
                if not origins[p['origin_id']]['edge_id'] or not p['terminal_id']:
                    request_event(pid, 'invalid_input', now)
                    person_state(pid, 'no_origin_connection' if not origins[p['origin_id']]['edge_id'] else 'no_route', now)
                else:
                    person_state(pid, 'waiting_origin', now)
                    waiting.add(pid)
            active_ids = set(t.vehicle.getIDList())
            for vid, v in vehicles.items():
                if v['kind'] != 'drt' or vid not in active_ids or v['status'] == 'stranded':
                    continue
                if v['status'] in ('cancel_pending', 'pool_cancel_pending'):
                    path = cancel_vehicle_to_wait(t, vid, lane_info, end + 1, manifest['step_sec'])
                    if path:
                        v.update(route=path, status='pool_cancel_wait' if v['members'] else 'cancel_wait',
                                 route_version=v['route_version'] + 1)
                        source = path[-1]
                        last[vid] = (source, now, len(path) - 1)
                        event(now, 'cancel_wait_route', vehicle_id=vid, route=path, route_version=v['route_version'],
                              requested_remaining_route=[source], source_edge=source,
                              source_lane_position=t.vehicle.getLanePosition(vid))
                    continue
                if not controller_tick:
                    continue
                current = t.vehicle.getRoadID(vid)
                stopped = t.vehicle.isStopped(vid)
                if v['status'] in ('pending_idle', 'cancel_wait') and stopped:
                    v['status'] = 'idle'
                elif v['status'] == 'pool_cancel_wait' and stopped:
                    start_delivery(vid, now)
                elif v['status'] in ('pickup', 'delivery') and stopped and current == v['route'][-1]:
                    pid = v['active_person']
                    boarding = v['status'] == 'pickup'
                    trigger = 'boarding_started' if boarding else 'alighting_started'
                    if boarding and not now < people[pid]['deadline_sec']:
                        raise RuntimeError('Deadline cancellation did not precede boarding')
                    party = [pid] if boarding else v['members']
                    for member in party:
                        request_event(member, trigger, now, vehicle_id=vid)
                        requests[member][trigger + '_sec'] = people[member][trigger + '_sec'] = now
                        person_state(member, 'boarding' if boarding else 'alighting', now)
                        event(now, trigger, person_id=member, vehicle_id=vid)
                    v.update(status='boarding' if boarding else 'alighting',
                             until_sec=now + (board_time if boarding else alight_duration(len(party))))
                elif v['status'] == 'boarding' and now >= v['until_sec']:
                    pid = v['active_person']
                    if not modern:
                        target_position = point('terminal', people[pid]['terminal_id'], 'passenger')
                        path, _ = vehicle_path(vid, destination(pid), target_position)
                        if not path:
                            remove_actor(vid, 'passenger', 'stranded_drt', now)
                            continue
                    request_event(pid, 'boarded', now, vehicle_id=vid)
                    requests[pid]['boarded_sec'] = people[pid]['boarded_sec'] = now
                    v['members'].append(pid)
                    v['maximum_onboard'] = max(v.get('maximum_onboard', 0), len(v['members']))
                    person_state(pid, 'onboard', now)
                    if modern:
                        event(now, 'drt_boarded', person_id=pid, vehicle_id=vid, onboard_count=len(v['members']))
                        v['pool_pickups'].append(Pickup(pid, people[pid]['terminal_id'],
                            people[pid]['boarding_started_sec'], people[pid]['deadline_sec']))
                        if not pooled_pickup(vid, now):
                            start_delivery(vid, now)
                    else:
                        bus_route(vid, path, now, target_position)
                        v['status'] = 'delivery'
                        event(now, 'drt_boarded', person_id=pid, vehicle_id=vid, onboard_count=1)
                elif v['status'] == 'alighting' and now >= v['until_sec']:
                    finish_vehicle_arrival(vid, v['members'])
                    for index, pid in enumerate(v['members'], 1):
                        request_event(pid, 'alighted', now, vehicle_id=vid)
                        requests[pid]['alighted_sec'] = people[pid]['alighted_sec'] = now
                        event(now, 'drt_alighted', person_id=pid, vehicle_id=vid,
                              onboard_count=len(v['members']) - index)
                    v.update(members=[], active_person='', status='idle')
            if pending_arrivals:
                previous = {pid: people[pid]['status'] for pid in set(pending_arrivals)}
                if book:
                    for pid in sorted(previous):
                        p = people[pid]
                        target = p['terminal_id']
                        p['arrival_sec'] = now
                        if terminals[target]['kind'] == 'boundary_exit':
                            p['status'] = 'boundary_exit'
                        elif arrival_claims.pop(pid, None) == target or book.reserve(pid, target, [pid]):
                            if pid in book.claims:
                                book.admit(pid, target, [pid])
                            p.update(status='admitted', admitted_sec=now)
                        else:
                            p['status'] = 'capacity_rejected'
                else:
                    allocate_arrivals(pending_arrivals, people, terminals, occupancy, now)
                for pid in sorted(previous):
                    event(now, 'person_state', person_id=pid, before=previous[pid], after=people[pid]['status'], reason='terminal')
                    event(now, 'person_terminal', person_id=pid, status=people[pid]['status'], terminal_id=people[pid]['terminal_id'])
                pending_arrivals = []
            if scenario != 'R0' and now % parameters['simulation']['dispatch_sec'] == 0:
                cycle += 1
                counts['dispatch_cycles'] += 1
                free = sorted(vid for vid, v in vehicles.items() if v['kind'] == 'drt' and v['status'] == 'idle')
                cycle_info = {'cycle': cycle, 'time_sec': now, 'free_start': len(free), 'pending_start': len(waiting),
                              'stages': 0, 'candidate_rows': 0, 'accepted': 0}
                while free and waiting:
                    cycle_info['stages'] += 1
                    candidates = []
                    for vid in free:
                        if not t.vehicle.isStopped(vid):
                            raise RuntimeError('Idle dispatch vehicle is not physically stopped')
                        current = t.vehicle.getRoadID(vid)
                        if current not in graphs['passenger']:
                            raise RuntimeError('Idle vehicle is not on an observed open edge')
                        start_position = t.vehicle.getLanePosition(vid)
                        source_speed = t.vehicle.getSpeed(vid)
                        source_decel = t.vehicle.getDecel(vid)
                        minimum_advance = (source_speed * source_speed / (2 * source_decel)
                            + source_speed * manifest['step_sec'] + 1 if not t.vehicle.isStopped(vid) else 0)
                        source_tree = nx.single_source_dijkstra(graphs['passenger'], current,
                            weight=lambda a, b, data: graphs['passenger'].nodes[b]['travel_sec'])
                        for pid in sorted(waiting):
                            p = people[pid]
                            origin = origins[p['origin_id']]['edge_id']
                            pickup_position = point('origin', p['origin_id'], 'passenger')
                            target_position = point('terminal', p['terminal_id'], 'passenger')
                            pickup_path, pickup = positioned_car_route(graphs['passenger'], current, origin,
                                start_position, pickup_position, 'travel_sec', minimum_advance, source_tree)
                            key = ('delivery', origin, destination(pid), pickup_position, target_position,
                                   len(closed['passenger']))
                            if key not in route_cache:
                                route_cache[key] = positioned_car_route(graphs['passenger'], origin,
                                    destination(pid), pickup_position, target_position)
                            delivery_path, delivery = route_cache[key]
                            remaining = min((forecast.get(n, math.inf) - now for n in pickup_path + delivery_path), default=math.inf) if forecast is not None else None
                            check = candidate_checks(now, pickup, delivery, p['deadline_sec'], end,
                                board_time, alight_duration(1),
                                parameters['operation']['margin_sec'], remaining)
                            c = {'cycle': cycle, 'stage': cycle_info['stages'], 'time_sec': now, 'vehicle_id': vid,
                                'person_id': pid, 'pickup_sec': pickup, 'delivery_sec': delivery,
                                'waiting_sec': now - p['ready_sec'], 'vulnerability': int(p['person_type'] == 'type4'),
                                'forecast_remaining_sec': remaining, 'required_sec': check['required_sec'],
                                'gate_applicable': check['forecast_gate_applicable'], 'gate_pass': check['forecast_gate_pass'],
                                'pickup_route': check['pickup_route'], 'delivery_route': check['delivery_route'],
                                'pickup_before_deadline': check['pickup_before_deadline'], 'completion_within_horizon': check['completion_within_horizon'],
                                'urgency': 1 / max(remaining, 1) if remaining is not None and math.isfinite(remaining) else 0,
                                'score': '', 'decision': 'not_selected', 'reason': check['reason'], '_pickup_path': pickup_path}
                            c.update(source_edge=current, source_pos_m=start_position, source_speed_mps=source_speed,
                                     source_decel_mps2=source_decel,
                                     minimum_advance_m=minimum_advance, pickup_pos_m=pickup_position,
                                     terminal_pos_m=target_position, pickup_path=json.dumps(pickup_path),
                                     delivery_path=json.dumps(delivery_path))
                            candidates.append(c)
                    chosen = rank_candidates(candidates, forecast is not None, parameters['dispatch_weights'])
                    if chosen and setting['type4_first']:
                        chosen = priority_order([c for c in candidates if c['reason'] == 'eligible'], True)[0]
                    if chosen:
                        chosen['decision'] = 'selected'
                    for c in candidates:
                        record = {key: value for key, value in c.items() if not key.startswith('_')}
                        for field in ('pickup_sec', 'delivery_sec', 'forecast_remaining_sec', 'required_sec'):
                            value = record[field]
                            kind = 'not_applicable' if value is None else 'finite' if math.isfinite(value) else 'infinite'
                            record[field.replace('_sec', '_kind')] = kind
                            if kind != 'finite':
                                record[field] = ''
                        candidates_writer.writerow(record)
                        counts['candidate_rows'] += 1
                        cycle_info['candidate_rows'] += 1
                    if chosen is None:
                        break
                    vid, pid = chosen['vehicle_id'], chosen['person_id']
                    bus_route(vid, chosen['_pickup_path'], now, chosen['pickup_pos_m'])
                    vehicles[vid].update(status='pickup', active_person=pid, pool_pickups=[])
                    requests[pid]['vehicle_id'] = vid
                    request_event(pid, 'accepted', now, vehicle_id=vid, cycle=cycle, stage=cycle_info['stages'])
                    requests[pid]['accepted_sec'] = people[pid]['accepted_sec'] = now
                    person_state(pid, 'assigned_origin', now)
                    waiting.remove(pid)
                    free.remove(vid)
                    cycle_info['accepted'] += 1
                    event(now, 'request_accepted', person_id=pid, vehicle_id=vid, cycle=cycle, stage=cycle_info['stages'])
                cycles.writerow(cycle_info)
            if now % manifest['snapshot_sec'] == 0:
                grouped = defaultdict(list)
                traffic, parked, reentry, unplaced = defaultdict(list), Counter(), Counter(), Counter()
                native_edge_vehicles = {}
                for vid in t.vehicle.getIDList():
                    if vid in vehicles and vehicles[vid]['status'] not in ('stranded', 'arrived'):
                        v = vehicles[vid]
                        edge, xy = t.vehicle.getRoadID(vid), t.vehicle.getPosition(vid)
                        valid = all(math.isfinite(value) and value != tc.INVALID_DOUBLE_VALUE for value in xy)
                        state = traffic_observation_state(t.vehicle.getStopState(vid), valid, v['reentry_expected'])
                        if state == 'missing':
                            raise RuntimeError('Unexplained snapshot vehicle position missing: ' + vid)
                        speed = t.vehicle.getSpeed(vid)
                        native_contains = ''
                        if edge in original_nodes['passenger']:
                            if edge not in native_edge_vehicles:
                                native_edge_vehicles[edge] = set(t.edge.getLastStepVehicleIDs(edge))
                            native_contains = vid in native_edge_vehicles[edge]
                        snapshot_actors.writerow({'time_sec': now, 'phase': 'after_control_before_step',
                            'actor_id': vid, 'kind': v['kind'], 'road_id': edge, 'speed_mps': speed,
                            'observation_kind': state, 'stop_state': t.vehicle.getStopState(vid),
                            'reentry_source_edge': v.get('reentry_source_edge', ''),
                            'native_edge_contains_vehicle': native_contains})
                        counts['snapshot_actor_rows'] += 1
                        if edge in original_nodes['passenger']:
                            key = edge, v['kind']
                            grouped[key].append(speed)
                            if state == 'onroad':
                                traffic[key].append(speed)
                            elif state == 'parked':
                                parked[key] += 1
                            else:
                                reentry[key] += 1
                        elif state == 'reentry_pending':
                            unplaced[v['reentry_source_edge'], v['kind']] += 1
                for pid in t.person.getIDList():
                    edge = t.person.getRoadID(pid)
                    if pid in walking_routes:
                        speed = t.person.getSpeed(pid)
                        position = t.person.getPosition(pid)
                        valid = all(math.isfinite(value) and value != tc.INVALID_DOUBLE_VALUE for value in position)
                        snapshot_actors.writerow({'time_sec': now, 'phase': 'after_control_before_step',
                            'actor_id': pid, 'kind': 'walk', 'road_id': edge, 'speed_mps': speed,
                            'observation_kind': 'onroad' if valid else 'missing'})
                        counts['snapshot_actor_rows'] += 1
                        if not valid or not math.isfinite(speed) or speed < 0:
                            raise RuntimeError('Unexplained snapshot pedestrian observation missing: ' + pid)
                        if edge in original_nodes['pedestrian']:
                            grouped[edge, 'walk'].append(speed)
                            traffic[edge, 'walk'].append(speed)
                modes = [('car', 'passenger'), ('drt', 'passenger'), ('walk', 'pedestrian')]
                if modern:
                    modes.insert(2, ('background', 'passenger'))
                for mode, physical in modes:
                    for edge in sorted(original_nodes[physical]):
                        speeds = grouped.get((edge, mode), [])
                        moving = traffic.get((edge, mode), [])
                        valid_speeds = all(math.isfinite(s) and s >= 0 for s in speeds)
                        roads.writerow({'time_sec': now, 'edge_id': edge, 'mode': mode, 'count': len(speeds),
                            'mean_speed_mps': sum(speeds) / len(speeds) if speeds and valid_speeds else '',
                            'halting_count': sum(0 <= s < parameters['simulation']['stop_speed_mps'] for s in speeds),
                            'traffic_count': len(moving),
                            'traffic_mean_speed_mps': sum(moving) / len(moving) if moving else '',
                            'traffic_halting_count': sum(s < parameters['simulation']['stop_speed_mps'] for s in moving),
                            'parked_count': parked[edge, mode], 'reentry_pending_count': reentry[edge, mode],
                            'unplaced_reentry_count': unplaced[edge, mode], 'closed': edge in closed[physical],
                            'observation_status': 'observed' if valid_speeds else 'partial_reentry_speed'})
                counts['snapshots'] += 1
                atomic_json(run_dir / 'progress.json', {'at_jst': stamp(), 'run_id': run_id, 'time_sec': now,
                    'end_sec': end, 'wall_sec': time.monotonic() - wall_start, 'counts': counts.copy(),
                    'people_states': dict(Counter(p['status'] for p in people.values())),
                    'request_states': dict(Counter(q['status'] for q in requests.values()))})
                events.flush()
                for edge, attrs in graphs['passenger'].nodes(data=True):
                    speeds = traffic.get((edge, 'car'), []) + traffic.get((edge, 'drt'), [])
                    if modern:
                        speeds += traffic.get((edge, 'background'), [])
                    attrs['travel_sec'] = attrs['length'] / max(sum(speeds) / len(speeds), .1) if speeds else attrs['free_sec']
                for a, b, data in graphs['passenger'].edges(data=True):
                    data['travel_sec'] = graphs['passenger'].nodes[b]['travel_sec']
            if now >= end:
                break
            for pid in list(walking_routes):
                p = people[pid]
                spent = max(p['walk_model_passed_m'], p['walk_speed_integral_m'])
                step_bound = parameters['population']['walk_mps'][p['person_type']] * manifest['step_sec']
                if spent + step_bound > parameters['population']['walk_limit_m']:
                    p['walk_budget_lead_m'] = max(0, parameters['population']['walk_limit_m'] - spent)
                    event(now, 'walk_budget_pre_step_stop', person_id=pid, spent_m=spent,
                          remaining_budget_m=p['walk_budget_lead_m'], max_next_step_m=step_bound)
                    remove_actor(pid, 'pedestrian', 'walk_limit', now)
            for p in people.values():
                if p['status'] in ('waiting_origin', 'assigned_origin', 'boarding'):
                    origin = origins[p['origin_id']]['edge_id']
                    p['origin_ped_closed_wait_sec'] += manifest['step_sec'] * (origin in closed['pedestrian'])
                    p['origin_vehicle_closed_wait_sec'] += manifest['step_sec'] * (origin in closed['passenger'])
            t.simulationStep()
            upper = float(t.simulation.getTime())
            counts['steps'] += 1
            teleported = t.simulation.getStartingTeleportIDList()
            colliding = t.simulation.getCollidingVehiclesIDList()
            counts['teleports'] += len(teleported)
            counts['collisions'] += len(colliding)
            for kind, actor_ids in [('teleport_started', teleported), ('collision_observed', colliding)]:
                for actor_id in actor_ids:
                    event(upper, kind, actor_id=actor_id)
            latest_v, latest_p = t.vehicle.getAllSubscriptionResults(), t.person.getAllSubscriptionResults()
            pending_insertion = set(t.simulation.getPendingVehicles())
            onroad_ids = set(t.vehicle.getIDList())
            counts['missing_vehicle_subscriptions'] += len(set(t.vehicle.getIDList()) - set(latest_v))
            counts['missing_person_subscriptions'] += len(set(t.person.getIDList()) - set(latest_p))
            for mode, observed in [('passenger', latest_v), ('pedestrian', latest_p)]:
                for actor, data in observed.items():
                    edge = data.get(tc.VAR_ROAD_ID, '')
                    xy = data.get(tc.VAR_POSITION, (tc.INVALID_DOUBLE_VALUE, tc.INVALID_DOUBLE_VALUE))
                    valid = all(math.isfinite(value) and value != tc.INVALID_DOUBLE_VALUE for value in xy)
                    speed = float(data.get(tc.VAR_SPEED, tc.INVALID_DOUBLE_VALUE))
                    if mode == 'passenger' and actor in vehicles:
                        v = vehicles[actor]
                        initial_pending = (actor in pending_insertion and actor not in onroad_ids
                                           and v['status'] in ('pending', 'pending_idle') and v['route_version'] == 0)
                        observed_state = traffic_observation_state(int(data[tc.VAR_STOPSTATE]), valid,
                                                                   v['reentry_expected'], initial_pending)
                        native_stop = native_parking_stop(t, actor) if observed_state == 'parked' else None
                        actors.writerow({'time_sec': upper, 'phase': 'after_step_before_control',
                            'actor_id': actor, 'kind': v['kind'], 'road_id': edge,
                            'lane_id': data[tc.VAR_LANE_ID],
                            'lane_position_m': data[tc.VAR_LANEPOSITION], 'x': xy[0], 'y': xy[1], 'speed_mps': speed,
                            'decel_mps2': data[tc.VAR_DECEL],
                            'emergency_decel_mps2': observed_emergency_deceleration(data, tc),
                            'distance_m': data[tc.VAR_DISTANCE], 'stop_state': data[tc.VAR_STOPSTATE],
                            'route_index': data[tc.VAR_ROUTE_INDEX], 'route_version': v['route_version'],
                            'status': v['status'], 'active_person': v['active_person'], 'members': json.dumps(v['members']),
                            'observation_kind': observed_state, 'reentry_source_edge': v.get('reentry_source_edge', ''),
                            'native_stop_lane_id': native_stop['lane_id'] if native_stop else '',
                            'native_stop_start_pos_m': native_stop['start_pos_m'] if native_stop else '',
                            'native_stop_end_pos_m': native_stop['end_pos_m'] if native_stop else '',
                            'native_stop_flags': native_stop['flags'] if native_stop else ''})
                        if observed_state == 'missing' or (observed_state == 'onroad' and (not math.isfinite(speed) or speed < 0)):
                            raise RuntimeError('Unexplained vehicle observation missing: ' + actor)
                        if observed_state == 'departure_pending':
                            counts['departure_pending_frames'] += 1
                            continue
                        distance = float(data.get(tc.VAR_DISTANCE, 0))
                        increment = max(0, distance - v['distance_m'])
                        if not v['members']:
                            v['empty_distance_m'] += increment
                        v['distance_m'] = max(v['distance_m'], distance)
                        if v['status'] == 'pending':
                            v['status'] = 'travelling'
                        if observed_state == 'reentry_pending':
                            counts['reentry_pending_frames'] += 1
                            event(upper, 'vehicle_reentry_pending', vehicle_id=actor, source_edge=v['reentry_source_edge'], observed_distance_m=distance)
                        elif valid and edge and v['reentry_expected']:
                            event(upper, 'vehicle_reentry_observed', vehicle_id=actor, edge_id=edge, observed_distance_m=distance)
                            v['reentry_expected'] = False
                    elif mode == 'pedestrian' and actor in walking_routes:
                        p = people[actor]
                        actors.writerow({'time_sec': upper, 'phase': 'after_step_before_control',
                            'actor_id': actor, 'kind': 'walk', 'road_id': edge,
                            'lane_position_m': data[tc.VAR_LANEPOSITION], 'x': xy[0], 'y': xy[1], 'speed_mps': speed,
                            'status': p['status'], 'members': json.dumps([actor]),
                            'observation_kind': 'onroad' if valid else 'missing'})
                        if not valid or not math.isfinite(speed) or speed < 0:
                            raise RuntimeError('Unexplained pedestrian observation missing: ' + actor)
                        maximum = parameters['population']['walk_mps'][p['person_type']]
                        if speed > maximum + 1e-6:
                            raise RuntimeError('Pedestrian speed exceeds registered maximum: ' + actor)
                        p['walk_speed_integral_m'] += speed * manifest['step_sec']
                    if not edge:
                        continue
                    path = vehicles[actor]['route'] if mode == 'passenger' else walking_routes.get(actor, [])
                    if mode == 'passenger':
                        if observed_state == 'reentry_pending':
                            continue
                        edge = passenger_transition_source(path, edge, data[tc.VAR_LANE_ID],
                                                           int(data[tc.VAR_ROUTE_INDEX]), transition_links)
                    elif edge.startswith(':'):
                        continue
                    observe_transition(actor, mode, edge, upper, path)
        for pid, p in people.items():
            if p['status'] not in final_states:
                event(end, 'horizon_finalize', person_id=pid, previous_status=p['status'])
                person_state(pid, 'time_limit', end)
        for pid, q in requests.items():
            if q['status'] in ('pending', 'accepted', 'boarding', 'onboard', 'alighting'):
                request_event(pid, 'horizon', end)
            q['person_final_status'] = people[pid]['status']
            q['person_final_mode'] = people[pid]['mode']
            for field in ('fallback_sec', 'depart_sec', 'arrival_sec', 'admitted_sec'):
                q[field] = people[pid][field]
        for stream in handles:
            stream.close()
        handles = []
        t.close()
        connection = None
        distances = {trip.attrib['id']: float(trip.attrib['routeLength'])
                     for trip in ET.parse(run_dir / 'tripinfo.xml').getroot().findall('tripinfo')}
        write_csv(run_dir / 'person_results.csv', list(people.values()))
        request_fields = ['request_id', 'person_id', 'status', 'vehicle_id', 'terminal_id', 'deadline_sec',
                          *time_fields, 'cancel_reason', 'person_final_status', 'person_final_mode']
        write_csv(run_dir / 'request_results.csv', [requests[pid] for pid in sorted(requests)], request_fields)
        vehicle_fields = ['vehicle_id', 'kind', 'status', 'distance_m', 'observed_distance_m',
                          'observed_empty_distance_m', 'maximum_onboard', 'passenger_capacity']
        if modern:
            vehicle_fields.append('vehicle_class')
        write_csv(run_dir / 'vehicle_results.csv', [{'vehicle_id': vid, 'kind': v['kind'], 'status': v['status'],
            'distance_m': distances.get(vid, ''), 'observed_distance_m': v['distance_m'],
            'observed_empty_distance_m': v['empty_distance_m'], 'maximum_onboard': v.get('maximum_onboard', 0),
            'passenger_capacity': (v['capacity'] if modern else parameters['operation']['passenger_capacity'])
                                  if v['kind'] == 'drt' else '',
            **({'vehicle_class': v.get('vehicle_class', '')} if modern else {})}
            for vid, v in sorted(vehicles.items())], vehicle_fields)
        write_csv(run_dir / 'facility_results.csv', [dict(
            terminal_id=key, capacity=r['capacity'],
            admitted=occupancy[key] - (initial_occupancy[key] if modern else 0),
            **({'initial_occupancy': initial_occupancy[key], 'reserved_at_horizon': book.reserved[key]}
               if modern else {})) for key, r in terminals.items() if r['kind'] == 'facility'])
        counts['closures_applied'] = sum(len(names) for at in applied for names in closure_events[at].values())
        summary = {
            'people': len(people), 'states': dict(Counter(p['status'] for p in people.values())),
            'request_states': dict(Counter(q['status'] for q in requests.values())),
            'type_counts': dict(Counter(p['person_type'] for p in people.values())), 'counts': counts,
            'sumo_errors': summarize_sumo_error_log(run_dir / 'sumo_errors.log')}
        if modern:
            # Primary metric over the fixed denominator: every Type4 person of this population level.
            summary['type4_outcomes'] = dict(Counter(primary_outcome(p['status'])
                                                     for p in people.values() if p['person_type'] == 'type4'))
            summary['type4_denominator'] = sum(1 for p in people.values() if p['person_type'] == 'type4')
            # Item 5 (2026-12-12): boundary exits are a separate success class (safety unconfirmed);
            # the count without them is reported alongside.
            outcomes = summary['type4_outcomes']
            summary['type4_success_reporting'] = dict(
                boundary_exit_rule=v2['outside_safety']['boundary_exit_counts_as_success'],
                admitted_or_boundary_exit=outcomes.get('admitted', 0) + outcomes.get('boundary_exit', 0),
                admitted_only=outcomes.get('admitted', 0))
            summary['background'] = dict(background_counts, final_states=dict(Counter(
                v['status'] for v in vehicles.values() if v['kind'] == 'background')))
        manifest.update(status='COMPLETED', finished_at_jst=stamp(), summary=summary,
            output_sha256={p.name: sha(p) for p in run_dir.iterdir() if p.is_file() and p.name != 'manifest.json'})
        atomic_json(run_dir / 'manifest.json', manifest)
        return manifest
    except BaseException as error:
        if connection is not None:
            debug = {'time_sec': locals().get('now'), 'vehicles': {}}
            try:
                for debug_id in connection.vehicle.getIDList():
                    if debug_id in locals().get('vehicles', {}):
                        debug['vehicles'][debug_id] = {
                            'controlled': vehicles[debug_id], 'road': connection.vehicle.getRoadID(debug_id),
                            'route_index': connection.vehicle.getRouteIndex(debug_id),
                            'route': connection.vehicle.getRoute(debug_id),
                            'subscription': locals().get('latest_v', {}).get(debug_id, {})}
            except Exception as diagnostic_error:
                debug['diagnostic_error'] = str(diagnostic_error)
            atomic_json(run_dir / 'runtime_debug.json', debug)
            try:
                connection.close()
            except Exception as close_error:
                manifest['connection_close_error'] = str(close_error)
        for stream in handles:
            stream.close()
        (run_dir / 'exception.txt').write_text(traceback.format_exc(), encoding='utf-8')
        manifest.update(status='FAILED', finished_at_jst=stamp(), error_type=type(error).__name__, error=str(error))
        atomic_json(run_dir / 'manifest.json', manifest)
        raise
