"""Write campsites (and any toilets and drinking water found with them) out
as POIs that map apps and GPS devices can import.

Formats, picked by file extension:

* ``.gpx``  GPX 1.1 waypoints. The most widely imported POI format: Garmin
  devices and BaseCamp, OsmAnd, Organic Maps, Locus, Gaia GPS and most
  other outdoor apps. Waypoints carry a Garmin symbol for their type
  (``Campground``, ``RV Park``, ``Restroom``, ``Drinking Water``) so they
  show with a matching icon on Garmin units.
* ``.kml``  Google My Maps, Google Earth, Organic Maps, maps.me.
* ``.kmz``  the same KML zipped, which some apps (and email) prefer.
* ``.geojson`` web maps such as uMap, felt or geojson.io.
* ``.csv`` / ``.json`` tables for Excel or scripts.

Every POI says what type it is: the GPX ``<type>``, a KML style per type,
and a ``type`` column/property in the other formats.

Every format credits OpenStreetMap, as its licence (ODbL) requires.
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

from camproute.campsites import Campsite, count_text
from camproute.gpx import Point

ATTRIBUTION = "Campsite data © OpenStreetMap contributors, ODbL"
ODBL_URL = "https://opendatacommons.org/licenses/odbl/"
COPYRIGHT_URL = "https://www.openstreetmap.org/copyright"

GPX_NS = "http://www.topografix.com/GPX/1/1"
KML_NS = "http://www.opengis.net/kml/2.2"

# Garmin waypoint symbol names; other apps ignore them or map them sensibly.
GARMIN_SYMBOLS = {
    "camp_site": "Campground",
    "caravan_site": "RV Park",
    "toilets": "Restroom",
    "drinking_water": "Drinking Water",
}
KIND_LABELS = {
    "camp_site": "Campsite",
    "caravan_site": "Caravan site",
    "toilets": "Toilets",
    "drinking_water": "Drinking water",
}

# Google's stock icons; Google Earth and My Maps show them.
KML_ICONS = {
    "camp_site": "https://maps.google.com/mapfiles/kml/shapes/campground.png",
    "caravan_site": "https://maps.google.com/mapfiles/kml/shapes/truck.png",
    "toilets": "https://maps.google.com/mapfiles/kml/shapes/toilets.png",
    "drinking_water": "https://maps.google.com/mapfiles/kml/shapes/drinking_water.png",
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
    data = render(sites, format_for(path), title=title, route=route)
    with open(path, "wb") as fh:
        fh.write(data)


def render(
    sites: Sequence[Campsite],
    fmt: str,
    *,
    title: str = "Campsites",
    route: Sequence[Sequence[Point]] | None = None,
    routes: Sequence[str] | None = None,
) -> bytes:
    """The file contents for format ``fmt`` (one of FORMATS), as bytes.

    ``routes`` names the route each site came from; only CSV and JSON use it.
    """
    if fmt == "gpx":
        return to_gpx(sites, title=title, route=route)
    if fmt == "kml":
        return to_kml(sites, title=title, route=route)
    if fmt == "kmz":
        return to_kmz(sites, title=title, route=route)
    if fmt == "geojson":
        return to_geojson(sites, title=title, route=route).encode("utf-8")
    if fmt == "json":
        return to_json(sites, routes).encode("utf-8")
    if fmt == "csv":
        return to_csv(sites, routes).encode("utf-8-sig")  # utf-8-sig so Excel shows accents
    raise ExportError(f"unknown format {fmt!r}; use one of: " + ", ".join(FORMATS))


# ---------------------------------------------------------------- text bits

def poi_name(s: Campsite) -> str:
    """A name worth showing in a POI list. Unnamed sites get their route km,
    so a device's list of them is still usable."""
    if s.name:
        return s.name
    return f"{KIND_LABELS.get(s.kind, 'Campsite')} km {s.along_m / 1000:.0f}"


def summary(s: Campsite) -> str:
    """One line: where it is relative to the route."""
    return f"Route km {s.along_m / 1000:.1f}, {_km(s.distance_m)} off route"


