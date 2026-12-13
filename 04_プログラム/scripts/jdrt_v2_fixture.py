"""Synthetic native fixture for v2 pooling, fleet, capacity and background traffic."""
from dataclasses import replace
from pathlib import Path
import subprocess
from xml.etree import ElementTree as ET

from scripts.jdrt_choice_policy import hash_number
from scripts.jdrt_corrected_dynamic_inputs import write_json
from scripts.jdrt_realtime_choice_inputs import sha, write_csv
from scripts.jdrt_v2_background import sample
from scripts.jdrt_v2_evidence import FILES, write_table
from scripts.jdrt_v2_inputs import WORKSPACE
from scripts.jdrt_v2_runtime import checked_directory

# Initial occupancy of the fixture shelter for each branch. The recheck branches skip the approach
# decision (fixture-only switch) so every crew is decided by the arrival re-check.
BRANCH_OCCUPANCY = {'full': 2, 'open': 0, 'recheck_full': 2, 'recheck_open': 0}
# Hazard closure of the pooled pickup edge, between the first and second pooled arrival estimates.
POOL_GUARD_CLOSURE_SEC = 180


def shelter_capacity(capacity_branch, pool):
    """Full: 2 seats, all taken at the start. Open: room for the private car's one person and one
    full DRT crew (pool people), so a pooled crew decided as one party can also be admitted."""
    return 2 if capacity_branch.endswith('full') else 1 + pool


