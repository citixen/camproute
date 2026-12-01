import argparse
import contextlib
import csv
import io
import json
import math
import random
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from camproute import campsites as cs
from camproute import load_gpx
from camproute.cli import main, parse_distance
from camproute.geo import M_PER_DEG_LAT, RouteIndex, point_segment_distance_m
from camproute.gpx import GpxData, Path as GpxPath, Point
from camproute.overpass import OverpassClient, bbox_query

DATA = Path(__file__).parent / "data"


def straight_route(lat0=50.0, lon0=2.0, lat1=50.0, lon1=3.0, n=101):
    return [
        Point(lat0 + (lat1 - lat0) * i / (n - 1), lon0 + (lon1 - lon0) * i / (n - 1))
        for i in range(n)
    ]


def gpx_of(*lines):
    return GpxData(tracks=[GpxPath(kind="track", segments=[list(l) for l in lines])])


def offset(p, north_m=0.0, east_m=0.0):
    return Point(
        p.lat + north_m / M_PER_DEG_LAT,
        p.lon + east_m / (M_PER_DEG_LAT * math.cos(math.radians(p.lat))),
    )


class GeoTests(unittest.TestCase):
    def test_point_segment_perpendicular(self):
        a, b = Point(50.0, 2.0), Point(50.0, 2.1)
        p = offset(Point(50.0, 2.05), north_m=1000)
        d, t = point_segment_distance_m(p, a, b)
        self.assertAlmostEqual(d, 1000, delta=5)
        self.assertAlmostEqual(t, 0.5, delta=0.01)

    def test_point_segment_past_end(self):
        a, b = Point(50.0, 2.0), Point(50.0, 2.1)
        p = offset(b, east_m=2000)
        d, t = point_segment_distance_m(p, a, b)
        self.assertAlmostEqual(d, 2000, delta=10)
        self.assertEqual(t, 1.0)

    def test_index_distance_and_along(self):
        line = straight_route()
        index = RouteIndex([line], cell_m=5000)
        mid = line[50]
        near = index.nearest(offset(mid, north_m=3000), max_distance_m=5000)
        self.assertIsNotNone(near)
        self.assertAlmostEqual(near.distance_m, 3000, delta=10)
        self.assertAlmostEqual(near.along_m, index.length_m / 2, delta=50)

    def test_index_out_of_range(self):
        index = RouteIndex([straight_route()], cell_m=5000)
        p = offset(Point(50.0, 2.5), north_m=6000)
        self.assertIsNone(index.nearest(p, max_distance_m=5000))
        self.assertAlmostEqual(index.nearest(p).distance_m, 6000, delta=10)

    def test_index_matches_brute_force(self):
        rng = random.Random(1)
        line = [Point(50 + rng.uniform(-0.3, 0.3), 2 + i * 0.01) for i in range(200)]
        index = RouteIndex([line], cell_m=3000)
        for _ in range(300):
            p = Point(rng.uniform(49.6, 50.4), rng.uniform(1.9, 4.1))
            brute = min(point_segment_distance_m(p, a, b)[0] for a, b in zip(line, line[1:]))
            got = index.nearest(p, max_distance_m=3000)
            if brute <= 3000:
                self.assertIsNotNone(got)
                self.assertAlmostEqual(got.distance_m, brute, places=6)
            else:
                self.assertIsNone(got)

    def test_along_skips_gaps_between_lines(self):
        a = straight_route(50.0, 2.0, 50.0, 2.1, n=2)
        b = straight_route(50.0, 3.0, 50.0, 3.1, n=2)
        index = RouteIndex([a, b])
        near = index.nearest(Point(50.0, 3.0))
        self.assertAlmostEqual(near.along_m, index.length_m / 2, delta=1)


