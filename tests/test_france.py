import contextlib
import csv
import io
import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

from camplotter import export, france
from camplotter import campsites as cs
from camplotter.cli import main
from camplotter.gpx import GpxData, Path as GpxPath, Point

from test_campsites import gpx_of, offset, straight_route


def ll(p):
    return p.lat, p.lon

HEADER = ("DATE DE CLASSEMENT;TYPOLOGIE ÉTABLISSEMENT;CLASSEMENT;CATÉGORIE;"
          "MENTION (villages de vacances);NOM COMMERCIAL;ADRESSE;CODE POSTAL;COMMUNE;"
          "SITE INTERNET;TYPE DE SÉJOUR;CAPACITÉ D'ACCUEIL (PERSONNES);NOMBRE DE CHAMBRES;"
          "NOMBRE D'EMPLACEMENTS;NOMBRE D'UNITES D'HABITATION (résidences de tourisme);"
          "NOMBRE DE LOGEMENTS (villages de vacances);classement prorogé")
SAMPLE_CSV = "﻿" + "\n".join([
    HEADER,
    "19/06/2023;HÔTEL DE TOURISME;3 étoiles;-;-;1924 HÔTEL;2 Rue Gabriel Péri;38000;GRENOBLE;"
    "https://www.1924hotel.com/;-;62;37;-;-;-;non",
    "28/11/2024;CAMPING;3 étoiles;TOURISME;-;CAMPING DES VARENNES;Chemin de la jubeaudière;"
    "49610;MÛRS-ERIGNÉ;www.camping-varennes.com;-;270;-;90;-;-;non",
    "10/08/2022;CAMPING;Aire naturelle;-;-;AIRE NATURELLE AU GAT;2714 route de Laguens;40550;"
    "LÉON;-;-;100;-;30;-;-;non",
])


def graded(lat=50.0, lon=2.5, name="CAMPING DES VARENNES", precision="address", **kw):
    base = dict(name=name, address="1 rue X", postcode="62000", commune="ARRAS",
                grade="3 étoiles", stars=3, category="TOURISME", pitches=90, capacity=270,
                website="http://www.camping-varennes.com", graded_on="28/11/2024",
                lat=lat, lon=lon, precision=precision, list_updated="2026-12-01")
    base.update(kw)
    return france.GradedSite(**base)


def osm(osm_id, lat, lon, name=None, kind="camp_site", **tags):
    return cs.Campsite(osm_type="node", osm_id=osm_id, lat=lat, lon=lon, kind=kind,
                       name=name, distance_m=0.0, along_m=0.0,
                       tags={"tourism": kind, **({"name": name} if name else {}), **tags})


class ParseTests(unittest.TestCase):
    def test_campsite_rows_only(self):
        sites = france.parse_csv(SAMPLE_CSV)
        self.assertEqual([s.name for s in sites], ["CAMPING DES VARENNES", "AIRE NATURELLE AU GAT"])
        v, a = sites
        self.assertEqual((v.stars, v.pitches, v.capacity), (3, 90, 270))
        self.assertEqual(v.website, "http://www.camping-varennes.com")
        self.assertEqual(v.grade_label, "3 stars")
        self.assertEqual(v.full_address, "Chemin de la jubeaudière, 49610 MÛRS-ERIGNÉ")
        self.assertIsNone(a.stars)
        self.assertIsNone(a.website)
        self.assertEqual(a.grade_label, "Aire naturelle")

    def test_near_france(self):
        self.assertTrue(france.route_near_france([straight_route(50.0, 2.0, 50.0, 3.0)]))
        self.assertFalse(france.route_near_france([straight_route(53.3, -1.8, 53.4, -1.7)]))


