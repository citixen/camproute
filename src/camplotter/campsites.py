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
from typing import TYPE_CHECKING, Callable, Iterable, Sequence

from camplotter.geo import M_PER_DEG_LAT, RouteIndex
from camplotter.gpx import GpxData, Point, haversine_m
from camplotter.overpass import BBox, Fetcher, bbox_query

if TYPE_CHECKING:
    from camplotter.france import GradedSite

# OSM tags Camplotter can search for. camp_site is the main one; the rest are
# opt-in so the default output stays proper campsites:
#   caravan_site    mostly motorhome aires
#   wilderness_hut  unstaffed huts, free to use (mostly mountains)
#   shelter         amenity=shelter that you can sleep in: basic huts and
#                   lean-tos, not bus stops or picnic roofs
#   camp_pitch      lone pitches (trekking or bivouac spots) that aren't part
#                   of a campsite already found
KIND_FILTERS = {
    "camp_site": '["tourism"="camp_site"]',
    "caravan_site": '["tourism"="caravan_site"]',
    "wilderness_hut": '["tourism"="wilderness_hut"]',
    "shelter": '["amenity"="shelter"]["shelter_type"~"^(basic_hut|lean_to)$"]',
    "camp_pitch": '["tourism"="camp_pitch"]',
}
KINDS = tuple(KIND_FILTERS)
DEFAULT_KINDS = ("camp_site",)
KIND_LABELS = {
    "camp_site": "Campsite",
    "caravan_site": "Caravan site",
    "wilderness_hut": "Wilderness hut",
    "shelter": "Shelter",
    "camp_pitch": "Camp pitch",
}
SHELTER_LABELS = {"basic_hut": "Basic hut", "lean_to": "Lean-to"}

# access=* values that mean the public can't stay. "customers" is how many
# ordinary campsites are tagged, "members" is common for club sites (e.g.
# Caravan and Motorhome Club CLs) and "permit" for bivouac zones you book
# online, so those are kept and shown in the description instead.
PRIVATE_ACCESS = {"private", "no"}

# A pitch this close to a campsite (or inside its outline, plus this margin)
# belongs to that campsite.
PITCH_SITE_MARGIN_M = 150.0
# Places of one kind this close together are one place and are shown once:
# a trekking site mapped as several pitches, or a pair of lean-tos.
CLUSTER_M = {"camp_pitch": 150.0, "shelter": 100.0, "wilderness_hut": 100.0}

TILE_M = 10_000.0
MAX_QUERY_KM2 = 10_000.0  # keeps each query well inside Overpass's time limit
MAX_QUERY_BOXES = 40


@dataclass(frozen=True)
class Campsite:
    osm_type: str | None   # node, way or relation; None if not from OSM
    osm_id: int | None
    lat: float
    lon: float
    kind: str              # one of KINDS
    name: str | None
    distance_m: float      # straight-line distance from the route
    along_m: float         # distance along the route to the nearest point
    tags: dict[str, str] = field(default_factory=dict, compare=False, hash=False)
    # French official grading (Atout France), when the site is on that list.
    graded: "GradedSite | None" = field(default=None, compare=False, hash=False)

    @property
    def osm_url(self) -> str | None:
        if self.osm_type is None:
            return None
        return f"https://www.openstreetmap.org/{self.osm_type}/{self.osm_id}"

    @property
    def sources(self) -> tuple[str, ...]:
        """Data sources this site came from: "osm" and/or "atout_france"."""
        out = ()
        if self.osm_type is not None:
            out += ("osm",)
        if self.graded is not None:
            out += ("atout_france",)
        return out

    @property
    def label(self) -> str:
        """What kind of place this is, in words."""
        if self.kind == "shelter":
            sub = SHELTER_LABELS.get(self.tags.get("shelter_type", ""))
            return f"Shelter ({sub.lower()})" if sub else "Shelter"
        return KIND_LABELS.get(self.kind, "Campsite")

    @property
    def website_osm(self) -> str | None:
        return self.tags.get("website") or self.tags.get("contact:website")

    @property
    def website(self) -> str | None:
        return self.website_osm or (self.graded.website if self.graded else None)

    @property
    def phone(self) -> str | None:
        return self.tags.get("phone") or self.tags.get("contact:phone")

    @property
    def display_name(self) -> str:
        return self.name or f"Unnamed {self.label[0].lower()}{self.label[1:]}"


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
    graded: "Sequence[GradedSite] | None" = None,
    match_log: Callable[[str], None] | None = None,
) -> list[Campsite]:
    """Places to camp within ``distance_m`` of the route, ordered along it.

    ``kinds`` picks which OSM place types to return (see KINDS). Places whose
    access tag says they are private are left out.

    ``graded`` is an optional list of officially graded campsites (France's
    Atout France list, already given positions). They are merged with the OSM
    results: a graded site that matches an OSM campsite by name and distance
    adds its grade and pitch count to that campsite; one with no match is
    added as a campsite of its own if its position is known to street level.
    """
    kinds = tuple(kinds)
    unknown = set(kinds) - set(KINDS)
    if unknown:
        raise ValueError(f"unknown kinds: {', '.join(sorted(unknown))}")
    lines = gpx.lines()
    if not lines:
        return []
    index = RouteIndex(lines, cell_m=TILE_M)

    # Pitches need the campsites around them, to tell lone pitches from the
    # pitches of a campsite; merging graded sites needs OSM campsites too.
    query_kinds = list(kinds)
    if "camp_pitch" in kinds or graded:
        query_kinds += [k for k in ("camp_site", "caravan_site") if k not in query_kinds]
    plan = plan_search(lines, distance_m, query_kinds, index)

    elements: dict[tuple[str, int], dict] = {}
    for i, query in enumerate(plan.queries, 1):
        if progress:
            progress(i, len(plan.queries))
        for el in fetch(query).get("elements", []):
            elements[(el["type"], el["id"])] = el

    # Keep places a little beyond the distance for now: a graded site just
    # inside the distance may be the same place as an OSM site just outside.
    reach_m = distance_m + (MATCH_REACH_M if graded else 0.0)
    candidates: list[Campsite] = []
    bounds: dict[tuple[str, int], tuple[float, float, float, float]] = {}
    for el in elements.values():
        site = _to_campsite(el, index, reach_m, query_kinds)
        if site is None or _is_private(site.tags):
            continue
        candidates.append(site)
        if "bounds" in el:
            b = el["bounds"]
            bounds[(el["type"], el["id"])] = (b["minlat"], b["minlon"], b["maxlat"], b["maxlon"])

    if "camp_pitch" in kinds:
        candidates = _lone_pitches(candidates, bounds)
    for kind, radius in CLUSTER_M.items():
        if kind in kinds:
            candidates = _collapse_nearby(candidates, kind, radius)
    if graded:
        from camplotter.france import merge_graded
        candidates = merge_graded(candidates, graded, index, distance_m, log=match_log)

    found = [s for s in candidates if s.kind in kinds and s.distance_m <= distance_m]
    found.sort(key=lambda s: (s.along_m, s.distance_m))
    return found


