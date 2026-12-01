import csv
import io
import json
import threading
import time
import unittest
from pathlib import Path

from camproute.overpass import OverpassError
from camproute.web import create_app, friendly_log, parse_distance_form
from camproute.web.limits import Limits

DATA = Path(__file__).parent / "data"

# Two GPX files a few km apart in the Lake District, like two stages of a trip.
STAGE_1 = b"""<?xml version="1.0"?>
<gpx version="1.1" creator="test" xmlns="http://www.topografix.com/GPX/1/1">
 <trk><name>Stage 1</name><trkseg>
  <trkpt lat="54.40" lon="-3.00"/><trkpt lat="54.40" lon="-3.05"/><trkpt lat="54.40" lon="-3.10"/>
 </trkseg></trk>
</gpx>"""
STAGE_2 = b"""<?xml version="1.0"?>
<gpx version="1.1" creator="test" xmlns="http://www.topografix.com/GPX/1/1">
 <trk><trkseg>
  <trkpt lat="54.40" lon="-3.10"/><trkpt lat="54.40" lon="-3.15"/><trkpt lat="54.40" lon="-3.20"/>
 </trkseg></trk>
</gpx>"""

ELEMENTS = [
    # Near stage 1 only.
    {"type": "node", "id": 1, "lat": 54.405, "lon": -3.02,
     "tags": {"tourism": "camp_site", "name": "Lakeside Camping", "website": "www.lakeside.example"}},
    # At the join: near both stages, should be listed once, under stage 1.
    {"type": "way", "id": 2, "center": {"lat": 54.401, "lon": -3.10},
     "tags": {"tourism": "camp_site", "website": "javascript:alert(1)"}},
    # Near stage 2 only.
    {"type": "node", "id": 3, "lat": 54.39, "lon": -3.18,
     "tags": {"tourism": "camp_site", "name": "Fell Foot"}},
    # Caravan site: only with the box ticked.
    {"type": "node", "id": 4, "lat": 54.40, "lon": -3.19,
     "tags": {"tourism": "caravan_site", "name": "Motorhome stop"}},
    # Toilets and water: only when asked for, each within its own distance.
    {"type": "node", "id": 6, "lat": 54.402, "lon": -3.03,
     "tags": {"amenity": "toilets"}},
    {"type": "node", "id": 7, "lat": 54.4, "lon": -3.04,
     "tags": {"amenity": "toilets", "access": "private"}},
    {"type": "node", "id": 8, "lat": 54.406, "lon": -3.06,
     "tags": {"amenity": "drinking_water", "name": "Spring"}},
    # Far away: never reported.
    {"type": "node", "id": 5, "lat": 55.5, "lon": -3.1,
     "tags": {"tourism": "camp_site", "name": "Too far"}},
]


def fake_factory(fail=False, gate=None):
    def factory(log):
        def fetch(query):
            if gate is not None:
                gate.wait(5)
            if fail:
                raise OverpassError("Overpass query failed: HTTP 504")
            return {"elements": ELEMENTS}
        return fetch
    return factory


