"""Evidence tables adopted on 2026-12-12 (JD-20261212-v2-evidence-adopted), derived, never listed.

The configuration names the source table, the column and the selection rule. Building the input
reads the source (SHA recorded in the receipt) and writes one input table per item, each row
carrying the line number it came from. The executor, validator and fixture read only these tables.
"""
import heapq
import csv
import json
from pathlib import Path

FILES = dict(zones='departure_zones.csv', curves='departure_curves.csv', admin='admin_closures.csv',
             directions='exit_directions.csv', feet='bridge_foot_exits.csv', figure40='figure40_sites.json',
             admin_dropped='admin_closures_dropped.csv', admin_sections='admin_closure_sections.csv',
             feet_unreachable='bridge_foot_unreachable.csv', endpoints='background_endpoints.csv',
             count_sites='background_count_sites.csv', closed_ends='background_closed_endpoints.csv',
             background_dropped='background_routes_dropped.csv',
             background='background_routes.csv')


def _rows(path):
    """(line number, row) pairs; line 1 is the header."""
    with Path(path).open(encoding='utf-8-sig', newline='') as stream:
        return [(index + 2, row) for index, row in enumerate(csv.DictReader(stream))]


def write_table(path, rows):
    if not rows:
        raise ValueError('Evidence table is empty: ' + Path(path).name)
    with Path(path).open('x', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)


def start_clock(start_jst):
    """'HH:MM' of the registered simulation start (simulation.start_jst)."""
    return start_jst[11:16]


def clock_sec(label, start):
    """'HH:MM' on 2015-09-10 -> seconds from the registered simulation start."""
    hour, minute = (int(part) for part in label.split(':'))
    base_hour, base_minute = (int(part) for part in start.split(':'))
    return (hour - base_hour) * 3600 + (minute - base_minute) * 60


def departure_tables(survey_root, spec, origin_ids, horizon, start):
    """K1 zones per origin and one conditional curve per (version, zone).

    Curve points are the survey cumulative shares at the clock columns of the source table. A point
    one second before the start repeats the 12:50 share, so draws at or below it fall before the
    start (evacuated_before_start, kept in the Type4 denominator).
    """
    zone_spec, curve_spec, policy = spec['zones'], spec['curves'], spec['denominator_and_missing_policy']
    zones = [dict(origin_id=row['origin_id'], zone=row[zone_spec['column']], source_row=line)
             for line, row in _rows(Path(survey_root) / zone_spec['source'])]
    if sorted(z['origin_id'] for z in zones) != sorted(origin_ids) or len(origin_ids) != len(set(origin_ids)):
        raise ValueError('K1 zone table must cover each model origin exactly once')
    # The evacuation share (Fig. 4.1) does not depend on the curve version; every version listed in
    # the source must agree, and the first row is recorded.
    shares = {}
    for line, row in _rows(Path(survey_root) / policy['source']):
        if (row['time_denominator'] == policy['time_denominator']
                and row['evac_missing'] == policy['evac_missing']):
            value = float(row['evac_share']) / 100
            if shares.setdefault(row['zone'], (value, line))[0] != value:
                raise ValueError('K1 evacuation share differs between curve versions')
    curves = []
    for line, row in _rows(Path(survey_root) / curve_spec['source']):
        version = row['version']
        if version not in curve_spec['versions'] or row['denominator'] != policy['time_denominator']:
            continue
        points = [(clock_sec(label, start), float(row[label]) / 100) for label in row if ':' in label]
        if points[0][0] != 0 or points[-1][0] != horizon:
            raise ValueError('K1 curve columns must span the study window')
        eventual, share_line = shares[row['curve']]
        for time_sec, probability in [(-1, points[0][1]), *points]:
            curves.append(dict(version=version, zone=row['curve'], time_sec=time_sec, probability=probability,
                               eventual_fraction=eventual, source_row=line, share_source_row=share_line))
    used = {z['zone'] for z in zones}
    for version in curve_spec['versions']:
        if not used <= {c['zone'] for c in curves if c['version'] == version}:
            raise ValueError('A K1 zone has no curve in version ' + version)
    return zones, curves



