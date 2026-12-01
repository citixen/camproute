import contextlib
import csv
import io
import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from unittest import mock

from camproute import export, load_gpx, parse_gpx
from camproute.campsites import Campsite
from camproute.cli import main
from camproute.gpx import Point

DATA = Path(__file__).parent / "data"
KML = "{http://www.opengis.net/kml/2.2}"
GPX = "{http://www.topografix.com/GPX/1/1}"


def site(**kw):
    base = dict(osm_type="node", osm_id=1, lat=47.6, lon=8.5, kind="camp_site",
                name="Camping <Rhein> & Co", distance_m=850.0, along_m=123_400.0,
                tags={"tourism": "camp_site", "website": "https://camp.example/?a=1&b=2",
                      "phone": "+41 1", "tents": "yes"})
    base.update(kw)
    return Campsite(**base)


SITES = [
    site(),
    site(osm_type="way", osm_id=2, name=None, lat=47.7, lon=8.6, along_m=150_600.0,
         distance_m=120.0, tags={"tourism": "camp_site"}),
    site(osm_id=3, kind="caravan_site", name="Aire", lat=47.8, lon=8.7, along_m=200_000.0,
         tags={"tourism": "caravan_site"}),
]
TOILETS = site(osm_id=11, kind="toilets", name=None, along_m=5_000.0, distance_m=200.0,
               tags={"amenity": "toilets", "fee": "no", "access": "yes"})
WATER = site(osm_id=12, kind="drinking_water", name="Fontaine", along_m=6_000.0,
             tags={"amenity": "drinking_water"})
ROUTE = [[Point(47.5, 8.4, 400.0), Point(47.9, 8.8)], [Point(48.0, 8.9), Point(48.1, 9.0)]]


class AmenityExportTests(unittest.TestCase):
    def test_names_and_description(self):
        self.assertEqual(export.poi_name(TOILETS), "Toilets km 5")
        d = export.description(TOILETS)
        self.assertTrue(d.startswith("Toilets\n"))
        self.assertIn("Fee: no", d)
        self.assertNotIn("Access", d)  # access=yes is the norm, not worth saying

    def test_gpx_symbols_and_types(self):
        root = ET.fromstring(export.to_gpx([SITES[0], TOILETS, WATER]))
        wpts = root.findall(f"{GPX}wpt")
        self.assertEqual([w.findtext(f"{GPX}sym") for w in wpts],
                         ["Campground", "Restroom", "Drinking Water"])
        self.assertEqual([w.findtext(f"{GPX}type") for w in wpts],
                         ["Campsite", "Toilets", "Drinking water"])
        self.assertIn("1 campsite, 1 toilet and 1 drinking water point",
                      root.find(f"{GPX}metadata").findtext(f"{GPX}desc"))

    def test_kml_styles(self):
        root = ET.fromstring(export.to_kml([TOILETS, WATER]))
        styles = [pm.findtext(f"{KML}styleUrl") for pm in root.iter(f"{KML}Placemark")]
        self.assertEqual(styles, ["#toilets", "#drinking_water"])
        ids = {st.get("id") for st in root.iter(f"{KML}Style")}
        self.assertTrue({"toilets", "drinking_water"} <= ids)

    def test_type_column(self):
        rows = list(csv.DictReader(io.StringIO(export.to_csv([SITES[2], TOILETS, WATER]))))
        self.assertEqual([r["type"] for r in rows], ["Caravan site", "Toilets", "Drinking water"])
        self.assertEqual(rows[1]["kind"], "toilets")
        geo = json.loads(export.to_geojson([WATER]))
        self.assertEqual(geo["features"][0]["properties"]["type"], "Drinking water")


class TextTests(unittest.TestCase):
    def test_poi_name(self):
        self.assertEqual(export.poi_name(SITES[0]), "Camping <Rhein> & Co")
        self.assertEqual(export.poi_name(SITES[1]), "Campsite km 151")
        self.assertEqual(export.poi_name(site(name=None, kind="caravan_site")), "Caravan site km 123")

    def test_description(self):
        d = export.description(SITES[0])
        self.assertIn("Route km 123.4, 850 m off route", d)
        self.assertIn("Web: https://camp.example/?a=1&b=2", d)
        self.assertIn("Tel: +41 1", d)
        self.assertIn("Tents: yes", d)
        self.assertIn("https://www.openstreetmap.org/node/1", d)
        self.assertIn("OpenStreetMap contributors", d)

    def test_format_for(self):
        self.assertEqual(export.format_for("a/B.GPX"), "gpx")
        self.assertEqual(export.format_for("x.geojson"), "geojson")
        with self.assertRaises(export.ExportError):
            export.format_for("camps.txt")
        with self.assertRaises(export.ExportError):
            export.format_for("camps")


