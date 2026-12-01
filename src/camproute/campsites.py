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

Public toilets and drinking water ("amenities") can be found too, each with
its own distance of at most 1 km. They come from the same Overpass queries as
the campsites, but over a narrower corridor of smaller tiles, so a 20 km
campsite search doesn't fetch every toilet in a 40 km wide band.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Callable, Iterable, Mapping, Sequence

from camproute.geo import M_PER_DEG_LAT, RouteIndex
from camproute.gpx import GpxData, Point, haversine_m
from camproute.overpass import BBox, Fetcher, multi_bbox_query

# OSM tags Camproute can search for. camp_site is the main one; caravan_site
# is mostly motorhome aires, so it's opt-in.
KIND_FILTERS = {
    "camp_site": '["tourism"="camp_site"]',
    "caravan_site": '["tourism"="caravan_site"]',
}
DEFAULT_KINDS = ("camp_site",)

# Optional amenities, each searched within its own (short) distance. Private
# ones are left out: access=private or access=no means walkers can't use it.
NOT_PRIVATE = '["access"!~"^(private|no)$"]'
AMENITY_FILTERS = {
    "toilets": '["amenity"="toilets"]' + NOT_PRIVATE,
    "drinking_water": '["amenity"="drinking_water"]' + NOT_PRIVATE,
}
PRIVATE_ACCESS = {"private", "no"}
MAX_AMENITY_DISTANCE_M = 1000.0

TILE_M = 10_000.0
AMENITY_TILE_M = 2_500.0  # smaller tiles keep the 1 km corridor narrow
MAX_QUERY_KM2 = 10_000.0  # keeps each query well inside Overpass's time limit
MAX_QUERY_BOXES = 40
MAX_QUERY_AMENITY_BOXES = 200  # small boxes, so more of them per query


@dataclass(frozen=True)
class Campsite:
    osm_type: str          # node, way or relation
    osm_id: int
    lat: float
    lon: float
    kind: str              # camp_site, caravan_site, toilets or drinking_water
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
    def is_amenity(self) -> bool:
        """Toilets or drinking water, rather than a place to stay."""
        return self.kind in AMENITY_FILTERS

    @property
    def display_name(self) -> str:
        return self.name or f"Unnamed {KIND_NAMES.get(self.kind, 'campsite')}"


# Lower-case names for messages ("Unnamed toilets", "3 drinking water points").
KIND_NAMES = {
    "camp_site": "campsite",
    "caravan_site": "caravan site",
    "toilets": "toilets",
    "drinking_water": "drinking water point",
}


def count_text(sites: Sequence["Campsite"], amenities: Iterable[str] = ()) -> str:
    """'2 campsites, 5 toilets and 1 drinking water point'. Campsites
    (caravan sites included) are always counted; amenities when searched for."""
    def n(count: int, one: str, many: str) -> str:
        return f"{count} {one if count == 1 else many}"

    parts = [n(sum(1 for s in sites if not s.is_amenity), "campsite", "campsites")]
    for kind in AMENITY_FILTERS:
        if kind in amenities:
            count = sum(1 for s in sites if s.kind == kind)
            if kind == "toilets":
                parts.append(n(count, "toilet", "toilets"))
            else:
                parts.append(n(count, "drinking water point", "drinking water points"))
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


@dataclass
class SearchPlan:
    """The Overpass queries a search will run, so callers can report progress."""

    queries: list[str]
    boxes: list[BBox]
    area_km2: float
    amenity_boxes: list[BBox] = field(default_factory=list)


def check_amenities(amenities: Mapping[str, float] | None) -> dict[str, float]:
    """Validated {amenity kind: distance in metres}. Raises ValueError."""
    out: dict[str, float] = {}
    for kind, dist in (amenities or {}).items():
        if kind not in AMENITY_FILTERS:
            raise ValueError(f"unknown amenity {kind!r}")
        if not dist > 0:
            raise ValueError(f"{kind} distance must be positive")
        if dist > MAX_AMENITY_DISTANCE_M:
            raise ValueError(f"{kind} distance is capped at {MAX_AMENITY_DISTANCE_M:g} m")
        out[kind] = float(dist)
    return out


