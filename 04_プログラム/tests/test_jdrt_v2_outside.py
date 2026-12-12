import tempfile
import unittest
import zipfile
from pathlib import Path

from scripts.jdrt_v2_outside import extent, kml_lines, signed_edge_distance

KML = """<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2"><Document>
<Placemark><name>extent</name><LineString><coordinates>0,0 10,0 10,10</coordinates></LineString></Placemark>
<Placemark><name>extent</name><LineString><coordinates>10,10 0,10 0,0</coordinates></LineString></Placemark>
<Placemark><name>破堤箇所</name><LineString><coordinates>0,0 50,50</coordinates></LineString></Placemark>
</Document></kml>"""


class OutsideTests(unittest.TestCase):
    def test_lines_are_merged_into_one_ring_and_breach_marks_are_not_extents(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'fixture.zip'
            with zipfile.ZipFile(path, 'w') as archive:
                archive.writestr('folder/view.kml', KML.encode('utf-8'))
                archive.writestr('folder/readme.txt', b'not a kml')
            lines = kml_lines(path)
        (key, rows), = lines.items()
        self.assertEqual((key, len(rows)), ('view.kml', 3))
        polygon, info = extent(rows, lambda x, y: (x, y))
        self.assertEqual((info['lines'], info['merged_chains'], info['closed_chains']), (2, 1, 1))
        self.assertAlmostEqual(polygon.area, 100)

    def test_open_chain_is_closed_by_its_chord(self):
        polygon, info = extent([('extent', [(0, 0), (10, 0), (10, 10)])], lambda x, y: (x, y))
        self.assertEqual(info['closed_chains'], 0)
        self.assertAlmostEqual(polygon.area, 50)

    def test_hull_does_not_depend_on_the_chord(self):
        # A U-shaped open chain: the chord closes it as a square; the hull is the same square,
        # while a breach mark outside it is still not an extent.
        lines = [('extent', [(0, 10), (0, 0), (10, 0), (10, 10)]), ('破堤', [(0, 0), (50, 50)])]
        chord, _ = extent(lines, lambda x, y: (x, y))
        hull, _ = extent(lines, lambda x, y: (x, y), 'hull')
        self.assertAlmostEqual(chord.area, 100)
        self.assertAlmostEqual(hull.area, 100)
        # A separate short line is dropped by the chord rule but widens the hull (an upper bound).
        bent = [('extent', [(0, 0), (10, 0), (10, 10)]), ('extent', [(20, 20), (20, 21)])]
        self.assertGreater(extent(bent, lambda x, y: (x, y), 'hull')[0].area,
                           extent(bent, lambda x, y: (x, y))[0].area)
        with self.assertRaises(ValueError):
            extent(lines, lambda x, y: (x, y), 'guess')

    def test_signed_edge_distance(self):
        from shapely.geometry import Point, box

        square = box(0, 0, 10, 10)
        self.assertAlmostEqual(signed_edge_distance(square, Point(5, 2)), -2)
        self.assertAlmostEqual(signed_edge_distance(square, Point(13, 5)), 3)
        self.assertAlmostEqual(signed_edge_distance(square, Point(10, 5)), 0)

    def test_exit_versions_map_to_computed_columns(self):
        from scripts.jdrt_v2_inputs import version_column

        self.assertEqual(version_column({'max_buffer_m': 0}), 'eligible_baseline')
        self.assertEqual(version_column({'max_buffer_m': 50}), 'eligible_max_buffer_50m')
        with self.assertRaises(ValueError):
            version_column({'max_buffer_m': -1})


if __name__ == '__main__':
    unittest.main()
