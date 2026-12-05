"""Build isolated Joso coordinate-corrected static inputs. No simulator entry points."""
import argparse
import ast
from collections import Counter, defaultdict
import csv
import hashlib
import json
import math
from pathlib import Path
import runpy
import sys
import tempfile
from typing import Any

from jdrt_choice_policy import hash_number, select_intents
from scenario_c_car_walk import (
    TYPE_SPECS, allocate_bounded_proportional, build_mode_ledger, build_scenario_c_agent_types_for_rate,
    read_ownership_scenarios, round_half_up,
)

ROOT = Path(__file__).resolve().parents[2]
PROGRAM = ROOT / '04_プログラム'
REGION = PROGRAM / 'output/sumo/regions/08211'
EXP = REGION / 'experiments'
AUDITS = ROOT / '02_情報調査/交通・地域'
POP_AUDIT = AUDITS / '座標影響照合_20261129'
ROUTE_AUDIT = AUDITS / 'JDRT_座標と経路影響照合_20261129'
OLD_C = EXP / 'scenario_c/inputs/ownership_sensitivity_20260826/non_car_15pct'
OLD_OCC = EXP / 'scenario_c/preflight_20260810/non_car_15pct/car_occupancy_ledger.csv'
OLD_ORIGINS = REGION / 'derived/agent_origins_10pct.csv'
RAW = PROGRAM / 'data/population_mesh/5歳階級別人口250メッシュ_茨城/tblT001178Q08.txt'
OWNERSHIP = PROGRAM / 'data/scenario_c/ownership_sensitivity_20260826.csv'
ACTIVE = PROGRAM / 'config/jdrt_realtime_choice_v1.json'
REPORT = ROOT / '06_研究結果/jdrt/goal_20261017/v7_registration_preparation_20261129/registration_receipt.json'
PREFIX = 'jdrt_corrected_coordinates_static_'
FIXED = ('bounded.net.xml', 'graphs.json', 'hazard.csv', 'terminals.csv',
         'keep_edges.txt', 'quarantined_edges.csv', 'road_samples.npz')


def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def read(path, encoding='utf-8-sig'):
    with path.open(encoding=encoding,newline='') as stream:
        return list(csv.DictReader(stream))


def write(path, rows):
    if not rows:
        raise ValueError(f'No rows to write: {path.name}')
    with path.open('x',encoding='utf-8',newline='') as stream:
        w = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator='\n')
        w.writeheader()
        w.writerows(rows)


def as_json(path, obj):
    with path.open('x',encoding='utf-8',newline='\n') as stream:
        json.dump(obj,stream,ensure_ascii=False,indent=2,allow_nan=False)
        stream.write('\n')


def json_data(path):
    return json.loads(path.read_bytes())


def load_rules():
    routes = ast.parse((PROGRAM/'scripts/scenario_c_routes.py').read_bytes())
    integrated = ast.parse((PROGRAM/'scripts/scenario_c_integrated.py').read_bytes())
    names = {'allocate_households','car_people_by_origin','rebalance_vehicle_counts','build_occupancy_ledger'}
    nodes = [node for tree in (routes,integrated) for node in tree.body
             if isinstance(node,ast.FunctionDef) and node.name in names]
    household = next(node.value for node in routes.body if isinstance(node,ast.Assign)
                     and any(isinstance(t,ast.Name) and t.id=='HOUSEHOLD_SIZE' for t in node.targets))
    ns = dict(Any=Any, Counter=Counter, defaultdict=defaultdict, math=math,
              allocate_bounded_proportional=allocate_bounded_proportional, round_half_up=round_half_up,
              HOUSEHOLD_SIZE=ast.literal_eval(household))
    exec(compile(ast.Module(body=nodes,type_ignores=[]), 'frozen_allocation_rules','exec'),ns)
    return ns