class NameTests(unittest.TestCase):
    def test_similar(self):
        for a, b in [("CAMPING DU FORT LAPIN", "Camping Fort Lapin"),
                     ("CAMPING LA ROSERAIE", "Camping La Roseraire"),
                     ("SARL CAMPING LE COURTIL ROSE", "Camping Le Courtil Rose"),
                     ("CAMPING ARDRÉSIEN", "Camping Andresien")]:
            self.assertGreaterEqual(france.name_similarity(a, b), france.NAME_SIMILARITY, (a, b))

    def test_different(self):
        for a, b in [("CAMPING LES PEUPLIERS", "Camping Les Sapins"),
                     ("CAMPING MUNICIPAL", "Camping du Lac")]:
            self.assertLess(france.name_similarity(a, b), france.NAME_SIMILARITY, (a, b))

    def test_title_case(self):
        self.assertEqual(france._title_case("CAMPING DE L'ILL"), "Camping de l'Ill")
        self.assertEqual(france._title_case("Camping Bal"), "Camping Bal")


class MergeTests(unittest.TestCase):
    def setUp(self):
        self.line = straight_route()  # 50N, 2E to 3E
        self.index = cs.RouteIndex([self.line], cell_m=cs.TILE_M)
        self.mid = self.line[50]

    def merge(self, osm_sites, graded_sites, distance_m=5000):
        sites = [self._place(s) for s in osm_sites]
        return france.merge_graded(sites, graded_sites, self.index, distance_m)

    def _place(self, s):
        n = self.index.nearest(Point(s.lat, s.lon))
        return cs.Campsite(**{**s.__dict__, "distance_m": n.distance_m, "along_m": n.along_m})

    def test_match_by_name_enriches_osm_site(self):
        o = osm(1, *ll(offset(self.mid, north_m=1000)), name="Camping des Varennes")
        g = graded(*ll(offset(self.mid, north_m=2200)))
        out = self.merge([o], [g])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].osm_id, 1)
        self.assertIs(out[0].graded, g)
        self.assertEqual(out[0].sources, ("osm", "atout_france"))
        # The OSM position wins.
        self.assertAlmostEqual(out[0].distance_m, 1000, delta=5)

    def test_unmatched_graded_site_added(self):
        o = osm(1, *ll(offset(self.mid, north_m=1000)), name="Camping Les Sapins")
        g = graded(*ll(offset(self.mid, north_m=3000)), name="CAMPING LES PEUPLIERS")
        out = self.merge([o], [g])
        self.assertEqual(len(out), 2)
        new = out[1]
        self.assertIsNone(new.osm_id)
        self.assertIsNone(new.osm_url)
        self.assertEqual(new.name, "Camping les Peupliers")
        self.assertEqual(new.sources, ("atout_france",))
        self.assertAlmostEqual(new.distance_m, 3000, delta=10)
        self.assertEqual(new.website, "http://www.camping-varennes.com")

    def test_close_unnamed_osm_site_matches(self):
        o = osm(1, *ll(offset(self.mid, north_m=1000)))
        g = graded(*ll(offset(self.mid, north_m=1300)))
        self.assertEqual(len(self.merge([o], [g])), 1)

    def test_same_website_matches_far_apart(self):
        o = osm(1, *ll(offset(self.mid, north_m=1000)), name="Totally Different",
                website="https://camping-varennes.com/en/")
        g = graded(*ll(offset(self.mid, north_m=4000)))
        out = self.merge([o], [g])
        self.assertEqual(len(out), 1)
        self.assertIsNotNone(out[0].graded)

    def test_town_level_site_not_added_but_can_match(self):
        g_far = graded(*ll(offset(self.mid, north_m=2000)), name="CAMPING LE LAC", precision="town")
        self.assertEqual(self.merge([], [g_far]), [])
        o = osm(1, *ll(offset(self.mid, north_m=4500)), name="Camping Le Lac")
        out = self.merge([o], [g_far])
        self.assertEqual(len(out), 1)
        self.assertIsNotNone(out[0].graded)

    def test_each_site_used_once(self):
        o = osm(1, *ll(offset(self.mid, north_m=1000)), name="Camping des Varennes")
        g1 = graded(*ll(offset(self.mid, north_m=1050)))
        g2 = graded(*ll(offset(self.mid, north_m=1100)), name="CAMPING DES VARENNES BIS")
        out = self.merge([o], [g1, g2])
        self.assertEqual(len(out), 2)
        self.assertIs(out[0].graded, g1)

    def test_graded_site_out_of_range_not_added(self):
        g = graded(*ll(offset(self.mid, north_m=8000)))
        self.assertEqual(self.merge([], [g]), [])

    def test_match_to_osm_site_outside_distance_drops_both(self):
        line = self.line
        elements = [{"type": "node", "id": 9, "lat": offset(self.mid, north_m=5400).lat,
                     "lon": self.mid.lon, "tags": {"tourism": "camp_site",
                                                   "name": "Camping des Varennes"}}]
        g = graded(*ll(offset(self.mid, north_m=4800)))
        sites = cs.find_campsites(gpx_of(line), 5000, lambda q: {"elements": elements},
                                  graded=[g])
        self.assertEqual(sites, [])

    def test_find_with_graded_queries_campsites(self):
        queries = []

        def fetch(q):
            queries.append(q)
            return {"elements": []}

        g = graded(*ll(offset(self.mid, north_m=1000)))
        sites = cs.find_campsites(gpx_of(self.line), 5000, fetch, graded=[g])
        self.assertEqual(len(sites), 1)
        self.assertIn('"caravan_site"', queries[0])