class PlanTests(unittest.TestCase):
    def assert_covered(self, lines, distance_m, samples=2000, seed=2):
        plan = cs.plan_search(lines, distance_m)
        rng = random.Random(seed)
        pts = [p for line in lines for p in line]
        for _ in range(samples):
            base = rng.choice(pts)
            ang = rng.uniform(0, 2 * math.pi)
            r = distance_m * math.sqrt(rng.random())
            p = offset(base, north_m=r * math.sin(ang), east_m=r * math.cos(ang))
            inside = any(s <= p.lat <= n and w <= p.lon <= e for s, w, n, e in plan.boxes)
            self.assertTrue(inside, f"{p} within {distance_m} m of the route is not covered")
        return plan

    def test_corridor_covers_route_buffer(self):
        diag = straight_route(51.3, 1.0, 46.6, 8.6, n=400)  # ~800 km diagonal
        plan = self.assert_covered([diag], 5000)
        self.assertLessEqual(len(plan.queries), 6)

    def test_corridor_covers_sparse_route(self):
        # Two points 150 km apart, like a hand-drawn <rte>.
        sparse = [Point(48.0, 2.0), Point(49.0, 3.2)]
        self.assert_covered([sparse], 2000)

    def test_corridor_covers_multiple_lines_and_large_distance(self):
        lines = [straight_route(45.0, 6.0, 45.2, 6.4), straight_route(46.0, 7.0, 45.6, 7.0)]
        self.assert_covered(lines, 20000)

    def test_query_area_limited(self):
        plan = cs.plan_search([straight_route(51.3, 1.0, 46.6, 8.6, n=400)], 20000)
        self.assertGreater(len(plan.queries), 1)
        self.assertLess(plan.area_km2, 800 * 60)  # corridor, not the whole bounding box

    def test_bbox_query(self):
        q = bbox_query([(50.0, 2.0, 50.1, 2.2)], ['["tourism"="camp_site"]'])
        self.assertEqual(
            q,
            '[out:json][timeout:180];(nwr["tourism"="camp_site"]'
            "(50.00000,2.00000,50.10000,2.20000););out center tags;",
        )

    def test_caravan_filter_included_on_request(self):
        line = straight_route(n=3)
        self.assertNotIn("caravan_site", cs.plan_search([line], 1000).queries[0])
        q = cs.plan_search([line], 1000, kinds=("camp_site", "caravan_site")).queries[0]
        self.assertIn('["tourism"="caravan_site"]', q)

    def test_bad_distance(self):
        with self.assertRaises(ValueError):
            cs.plan_search([straight_route()], 0)

    def test_amenities_in_same_queries_with_narrow_corridor(self):
        diag = [straight_route(51.3, 1.0, 46.6, 8.6, n=400)]  # ~800 km
        camps_only = cs.plan_search(diag, 20000)
        both = cs.plan_search(diag, 20000,
                              amenities={"toilets": 1000, "drinking_water": 500})
        # Toilets and water ride along in the campsite queries.
        self.assertLessEqual(len(both.queries), len(camps_only.queries) + 1)
        self.assertTrue(all("camp_site" in q for q in both.queries))
        self.assertGreater(sum("toilets" in q for q in both.queries), 1)
        self.assertTrue(any('["access"!~"^(private|no)$"]' in q for q in both.queries))
        self.assertTrue(any('["amenity"="drinking_water"]' in q for q in both.queries))
        # Amenities use a corridor far narrower than the campsites' 40 km one.
        amenity_km2 = sum(cs._bbox_km2(b) for b in both.amenity_boxes)
        self.assertLess(amenity_km2, 800 * 12)
        # Every point within 1 km of the route is in an amenity box.
        rng = random.Random(3)
        for _ in range(2000):
            base = rng.choice(diag[0])
            ang, r = rng.uniform(0, 2 * math.pi), 1000 * math.sqrt(rng.random())
            p = offset(base, north_m=r * math.sin(ang), east_m=r * math.cos(ang))
            self.assertTrue(any(s <= p.lat <= n and w <= p.lon <= e
                                for s, w, n, e in both.amenity_boxes), p)

    def test_long_route_with_amenities_stays_few_queries(self):
        # ~1,500 km due north, the worst case for strips (one per tile row).
        north = [straight_route(36.0, 5.0, 49.5, 5.0, n=1500)]
        plan = cs.plan_search(north, 5000, amenities={"toilets": 1000})
        self.assertLessEqual(len(plan.queries), len(cs.plan_search(north, 5000).queries) + 1)

    def test_amenity_distance_checked(self):
        line = [straight_route(n=3)]
        for bad in ({"toilets": 1001}, {"toilets": 0}, {"showers": 100}):
            with self.assertRaises(ValueError, msg=bad):
                cs.plan_search(line, 5000, amenities=bad)


