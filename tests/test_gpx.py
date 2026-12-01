import io
import unittest
from datetime import datetime, timezone
from pathlib import Path

from camplotter import GpxError, Waypoint, load_gpx, parse_gpx
from camplotter.cli import main

DATA = Path(__file__).parent / "data"


class KomootTests(unittest.TestCase):
    def setUp(self):
        self.gpx = load_gpx(DATA / "komoot_tour.gpx")

    def test_metadata(self):
        self.assertEqual(self.gpx.name, "Peak District loop")
        self.assertEqual(self.gpx.creator, "https://www.komoot.de")
        self.assertEqual(self.gpx.version, "1.1")

    def test_track_points(self):
        self.assertEqual(len(self.gpx.tracks), 1)
        self.assertEqual(self.gpx.routes, [])
        pts = self.gpx.tracks[0].points
        self.assertEqual(len(pts), 3)
        self.assertEqual((pts[0].lat, pts[0].lon), (53.343, -1.778))
        self.assertEqual(pts[0].ele, 210.5)
        self.assertEqual(pts[0].time, datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc))

    def test_length(self):
        # 0.018 degrees of latitude is about 2.0 km
        self.assertAlmostEqual(self.gpx.length_m, 2001.5, delta=2)

    def test_bounds(self):
        self.assertEqual(self.gpx.bounds(), (53.343, -1.778, 53.361, -1.778))


class StravaTests(unittest.TestCase):
    def setUp(self):
        self.gpx = load_gpx(DATA / "strava_activity.gpx")

    def test_name_falls_back_to_track_name(self):
        self.assertEqual(self.gpx.name, "Morning Ride")

    def test_segments_kept_separate(self):
        track = self.gpx.tracks[0]
        self.assertEqual([len(s) for s in track.segments], [2, 2])
        self.assertEqual(len(self.gpx.lines()), 2)
        self.assertEqual(self.gpx.point_count, 4)

    def test_gap_between_segments_not_counted(self):
        track = self.gpx.tracks[0]
        flat = track.points
        from camplotter.gpx import polyline_length_m
        self.assertLess(track.length_m, polyline_length_m(flat))

    def test_extensions_ignored(self):
        self.assertEqual(self.gpx.tracks[0].points[0].ele, 12.4)


class GarminTests(unittest.TestCase):
    def setUp(self):
        self.gpx = load_gpx(DATA / "garmin_course.gpx")

    def test_route(self):
        self.assertEqual(self.gpx.tracks, [])
        self.assertEqual(len(self.gpx.routes), 1)
        route = self.gpx.routes[0]
        self.assertEqual(route.kind, "route")
        self.assertEqual(route.name, "Lake District overnighter")
        self.assertEqual(len(route.points), 3)
        self.assertEqual(len(self.gpx.lines()), 1)

    def test_waypoint(self):
        self.assertEqual(len(self.gpx.waypoints), 1)
        w = self.gpx.waypoints[0]
        self.assertIsInstance(w, Waypoint)
        self.assertEqual(w.name, "Water stop")
        self.assertEqual(w.desc, "Tap by the church")
        self.assertEqual(w.sym, "Drinking Water")
        self.assertEqual(w.type, "Water")
        self.assertEqual(w.ele, 150.0)


class OddFileTests(unittest.TestCase):
    def test_gpx10_name_and_bad_values(self):
        gpx = load_gpx(DATA / "gpx10_with_name.gpx")
        self.assertEqual(gpx.version, "1.0")
        self.assertEqual(gpx.name, "Tour de l'Été")
        pts = gpx.tracks[0].points
        self.assertEqual(len(pts), 2)
        self.assertIsNone(pts[1].ele)   # "bad" elevation is dropped, not fatal
        self.assertIsNone(pts[1].time)  # so is a bad timestamp

    def test_bom_and_no_namespace(self):
        gpx = load_gpx(DATA / "bom_no_namespace.gpx")
        self.assertEqual(gpx.name, "Café run")
        self.assertEqual(gpx.point_count, 2)

    def test_file_object_and_string_input(self):
        raw = (DATA / "komoot_tour.gpx").read_bytes()
        self.assertEqual(load_gpx(io.BytesIO(raw)).point_count, 3)
        self.assertEqual(parse_gpx(raw.decode("utf-8")).point_count, 3)

    def test_empty_track_is_allowed(self):
        gpx = parse_gpx('<gpx version="1.1"><trk><trkseg/></trk></gpx>')
        self.assertEqual(gpx.point_count, 0)
        self.assertEqual(gpx.lines(), [])
        self.assertIsNone(gpx.bounds())


class ErrorTests(unittest.TestCase):
    def assertGpxError(self, data, fragment):
        with self.assertRaises(GpxError) as cm:
            parse_gpx(data)
        self.assertIn(fragment, str(cm.exception))

    def test_empty(self):
        self.assertGpxError(b"  \n", "empty")

    def test_not_xml(self):
        self.assertGpxError(b"hello", "Not valid XML")

    def test_not_gpx(self):
        self.assertGpxError(b"<kml></kml>", "Not a GPX file")

    def test_missing_lat(self):
        self.assertGpxError('<gpx><wpt lon="1"/></gpx>', "missing the lat")

    def test_non_numeric(self):
        self.assertGpxError('<gpx><rte><rtept lat="x" lon="1"/></rte></gpx>', "non-numeric")

    def test_out_of_range(self):
        self.assertGpxError('<gpx><trk><trkseg><trkpt lat="91" lon="0"/></trkseg></trk></gpx>',
                            "out-of-range")


class CliTests(unittest.TestCase):
    def test_info_runs_on_all_samples(self):
        files = sorted(str(p) for p in DATA.glob("*.gpx"))
        out = io.StringIO()
        from contextlib import redirect_stdout
        with redirect_stdout(out):
            self.assertEqual(main(["info", *files]), 0)
        self.assertIn("Peak District loop", out.getvalue())


if __name__ == "__main__":
    unittest.main()
