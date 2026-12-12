"""Build a new SHA-bound candidate from read-only v1 material."""
from collections import Counter
import csv
from pathlib import Path
import shutil

from scripts.jdrt_corrected_dynamic_inputs import (
    CONFIG as V1_CONFIG, ROOT, copied_files, merged_positions, read_json, verify_shas, write_json,
)
from scripts.jdrt_realtime_choice_inputs import read_csv, sha, write_csv
from scripts.jdrt_v2_outside import classify, sensitivity, write_classification, write_rows
from scripts.jdrt_v2_population import build_level, control_reproduction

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
    'background_routes': 'K2 センサス観測断面と境界間経路・配分',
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
    # Changes 4 and 7: population levels; the v1-rate control must reproduce the static parent first.
    control = control_reproduction(research_root, parent, static, parent_cfg, folder)
    levels = {}
    for level, spec in cfg['warning_home']['levels'].items():
        levels[level] = build_level(research_root, parent, static, parent_cfg, cfg['warning_home']['type3_rate'],
                                    spec['type4_rate'], folder, f'pop_{level}_')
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
        'artifacts': {path.name: sha(path) for path in sorted(folder.iterdir())},
    }
    write_json(folder / 'manifest.json', receipt)
    return receipt
