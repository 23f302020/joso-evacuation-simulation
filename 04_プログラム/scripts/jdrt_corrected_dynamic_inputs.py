"""Connect the registered corrected-coordinate dataset to offline dynamic inputs."""
import argparse
from collections import Counter
import hashlib
import json
import math
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from scripts.jdrt_choice_policy import hash_number, select_intents
from scripts.jdrt_realtime_choice_inputs import read_csv, sha, write_csv

ROOT = Path(__file__).resolve().parents[2]
STEM = 'jdrt_realtime_choice_corrected_v1'
SERIES = 'joso_jdrt_corrected_dynamic_v1'
CONFIG = f'04_プログラム/config/{STEM}.json'
WORKSPACE = f'04_プログラム/output/sumo/regions/08211/experiments/{STEM}'
RECORDS = f'06_研究結果/jdrt/{SERIES}'
V7_CONFIG_PATH = '04_プログラム/config/jdrt_realtime_choice_v1.json'
COPIES = ('origins.csv', 'people.csv', 'excluded_people.csv', 'occupancy_ledger.csv',
          'city_vehicle_assignments.csv', 'origin_candidates.csv', 'terminal_positions.csv',
          'mesh_crosswalk.csv')
POLICIES = ('fixed_reference', 'facility_first')
DEMANDS = ('u05', 'u50')
DRT_SCENARIOS = ('R1', 'R2P900', 'R2P0')


def check(condition, message):
    if not condition:
        raise ValueError(message)


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n',
                    encoding='utf-8', newline='\n')


def project_path(name):
    path = PurePosixPath(name)
    check(path.as_posix() == name and not path.is_absolute()
          and not set(path.parts) & {'..', '.'} and '\\' not in name and ':' not in name,
          f'Invalid project path: {name}')
    resolved = ROOT / path
    check(resolved.resolve() == resolved, f'Path must stay at its registered location: {name}')
    return resolved


def checked_ref(ref):
    path = project_path(ref['path'])
    check(sha(path) == ref['sha256'], f'SHA mismatch: {path}')
    return path


def verify_shas(folder, expected):
    for name, digest in expected.items():
        check(Path(name).name == name and sha(folder / name) == digest, f'SHA mismatch: {folder / name}')


def indexed(rows, *fields):
    keyed = {}
    for row in rows:
        values = tuple(row[field] for field in fields)
        key = values[0] if len(fields) == 1 else values
        check(key not in keyed, f'Duplicate key {key!r} in {fields}')
        keyed[key] = row
    return keyed


