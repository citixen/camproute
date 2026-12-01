"""Geometry helpers for working with routes in metres.

Everything here works on (lat, lon) in degrees. Distances between a point and a
route segment use a small local projection centred on the point, which is
accurate to well under 1% for the distances Camplotter cares about (up to a few
tens of kilometres).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Sequence

from camplotter.gpx import EARTH_RADIUS_M, Point, haversine_m

M_PER_DEG_LAT = math.pi * EARTH_RADIUS_M / 180.0  # ~111.2 km


def point_segment_distance_m(
    p: Point, a: Point, b: Point
) -> tuple[float, float]:
    """Shortest distance from p to the segment a-b, in metres.

    Returns (distance_m, t), where t in [0, 1] is how far along a-b the
    closest point lies.
    """
    kx = M_PER_DEG_LAT * math.cos(math.radians(p.lat))
    ky = M_PER_DEG_LAT
    ax, ay = (a.lon - p.lon) * kx, (a.lat - p.lat) * ky
    bx, by = (b.lon - p.lon) * kx, (b.lat - p.lat) * ky
    dx, dy = bx - ax, by - ay
    seg2 = dx * dx + dy * dy
    if seg2 == 0.0:
        t = 0.0
    else:
        t = max(0.0, min(1.0, -(ax * dx + ay * dy) / seg2))
    cx, cy = ax + t * dx, ay + t * dy
    return math.hypot(cx, cy), t


@dataclass(frozen=True)
class Nearest:
    """Where a point sits relative to a route."""

    distance_m: float  # straight-line distance to the closest point of the route
    along_m: float     # how far along the route that closest point is


class RouteIndex:
    """Fast "how far is this point from the route" lookups.

    Route segments are bucketed into a lat/lon grid whose cells are at least
    ``cell_m`` across, so a lookup with ``max_distance_m <= cell_m`` only has to
    check the 3x3 cells around the point.
    """

    def __init__(self, lines: Iterable[Sequence[Point]], cell_m: float = 5000.0):
        if cell_m <= 0:
            raise ValueError("cell_m must be positive")
        self.cell_m = cell_m
        # (a, b, start_along_m, length_m) per segment, in route order.
        self._segments: list[tuple[Point, Point, float, float]] = []
        along = 0.0
        for line in lines:
            if len(line) == 1:
                self._segments.append((line[0], line[0], along, 0.0))
            for a, b in zip(line, line[1:]):
                length = haversine_m(a, b)
                self._segments.append((a, b, along, length))
                along += length
        self.length_m = along

        if self._segments:
            max_abs_lat = max(
                max(abs(a.lat), abs(b.lat)) for a, b, _, _ in self._segments
            )
        else:
            max_abs_lat = 0.0
        # Cap so cells don't explode near the poles.
        cos_lat = max(math.cos(math.radians(min(max_abs_lat, 85.0))), 0.05)
        self._dlat = cell_m / M_PER_DEG_LAT
        self._dlon = cell_m / (M_PER_DEG_LAT * cos_lat)

        self._grid: dict[tuple[int, int], list[int]] = {}
        for i, (a, b, _, _) in enumerate(self._segments):
            r0, r1 = sorted((self._row(a.lat), self._row(b.lat)))
            c0, c1 = sorted((self._col(a.lon), self._col(b.lon)))
            for r in range(r0, r1 + 1):
                for c in range(c0, c1 + 1):
                    self._grid.setdefault((r, c), []).append(i)

    def _row(self, lat: float) -> int:
        return math.floor(lat / self._dlat)

    def _col(self, lon: float) -> int:
        return math.floor(lon / self._dlon)

    def nearest(self, p: Point, max_distance_m: float | None = None) -> Nearest | None:
        """Closest point of the route to ``p``.

        With ``max_distance_m`` set, returns None when the route is further
        away than that. Without it, every segment is checked.
        """
        if not self._segments:
            return None
        if max_distance_m is None:
            candidates: Iterable[int] = range(len(self._segments))
        else:
            reach = max(1, math.ceil(max_distance_m / self.cell_m))
            r, c = self._row(p.lat), self._col(p.lon)
            found: set[int] = set()
            for dr in range(-reach, reach + 1):
                for dc in range(-reach, reach + 1):
                    found.update(self._grid.get((r + dr, c + dc), ()))
            candidates = sorted(found)  # route order, so ties go to the first pass

        best: Nearest | None = None
        for i in candidates:
            a, b, start, length = self._segments[i]
            d, t = point_segment_distance_m(p, a, b)
            if best is None or d < best.distance_m:
                best = Nearest(distance_m=d, along_m=start + t * length)

        if best is None or (max_distance_m is not None and best.distance_m > max_distance_m):
            return None
        return best