def prepare_fixture(binding, run_id, setting, toolchain, capacity_branch='full'):
    """capacity_branch: 'full' starts the shelter full (overflow branch); 'open' starts it empty
    with room for the private car and one full DRT crew (reserve-on-approach and admit branch).
    'recheck_full'/'recheck_open' are the same shelters without approach decisions."""
    import sumolib

    if capacity_branch not in BRANCH_OCCUPANCY:
        raise ValueError('Unknown fixture capacity branch')

    base = checked_directory(WORKSPACE, 'technical', run_id)
    base.mkdir(parents=True)
    folder = base / 'fixture_inputs'
    folder.mkdir()
    node_xml, edge_xml = ET.Element('nodes'), ET.Element('edges')
    # The shelter sits behind an approach edge, so a full shelter is found on the approach,
    # not at departure (K4/W decided on arrival).
    # 'westfoot' stands for the left-bank foot of a Kinu bridge (west-bound K3 destination).
    coordinates = {'w': (0, 0), 'a': (200, 0), 'b': (460, 0), 'c': (650, 0), 'p': (460, 150),
                   's': (460, 300), 'q': (760, 160), 'n': (650, 120), 'x': (850, 0), 'y': (460, -200)}
    roads = [('depot', 'w', 'a'), ('origin', 'a', 'b'), ('main', 'b', 'c'), ('approach', 'b', 'p'),
             ('shelter', 'p', 's'), ('back1', 'p', 'q'), ('back2', 'q', 'c'), ('bypass1', 'b', 'n'),
             ('bypass2', 'n', 'c'), ('exit', 'c', 'x'), ('westfoot', 'b', 'y')]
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
    v2 = parameters['v2']
    chosen = dict(v2['settings'][setting])
    composition = dict(v2['fleet_composition'])
    if chosen['pool'] > 1:
        # One sedan ensures that multiple simultaneous requests can exercise pooling.
        chosen['fleet'] = 1
        composition['mix'] = {'1': {'sedan': 1}}
    home = chosen['warning_home']

    def outflow_draw(vid):
        # Same draw as the executor's K3 split.
        return (hash_number(seed, vid, 'outside') >> 203) / (1 << 53)
    def direction_rank(vid):
        # Same draw as the executor's K3 direction choice.
        return (hash_number(seed, vid, 'outside_direction') >> 203) / (1 << 53)
    # Two more cars take K3: one draws 'S', where the fixture has no exit (nearest-exit fallback),
    # one draws 'W' (Kinu bridge foot). The first car stays on the shelter path for K4. The foot is
    # nearer to the south car than the boundary exit, so the fallback shows that feet are W-only.
    main_draw = outflow_draw('fixture_car')
    candidates = [f'fixture_car_k3_{n}' for n in range(2000) if outflow_draw(f'fixture_car_k3_{n}') < main_draw]
    south = next((vid for vid in candidates if direction_rank(vid) < .5), None)
    west = next((vid for vid in candidates if direction_rank(vid) >= .5), None)
    if south is None or west is None:
        raise ValueError('No fixture vehicle IDs for both K3 directions below the draw of fixture_car')
    car_fraction = (max(outflow_draw(south), outflow_draw(west)) + main_draw) / 2
    fixture_cfg = dict(v2,
        initial_occupancy=dict(levels={chosen['occupancy']: {'facility': BRANCH_OCCUPANCY[capacity_branch]}}),
        warning_home=dict(v2['warning_home'], levels={home: dict(v2['warning_home']['levels'][home],
                                                                 background_factor=0.5)}),
        fleet_composition=composition,
        outflow=dict(v2['outflow'], car_fraction=car_fraction, directions={'S': 1, 'W': 1}),
        # Synthetic service times, short enough for the 480 s fixture (first person: boarding_sec /
        # alighting_sec below, as in the real runs where they are the v1 operation values).
        pool_dwell=dict(v2['pool_dwell'], additional_person_sec=2),
        settings={setting: chosen},
        **({'fixture_skip_approach_decision': True} if capacity_branch.startswith('recheck') else {}))
    write_table(folder / FILES['zones'], [dict(origin_id=f'origin_{i}', zone='fixture', source_row='') for i in range(5)])
    write_table(folder / FILES['curves'], [
        dict(version=chosen['departure_version'], zone='fixture', time_sec=t, probability=1, eventual_fraction=1,
             source_row='', share_source_row='') for t in (0, 480)])
    # Closure after the first scaled background trip (120 s) so its reroute is exercised.
    write_table(folder / FILES['admin'], [dict(version=chosen['admin_closure_version'], section='fixture',
                                               edge_id='main', mode='passenger', closure_sec=150, source_row='')])
    write_table(folder / FILES['feet'], [dict(
        terminal_id='kinu_foot_westfoot', edge_id='westfoot', exit_kind='kinu_bridge_foot', bridge_edge_id='',
        bridge_type='', bridge_start_lon='', bridge_start_lat='', upstream_m=0,
        edge_length_m=nodes['westfoot']['length'])])
    write_table(folder / FILES['directions'], [
        dict(terminal_id='boundary', edge_id='exit', exit_kind='flood_classified', direction='E', bearing_deg='', source=''),
        dict(terminal_id='kinu_foot_westfoot', edge_id='westfoot', exit_kind='kinu_bridge_foot', direction='W',
             bearing_deg='', source='')])
    # K2: routeSampler fits the observed count on 'origin' with the one open depot->exit route.
    background, _ = sample(folder / 'background_sampling', folder / 'bounded.net.xml', [('depot', 'exit')],
                           [dict(edge_id='origin', class_id='small', begin_sec=0, end_sec=3600, count=30)],
                           v2['background_sampler'], Path(sumolib.__file__).resolve().parent.parent)
    write_table(folder / FILES['background'], background)
    mode = 'u50' if chosen['fleet'] else None
    cell = dict(cell_id='fixture_' + setting, setting=setting, destination_policy='facility_first',
                demand_level=mode, scenario='R1' if mode else 'R0', seed=seed)
    people = [dict(person_id=f'person_{i}', person_type=['type4', 'type3', 'type4', 'type1'][i],
                   origin_id=f'origin_{i}', base_mode='walk' if i < 3 else 'car',
                   vehicle_id='' if i < 3 else 'fixture_car', ready_sec=0,
                   intent_u50=bool(chosen['fleet'] and i < 3)) for i in range(4) if i == 3 or mode]
    people.append(dict(person_id='person_4', person_type='type1', origin_id='origin_4', base_mode='car',
                       vehicle_id=south, ready_sec=0, intent_u50=False))
    people.append(dict(person_id='person_5', person_type='type1', origin_id='origin_4', base_mode='car',
                       vehicle_id=west, ready_sec=0, intent_u50=False))
    write_csv(folder / f'pop_{home}_common_realization_seed{seed}.csv', people)
    write_csv(folder / v2['outside_safety']['classification_file'],
              [dict(terminal_id='boundary', edge_id='exit', eligible_destination=True)])
    # The single fixture exit is eligible in every registered exit version.
    write_csv(folder / v2['outside_safety']['version_file'],
              [dict(terminal_id='boundary', edge_id='exit',
                    **{'eligible_' + name: True for name in v2['outside_safety']['exit_versions']})])
    write_csv(folder / 'origins.csv', [dict(origin_id=f'origin_{i}', edge_id='origin') for i in range(5)])
    write_csv(folder / 'destinations_facility_first.csv',
              [dict(origin_id=f'origin_{i}', terminal_id='facility') for i in range(5)])
    write_csv(folder / 'terminals.csv', [
        dict(terminal_id='facility', kind='facility', capacity=shelter_capacity(capacity_branch, chosen['pool']),
             edge_id='shelter'),
        dict(terminal_id='boundary', kind='boundary_exit', capacity='', edge_id='exit')])
    write_csv(folder / 'place_positions.csv', [
        *[dict(kind='origin', place_id=f'origin_{i}', car_pos_m=30 + 45 * i,
               pedestrian_pos_m='') for i in range(5)],
        dict(kind='terminal', place_id='facility', car_pos_m=100, pedestrian_pos_m=''),
        dict(kind='terminal', place_id='boundary', car_pos_m=150, pedestrian_pos_m='')])
    # Pooling guard (JD-20261213 item 4): in the recheck branches with pooling, 'origin' (on every pooled
    # route) closes at 180 s. The full/open branches keep the three-onboard pooling case.
    # In the fixture the first pooled stop is expected to arrive at ~174 s (allowed) and the second at
    # ~185 s (rejected), so one stop is added and the next one is refused. The car leaves 'origin' first.
    write_csv(folder / 'hazard.csv', [dict(edge_id='main', mode='passenger', closure_sec=''),
        *([dict(edge_id='origin', mode='passenger', closure_sec=POOL_GUARD_CLOSURE_SEC)] if chosen['pool'] > 1 and capacity_branch.startswith('recheck') else [])])
    fixture_parameters = dict(parameters, v2=fixture_cfg, cells=[cell],
                              simulation=dict(parameters['simulation'], duration_sec=480, dispatch_sec=120),
                              operation=dict(parameters['operation'], boarding_sec=4, alighting_sec=4))
    parameter_path = folder / 'fixture_parameters.json'
    write_json(parameter_path, fixture_parameters)
    write_json(folder / 'manifest.json', dict(fixture_case='synthetic_' + setting, depot_edge='depot', capacity_branch=capacity_branch,
               research_adoption_permitted=False,
               artifacts={p.name: sha(p) for p in sorted(folder.iterdir()) if p.is_file()}))
    return replace(binding, parameters=fixture_parameters, parameter_path=parameter_path), folder, cell
