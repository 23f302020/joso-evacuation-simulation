"""Build a new SHA-bound candidate from read-only v1 material."""
from collections import Counter
import csv
from pathlib import Path
import shutil

from scripts.jdrt_corrected_dynamic_inputs import (
    CONFIG as V1_CONFIG, ROOT, copied_files, merged_positions, read_json, verify_shas, write_json,
)
from scripts.jdrt_realtime_choice_inputs import read_csv, sha, write_csv
from scripts.jdrt_v2_background import build_background
from scripts.jdrt_v2_evidence import start_closure_record, write_tables
from scripts.jdrt_v2_outside import classify, sensitivity, write_classification, write_rows
from scripts.jdrt_v2_population import (build_level, check_crew_bound, city_household_size, control_reproduction,
                                        household_size, origin_town_sizes, own_town_households,
                                       town_household_targets, type3_rates)

SERIES = 'joso_jdrt_corrected_dynamic_v2'
CONFIG = ROOT / '04_プログラム/config/jdrt_corrected_dynamic_v2.json'
WORKSPACE = ROOT / f'04_プログラム/output/sumo/regions/08211/experiments/{SERIES}'
POLICIES = ('fixed_reference', 'facility_first')
EVIDENCE_PATHS = {
    'departure.zones': 'K1 起点ごとの調査地区対応と対象外地区の扱い',
    'departure.curves': 'K1 地区別累積曲線の読取値と原図との差の確認',
    'departure.denominator_and_missing_policy': 'K1 開始前退出の分母と設問無回答の扱い',
    'initial_occupancy': 'K6 12:50 時点の4施設の在所者数',
    'administrative_closure_edges': 'K7 行政規制の対象辺・上下線と既存浸水閉鎖との差',
    'background_routes': 'K2 センサス観測断面と境界間経路・配分（上り・下りの向き、背景車の入口・出口の辺）',

    'background_vehicle_types': 'K2 大小区分に適用する車両諸元',
    'figure40_edges': '図40 速度階級・比較時間と対象辺',
    'outflow.accepted_boundary_classification': 'K3 退出境界の方向対応と調査比率の適用規則',
    'pool_dwell': 'P 相乗り時の乗降時間の単位と根拠',
    'fleet_composition.capacity_includes_driver': 'N 定員（ワゴン9・セダン4）に運転者を含むか',
    'outside_safety.boundary_exit_counts_as_success': '域外へ出た人を避難成功に数えるか（ユーザー判断。決まるまで3区分で報告）',
}
HYDRAULIC = ('02_情報調査/氾濫・浸水/jdrt_realtime_20261015/derived/usace_original/'
             'LifeSim_Validation_Joso/Hydraulic_Data/Calibrated/Calibrated.hdf')


def pending_evidence(cfg):
    pending = {}
    for path, description in EVIDENCE_PATHS.items():
        value = cfg
        for key in path.split('.'):
            value = value.get(key) if isinstance(value, dict) else None
        if value is None or value == 'PENDING_EVIDENCE':
            pending[path] = description
    return pending


def planned_cells(cfg, parent):
    return [dict(cell_id=f'{setting}_seed{seed}', setting=setting, seed=seed,
                 destination_policy='facility_first',
                 scenario='R1' if operation['fleet'] else 'R0',
                 demand_level='u50' if operation['fleet'] else None)
            for seed in parent['seeds'] for setting, operation in cfg['settings'].items()]


def verified_copy(source, destination, digest):
    if sha(source) != digest:
        raise ValueError(f'Source SHA mismatch {source.name}')
    shutil.copyfile(source, destination)
    if sha(destination) != digest:
        raise ValueError(f'Copied SHA mismatch {destination.name}')


