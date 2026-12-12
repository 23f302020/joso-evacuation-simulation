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


def extent(lines, project):
    from shapely.geometry import LineString, Polygon
    from shapely.ops import linemerge, unary_union
    from shapely.validation import make_valid

    kept = [LineString([project(*p) for p in points]) for label, points in lines
            if len(points) > 1 and not any(word in label for word in EXCLUDED_PLACEMARKS)]
    merged = linemerge(kept)
    pieces = list(merged.geoms) if hasattr(merged, 'geoms') else [merged]
    rings = [make_valid(Polygon(piece.coords)) for piece in pieces if len(piece.coords) >= 3]
    return unary_union(rings), dict(lines=len(kept), merged_chains=len(pieces),
                                   closed_chains=sum(piece.is_ring for piece in pieces))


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
