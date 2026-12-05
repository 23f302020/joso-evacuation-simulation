"""Fixture geometry and input preparation adapted from the frozen choice factory."""
from copy import deepcopy
import json
import math
from pathlib import Path
import subprocess
import xml.etree.ElementTree as ET

import networkx as nx

from scripts import jdrt_choice_fixtures as reference
from scripts.jdrt_choice_fixtures import (
    CASES, CROSSING_CASE, PARKED_REFERENCE_CASE, car_lane_connections, crossing_fixture_people,
    native_lane_reference, native_parked_reference, native_pickup_reference,
    native_transition_reference, native_walk_reference, validate_car_lane_topology,
)
from scripts.jdrt_choice_toolchain import choice_runtime_fingerprint, load_choice_traci, resolve_choice_toolchain
from scripts.jdrt_corrected_runtime import ROOT, check, output_directory, require_execution_authorization
from scripts.jdrt_realtime_choice import (
    atomic_json, pedestrian_endpoint_topology, positioned_walk_route, sha, stamp, write_csv,
)


def write_geometry(case, directory):
    check(case in CASES, 'Unknown corrected fixture case')
    directory.mkdir(parents=True, exist_ok=False)
    base = PARKED_REFERENCE_CASE if case == 'drt_parked_current_closure' else case
    nodes, edges = ET.Element('nodes'), ET.Element('edges')
    coordinates = [('G', -100, 0), ('A', 0, 0), ('B', 100, 0), ('C', 200, 0),
                   ('D', 100, 100), ('E', 200, 100), ('F', 300, 0),
                   ('L0', 0, -100), ('L1', 5000, -100)]
    if case == 'car_backward_cycle':
        coordinates.append(('R', 50, -150))
    if case.startswith('car_lane_'):
        coordinates = [(name, 35 if name in ('B', 'D') else x, y) for name, x, y in coordinates]
        coordinates.append(('S', 100, -100))
    if case.startswith('walk_short_'):
        coordinates = [(name, 30 if name in ('B', 'D') else x, 30 if name == 'D' else y)
                       for name, x, y in coordinates]
        coordinates.append(('W', -100, 150))
    if case.startswith('car_transition_'):
        coordinates = [(name, 130 if name in ('C', 'F') else x,
                        100 if name == 'F' else y) for name, x, y in coordinates]
    if case == CROSSING_CASE:
        coordinates = [('J', 0, 0), ('E', 100, 0), ('W', -100, 0), ('N', 0, 100), ('S', 0, -100)]
    for name, x, y in coordinates:
        attrs = {'id': name, 'x': str(x), 'y': str(y), 'type': 'priority'}
        if base.startswith('pickup_internal') and name == 'B':
            attrs['radius'] = '15'  # Artificial long turn exposes integer-controller internal frames.
        if case.startswith('car_transition_') and name == 'C':
            attrs['radius'] = '15'
        ET.SubElement(nodes, 'node', **attrs)
    links = [('g0', 'G', 'A'), ('e0', 'A', 'B'), ('e1', 'B', 'C'), ('e2', 'C', 'F'),
             ('d0', 'B', 'D'), ('d1', 'D', 'E'), ('d2', 'E', 'C'), ('long', 'L0', 'L1')]
    if case == 'car_backward_cycle':
        links.extend([('loop0', 'C', 'R'), ('loop1', 'R', 'A')])
    if case.startswith('car_lane_'):
        links.extend([('s0', 'B', 'S'), ('s1', 'S', 'C')])
    if case.startswith('walk_short_'):
        links.extend([('w0', 'A', 'W'), ('w1', 'W', 'E')])
    if case == CROSSING_CASE:
        links = [(side.lower() + suffix, a, b)
                 for side in ('N', 'S', 'E', 'W')
                 for suffix, a, b in (('_in', side, 'J'), ('_out', 'J', side))]
    for name, a, b in links:
        attrs = {'id': name, 'from': a, 'to': b, 'speed': '5', 'numLanes': '1',
                 'allow': 'passenger', 'sidewalkWidth': '2'}
        if case.startswith('car_lane_'):
            attrs['speed'] = '15'
            if name in ('g0', 'e0'):
                attrs['numLanes'] = '2'
            if name == 's0':
                # Keep the native-lane detour longer than the adjacent-lane turn.
                attrs['shape'] = '35,0 140,0 140,-300 100,-300 100,-100'
        if case.startswith('car_transition_'):
            attrs['speed'] = '15'
            if name == 'e1' or (name == 'e2' and case == 'car_transition_arrival'):
                attrs['length'] = '0.1'  # Artificial short native lane, not a research input.
        if name == 'd1' and case == 'walk_reroute_limit':
            attrs['shape'] = '100,100 100,2100 200,2100 200,100'
        if case == CROSSING_CASE:
            attrs['priority'] = '5' if name[0] in 'ew' else '1'
        ET.SubElement(edges, 'edge', **attrs)
    for name, tree in [('nodes.xml', nodes), ('edges.xml', edges)]:
        ET.ElementTree(tree).write(directory / name, encoding='utf-8', xml_declaration=True)
    connection_arguments = []
    if case.startswith('car_lane_'):
        connections = ET.Element('connections')
        for a, b, source, target in car_lane_connections():
            ET.SubElement(connections, 'connection', attrib={'from': a, 'to': b,
                          'fromLane': str(source), 'toLane': str(target)})
        ET.ElementTree(connections).write(directory / 'connections.xml', encoding='utf-8', xml_declaration=True)
        connection_arguments = ['--connection-files', 'connections.xml']
    if case == CROSSING_CASE:
        connections = ET.Element('connections')
        # Place the minor turn's waiting point beyond the crossing entrance,
        # with the rear of the fixture car still over the crossing.
        for target in ('w_out', 's_out', 'e_out'):
            turn = {'from': 'n_in', 'to': target, 'fromLane': '1', 'toLane': '1'}
            if target == 'e_out':
                turn['contPos'] = '8.0'
            ET.SubElement(connections, 'connection', attrib=turn)
        ET.SubElement(connections, 'crossing', node='J', edges='n_in n_out', priority='false')
        ET.ElementTree(connections).write(directory / 'connections.xml', encoding='utf-8', xml_declaration=True)
        connection_arguments = ['--connection-files', 'connections.xml']
    return connection_arguments


