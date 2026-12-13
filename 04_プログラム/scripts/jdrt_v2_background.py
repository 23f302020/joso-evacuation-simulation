"""K2 background routes with SUMO routeSampler (JD-20261212-v2-evidence-adopted item 7).

Candidate routes are open shortest paths between registered boundary entries and exits. Observed
counts (time x direction x class) are written as edgeData intervals, one sampler run per class.
Inputs, outputs and the command line are kept in the sampling folder; the result is folded into
background_routes.csv rows (entry_edge, exit_edge, class_id, hour_start_sec, count).
"""
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from xml.etree import ElementTree as ET


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def candidate_routes(net, pairs, via=()):
    """Shortest open route of each entry/exit pair, and the shortest one through each count edge.

    The frozen network is split where bridges were quarantined, so a pair without any open route is
    left out and listed. A count edge that lies on no direct route still gets candidates through it.
    """
    def path(a, b):
        found, _ = net.getShortestPath(net.getEdge(a), net.getEdge(b), vClass='passenger')
        return [edge.getID() for edge in found] if found else None
    routes, unconnected = [], []
    for entry, exit_ in pairs:
        direct = path(entry, exit_)
        if direct is None:
            unconnected.append([entry, exit_])
            continue
        options = [direct]
        for edge in via:
            if edge in direct or edge in (entry, exit_):
                continue
            first, second = path(entry, edge), path(edge, exit_)
            if first and second:
                options.append(first + second[1:])
        for option in options:
            if option not in routes:
                routes.append(option)
    if not routes:
        raise ValueError('No open candidate route between the background endpoints')
    return routes, unconnected

def write_inputs(folder, routes, counts, class_id):
    root = ET.Element('routes')
    for index, edges in enumerate(routes):
        ET.SubElement(root, 'route', id=f'candidate_{index}', edges=' '.join(edges))
    ET.ElementTree(root).write(folder / f'candidates_{class_id}.rou.xml', encoding='utf-8', xml_declaration=True)
    data = ET.Element('data')
    intervals = sorted({(c['begin_sec'], c['end_sec']) for c in counts if c['class_id'] == class_id})
    for begin, end in intervals:
        interval = ET.SubElement(data, 'interval', id=f'{begin}_{end}', begin=str(begin), end=str(end))
        for c in sorted((c for c in counts if c['class_id'] == class_id
                         and (c['begin_sec'], c['end_sec']) == (begin, end)), key=lambda c: c['edge_id']):
            ET.SubElement(interval, 'edge', id=c['edge_id'], entered=str(c['count']))
    ET.ElementTree(data).write(folder / f'counts_{class_id}.xml', encoding='utf-8', xml_declaration=True)
    return intervals


def read_sampled(path, intervals, count_edges=frozenset()):
    """(entry, exit, interval) totals, and (count edge, interval) passages of the sampled vehicles."""
    rows, passages = Counter(), Counter()
    for vehicle in ET.parse(path).getroot().iter('vehicle'):
        route = vehicle.find('route')
        edges = (route.get('edges') if route is not None else vehicle.get('route')).split()
        depart = float(vehicle.get('depart'))
        begin = next(b for b, e in intervals if b <= depart < e)
        rows[(edges[0], edges[-1], begin)] += 1
        for edge in set(edges) & count_edges:
            passages[(edge, begin)] += 1
    return rows, passages


def geh(observed, modelled):
    """GEH statistic of an hourly count (0 when both are 0)."""
    total = observed + modelled
    return 0. if total == 0 else ((2 * (modelled - observed) ** 2) / total) ** .5


def fit_rows(counts, passages, class_id):
    """Observed against sampled per count edge x interval of one class, with the count's labels."""
    rows = []
    for c in sorted((c for c in counts if c['class_id'] == class_id), key=lambda c: (c['edge_id'], c['begin_sec'])):
        sampled = passages[(c['edge_id'], c['begin_sec'])]
        rows.append(dict({k: v for k, v in c.items() if k not in ('count', 'end_sec')},
                         observed=c['count'], sampled=sampled, geh=round(geh(c['count'], sampled), 3)))
    return rows


def sampler_fit_passes(summary, spec):
    """Registered GEH rule over every section x hour x direction x class row of every class."""
    rows = [row for cls in summary['classes'].values() for row in cls.get('fit', [])]
    if not rows:
        return False
    share = sum(row['geh'] <= spec['geh_max'] for row in rows) / len(rows)
    return share >= spec['geh_share_min']


