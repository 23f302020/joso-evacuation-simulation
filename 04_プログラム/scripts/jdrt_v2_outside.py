"""Classify the model boundary exits against the GSI estimated-inundation KML (read-only sources).

Each KML file holds LineStrings. Lines of one file are merged; open chains are closed by the
straight chord between their ends (the omitted side follows a river levee in the source maps).
Placemarks naming overtopping/breach points or a photo-coverage limit are not extents.
Two views are kept: the 2015-09-10 18:00 estimate and the union of every time point (Joso and
Bando). An exit point inside a polygon is `inside`. An exit on the Kinu side of the hydraulic
domain leads across the Kinu to its right bank, which the Joso KML does not survey: `unknown`.
Every other exit is `outside`. Only exits `outside` in both views are eligible destinations.
"""
import csv
import zipfile
from xml.etree import ElementTree as ET

EXCLUDED_PLACEMARKS = ('越水', '破堤', '北限')
VIEW_1800 = '常総地区の推定浸水範囲_201509101800.kml'
UTM = 32654
FIELDS = ('terminal_id', 'edge_id', 'longitude', 'latitude', 'kinu_centerline_m', 'side',
          'inside_1800', 'distance_1800_m', 'flood_status_1800',
          'inside_max', 'distance_max_m', 'flood_status_max', 'eligible_destination')


def kml_lines(zip_path):
    """{kml file name: [(placemark name, [(lon, lat), ...]), ...]}; member names are cp932."""
    files = {}
    with zipfile.ZipFile(zip_path) as archive:
        for info in archive.infolist():
            name = info.filename
            if not info.flag_bits & 0x800:
                name = name.encode('cp437').decode('cp932')
            name = name.rsplit('/', 1)[-1]
            if not name.endswith('.kml'):
                continue
            root = ET.fromstring(archive.read(info))
            ns = root.tag.split('}')[0] + '}'
            lines = []
            for placemark in root.iter(ns + 'Placemark'):
                label = placemark.find(ns + 'name')
                label = label.text if label is not None and label.text else ''
                for line in placemark.iter(ns + 'LineString'):
                    points = [tuple(map(float, item.split(',')[:2]))
                              for item in line.find(ns + 'coordinates').text.split()]
                    lines.append((label, points))
            files[name] = lines
    return files


def extent_lines(lines, project):
    """Projected extent lines, without breach/overtopping marks or the photo-coverage limit."""
    from shapely.geometry import LineString

    return [LineString([project(*p) for p in points]) for label, points in lines
            if len(points) > 1 and not any(word in label for word in EXCLUDED_PLACEMARKS)]


def extent(lines, project, closure='chord'):
    """Extent polygon of one KML file.

    closure='chord' (the registered rule): merged chains, open ones closed by their end-to-end chord.
    closure='hull' (sensitivity): convex hull of every kept line; it does not assume how an open
    chain closes, and it contains any region bounded by the drawn lines plus a straight closure.
    """
    from shapely.geometry import MultiLineString, Polygon
    from shapely.ops import linemerge, unary_union
    from shapely.validation import make_valid

    kept = extent_lines(lines, project)
    merged = linemerge(kept)
    pieces = list(merged.geoms) if hasattr(merged, 'geoms') else [merged]
    info = dict(lines=len(kept), merged_chains=len(pieces), closed_chains=sum(piece.is_ring for piece in pieces))
    if closure == 'hull':
        return MultiLineString(kept).convex_hull, info
    if closure != 'chord':
        raise ValueError('Unknown extent closure')
    rings = [make_valid(Polygon(piece.coords)) for piece in pieces if len(piece.coords) >= 3]
    return unary_union(rings), info


def kinu_centerline(hdf_path):
    import h5py
    from shapely.geometry import LineString

    with h5py.File(hdf_path, 'r') as source:
        geometry = source['Geometry']
        names = [n.decode().strip() for n in geometry['River Centerlines/River Names'][:]]
        if names != ['Kinugawa']:
            raise ValueError(f'Unexpected river centerlines {names}')
        projection = source.attrs['Projection'].decode()
        line = LineString(geometry['River Centerlines/Polyline Points'][:])
    return line, projection


def classify(exits, kml_zips, hdf_path, kinu_side_m):
    from pyproj import CRS, Transformer
    from shapely.geometry import Point
    from shapely.ops import unary_union

    centerline, projection = kinu_centerline(hdf_path)
    if CRS.from_wkt(projection).to_epsg() != UTM:
        raise ValueError('Hydraulic geometry is not in UTM 54N')
    project = Transformer.from_crs(4326, UTM, always_xy=True).transform
    views, summary = {}, {}
    for zip_path in kml_zips:
        for name, lines in kml_lines(zip_path).items():
            views[name], info = extent(lines, project)
            summary[name] = dict(info, area_km2=round(views[name].area / 1e6, 3), source=zip_path.name)
    if VIEW_1800 not in views:
        raise ValueError('The 2015-09-10 18:00 estimate is missing')
    union = unary_union(list(views.values()))
    rows = []
    for row in exits:
        point = Point(project(float(row['longitude']), float(row['latitude'])))
        to_kinu = centerline.distance(point)
        side = 'kinu_side' if to_kinu < kinu_side_m else 'non_kinu_side'
        result = dict(terminal_id=row['terminal_id'], edge_id=row['edge_id'], longitude=row['longitude'],
                      latitude=row['latitude'], kinu_centerline_m=round(to_kinu, 1), side=side)
        for key, polygon in (('1800', views[VIEW_1800]), ('max', union)):
            inside = polygon.contains(point)
            result['inside_' + key] = inside
            result['distance_' + key + '_m'] = round(polygon.distance(point), 1)
            result['flood_status_' + key] = 'inside' if inside else 'unknown' if side == 'kinu_side' else 'outside'
        result['eligible_destination'] = all(result['flood_status_' + k] == 'outside' for k in ('1800', 'max'))
        rows.append(result)
    near = [r['kinu_centerline_m'] for r in rows if r['side'] == 'kinu_side']
    far = [r['kinu_centerline_m'] for r in rows if r['side'] != 'kinu_side']
    return rows, dict(views=summary, union_area_km2=round(union.area / 1e6, 3), kinu_side_threshold_m=kinu_side_m,
                      kinu_side_max_m=max(near, default=None), non_kinu_side_min_m=min(far, default=None),
                      counts={k: _count(rows, 'flood_status_' + k) for k in ('1800', 'max')},
                      by_side={s: _count([r for r in rows if r['side'] == s], 'flood_status_max')
                               for s in ('kinu_side', 'non_kinu_side')},
                      eligible=sum(r['eligible_destination'] for r in rows))


