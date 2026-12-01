"""Load GPX files into a simple, app-independent model.

Handles GPX 1.0 and 1.1 as exported by Komoot, Strava, Garmin Connect and
most other tools:

* tracks    <trk>/<trkseg>/<trkpt>   (recorded rides, Komoot tours, Strava activities)
* routes    <rte>/<rtept>            (planned routes, some Garmin/Komoot exports)
* waypoints <wpt>                    (POIs, highlights)

Vendor extensions (<extensions>, heart rate, power, etc.) are ignored.
"""

from __future__ import annotations

import math
import os
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime
from typing import BinaryIO, Iterator, Literal

EARTH_RADIUS_M = 6_371_008.8


class GpxError(ValueError):
    """Raised when a file is not valid GPX or contains unusable data."""


@dataclass(frozen=True)
class Point:
    lat: float
    lon: float
    ele: float | None = None
    time: datetime | None = None


@dataclass(frozen=True)
class Waypoint(Point):
    name: str | None = None
    desc: str | None = None
    type: str | None = None
    sym: str | None = None


@dataclass
class Path:
    """A track or a route. Routes always have exactly one segment."""

    kind: Literal["track", "route"]
    name: str | None = None
    segments: list[list[Point]] = field(default_factory=list)

    @property
    def points(self) -> list[Point]:
        return [p for seg in self.segments for p in seg]

    @property
    def length_m(self) -> float:
        """Length in metres, not counting gaps between segments."""
        return sum(polyline_length_m(seg) for seg in self.segments)


@dataclass
class GpxData:
    name: str | None = None
    creator: str | None = None
    version: str | None = None
    tracks: list[Path] = field(default_factory=list)
    routes: list[Path] = field(default_factory=list)
    waypoints: list[Waypoint] = field(default_factory=list)

    @property
    def paths(self) -> list[Path]:
        """Tracks followed by routes."""
        return self.tracks + self.routes

    def lines(self) -> list[list[Point]]:
        """Every continuous line in the file (one per track segment or route).

        This is what later steps should buffer when looking for campsites,
        since gaps between segments are not part of the route.
        """
        return [seg for path in self.paths for seg in path.segments if seg]

    @property
    def point_count(self) -> int:
        return sum(len(line) for line in self.lines())

    @property
    def length_m(self) -> float:
        return sum(path.length_m for path in self.paths)

    def bounds(self) -> tuple[float, float, float, float] | None:
        """(min_lat, min_lon, max_lat, max_lon) over all points and waypoints."""
        pts: list[Point] = [p for line in self.lines() for p in line]
        pts.extend(self.waypoints)
        if not pts:
            return None
        lats = [p.lat for p in pts]
        lons = [p.lon for p in pts]
        return min(lats), min(lons), max(lats), max(lons)


# --------------------------------------------------------------------------
# Public loaders
# --------------------------------------------------------------------------

def load_gpx(source: str | os.PathLike[str] | BinaryIO) -> GpxData:
    """Load a GPX file from a path or a binary file object."""
    if hasattr(source, "read"):
        data = source.read()  # type: ignore[union-attr]
    else:
        with open(source, "rb") as fh:
            data = fh.read()
    return parse_gpx(data)


