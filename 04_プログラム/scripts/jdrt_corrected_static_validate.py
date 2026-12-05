"""Verify provisional coordinate inputs against immutable sources. No simulator calls."""
import argparse
from collections import Counter, defaultdict
from decimal import Decimal, ROUND_HALF_UP
from fractions import Fraction
import hashlib
import json
import math
from pathlib import Path
import sys

import networkx as nx
import numpy as np
from pyproj import Transformer
from shapely import box, intersects, points, covers, distance, union_all, prepare
from shapely.geometry import LineString, shape

from jdrt_corrected_static_inputs import (
    ROOT, PROGRAM, EXP, PREFIX, RAW, ACTIVE, ROUTE_AUDIT, read, sha, json_data, as_json,
)

def centers(keys):
    # Independent degree arithmetic; decimal subdivisions of the third-level mesh.
    result = []
    for key in keys:
        assert len(key)==10 and key.isdigit() and all(q in '1234' for q in key[8:])
        a,b = [int(q)-1 for q in key[8:]]
        lat = Fraction(2*int(key[:2]),3)+Fraction(int(key[4]),12)+Fraction(int(key[6]),120)
        lon = 100+int(key[2:4])+Fraction(int(key[5]),8)+Fraction(int(key[7]),80)
        lat += Fraction(4*(a//2)+2*(b//2)+1,960)
        lon += Fraction(4*(a%2)+2*(b%2)+1,640)
        result.append((float(lon),float(lat)))
    return np.array(result)


def fixtures(limit):
    grid = centers([f'54390797{a}{b}' for a in range(1,5) for b in range(1,5)])
    assert len(set(map(tuple,grid)))==16
    assert len(set(grid[:,0]))==len(set(grid[:,1]))==4
    assert np.allclose(np.diff(sorted(set(grid[:,0]))),11.25/3600,rtol=0,atol=1e-12)
    assert np.allclose(np.diff(sorted(set(grid[:,1]))),7.5/3600,rtol=0,atol=1e-12)
    for key in ('5439079701','5439079715','543907971'):
        try: centers([key])
        except AssertionError: continue
        raise AssertionError(key)
    edge = LineString([(0,-10),(0,10)])
    assert [distance(edge,points(at,0))<=limit for at in (limit-1,limit,limit+1)]==[True,True,False]
    assert min((distance(edge,points(0,0)),key) for key in ('z','a'))[1]=='a'
    area=box(0,0,1,1)
    assert covers(area,points(1,1)) and intersects(area,box(1,0,2,1)) and not covers(area,points(1.001,1))


def index(rows, field):
    answer={r[field]:r for r in rows}
    assert len(answer)==len(rows), field
    return answer


def validate(folder, replay):
    manifest=json_data(folder/'manifest.json')
    assert manifest['status']=='PROVISIONAL_STATIC_INPUT' and manifest['technical_ready'] is False
    assert manifest['research_adoption_permitted'] is False
    assert manifest==json_data(replay/'manifest.json'), 'Regeneration manifest differs'
    for directory in (folder,replay):
        assert {path.name:sha(path) for path in directory.iterdir() if path.name!='manifest.json'}==manifest['artifacts']
    assert all(sha(ROOT/name)==expected for name,expected in manifest['source_sha256'].items())
    fixed=ROOT/manifest['fixed_reference']
    assert all(sha(fixed/name)==expected for name,expected in manifest['fixed_artifacts'].items())
    config=json_data(ACTIVE)
    limit=config['population']['snap_limit_m']
    fixtures(limit)
    raw={r['KEY_CODE']:r for r in read(RAW,'cp932') if r['KEY_CODE']}
    city_file=PROGRAM/'output/scenario_cities/08211/assets/data.js'
    city=json.loads(city_file.read_text(encoding='utf-8').split('=',1)[1].strip().rstrip(';'))
    flood=union_all([shape(r['geometry']) for r in city['floods']['t7']['features']])
    keys=sorted(raw)
    xy=centers(keys)
    dx,dy=5.625/3600,3.75/3600
    prepare(flood)
    candidates=set(k for k,b in zip(keys,intersects(flood,box(xy[:,0]-dx,xy[:,1]-dy,xy[:,0]+dx,xy[:,1]+dy))) if b)
    assert candidates==set(index(read(folder/'origin_candidates.csv'),'KEY_CODE'))
    grid,=(ROOT/name for name in manifest['source_sha256'] if name.endswith('/cells_utm54n.geojson'))
    hyd=union_all([shape(r['geometry']) for r in json_data(grid)['features']])
    project=Transformer.from_crs(4326,32654,always_xy=True)
    selected_xy=dict(zip(sorted(candidates),centers(sorted(candidates))))
    projected={k:points(*project.transform(*v)) for k,v in selected_xy.items()}
    prepare(hyd)
    selected={k for k,p in projected.items() if covers(hyd,p)}
    assert selected==set(index(read(folder/'origins.csv'),'KEY_CODE'))
    crosswalk=index(read(folder/'mesh_crosswalk.csv'),'KEY_CODE')
    assert {k for k,r in crosswalk.items() if r['city_selected']=='1'}==candidates
    assert {k for k,r in crosswalk.items() if r['new_selected']=='1'}==selected
    for key,r in crosswalk.items():
        old,new=r['old_selected']=='1',key in selected
        assert (r['new_selected']=='1')==new
        assert r['change']==('retained' if old and new else 'removed' if old else 'added' if new else 'outside_both')
    attrs=index(read(folder/'population_types.csv'),'KEY_CODE')
    members=index(read(folder/'people.csv')+read(folder/'excluded_people.csv'),'person_id')
    assert set(attrs)==candidates
    counts=Counter((r['KEY_CODE'],r['person_type']) for r in members.values())
    populations=Counter(r['KEY_CODE'] for r in members.values())
    cols=('type1_car_non_elderly_pop','type2_car_elderly_pop','type3_no_car_non_elderly_pop','type4_no_car_elderly_pop')
    elderly=0
    for k,r in attrs.items():
        types=[int(r[c]) for c in cols]
        assert sum(types)==populations[k]==int(raw[k]['T001178001'])
        assert types==[counts[k,f'type{i}'] for i in range(1,5)]
        assert types[1]+types[3]==int(r['elderly_pop'])
        elderly+=types[1]+types[3]
    occupied=index(read(folder/'occupancy_ledger.csv'),'person_id')
    vehicles=index(read(folder/'city_vehicle_assignments.csv'),'vehicle_id')
    used=Counter(r['vehicle_id'] for r in occupied.values())
    assert set(used)==set(vehicles)
    diagnostics=json_data(folder/'allocation_audit.json')
    cap=diagnostics['observed_old_max_occupancy']
    assert all(1<=v<=cap for v in used.values())
    assert {r['source_person_id'] for r in members.values() if r['base_mode']=='car'}==set(occupied)
    for r in members.values():
        if r['base_mode']=='walk':
            assert not r['vehicle_id'] and r['person_type'] in ('type3','type4')
        else:
            lid=occupied[r['source_person_id']]
            assert r['vehicle_id']==lid['vehicle_id'] and r['origin_id']==lid['origin_id']==vehicles[r['vehicle_id']]['origin_id']
            assert r['person_type'] in ('type1','type2')
    assert {r['KEY_CODE'] for r in members.values() if r['selection_reason']=='inside_hydraulic_domain'}=={k for k in selected if populations[k]>0}
    assert len(members)==sum(populations.values())
    round_population=lambda n:int((Decimal(n)*Decimal(str(manifest['population_assumption']['non_car_rate']))).quantize(Decimal('1'),rounding=ROUND_HALF_UP))
    assert sum(r['base_mode']=='walk' for r in members.values())==round_population(len(members))
    assert sum(r['person_type']=='type4' for r in members.values())==round_population(elderly)
    for group in diagnostics['diagnostics']['age_allocation']['groups']:
        assert sum(group['allocations'].values())==group['group_elderly']
        assert all(0<=v<=int(raw[k]['T001178001']) for k,v in group['allocations'].items())

    # Independently enumerate all candidates (no STRtree), then check against audited geometry.
    sys.path.insert(0,str(PROGRAM/'output/sumo/toolchains/native_lat_si29a/tools'))
    import sumolib
    net=sumolib.net.readNet(str(fixed/'bounded.net.xml'),withInternal=True)
    offset=net.getLocationOffset()
    raw_graph=json_data(fixed/'graphs.json')
    shared=sorted(set(raw_graph['passenger']['nodes']) & set(raw_graph['pedestrian']['nodes']))
    eligible=[e for e in shared if net.getEdge(e).getLength()>=15]
    lines=[LineString([(x-offset[0],y-offset[1]) for x,y in net.getEdge(e).getShape()]) for e in eligible]
    origins=index(read(folder/'origins.csv'),'KEY_CODE')
    pos=index(read(folder/'place_positions.csv'),'origin_id')
    for key,r in origins.items():
        d=distance(lines,projected[key])
        nearest=int(np.argmin(d))
        expected=eligible[nearest] if d[nearest]<=limit else ''
        assert r['edge_id']==expected and abs(float(r['snap_m'])-d[nearest])<1e-6, key
        p=pos[r['origin_id']]
        assert p['edge_id']==expected
        if expected:
            for mode,col,x in [('passenger','car_lane_id','car_pos_m'),('pedestrian','pedestrian_lane_id','pedestrian_pos_m')]:
                lane=net.getLane(p[col])
                assert lane.getEdge().getID()==expected and lane.allows(mode)
                assert 0<=float(p[x])<=lane.getLength()
            cl,pl=net.getLane(p['car_lane_id']),net.getLane(p['pedestrian_lane_id'])
            c_line,p_line=LineString(cl.getShape()),LineString(pl.getShape())
            net_point=points(*net.convertLonLat2XY(*selected_xy[key]))
            projected_car=c_line.project(net_point)/c_line.length*cl.getLength()
            contract=config['position_contract']
            expected_car=min(cl.getLength()-contract['end_buffer_m'],max(contract['minimum_front_pos_m'],projected_car))
            at_car=c_line.interpolate(expected_car/cl.getLength()*c_line.length)
            expected_foot=p_line.project(at_car)/p_line.length*pl.getLength()
            assert abs(float(p['car_pos_m'])-expected_car)<1e-6, key
            assert abs(float(p['pedestrian_pos_m'])-expected_foot)<1e-6, key
        else:
            assert r['status']=='no_origin_connection' and not any(p[n] for n in ('car_pos_m','pedestrian_pos_m'))
    audit_rows={(r['policy'],r['KEY_CODE']):r for r in read(ROUTE_AUDIT/'routes_comparison.csv')
                if r['version']=='corrected' and r['in_full']=='1'}
    terminal=index(read(fixed/'terminals.csv'),'terminal_id')
    closed={(r['mode'],r['edge_id']) for r in read(fixed/'hazard.csv') if r['closure_sec']=='0'}
    legal_car={(a,b) for a,b,_ in raw_graph['passenger']['edges']}
    graphs={}
    for mode, table in raw_graph.items():
        g=nx.DiGraph() if table['directed'] else nx.Graph()
        g.add_nodes_from(table['nodes'].items())
        for a,b,attributes in table['edges']:
            g.add_edge(a,b,length=Decimal(str(attributes['length'])))
        g.remove_nodes_from({edge for label,edge in closed if label==mode})
        graphs[mode]=g
    def from_terminals(mode, weight):
        g=graphs[mode]
        reverse=g.reverse(copy=False) if g.is_directed() else g
        return {tid:nx.single_source_dijkstra_path_length(reverse,t['edge_id'],weight=weight)
                for tid,t in terminal.items() if t['edge_id'] in g}
    distances={mode:from_terminals(mode,'length') for mode in graphs}
    car_g=graphs['passenger']
    free=from_terminals('passenger',lambda node,_,data:car_g.nodes[node]['free_sec'])

    # Rebuild the pedestrian lane-endpoint graph, then query from terminal positions.
    topology=nx.Graph()
    available=set(raw_graph['pedestrian']['nodes'])
    for edge in net.getEdges(withInternal=True):
        name=edge.getID()
        if (name.startswith(':') or name in available) and edge.allows('pedestrian'):
            lane=next(l for l in edge.getLanes() if l.allows('pedestrian'))
            topology.add_edge((name,0),(name,1),length=lane.getLength())
    for edge in net.getEdges(withInternal=True):
        if (edge.getID(),0) not in topology:
            continue
        for other,connections in edge.getAllowedOutgoing('pedestrian').items():
            inside,_=net.getInternalPath(connections)
            chain=[item.getID() for item in [edge,*(inside or []),other]]
            if all((name,0) in topology for name in chain):
                topology.add_edges_from([((a,1),(b,0)) for a,b in zip(chain,chain[1:])],length=0)
    topology.remove_nodes_from([(edge,n) for mode,edge in closed if mode=='pedestrian' for n in (0,1)])
    terminal_pos=index(read(folder/'terminal_positions.csv'),'place_id')
    old_terminal_pos={r['place_id']:r for r in read(fixed/'place_positions.csv') if r['kind']=='terminal'}
    assert terminal_pos==old_terminal_pos
    walk_dist={}
    for tid,row in terminal_pos.items():
        edge=row['edge_id']
        if (edge,0) not in topology:
            continue
        value=float(row['pedestrian_pos_m'])
        length=topology[(edge,0)][(edge,1)]['length']
        virtual=('verify_terminal',-1)
        topology.add_edge(virtual,(edge,0),length=value)
        topology.add_edge(virtual,(edge,1),length=length-value)
        walk_dist[tid]=nx.single_source_dijkstra_path_length(topology,virtual,weight='length')
        topology.remove_node(virtual)

    def validate_terminal(policy, edge, tid):
        stages = ([('passenger',None),('pedestrian',None)] if policy=='D0' else
                  [(mode,kind) for kind in ('facility','boundary_exit') for mode in ('passenger','pedestrian')])
        for mode,kind in stages:
            options=[(costs[edge],ref) for ref,costs in distances[mode].items()
                     if edge in costs and (kind is None or kind==terminal[ref]['kind'])]
            if options:
                best=min(options)
                if policy=='D1': assert tid==best[1]
                else: assert (best[0],tid) in options  # Exact frozen D0 tie is checked by the audit CSV.
                return
        assert not tid

    def validate_path_length(mode, row, real, path):
        start,tid=row['edge_id'],row['terminal_id']
        target=terminal[tid]['edge_id'] if tid else ''
        expected=math.inf
        if mode=='car' and tid in free and start in car_g:
            a,b=float(real['car_pos_m']),float(terminal_pos[tid]['car_pos_m'])
            si,ti=car_g.nodes[start],car_g.nodes[target]
            if start==target and b>=a:
                expected=(b-a)/si['length']*si['free_sec']
            else:
                extras=si['free_sec']*(1-a/si['length'])-ti['free_sec']*(1-b/ti['length'])
                if start!=target:
                    expected=free[tid].get(start,math.inf)+extras
                else:
                    expected=min((car_g.nodes[next_edge]['free_sec'] + free[tid].get(next_edge,math.inf)
                                  for next_edge in car_g.successors(start)),default=math.inf)+extras
        if mode=='walk' and tid in walk_dist and (start,0) in topology:
            a=float(real['pedestrian_pos_m'])
            length=topology[(start,0)][(start,1)]['length']
            costs=walk_dist[tid]
            expected=min(a+costs.get((start,0),math.inf),length-a+costs.get((start,1),math.inf))
            if start==target: expected=min(expected,abs(a-float(terminal_pos[tid]['pedestrian_pos_m'])))
        assert bool(path)==math.isfinite(expected), (mode,start,tid)
        if path:
            field='car_free_sec' if mode=='car' else 'walk_length_estimate_m'
            assert math.isclose(expected,float(row[field]),rel_tol=0,abs_tol=1e-7), (mode,start,tid,expected)
    route_counts={}
    for policy,file in [('D0','destinations_fixed_reference.csv'),('D1','destinations_facility_first.csv')]:
        rows=index(read(folder/file),'KEY_CODE')
        assert set(rows)==selected
        route_counts[policy]={}
        for mode in ('car','walk'):
            found=0
            for key,row in rows.items():
                reference=audit_rows[policy,key]
                assert row['edge_id']==origins[key]['edge_id']==reference['edge']
                assert row['terminal_id']==reference['terminal']
                assert row['terminal_kind']==(terminal[row['terminal_id']]['kind'] if row['terminal_id'] else '')
                validate_terminal(policy,row['edge_id'],row['terminal_id'])
                path=json.loads(row[mode+'_route'])
                validate_path_length(mode,row,pos[row['origin_id']],path)
                digest=hashlib.sha256(json.dumps(path).encode()).hexdigest() if path else ''
                assert digest==reference[mode+'_path_sha256'], (key,mode)
                if path:
                    found+=1
                    assert path[0]==row['edge_id'] and path[-1]==terminal[row['terminal_id']]['edge_id']
                    native_mode='passenger' if mode=='car' else 'pedestrian'
                    assert all(net.getEdge(edge).allows(native_mode) and (native_mode,edge) not in closed for edge in path)
                    if mode=='car': assert all(pair in legal_car for pair in zip(path,path[1:]))
                    if mode=='walk':
                        assert float(row['walk_length_estimate_m'])==float(reference['walk_m'])
                        assert (int(row['walk_within_limit_estimate'])==1)==(float(reference['walk_m'])<=config['population']['walk_limit_m'])
                else:
                    assert row[mode+'_status'] in ('no_route','no_origin_connection')
            route_counts[policy][mode]=found
    actual = {r['person_id']:r for r in members.values() if r['selection_reason']=='inside_hydraulic_domain'}
    for seed in config['seeds']:
        realizations=index(read(folder/f'common_realization_seed{seed}.csv'),'person_id')
        assert set(actual)==set(realizations)
        ready=defaultdict(set)
        for pid,r in realizations.items():
            assert all(r[k]==v for k,v in actual[pid].items())
            low,high=config['population']['ready_interval_sec']
            identity=r['vehicle_id'] or pid
            digest=hashlib.sha256(f'{seed}|ready|{identity}'.encode()).hexdigest()
            assert int(r['ready_sec'])==low+int(digest,16)%(high-low+1)
            if r['vehicle_id']: ready[r['vehicle_id']].add(r['ready_sec'])
            if r['person_type'] not in ('type3','type4'):
                assert all(r['intent_'+level]=='False' for level in config['demand_levels'])
        assert all(len(times)==1 for times in ready.values())
        for level,spec in config['demand_levels'].items():
            for person_type in ('type3','type4'):
                eligible=[pid for pid,r in actual.items() if r['person_type']==person_type]
                count=math.floor(len(eligible)*spec['fraction']+.5)
                ranked=sorted(eligible,key=lambda pid:(hashlib.sha256(f'{seed}|uptake|{pid}'.encode()).digest(),pid))
                assert set(ranked[:count])=={pid for pid in eligible if realizations[pid]['intent_'+level]=='True'}
    return dict(status='STATIC_VALIDATION_PASS',technical_ready=False,simulation_started=False,
                regenerated_artifacts=len(manifest['artifacts']),source_hashes=len(manifest['source_sha256']),
                origins=len(selected),population=len(actual),connected=sum(bool(r['edge_id']) for r in origins.values()),
                vehicle_count=len({r['vehicle_id'] for r in actual.values() if r['vehicle_id']}),
                excluded_people=len(members)-len(actual),routes=route_counts,
                origin_and_routes_reference='offline v5 coordinate audit, independent exhaustive road snap and path checks')


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('build')
    parser.add_argument('replay')
    parser.add_argument('--report',type=Path,required=True)
    args=parser.parse_args()
    for name in (args.build,args.replay):
        if not name.isascii() or not name.replace('_','').isalnum(): parser.error('Invalid folder suffix')
    assert args.build!=args.replay
    def stop_external_processes(event,args):
        if event in ('subprocess.Popen','os.system','os.startfile','os.startfile/2'):
            raise RuntimeError('No external processes in the static validator')
    sys.addaudithook(stop_external_processes)
    result=validate(EXP/(PREFIX+args.build),EXP/(PREFIX+args.replay))
    as_json(args.report,result)
    print(json.dumps(result,ensure_ascii=False))


if __name__=='__main__':
    main()