def description(s: Campsite) -> str:
    lines = [KIND_LABELS.get(s.kind, "Campsite"), summary(s)]
    if s.website:
        lines.append(f"Web: {s.website}")
    if s.phone:
        lines.append(f"Tel: {s.phone}")
    for label, key in (("Open", "opening_hours"), ("Tents", "tents"),
                       ("Caravans", "caravans"), ("Fee", "fee"),
                       ("Access", "access"), ("Wheelchair", "wheelchair"),
                       ("Seasonal", "seasonal")):
        if s.tags.get(key) and not (key == "access" and s.tags[key] == "yes"):
            lines.append(f"{label}: {s.tags[key]}")
    lines.append(f"OpenStreetMap: {s.osm_url}")
    lines.append(ATTRIBUTION)
    return "\n".join(lines)


def _count(sites: Sequence[Campsite]) -> str:
    """'3 campsites', or with amenities among them, '3 campsites and 2 toilets'."""
    return count_text(sites, {s.kind for s in sites if s.is_amenity})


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

    root = ET.Element(q("gpx"), {"version": "1.1", "creator": "Camproute"})
    # Element order below follows the GPX 1.1 schema.
    meta = ET.SubElement(root, q("metadata"))
    _sub(meta, q("name"), title)
    _sub(meta, q("desc"), f"{_count(sites)}. {ATTRIBUTION}.")
    cr = ET.SubElement(meta, q("copyright"), {"author": "OpenStreetMap contributors"})
    _sub(cr, q("license"), ODBL_URL)
    ET.SubElement(meta, q("link"), {"href": COPYRIGHT_URL})
    _sub(meta, q("time"), _now())

    for s in sites:
        wpt = ET.SubElement(root, q("wpt"), {"lat": _coord(s.lat), "lon": _coord(s.lon)})
        _sub(wpt, q("name"), poi_name(s))
        _sub(wpt, q("cmt"), summary(s))
        _sub(wpt, q("desc"), description(s))
        _sub(wpt, q("src"), "OpenStreetMap")
        if s.website:
            link = ET.SubElement(wpt, q("link"), {"href": s.website})
            _sub(link, q("text"), "Website")
        link = ET.SubElement(wpt, q("link"), {"href": s.osm_url})
        _sub(link, q("text"), "OpenStreetMap")
        _sub(wpt, q("sym"), GARMIN_SYMBOLS.get(s.kind, "Campground"))
        _sub(wpt, q("type"), KIND_LABELS.get(s.kind, "Campsite"))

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
    _sub(doc, q("description"), f"{_count(sites)}. {ATTRIBUTION}. {COPYRIGHT_URL}")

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
        {"type": "FeatureCollection", "name": title, "attribution": ATTRIBUTION,
         "features": features},
        ensure_ascii=False, indent=1,
    )


# ---------------------------------------------------------------- tables

CSV_FIELDS = [
    "name", "type", "kind", "lat", "lon", "route_km", "off_route_km",
    "website", "phone", "osm_url", "source",
]


def _fields(s: Campsite) -> dict:
    return {
        "type": KIND_LABELS.get(s.kind, "Campsite"),
        "kind": s.kind,
        "route_km": round(s.along_m / 1000, 2),
        "off_route_km": round(s.distance_m / 1000, 3),
        "website": s.website or "",
        "phone": s.phone or "",
        "osm_url": s.osm_url,
        "source": ATTRIBUTION,
    }


def row(s: Campsite) -> dict:
    f = _fields(s)
    return {
        "name": s.name or "",
        "type": f["type"],
        "kind": s.kind,
        "lat": round(s.lat, 7),
        "lon": round(s.lon, 7),
        **{k: f[k] for k in ("route_km", "off_route_km", "website", "phone", "osm_url", "source")},
    }


def to_csv(sites: Sequence[Campsite], routes: Sequence[str] | None = None) -> str:
    """CSV table. ``routes`` (one name per site) adds a leading ``route``
    column, for results gathered from several GPX files."""
    fields = (["route"] if routes is not None else []) + CSV_FIELDS
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=fields)
    writer.writeheader()
    for i, s in enumerate(sites):
        writer.writerow({**({"route": routes[i]} if routes is not None else {}), **row(s)})
    return buf.getvalue()


def to_json(sites: Sequence[Campsite], routes: Sequence[str] | None = None) -> str:
    data = [{**({"route": routes[i]} if routes is not None else {}), **row(s),
             "osm_type": s.osm_type, "osm_id": s.osm_id, "tags": s.tags}
            for i, s in enumerate(sites)]
    return json.dumps(data, ensure_ascii=False, indent=2)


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
