import csv
import io
import json
import threading
import time
import unittest
from pathlib import Path

from camplotter.overpass import OverpassError
from camplotter.web import create_app, friendly_log, parse_distance_form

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
        self.assertIn("at most 50 km", r.get_data(as_text=True))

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
        for value, unit in (("", "km"), ("0", "km"), ("-1", "km"), ("51", "km"),
                            ("32", "mi"), ("5", "furlongs"), ("nan", "km")):
            with self.assertRaises(ValueError, msg=(value, unit)):
                parse_distance_form(value, unit)


if __name__ == "__main__":
    unittest.main()