def _successors(graph):
    succ = {}
    for source, target, _ in graph['edges']:
        succ.setdefault(source, set()).add(target)
    return succ


def _components(edges, succ):
    """Weakly connected groups of the given edges, linked by successor relations among them."""
    edges, groups, seen = set(edges), 0, set()
    links = {e: set() for e in edges}
    for e in edges:
        for f in succ.get(e, ()):
            if f in edges:
                links[e].add(f)
                links[f].add(e)
    for e in sorted(edges):
        if e in seen:
            continue
        groups += 1
        stack = [e]
        seen.add(e)
        while stack:
            for f in links[stack.pop()] - seen:
                seen.add(f)
                stack.append(f)
    return groups


def admin_closure_table(survey_root, spec, graph, quarantine, source_succ):
    """K7 sections per registered version; full closures apply to the passenger mode.

    An edge missing from the frozen passenger graph cannot be closed in the run (the executor would
    stop), so it is dropped and recorded with its quarantine reason. Per version and section, the
    number of kept edges and the connected groups (frozen graph) against the listed edges (source
    network) are recorded, so a section split by the drop is visible.
    """
    nodes, succ = graph['nodes'], _successors(graph)
    kept, dropped = [], []
    for line, row in _rows(Path(survey_root) / spec['source']):
        for name, version in spec['versions'].items():
            if row['version'] != version['version'] or row['section'] not in version['sections']:
                continue
            base = dict(version=name, section=row['section'], edge_id=row['edge_id'])
            if row['edge_id'] in nodes:
                kept.append(dict(base, mode=spec['mode'], closure_sec=int(row['admin_sec']), source_row=line))
            else:
                dropped.append(dict(base, reason=quarantine.get(row['edge_id'], 'absent_from_frozen_network'),
                                    source_row=line))
    sections = []
    for name, version in spec['versions'].items():
        for section in version['sections']:
            mine = [r['edge_id'] for r in kept if (r['version'], r['section']) == (name, section)]
            lost = [r['edge_id'] for r in dropped if (r['version'], r['section']) == (name, section)]
            if not mine:
                raise ValueError(f'K7 section keeps no frozen-network edge: {name} {section}')
            sections.append(dict(version=name, section=section, listed=len(mine) + len(lost), kept=len(mine),
                                 dropped=len(lost), listed_groups=_components(mine + lost, source_succ),
                                 kept_groups=_components(mine, succ)))
    return kept, dropped, sections


def sector(bearing, sectors):
    """Direction whose [low, high) sector holds the bearing; a sector may wrap through north."""
    for direction, (low, high) in sectors.items():
        if (low <= bearing < high) if low < high else (bearing >= low or bearing < high):
            return direction
    raise ValueError(f'Bearing {bearing} falls in no registered sector')


def _reaches(graph, starts, target):
    """True when the target edge is reachable from any start edge in the frozen passenger graph."""
    succ, seen = _successors(graph), set(starts)
    stack = list(starts)
    while stack:
        current = stack.pop()
        if current == target:
            return True
        for nxt in succ.get(current, ()):
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return False


