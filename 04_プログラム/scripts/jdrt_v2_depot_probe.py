"""Depot-only technical probe: can the largest registered fleet park together at the depot?

Moved from the preserved output `technical/depot1212_registered/probe.py` into the repository
(review item 8). It parks every vehicle of the largest fleet level, with its registered class,
on the depot edge for three snapshot intervals and records the parking states. Technical only.
Usage (from 04_プログラム): python -B -m scripts.jdrt_v2_depot_probe --input-id ID --run-id ID
"""
import argparse
from collections import defaultdict
import csv
import os
from pathlib import Path
from xml.etree import ElementTree as ET

from scripts.jdrt_choice_toolchain import load_choice_traci, resolve_choice_toolchain
from scripts.jdrt_corrected_dynamic_inputs import write_json
from scripts.jdrt_realtime_choice_inputs import sha
from scripts.jdrt_v2_inputs import WORKSPACE
from scripts.jdrt_v2_policy import fleet_classes, passenger_seats_bound
from scripts.jdrt_v2_runtime import checked_directory, load_binding


def probe(input_id, run_id):
    binding = load_binding(input_id)
    tool = resolve_choice_toolchain(require_manifest=True)
    traci = load_choice_traci(tool)
    import sumolib

    target = checked_directory(WORKSPACE, 'technical', run_id)
    target.mkdir(parents=True)
    depot = binding.input_manifest['depot_edge']
    network = binding.inputs / 'bounded.net.xml'
    lane = next(lane for lane in sumolib.net.readNet(str(network)).getEdge(depot).getLanes()
                if lane.allows('passenger'))
    operation, v2 = binding.parameters['operation'], binding.parameters['v2']
    fleet = max(spec['fleet'] for spec in v2['settings'].values())
    composition = v2['fleet_composition']
    classes = fleet_classes(composition['mix'], fleet)
    seats = passenger_seats_bound(composition['classes'], composition['capacity_includes_driver'])
    step = binding.parameters['simulation']['step_sec']
    end = binding.parameters['simulation']['snapshot_sec'] * 3
    route = ET.Element('routes')
    for name in sorted(set(classes)):
        ET.SubElement(route, 'vType', id='drt_' + name, vClass='passenger',
                      length=str(operation['vehicle_length_m']), minGap=str(operation['min_gap_m']),
                      personCapacity=str(seats[name]))
    ET.ElementTree(route).write(target / 'types.rou.xml', encoding='utf-8')
    work, connection, version, teleports, collisions = Path.cwd(), None, None, 0, 0
    os.chdir(target)
    try:
        traci.start([str(tool['sumo']), '--net-file', str(network), '--route-files', 'types.rou.xml',
                     '--step-length', str(step), '--seed', str(binding.parameters['seeds'][0]),
                     '--end', str(end + 1), '--no-step-log', 'true', '--time-to-teleport', '-1',
                     '--collision.action', 'teleport', '--error-log', 'sumo_errors.log', '--log', 'sumo.log'],
                    label=run_id, doSwitch=False)
        connection = traci.getConnection(run_id)
        version = list(connection.getVersion())
        for index, name in enumerate(classes):
            vid, route_id = f'choice_drt_{index}', f'initial_choice_drt_{index}'
            connection.route.add(route_id, [depot])
            connection.vehicle.add(vid, route_id, typeID='drt_' + name, depart='now')
            connection.vehicle.setStop(vid, depot, pos=lane.getLength() - 1,
                                       laneIndex=int(lane.getID().rsplit('_', 1)[1]),
                                       duration=end + 1, flags=traci.constants.STOP_PARKING)
        with Path('parking.csv').open('x', encoding='utf-8', newline='') as stream:
            writer = csv.writer(stream)
            writer.writerow(('time_sec', 'vehicle_id', 'edge_id', 'stop_state'))
            while connection.simulation.getTime() < end:
                connection.simulationStep()
                now = connection.simulation.getTime()
                teleports += len(connection.simulation.getStartingTeleportIDList())
                collisions += len(connection.simulation.getCollidingVehiclesIDList())
                for vid in connection.vehicle.getIDList():
                    writer.writerow((now, vid, connection.vehicle.getRoadID(vid), connection.vehicle.getStopState(vid)))
    finally:
        if connection:
            connection.close()
        os.chdir(work)
    parked = defaultdict(set)
    with (target / 'parking.csv').open(encoding='utf-8', newline='') as stream:
        for row in csv.DictReader(stream):
            if row['edge_id'] == depot and int(row['stop_state']) & 2:
                parked[row['time_sec']].add(row['vehicle_id'])
    peak = max(map(len, parked.values()), default=0)
    at_end = len(parked[str(float(end))])
    passed = (peak == fleet == at_end and not teleports and not collisions
              and not (target / 'sumo_errors.log').stat().st_size)
    report = dict(status='PASS' if passed else 'INVALID', purpose='depot_only_technical_probe',
                  research_adoption_permitted=False, depot_edge=depot, fleet=fleet,
                  classes=dict(sorted((name, classes.count(name)) for name in set(classes))),
                  peak_parked=peak, parked_at_end=at_end, teleports=teleports, collisions=collisions,
                  sumo_version=version, input_manifest_sha256=sha(binding.inputs / 'manifest.json'),
                  parameter_sha256=sha(binding.parameter_path), toolchain_sha256=tool['manifest_sha256'],
                  probe_source_sha256=sha(Path(__file__)),
                  artifacts={p.name: sha(p) for p in sorted(target.iterdir())})
    write_json(target / 'manifest.json', report)
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input-id', required=True)
    parser.add_argument('--run-id', required=True)
    args = parser.parse_args()
    result = probe(args.input_id, args.run_id)
    print(result)
    raise SystemExit(0 if result['status'] == 'PASS' else 1)
