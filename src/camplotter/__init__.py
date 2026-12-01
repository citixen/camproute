"""Camplotter: find campsites along a GPS route."""

from camplotter.gpx import (
    GpxData,
    GpxError,
    Path,
    Point,
    Waypoint,
    load_gpx,
    parse_gpx,
)

__all__ = [
    "GpxData",
    "GpxError",
    "Path",
    "Point",
    "Waypoint",
    "load_gpx",
    "parse_gpx",
]