def bridge_feet(spec, net, line, project, graph, origin_edges):
    """Left-bank foot of each Kinu bridge, for cars that drew the west direction.

    A bridge is a passenger edge of the source network that crosses the Kinu centerline and is
    absent from the frozen network. For its westbound edge (start east of end) the source network
    is searched upstream in order of distance (Dijkstra); the frozen-network edges reached at the
    shortest distance are its foot (ties kept). A foot that no model origin can reach in the frozen
    graph cannot receive a car and is left out (recorded as unreachable).
    """
    from shapely.geometry import LineString

    passenger_nodes = graph['nodes']
    rows, unreachable = [], []
    for edge in sorted(net.getEdges(), key=lambda e: e.getID()):
        if edge.getID() in passenger_nodes or not edge.allows('passenger'):
            continue
        shape = [project.transform(*net.convertXY2LonLat(x, y)) for x, y in edge.getShape()]
        if len(shape) < 2 or not LineString(shape).intersects(line):
            continue
        start = net.convertXY2LonLat(*edge.getFromNode().getCoord())
        end = net.convertXY2LonLat(*edge.getToNode().getCoord())
        if start[0] <= end[0]:
            continue  # eastbound edge of the bridge
        settled, heap, reached = set(), [(0., edge.getID())], []
        while heap:
            distance, current = heapq.heappop(heap)
            if current in settled:
                continue
            settled.add(current)
            for incoming in net.getEdge(current).getFromNode().getIncoming():
                name = incoming.getID()
                if name in settled or not incoming.allows('passenger') or distance > spec['max_upstream_m']:
                    continue
                if name in passenger_nodes:
                    reached.append((round(distance, 1), name))
                else:
                    heapq.heappush(heap, (distance + incoming.getLength(), name))
        if not reached:
            raise ValueError('Kinu bridge without a frozen-network approach: ' + edge.getID())
        nearest = min(d for d, _ in reached)
        for distance, name in sorted(set(r for r in reached if r[0] == nearest)):
            row = dict(terminal_id='kinu_foot_' + name.replace('#', '_'), edge_id=name,
                       exit_kind=spec['exit_kind'], bridge_edge_id=edge.getID(),
                       bridge_type=edge.getType(), bridge_start_lon=round(start[0], 6),
                       bridge_start_lat=round(start[1], 6), upstream_m=distance,
                       edge_length_m=passenger_nodes[name]['length'])
            (rows if _reaches(graph, origin_edges, name) else unreachable).append(row)
    if not rows:
        raise ValueError('No Kinu bridge foot found')
    return rows, unreachable


def direction_table(survey_root, spec, terminals, feet):
    """K3 direction of every exit: flood-classified exits by bearing, bridge feet by registration."""
    exits = {t['terminal_id']: t['edge_id'] for t in terminals if t['kind'] == 'boundary_exit'}
    rows = []
    for line, row in _rows(Path(survey_root) / spec['source']):
        if exits.get(row['terminal_id']) != row['edge_id']:
            raise ValueError('K3 direction table names an unknown exit ' + row['terminal_id'])
        bearing = float(row[spec['bearing_column']])
        rows.append(dict(terminal_id=row['terminal_id'], edge_id=row['edge_id'], exit_kind='flood_classified',
                         direction=sector(bearing, spec['sectors_deg']), bearing_deg=bearing,
                         source=f"{spec['source']}:{line}"))
    if sorted(r['terminal_id'] for r in rows) != sorted(exits):
        raise ValueError('K3 direction table must cover every registered exit once')
    for foot in feet:
        if foot['terminal_id'] in exits:
            raise ValueError('Bridge foot ID collides with a registered exit')
        rows.append(dict(terminal_id=foot['terminal_id'], edge_id=foot['edge_id'], exit_kind=foot['exit_kind'],
                         direction=spec['bridge_foot']['direction'], bearing_deg='', source=FILES['feet']))
    return rows


def _heading_change(edge, nxt):
    """Turn angle in degrees between the last segment of edge and the first segment of nxt."""
    import math
    (ax, ay), (bx, by) = edge.getShape()[-2:]
    (cx, cy), (dx, dy) = nxt.getShape()[:2]
    first, second = math.atan2(bx - ax, by - ay), math.atan2(dx - cx, dy - cy)
    return abs((math.degrees(second - first) + 180) % 360 - 180)