def fake_elements(line):
    mid = line[50]
    return [
        {"type": "node", "id": 1, "lat": offset(mid, north_m=1500).lat, "lon": mid.lon,
         "tags": {"tourism": "camp_site", "name": "Middle Camp", "website": "https://m.example"}},
        {"type": "way", "id": 2, "center": {"lat": offset(line[10], north_m=-400).lat, "lon": line[10].lon},
         "tags": {"tourism": "camp_site", "contact:phone": "+33 1"}},
        {"type": "node", "id": 3, "lat": offset(mid, north_m=9000).lat, "lon": mid.lon,
         "tags": {"tourism": "camp_site", "name": "Too Far"}},
        {"type": "node", "id": 4, "lat": mid.lat, "lon": mid.lon,
         "tags": {"tourism": "caravan_site", "name": "Aire"}},
        {"type": "relation", "id": 5, "tags": {"tourism": "camp_site"}},  # no position
        # Amenities: each kept only within its own distance; private ones dropped.
        {"type": "node", "id": 6, "lat": offset(line[20], north_m=300).lat, "lon": line[20].lon,
         "tags": {"amenity": "toilets"}},
        {"type": "node", "id": 7, "lat": offset(line[30], north_m=800).lat, "lon": line[30].lon,
         "tags": {"amenity": "toilets", "name": "Village WC"}},
        {"type": "node", "id": 8, "lat": offset(line[40], north_m=100).lat, "lon": line[40].lon,
         "tags": {"amenity": "toilets", "access": "private"}},
        {"type": "node", "id": 9, "lat": offset(line[60], north_m=600).lat, "lon": line[60].lon,
         "tags": {"amenity": "drinking_water"}},
        {"type": "node", "id": 10, "lat": offset(line[70], north_m=1500).lat, "lon": line[70].lon,
         "tags": {"amenity": "drinking_water"}},
    ]


class FindTests(unittest.TestCase):
    def setUp(self):
        self.line = straight_route()
        self.elements = fake_elements(self.line)
        self.calls = []

        def fetch(query):
            self.calls.append(query)
            return {"elements": self.elements}

        self.fetch = fetch

    def test_filters_and_orders(self):
        sites = cs.find_campsites(gpx_of(self.line), 5000, self.fetch)
        self.assertEqual([(s.osm_type, s.osm_id) for s in sites], [("way", 2), ("node", 1)])
        way, node = sites
        self.assertEqual(way.display_name, "Unnamed campsite")
        self.assertEqual(way.phone, "+33 1")
        self.assertAlmostEqual(way.distance_m, 400, delta=5)
        self.assertEqual(node.name, "Middle Camp")
        self.assertEqual(node.website, "https://m.example")
        self.assertAlmostEqual(node.distance_m, 1500, delta=10)
        self.assertLess(way.along_m, node.along_m)
        self.assertEqual(node.osm_url, "https://www.openstreetmap.org/node/1")

    def test_caravan_sites_opt_in(self):
        sites = cs.find_campsites(gpx_of(self.line), 5000, self.fetch,
                                  kinds=("camp_site", "caravan_site"))
        self.assertIn(4, [s.osm_id for s in sites])
        self.assertEqual(next(s for s in sites if s.osm_id == 4).distance_m, 0.0)

    def test_amenities_only_when_asked(self):
        sites = cs.find_campsites(gpx_of(self.line), 5000, self.fetch)
        self.assertFalse(any(s.is_amenity for s in sites))

    def test_amenities_each_within_own_distance(self):
        sites = cs.find_campsites(gpx_of(self.line), 5000, self.fetch,
                                  amenities={"toilets": 500, "drinking_water": 1000})
        self.assertEqual([(s.osm_id, s.kind) for s in sites],
                         [(2, "camp_site"), (6, "toilets"), (1, "camp_site"),
                          (9, "drinking_water")])
        self.assertEqual(sites[1].display_name, "Unnamed toilets")
        self.assertTrue(sites[1].is_amenity)
        self.assertEqual(cs.count_text(sites, {"toilets": 500, "drinking_water": 1000}),
                         "2 campsites, 1 toilet and 1 drinking water point")
        self.assertEqual(cs.count_text(sites[:1]), "1 campsite")
        wide = cs.find_campsites(gpx_of(self.line), 5000, self.fetch,
                                 amenities={"toilets": 1000})
        self.assertEqual([s.osm_id for s in wide if s.is_amenity], [6, 7])

    def test_duplicates_across_queries_merged(self):
        with mock.patch.object(cs, "MAX_QUERY_BOXES", 1):
            sites = cs.find_campsites(gpx_of(self.line), 5000, self.fetch)
        self.assertGreater(len(self.calls), 1)
        self.assertEqual(len(sites), 2)

    def test_empty_route(self):
        self.assertEqual(cs.find_campsites(GpxData(), 5000, self.fetch), [])
        self.assertEqual(self.calls, [])