def _count(rows, field):
    counts = {}
    for row in rows:
        counts[row[field]] = counts.get(row[field], 0) + 1
    return dict(sorted(counts.items()))


def write_classification(path, rows):
    with path.open('x', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS, lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)


def eligible_exits(path):
    with path.open(encoding='utf-8', newline='') as stream:
        return {r['terminal_id'] for r in csv.DictReader(stream) if r['eligible_destination'] == 'True'}


def _polygonal(geometry):
    from shapely.ops import unary_union

    parts = getattr(geometry, 'geoms', [geometry])
    return unary_union([part for part in parts if part.geom_type in ('Polygon', 'MultiPolygon')])


def signed_edge_distance(geometry, point):
    """Distance in metres from the extent edge: negative inside, positive outside."""
    if geometry.contains(point):
        return -_polygonal(geometry).boundary.distance(point)
    return geometry.distance(point)


def sensitivity(exits, kml_zips, hdf_path, kinu_side_m, buffers_m):
    """Alternative eligibility rules for the boundary exits; the registered rule is unchanged.

    Versions (each keeps the Kinu-side `unknown` rule):
    - baseline: registered rule, outside the chord-closed 18:00 view and the chord-closed union.
    - max_buffer_<d>m: farther than d metres from the chord-closed union (18:00 is inside the union).
    - hull_max: outside the union of per-file convex hulls (no chord closure is assumed).
    - view_1800: outside the chord-closed 18:00 view only.
    """
    from pyproj import CRS, Transformer
    from shapely.geometry import MultiLineString, Point
    from shapely.ops import unary_union

    if not buffers_m or any(d <= 0 for d in buffers_m) or len(set(buffers_m)) != len(buffers_m):
        raise ValueError('Buffers must be distinct positive distances')
    centerline, projection = kinu_centerline(hdf_path)
    if CRS.from_wkt(projection).to_epsg() != UTM:
        raise ValueError('Hydraulic geometry is not in UTM 54N')
    project = Transformer.from_crs(4326, UTM, always_xy=True).transform
    chord, hull, drawn = {}, {}, []
    for zip_path in kml_zips:
        for name, lines in kml_lines(zip_path).items():
            chord[name], _ = extent(lines, project)
            hull[name], _ = extent(lines, project, 'hull')
            drawn.extend(extent_lines(lines, project))
    if VIEW_1800 not in chord:
        raise ValueError('The 2015-09-10 18:00 estimate is missing')
    max_chord, max_hull = unary_union(list(chord.values())), unary_union(list(hull.values()))
    drawn = MultiLineString(drawn)
    versions = ['baseline', *(f'max_buffer_{d:g}m' for d in buffers_m), 'hull_max', 'view_1800']
    rows = []
    for row in exits:
        point = Point(project(float(row['longitude']), float(row['latitude'])))
        to_kinu = centerline.distance(point)
        open_side = to_kinu >= kinu_side_m
        result = dict(terminal_id=row['terminal_id'], edge_id=row['edge_id'],
                      side='non_kinu_side' if open_side else 'kinu_side', kinu_centerline_m=round(to_kinu, 1),
                      edge_max_chord_m=round(signed_edge_distance(max_chord, point), 1),
                      edge_1800_chord_m=round(signed_edge_distance(chord[VIEW_1800], point), 1),
                      edge_max_hull_m=round(signed_edge_distance(max_hull, point), 1),
                      edge_1800_hull_m=round(signed_edge_distance(hull[VIEW_1800], point), 1),
                      nearest_drawn_line_m=round(drawn.distance(point), 1))
        outside_union = not max_chord.contains(point)
        result['eligible_baseline'] = open_side and outside_union and not chord[VIEW_1800].contains(point)
        for d in buffers_m:
            result[f'eligible_max_buffer_{d:g}m'] = open_side and outside_union and max_chord.distance(point) > d
        result['eligible_hull_max'] = open_side and not max_hull.contains(point)
        result['eligible_view_1800'] = open_side and not chord[VIEW_1800].contains(point)
        rows.append(result)
    base = {r['terminal_id'] for r in rows if r['eligible_baseline']}
    summary = {}
    for version in versions:
        chosen = {r['terminal_id'] for r in rows if r['eligible_' + version]}
        summary[version] = dict(eligible=len(chosen), added=sorted(chosen - base), removed=sorted(base - chosen))
    return rows, dict(versions=summary, buffers_m=list(buffers_m), kinu_side_threshold_m=kinu_side_m,
                      union_area_km2=dict(chord=round(max_chord.area / 1e6, 3), hull=round(max_hull.area / 1e6, 3)),
                      view_1800_area_km2=dict(chord=round(chord[VIEW_1800].area / 1e6, 3),
                                              hull=round(hull[VIEW_1800].area / 1e6, 3)))


def write_rows(path, rows):
    with path.open('x', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)