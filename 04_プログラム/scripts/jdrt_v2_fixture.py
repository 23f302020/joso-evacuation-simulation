"""Synthetic native fixture for v2 pooling, fleet, capacity and background traffic."""
from dataclasses import replace
import subprocess
from xml.etree import ElementTree as ET

from scripts.jdrt_corrected_dynamic_inputs import write_json
from scripts.jdrt_realtime_choice_inputs import sha, write_csv
from scripts.jdrt_v2_inputs import WORKSPACE
from scripts.jdrt_v2_runtime import checked_directory


def prepare_fixture(binding, run_id, setting, toolchain):
    import sumolib

    base = checked_directory(WORKSPACE, 'technical', run_id)
    base.mkdir(parents=True)
    folder = base / 'fixture_inputs'
    folder.mkdir()
    node_xml, edge_xml = ET.Element('nodes'), ET.Element('edges')
    coordinates = {'w': (0, 0), 'a': (200, 0), 'b': (460, 0), 'c': (650, 0),
                   's': (460, 120), 'n': (650, 120), 'x': (850, 0)}
    roads = [('depot', 'w', 'a'), ('origin', 'a', 'b'), ('main', 'b', 'c'),
             ('shelter', 'b', 's'), ('bypass1', 'b', 'n'), ('bypass2', 'n', 'c'), ('exit', 'c', 'x')]
    for name, (x, y) in coordinates.items():
        ET.SubElement(node_xml, 'node', id=name, x=str(x), y=str(y))
    for name, start, end in roads:
        ET.SubElement(edge_xml, 'edge', {'id': name, 'from': start, 'to': end,
                                       'speed': '12', 'numLanes': '1', 'allow': 'passenger'})
    ET.ElementTree(node_xml).write(folder / 'nodes.xml', encoding='utf-8')
    ET.ElementTree(edge_xml).write(folder / 'edges.xml', encoding='utf-8')
    result = subprocess.run([str(toolchain['netconvert']), '--node-files', 'nodes.xml',
        '--edge-files', 'edges.xml', '--output-file', 'bounded.net.xml', '--no-turnarounds', 'true'],
        cwd=folder, capture_output=True)
    (folder / 'netconvert.log').write_bytes(result.stdout + result.stderr)
    result.check_returncode()
    net = sumolib.net.readNet(str(folder / 'bounded.net.xml'))
    nodes, edges = {}, []
    for edge in net.getEdges():
        length, speed = edge.getLength(), edge.getSpeed()
        nodes[edge.getID()] = dict(length=length, free_sec=length / speed)
        for other in edge.getAllowedOutgoing('passenger'):
            edges.append([edge.getID(), other.getID(), dict(length=other.getLength())])
    write_json(folder / 'graphs.json', dict(passenger=dict(directed=True, nodes=nodes, edges=edges),
                                            pedestrian=dict(directed=False, nodes={}, edges=[])))
    parameters = binding.parameters
    seed = parameters['seeds'][0]
    chosen = dict(parameters['v2']['settings'][setting])
    if setting in ('C4', 'C7'):
        # One vehicle ensures that multiple simultaneous requests can exercise pooling.
        chosen['fleet'] = 1
    fixture_cfg = dict(parameters['v2'], departure={
        'zones': {f'origin_{i}': 'fixture' for i in range(4)},
        'curves': {'fixture': {'points': [[0, 1], [480, 1]], 'eventual_fraction': 1}}},
        initial_occupancy={'facility': 2},
        administrative_closure_edges=[dict(edge_id='main', mode='passenger', closure_sec=95)],
        background_routes=[dict(entry_edge='depot', exit_edge='exit', class_id='small',
                                count=30, hour_start_sec=0)],
        background_vehicle_types={'small': dict(length=4, minGap=2)},
        outflow=dict(car_fraction=0, directions={'E': 1}, accepted_boundary_classification={'boundary': 'E'}),
        pool_dwell=dict(boarding_per_person_sec=4, alighting_per_person_sec=4),
        settings={setting: chosen})
    mode = 'u50' if chosen['fleet'] else None
    cell = dict(cell_id='fixture_' + setting, setting=setting, destination_policy='facility_first',
                demand_level=mode, scenario='R1' if mode else 'R0', seed=seed)
    people = [dict(person_id=f'person_{i}', person_type=['type4', 'type3', 'type4', 'type1'][i],
                   origin_id=f'origin_{i}', base_mode='walk' if i < 3 else 'car',
                   vehicle_id='' if i < 3 else 'fixture_car', ready_sec=0,
                   intent_u50=bool(chosen['fleet'] and i < 3)) for i in range(4) if i == 3 or mode]
    write_csv(folder / f'common_realization_seed{seed}.csv', people)
    write_csv(folder / 'origins.csv', [dict(origin_id=f'origin_{i}', edge_id='origin') for i in range(4)])
    write_csv(folder / 'destinations_facility_first.csv',
              [dict(origin_id=f'origin_{i}', terminal_id='facility') for i in range(4)])
    write_csv(folder / 'terminals.csv', [
        dict(terminal_id='facility', kind='facility', capacity=2, edge_id='shelter'),
        dict(terminal_id='boundary', kind='boundary_exit', capacity='', edge_id='exit')])
    write_csv(folder / 'place_positions.csv', [
        *[dict(kind='origin', place_id=f'origin_{i}', car_pos_m=30 + 45 * i,
               pedestrian_pos_m='') for i in range(4)],
        dict(kind='terminal', place_id='facility', car_pos_m=100, pedestrian_pos_m=''),
        dict(kind='terminal', place_id='boundary', car_pos_m=150, pedestrian_pos_m='')])
    write_csv(folder / 'hazard.csv', [dict(edge_id='main', mode='passenger', closure_sec='')])
    fixture_parameters = dict(parameters, v2=fixture_cfg, cells=[cell],
                              simulation=dict(parameters['simulation'], duration_sec=480, dispatch_sec=120),
                              operation=dict(parameters['operation'], boarding_sec=4, alighting_sec=4))
    parameter_path = folder / 'fixture_parameters.json'
    write_json(parameter_path, fixture_parameters)
    write_json(folder / 'manifest.json', dict(fixture_case='synthetic_' + setting, depot_edge='depot',
               research_adoption_permitted=False,
               artifacts={p.name: sha(p) for p in sorted(folder.iterdir())}))
    return replace(binding, parameters=fixture_parameters, parameter_path=parameter_path), folder, cell