def connected_sources():
    cfg = read_json(project_path(CONFIG))
    check((cfg['series_id'], cfg['registration_id'], cfg['protocol'], cfg['input_contract'])
          == (SERIES, SERIES, 'realtime_choice_corrected_v1', 'corrected_dynamic_input_v1'),
          'Unexpected corrected series contract')
    check((cfg['workspace'], cfg['input_directory'], cfg['record_directory'], cfg['cell_file'])
          == (WORKSPACE, 'inputs/registered01', RECORDS, f'04_プログラム/config/{STEM}_cells.json')
          and cfg['technical_ready'] is False and cfg['simulation_authorized'] is False
          and cfg['execution']['legacy_cli_may_start'] is False, 'Unexpected work or authorization scope')
    for key in ('workspace', 'record_directory'):
        project_path(cfg[key])
    registration = cfg['static_registration']
    ledger = project_path(registration['ledger'])
    entries = indexed([json.loads(line) for line in ledger.read_text(encoding='utf-8').splitlines()],
                      'dataset_id')
    entry = entries[registration['dataset_id']]
    check(entry['status'] == 'REGISTERED_STATIC_INPUT' and entry['dataset_manifest'] == registration['manifest'],
          'Parent dataset is not the approved static registration')
    ancestor = entry['source_registration_reference']
    check(ancestor == cfg['execution']['reference_config'] and ancestor['git_path'] == V7_CONFIG_PATH,
          'Unexpected inherited config provenance')
    historic = subprocess.check_output(
        ['git', 'cat-file', 'blob', f"{ancestor['commit']}:{ancestor['git_path']}"], cwd=ROOT)
    check(hashlib.sha256(historic).hexdigest() == ancestor['sha256'], 'Historical configuration SHA mismatch')
    reference = json.loads(historic)
    inherited = ('municipality_code', 'seeds', 'simulation', 'hazard', 'dispatch_weights', 'population',
                 'destination_policies', 'demand_levels', 'scenarios', 'forecast', 'request_policy',
                 'forecast_gate', 'position_contract', 'traffic_observation_contract',
                 'walking_distance_contract', 'native_diagnostic_observation_contract')
    check(all(cfg[key] == reference[key] for key in inherited), 'Inherited experimental conditions changed')
    check(cfg['operation'] == dict(reference['operation'], private_occupancy='registered_vehicle_crew_preserve_all')
          and cfg['evaluation'] == dict(reference['evaluation'], primary_denominator='all_in_domain_type4',
                                        primary_horizon_inclusive=True), 'Operation or evaluation conditions changed')

    cells = read_json(project_path(cfg['cell_file']))
    ordered = [(seed, policy, demand, scenario) for seed in cfg['seeds'] for policy in POLICIES
               for demand, scenario in ((None, 'R0'), *((d, s) for d in DEMANDS for s in DRT_SCENARIOS))]
    check(len({r['cell_id'] for r in cells}) == len(ordered)
          and [(r['seed'], r['destination_policy'], r['demand_level'], r['scenario']) for r in cells] == ordered,
          'Cell list is incomplete, duplicated or out of comparison order')
    for cell in cells:
        labels = ['corr', cell['destination_policy'], cell['demand_level'],
                  cell['scenario'].lower(), f"seed{cell['seed']}"]
        check(cell['cell_id'] == '_'.join(label for label in labels if label), 'Invalid cell ID')

    parent_path = checked_ref(registration['manifest'])
    parent = read_json(parent_path)
    check(parent['status'] == 'PROVISIONAL_STATIC_INPUT' and parent['counts'] == entry['population_counts']
          and parent['population_assumption'] == entry['population_assumption']
          and parent['source_registration'] == reference['registration_id'], 'Invalid registered parent metadata')
    verify_shas(parent_path.parent, parent['artifacts'])
    fixed = project_path(parent['fixed_reference'])
    check(entry['fixed_reference'] == {'path': parent['fixed_reference'], 'sha256': parent['fixed_artifacts']},
          'Invalid fixed reference binding')
    verify_shas(fixed, parent['fixed_artifacts'])
    proof = {path.name: read_json(path) for path in map(checked_ref, entry['evidence']) if path.suffix == '.json'}
    check(proof['static_revalidation.json']['status'] == 'STATIC_VALIDATION_PASS'
          and proof['allocation_review.json']['status'] == 'ALLOCATION_REVIEW_PASS'
          and proof['allocation_review.json']['manifest_sha256'] == registration['manifest']['sha256'],
          'Static verification evidence is incomplete')
    for key in ('approved_candidate', 'registered_conditions', 'replay_manifest'):
        checked_ref(entry[key])

    sources = dict(parent['source_sha256'])
    check(sources.pop(V7_CONFIG_PATH) == ancestor['sha256'], 'Mismatched historical config reference')
    for path, digest in sources.items():
        check(sha(project_path(path)) == digest, f'Registered source SHA mismatch: {path}')
    for path in (CONFIG, cfg['cell_file'], cfg['pap'], cfg['registry_document'], registration['ledger'],
                 registration['manifest']['path'], Path(__file__).relative_to(ROOT).as_posix()):
        sources[path] = sha(project_path(path))

    depot_refs = [(fixed / 'manifest.json').relative_to(ROOT).as_posix(), reference['parent_input_manifest']]
    for path in depot_refs:
        check(path in sources, 'Depot source not covered by registered SHA')
    depots = [read_json(project_path(path))['depot_edge'] for path in depot_refs]
    check(depots[0] == depots[1], 'Depot metadata disagree')
    return cfg, cells, parent, parent_path.parent, fixed, depots[0], depot_refs, sources


def offline_net(cfg, fixed):
    sys.path.insert(0, str(project_path(cfg['execution']['offline_geometry_tools'])))
    try:
        import sumolib
    finally:
        sys.path.pop(0)
    return sumolib.net.readNet(str(fixed / 'bounded.net.xml'), withInternal=True), sumolib.geomhelper