def census_profiles(census, code):
    basic, traffic = census / 'kasyo08.csv', census / 'zkntrf08.csv'
    units = {}
    with basic.open(encoding='utf-8-sig', newline='') as stream:
        for row in csv.DictReader(stream):
            if row['市区町村コード'].strip().zfill(5) == code:
                key = (row['交通量調査単位区間番号／都道府県指定市コード'],
                       row['交通量調査単位区間番号／調査単位区間番号'])
                units.setdefault(key, set()).add(row['交通調査基本区間番号'])
    if not units:
        raise ValueError('No city census sections')
    profiles, seen = [], set()
    with traffic.open(encoding='cp932', newline='') as stream:
        for row in csv.DictReader(stream):
            key = row['都道府県指定市コード'], row['交通量調査単位区間番号']
            if key not in units:
                continue
            direction, vehicle = row['上り・下りの別'], row['車種区分']
            if (*key, direction, vehicle) in seen or direction not in ('1', '2') or vehicle not in ('1', '2'):
                raise ValueError(f'Invalid or duplicate census profile {key}, {direction}, {vehicle}')
            seen.add((*key, direction, vehicle))
            for hour in range(12, 19):
                full_width = str(hour).translate(str.maketrans('0123456789', '０１２３４５６７８９'))
                count = row['時間帯別自動車類交通量（台／時）／' + full_width + '時台'].strip()
                profiles.append(dict(prefecture=key[0], unit=key[1], direction=direction, vehicle_class=vehicle,
                    road_number=row['路線番号'], basic_sections=' '.join(sorted(units[key])),
                    observed_code=row['平成２７年度調査交通量観測・非観測の別'],
                    individual_survey_code=row['個別調査観測値活用の別'],
                    date=row['交通量観測年月日'], hour=hour, count=int(count) if count else ''))
    missing = [(*key, direction, vehicle) for key in sorted(units)
               for direction in ('1', '2') for vehicle in ('1', '2') if (*key, direction, vehicle) not in seen]
    return profiles, missing


def version_column(spec):
    """Column of `outside.sensitivity` that implements an exit version."""
    distance = spec['max_buffer_m']
    if distance < 0:
        raise ValueError('Exit-version buffer must not be negative')
    return 'eligible_baseline' if distance == 0 else f'eligible_max_buffer_{distance:g}m'


def write_exit_versions(folder, safety, exits, kml, hydraulic):
    """One eligibility column per registered exit version, computed (never listed) from the KML.

    The basis version (no buffer) must reproduce the registered classification exactly.
    """
    versions = safety['exit_versions']
    buffers = sorted({spec['max_buffer_m'] for spec in versions.values() if spec['max_buffer_m'] > 0})
    rows, _ = sensitivity(exits, kml, hydraulic, safety['kinu_side_threshold_m'], buffers)
    registered = {r['terminal_id'] for r in exits if r['eligible_destination']}
    if {r['terminal_id'] for r in rows if r['eligible_baseline']} != registered:
        raise ValueError('Exit-version baseline differs from the registered classification')
    table = [dict(terminal_id=r['terminal_id'], edge_id=r['edge_id'], side=r['side'],
                  edge_max_chord_m=r['edge_max_chord_m'],
                  **{'eligible_' + name: r[version_column(spec)] for name, spec in versions.items()})
             for r in rows]
    write_rows(folder / safety['version_file'], table)
    chosen = {name: sorted(r['terminal_id'] for r in table if r['eligible_' + name]) for name in versions}
    if any(not ids for ids in chosen.values()):
        raise ValueError('An exit version has no eligible exit')
    return chosen