class WebTest(unittest.TestCase):
    def setUp(self):
        self.app = create_app(fake_factory())
        self.client = self.app.test_client()

    def post(self, files, **form):
        data = {"distance": "5", "unit": "km", **form,
                "gpx": [(io.BytesIO(content), name) for name, content in files]}
        return self.client.post("/search", data=data, content_type="multipart/form-data")

    def wait_done(self, job_url, timeout=10):
        deadline = time.time() + timeout
        while time.time() < deadline:
            st = self.client.get(job_url + "/status").get_json()
            if st["state"] in ("done", "error"):
                return st
            time.sleep(0.02)
        self.fail("search didn't finish")

    def test_form_page(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn('type="file"', html)
        self.assertIn("multiple", html)
        self.assertIn("OpenStreetMap contributors", html)
        self.assertEqual(self.client.get("/static/style.css").status_code, 200)

    def test_single_file_search_and_csv(self):
        r = self.post([("stage1.gpx", STAGE_1)])
        self.assertEqual(r.status_code, 303)
        job_url = r.headers["Location"]
        st = self.wait_done(job_url)
        self.assertEqual(st["state"], "done")
        self.assertEqual(st["count"], 2)
        self.assertEqual(st["done"], st["total"])

        page = self.client.get(job_url).get_data(as_text=True)
        self.assertIn("Found 2 campsites", page)
        self.assertIn("Lakeside Camping", page)
        self.assertIn('href="https://www.lakeside.example"', page)
        self.assertNotIn("javascript:", page.split("<tbody>")[1].split("</tbody>")[0])

        r = self.client.get(job_url + "/download.csv")
        self.assertEqual(r.status_code, 200)
        self.assertIn("attachment", r.headers["Content-Disposition"])
        self.assertIn("campsites_Stage_1_5km.csv", r.headers["Content-Disposition"])
        rows = list(csv.DictReader(io.StringIO(r.data.decode("utf-8-sig"))))
        self.assertEqual([row["name"] for row in rows], ["Lakeside Camping", ""])
        self.assertNotIn("route", rows[0])  # single file: same columns as the CLI
        self.assertIn("OpenStreetMap", rows[0]["source"])

    def test_multiple_files_combined_and_deduplicated(self):
        r = self.post([("a.gpx", STAGE_1), ("Stage two.gpx", STAGE_2)], caravan="1")
        job_url = r.headers["Location"]
        st = self.wait_done(job_url)
        self.assertEqual(st["routes"], 2)
        rows = list(csv.DictReader(io.StringIO(
            self.client.get(job_url + "/download.csv").data.decode("utf-8-sig"))))
        self.assertEqual(
            [(row["route"], row["osm_url"].rsplit("/", 1)[1]) for row in rows],
            [("Stage 1", "1"), ("Stage 1", "2"), ("Stage two", "3"), ("Stage two", "4")],
        )
        data = json.loads(self.client.get(job_url + "/download.json").data)
        self.assertEqual(data[3]["route"], "Stage two")
        self.assertEqual(data[3]["kind"], "caravan_site")

    def test_toilets_and_water(self):
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn('name="toilets"', page)
        self.assertIn('name="water"', page)
        # Toilets within 500 m (id 6 is ~220 m off); water within 500 m
        # leaves out the spring ~670 m off, 1 km takes it.
        job_url = self.post([("a.gpx", STAGE_1)], toilets="500", water="500").headers["Location"]
        self.wait_done(job_url)
        page = self.client.get(job_url).get_data(as_text=True)
        self.assertIn("Found 2 campsites, 1 toilet and 0 drinking water points", page)
        self.assertIn("toilets within 500 m and drinking water within 500 m", page)
        job_url = self.post([("a.gpx", STAGE_1)], water="1000").headers["Location"]
        self.wait_done(job_url)
        rows = list(csv.DictReader(io.StringIO(
            self.client.get(job_url + "/download.csv").data.decode("utf-8-sig"))))
        self.assertEqual([r["type"] for r in rows], ["Campsite", "Drinking water", "Campsite"])
        gpx = self.client.get(job_url + "/download.gpx").data
        self.assertIn(b"<sym>Drinking Water</sym>", gpx)

    def test_toilet_distance_capped(self):
        r = self.post([("a.gpx", STAGE_1)], toilets="5000")
        self.assertEqual(r.status_code, 400)
        self.assertIn("up to 1 km", r.get_data(as_text=True))

    def test_other_formats_and_route_line(self):
        job_url = self.post([("a.gpx", STAGE_1)]).headers["Location"]
        self.wait_done(job_url)
        for fmt in ("gpx", "kml", "kmz", "geojson", "json"):
            r = self.client.get(f"{job_url}/download.{fmt}")
            self.assertEqual(r.status_code, 200, fmt)
            self.assertTrue(r.data, fmt)
        plain = self.client.get(job_url + "/download.gpx").data
        with_route = self.client.get(job_url + "/download.gpx?route=1").data
        self.assertNotIn(b"<trkseg>", plain)
        self.assertIn(b"<trkseg>", with_route)
        self.assertEqual(self.client.get(job_url + "/download.exe").status_code, 404)

    def test_miles(self):
        job_url = self.post([("a.gpx", STAGE_1)], distance="0.5", unit="mi").headers["Location"]
        st = self.wait_done(job_url)
        self.assertEqual(st["count"], 2)  # 0.5 mi = 805 m; both sites are within that
        self.assertIn("0.5 mi", self.client.get(job_url).get_data(as_text=True))

    def test_bad_input_shows_form_again(self):
        r = self.client.post("/search", data={"distance": "5", "unit": "km"},
                             content_type="multipart/form-data")
        self.assertEqual(r.status_code, 400)
        self.assertIn("Choose at least one GPX file", r.get_data(as_text=True))

        r = self.post([("a.gpx", STAGE_1)], distance="80")
        self.assertEqual(r.status_code, 400)
        self.assertIn("at most 20 km", r.get_data(as_text=True))

        r = self.post([("notes.gpx", b"hello")])
        self.assertEqual(r.status_code, 400)
        self.assertIn("notes.gpx", r.get_data(as_text=True))

        empty = b'<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1"></gpx>'
        r = self.post([("empty.gpx", empty)])
        self.assertEqual(r.status_code, 400)
        self.assertIn("no track or route", r.get_data(as_text=True))

    def test_overpass_failure_reported(self):
        client = create_app(fake_factory(fail=True)).test_client()
        r = client.post("/search", content_type="multipart/form-data", data={
            "distance": "5", "unit": "km", "gpx": [(io.BytesIO(STAGE_1), "a.gpx")]})
        job_url = r.headers["Location"]
        deadline = time.time() + 10
        while client.get(job_url + "/status").get_json()["state"] != "error":
            self.assertLess(time.time(), deadline)
            time.sleep(0.02)
        page = client.get(job_url).get_data(as_text=True)
        self.assertIn("HTTP 504", page)
        self.assertEqual(client.get(job_url + "/download.csv").status_code, 404)

    def test_progress_while_running(self):
        gate = threading.Event()
        client = create_app(fake_factory(gate=gate)).test_client()
        r = client.post("/search", content_type="multipart/form-data", data={
            "distance": "5", "unit": "km", "gpx": [(io.BytesIO(STAGE_1), "a.gpx")]})
        job_url = r.headers["Location"]
        deadline = time.time() + 5
        while client.get(job_url + "/status").get_json()["state"] != "running":
            self.assertLess(time.time(), deadline)
            time.sleep(0.02)
        time.sleep(0.1)
        st = client.get(job_url + "/status").get_json()
        self.assertEqual(st["total"], 1)
        self.assertIn("query 1 of 1", st["message"])
        page = client.get(job_url).get_data(as_text=True)
        self.assertIn('id="progress"', page)
        gate.set()

    def test_unknown_job(self):
        self.assertEqual(self.client.get("/jobs/nope").status_code, 404)
        self.assertEqual(self.client.get("/jobs/nope/status").status_code, 404)


class MessagesTest(unittest.TestCase):
    def test_friendly_log(self):
        self.assertEqual(
            friendly_log("  Overpass busy (https://x/api: HTTP 502), retrying in 15s"),
            "The OpenStreetMap server is busy; trying again in 15 s")
        self.assertIn("trying another", friendly_log("  giving up on https://x/api"))


class DistanceTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_distance_form("5", "km"), 5000)
        self.assertAlmostEqual(parse_distance_form("2", "mi"), 3218.688)
        for value, unit in (("", "km"), ("0", "km"), ("-1", "km"), ("21", "km"),
                            ("13", "mi"), ("5", "furlongs"), ("nan", "km")):
            with self.assertRaises(ValueError, msg=(value, unit)):
                parse_distance_form(value, unit)
        self.assertEqual(parse_distance_form("20", "km"), 20_000)
        self.assertEqual(parse_distance_form("80", "km", Limits(max_distance_km=100)), 80_000)
        self.assertEqual(parse_distance_form("500", "km", Limits(max_distance_km=0)), 500_000)