def parse_gpx(data: bytes | str) -> GpxData:
    """Parse GPX content held in memory."""
    if isinstance(data, str):
        data = data.encode("utf-8")
        # An encoding declaration other than UTF-8 would now be wrong.
        data = _strip_xml_declaration(data)
    if not data.strip():
        raise GpxError("File is empty")

    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise GpxError(f"Not valid XML: {exc}") from exc

    if _local(root.tag) != "gpx":
        raise GpxError(f"Not a GPX file (root element is <{_local(root.tag)}>)")

    gpx = GpxData(
        creator=root.get("creator"),
        version=root.get("version"),
    )

    # GPX 1.1 keeps the name in <metadata>; GPX 1.0 puts it directly under <gpx>.
    metadata = _child(root, "metadata")
    gpx.name = _text(metadata, "name") if metadata is not None else None
    if gpx.name is None:
        gpx.name = _text(root, "name")

    for el in _children(root, "wpt"):
        gpx.waypoints.append(_parse_waypoint(el))

    for el in _children(root, "rte"):
        pts = [_parse_point(p) for p in _children(el, "rtept")]
        gpx.routes.append(Path(kind="route", name=_text(el, "name"), segments=[pts]))

    for el in _children(root, "trk"):
        segments = [
            [_parse_point(p) for p in _children(seg, "trkpt")]
            for seg in _children(el, "trkseg")
        ]
        gpx.tracks.append(Path(kind="track", name=_text(el, "name"), segments=segments))

    # Komoot and others often leave the top-level name empty; fall back to the
    # first named track or route so callers always have something to show.
    if gpx.name is None:
        gpx.name = next((p.name for p in gpx.paths if p.name), None)

    return gpx


def polyline_length_m(points: list[Point]) -> float:
    return sum(haversine_m(a, b) for a, b in _pairs(points))


def haversine_m(a: Point, b: Point) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a.lat, a.lon, b.lat, b.lon))
    h = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(min(1.0, h)))


# --------------------------------------------------------------------------
# Internals
# --------------------------------------------------------------------------

def _local(tag: str) -> str:
    """Strip the XML namespace: '{http://www.topografix.com/GPX/1/1}trk' -> 'trk'."""
    return tag.rsplit("}", 1)[-1]


def _children(el: ET.Element, name: str) -> Iterator[ET.Element]:
    return (c for c in el if _local(c.tag) == name)


def _child(el: ET.Element, name: str) -> ET.Element | None:
    return next(_children(el, name), None)


def _text(el: ET.Element | None, name: str) -> str | None:
    if el is None:
        return None
    c = _child(el, name)
    if c is None or c.text is None:
        return None
    t = c.text.strip()
    return t or None


def _parse_point(el: ET.Element) -> Point:
    lat, lon = _parse_latlon(el)
    return Point(lat=lat, lon=lon, ele=_parse_float(_text(el, "ele")), time=_parse_time(_text(el, "time")))


def _parse_waypoint(el: ET.Element) -> Waypoint:
    lat, lon = _parse_latlon(el)
    return Waypoint(
        lat=lat,
        lon=lon,
        ele=_parse_float(_text(el, "ele")),
        time=_parse_time(_text(el, "time")),
        name=_text(el, "name"),
        desc=_text(el, "desc") or _text(el, "cmt"),
        type=_text(el, "type"),
        sym=_text(el, "sym"),
    )


def _parse_latlon(el: ET.Element) -> tuple[float, float]:
    tag = _local(el.tag)
    try:
        lat = float(el.attrib["lat"])
        lon = float(el.attrib["lon"])
    except KeyError as exc:
        raise GpxError(f"<{tag}> is missing the {exc.args[0]} attribute") from None
    except ValueError:
        raise GpxError(f"<{tag}> has a non-numeric lat/lon: {dict(el.attrib)}") from None
    if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lon <= 180.0):
        raise GpxError(f"<{tag}> has an out-of-range coordinate: lat={lat}, lon={lon}")
    return lat, lon


def _parse_float(s: str | None) -> float | None:
    if s is None:
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def _parse_time(s: str | None) -> datetime | None:
    if s is None:
        return None
    try:
        # Python 3.11+ accepts the trailing 'Z' and fractional seconds.
        return datetime.fromisoformat(s)
    except ValueError:
        return None  # a bad timestamp shouldn't make the whole route unusable


def _pairs(points: list[Point]) -> Iterator[tuple[Point, Point]]:
    return zip(points, points[1:])


def _strip_xml_declaration(data: bytes) -> bytes:
    stripped = data.lstrip()
    if stripped.startswith(b"<?xml"):
        end = stripped.find(b"?>")
        if end != -1:
            return stripped[end + 2 :]
    return data