def figure40_sites(survey_root, spec, frozen_net, start):
    """Comparable corridors split into flows by edge connectivity, not by each edge's bearing.

    Corridor edges are linked when one follows the other in the frozen network and the turn between
    them is at most max_turn_deg, so a U-turn or a cross street never joins the two carriageways.
    Each connected flow is labelled east or west by the net eastward displacement of its edges
    (start to end of every edge, summed), so opposite lanes on north-south parts stay apart. Groups
    whose net displacement is below min_flow_east_m are junction connectors and are not sites.
    """
    by_corridor = {}
    for line, row in _rows(Path(survey_root) / spec['source']):
        if row['corridor'] in spec['corridors']:
            by_corridor.setdefault(row['corridor'], []).append((line, row))
    sites, excluded = {}, {}
    for corridor, members in sorted(by_corridor.items()):
        ids = {row['edge_id'] for _, row in members if frozen_net.hasEdge(row['edge_id'])}
        # JD-20261213-v2-verify1 item 2: an edge no vehicle can pass through is not a passage section.
        for e in sorted(ids):
            edge = frozen_net.getEdge(e)
            reasons = [reason for reason, bad in (
                ('dead_end_no_outgoing_edge', not edge.getOutgoing()),
                ('no_incoming_edge', not edge.getIncoming())) if bad]
            if reasons:
                excluded[e] = dict(edge_id=e, corridor=corridor, length_m=round(edge.getLength(), 2), reasons=reasons)
        ids -= set(excluded)
        links, forward = {e: set() for e in ids}, {e: set() for e in ids}
        for e in ids:
            edge = frozen_net.getEdge(e)
            for nxt in edge.getOutgoing():
                if nxt.getID() in ids and _heading_change(edge, nxt) <= spec['max_turn_deg']:
                    links[e].add(nxt.getID())
                    links[nxt.getID()].add(e)
                    forward[e].add(nxt.getID())
        seen = set()
        for first in sorted(ids):
            if first in seen:
                continue
            group, stack = {first}, [first]
            while stack:
                for f in links[stack.pop()] - group:
                    group.add(f)
                    stack.append(f)
            seen |= group
            # A section edge shorter than min_length_m at either end of a flow is passed within one step,
            # so it cannot mark where a passage starts or ends; it is trimmed (inner short edges stay).
            while True:
                ends = {e for e in group if not any(e in forward[f] for f in group) or not forward[e] & group}
                short = sorted(e for e in ends if frozen_net.getEdge(e).getLength() < spec['min_length_m'])
                if not short or len(short) == len(group):
                    break
                for e in short:
                    group.discard(e)
                    excluded[e] = dict(edge_id=e, corridor=corridor, length_m=round(frozen_net.getEdge(e).getLength(), 2),
                                       reasons=['short_end_edge_shorter_than_min_length_m'])
            east = sum(frozen_net.getEdge(e).getToNode().getCoord()[0] - frozen_net.getEdge(e).getFromNode().getCoord()[0]
                       for e in group)
            if abs(east) < spec['min_flow_east_m']:
                continue  # junction connector or side street, not a carriageway flow
            heading = 'east' if east > 0 else 'west'
            site = sites.setdefault(f'{corridor}_{heading}', dict(
                site_id=f'{corridor}_{heading}', window_start_sec=clock_sec(spec['window_clock'][0], start),
                window_end_sec=clock_sec(spec['window_clock'][1], start), edges=[], source_rows=[], flows=[]))
            # A passage enters on a section edge with no section predecessor and leaves on one with no
            # section successor (directed links of the frozen network under the turn rule above).
            site['flows'].append(dict(
                edges=sorted(group), east_displacement_m=round(east, 1),
                entry_edges=sorted(e for e in group if not any(e in forward[f] for f in group)),
                exit_edges=sorted(e for e in group if not forward[e] & group),
                length_m=round(sum(frozen_net.getEdge(e).getLength() for e in group), 2)))
            for line, row in members:
                if row['edge_id'] in group and row['stub'] != 'True':
                    site['edges'].append(row['edge_id'])
                    site['source_rows'].append(line)
    sites = {k: v for k, v in sites.items() if v['edges']}
    if not sites:
        raise ValueError('No comparable Figure 40 site')
    return dict(sites=[sites[k] for k in sorted(sites)], not_comparable=spec['not_comparable'],
                excluded_edges=[excluded[k] for k in sorted(excluded)])