def gpx_line(lat1, lon1, lat2, lon2):
    return (f'<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1"><trk><trkseg>'
            f'<trkpt lat="{lat1}" lon="{lon1}"/><trkpt lat="{lat2}" lon="{lon2}"/>'
            f'</trkseg></trk></gpx>').encode()


class LimitsTest(unittest.TestCase):
    def post(self, client, files, **form):
        data = {"distance": "5", "unit": "km", **form,
                "gpx": [(io.BytesIO(content), name) for name, content in files]}
        return client.post("/search", data=data, content_type="multipart/form-data")

    def test_defaults_and_env(self):
        self.assertEqual(Limits(), Limits(3000, 20, 10, 5, 5))
        self.assertEqual(Limits.from_env({}), Limits())
        lim = Limits.from_env({"CAMPROUTE_MAX_ROUTE_KM": "5000", "CAMPROUTE_MAX_FILES": "8",
                               "CAMPROUTE_MAX_FILE_MB": "0", "CAMPROUTE_MAX_QUEUED": " "})
        self.assertEqual((lim.max_route_km, lim.max_files, lim.max_queued), (5000, 8, 5))
        self.assertIsInstance(lim.max_files, int)
        self.assertIsNone(lim.max_file_bytes)
        self.assertIsNone(lim.max_request_bytes)
        for bad in ("lots", "-1", "inf", "nan"):
            with self.assertRaisesRegex(ValueError, "CAMPROUTE_MAX_DISTANCE_KM"):
                Limits.from_env({"CAMPROUTE_MAX_DISTANCE_KM": bad})

    def test_form_shows_limits(self):
        html = create_app(fake_factory(), Limits()).test_client().get("/").get_data(as_text=True)
        self.assertIn("Up to 20 km (12 miles)", html)
        self.assertIn("At most 5 files at once, each up to 10 MB", html)
        self.assertIn("Routes up to 3,000 km (1,864 miles) in total", html)
        self.assertIn('max="20"', html)

    def test_too_many_files(self):
        client = create_app(fake_factory(), Limits(max_files=2)).test_client()
        r = self.post(client, [("a.gpx", STAGE_1), ("b.gpx", STAGE_2), ("c.gpx", STAGE_1)])
        self.assertEqual(r.status_code, 400)
        self.assertIn("You chose 3 files; upload at most 2 at a time", r.get_data(as_text=True))

    def test_file_too_big(self):
        client = create_app(fake_factory(), Limits(max_file_mb=0.0005)).test_client()  # 524 bytes
        r = self.post(client, [("small.gpx", STAGE_2[:100]), ("big.gpx", STAGE_1 + b" " * 600)])
        self.assertEqual(r.status_code, 400)
        page = r.get_data(as_text=True)
        self.assertIn("big.gpx is 0.0 MB", page)
        self.assertNotIn("small.gpx", page)  # checked before anything is parsed
        self.assertIn("at most 0.0005 MB", page)

    def test_whole_request_too_big(self):
        client = create_app(fake_factory(), Limits(max_file_mb=0.0005, max_files=1)).test_client()
        r = self.post(client, [("big.gpx", b" " * 2_000_000)])
        self.assertEqual(r.status_code, 413)
        self.assertIn("Each file can be at most", r.get_data(as_text=True))

    def test_route_too_long(self):
        client = create_app(fake_factory(), Limits()).test_client()
        # 45N to 60N is about 1,670 km; twice that is over 3,000 km.
        north = gpx_line(45, 5, 60, 5)
        r = self.post(client, [("one.gpx", north)])
        self.assertEqual(r.status_code, 303)
        r = self.post(client, [("one.gpx", north), ("two.gpx", north)])
        self.assertEqual(r.status_code, 400)
        page = r.get_data(as_text=True)
        self.assertIn("Those routes add up to 3,3", page)
        self.assertIn("the limit is 3,000 km (1,864 miles) in total", page)
        r = self.post(create_app(fake_factory(), Limits(max_route_km=0)).test_client(),
                      [("one.gpx", north), ("two.gpx", north)])
        self.assertEqual(r.status_code, 303)

    def wait_state(self, client, job_url, state, timeout=5):
        deadline = time.time() + timeout
        while True:
            st = client.get(job_url + "/status").get_json()
            if st["state"] == state:
                return st
            self.assertLess(time.time(), deadline, (job_url, st))
            time.sleep(0.02)

    def test_one_search_at_a_time_per_person(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        app = create_app(fake_factory(gate=gate), Limits(max_queued=2), max_running=2)
        alice, bob = app.test_client(), app.test_client()

        a1 = self.post(alice, [("a.gpx", STAGE_1)]).headers["Location"]
        a2 = self.post(alice, [("a.gpx", STAGE_2)]).headers["Location"]
        self.wait_state(alice, a1, "running")
        time.sleep(0.1)
        st = alice.get(a2 + "/status").get_json()
        self.assertEqual(st["state"], "queued")
        self.assertEqual(st["message"], "Waiting for your earlier search to finish")

        # A third would be over Alice's limit of 2 waiting or running.
        r = self.post(alice, [("a.gpx", STAGE_1)])
        self.assertEqual(r.status_code, 429)
        self.assertIn("You already have 2 searches waiting or running", r.get_data(as_text=True))

        # Bob isn't held up by Alice's queue.
        b1 = self.post(bob, [("b.gpx", STAGE_1)]).headers["Location"]
        self.wait_state(bob, b1, "running")

        gate.set()
        self.wait_state(alice, a1, "done")
        self.wait_state(alice, a2, "done")
        self.wait_state(bob, b1, "done")
        self.assertEqual(self.post(alice, [("a.gpx", STAGE_1)]).status_code, 303)

    def test_others_wait_when_server_is_busy(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        app = create_app(fake_factory(gate=gate), Limits())  # one search at a time in all
        alice, bob = app.test_client(), app.test_client()
        a1 = self.post(alice, [("a.gpx", STAGE_1)]).headers["Location"]
        self.wait_state(alice, a1, "running")
        b1 = self.post(bob, [("b.gpx", STAGE_1)]).headers["Location"]
        time.sleep(0.1)
        st = bob.get(b1 + "/status").get_json()
        self.assertEqual((st["state"], st["message"]),
                         ("queued", "Waiting for another search to finish"))
        gate.set()
        self.wait_state(bob, b1, "done")


if __name__ == "__main__":
    unittest.main()