class GeocodeTests(unittest.TestCase):
    def test_geocode_and_cache(self):
        sites = france.parse_csv(SAMPLE_CSV)
        calls = []

        class FakeHttp:
            def post_csv(self, url, body, form):
                calls.append(dict(form))
                rows = list(csv.DictReader(io.StringIO(body.decode()), delimiter=";"))
                out = io.StringIO()
                fields = list(rows[0]) + ["latitude", "longitude", "result_score",
                                          "result_type", "result_status"]
                w = csv.DictWriter(out, fieldnames=fields, delimiter=";")
                w.writeheader()
                for r in rows:
                    if "adresse" in r and r["adresse"].startswith("2714"):
                        r.update(latitude="43.85", longitude="-1.27", result_score="0.96",
                                 result_type="housenumber", result_status="ok")
                    elif "adresse" in r:
                        r.update(latitude="", longitude="", result_score="",
                                 result_type="", result_status="not-found")
                    else:
                        r.update(latitude="47.39", longitude="-0.54", result_score="0.9",
                                 result_type="municipality", result_status="ok")
                    w.writerow(r)
                return out.getvalue()

        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "geocode.json"
            out = france.geocode_sites(sites, cache, FakeHttp())
            self.assertEqual(len(calls), 2)  # addresses, then towns for the misses
            self.assertEqual(calls[0]["postcode"], "postcode")
            self.assertEqual(calls[1]["type"], "type")
            v, a = out
            self.assertEqual((v.lat, v.lon, v.precision), (47.39, -0.54, "town"))
            self.assertEqual((a.lat, a.lon, a.precision), (43.85, -1.27, "address"))
            again = france.geocode_sites(sites, cache, FakeHttp())
            self.assertEqual(len(calls), 2)
            self.assertEqual(again, out)

    def test_load_uses_cached_list_when_download_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            (cache / "hebergements_classes.csv").write_text(SAMPLE_CSV, encoding="utf-8")
            (cache / "hebergements_classes.json").write_text('{"updated": "2026-11-30"}')
            # Make the copy stale so a download is attempted.
            import os
            os.utime(cache / "hebergements_classes.csv", (0, 0))

            def opener(*a, **k):
                raise OSError("offline")

            gl = france.load_graded_list(cache, geocode=False, opener=opener)
            self.assertEqual(len(gl.sites), 2)
            self.assertEqual(gl.updated, "2026-11-30")
            self.assertEqual(gl.sites[0].list_updated, "2026-11-30")
            self.assertIn("updated 2026-11-30", gl.attribution)

    def test_load_fails_without_any_copy(self):
        def opener(*a, **k):
            raise OSError("offline")

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(france.FranceDataError):
                france.load_graded_list(Path(tmp), geocode=False, opener=opener)


