"""Camproute: find campsites along a GPS route."""

from camproute.campsites import Campsite, find_campsites
from camproute.gpx import (
    GpxData,
    GpxError,
    Path,
    Point,
    Waypoint,
    load_gpx,
    parse_gpx,
)

__all__ = [
    "Campsite",
    "find_campsites",
    "GpxData",
    "GpxError",
    "Path",
    "Point",
    "Waypoint",
    "load_gpx",
    "parse_gpx",
]