def sample(folder, net_path, pairs, counts, spec, tools_dir):
    """Run routeSampler per class; return background rows and a conservation summary."""
    import sumolib

    tool = Path(os.environ.get('SUMO_HOME', '')) / 'tools' / 'routeSampler.py'
    if not tool.is_file() or _sha(tool) != spec['tool_sha256']:
        raise ValueError('routeSampler is missing or differs from the registered SHA')
    folder.mkdir(parents=True, exist_ok=False)
    net = sumolib.net.readNet(str(net_path))
    # Count edges inside the domain (not at a road end) also get routes through them.
    routes, unconnected = candidate_routes(net, pairs, sorted({c['edge_id'] for c in counts if not c.get('end_id')}))
    background, summary = [], {'tool_sha256': _sha(tool), 'classes': {}, 'candidate_routes': len(routes),
                               'unconnected_pairs': unconnected}
    for class_id in sorted({c['class_id'] for c in counts}):
        intervals = write_inputs(folder, routes, counts, class_id)
        command = [sys.executable, '-X', 'utf8', str(tool), '-r', f'candidates_{class_id}.rou.xml',
                   '-d', f'counts_{class_id}.xml', '--edgedata-attribute', 'entered',
                   '-o', f'sampled_{class_id}.rou.xml', '--mismatch-output', f'mismatch_{class_id}.xml',
                   '--prefix', f'{class_id}_', '-s', str(spec['seed']), '--threads', '1']
        environment = dict(os.environ, PYTHONPATH=str(tools_dir))
        result = subprocess.run(command, cwd=folder, capture_output=True, env=environment)
        (folder / f'sampler_{class_id}.log').write_bytes(result.stdout + result.stderr)
        result.check_returncode()
        count_edges = frozenset(c['edge_id'] for c in counts if c['class_id'] == class_id)
        sampled, passages = read_sampled(folder / f'sampled_{class_id}.rou.xml', intervals, count_edges)
        for (entry, exit_, begin), count in sorted(sampled.items()):
            background.append(dict(entry_edge=entry, exit_edge=exit_, class_id=class_id,
                                   hour_start_sec=begin, count=count))
        fit = fit_rows(counts, passages, class_id)
        summary['classes'][class_id] = dict(
            command=command[3:], observed_total=sum(c['count'] for c in counts if c['class_id'] == class_id),
            sampled_vehicles=sum(sampled.values()),
            row_total=sum(r['count'] for r in background if r['class_id'] == class_id), fit=fit,
            geh_within=sum(r['geh'] <= spec['geh_max'] for r in fit), fit_rows=len(fit))
    summary['fit_rule'] = dict(geh_max=spec['geh_max'], geh_share_min=spec['geh_share_min'],
                               passes=sampler_fit_passes(summary, spec))
    summary['files'] = {p.name: _sha(p) for p in sorted(folder.iterdir())}
    (folder / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding='utf-8')
    return background, summary


def conserved(summary, rows):
    """Sampler output = folded rows, per class and in total (no vehicle lost or doubled)."""
    totals = Counter()
    for row in rows:
        totals[row['class_id']] += int(row['count'])
    return bool(summary['classes']) and set(totals) == set(summary['classes']) and all(
        spec['sampled_vehicles'] == spec['row_total'] == totals[name] and spec['sampled_vehicles'] > 0
        for name, spec in summary['classes'].items())


# --- K2 on the real network (JD-20261212-v2-dwell-census-direction item 2) -------------------------

SIDE_OUT = {'N': (0., 1.), 'S': (0., -1.), 'E': (1., 0.), 'W': (-1., 0.)}


def _vector(edge):
    (x0, y0), (x1, y1) = edge.getFromNode().getCoord(), edge.getToNode().getCoord()
    return x1 - x0, y1 - y0


def _along(edge, heading):
    """Cosine between the edge (start to end) and a compass heading."""
    vx, vy = _vector(edge)
    hx, hy = SIDE_OUT[heading]
    norm = (vx * vx + vy * vy) ** .5
    return 0. if norm == 0 else (vx * hx + vy * hy) / norm


def route_refs(net, osm_path, nodes, spec):
    """Road number (OSM ref) of each frozen passenger edge of a registered road type, by nearest way."""
    from shapely.geometry import LineString
    from shapely.strtree import STRtree

    points, ways = {}, []
    for _, element in ET.iterparse(osm_path, events=('end',)):
        if element.tag == 'node':
            points[element.get('id')] = (float(element.get('lon')), float(element.get('lat')))
        elif element.tag == 'way':
            tags = {t.get('k'): t.get('v') for t in element.findall('tag')}
            if tags.get('ref') and tags.get('highway'):
                ways.append((tags['ref'], [nd.get('ref') for nd in element.findall('nd')]))
            element.clear()
    geometries, refs = [], []
    for ref, members in ways:
        shape = [net.convertLonLat2XY(*points[n]) for n in members if n in points]
        if len(shape) > 1:
            geometries.append(LineString(shape))
            refs.append(ref)
    tree = STRtree(geometries)
    result = {}
    for edge in net.getEdges():
        if edge.getID() not in nodes or edge.getType() not in spec['road_types']:
            continue
        middle = LineString(edge.getShape()).interpolate(.5, normalized=True)
        index = tree.nearest(middle)
        if geometries[index].distance(middle) <= spec['osm_match_max_m'] and refs[index] in spec['roads']:
            result[edge.getID()] = refs[index]
    return result


