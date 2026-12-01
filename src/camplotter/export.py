"""Write campsites out as POIs that map apps and GPS devices can import.

Formats, picked by file extension:

* ``.gpx``  GPX 1.1 waypoints. The most widely imported POI format: Garmin
  devices and BaseCamp, OsmAnd, Organic Maps, Locus, Gaia GPS and most
  other outdoor apps. Waypoints carry the Garmin ``Campground`` /
  ``RV Park`` symbol so they show with a tent icon on Garmin units.
* ``.kml``  Google My Maps, Google Earth, Organic Maps, maps.me.
* ``.kmz``  the same KML zipped, which some apps (and email) prefer.
* ``.geojson`` web maps such as uMap, felt or geojson.io.
* ``.csv`` / ``.json`` tables for Excel or scripts.

Every format credits its data sources: OpenStreetMap (ODbL) and, for French
graded campsites, Atout France and the Base Adresse Nationale (Licence
Ouverte).
"""

from __future__ import annotations

import csv
import io
import json
import os
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from typing import Sequence

from camplotter import france
from camplotter.campsites import KIND_LABELS, Campsite
from camplotter.gpx import Point

ATTRIBUTION = "Campsite data © OpenStreetMap contributors, ODbL"
SOURCE_NAMES = {"osm": "OpenStreetMap", "atout_france": "Atout France"}
ODBL_URL = "https://opendatacommons.org/licenses/odbl/"
COPYRIGHT_URL = "https://www.openstreetmap.org/copyright"

GPX_NS = "http://www.topografix.com/GPX/1/1"
KML_NS = "http://www.opengis.net/kml/2.2"

# Garmin waypoint symbol names; other apps ignore them or map them sensibly.
GARMIN_SYMBOLS = {
    "camp_site": "Campground",
    "caravan_site": "RV Park",
    "wilderness_hut": "Lodging",
    "shelter": "Lodging",
    "camp_pitch": "Campground",
}

# Google's stock icons; Google Earth and My Maps show them.
KML_ICONS = {
    "camp_site": "https://maps.google.com/mapfiles/kml/shapes/campground.png",
    "caravan_site": "https://maps.google.com/mapfiles/kml/shapes/truck.png",
    "wilderness_hut": "https://maps.google.com/mapfiles/kml/shapes/lodging.png",
    "shelter": "https://maps.google.com/mapfiles/kml/shapes/lodging.png",
    "camp_pitch": "https://maps.google.com/mapfiles/kml/shapes/campground.png",
}

FORMATS = ("gpx", "kml", "kmz", "geojson", "csv", "json")


class ExportError(ValueError):
    pass


def format_for(path: str) -> str:
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    if ext not in FORMATS:
        raise ExportError(
            f"don't know how to write {path!r}; use one of: "
            + ", ".join("." + f for f in FORMATS)
        )
    return ext


def write(
    sites: Sequence[Campsite],
    path: str,
    *,
    title: str = "Campsites",
    route: Sequence[Sequence[Point]] | None = None,
) -> None:
    """Write ``sites`` to ``path`` in the format its extension names.

    ``route`` (the route's lines) is added as a track to GPX, KML, KMZ and
    GeoJSON output when given, so one file shows the route and its campsites.
    """
    fmt = format_for(path)
    if fmt == "gpx":
        data = to_gpx(sites, title=title, route=route)
    elif fmt == "kml":
        data = to_kml(sites, title=title, route=route)
    elif fmt == "kmz":
        data = to_kmz(sites, title=title, route=route)
    elif fmt == "geojson":
        data = to_geojson(sites, title=title, route=route).encode("utf-8")
    elif fmt == "json":
        data = to_json(sites).encode("utf-8")
    else:
        data = to_csv(sites).encode("utf-8-sig")  # utf-8-sig so Excel shows accents
    with open(path, "wb") as fh:
        fh.write(data)


# ---------------------------------------------------------------- credits

def site_credits(s: Campsite) -> list[str]:
    out = []
    if s.osm_type is not None:
        out.append(ATTRIBUTION)
    if s.graded is not None:
        out.append(france.attribution(s.graded.list_updated))
    return out


def credits(sites: Sequence[Campsite]) -> list[str]:
    """Every source credit the sites need, OpenStreetMap first. An empty
    list still credits OpenStreetMap, the source searched."""
    out: list[str] = []
    for s in sites:
        for c in site_credits(s):
            if c not in out:
                out.append(c)
    out.sort(key=lambda c: c != ATTRIBUTION)
    return out or [ATTRIBUTION]


def credits_text(sites: Sequence[Campsite]) -> str:
    return ". ".join(c.rstrip(".") for c in credits(sites))


# ---------------------------------------------------------------- text bits

def poi_name(s: Campsite) -> str:
    """A name worth showing in a POI list. Unnamed sites get their route km,
    so a device's list of them is still usable."""
    if s.name:
        return s.name
    return f"{KIND_LABELS.get(s.kind, 'Campsite')} km {s.along_m / 1000:.0f}"


