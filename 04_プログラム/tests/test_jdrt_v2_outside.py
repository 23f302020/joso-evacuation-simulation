import tempfile
import unittest
import zipfile
from pathlib import Path

from scripts.jdrt_v2_outside import extent, kml_lines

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


if __name__ == '__main__':
    unittest.main()