def allocate(scratch, origins_file, scenario, rules, corrected):
    attributes, diagnostics = build_scenario_c_agent_types_for_rate(
        population_mesh_path=RAW, agent_origins_path=origins_file, scenario=scenario)
    attributes_file = scratch / ('new_attributes.csv' if corrected else 'old_attributes.csv')
    write(attributes_file,attributes)
    people,_ = build_mode_ledger(attributes_file)
    households, _ = rules['allocate_households'](attributes, scenario['non_car_rate'])
    counts, adjustments = rules['rebalance_vehicle_counts'](
        scenario['scenario_id'],rules['car_people_by_origin'](people),
        Counter({r['origin_id']:r['car_households'] for r in households}))
    vehicles = [{'origin_id':origin, 'vehicle_id':f'scen_c_{origin}_{i:04d}'}
                for origin in sorted(counts) for i in range(1,counts[origin]+1)]
    occupancy = rules['build_occupancy_ledger'](scenario['scenario_id'],people,vehicles)
    return attributes,people,households,vehicles,occupancy,adjustments,diagnostics


def reproduce(scratch):
    results = {}
    for directory, filename, outputs in (
        (POP_AUDIT,'audit_static_impact.py',('results.json','mesh_changes.csv','initial_reachability.csv')),
        (ROUTE_AUDIT,'compare_routes.py',('routes_comparison.csv',)),
    ):
        location = scratch / filename
        location.write_bytes((directory/filename).read_bytes())
        # Keep previous audit files read-only, and copy the original scripts into sibling scratch dirs.
        # Audit scripts use their containing folder for output and the same project-relative depth.
        results[directory.name] = runpy.run_path(str(location))
        for item in outputs:
            generated = scratch/item
            if filename == 'audit_static_impact.py':
                assert sha(generated) == sha(directory/item), item
            else:
                assert read(generated) == read(directory/item), item
            generated.rename(scratch/(filename.removesuffix('.py')+'_'+item))
        if filename == 'compare_routes.py':
            (scratch/'results.json').rename(scratch/'compare_routes_results.json')
    return results


def mode_records(rows, occupancy, selected, included):
    by_person = {row['person_id']:row['vehicle_id'] for row in occupancy}
    return [dict(person_id='b_'+r['person_id'],source_person_id=r['person_id'],origin_id=r['origin_id'],
                 KEY_CODE=r['KEY_CODE'],person_type=r['person_type'],base_mode=r['assigned_mode'],
                 vehicle_id=by_person.get(r['person_id'],''),
                 selection_reason='inside_hydraulic_domain' if included else 'origin_outside_hydraulic_domain')
            for r in rows if (r['KEY_CODE'] in selected) == included]