def merged_positions(parent, net, geometry):
    candidates = indexed(read_csv(parent / 'origin_candidates.csv'), 'origin_id')
    origins = indexed(read_csv(parent / 'origins.csv'), 'origin_id')
    terminals = read_csv(parent / 'terminal_positions.csv')
    mapped_origins = []
    for stored in read_csv(parent / 'place_positions.csv'):
        origin = stored['origin_id']
        edge = stored['edge_id']
        row = dict.fromkeys(terminals[0], '')
        row.update(place_id=origin, kind='origin', edge_id=edge,
                   status='mapped' if edge else 'no_origin_connection')
        check(origins[origin]['edge_id'] == edge, f'Origin edge mismatch: {origin}')
        if edge:
            lanes = net.getEdge(edge).getLanes()
            car_lanes = [lane for lane in lanes if lane.allows('passenger')]
            foot, = (lane for lane in lanes if lane.allows('pedestrian'))
            car = car_lanes[0]
            check(car.getID() == stored['car_lane_id'] and foot.getID() == stored['pedestrian_lane_id']
                  and all(lane.getLength() == car.getLength() for lane in car_lanes),
                  f'Incompatible departure lanes: {origin}')
            lon, lat = (candidates[origin][key] for key in ('lon', 'lat'))
            ref = net.convertLonLat2XY(float(lon), float(lat))
            car_shape, foot_shape = car.getShape(), foot.getShape()
            car_geom, foot_geom = geometry.polyLength(car_shape), geometry.polyLength(foot_shape)
            car_pos, foot_pos = float(stored['car_pos_m']), float(stored['pedestrian_pos_m'])
            raw = geometry.polygonOffsetWithMinimumDistanceToPoint(ref, car_shape) / car_geom * car.getLength()
            vehicle_point = geometry.positionAtShapeOffset(car_shape, car_pos / car.getLength() * car_geom)
            foot_point = geometry.positionAtShapeOffset(foot_shape, foot_pos / foot.getLength() * foot_geom)
            row.update({k: v for k, v in stored.items() if k != 'origin_id'})
            row.update(source_kind='corrected_origin_centroid', reference_lon=lon, reference_lat=lat,
                       reference_x=ref[0], reference_y=ref[1], car_lane_length_m=car.getLength(),
                       car_unclamped_pos_m=raw, clamp_shift_m=car_pos-raw,
                       car_x=vehicle_point[0], car_y=vehicle_point[1], pedestrian_lane_length_m=foot.getLength(),
                       pedestrian_x=foot_point[0], pedestrian_y=foot_point[1],
                       lane_point_gap_m=math.dist(vehicle_point, foot_point),
                       reference_to_car_point_m=math.dist(ref, vehicle_point))
        mapped_origins.append(row)
    return mapped_origins + terminals


def copied_files(cfg):
    return (*COPIES, *(f'common_realization_seed{s}.csv' for s in cfg['seeds']))


def build(folder, context):
    cfg, cells, manifest, parent, fixed, depot, depot_refs, sources = context
    folder.mkdir()
    for name in copied_files(cfg):
        shutil.copyfile(parent / name, folder / name)
    for name in manifest['fixed_artifacts']:
        shutil.copyfile(fixed / name, folder / name)
    net, geometry = offline_net(cfg, fixed)
    write_csv(folder / 'place_positions.csv', merged_positions(parent, net, geometry))
    for policy in POLICIES:
        name = f'destinations_{policy}.csv'
        rows = read_csv(parent / name)
        for row in rows:
            row['walk_length_m'] = row['walk_length_estimate_m']
        write_csv(folder / name, rows)
    shutil.copyfile(project_path(cfg['cell_file']), folder / 'cells.json')
    artifacts = {p.name: sha(p) for p in sorted(folder.iterdir())}
    terminals = Counter(row['kind'] for row in read_csv(folder / 'terminals.csv'))
    population = Counter(row['person_type'] for row in read_csv(folder / 'people.csv'))
    write_json(folder / 'manifest.json', {
        'protocol': cfg['protocol'], 'series_id': SERIES, 'registration_id': SERIES,
        'input_contract': cfg['input_contract'], 'status': 'PREPARED_OFFLINE',
        'technical_ready': False, 'research_adoption_permitted': False,
        'static_registration': cfg['static_registration'],
        'source_sha256': sources, 'historical_config': cfg['execution']['reference_config'],
        'physical_artifacts_sha256': manifest['fixed_artifacts'], 'artifacts': artifacts,
        'depot_edge': depot, 'depot_source_paths': depot_refs, 'counts': manifest['counts'],
        'people': sum(population.values()), 'origins': manifest['counts']['origins'],
        'population_counts': dict(population), 'facilities': terminals['facility'],
        'boundary_exits': terminals['boundary_exit'], 'registered_cells': len(cells),
        'position_contract': cfg['position_contract'],
        'walking_distance_contract': cfg['walking_distance_contract'],
        'traffic_observation_contract': cfg['traffic_observation_contract'],
        'native_diagnostic_observation_contract': cfg['native_diagnostic_observation_contract'],
        'static_walk_alias': {'walk_length_m': 'walk_length_estimate_m', 'actual_walk_budget_source': 'SUMO_stage'},
    })