def build_inputs(research_root, survey_root, folder, toolchain):
    import sumolib

    cfg, parent_cfg = read_json(CONFIG), read_json(ROOT / V1_CONFIG)
    census = survey_root / 'census'
    profiles, missing = census_profiles(census, parent_cfg['municipality_code'])
    manifest_ref = parent_cfg['static_registration']['manifest']
    source_manifest = research_root / manifest_ref['path']
    if sha(source_manifest) != manifest_ref['sha256']:
        raise ValueError('Static registration manifest SHA changed')
    static = read_json(source_manifest)
    parent = source_manifest.parent
    fixed = research_root / static['fixed_reference']
    verify_shas(parent, static['artifacts'])
    verify_shas(fixed, static['fixed_artifacts'])
    depot_path = fixed / 'manifest.json'
    if sha(depot_path) != static['source_sha256'][depot_path.relative_to(research_root).as_posix()]:
        raise ValueError('Fixed depot source SHA changed')
    folder.mkdir(parents=True)
    provenance = {}
    for names, source, digests in ((copied_files(parent_cfg), parent, static['artifacts']),
                                  (static['fixed_artifacts'], fixed, static['fixed_artifacts'])):
        for name in names:
            verified_copy(source / name, folder / name, digests[name])
            provenance[name] = {'source': (source / name).relative_to(research_root).as_posix(),
                                'sha256': digests[name]}
    net = sumolib.net.readNet(str(folder / 'bounded.net.xml'), withInternal=True)
    write_csv(folder / 'place_positions.csv', merged_positions(parent, net, sumolib.geomhelper))
    for policy in POLICIES:
        name = f'destinations_{policy}.csv'
        rows = read_csv(parent / name)
        for row in rows:
            row['walk_length_m'] = row['walk_length_estimate_m']
        write_csv(folder / name, rows)
    write_json(folder / 'cells.json', planned_cells(cfg, parent_cfg))
    write_csv(folder / 'census_profiles.csv', profiles)
    write_json(folder / 'census_missing_profiles.json', missing)
    terminals = read_csv(folder / 'terminals.csv')
    with (folder / 'boundary_positions.csv').open('x', encoding='utf-8', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(('terminal_id', 'edge_id', 'longitude', 'latitude', 'direction'))
        for terminal in terminals:
            if terminal['kind'] == 'boundary_exit':
                edge = net.getEdge(terminal['edge_id'])
                lon, lat = net.convertXY2LonLat(*edge.getToNode().getCoord())
                writer.writerow([terminal['terminal_id'], terminal['edge_id'], lon, lat, 'PENDING_EVIDENCE'])
    # Change 6: exits against the GSI estimated inundation (18:00 view and union of all views).
    kml = [survey_root / 'outside' / 'kml' / name for name in cfg['outside_safety']['kml_sources']]
    hydraulic = research_root / HYDRAULIC
    exits, exit_summary = classify(read_csv(folder / 'boundary_positions.csv'), kml, hydraulic,
                                   cfg['outside_safety']['kinu_side_threshold_m'])
    write_classification(folder / cfg['outside_safety']['classification_file'], exits)
    exit_summary['source_sha256'] = {path.name: sha(path) for path in (*kml, hydraulic)}
    exit_summary['versions'] = write_exit_versions(folder, cfg['outside_safety'], exits, kml, hydraulic)
    # Evidence adopted 2026-12-12: tables derived from evidence/A-C with their source rows.
    graphs = read_json(folder / 'graphs.json')
    origins = read_csv(folder / 'origins.csv')
    quarantine = {row['edge_id']: row['reason'] for row in read_csv(folder / 'quarantined_edges.csv')}
    start_jst = parent_cfg['simulation']['start_jst']
    evidence_sources, feet, frozen_net, evidence_summary = write_tables(
        folder, survey_root, research_root, cfg, terminals, [row['origin_id'] for row in origins],
        graphs['passenger'], parent_cfg['simulation']['duration_sec'], hydraulic, start_jst, quarantine,
        sorted({row['edge_id'] for row in origins if row['edge_id']}))
    foot_net = research_root / cfg['outflow']['accepted_boundary_classification']['bridge_foot']['source_net']
    evidence = {'source_sha256': {name: sha(survey_root / name) for name in evidence_sources},
                'bridge_foot_source_net_sha256': sha(foot_net),
                'bridge_feet': [dict(terminal_id=f['terminal_id'], edge_id=f['edge_id'], bridge_edge_id=f['bridge_edge_id'],
                                     upstream_m=f['upstream_m']) for f in feet], **evidence_summary}
    # K2 (JD-20261212-v2-dwell-census-direction item 2): endpoints, count edges and routeSampler.
    if isinstance(cfg['background_routes'], dict):
        evidence['background'] = build_background(folder, frozen_net, research_root, survey_root, cfg,
                                                  graphs['passenger'], profiles, start_jst,
                                                  Path(toolchain).parent / 'tools', quarantine)
        # JD-20261213 item 5: ends closed at the start, per administrative closure version.
        evidence['background']['start_closures'] = start_closure_record(
            folder, list(cfg['administrative_closure_edges']['versions']))
    # Changes 4 and 7: population levels; the v1-rate control must reproduce the static parent first.
    control = control_reproduction(research_root, parent, static, parent_cfg, folder)
    # JD-20261213 items 1-3: Type3 per home level, census household size (version B), own non-owner rate.
    home = cfg['warning_home']
    type3 = type3_rates(survey_root / home['type3']['source'], home['type3']['rows'])
    hh_spec = home['households']
    sizes = household_size(survey_root / hh_spec['source'])
    # JD-20261213-v2-verify1 item 1: each origin uses the mean household size of its own census town
    # (version B table), mapped to towns by the method of hh_calc.py.
    # JD-20261213-v2-verify2 item 1: a census-redacted town takes the city-wide mean of the same table.
    fill_spec = hh_spec['redacted_town_fill']
    city = city_household_size(research_root / fill_spec['source'], fill_spec['key_code'],
                               fill_spec['households_column'], fill_spec['persons_column'])
    town_rows = origin_town_sizes(parent / 'origin_candidates.csv', survey_root / hh_spec['town_map']['shapefile'],
                                  survey_root / hh_spec['source'], hh_spec['town_map']['crs'], city['household_size'])
    write_csv(folder / 'origin_towns.csv', town_rows)
    size = {r['origin_id']: r['household_size'] or None for r in town_rows}
    targets = town_household_targets(survey_root / hh_spec['check_output'])
    with (parent / 'origin_candidates.csv').open(encoding='utf-8-sig', newline='') as stream:
        inside = {r['origin_id'] for r in csv.DictReader(stream) if r['in_hydraulic_domain'] == '1'}
    own = dict(all391=own_town_households(town_rows), dom151=own_town_households(town_rows, inside))
    if own != {key: targets[key] for key in own}:
        raise ValueError(f'Own-town households differ from hh_calc.py: {own} != {targets}')
    owners = home['non_owner_households']
    levels = {}
    for level, spec in home['levels'].items():
        levels[level] = build_level(research_root, parent, static, parent_cfg, type3[level],
                                    spec['type4_rate'], folder, f'pop_{level}_', size, owners['rate'])
        found = dict(all391=levels[level]['household_totals']['households'],
                     dom151=levels[level]['in_domain_households']['households'])
        # The domain has no redacted town, so its allocated households must still equal hh_calc.py.
        if found['dom151'] != targets['dom151']:
            raise ValueError(f'In-domain households differ from hh_calc.py: {found} != {targets}')
        check_crew_bound(levels[level]['in_domain_maximum_crew'], home['private_car_seats']['seats'])
        levels[level]['town_household_check'] = dict(found=found, own_town=own, hh_calc=targets)
    evidence['population'] = dict(type3=type3, household_sizes=sizes, household_size_used='per_origin_town',
                                  town_join=dict(Counter(r['join'] for r in town_rows)),
                                  secret_town_origins=[r['origin_id'] for r in town_rows
                                                       if r['size_source'] != 'own_town'],
                                  redacted_town_fill=dict(city, source=fill_spec['source'],
                                                          source_sha256=sha(research_root / fill_spec['source'])),
                                  non_owner_rate=owners['rate'], non_owner_range=owners['range'],
                                  source_sha256={name: sha(survey_root / name) for name in (
                                      home['type3']['source'], hh_spec['source'], hh_spec['script'],
                                      hh_spec['check_output'], hh_spec['town_map']['shapefile'])})
    counts = Counter(row['person_type'] for row in read_csv(folder / 'people.csv'))
    receipt = {
        'series_id': SERIES, 'status': 'PREPARED_OFFLINE', 'research_adoption_permitted': False,
        'legacy_input_basis': 'reconstructed_from_sha_bound_static_registration_and_fixed_parent',
        'static_manifest_sha256': sha(source_manifest), 'parameter_sha256': sha(CONFIG),
        'legacy_parameter_sha256': sha(ROOT / V1_CONFIG), 'toolchain_manifest_sha256': sha(toolchain),
        'depot_edge': read_json(depot_path)['depot_edge'], 'population_counts': dict(counts),
        'census_source_sha256': {name: sha(census / name) for name in ('kasyo08.csv', 'zkntrf08.csv', 'out.txt')},
        'counts': static['counts'], 'provenance': provenance, 'pending_evidence': pending_evidence(cfg),
        'population_control': control, 'population_levels': levels, 'exit_classification': exit_summary,
        'evidence': evidence,
        'artifacts': {path.name: sha(path) for path in sorted(folder.iterdir()) if path.is_file()},
        # Folders (routeSampler records): every file below them, by path relative to the folder.
        'artifact_dirs': {path.name: {sub.relative_to(path).as_posix(): sha(sub) for sub in sorted(path.rglob('*'))
                                      if sub.is_file()} for path in sorted(folder.iterdir()) if path.is_dir()},
    }
    write_json(folder / 'manifest.json', receipt)
    return receipt