def boundary_endpoints(net, refs, spec, min_entry_m):
    """Entry and exit edge of each registered road end: the outermost inward / outward edge.


    An entry must hold the longest background vehicle with its gap (min_entry_m) at insertion.
    These endpoints are a kind of their own, separate from the 104 registered evacuation exits.
    """
    rows = []
    for end_id, end in sorted(spec['ends'].items()):
        out = SIDE_OUT[end['side']]
        on_road = [net.getEdge(e) for e, ref in refs.items() if ref == end['ref']]

        def outer(edge):
            x, y = edge.getShape()[len(edge.getShape()) // 2]
            return x * out[0] + y * out[1]
        inward = [e for e in on_road if _along(e, end['side']) < 0 and e.getLength() >= min_entry_m]
        outward = [e for e in on_road if _along(e, end['side']) > 0]
        if not inward or not outward:
            raise ValueError('Background road end without an entry or exit edge: ' + end_id)
        for role, edge in (('entry', max(inward, key=lambda e: (outer(e), e.getID()))),
                           ('exit', max(outward, key=lambda e: (outer(e), e.getID())))):
            lon, lat = net.convertXY2LonLat(*edge.getShape()[len(edge.getShape()) // 2])
            rows.append(dict(end_id=end_id, role=role, edge_id=edge.getID(), kind=spec['endpoint_kind'],
                             ref=end['ref'], side=end['side'], length_m=round(edge.getLength(), 2),
                             lon=round(lon, 6), lat=round(lat, 6)))
    return rows


def gap_endpoints(net, source_net, refs, source_refs, quarantine, spec, min_entry_m, taken):
    """Where a registered road meets one of its own bridges removed from the frozen network.

    In the source network, a frozen-network edge of the road whose next edge (or previous edge) is
    an edge of the same road quarantined for gap_reason leads onto (or comes off) a missing
    bridge. Background traffic leaves (or enters) there, as at the road ends. Entry and exit edges
    within gap_merge_m of each other form one end, so no trip turns back at a gap.
    """
    def missing(other, ref):
        return (other.getID() not in refs and quarantine.get(other.getID()) == spec['gap_reason']
                and source_refs.get(other.getID()) == ref)
    points = []
    for edge_id, ref in sorted(refs.items()):
        if edge_id in taken or not source_net.hasEdge(edge_id):
            continue
        source = source_net.getEdge(edge_id)
        edge = net.getEdge(edge_id)
        if any(missing(other, ref) for other in source.getOutgoing()):
            points.append(('exit', edge, edge.getToNode().getCoord(), ref))
        if any(missing(other, ref) for other in source.getIncoming()) and edge.getLength() >= min_entry_m:
            points.append(('entry', edge, edge.getFromNode().getCoord(), ref))
    groups = []
    for role, edge, (x, y), ref in points:
        group = next((g for g in groups if g['ref'] == ref and
                      ((g['x'] - x) ** 2 + (g['y'] - y) ** 2) ** .5 <= spec['gap_merge_m']), None)
        if group is None:
            group = dict(ref=ref, x=x, y=y, members=[])
            groups.append(group)
        group['members'].append((role, edge))
    rows = []
    for group in groups:
        lon, lat = net.convertXY2LonLat(group['x'], group['y'])
        end_id = f"gap_{group['ref']}_{lat:.4f}_{lon:.4f}"
        for role, edge in group['members']:
            rows.append(dict(end_id=end_id, role=role, edge_id=edge.getID(), kind=spec['endpoint_kind'],
                             ref=group['ref'], side='gap', length_m=round(edge.getLength(), 2),
                             lon=round(lon, 6), lat=round(lat, 6)))
    return rows

def count_sites(net, refs, spec, endpoints, version):
    """Count edge of each census unit and direction, by the registered up heading of its road."""
    up_heading = spec['up_heading'][version]
    opposite = {'N': 'S', 'S': 'N', 'E': 'W', 'W': 'E'}
    rows = []
    for unit, site in sorted(spec['sites'].items()):
        up = up_heading[site['ref']]
        for code, meaning in sorted(spec['census_direction'].items()):
            heading = up if meaning == 'up' else opposite[up]
            if site['end']:
                candidates = [net.getEdge(r['edge_id']) for r in endpoints if r['end_id'] == site['end']]
                chosen = [e for e in candidates if _along(e, heading) > 0]
            else:
                along = [net.getEdge(e) for e, ref in refs.items() if ref == site['ref']
                         and _along(net.getEdge(e), heading) >= spec['interior_min_cos']]
                chosen = [max(along, key=lambda e: (e.getLength(), e.getID()))] if along else []
            if len(chosen) != 1:
                raise ValueError(f'Census unit {unit} direction {code} has no single count edge')
            rows.append(dict(version=version, unit=unit, ref=site['ref'], census_direction=code,
                             meaning=meaning, heading=heading, edge_id=chosen[0].getID(),
                             end_id=site['end'] or ''))
    return rows


def census_counts(profiles, sites, spec, start, clock_sec):
    """Hourly counts (before the setting's factor) on the count edges, one row per class."""
    edge = {(r['unit'], r['census_direction']): r for r in sites}
    counts = []
    for row in profiles:
        key = (str(row['unit']), str(row['direction']))
        if key not in edge:
            continue
        begin = clock_sec(f"{int(row['hour']):02d}:00", start)
        counts.append(dict(edge_id=edge[key]['edge_id'], begin_sec=begin, end_sec=begin + 3600,
                           class_id=spec['classes'][str(row['vehicle_class'])], count=int(row['count']),
                           unit=str(row['unit']), census_direction=str(row['direction']), heading=edge[key]['heading'],
                           end_id=edge[key]['end_id']))
    found = {(c['unit'], c['census_direction']) for c in counts}
    if found != set(edge):
        raise ValueError('A registered census unit has no hourly profile')
    return counts

def build_background(folder, net, research_root, survey_root, cfg, graph, profiles, start_jst, tools_dir, quarantine):
    """Endpoints, count edges and routeSampler runs of every registered direction version.

    The basis version gives background_routes.csv. Versions listed as record_only are sampled into
    their own folder for the record and never become a run input.
    """
    import sumolib
    from scripts.jdrt_v2_evidence import FILES, clock_sec, start_clock, write_table

    spec, sampler = cfg['background_routes'], cfg['background_sampler']
    osm = Path(research_root) / spec['osm_source']
    refs = route_refs(net, osm, graph['nodes'], spec)
    longest = max(c['length'] + c['minGap'] for version in cfg['background_vehicle_types']['versions'].values()
                  for c in version.values())
    endpoints = boundary_endpoints(net, refs, spec, longest)
    source_net = sumolib.net.readNet(str(Path(research_root) / spec['gap_source_net']), withInternal=False)
    near_gap = {o.getID() for e in refs if source_net.hasEdge(e) for o in (*source_net.getEdge(e).getOutgoing(),
                *source_net.getEdge(e).getIncoming()) if o.getID() not in graph['nodes']}
    source_refs = route_refs(source_net, osm, near_gap, spec)
    endpoints += gap_endpoints(net, source_net, refs, source_refs, quarantine, spec, longest,
                               {r['edge_id'] for r in endpoints})
    write_table(folder / FILES['endpoints'], endpoints)
    pairs = [(a['edge_id'], b['edge_id']) for a in endpoints if a['role'] == 'entry'
             for b in endpoints if b['role'] == 'exit' and a['end_id'] != b['end_id']]
    start = start_clock(start_jst)
    all_sites, result = [], dict(osm_sha256=_sha(osm), gap_source_net_sha256=_sha(Path(research_root) / spec['gap_source_net']),
                                 endpoints=len(endpoints), pairs=len(pairs), versions={})
    for version in spec['up_heading']:
        sites = count_sites(net, refs, spec, endpoints, version)
        all_sites += sites
        counts = census_counts(profiles, sites, spec, start, clock_sec)
        record_only = version in spec['record_only_versions']
        name = 'background_sampling' + (f'_{version}' if record_only else '')
        rows, summary = sample(folder / name, folder / 'bounded.net.xml', pairs, counts, sampler, tools_dir)
        if not record_only:
            write_table(folder / FILES['background'], rows)
        result['versions'][version] = dict(folder=name, record_only=record_only, fit_rule=summary['fit_rule'],
                                           summary_sha256=_sha(folder / name / 'summary.json'),
                                           vehicles={k: v['sampled_vehicles'] for k, v in summary['classes'].items()})
    write_table(folder / FILES['count_sites'], all_sites)
    return result