class ExportTests(unittest.TestCase):
    def setUp(self):
        g = graded(lat=50.01, lon=2.5)
        self.merged = cs.Campsite(osm_type="node", osm_id=5, lat=50.0, lon=2.5,
                                  kind="camp_site", name="Camping des Varennes",
                                  distance_m=100.0, along_m=5000.0,
                                  tags={"tourism": "camp_site"}, graded=g)
        self.fr_only = cs.Campsite(osm_type=None, osm_id=None, lat=50.02, lon=2.6,
                                   kind="camp_site", name="Camping le Lac",
                                   distance_m=900.0, along_m=9000.0, tags={},
                                   graded=graded(name="CAMPING LE LAC", precision="street"))

    def test_description(self):
        d = export.description(self.merged)
        self.assertIn("French official grade: 3 stars, 90 pitches", d)
        self.assertIn("OpenStreetMap contributors", d)
        self.assertIn("Atout France, data.gouv.fr, Licence Ouverte, updated 2026-12-01", d)
        d = export.description(self.fr_only)
        self.assertNotIn("OpenStreetMap", d)
        self.assertIn("Address: 1 rue X, 62000 ARRAS", d)
        self.assertIn("approximate", d)

    def test_credits(self):
        self.assertEqual(export.credits([]), [export.ATTRIBUTION])
        c = export.credits([self.fr_only, self.merged])
        self.assertEqual(c[0], export.ATTRIBUTION)
        self.assertIn("Atout France", c[1])

    def test_gpx_and_csv(self):
        sites = [self.merged, self.fr_only]
        root = ET.fromstring(export.to_gpx(sites))
        ns = "{http://www.topografix.com/GPX/1/1}"
        self.assertIn("Atout France", root.find(f"{ns}metadata/{ns}copyright").get("author"))
        wpts = root.findall(f"{ns}wpt")
        self.assertEqual(wpts[0].findtext(f"{ns}src"), "OpenStreetMap; Atout France")
        self.assertEqual(wpts[1].findtext(f"{ns}src"), "Atout France")
        self.assertEqual(len(wpts[1].findall(f"{ns}link")), 1)  # website only
        rows = list(csv.DictReader(io.StringIO(export.to_csv(sites))))
        self.assertEqual(rows[0]["grade"], "3 stars")
        self.assertEqual(rows[0]["pitches"], "90")
        self.assertEqual(rows[1]["osm_url"], "")
        self.assertNotIn("OpenStreetMap", rows[1]["source"])
        data = json.loads(export.to_json(sites))
        self.assertEqual(data[1]["graded"]["position"], "street")
        self.assertIn("Atout France", json.loads(export.to_geojson(sites))["attribution"])


class CliTests(unittest.TestCase):
    def test_france_list_used_and_credited(self):
        line = straight_route()
        mid = line[50]
        gpx = gpx_of(line)
        g = graded(*ll(offset(mid, north_m=1500)), name="CAMPING DU LAC")
        elements = [{"type": "node", "id": 7, "lat": offset(mid, north_m=1400).lat,
                     "lon": mid.lon, "tags": {"tourism": "camp_site", "name": "Camping du Lac"}}]

        class FakeClient:
            def __init__(self, *a, **k):
                pass

            def __call__(self, query):
                return {"elements": elements}

        loaded = france.GradedList([g], "2026-12-01")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("camplotter.cli.OverpassClient", FakeClient), \
                mock.patch("camplotter.cli.load_gpx", return_value=gpx), \
                mock.patch("camplotter.cli.france.load_graded_list", return_value=loaded) as lg, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["camps", "route.gpx", "-d", "3km"])
            self.assertEqual(code, 0, err.getvalue())
            self.assertEqual(lg.call_count, 1)
            self.assertIn("Camping du Lac (graded 3 stars, 90 pitches)",
                          out.getvalue())
            self.assertIn("Atout France", err.getvalue())
            main(["camps", "route.gpx", "-d", "3km", "--no-france"])
            self.assertEqual(lg.call_count, 1)


if __name__ == "__main__":
    unittest.main()