def build(output):
    config = json_data(ACTIVE)
    v7 = ROOT/config['workspace']/config['input_directory']
    protected = {ACTIVE:sha(ACTIVE), REPORT:sha(REPORT)}
    v7_present = v7.exists()
    if v7_present:
        protected.update({p:sha(p) for p in v7.rglob('*') if p.is_file()})
    sources = [RAW, OWNERSHIP, OLD_ORIGINS, OLD_OCC, OLD_C/'scenario_c_agent_types.csv',
               OLD_C/'scenario_c_mode_ledger.csv', POP_AUDIT/'audit_static_impact.py',
               ROUTE_AUDIT/'compare_routes.py', ROUTE_AUDIT/'routes_comparison.csv', PROGRAM/'scripts/scenario_c_routes.py',
               PROGRAM/'scripts/scenario_c_integrated.py', PROGRAM/'scripts/scenario_c_car_walk.py', Path(__file__)]
    hashes = {p:sha(p) for p in sources}
    assert config['registration_id'].startswith('choice_nopedjam_v7_')
    scenario, = [r for r in read_ownership_scenarios(OWNERSHIP)
                 if r['scenario_id'] == 'non_car_15pct']
    rules = load_rules()
    assert not output.exists()
    # Project-relative depth is the same as the original two audits.
    with tempfile.TemporaryDirectory(prefix='jdrt_coordinate_audit_',dir=AUDITS) as temp:
        scratch = Path(temp)
        all_audits = reproduce(scratch)
        route = all_audits[ROUTE_AUDIT.name]
        pop = all_audits[POP_AUDIT.name]
        old_set, new_set = set(route['old']),route['sets']['boundary_full']
        city_set = pop['keysets']['city'][1]
        old_alloc = allocate(scratch,OLD_ORIGINS,scenario,rules,False)
        old_types,old_people,_,_,old_occ,_,_ = old_alloc
        fields = ['total_pop','elderly_pop',*(spec['column'] for spec in TYPE_SPECS.values())]
        saved_types = {r['KEY_CODE']: [int(r[k]) for k in fields]
                       for r in read(OLD_C/'scenario_c_agent_types.csv')}
        assert {r['KEY_CODE']:[int(r[k]) for k in fields] for r in old_types} == saved_types
        assert old_people == read(OLD_C/'scenario_c_mode_ledger.csv')
        saved_occ = {(r['person_id'],r['vehicle_id']) for r in read(OLD_OCC)}
        assert {(r['person_id'],r['vehicle_id']) for r in old_occ} == saved_occ
        old_cap = max(Counter(vehicle for _,vehicle in saved_occ).values())
        print(f'OLD_REPRODUCED {len(old_set)} origins, {len(old_people)} city people, {len(old_occ)} occupancy rows', flush=True)

        raw = {r['KEY_CODE']:r for r in read(RAW,'cp932') if r['KEY_CODE']}
        crosswalk = []
        for key in sorted(city_set | set(route['old_by_key'])):
            lon,lat = route['center'](key)
            crosswalk.append(dict(KEY_CODE=key,old_origin_id=route['old_by_key'].get(key,{}).get('origin_id',''),
                                  new_origin_id='mesh_'+key if key in city_set else '',
                                  old_selected=int(key in old_set),new_selected=int(key in new_set),
                                  city_selected=int(key in city_set),
                                  change='retained' if key in old_set & new_set else 'added' if key in new_set
                                         else 'removed' if key in old_set else 'outside_both',
                                  lon=lon,lat=lat))
        candidates = []
        for row in crosswalk:
            key = row['KEY_CODE']
            if key not in city_set: continue
            value = raw[key]['T001178001']
            if not value.isdigit(): raise ValueError(f'Unresolved census total: {key}')
            candidates.append(dict(origin_id=row['new_origin_id'],KEY_CODE=key,lon=row['lon'],lat=row['lat'],
                                   total_pop=int(value),in_hydraulic_domain=int(key in new_set),
                                   selection_reason='inside_hydraulic_domain' if key in new_set else 'origin_outside_hydraulic_domain'))
        write(scratch/'new_origins.csv',candidates)
        attributes,people,households,vehicles,occ,adjustments,diagnostics = allocate(
            scratch,scratch/'new_origins.csv',scenario,rules,True)
        assert max(Counter(r['vehicle_id'] for r in occ).values()) <= old_cap
        selected = mode_records(people,occ,new_set,True)
        excluded = mode_records(people,occ,new_set,False)
        # Select the fixed v5 network, but qualify every new artifact as provisional static input.
        snap, positions, paths = [], [], {'D0':[],'D1':[]}
        compare = []
        for key in sorted(new_set):
            new_id = 'mesh_'+key
            source = route['new'][key]
            edge, distance = source['edge_id'],source['snap_m']
            cp,wp = source['pos'] or ('','')
            snap.append(dict(origin_id=new_id,KEY_CODE=key,edge_id=edge,snap_m=distance,
                             status='mapped' if edge else 'no_origin_connection'))
            ep = route['net'].getEdge(edge) if edge else None
            lanes = {mode:next(l.getID() for l in ep.getLanes() if l.allows(mode)) if ep else ''
                     for mode in ('passenger','pedestrian')}
            positions.append(dict(origin_id=new_id,edge_id=edge,car_lane_id=lanes['passenger'],
                                  pedestrian_lane_id=lanes['pedestrian'],car_pos_m=cp,pedestrian_pos_m=wp))
            for policy in paths:
                dest = route['new_policies'][policy][key]
                result = route['new_out'][policy][key]
                terminal, tid = '',dest['terminal_id']
                car, walk = [],[]
                if tid:
                    terminal = route['by_terminal'][tid]['edge_id']
                    terminal_pos = route['reference_positions']['terminal',tid]
                    car,_ = route['car_route'](route['initial']['passenger'],edge,terminal,cp,float(terminal_pos['car_pos_m']))
                    walk,_ = route['walk_route'](route['topology'],edge,terminal,wp,float(terminal_pos['pedestrian_pos_m']))
                assert bool(car)==result['car_route'] and bool(walk)==result['walk_route']
                paths[policy].append(dict(origin_id=new_id,KEY_CODE=key,edge_id=edge,terminal_id=tid,
                    terminal_kind=result['terminal_kind'],terminal_edge_id=terminal,
                    car_route=json.dumps(car),walk_route=json.dumps(walk),
                    car_status='route' if car else 'no_origin_connection' if not edge else 'no_route',
                    walk_status='route' if walk else 'no_origin_connection' if not edge else 'no_route',
                    car_free_sec=result['car_free_sec'],walk_length_estimate_m=result['walk_m'],
                    walk_within_limit_estimate=int(result['walk_3000m_estimate'])))
                if key in old_set:
                    a,b = route['old_out'][policy][key],result
                    compare.append(dict(KEY_CODE=key,policy=policy,old_people=route['boundary_people'][key],
                        old_edge=a['edge'],corrected_edge=b['edge'],old_terminal=a['terminal'],
                        corrected_terminal=b['terminal'],old_car=int(a['car_route']),corrected_car=int(b['car_route']),
                        old_walk=int(a['walk_route']),corrected_walk=int(b['walk_route'])))

        output.mkdir(parents=True,exist_ok=False)
        for name, rows in {
            'origin_candidates.csv':candidates,'mesh_crosswalk.csv':crosswalk,'population_types.csv':attributes,
            'people.csv':selected,'excluded_people.csv':excluded,'city_vehicle_assignments.csv':vehicles,
            'terminal_positions.csv':[r for (kind, _),r in route['reference_positions'].items() if kind=='terminal'],
            'occupancy_ledger.csv':occ,'households.csv':households,'origins.csv':snap,'place_positions.csv':positions,
            'destinations_fixed_reference.csv':paths['D0'],'destinations_facility_first.csv':paths['D1'],
            'common_mesh_comparison.csv':compare,
        }.items(): write(output/name,rows)
        as_json(output/'allocation_audit.json',dict(diagnostics=diagnostics,vehicle_adjustments=adjustments,
                 observed_old_max_occupancy=old_cap))
        fixed = {name:sha(route['CHOICE']/name) for name in FIXED}
        for key in config['seeds']:
            masks = {k:select_intents(selected,key,v['fraction']) for k,v in config['demand_levels'].items()}
            low,high = config['population']['ready_interval_sec']
            realization = [{**r, 'ready_sec':low + hash_number(key,r['vehicle_id'] or r['person_id'],'ready')%(high-low+1),
                            **{'intent_'+level:r['person_id'] in mask for level,mask in masks.items()}}
                           for r in sorted(selected,key=lambda row:row['person_id'])]
            write(output/f'common_realization_seed{key}.csv',realization)

        all_sources = {p.relative_to(ROOT).as_posix():value for p,value in (hashes | protected).items()}
        for stage in (pop['summary']['source_hashes'],route['summary']['sources_sha256']):
            for path,value in stage.items():
                all_sources[Path(path).as_posix()] = value
        assert all(sha(ROOT/name)==value for name,value in all_sources.items())
        assert v7.exists()==v7_present
        as_json(output/'manifest.json',dict(protocol='jdrt_corrected_coordinates_static_v1',status='PROVISIONAL_STATIC_INPUT',
            technical_ready=False,research_adoption_permitted=False,source_sha256=all_sources,
            artifacts={p.name:sha(p) for p in sorted(output.iterdir())},fixed_artifacts=fixed,
            fixed_reference=str(route['CHOICE'].relative_to(ROOT).as_posix()),
            source_registration=config['registration_id'],population_assumption=scenario,old_control=route['summary']['old_snap_matches'],
            counts={'origins':len(snap),'people':len(selected),'excluded_people':len(excluded),
                    'assigned_vehicles':len({r['vehicle_id'] for r in selected if r['vehicle_id']})}))
        print(f'NEW_PROVISIONAL {len(snap)} origins, {len(selected)} people. No simulator invoked.',flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('name',help='Unique static-input folder suffix')
    args = parser.parse_args()
    if not args.name.isascii() or not args.name.replace('_','').isalnum():
        parser.error('Use an ASCII alphanumeric suffix with optional underscores.')
    def stop_external_processes(event, args):
        if event in ('subprocess.Popen','os.system','os.startfile','os.startfile/2'):
            raise RuntimeError('No external process execution in the static builder')
    sys.addaudithook(stop_external_processes)
    build(EXP/(PREFIX+args.name))


if __name__=='__main__':
    main()