def write_tables(folder, survey_root, research_root, cfg, terminals, origin_ids, graph, horizon, hdf_path,
                 start_jst, quarantine, origin_edges):
    import sumolib
    from pyproj import CRS, Transformer
    from scripts.jdrt_v2_outside import kinu_centerline

    start = start_clock(start_jst)
    zones, curves = departure_tables(survey_root, cfg['departure'], origin_ids, horizon, start)
    write_table(folder / FILES['zones'], zones)
    write_table(folder / FILES['curves'], curves)
    classification = cfg['outflow']['accepted_boundary_classification']
    foot_spec = classification['bridge_foot']
    source_net = sumolib.net.readNet(str(Path(research_root) / foot_spec['source_net']), withInternal=False)
    source_succ = {e.getID(): {n.getID() for n in e.getOutgoing()} for e in source_net.getEdges()}
    kept, dropped, sections = admin_closure_table(survey_root, cfg['administrative_closure_edges'], graph,
                                                  quarantine, source_succ)
    write_table(folder / FILES['admin'], kept)
    if dropped:
        write_table(folder / FILES['admin_dropped'], dropped)
    write_table(folder / FILES['admin_sections'], sections)
    line, projection = kinu_centerline(hdf_path)
    project = Transformer.from_crs(CRS.from_epsg(4326), CRS.from_wkt(projection), always_xy=True)
    feet, unreachable = bridge_feet(foot_spec, source_net, line, project, graph, origin_edges)
    write_table(folder / FILES['feet'], feet)
    if unreachable:
        write_table(folder / FILES['feet_unreachable'], unreachable)
    write_table(folder / FILES['directions'], direction_table(survey_root, classification, terminals, feet))
    frozen_net = sumolib.net.readNet(str(folder / 'bounded.net.xml'), withInternal=False)
    with (folder / FILES['figure40']).open('x', encoding='utf-8') as stream:
        json.dump(figure40_sites(survey_root, cfg['figure40_edges'], frozen_net, start), stream,
                  ensure_ascii=False, indent=1)
    sources = [cfg['departure'][k]['source'] for k in ('zones', 'curves', 'denominator_and_missing_policy')]
    sources += [cfg['administrative_closure_edges']['source'], classification['source'],
                cfg['figure40_edges']['source']]
    summary = dict(admin_sections=sections, admin_dropped=len(dropped), feet_unreachable=len(unreachable))
    return sorted(set(sources)), feet, frozen_net, summary


def _read(path):
    with Path(path).open(encoding='utf-8', newline='') as stream:
        return list(csv.DictReader(stream))


def load_for_setting(directory, v2, setting):
    """Tables of one modern setting, as the executor and the validator use them."""
    zones = {r['origin_id']: r['zone'] for r in _read(directory / FILES['zones'])}
    curves = {}
    for row in _read(directory / FILES['curves']):
        if row['version'] == setting['departure_version']:
            curve = curves.setdefault(row['zone'], dict(points=[], eventual_fraction=float(row['eventual_fraction'])))
            curve['points'].append([int(row['time_sec']), float(row['probability'])])
    admin = [dict(edge_id=r['edge_id'], mode=r['mode'], closure_sec=int(r['closure_sec']))
             for r in _read(directory / FILES['admin']) if r['version'] == setting['admin_closure_version']]
    if not curves or not admin:
        raise ValueError('Setting version selects no departure curve or no administrative closure')
    background, dropped = None, []
    if (directory / FILES['background']).exists():
        rows = [dict(entry_edge=r['entry_edge'], exit_edge=r['exit_edge'], class_id=r['class_id'],
                     count=int(r['count']), hour_start_sec=int(r['hour_start_sec']))
                for r in _read(directory / FILES['background'])]
        # JD-20261213 item 5: no background car from or to an end that is closed at the start.
        closed = start_closed_edges(_read(directory / 'hazard.csv'), _read(directory / FILES['admin']),
                                    setting['admin_closure_version'])
        background, dropped = split_background(rows, closed)
    return dict(zones=zones, curves=curves, admin=admin, background_dropped=dropped,
                directions={r['terminal_id']: r['direction'] for r in _read(directory / FILES['directions'])},
                feet=_read(directory / FILES['feet']), background=background,
                vehicle_types=v2['background_vehicle_types']['versions'][setting['vehicle_type_version']])


