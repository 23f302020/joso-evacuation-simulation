"""Rebuild the v2 resident allocation at a new Type4 rate with the frozen S3 rules.

Type3 keeps the reference 15% allocation; Type4 is re-allocated at the registered elderly rate
by the same city-target / largest-remainder rule (`build_scenario_c_agent_types_for_rate`).
Household and vehicle counts keep the reference non-owner household rate, so the private-car
supply is identical to v1 and only crew composition changes. A control build at the v1 rates
must reproduce the registered static parent byte for byte before any new level is written.
"""
import ast
from collections import Counter, defaultdict
import csv
import math
from pathlib import Path
import tempfile
from typing import Any

from scripts.jdrt_choice_policy import hash_number, select_intents
from scripts.jdrt_realtime_choice_inputs import sha
from scripts.jdrt_v2_policy import combine_type4
from scripts.scenario_c_car_walk import (
    allocate_bounded_proportional, build_mode_ledger, build_scenario_c_agent_types_for_rate,
    read_ownership_scenarios, round_half_up,
)

RAW = '04_プログラム/data/population_mesh/5歳階級別人口250メッシュ_茨城/tblT001178Q08.txt'
OWNERSHIP = '04_プログラム/data/scenario_c/ownership_sensitivity_20260826.csv'
RULE_SOURCES = ('04_プログラム/scripts/scenario_c_routes.py', '04_プログラム/scripts/scenario_c_integrated.py')
TABLES = ('population_types', 'households', 'city_vehicle_assignments', 'occupancy_ledger', 'people')
TYPE_COLUMNS = (('type1', 'type1_car_non_elderly_pop'), ('type2', 'type2_car_elderly_pop'),
                ('type3', 'type3_no_car_non_elderly_pop'), ('type4', 'type4_no_car_elderly_pop'))


def write_rows(path, rows):
    """Same writer as the frozen static builder (first-row header, LF)."""
    if not rows:
        raise ValueError(f'No rows to write: {path.name}')
    with path.open('x', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)


def load_rules(research_root, static_sources):
    """Execute only the four frozen allocation functions, as the static builder does."""
    for name in RULE_SOURCES:
        if sha(research_root / name) != static_sources[name]:
            raise ValueError('Frozen allocation rule source changed: ' + name)
    trees = [ast.parse((research_root / name).read_bytes()) for name in RULE_SOURCES]
    names = {'allocate_households', 'car_people_by_origin', 'rebalance_vehicle_counts', 'build_occupancy_ledger'}
    nodes = [node for tree in trees for node in tree.body
             if isinstance(node, ast.FunctionDef) and node.name in names]
    if {node.name for node in nodes} != names:
        raise ValueError('Frozen allocation rules are incomplete')
    household = next(node.value for node in trees[0].body if isinstance(node, ast.Assign)
                     and any(isinstance(t, ast.Name) and t.id == 'HOUSEHOLD_SIZE' for t in node.targets))
    namespace = dict(Any=Any, Counter=Counter, defaultdict=defaultdict, math=math,
                     allocate_bounded_proportional=allocate_bounded_proportional,
                     round_half_up=round_half_up, HOUSEHOLD_SIZE=ast.literal_eval(household))
    exec(compile(ast.Module(body=nodes, type_ignores=[]), 'frozen_allocation_rules', 'exec'), namespace)
    return namespace


def mode_records(rows, occupancy, selected, included):
    by_person = {row['person_id']: row['vehicle_id'] for row in occupancy}
    return [dict(person_id='b_' + r['person_id'], source_person_id=r['person_id'], origin_id=r['origin_id'],
                 KEY_CODE=r['KEY_CODE'], person_type=r['person_type'], base_mode=r['assigned_mode'],
                 vehicle_id=by_person.get(r['person_id'], ''),
                 selection_reason='inside_hydraulic_domain' if included else 'origin_outside_hydraulic_domain')
            for r in rows if (r['KEY_CODE'] in selected) == included]


def realizations(selected, seeds, demand_levels, ready_interval):
    low, high = ready_interval
    output = {}
    for key in seeds:
        masks = {k: select_intents(selected, key, v['fraction']) for k, v in demand_levels.items()}
        output[key] = [{**r, 'ready_sec': low + hash_number(key, r['vehicle_id'] or r['person_id'], 'ready') % (high - low + 1),
                        **{'intent_' + level: r['person_id'] in mask for level, mask in masks.items()}}
                       for r in sorted(selected, key=lambda row: row['person_id'])]
    return output


