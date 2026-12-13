"""Rebuild the v2 resident allocation at a new Type4 rate with the frozen S3 rules.

Type3 and Type4 are allocated at the rates of the home level by the same city-target /
largest-remainder rule (`build_scenario_c_agent_types_for_rate`). Households use the census
household size and the non-owner household rate given as their own arguments (JD-20261213);
one car per car-owning household. A control build at the v1 rates (2.3, 15%) must reproduce the
registered static parent byte for byte before any new level is written.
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


def load_rules(research_root, static_sources, household_size=None):
    """Execute only the four frozen allocation functions, as the static builder does.

    `household_size` replaces the frozen HOUSEHOLD_SIZE (2.3) for v2 levels; None keeps it.
    """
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
                     round_half_up=round_half_up,
                     HOUSEHOLD_SIZE=ast.literal_eval(household) if household_size is None else household_size)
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


def allocate(research_root, parent, static, type3_rate, type4_rate, scratch, household_size=None,
             non_owner_rate=None):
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
    per_origin = isinstance(household_size, dict)
    rules = load_rules(research_root, static['source_sha256'], None if per_origin else household_size)
    attributes_file = scratch / 'attributes.csv'
    write_rows(attributes_file, attributes)
    people, _ = build_mode_ledger(attributes_file)
    # Households and vehicle supply: the non-owner household rate is its own argument (JD-20261213 item 3);
    # None keeps the reference rule (= Type3 rate) for the v1 control. One car per car-owning household.
    # JD-20261213-v2-verify1 item 1: a dict gives each origin its own census-town household size.
    rate = type3_rate if non_owner_rate is None else non_owner_rate
    households, household_totals = (allocate_households_by_town(attributes, rate, household_size) if per_origin
                                    else rules['allocate_households'](attributes, rate))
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
                occupancy_ledger=occupancy, people=selected, adjustments=adjustments,
                household_totals=household_totals)


def build_level(research_root, parent, static, parent_cfg, type3_rate, type4_rate, folder, prefix,
                household_size=None, non_owner_rate=None):
    """Write one population level; return counts and SHA of the written tables."""
    with tempfile.TemporaryDirectory(prefix='jdrt_v2_population_') as temp:
        result = allocate(research_root, parent, static, type3_rate, type4_rate, Path(temp),
                          household_size, non_owner_rate)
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
    domain_crews = Counter(r['vehicle_id'] for r in result['people'] if r['vehicle_id'])
    city = Counter()
    for row in result['population_types']:
        for person_type, column in TYPE_COLUMNS:
            city[person_type] += int(row[column])
    return dict(type3_rate=type3_rate, type4_rate=type4_rate, city_counts=dict(sorted(city.items())),
                city_elderly=city['type2'] + city['type4'],
                in_domain_counts=dict(sorted(Counter(r['person_type'] for r in result['people']).items())),
                city_private_vehicles=len(result['city_vehicle_assignments']),
                in_domain_private_vehicles=len({r['vehicle_id'] for r in result['people'] if r['vehicle_id']}),
                household_size='per_origin_town' if isinstance(household_size, dict) else household_size,
                non_owner_rate=non_owner_rate,
                in_domain_households=domain_households(result['households'], parent),
                household_totals=result['household_totals'],
                maximum_crew=max(crews.values()), mean_crew=round(sum(crews.values()) / len(crews), 4),
                crew_histogram={str(k): v for k, v in sorted(Counter(crews.values()).items())},
                in_domain_maximum_crew=max(domain_crews.values()),
                in_domain_mean_crew=round(sum(domain_crews.values()) / len(domain_crews), 4),
                vehicle_adjustments=result['adjustments'],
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


def type3_rates(path, rows):
    """Type3 share per home level from the D table (column 'Type3', e.g. '0.0837 (8.37%)')."""
    header, found = None, {}
    for line in Path(path).read_text(encoding='utf-8').splitlines():
        cells = [c.strip() for c in line.strip().strip('|').split('|')]
        if line.startswith('|') and 'Type3' in cells:
            header = cells
        elif line.startswith('|') and header and cells[0] in rows.values():
            found[cells[0]] = float(cells[header.index('Type3')].split()[0])
    missing = set(rows.values()) - set(found)
    if missing:
        raise ValueError(f'Type3 rows missing in {path}: {sorted(missing)}')
    return {level: found[label] for level, label in rows.items()}


def household_size(path):
    """Mean general-household size of the towns the origins touch (E/households, hh_calc.py).

    Version B apportions each town by origin population / town population (share, capped at 1);
    version A uses whole towns. Towns without a census row (empty hh) are skipped, as in hh_calc.py.
    """
    with Path(path).open(encoding='utf-8-sig', newline='') as stream:
        rows = [r for r in csv.DictReader(stream) if r['hh'] not in ('', 'nan')]
    hh_a = sum(float(r['hh']) for r in rows)
    persons_a = sum(float(r['persons']) for r in rows)
    hh_b = sum(float(r['hh']) * float(r['share']) for r in rows)
    persons_b = sum(float(r['persons']) * float(r['share']) for r in rows)
    return dict(towns=len(rows), version_b=persons_b / hh_b, version_a=persons_a / hh_a,
                households_b=hh_b, persons_b=persons_b, households_a=hh_a, persons_a=persons_a)


def allocate_households_by_town(agent_rows, non_car_rate, sizes):
    """The frozen household rule with each origin's own town household size (JD-20261213-v2-verify1 item 1).

    As `allocate_households` (scenario_c_routes.py), except that the household total and its split use
    population / town size per origin instead of population / one size. An origin whose town has no
    census row (size None) counts no household, as in hh_calc.py. Non-owner households are a share of
    households, so they are split by each origin's households (the frozen rule splits by population,
    which with unequal town sizes gives the domain 3.6% instead of the decided 3.9%).
    """
    populations = [int(row['total_pop']) for row in agent_rows]
    weights = [pop / sizes[row['origin_id']] if sizes[row['origin_id']] else 0.
               for pop, row in zip(populations, agent_rows)]
    total_households = round_half_up(sum(weights))
    households = allocate_bounded_proportional(weights, total_households, populations)
    non_owner_total = round_half_up(total_households * non_car_rate)
    non_owner = allocate_bounded_proportional(households, non_owner_total, households)
    rows = [{'origin_id': row['origin_id'], 'KEY_CODE': str(row['KEY_CODE']).zfill(10), 'total_pop': pop,
             'households': all_households, 'non_owner_households': no_car, 'car_households': all_households - no_car}
            for row, pop, all_households, no_car in zip(agent_rows, populations, households, non_owner)]
    return rows, {'population': sum(populations), 'households': total_households,
                  'non_owner_households': non_owner_total, 'car_households': total_households - non_owner_total}


def domain_households(households, parent):
    """Households, non-owner households and cars of the origins inside the hydraulic domain."""
    with (Path(parent) / 'origin_candidates.csv').open(encoding='utf-8-sig', newline='') as stream:
        inside = {r['origin_id'] for r in csv.DictReader(stream) if r['in_hydraulic_domain'] == '1'}
    rows = [r for r in households if r['origin_id'] in inside]
    return {key: sum(r[key] for r in rows) for key in ('households', 'non_owner_households', 'car_households')}


def origin_town_sizes(origins_csv, shapefile, towns_csv, crs, redacted_fill=None):
    """Origin -> census town and its mean general-household size, by the method of hh_calc.py.

    The origin point (lon/lat) is joined to the town polygon containing it; origins outside every polygon
    (boundary gaps, rivers) go to the nearest town (first on ties, as drop_duplicates in hh_calc.py).
    The size is the town's general-household persons / general households from towns_csv (hh_calc.py
    output). A town whose census values are redacted has no own size: it gets `redacted_fill` (the
    city-wide mean, JD-20261213-v2-verify2 item 1) or None when no fill is given. The per-town origin counts
    and populations must equal the n_origin / origin_pop columns of towns_csv, so the mapping is the one
    hh_calc.py used.
    """
    import geopandas as gpd
    import pandas as pd
    candidates = pd.read_csv(origins_csv, dtype={'KEY_CODE': str})
    towns = gpd.read_file(shapefile, encoding='cp932')[['KEY_CODE', 'geometry']].rename(
        columns={'KEY_CODE': 'TOWN'}).to_crs(crs)
    points = gpd.GeoDataFrame(candidates[['origin_id', 'total_pop']],
                              geometry=gpd.points_from_xy(candidates.lon, candidates.lat), crs=4326).to_crs(crs)
    within = gpd.sjoin(points, towns, how='left', predicate='within')
    if within.origin_id.duplicated().any():
        raise ValueError('An origin lies inside more than one town polygon')
    method = {o: 'within' for o in within.loc[within.TOWN.notna(), 'origin_id']}
    town = dict(zip(within.origin_id, within.TOWN))
    distance = dict.fromkeys(method, 0.)
    outside = within.TOWN.isna()
    if outside.any():
        nearest = gpd.sjoin_nearest(points.loc[outside.values, ['origin_id', 'geometry']], towns,
                                    distance_col='d').drop_duplicates('origin_id')
        for row in nearest.itertuples():
            town[row.origin_id], method[row.origin_id], distance[row.origin_id] = row.TOWN, 'nearest', float(row.d)
    with Path(towns_csv).open(encoding='utf-8-sig', newline='') as stream:
        table = {r['TOWN']: r for r in csv.DictReader(stream)}
    population = dict(zip(candidates.origin_id, candidates.total_pop))
    counted = defaultdict(lambda: [0, 0])
    for origin, key in town.items():
        counted[key][0] += 1
        counted[key][1] += int(population[origin])
    if {k: tuple(v) for k, v in counted.items()} != {
            k: (int(r['n_origin']), int(r['origin_pop'])) for k, r in table.items()}:
        raise ValueError('Origin-town mapping differs from the hh_calc.py town table')
    rows = []
    for origin in candidates.origin_id:
        r = table[town[origin]]
        secret = r['hh'] in ('', 'nan')
        own = '' if secret else float(r['persons']) / float(r['hh'])
        rows.append(dict(origin_id=origin, TOWN=town[origin], total_pop=int(population[origin]),
                         join=method[origin], distance_m=round(distance[origin], 3),
                         town_households='' if secret else r['hh'], town_persons='' if secret else r['persons'],
                         household_size=(redacted_fill if secret and redacted_fill else own),
                         size_source='city_mean_for_redacted_town' if secret and redacted_fill
                         else 'redacted_no_size' if secret else 'own_town'))
    return rows


def city_household_size(path, key_code, households_column, persons_column):
    """City-wide general-household persons / households from the census table (cp932, second row labels)."""
    with Path(path).open(encoding='cp932', newline='') as stream:
        reader = csv.DictReader(stream)
        next(reader)
        rows = [r for r in reader if r['KEY_CODE'] == key_code]
    if len(rows) != 1:
        raise ValueError(f'Census table has {len(rows)} rows for {key_code}')
    households, persons = int(rows[0][households_column]), int(rows[0][persons_column])
    return dict(key_code=key_code, households=households, persons=persons, household_size=persons / households)


def own_town_households(town_rows, inside=None):
    """Households of the origins with their own town size, rounded as in hh_calc.py ('確認用').

    This is the figure hh_calc.py checks; origins filled with the city mean are left out of it.
    """
    return round_half_up(sum(r['total_pop'] / r['household_size'] for r in town_rows
                             if r['size_source'] == 'own_town' and (inside is None or r['origin_id'] in inside)))


def check_crew_bound(maximum_crew, seats):
    """A private car carries at most `seats` persons (JD-20261213-v2-verify2 item 3)."""
    if maximum_crew > seats:
        raise ValueError(f'In-domain private car crew {maximum_crew} exceeds {seats} seats')
    return maximum_crew


def town_household_targets(path):
    """The per-origin household checks printed by hh_calc.py ('確認用'), per area section."""
    targets, area = {}, None
    for line in Path(path).read_text(encoding='utf-8').splitlines():
        if line.startswith('===== ') and ':' in line:
            area = line.split()[1].rstrip(':')
        elif '確認用' in line and area:
            targets[area] = int(line.rsplit(' ', 1)[1].replace(',', ''))
    return targets


def check_rebuild(path, area, size_label, rate, totals):
    """The allocation must reproduce the evidence row of cars_rebuild.csv (same rule, same totals)."""
    with Path(path).open(encoding='utf-8-sig', newline='') as stream:
        row, = [r for r in csv.DictReader(stream) if r['area'] == area and r['size_label'] == size_label
                and abs(float(r['nonowner_rate']) - rate) < 1e-9]
    expected = dict(households=int(row['households']), non_owner_households=int(row['nonowner']),
                    car_households=int(row['cars']))
    actual = {k: totals[k] for k in expected}
    if actual != expected:
        raise ValueError(f'Household rebuild differs from {path}: {actual} != {expected}')
    return expected