# How far beyond the search distance OSM campsites are kept while matching
# graded sites to them.
MATCH_REACH_M = 3000.0


def _is_private(tags: dict[str, str]) -> bool:
    return any(
        tags.get(key, "").strip().lower() in PRIVATE_ACCESS
        for key in ("access", "access:tourism")
    )


def _lone_pitches(
    sites: list[Campsite],
    bounds: dict[tuple[str, int], tuple[float, float, float, float]],
) -> list[Campsite]:
    """Drop pitches that belong to a campsite."""
    hosts = [s for s in sites if s.kind in ("camp_site", "caravan_site")]
    pitches = [s for s in sites if s.kind == "camp_pitch"]
    others = [s for s in sites if s.kind != "camp_pitch"]

    def in_host(p: Campsite) -> bool:
        for h in hosts:
            if haversine_m(Point(p.lat, p.lon), Point(h.lat, h.lon)) <= PITCH_SITE_MARGIN_M:
                return True
            b = bounds.get((h.osm_type, h.osm_id))
            if b and _in_bounds(p.lat, p.lon, b, PITCH_SITE_MARGIN_M):
                return True
        return False

    return others + [p for p in pitches if not in_host(p)]


def _collapse_nearby(sites: list[Campsite], kind: str, radius_m: float) -> list[Campsite]:
    """Show places of ``kind`` within radius_m of each other once, keeping
    a named one, else the one nearest the route."""
    group = sorted((s for s in sites if s.kind == kind),
                   key=lambda s: (s.name is None, s.distance_m))
    kept: list[Campsite] = []
    for s in group:
        if all(haversine_m(Point(s.lat, s.lon), Point(k.lat, k.lon)) > radius_m
               for k in kept):
            kept.append(s)
    return [s for s in sites if s.kind != kind] + kept


def _in_bounds(lat: float, lon: float, b: tuple[float, float, float, float],
               margin_m: float) -> bool:
    s, w, n, e = b
    dlat = margin_m / M_PER_DEG_LAT
    dlon = margin_m / (M_PER_DEG_LAT * max(math.cos(math.radians(lat)), 0.05))
    return s - dlat <= lat <= n + dlat and w - dlon <= lon <= e + dlon


def kind_of(tags: dict[str, str]) -> str | None:
    """Which of KINDS an OSM object is, if any."""
    tourism = tags.get("tourism")
    if tourism in ("camp_site", "caravan_site", "wilderness_hut", "camp_pitch"):
        return tourism
    if tags.get("amenity") == "shelter" and tags.get("shelter_type") in SHELTER_LABELS:
        return "shelter"
    return None


def _to_campsite(
    el: dict, index: RouteIndex, distance_m: float, kinds: Sequence[str]
) -> Campsite | None:
    tags: dict[str, str] = el.get("tags", {})
    kind = kind_of(tags)
    if kind not in kinds:
        return None
    if "lat" in el:
        lat, lon = el["lat"], el["lon"]
    elif "center" in el:
        lat, lon = el["center"]["lat"], el["center"]["lon"]
    elif "bounds" in el:
        # Overpass's own "center" is the middle of the bounding box too.
        b = el["bounds"]
        lat, lon = (b["minlat"] + b["maxlat"]) / 2, (b["minlon"] + b["maxlon"]) / 2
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
