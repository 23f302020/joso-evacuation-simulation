import csv
import math
import tempfile
import unittest

from scripts.jdrt_ext_depth_speed import DepthSeries, limit_depth_m, speed_cap, speed_factor


class SpeedTests(unittest.TestCase):
    def test_dry_and_negative_depth(self):
        self.assertEqual(speed_factor(0), 1.0)
        self.assertEqual(speed_factor(-0.2), 1.0)
        self.assertEqual(speed_cap(0.58, 0), 0.58)

    def test_monotonic_to_limit(self):
        limit = limit_depth_m()
        factors = [speed_factor(limit * i / 1000) for i in range(1001)]
        self.assertTrue(all(a > b for a, b in zip(factors, factors[1:])))

    def test_reference_values(self):
        self.assertAlmostEqual(limit_depth_m(), math.sqrt(0.4), places=12)
        for depth, expected in ((0.2, 0.619), (0.4, 0.532), (limit_depth_m(), 0.430)):
            with self.subTest(depth=depth):
                self.assertAlmostEqual(speed_factor(depth), expected, places=3)
        self.assertAlmostEqual(speed_cap(0.58, 0.2), 0.58 * 0.619, places=3)


class DepthSeriesTests(unittest.TestCase):
    header = ["edge_id", "mode", *(f"t{sec}" for sec in range(0, 21601, 300))]

    def read_series(self, rows, header=None):
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="", suffix=".csv", delete_on_close=False,
        ) as stream:
            writer = csv.writer(stream)
            writer.writerow(self.header if header is None else header)
            writer.writerows(rows)
            stream.flush()
            return DepthSeries(stream.name)

    def setUp(self):
        threshold = limit_depth_m()
        self.crossing = ["crossing", "pedestrian", 0.1, threshold, 0.2, *([0.3] * 69), 0.4]
        self.initial = ["initial", "pedestrian", threshold, *([0.1] * 72)]
        self.dry = ["dry", "pedestrian", *([0] * 73)]
        self.vehicle = ["crossing", "passenger", *([2] * 73)]

    def test_grid_boundaries_and_range(self):
        series = self.read_series([self.vehicle, self.crossing])
        for sec, expected in (
            (-1, 0.1), (0, 0.1), (299.999, 0.1), (300, limit_depth_m()),
            (599.999, limit_depth_m()), (600, 0.2), (21599.999, 0.3),
            (21600, 0.4), (21601, 0.4),
        ):
            with self.subTest(sec=sec):
                self.assertEqual(series.depth("crossing", sec), expected)

    def test_first_inclusive_closure(self):
        series = self.read_series([self.crossing, self.initial, self.dry])
        threshold = limit_depth_m()
        self.assertEqual(series.closure_time("crossing", threshold), 300)
        self.assertEqual(series.closure_time("initial", threshold), 0)
        self.assertIsNone(series.closure_time("dry", threshold))

    def test_unknown_or_passenger_only_edge(self):
        series = self.read_series([self.vehicle])
        with self.assertRaises(KeyError):
            series.depth("crossing", 0)
        with self.assertRaises(KeyError):
            series.closure_time("unknown", limit_depth_m())

    def test_missing_columns(self):
        with self.assertRaises(ValueError):
            self.read_series([], header=self.header[:-1])
        with self.assertRaises(ValueError):
            self.read_series([self.dry[:-1]])

    def test_invalid_depth(self):
        for value in ("bad", "NaN", "inf"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.read_series([[*self.dry[:-1], value]])

    def test_duplicate_pedestrian_edge(self):
        with self.assertRaises(ValueError):
            self.read_series([self.crossing, self.crossing])


if __name__ == "__main__":
    unittest.main()