def grade_text(s: Campsite) -> str | None:
    g = s.graded
    if g is None:
        return None
    bits = [g.grade_label]
    if g.pitches:
        bits.append(f"{g.pitches} pitches")
    return ", ".join(bits)


def summary(s: Campsite) -> str:
    """One line: where it is relative to the route."""
    return f"Route km {s.along_m / 1000:.1f}, {_km(s.distance_m)} off route"


def description(s: Campsite) -> str:
    lines = [s.label, summary(s)]
    if s.graded:
        lines.append(f"French official grade: {grade_text(s)}")
        if s.osm_type is None:
            lines.append(f"Address: {s.graded.full_address}")
            if s.graded.precision == "street":
                lines.append("Position: approximate (street of the address)")
    if s.website:
        lines.append(f"Web: {s.website}")
    if s.phone:
        lines.append(f"Tel: {s.phone}")
    if s.tags.get("access") in ("members", "permit", "customers"):
        access = {"members": "members only", "permit": "permit or booking needed",
                  "customers": "customers"}[s.tags["access"]]
        lines.append(f"Access: {access}")
    for label, key in (("Open", "opening_hours"), ("Tents", "tents"),
                       ("Caravans", "caravans"), ("Fee", "fee")):
        if s.tags.get(key):
            lines.append(f"{label}: {s.tags[key]}")
    if s.osm_url:
        lines.append(f"OpenStreetMap: {s.osm_url}")
    lines.extend(site_credits(s))
    return "\n".join(lines)


def _km(m: float) -> str:
    return f"{m / 1000:.1f} km" if m >= 1000 else f"{m:.0f} m"


def _coord(x: float) -> str:
    return f"{x:.7f}".rstrip("0").rstrip(".")


# ---------------------------------------------------------------- GPX

def to_gpx(
    sites: Sequence[Campsite],
    *,
    title: str = "Campsites",
    route: Sequence[Sequence[Point]] | None = None,
) -> bytes:
    ET.register_namespace("", GPX_NS)
    q = lambda tag: f"{{{GPX_NS}}}{tag}"  # noqa: E731

    root = ET.Element(q("gpx"), {"version": "1.1", "creator": "Camplotter"})
    # Element order below follows the GPX 1.1 schema.
    meta = ET.SubElement(root, q("metadata"))
    _sub(meta, q("name"), title)
    _sub(meta, q("desc"), f"{len(sites)} campsites. {credits_text(sites)}.")
    authors = ["OpenStreetMap contributors"]
    if any(s.graded for s in sites):
        authors.append("Atout France")
    cr = ET.SubElement(meta, q("copyright"), {"author": "; ".join(authors)})
    _sub(cr, q("license"), ODBL_URL)
    ET.SubElement(meta, q("link"), {"href": COPYRIGHT_URL})
    _sub(meta, q("time"), _now())

    for s in sites:
        wpt = ET.SubElement(root, q("wpt"), {"lat": _coord(s.lat), "lon": _coord(s.lon)})
        _sub(wpt, q("name"), poi_name(s))
        _sub(wpt, q("cmt"), summary(s))
        _sub(wpt, q("desc"), description(s))
        _sub(wpt, q("src"), "; ".join(SOURCE_NAMES[x] for x in s.sources))
        if s.website:
            link = ET.SubElement(wpt, q("link"), {"href": s.website})
            _sub(link, q("text"), "Website")
        if s.osm_url:
            link = ET.SubElement(wpt, q("link"), {"href": s.osm_url})
            _sub(link, q("text"), "OpenStreetMap")
        _sub(wpt, q("sym"), GARMIN_SYMBOLS.get(s.kind, "Campground"))
        _sub(wpt, q("type"), s.label)

    if route:
        trk = ET.SubElement(root, q("trk"))
        _sub(trk, q("name"), title)
        for line in route:
            if not line:
                continue
            seg = ET.SubElement(trk, q("trkseg"))
            for p in line:
                pt = ET.SubElement(seg, q("trkpt"), {"lat": _coord(p.lat), "lon": _coord(p.lon)})
                if p.ele is not None:
                    _sub(pt, q("ele"), f"{p.ele:.1f}")

    return _xml_bytes(root)


# ---------------------------------------------------------------- KML