class CacheTests(unittest.TestCase):
    def test_second_call_uses_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = OverpassClient(cache_dir=Path(tmp))
            with mock.patch.object(client, "_fetch", return_value={"elements": [1]}) as f:
                self.assertEqual(client("q"), {"elements": [1]})
                self.assertEqual(client("q"), {"elements": [1]})
                self.assertEqual(client("other"), {"elements": [1]})
            self.assertEqual(f.call_count, 2)

    def test_no_cache_dir(self):
        client = OverpassClient(cache_dir=None)
        with mock.patch.object(client, "_fetch", return_value={}) as f:
            client("q")
            client("q")
        self.assertEqual(f.call_count, 2)


class DistanceArgTests(unittest.TestCase):
    def test_units(self):
        self.assertEqual(parse_distance("5km"), 5000)
        self.assertEqual(parse_distance("800m"), 800)
        self.assertEqual(parse_distance("2.5"), 2500)
        self.assertAlmostEqual(parse_distance("3 mi"), 4828.03, places=1)
        self.assertEqual(parse_distance("10KM"), 10000)

    def test_rejects(self):
        for bad in ("", "five", "-3km", "0", "5 miles", "60km"):
            with self.assertRaises(argparse.ArgumentTypeError, msg=bad):
                parse_distance(bad)


class CampsCliTests(unittest.TestCase):
    def run_cli(self, *args):
        # One campsite 700 m east of the middle of the Komoot fixture's track
        # (which runs due north).
        p = load_gpx(DATA / "komoot_tour.gpx").lines()[0][1]
        elements = [
            {"type": "node", "id": 7, "lat": p.lat, "lon": offset(p, east_m=700).lon,
             "tags": {"tourism": "camp_site", "name": "Café Camp"}},
        ]

        class FakeClient:
            def __init__(self, *a, **k):
                pass

            def __call__(self, query):
                return {"elements": elements}

        out, err = io.StringIO(), io.StringIO()
        with mock.patch("camproute.cli.OverpassClient", FakeClient), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["camps", str(DATA / "komoot_tour.gpx"), *args])
        return code, out.getvalue(), err.getvalue()

    def test_table(self):
        code, out, err = self.run_cli("-d", "2km")
        self.assertEqual(code, 0)
        self.assertIn("1 campsite found", out)
        self.assertIn("Café Camp", out)
        self.assertIn("searching 2 km either side", err)

    def test_csv_and_json_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "camps.csv"
            json_path = Path(tmp) / "camps.json"
            self.assertEqual(self.run_cli("-o", str(csv_path))[0], 0)
            self.assertEqual(self.run_cli("-o", str(json_path))[0], 0)
            with open(csv_path, encoding="utf-8-sig", newline="") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual(rows[0]["name"], "Café Camp")
            self.assertAlmostEqual(float(rows[0]["off_route_km"]), 0.7, delta=0.01)
            data = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(data[0]["osm_id"], 7)
            self.assertEqual(data[0]["tags"]["tourism"], "camp_site")

    def test_toilets_and_water_options(self):
        code, out, err = self.run_cli("--toilets", "500m", "--water")
        self.assertEqual(code, 0)
        self.assertIn("1 campsite, 0 toilets and 0 drinking water points found", out)
        self.assertIn("toilets within 500 m, drinking water within 1 km", err)

    def test_toilets_distance_capped(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            main(["camps", str(DATA / "komoot_tour.gpx"), "--toilets", "2km"])
        self.assertIn("up to 1 km", err.getvalue())

    def test_too_far(self):
        code, out, _ = self.run_cli("-d", "500m")
        self.assertEqual(code, 0)
        self.assertIn("0 campsites found", out)

    def test_missing_file(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(main(["camps", str(DATA / "nope.gpx")]), 1)
        self.assertIn("ERROR", err.getvalue())


if __name__ == "__main__":
    unittest.main()