class GpxTests(unittest.TestCase):
    def test_waypoints_round_trip(self):
        data = export.to_gpx(SITES, title="Test")
        gpx = parse_gpx(data)
        self.assertEqual(gpx.name, "Test")
        self.assertEqual([w.name for w in gpx.waypoints],
                         ["Camping <Rhein> & Co", "Campsite km 151", "Aire"])
        self.assertEqual([w.sym for w in gpx.waypoints], ["Campground", "Campground", "RV Park"])
        self.assertEqual(gpx.waypoints[2].type, "Caravan site")
        self.assertAlmostEqual(gpx.waypoints[0].lat, 47.6)
        self.assertEqual(gpx.tracks, [])

    def test_schema_order_and_attribution(self):
        root = ET.fromstring(export.to_gpx(SITES))
        self.assertEqual(root.get("version"), "1.1")
        meta = root.find(f"{GPX}metadata")
        self.assertEqual([c.tag.removeprefix(GPX) for c in meta],
                         ["name", "desc", "copyright", "link", "time"])
        self.assertEqual(meta.find(f"{GPX}copyright").get("author"), "OpenStreetMap contributors")
        wpt = root.find(f"{GPX}wpt")
        # GPX 1.1 requires this order inside <wpt>.
        self.assertEqual([c.tag.removeprefix(GPX) for c in wpt],
                         ["name", "cmt", "desc", "src", "link", "link", "sym", "type"])
        self.assertIn("OpenStreetMap contributors", wpt.find(f"{GPX}desc").text)

    def test_with_route(self):
        gpx = parse_gpx(export.to_gpx(SITES, title="T", route=ROUTE))
        self.assertEqual(len(gpx.tracks), 1)
        self.assertEqual(len(gpx.tracks[0].segments), 2)
        self.assertEqual(gpx.tracks[0].segments[0][0].ele, 400.0)
        # waypoints come before tracks, as the schema requires
        root = ET.fromstring(export.to_gpx(SITES, route=ROUTE))
        tags = [c.tag.removeprefix(GPX) for c in root]
        self.assertLess(max(i for i, t in enumerate(tags) if t == "wpt"), tags.index("trk"))

    def test_empty(self):
        self.assertEqual(parse_gpx(export.to_gpx([])).waypoints, [])


class KmlTests(unittest.TestCase):
    def test_placemarks(self):
        root = ET.fromstring(export.to_kml(SITES, title="Test"))
        doc = root.find(f"{KML}Document")
        self.assertEqual(doc.find(f"{KML}name").text, "Test")
        self.assertIn("OpenStreetMap contributors", doc.find(f"{KML}description").text)
        pms = doc.findall(f"{KML}Placemark")
        self.assertEqual(len(pms), 3)
        self.assertEqual(pms[0].find(f"{KML}name").text, "Camping <Rhein> & Co")
        self.assertEqual(pms[0].find(f"{KML}Point/{KML}coordinates").text, "8.5,47.6")
        self.assertEqual(pms[2].find(f"{KML}styleUrl").text, "#caravan_site")
        data = {d.get("name"): d.find(f"{KML}value").text
                for d in pms[0].iter(f"{KML}Data")}
        self.assertEqual(data["route_km"], "123.4")
        self.assertEqual(data["website"], "https://camp.example/?a=1&b=2")
        style_ids = {s.get("id") for s in doc.findall(f"{KML}Style")}
        self.assertLessEqual({"camp_site", "caravan_site"}, style_ids)

    def test_with_route(self):
        root = ET.fromstring(export.to_kml(SITES, title="T", route=ROUTE))
        lines = list(root.iter(f"{KML}LineString"))
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0].find(f"{KML}coordinates").text, "8.4,47.5 8.8,47.9")

    def test_kmz(self):
        with zipfile.ZipFile(io.BytesIO(export.to_kmz(SITES))) as zf:
            self.assertEqual(zf.namelist(), ["doc.kml"])
            root = ET.fromstring(zf.read("doc.kml"))
        self.assertEqual(len(list(root.iter(f"{KML}Placemark"))), 3)


class GeoJsonTests(unittest.TestCase):
    def test_features(self):
        data = json.loads(export.to_geojson(SITES, route=ROUTE))
        self.assertEqual(data["type"], "FeatureCollection")
        self.assertIn("OpenStreetMap", data["attribution"])
        pts = [f for f in data["features"] if f["geometry"]["type"] == "Point"]
        self.assertEqual(pts[0]["geometry"]["coordinates"], [8.5, 47.6])
        self.assertEqual(pts[1]["properties"]["name"], "Campsite km 151")
        self.assertEqual(data["features"][-1]["geometry"]["type"], "MultiLineString")


class CliExportTests(unittest.TestCase):
    def run_cli(self, *args):
        p = load_gpx(DATA / "komoot_tour.gpx").lines()[0][1]
        elements = [{"type": "node", "id": 7, "lat": p.lat, "lon": p.lon + 0.005,
                     "tags": {"tourism": "camp_site", "name": "Café Camp"}}]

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

    def test_several_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = {ext: Path(tmp) / f"camps.{ext}" for ext in export.FORMATS}
            args = [a for p in paths.values() for a in ("-o", str(p))]
            code, _, err = self.run_cli(*args)
            self.assertEqual(code, 0, err)
            self.assertIn("OpenStreetMap contributors", err)
            gpx = load_gpx(paths["gpx"])
            self.assertEqual(gpx.waypoints[0].name, "Café Camp")
            self.assertEqual(gpx.tracks, [])
            self.assertTrue(gpx.name.startswith("Campsites: "))
            ET.parse(paths["kml"])
            zipfile.ZipFile(paths["kmz"]).close()
            json.loads(paths["geojson"].read_text(encoding="utf-8"))
            with open(paths["csv"], encoding="utf-8-sig", newline="") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual(rows[0]["name"], "Café Camp")
            self.assertIn("OpenStreetMap", rows[0]["source"])

    def test_with_route(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "camps.gpx"
            self.assertEqual(self.run_cli("-o", str(path), "--with-route")[0], 0)
            self.assertEqual(len(load_gpx(path).tracks), 1)

    def test_bad_extension_fails_before_search(self):
        code, out, err = self.run_cli("-o", "camps.txt")
        self.assertEqual(code, 1)
        self.assertIn("don't know how to write", err)
        self.assertEqual(out, "")

    def test_with_route_needs_output(self):
        code, _, err = self.run_cli("--with-route")
        self.assertEqual(code, 1)
        self.assertIn("--with-route", err)


if __name__ == "__main__":
    unittest.main()