def stop_dwell(spec, people, first_person_sec):
    """P: a stop costs the v1 first-person time (boarding or alighting) plus the time of each further person."""
    if type(people) is not int or people < 1:
        raise ValueError('A stop serves at least one person')
    return first_person_sec + spec['additional_person_sec'] * (people - 1)


def foot_position(length_m):
    """Car stop position on a foot edge: one metre before its end, as for the registered exits."""
    return max(0., float(length_m) - 1.)


def start_closed_edges(hazard_rows, admin_rows, version):
    """Passenger edges closed at the simulation start (closure_sec <= 0): hazard rows and the
    administrative rows of one closure version. Value: the closure source(s) of the edge."""
    closed = {}
    for row in hazard_rows:
        if row['mode'] == 'passenger' and row['closure_sec'] != '' and int(row['closure_sec']) <= 0:
            closed.setdefault(row['edge_id'], set()).add('hazard')
    for row in admin_rows:
        if row['version'] == version and row['mode'] == 'passenger' and int(row['closure_sec']) <= 0:
            closed.setdefault(row['edge_id'], set()).add('admin:' + row['section'])
    return {edge: ';'.join(sorted(sources)) for edge, sources in closed.items()}


def split_background(rows, closed):
    """Keep background rows whose entry and exit are open at the start; return (kept, dropped)."""
    kept, dropped = [], []
    for row in rows:
        reasons = [side for side, edge in (('entry', row['entry_edge']), ('exit', row['exit_edge'])) if edge in closed]
        if reasons:
            dropped.append(dict(row, reason='+'.join(r + '_closed_at_start' for r in reasons)))
        else:
            kept.append(row)
    return kept, dropped


def start_closure_record(folder, versions):
    """Write the closed background ends and the dropped background rows of every closure version."""
    ends = _read(folder / FILES['endpoints'])
    end_of = {(r['role'], r['edge_id']): r['end_id'] for r in ends}
    rows = [dict(entry_edge=r['entry_edge'], exit_edge=r['exit_edge'], class_id=r['class_id'],
                 count=int(r['count']), hour_start_sec=int(r['hour_start_sec']))
            for r in _read(folder / FILES['background'])]
    hazard, admin = _read(folder / 'hazard.csv'), _read(folder / FILES['admin'])
    closed_rows, dropped_rows, summary = [], [], {}
    total = sum(r['count'] for r in rows)
    for version in versions:
        closed = start_closed_edges(hazard, admin, version)
        for end in ends:
            if end['edge_id'] in closed:
                closed_rows.append(dict(admin_closure_version=version, end_id=end['end_id'], role=end['role'],
                                        edge_id=end['edge_id'], closure_source=closed[end['edge_id']]))
        kept, dropped = split_background(rows, closed)
        for row in dropped:
            dropped_rows.append(dict(admin_closure_version=version, entry_end=end_of[('entry', row['entry_edge'])],
                                     exit_end=end_of[('exit', row['exit_edge'])], **row))
        lost = sum(r['count'] for r in dropped)
        summary[version] = dict(closed_ends=sorted({end_of[(r['role'], r['edge_id'])] for r in ends
                                                    if r['edge_id'] in closed}),
                                dropped_rows=len(dropped), dropped_vehicles=lost, registered_vehicles=total,
                                kept_vehicles=total - lost, dropped_share=round(lost / total, 4))
    write_table(folder / FILES['closed_ends'], closed_rows)
    write_table(folder / FILES['background_dropped'], dropped_rows)
    return summary