def allocate(research_root, parent, static, type3_rate, type4_rate, scratch):
    scenario, = [r for r in read_ownership_scenarios(research_root / OWNERSHIP)
                 if r['scenario_id'] == static['population_assumption']['scenario_id']]
    if scenario != static['population_assumption']:
        raise ValueError('Ownership reference scenario differs from the static registration')
    raw, origins = research_root / RAW, parent / 'origin_candidates.csv'
    if sha(raw) != static['source_sha256'][RAW] or sha(research_root / OWNERSHIP) != static['source_sha256'][OWNERSHIP]:
        raise ValueError('Population source changed')
    base, diagnostics = build_scenario_c_agent_types_for_rate(
        population_mesh_path=raw, agent_origins_path=origins, scenario=dict(scenario, non_car_rate=type3_rate))
    attributes = base
    if type4_rate != type3_rate:
        elderly, _ = build_scenario_c_agent_types_for_rate(
            population_mesh_path=raw, agent_origins_path=origins, scenario=dict(scenario, non_car_rate=type4_rate))
        attributes = [dict(row, type4_rate=type4_rate) for row in combine_type4(base, elderly)]
    rules = load_rules(research_root, static['source_sha256'])
    attributes_file = scratch / 'attributes.csv'
    write_rows(attributes_file, attributes)
    people, _ = build_mode_ledger(attributes_file)
    # Households and vehicle supply keep the reference non-owner household rate (= Type3 rate).
    households, _ = rules['allocate_households'](attributes, type3_rate)
    counts, adjustments = rules['rebalance_vehicle_counts'](
        scenario['scenario_id'], rules['car_people_by_origin'](people),
        Counter({r['origin_id']: r['car_households'] for r in households}))
    vehicles = [{'origin_id': origin, 'vehicle_id': f'scen_c_{origin}_{i:04d}'}
                for origin in sorted(counts) for i in range(1, counts[origin] + 1)]
    occupancy = rules['build_occupancy_ledger'](scenario['scenario_id'], people, vehicles)
    with origins.open(encoding='utf-8-sig', newline='') as stream:
        inside = {r['KEY_CODE'] for r in csv.DictReader(stream) if r['in_hydraulic_domain'] == '1'}
    selected = mode_records(people, occupancy, inside, True)
    return dict(population_types=attributes, households=households, city_vehicle_assignments=vehicles,
                occupancy_ledger=occupancy, people=selected, adjustments=adjustments)


def build_level(research_root, parent, static, parent_cfg, type3_rate, type4_rate, folder, prefix):
    """Write one population level; return counts and SHA of the written tables."""
    with tempfile.TemporaryDirectory(prefix='jdrt_v2_population_') as temp:
        result = allocate(research_root, parent, static, type3_rate, type4_rate, Path(temp))
    paths = {}
    for table in TABLES:
        paths[table + '.csv'] = folder / f'{prefix}{table}.csv'
        write_rows(paths[table + '.csv'], result[table])
    for seed, rows in realizations(result['people'], parent_cfg['seeds'], parent_cfg['demand_levels'],
                                   parent_cfg['population']['ready_interval_sec']).items():
        name = f'common_realization_seed{seed}.csv'
        paths[name] = folder / (prefix + name)
        write_rows(paths[name], rows)
    crews = Counter(r['vehicle_id'] for r in result['occupancy_ledger'])
    city = Counter()
    for row in result['population_types']:
        for person_type, column in TYPE_COLUMNS:
            city[person_type] += int(row[column])
    return dict(type3_rate=type3_rate, type4_rate=type4_rate, city_counts=dict(sorted(city.items())),
                city_elderly=city['type2'] + city['type4'],
                in_domain_counts=dict(sorted(Counter(r['person_type'] for r in result['people']).items())),
                city_private_vehicles=len(result['city_vehicle_assignments']),
                in_domain_private_vehicles=len({r['vehicle_id'] for r in result['people'] if r['vehicle_id']}),
                maximum_crew=max(crews.values()), vehicle_adjustments=result['adjustments'],
                sha256={name: sha(path) for name, path in paths.items()})


def control_reproduction(research_root, parent, static, parent_cfg, folder):
    """Build at the v1 rates and compare every table with the registered static parent, then discard."""
    rate = static['population_assumption']['non_car_rate']
    receipt = build_level(research_root, parent, static, parent_cfg, rate, rate, folder, 'control_')
    equal = {name: digest == static['artifacts'][name] for name, digest in receipt['sha256'].items()}
    for name in receipt['sha256']:
        (folder / ('control_' + name)).unlink()
    if not all(equal.values()):
        raise ValueError(f'Control allocation does not reproduce the static parent: {equal}')
    return dict(rate=rate, byte_equal=equal, in_domain_counts=receipt['in_domain_counts'],
                maximum_crew=receipt['maximum_crew'])