def verify(folder, context):
    from shapely.geometry import LineString, Point

    cfg, cells, parent_manifest, parent, fixed, depot, depot_refs, sources = context
    manifest = read_json(folder / 'manifest.json')
    check(manifest['series_id'] == manifest['registration_id'] == SERIES
          and manifest['protocol'] == cfg['protocol'] and manifest['input_contract'] == cfg['input_contract']
          and manifest['status'] == 'PREPARED_OFFLINE' and not manifest['technical_ready']
          and not manifest['research_adoption_permitted'], 'Invalid child input identity or status')
    check(manifest['static_walk_alias'] == {'walk_length_m': 'walk_length_estimate_m',
                                           'actual_walk_budget_source': 'SUMO_stage'}
          and all(manifest[key] == cfg[key] for key in ('position_contract', 'walking_distance_contract',
                                                       'traffic_observation_contract',
                                                       'native_diagnostic_observation_contract')),
          'Child position, walking or observation contract differs')
    check(manifest['registered_cells'] == len(cells) and manifest['counts'] == parent_manifest['counts']
          and manifest['static_registration'] == cfg['static_registration']
          and manifest['source_sha256'] == sources
          and manifest['depot_source_paths'] == depot_refs
          and manifest['historical_config'] == cfg['execution']['reference_config']
          and manifest['physical_artifacts_sha256'] == parent_manifest['fixed_artifacts'],
          'Invalid child provenance')
    check({p.name for p in folder.iterdir()} == {'manifest.json', *manifest['artifacts']},
          'Manifest artifact set mismatch')
    verify_shas(folder, manifest['artifacts'])
    verify_shas(folder, {name: parent_manifest['artifacts'][name] for name in copied_files(cfg)})
    verify_shas(folder, parent_manifest['fixed_artifacts'])
    check(read_json(folder / 'cells.json') == cells and sha(folder / 'cells.json') == sha(project_path(cfg['cell_file'])),
          'Child cells differ from Registry')
    net, _ = offline_net(cfg, fixed)
    origins = indexed(read_csv(folder / 'origins.csv'), 'origin_id')
    places = indexed(read_csv(folder / 'place_positions.csv'), 'kind', 'place_id')
    terminals = indexed(read_csv(folder / 'terminals.csv'), 'terminal_id')
    source_pos = indexed(read_csv(parent / 'place_positions.csv'), 'origin_id')
    candidates = indexed(read_csv(parent / 'origin_candidates.csv'), 'origin_id')
    graphs = read_json(folder / 'graphs.json')
    hazard = indexed(read_csv(folder / 'hazard.csv'), 'mode', 'edge_id')
    check(all((r['closure_sec'] == '' or int(r['closure_sec']) >= 0)
              and float(r['threshold_m']) == cfg['hazard']['vehicle_depth_m' if mode == 'passenger'
                                                             else 'pedestrian_depth_m']
              for (mode, _), r in hazard.items()), 'Invalid closure clock or threshold')
    check(manifest['depot_edge'] == depot == terminals[cfg['operation']['reference_depot_shelter']]['edge_id']
          and depot in graphs['passenger']['nodes'] and hazard['passenger', depot]['closure_sec'] != '0'
          and any(lane.allows('passenger') for lane in net.getEdge(depot).getLanes()), 'Invalid initial depot')

    check(set(places) == ({('origin', origin) for origin in origins} |
                         {('terminal', terminal) for terminal in terminals}), 'Location coverage mismatch')
    for row in read_csv(parent / 'terminal_positions.csv'):
        check(row == places['terminal', row['place_id']], 'Terminal positions changed')
        check(row['edge_id'] == terminals[row['place_id']]['edge_id'] and row['status'] == 'mapped',
              'Terminal position edge mismatch')
    for origin, raw in source_pos.items():
        row = places['origin', origin]
        check(all(row[key] == value for key, value in raw.items() if key != 'origin_id'),
              f'Frozen origin positions changed: {origin}')
        if not row['edge_id']:
            check(row['status'] == 'no_origin_connection' and not any(
                row[k] for k in ('car_lane_id', 'pedestrian_lane_id', 'car_pos_m', 'pedestrian_pos_m')),
                f'Unconnected origin gained a location: {origin}')
            continue
        check(row['status'] == 'mapped' and tuple(row[k] for k in ('reference_lon', 'reference_lat'))
              == tuple(candidates[origin][k] for k in ('lon', 'lat')), f'Wrong origin reference: {origin}')
        car = net.getLane(row['car_lane_id'])
        foot = net.getLane(row['pedestrian_lane_id'])
        line, walk_line = LineString(car.getShape()), LineString(foot.getShape())
        ref = Point(net.convertLonLat2XY(float(row['reference_lon']), float(row['reference_lat'])))
        raw_pos = line.project(ref) / line.length * car.getLength()
        lo = cfg['position_contract']['minimum_front_pos_m']
        hi = car.getLength() - cfg['position_contract']['end_buffer_m']
        clipped = min(hi, max(lo, raw_pos))
        car_at = line.interpolate(clipped / car.getLength() * line.length)
        walk_geom = walk_line.project(car_at)
        walk_at = walk_line.interpolate(walk_geom)
        expected = {
            'reference_x': ref.x, 'reference_y': ref.y, 'car_lane_length_m': car.getLength(),
            'car_unclamped_pos_m': raw_pos, 'clamp_shift_m': clipped - raw_pos,
            'car_pos_m': clipped, 'car_x': car_at.x, 'car_y': car_at.y,
            'pedestrian_lane_length_m': foot.getLength(),
            'pedestrian_pos_m': walk_geom / walk_line.length * foot.getLength(),
            'pedestrian_x': walk_at.x, 'pedestrian_y': walk_at.y,
            'lane_point_gap_m': car_at.distance(walk_at), 'reference_to_car_point_m': ref.distance(car_at),
        }
        check(all(math.isclose(float(row[key]), value, abs_tol=1e-6, rel_tol=0)
                  for key, value in expected.items()), f'Independent position calculation differs: {origin}')
    for (kind, name), row in places.items():
        if row['edge_id']:
            for mode, prefix in [('passenger', 'car'), ('pedestrian', 'pedestrian')]:
                lane = net.getLane(row[f'{prefix}_lane_id'])
                check(lane.getEdge().getID() == row['edge_id'] and lane.allows(mode)
                      and 0 <= float(row[f'{prefix}_pos_m']) <= lane.getLength(),
                      f'Invalid {mode} lane or position: {kind}/{name}')

    people = indexed(read_csv(folder / 'people.csv'), 'person_id')
    excluded = indexed(read_csv(folder / 'excluded_people.csv'), 'person_id')
    occupancies = indexed(read_csv(folder / 'occupancy_ledger.csv'), 'person_id')
    vehicle_origins = indexed(read_csv(folder / 'city_vehicle_assignments.csv'), 'vehicle_id')
    check(not people.keys() & excluded.keys() and len(people) == manifest['counts']['people']
          and len(excluded) == manifest['counts']['excluded_people']
          and len(origins) == manifest['counts']['origins'], 'Population scope does not reconcile')
    counts = Counter(p['person_type'] for p in people.values())
    check(dict(counts) == manifest['population_counts'] and sum(counts.values()) == manifest['people'],
          'Manifest people counts differ')
    vehicle_ids = set()
    for pid, row in people.items():
        origin = row['origin_id']
        check(origins[origin]['KEY_CODE'] == row['KEY_CODE']
              and candidates[origin]['in_hydraulic_domain'] == '1', f'Invalid population scope: {origin}')
        vehicle = row['vehicle_id']
        if row['base_mode'] == 'car':
            occupancy = occupancies[row['source_person_id']]
            check(vehicle and occupancy['vehicle_id'] == vehicle
                  and occupancy['origin_id'] == vehicle_origins[vehicle]['origin_id'] == origin,
                  f'Inconsistent crew: {pid}')
            vehicle_ids.add(vehicle)
        else:
            check(row['base_mode'] == 'walk' and not vehicle and row['source_person_id'] not in occupancies,
                  f'Invalid non-car assignment: {pid}')
    check(len(vehicle_ids) == manifest['counts']['assigned_vehicles'], 'Incorrect in-domain vehicle count')
    for policy in POLICIES:
        name = f'destinations_{policy}.csv'
        old = indexed(read_csv(parent / name), 'origin_id')
        new = indexed(read_csv(folder / name), 'origin_id')
        check(set(new) == set(origins) == set(old), 'Destination coverage mismatch')
        for origin, row in new.items():
            check(row == dict(old[origin], walk_length_m=old[origin]['walk_length_estimate_m'])
                  and row['edge_id'] == origins[origin]['edge_id'],
                  f'Invalid destination mapping or distance alias: {origin}')
            terminal = row['terminal_id']
            if terminal:
                check(row['terminal_edge_id'] == terminals[terminal]['edge_id'], f'Wrong terminal edge: {terminal}')
            for mode, column in [('passenger', 'car_route'), ('pedestrian', 'walk_route')]:
                route = json.loads(row[column])
                check(not route or (terminal and route[0] == row['edge_id'] and route[-1] == row['terminal_edge_id']
                                    and all(edge in graphs[mode]['nodes']
                                            and hazard[mode, edge]['closure_sec'] != '0' for edge in route)),
                      f'Invalid endpoint or initial closure on {mode} route: {origin}')
    for seed in cfg['seeds']:
        realized = indexed(read_csv(folder / f'common_realization_seed{seed}.csv'), 'person_id')
        check(realized.keys() == people.keys(), f'Population changed in seed {seed}')
        masks = {d: select_intents(list(people.values()), seed, cfg['demand_levels'][d]['fraction']) for d in DEMANDS}
        check(masks['u05'] <= masks['u50'], 'Demand masks are not nested')
        low, high = cfg['population']['ready_interval_sec']
        for pid, row in realized.items():
            identity = row['vehicle_id'] or pid
            check(all(row[k] == v for k, v in people[pid].items())
                  and int(row['ready_sec']) == low + hash_number(seed, identity, 'ready') % (high-low+1)
                  and all(row['intent_'+d] == str(pid in masks[d]) for d in DEMANDS),
                  f'Invalid realization for seed {seed}: {pid}')
    return {
        'status': 'STATIC_VALIDATION_PASS', 'registration_id': SERIES,
        'technical_ready': False, 'simulation_started': False,
        'input_manifest_sha256': sha(folder / 'manifest.json'), 'artifacts': len(manifest['artifacts']),
        'cells': len(cells), 'cell_types': len({(c['destination_policy'], c['demand_level'], c['scenario']) for c in cells}),
        'baseline_cells': sum(c['scenario'] == 'R0' for c in cells), 'seeds': cfg['seeds'],
        'locations': len(places), 'unconnected_origins': sum(not r['edge_id'] for r in origins.values()),
        'people_by_type': dict(counts), 'population_counts': manifest['counts'], 'depot_edge': depot,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('build', 'verify'))
    args = parser.parse_args()
    context = connected_sources()
    cfg = context[0]
    folder = project_path(f"{cfg['workspace']}/{cfg['input_directory']}")
    if args.action == 'build':
        check(not folder.exists(), f'Input directory already exists: {folder}')
        folder.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix='.corrected-staging-', dir=folder.parent) as temp:
            stage = Path(temp) / folder.name
            build(stage, context)
            result = verify(stage, context)
            stage.rename(folder)
    else:
        result = verify(folder, context)
        with TemporaryDirectory(prefix='jdrt-corrected-replay-') as temp:
            replay = Path(temp) / folder.name
            build(replay, context)
            check({p.name: sha(p) for p in replay.iterdir()} == {p.name: sha(p) for p in folder.iterdir()},
                  'Isolated regeneration differs from published inputs')
            result['isolated_regeneration_sha_match'] = True
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()