def prepare(case, run_id, binding):
    require_execution_authorization(binding)
    params = binding.parameters
    directory = output_directory(binding, run_id, 'fixture').parent / 'fixture_inputs'
    base = PARKED_REFERENCE_CASE if case == 'drt_parked_current_closure' else case
    toolchain = resolve_choice_toolchain(require_manifest=True)
    load_choice_traci(toolchain)
    runtime_fingerprint = choice_runtime_fingerprint(toolchain)
    import sumolib
    connection_arguments = write_geometry(case, directory)
    result = subprocess.run([str(toolchain['netconvert']), '--node-files', 'nodes.xml',
        '--edge-files', 'edges.xml', '--output-file', 'bounded.net.xml', '--no-turnarounds', 'true',
        '--walkingareas', 'true', '--crossings.guess', 'false' if case == CROSSING_CASE else 'true']
        + connection_arguments,
        cwd=directory, capture_output=True, text=True)
    (directory / 'netconvert.log').write_text(result.stdout + result.stderr, encoding='utf-8')
    result.check_returncode()
    (directory / 'toolchain_runtime.json').write_text(json.dumps(runtime_fingerprint, indent=2) + '\n', encoding='utf-8')
    net = sumolib.net.readNet(str(directory / 'bounded.net.xml'), withInternal=True)
    if case.startswith('car_lane_'):
        validate_car_lane_topology(net)
    data = {}
    for mode in ('passenger', 'pedestrian'):
        graph = nx.DiGraph() if mode == 'passenger' else nx.Graph()
        for edge in net.getEdges(withInternal=False):
            lane = next((lane for lane in edge.getLanes() if lane.allows(mode)), None)
            if lane is not None:
                speed = lane.getSpeed() if mode == 'passenger' else 1.
                graph.add_node(edge.getID(), length=lane.getLength(), free_sec=lane.getLength() / speed)
        for edge in net.getEdges(withInternal=False):
            if edge.getID() in graph:
                for other in edge.getAllowedOutgoing(mode):
                    if other.getID() in graph:
                        graph.add_edge(edge.getID(), other.getID(), length=graph.nodes[other.getID()]['length'],
                                       travel_sec=graph.nodes[other.getID()]['free_sec'])
        data[mode] = {'directed': graph.is_directed(), 'nodes': dict(graph.nodes(data=True)),
                      'edges': list(graph.edges(data=True))}
    drt = case in ('pickup_closure', 'boarding_closure', 'alighting_closure',
                   'forecast_r1', 'forecast_p0', 'forecast_p900', 'forecast_reroute', 'horizon_alighting',
                   'delivery_past_closure') or base.startswith('pickup_')
    scenario = 'R2P0' if case in ('forecast_p0', 'forecast_reroute') else 'R2P900' if case == 'forecast_p900' else 'R1' if drt else 'R0'
    parameters = deepcopy(params)
    parameters['protocol'] = 'realtime_choice_fixture_v1'
    if case.startswith('walk_short_'):
        # Deliberate, fixture-only native getter/stage mismatch. No research input uses this key.
        parameters['technical_walk_speed_factors'] = {typ: .8 for typ in parameters['population']['walk_mps']}
    parameters['population']['ready_interval_sec'] = [0, 0]
    parameters['operation']['fleet_count'] = int(drt)
    parameters['simulation']['duration_sec'] = 5000 if case == 'walk_budget' else 2000 if drt else 1500
    parameters['cells'] = [{'cell_id': 'fixture_' + case, 'destination_policy': 'fixed_reference',
                             'demand_level': 'u50', 'scenario': scenario, 'seed': params['seeds'][0]}]
    timing = None
    if case == 'car_transition_closure':
        prefix = run_id.rsplit('_c', 1)[0]
        reference_id = prefix + '_c' + str(CASES.index('car_transition_calibration') + 1).zfill(2)
        timing = native_transition_reference(ROOT / params['workspace'] / 'technical' / reference_id / 'execution',
                                             params['simulation']['step_sec'])
    if case == 'walk_short_repeated':
        prefix = run_id.rsplit('_c', 1)[0]
        reference_id = prefix + '_c' + str(CASES.index('walk_short_calibration') + 1).zfill(2)
        timing = native_walk_reference(ROOT / params['workspace'] / 'technical' / reference_id / 'execution',
                                       params['simulation']['step_sec'])
    if case in ('car_lane_alternative', 'car_lane_cut'):
        prefix = run_id.rsplit('_c', 1)[0]
        reference_id = prefix + '_c' + str(CASES.index('car_lane_calibration') + 1).zfill(2)
        timing = native_lane_reference(ROOT / params['workspace'] / 'technical' / reference_id / 'execution',
                                       params['simulation']['step_sec'])
    if base in ('pickup_deadline_equal', 'pickup_before_deadline', 'pickup_internal_timeout', 'pickup_internal_timeout_closed_next'):
        reference_case = 'pickup_internal_calibration' if base.startswith('pickup_internal') else 'forecast_r1'
        prefix = run_id.rsplit('_c', 1)[0]
        reference_id = prefix + '_c' + str(CASES.index(reference_case) + 1).zfill(2)
        reference_run = ROOT / params['workspace'] / 'technical' / reference_id / 'execution'
        timing = native_pickup_reference(reference_run, params['simulation']['controller_sec'], params['simulation']['step_sec'])
        if base.startswith('pickup_internal'):
            if not timing['internal_windows']:
                raise ValueError('Calibration has no native internal window with a later external step')
            timing['selected_internal_window'] = timing['internal_windows'][0]
            deadline = timing['selected_internal_window']['deadline_sec']
            # Deliberate technical underprediction permits acceptance before an
            # actual delay. Never used in registered research inputs or config.
            timing['technical_free_time_scale'] = .5
            for attrs in data['passenger']['nodes'].values():
                attrs['free_sec'] *= timing['technical_free_time_scale']
            for a, b, attrs in data['passenger']['edges']:
                attrs['travel_sec'] = data['passenger']['nodes'][b]['free_sec']
        else:
            deadline = timing['native_boarding_started_sec']
            if case == 'pickup_before_deadline':
                deadline += parameters['simulation']['controller_sec']
        if deadline % parameters['simulation']['controller_sec']:
            raise ValueError('Derived deadline is not on the controller grid')
        parameters['request_policy']['max_unboarded_wait_sec'] = int(deadline)
        timing['derived_deadline_sec'] = deadline
    if case == 'drt_parked_current_closure':
        prefix = run_id.rsplit('_c', 1)[0]
        parked_id = prefix + '_c' + str(CASES.index(PARKED_REFERENCE_CASE) + 1).zfill(2)
        timing['parked_reference'] = native_parked_reference(
            ROOT / params['workspace'] / 'technical' / parked_id / 'execution', params['simulation']['step_sec'])
        timing['source_sha256'] = {**timing['source_sha256'], **timing['parked_reference']['source_sha256']}
    atomic_json(directory / 'graphs.json', data)
    changes = {}
    if case in ('walk_reroute', 'walk_reroute_limit'):
        changes['e1', 'pedestrian'] = 40
    if case.startswith('walk_short_'):
        changes['e1', 'pedestrian'] = 1
        if case == 'walk_short_repeated':
            changes['d1', 'pedestrian'] = timing['closure_sec']
    if case == 'pickup_closure':
        changes['e0', 'passenger'] = 65
    if case == 'boarding_closure':
        changes['e0', 'passenger'] = 120
    if case == 'delivery_past_closure':
        # The depot access is behind the parked pickup; close it during boarding.
        changes['g0', 'passenger'] = 120
    if case == 'alighting_closure':
        changes['e2', 'passenger'] = 450
    if case == 'car_reroute':
        changes['e1', 'passenger'] = 10
    if case == 'car_transition_closure':
        changes['e1', 'passenger'] = timing['closure_sec']
    if case in ('car_lane_alternative', 'car_lane_cut'):
        changes['e1', 'passenger'] = timing['closure_sec']
    if case == 'car_lane_cut':
        changes['s0', 'passenger'] = 0
    if case.startswith('forecast_'):
        # P0's closure after the unboarded deadline forces the pure Gate/timeout case.
        # The separate 700s case allows a newly shortest detour before the deadline.
        changes['e1', 'passenger'] = 950 if case == 'forecast_p0' else 700
    if case == 'pickup_internal_timeout_closed_next':
        window = timing['selected_internal_window']
        changes[window['next_external_edge'], 'passenger'] = math.floor(window['next_external_native_sec'])
    if case == 'drt_parked_current_closure':
        parked = timing['parked_reference']
        changes[parked['parked_edge'], 'passenger'] = parked['closure_sec']
    hazard = [{'edge_id': edge, 'mode': mode, 'closure_sec': changes.get((edge, mode), '')}
              for mode, graph in data.items() for edge in sorted(graph['nodes'])]
    write_csv(directory / 'hazard.csv', hazard)
    origin_edge = ('g0' if case.startswith('car_lane_') else 'd0' if base.startswith('pickup_internal')
                   else 'long' if case == 'walk_budget' else 'e0')
    backward = case == 'walk_reverse' or case.startswith('car_backward_')
    terminal_edge = 'long' if case == 'walk_budget' else 'e0' if backward else 'e2'
    start_pos = 80 if backward else 20
    end_pos = 3020 if case == 'walk_budget' else 20 if backward else 50
    if case == 'car_transition_arrival':
        end_pos = data['passenger']['nodes']['e2']['length'] / 2
    if case.startswith('walk_short_'):
        start_pos = data['pedestrian']['nodes']['e0']['length'] / 2
        if not all(end_pos > data['pedestrian']['nodes'][edge]['length'] for edge in ('e0', 'd0')):
            raise ValueError('Short-walk fixture requires terminal position longer than its source lane')
    if case == 'horizon_alighting':
        lengths = data['passenger']['nodes']
        estimate = (params['simulation']['dispatch_sec'] + 1 / 5 + start_pos / 5
                    + params['operation']['boarding_sec']
                    + (lengths['e0']['length'] - start_pos + lengths['e1']['length'] + end_pos) / 5
                    + params['operation']['alighting_sec'])
        parameters['simulation']['duration_sec'] = math.ceil(estimate)
    terms = [{'terminal_id': 'facility', 'kind': 'facility', 'edge_id': terminal_edge,
              'capacity': 1 if case == 'shared_capacity' else 10}]
    if case == 'shared_capacity':
        terms.append({'terminal_id': 'exit', 'kind': 'boundary_exit', 'edge_id': terminal_edge, 'capacity': ''})
    people, origins, positions = [], [], []
    for i in range(0 if case == CROSSING_CASE else
                   3 if case == 'shared_capacity' else 2 if case.startswith('walk_short_') else 1):
        origin, pid = 'origin_' + str(i), 'fixture_person_' + str(i)
        terminal = 'exit' if case == 'shared_capacity' and i == 2 else 'facility'
        people.append({'person_id': pid, 'source_person_id': pid, 'origin_id': origin,
                       'person_type': 'type4' if case.startswith('walk_short_') and i == 1 else 'type3',
                       'base_mode': 'car' if case.startswith('car_') else 'walk',
                       'vehicle_id': 'fixture_car' if case.startswith('car_') else '',
                       'ready_sec': 0, 'intent_u05': str(drt), 'intent_u50': str(drt)})
        path = (['d0', 'd1', 'd2', 'e2'] if base.startswith('pickup_internal') else
                ['g0', 'e0', 'e1', 'e2'] if case.startswith('car_lane_') else
                ['long'] if case == 'walk_budget' else ['e0'] if backward else ['e0', 'e1', 'e2'])
        origins.append({'origin_id': origin, 'edge_id': origin_edge, 'terminal_id': terminal,
                        'car_route': json.dumps(path), 'walk_route': json.dumps(path),
                        'walk_length_m': sum(data['pedestrian']['nodes'][n]['length'] for n in path)})
        person_start_pos = (data['pedestrian']['nodes']['e0']['length'] * (1 + 2 * i) / 4
                            if case.startswith('walk_short_') else start_pos)
        positions.append({'kind': 'origin', 'place_id': origin, 'car_pos_m': person_start_pos,
                          'pedestrian_pos_m': person_start_pos})
    positions.extend({'kind': 'terminal', 'place_id': term['terminal_id'], 'car_pos_m': end_pos,
                      'pedestrian_pos_m': end_pos} for term in terms)
    if case == CROSSING_CASE:
        people, origins, positions, terms = crossing_fixture_people(data)
        for start, end in [('n_in', 'e_out'), ('e_in', 'w_out')]:
            check(any(a == start and b == end for a, b, _ in data['passenger']['edges']),
                  f'Missing crossing fixture passenger turn: {start} to {end}')
        topology = pedestrian_endpoint_topology(net, data['pedestrian']['nodes'])
        walker = next(p for p in people if p['person_id'] == reference.CROSSING_WALKER)
        parameters['operation']['vehicle_length_m'] = 3.75
        walker['ready_sec'] = 4
        origin = next(p for p in positions if p['place_id'] == walker['origin_id'])
        target = next(p for p in positions if p['place_id'] == 'facility_w_out')
        route, _ = positioned_walk_route(topology, 'e_in', 'w_out',
                                         origin['pedestrian_pos_m'], target['pedestrian_pos_m'])
        check(route == ['e_in', 'w_out'], 'Missing crossing fixture pedestrian path through native walking areas')
    write_csv(directory / 'terminals.csv', terms)
    write_csv(directory / 'origins.csv', origins)
    write_csv(directory / 'destinations_fixed_reference.csv', origins)
    write_csv(directory / 'people.csv', people)
    write_csv(directory / f'common_realization_seed{params["seeds"][0]}.csv', people)
    write_csv(directory / 'place_positions.csv', positions)
    atomic_json(directory / 'fixture_parameters.json', parameters)
    manifest = {'protocol': parameters['protocol'], 'registration_id': parameters['registration_id'],
                'native_diagnostic_observation_contract': parameters['native_diagnostic_observation_contract'],
                'fixture_case': case, 'research_adoption_permitted': False,
                'depot_edge': 'e_in' if case == CROSSING_CASE else 'g0',
                'people': len(people), 'created_at_jst': stamp(),
                'base_parameter_sha256': sha(binding.parameter_path), 'synthetic_conditions': True,
                'source_sha256': {p.relative_to(ROOT).as_posix(): sha(p) for p in (Path(__file__), binding.parameter_path, Path(reference.__file__))},
                'artifacts': {p.name: sha(p) for p in directory.iterdir() if p.is_file()}}
    if timing is not None:
        manifest['native_timing_reference'] = timing
        manifest['source_sha256'].update(timing['source_sha256'])
    atomic_json(directory / 'manifest.json', manifest)
    return directory


