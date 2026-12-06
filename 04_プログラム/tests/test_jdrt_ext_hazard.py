"""Test closure boundaries and the preservation of raw CSV records."""

from pathlib import Path
import tempfile
import unittest

from scripts.jdrt_ext_hazard import HEADER, derive_hazard, verify_hazard
from scripts.jdrt_ext_depth_speed import limit_depth_m
from scripts.jdrt_ext_depth_series import _temporary_directory


class HazardTest(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(_temporary_directory(tempfile.gettempdir()))
        self.parent = root / "hazard.csv"
        self.depth = root / "edge_depth_series.csv"
        self.child = root / "derived.csv"
        self.passenger = b'"car,edge","passenger",0,0,0,0.6,0.8,02,0.50\r\n'
        self.parent.write_bytes(
            b"\xef\xbb\xbf" + b",".join(HEADER) + b"\r\n" + self.passenger
            + b'"initial",pedestrian,"0","0","0",0.7,0.7,2,"0.1"\r\n'
            + b'"cross,edge",pedestrian,300,0,300,0.0,0.7,3,0.1\n'
            + b'dry,pedestrian,,,,0.0,0.0,1,0.1'
        )
        header = ",".join(["edge_id", "mode", *(f"t{t}" for t in range(0, 21601, 300))])
        records = [
            header,
            '"car,edge",passenger,' + ",".join(["0.6"] * 73),
            "initial,pedestrian," + ",".join(["0.7"] + ["0.0"] * 72),
            '"cross,edge",pedestrian,' + ",".join(
                ["0.0", "0.1", repr(limit_depth_m()), "0.7"] + ["0.0"] * 69
            ),
            "dry,pedestrian," + ",".join(["0.0"] * 73),
        ]
        self.depth.write_text("\n".join(records) + "\n", encoding="utf-8")

    def test_quote_bom_newline_and_boundaries(self):
        self.assertEqual(derive_hazard(self.parent, self.depth, 0.1), self.parent.read_bytes())
        threshold = limit_depth_m()
        value = repr(threshold).encode("ascii")
        actual = derive_hazard(self.parent, self.depth, threshold)
        self.assertEqual(actual, self.parent.read_bytes().replace(b',3,0.1', b',3,' + value)
                         .replace(b",300,0,300,", b",600,300,600,")
                         .replace(b',2,"0.1"', b',2,"' + value + b'"')
                         .replace(b",1,0.1", b",1," + value))
        self.assertIn(self.passenger, actual)
        self.child.write_bytes(actual)
        verify_hazard(self.parent, self.depth, threshold, self.child)
        self.child.write_bytes(actual.replace(b",600,300,600,", b",900,600,900,"))
        with self.assertRaisesRegex(ValueError, "expected derivation"):
            verify_hazard(self.parent, self.depth, threshold, self.child)

    def test_requires_matching_pedestrian_edges(self):
        data = self.depth.read_bytes()
        self.depth.write_bytes(data.replace(b"dry,pedestrian,", b"other,pedestrian,"))
        with self.assertRaisesRegex(ValueError, "Missing pedestrian"):
            derive_hazard(self.parent, self.depth, 0.1)
        self.depth.write_bytes(data + data.splitlines()[-1].replace(b"dry,", b"extra,") + b"\n")
        with self.assertRaisesRegex(ValueError, "coverage differs"):
            derive_hazard(self.parent, self.depth, 0.1)


if __name__ == "__main__":
    unittest.main()
