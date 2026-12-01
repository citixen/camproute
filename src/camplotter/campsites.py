"""Find campsites within a given distance of a route.

Data comes from OpenStreetMap via the Overpass API:

1. Cover the route's corridor (the route plus the search distance either
   side) with roughly 10 km x 10 km tiles, merged into strips.
2. Ask Overpass for campsites in those boxes, grouping strips so each
   query covers a bounded area. A 1,500 km route at 5 km needs a handful of
   queries.
3. Check every result against the full-resolution route and keep only those
   truly within the distance, recording how far off the route they are and
   at what distance along it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Callable, Iterable, Sequence

from camplotter.geo import M_PER_DEG_LAT, RouteIndex
from camplotter.gpx import GpxData, Point, haversine_m
from camplotter.overpass import BBox, Fetcher, bbox_query

# OSM tags Camplotter can search for. camp_site is the main one; caravan_site
# is mostly motorhome aires, so it's opt-in.
KIND_FILTERS = {
    "camp_site": '["tourism"="camp_site"]',
    "caravan_site": '["tourism"="caravan_site"]',
}
DEFAULT_KINDS = ("camp_site",)

TILE_M = 10_000.0
MAX_QUERY_KM2 = 10_000.0  # keeps each query well inside Overpass's time limit
MAX_QUERY_BOXES = 40


@dataclass(frozen=True)
class Campsite:
    osm_type: str          # node, way or relation
    osm_id: int
    lat: float
    lon: float
    kind: str              # camp_site or caravan_site
    name: str | None
    distance_m: float      # straight-line distance from the route
    along_m: float         # distance along the route to the nearest point
    tags: dict[str, str] = field(default_factory=dict, compare=False, hash=False)

    @property
    def osm_url(self) -> str:
        return f"https://www.openstreetmap.org/{self.osm_type}/{self.osm_id}"

    @property
    def website(self) -> str | None:
        return self.tags.get("website") or self.tags.get("contact:website")

    @property
    def phone(self) -> str | None:
        return self.tags.get("phone") or self.tags.get("contact:phone")

    @property
    def display_name(self) -> str:
        return self.name or ("Unnamed campsite" if self.kind == "camp_site" else "Unnamed caravan site")


@dataclass
class SearchPlan:
    """The Overpass queries a search will run, so callers can report progress."""

    queries: list[str]
    boxes: list[BBox]
    area_km2: float


def plan_search(
    lines: Sequence[Sequence[Point]],
    distance_m: float,
    kinds: Iterable[str] = DEFAULT_KINDS,
    index: RouteIndex | None = None,
) -> SearchPlan:
    if distance_m <= 0:
        raise ValueError("distance must be positive")
    filters = [KIND_FILTERS[k] for k in kinds]
    if not filters:
        raise ValueError("no campsite kinds selected")
    if index is None:
        index = RouteIndex(lines, cell_m=TILE_M)

    strips = _corridor_strips(lines, distance_m, index)

    queries: list[str] = []
    group: list[BBox] = []
    group_km2 = 0.0
    total_km2 = 0.0
    for box in strips:
        km2 = _bbox_km2(box)
        total_km2 += km2
        if group and (group_km2 + km2 > MAX_QUERY_KM2 or len(group) >= MAX_QUERY_BOXES):
            queries.append(bbox_query(group, filters))
            group, group_km2 = [], 0.0
        group.append(box)
        group_km2 += km2
    if group:
        queries.append(bbox_query(group, filters))
    return SearchPlan(queries=queries, boxes=strips, area_km2=total_km2)


def find_campsites(
    gpx: GpxData,
    distance_m: float,
    fetch: Fetcher,
    kinds: Iterable[str] = DEFAULT_KINDS,
    progress: Callable[[int, int], None] | None = None,
) -> list[Campsite]:
    """Campsites within ``distance_m`` of the route, ordered along the route."""
    kinds = tuple(kinds)
    lines = gpx.lines()
    if not lines:
        return []
    index = RouteIndex(lines, cell_m=TILE_M)
    plan = plan_search(lines, distance_m, kinds, index)

    elements: dict[tuple[str, int], dict] = {}
    for i, query in enumerate(plan.queries, 1):
        if progress:
            progress(i, len(plan.queries))
        for el in fetch(query).get("elements", []):
            elements[(el["type"], el["id"])] = el

    found: list[Campsite] = []
    for el in elements.values():
        site = _to_campsite(el, index, distance_m, kinds)
        if site is not None:
            found.append(site)
    found.sort(key=lambda s: (s.along_m, s.distance_m))
    return found


def _to_campsite(
    el: dict, index: RouteIndex, distance_m: float, kinds: Sequence[str]
) -> Campsite | None:
    tags: dict[str, str] = el.get("tags", {})
    kind = tags.get("tourism")
    if kind not in kinds:
        return None
    if "lat" in el:
        lat, lon = el["lat"], el["lon"]
    elif "center" in el:
        lat, lon = el["center"]["lat"], el["center"]["lon"]
    else:
        return None
    near = index.nearest(Point(lat, lon), max_distance_m=distance_m)
    if near is None:
        return None
    return Campsite(
        osm_type=el["type"],
        osm_id=el["id"],
        lat=lat,
        lon=lon,
        kind=kind,
        name=tags.get("name"),
        distance_m=near.distance_m,
        along_m=near.along_m,
        tags=dict(tags),
    )


def _tile_dlat() -> float:
    return TILE_M / M_PER_DEG_LAT


def _tile_dlon(row: int) -> float:
    """Tile width in degrees for a row, so tiles stay about TILE_M wide."""
    centre_lat = (row + 0.5) * _tile_dlat()
    cos_lat = max(math.cos(math.radians(min(abs(centre_lat), 85.0))), 0.05)
    return TILE_M / (M_PER_DEG_LAT * cos_lat)


def _corridor_strips(
    lines: Sequence[Sequence[Point]], distance_m: float, index: RouteIndex
) -> list[BBox]:
    """Boxes covering every point within distance_m of the route.

    Tiles near the route are collected first (cheap), then each is kept only
    if its centre is within distance_m plus half its diagonal of the route,
    which guarantees no in-range point is lost. Neighbouring tiles in a row
    are merged into one strip.
    """
    dlat = _tile_dlat()
    reach_rows = math.ceil(distance_m / TILE_M) + 1

    candidates: set[tuple[int, int]] = set()
    for p in _densified(lines, TILE_M / 2):
        row = math.floor(p.lat / dlat)
        for r in range(row - reach_rows, row + reach_rows + 1):
            dlon = _tile_dlon(r)
            col = math.floor(p.lon / dlon)
            for c in range(col - reach_rows, col + reach_rows + 1):
                candidates.add((r, c))

    # Tiles are TILE_M square to within a percent or so; allow 2% for that.
    half_diag = math.hypot(TILE_M / 2, TILE_M / 2) * 1.02
    keep: set[tuple[int, int]] = set()
    for r, c in candidates:
        dlon = _tile_dlon(r)
        centre = Point((r + 0.5) * dlat, (c + 0.5) * dlon)
        if index.nearest(centre, max_distance_m=distance_m + half_diag) is not None:
            keep.add((r, c))

    strips: list[BBox] = []
    for r, c in sorted(keep):
        dlon = _tile_dlon(r)
        south, west = r * dlat, c * dlon
        north, east = south + dlat, west + dlon
        if strips and (r, c - 1) in keep and strips[-1][0] == south:
            s0, w0, n0, _ = strips[-1]
            strips[-1] = (s0, w0, n0, east)
        else:
            strips.append((south, west, north, east))
    # Clamp to valid coordinates (tiles at the edges of the map).
    return [
        (max(s, -90.0), max(w, -180.0), min(n, 90.0), min(e, 180.0))
        for s, w, n, e in strips
    ]


def _densified(lines: Sequence[Sequence[Point]], step_m: float) -> Iterable[Point]:
    """Every route point, plus extra points so none are more than step_m apart."""
    for line in lines:
        if not line:
            continue
        yield line[0]
        for a, b in zip(line, line[1:]):
            gap = haversine_m(a, b)
            n = int(gap // step_m)
            for i in range(1, n + 1):
                t = i / (n + 1)
                yield Point(a.lat + (b.lat - a.lat) * t, a.lon + (b.lon - a.lon) * t)
            yield b


def _bbox_km2(box: BBox) -> float:
    s, w, n, e = box
    mid = math.radians((s + n) / 2)
    return ((n - s) * M_PER_DEG_LAT / 1000) * ((e - w) * M_PER_DEG_LAT * math.cos(mid) / 1000)