def plan_search(
    lines: Sequence[Sequence[Point]],
    distance_m: float,
    kinds: Iterable[str] = DEFAULT_KINDS,
    index: RouteIndex | None = None,
    amenities: Mapping[str, float] | None = None,
) -> SearchPlan:
    """``amenities`` maps amenity kinds (keys of AMENITY_FILTERS) to their
    own search distance in metres, at most MAX_AMENITY_DISTANCE_M."""
    if distance_m <= 0:
        raise ValueError("distance must be positive")
    filters = [KIND_FILTERS[k] for k in kinds]
    if not filters:
        raise ValueError("no campsite kinds selected")
    amenities = check_amenities(amenities)
    if index is None:
        index = RouteIndex(lines, cell_m=TILE_M)

    strips = _corridor_strips(lines, distance_m, index)
    # (box, is_amenity box), sorted south to north so each query covers one
    # stretch of the route for both campsites and amenities.
    items = [(box, False) for box in strips]
    amenity_boxes: list[BBox] = []
    if amenities:
        amenity_boxes = _corridor_strips(
            lines, max(amenities.values()), index, tile_m=AMENITY_TILE_M)
        items += [(box, True) for box in amenity_boxes]
        items.sort(key=lambda item: (item[0][0], item[0][1], item[1]))
    amenity_filters = [AMENITY_FILTERS[k] for k in amenities]

    queries: list[str] = []
    group: list[tuple[BBox, bool]] = []
    group_cost = 0.0
    total_km2 = 0.0

    def flush() -> None:
        camp = [b for b, a in group if not a]
        extra = [b for b, a in group if a]
        queries.append(multi_bbox_query([(camp, filters), (extra, amenity_filters)]))

    for box, is_amenity in items:
        km2 = _bbox_km2(box)
        total_km2 += km2
        cost = km2
        n_camp = sum(1 for _, a in group if not a)
        n_amenity = len(group) - n_camp
        full = (group_cost + cost > MAX_QUERY_KM2
                or (not is_amenity and n_camp >= MAX_QUERY_BOXES)
                or (is_amenity and n_amenity >= MAX_QUERY_AMENITY_BOXES))
        if group and full:
            flush()
            group, group_cost = [], 0.0
        group.append((box, is_amenity))
        group_cost += cost
    if group:
        flush()
    return SearchPlan(queries=queries, boxes=strips, area_km2=total_km2,
                      amenity_boxes=amenity_boxes)


def find_campsites(
    gpx: GpxData,
    distance_m: float,
    fetch: Fetcher,
    kinds: Iterable[str] = DEFAULT_KINDS,
    progress: Callable[[int, int], None] | None = None,
    amenities: Mapping[str, float] | None = None,
) -> list[Campsite]:
    """Campsites within ``distance_m`` of the route, plus any ``amenities``
    ({"toilets": 500, "drinking_water": 1000}: kind to its own distance in
    metres), all ordered along the route."""
    kinds = tuple(kinds)
    amenities = check_amenities(amenities)
    lines = gpx.lines()
    if not lines:
        return []
    index = RouteIndex(lines, cell_m=TILE_M)
    plan = plan_search(lines, distance_m, kinds, index, amenities)

    elements: dict[tuple[str, int], dict] = {}
    for i, query in enumerate(plan.queries, 1):
        if progress:
            progress(i, len(plan.queries))
        for el in fetch(query).get("elements", []):
            elements[(el["type"], el["id"])] = el

    found: list[Campsite] = []
    for el in elements.values():
        site = _to_campsite(el, index, distance_m, kinds, amenities)
        if site is not None:
            found.append(site)
    found.sort(key=lambda s: (s.along_m, s.distance_m))
    return found


def _to_campsite(
    el: dict, index: RouteIndex, distance_m: float, kinds: Sequence[str],
    amenities: Mapping[str, float] | None = None,
) -> Campsite | None:
    tags: dict[str, str] = el.get("tags", {})
    amenities = amenities or {}
    kind = tags.get("tourism")
    if kind in kinds:
        max_m = distance_m
    else:
        kind = tags.get("amenity")
        if kind not in amenities or tags.get("access") in PRIVATE_ACCESS:
            return None
        max_m = amenities[kind]
    if "lat" in el:
        lat, lon = el["lat"], el["lon"]
    elif "center" in el:
        lat, lon = el["center"]["lat"], el["center"]["lon"]
    else:
        return None
    near = index.nearest(Point(lat, lon), max_distance_m=max_m)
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


def _tile_dlat(tile_m: float = TILE_M) -> float:
    return tile_m / M_PER_DEG_LAT


def _tile_dlon(row: int, tile_m: float = TILE_M) -> float:
    """Tile width in degrees for a row, so tiles stay about tile_m wide."""
    centre_lat = (row + 0.5) * _tile_dlat(tile_m)
    cos_lat = max(math.cos(math.radians(min(abs(centre_lat), 85.0))), 0.05)
    return tile_m / (M_PER_DEG_LAT * cos_lat)


def _corridor_strips(
    lines: Sequence[Sequence[Point]], distance_m: float, index: RouteIndex,
    tile_m: float = TILE_M,
) -> list[BBox]:
    """Boxes covering every point within distance_m of the route.

    Tiles near the route are collected first (cheap), then each is kept only
    if its centre is within distance_m plus half its diagonal of the route,
    which guarantees no in-range point is lost. Neighbouring tiles in a row
    are merged into one strip.
    """
    dlat = _tile_dlat(tile_m)
    reach_rows = math.ceil(distance_m / tile_m) + 1

    candidates: set[tuple[int, int]] = set()
    for p in _densified(lines, tile_m / 2):
        row = math.floor(p.lat / dlat)
        for r in range(row - reach_rows, row + reach_rows + 1):
            dlon = _tile_dlon(r, tile_m)
            col = math.floor(p.lon / dlon)
            for c in range(col - reach_rows, col + reach_rows + 1):
                candidates.add((r, c))

    # Tiles are tile_m square to within a percent or so; allow 2% for that.
    half_diag = math.hypot(tile_m / 2, tile_m / 2) * 1.02
    keep: set[tuple[int, int]] = set()
    for r, c in candidates:
        dlon = _tile_dlon(r, tile_m)
        centre = Point((r + 0.5) * dlat, (c + 0.5) * dlon)
        if index.nearest(centre, max_distance_m=distance_m + half_diag) is not None:
            keep.add((r, c))

    strips: list[BBox] = []
    for r, c in sorted(keep):
        dlon = _tile_dlon(r, tile_m)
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