def to_kml(
    sites: Sequence[Campsite],
    *,
    title: str = "Campsites",
    route: Sequence[Sequence[Point]] | None = None,
) -> bytes:
    ET.register_namespace("", KML_NS)
    q = lambda tag: f"{{{KML_NS}}}{tag}"  # noqa: E731

    root = ET.Element(q("kml"))
    doc = ET.SubElement(root, q("Document"))
    _sub(doc, q("name"), title)
    _sub(doc, q("description"),
         f"{len(sites)} campsites. {credits_text(sites)}. {COPYRIGHT_URL}")

    for kind, href in KML_ICONS.items():
        style = ET.SubElement(doc, q("Style"), {"id": kind})
        icon_style = ET.SubElement(style, q("IconStyle"))
        icon = ET.SubElement(icon_style, q("Icon"))
        _sub(icon, q("href"), href)
    style = ET.SubElement(doc, q("Style"), {"id": "route"})
    line_style = ET.SubElement(style, q("LineStyle"))
    _sub(line_style, q("color"), "ff0000ff")  # aabbggrr: opaque red
    _sub(line_style, q("width"), "3")

    for s in sites:
        pm = ET.SubElement(doc, q("Placemark"))
        _sub(pm, q("name"), poi_name(s))
        _sub(pm, q("description"), description(s))
        _sub(pm, q("styleUrl"), f"#{s.kind if s.kind in KML_ICONS else 'camp_site'}")
        ext = ET.SubElement(pm, q("ExtendedData"))
        for key, value in _fields(s).items():
            data = ET.SubElement(ext, q("Data"), {"name": key})
            _sub(data, q("value"), str(value))
        point = ET.SubElement(pm, q("Point"))
        _sub(point, q("coordinates"), f"{_coord(s.lon)},{_coord(s.lat)}")

    lines = [l for l in (route or []) if len(l) >= 2]
    if lines:
        pm = ET.SubElement(doc, q("Placemark"))
        _sub(pm, q("name"), f"Route: {title}")
        _sub(pm, q("styleUrl"), "#route")
        geom = ET.SubElement(pm, q("MultiGeometry")) if len(lines) > 1 else pm
        for line in lines:
            ls = ET.SubElement(geom, q("LineString"))
            _sub(ls, q("tessellate"), "1")
            _sub(ls, q("coordinates"),
                 " ".join(f"{_coord(p.lon)},{_coord(p.lat)}" for p in line))

    return _xml_bytes(root)


def to_kmz(
    sites: Sequence[Campsite],
    *,
    title: str = "Campsites",
    route: Sequence[Sequence[Point]] | None = None,
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("doc.kml", to_kml(sites, title=title, route=route))
    return buf.getvalue()


# ---------------------------------------------------------------- GeoJSON

def to_geojson(
    sites: Sequence[Campsite],
    *,
    title: str = "Campsites",
    route: Sequence[Sequence[Point]] | None = None,
) -> str:
    features = [
        {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [round(s.lon, 7), round(s.lat, 7)]},
            "properties": {
                "name": poi_name(s),
                "description": description(s),
                **_fields(s),
            },
        }
        for s in sites
    ]
    lines = [l for l in (route or []) if len(l) >= 2]
    if lines:
        features.append({
            "type": "Feature",
            "geometry": {
                "type": "MultiLineString",
                "coordinates": [[[round(p.lon, 6), round(p.lat, 6)] for p in l] for l in lines],
            },
            "properties": {"name": f"Route: {title}"},
        })
    return json.dumps(
        {"type": "FeatureCollection", "name": title, "attribution": credits_text(sites),
         "features": features},
        ensure_ascii=False, indent=1,
    )


# ---------------------------------------------------------------- tables

CSV_FIELDS = [
    "name", "kind", "lat", "lon", "route_km", "off_route_km",
    "website", "phone", "grade", "pitches", "osm_url", "source",
]


def _fields(s: Campsite) -> dict:
    g = s.graded
    return {
        "kind": s.kind,
        "route_km": round(s.along_m / 1000, 2),
        "off_route_km": round(s.distance_m / 1000, 3),
        "website": s.website or "",
        "phone": s.phone or "",
        "grade": g.grade_label if g else "",
        "pitches": (g.pitches or "") if g else "",
        "osm_url": s.osm_url or "",
        "source": ". ".join(c.rstrip(".") for c in site_credits(s)),
    }


def row(s: Campsite) -> dict:
    f = _fields(s)
    return {
        "name": s.name or "",
        "kind": s.kind,
        "lat": round(s.lat, 7),
        "lon": round(s.lon, 7),
        **{k: f[k] for k in CSV_FIELDS[4:]},
    }


def to_csv(sites: Sequence[Campsite]) -> str:
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=CSV_FIELDS)
    writer.writeheader()
    writer.writerows(row(s) for s in sites)
    return buf.getvalue()


def to_json(sites: Sequence[Campsite]) -> str:
    data = [{**row(s), "osm_type": s.osm_type, "osm_id": s.osm_id, "tags": s.tags,
             "graded": _graded_json(s)}
            for s in sites]
    return json.dumps(data, ensure_ascii=False, indent=2)


def _graded_json(s: Campsite) -> dict | None:
    g = s.graded
    if g is None:
        return None
    return {
        "name": g.name, "grade": g.grade, "stars": g.stars, "category": g.category,
        "pitches": g.pitches, "capacity": g.capacity, "website": g.website,
        "address": g.full_address, "graded_on": g.graded_on,
        "position": g.precision, "lat": g.lat, "lon": g.lon,
    }


# ---------------------------------------------------------------- helpers

def _sub(parent: ET.Element, tag: str, text: str) -> ET.Element:
    el = ET.SubElement(parent, tag)
    el.text = text
    return el


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _xml_bytes(root: ET.Element) -> bytes:
    ET.indent(root, space=" ")
    # Double-quoted declaration: some older GPS tools reject ElementTree's single quotes.
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="utf-8") + b"\n"
