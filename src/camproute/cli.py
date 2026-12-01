"""Command line entry point.

    python -m camproute info route.gpx [more.gpx ...]
    python -m camproute camps route.gpx --distance 5km [-o camps.gpx -o camps.kml]
    python -m camproute camps route.gpx --toilets 500m --water
    python -m camproute web
"""

from __future__ import annotations

import argparse
import os
import re
import sys

from camproute import export
from camproute.campsites import (
    DEFAULT_KINDS,
    MAX_AMENITY_DISTANCE_M,
    Campsite,
    count_text,
    find_campsites,
    plan_search,
)
from camproute.gpx import GpxError, load_gpx
from camproute.overpass import (
    DEFAULT_ENDPOINTS,
    OverpassClient,
    OverpassError,
    default_cache_dir,
)

_UNITS = {"m": 1.0, "km": 1000.0, "mi": 1609.344, "": 1000.0}


def parse_distance(text: str) -> float:
    """'5km' -> 5000.0, '800m' -> 800.0, '3mi' -> 4828.0, '2.5' -> 2500.0 (km)."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(km|m|mi)?\s*", text.lower())
    if not m:
        raise argparse.ArgumentTypeError(
            f"can't read distance {text!r}; use e.g. 5km, 800m or 3mi"
        )
    value = float(m.group(1)) * _UNITS[m.group(2) or ""]
    if value <= 0:
        raise argparse.ArgumentTypeError("distance must be more than zero")
    if value > 50_000:
        raise argparse.ArgumentTypeError("distance is capped at 50 km")
    return value


def parse_amenity_distance(text: str) -> float:
    """Like parse_distance, but capped at 1 km (for --toilets and --water)."""
    value = parse_distance(text)
    if value > MAX_AMENITY_DISTANCE_M:
        raise argparse.ArgumentTypeError(
            f"toilets and drinking water are searched up to "
            f"{MAX_AMENITY_DISTANCE_M / 1000:g} km from the route")
    return value


def _cmd_info(args: argparse.Namespace) -> int:
    status = 0
    for path in args.files:
        try:
            gpx = load_gpx(path)
        except (OSError, GpxError) as exc:
            print(f"{path}: ERROR: {exc}", file=sys.stderr)
            status = 1
            continue

        print(path)
        print(f"  name:      {gpx.name or '(none)'}")
        print(f"  creator:   {gpx.creator or '(unknown)'}  (GPX {gpx.version or '?'})")
        print(f"  tracks:    {len(gpx.tracks)}  "
              f"({sum(len(t.segments) for t in gpx.tracks)} segments)")
        print(f"  routes:    {len(gpx.routes)}")
        print(f"  waypoints: {len(gpx.waypoints)}")
        print(f"  points:    {gpx.point_count}")
        print(f"  length:    {gpx.length_m / 1000:.2f} km")
        b = gpx.bounds()
        if b:
            print(f"  bounds:    lat {b[0]:.5f}..{b[2]:.5f}, lon {b[1]:.5f}..{b[3]:.5f}")
        if gpx.point_count == 0:
            print("  warning:   no track or route points; nothing to search along")
    return status


def _cmd_camps(args: argparse.Namespace) -> int:
    outputs = args.output or []
    for path in outputs:
        try:
            export.format_for(path)
        except export.ExportError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
    if args.with_route and not outputs:
        print("ERROR: --with-route needs an --output file", file=sys.stderr)
        return 1

    try:
        gpx = load_gpx(args.file)
    except (OSError, GpxError) as exc:
        print(f"{args.file}: ERROR: {exc}", file=sys.stderr)
        return 1
    if gpx.point_count == 0:
        print(f"{args.file}: no track or route points; nothing to search along",
              file=sys.stderr)
        return 1

    kinds = DEFAULT_KINDS + (("caravan_site",) if args.caravan else ())
    amenities = {k: d for k, d in (("toilets", args.toilets),
                                   ("drinking_water", args.water)) if d}
    def log(msg: str) -> None:
        print(msg, file=sys.stderr)

    client = OverpassClient(
        endpoints=[args.overpass_url] if args.overpass_url else DEFAULT_ENDPOINTS,
        cache_dir=None if args.no_cache else default_cache_dir(),
        log=log,
    )
    plan = plan_search(gpx.lines(), args.distance, kinds, amenities=amenities)
    extras = "".join(
        f", {label} within {_dist(amenities[k])}"
        for k, label in (("toilets", "toilets"), ("drinking_water", "drinking water"))
        if k in amenities)
    log(f"{gpx.name or args.file}: {gpx.length_m / 1000:.0f} km, "
        f"searching {args.distance / 1000:g} km either side{extras} "
        f"in {len(plan.queries)} Overpass quer{'y' if len(plan.queries) == 1 else 'ies'}")

    try:
        sites = find_campsites(
            gpx, args.distance, client, kinds,
            progress=lambda i, n: log(f"  query {i}/{n}"),
            amenities=amenities,
        )
    except OverpassError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    _print_table(sites, amenities)
    title = gpx.name or os.path.splitext(os.path.basename(args.file))[0]
    what = "Campsites" if not amenities else "Campsites and facilities"
    route = gpx.lines() if args.with_route else None
    for path in outputs:
        try:
            export.write(sites, path, title=f"{what}: {title}", route=route)
        except OSError as exc:
            print(f"ERROR writing {path}: {exc}", file=sys.stderr)
            return 1
        log(f"Wrote {count_text(sites, amenities)} to {path}")
    if sites:
        log(export.ATTRIBUTION)
    return 0


def _dist(m: float) -> str:
    return f"{m / 1000:g} km" if m >= 1000 else f"{m:g} m"


_TABLE_TYPES = {"camp_site": "camp", "caravan_site": "caravan",
                "toilets": "toilets", "drinking_water": "water"}


def _print_table(sites: list[Campsite], amenities: dict[str, float] | None = None) -> None:
    print(f"{count_text(sites, amenities or {})} found")
    if not sites:
        return
    if amenities:
        print(f"{'route km':>8}  {'off km':>6}  {'type':<7}  name")
        for s in sites:
            print(f"{s.along_m / 1000:8.1f}  {s.distance_m / 1000:6.2f}  "
                  f"{_TABLE_TYPES.get(s.kind, s.kind):<7}  {s.display_name}")
        return
    print(f"{'route km':>8}  {'off km':>6}  name")
    for s in sites:
        extra = " (caravan site)" if s.kind == "caravan_site" else ""
        print(f"{s.along_m / 1000:8.1f}  {s.distance_m / 1000:6.2f}  {s.display_name}{extra}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="camproute")
    sub = parser.add_subparsers(dest="command", required=True)

    info = sub.add_parser("info", help="Summarise one or more GPX files")
    info.add_argument("files", nargs="+")
    info.set_defaults(func=_cmd_info)

    camps = sub.add_parser(
        "camps", help="Find campsites near a route (OpenStreetMap data)")
    camps.add_argument("file", help="GPX file with the route")
    camps.add_argument(
        "-d", "--distance", type=parse_distance, default=parse_distance("5km"),
        help="how far from the route to look, e.g. 5km, 800m, 3mi (default 5km; "
             "a bare number is km)")
    camps.add_argument(
        "-o", "--output", action="append", metavar="FILE",
        help="save results to FILE; the extension picks the format: .gpx "
             "(Garmin, OsmAnd, Organic Maps, Locus...), .kml/.kmz (Google My "
             "Maps, Google Earth, Organic Maps), .geojson, .csv or .json. "
             "Repeat for several files")
    camps.add_argument(
        "--with-route", action="store_true",
        help="also put the route itself in .gpx/.kml/.kmz/.geojson output")
    camps.add_argument(
        "--caravan", action="store_true",
        help="include caravan/motorhome sites (tourism=caravan_site)")
    camps.add_argument(
        "--toilets", nargs="?", const=MAX_AMENITY_DISTANCE_M, default=None,
        type=parse_amenity_distance, metavar="DIST",
        help="also find public toilets (amenity=toilets, not private) within "
             "DIST of the route, at most 1km (default 1km)")
    camps.add_argument(
        "--water", nargs="?", const=MAX_AMENITY_DISTANCE_M, default=None,
        type=parse_amenity_distance, metavar="DIST",
        help="also find drinking water (amenity=drinking_water, not private) "
             "within DIST of the route, at most 1km (default 1km)")
    camps.add_argument(
        "--no-cache", action="store_true",
        help="always ask Overpass, ignoring saved results from the last 7 days")
    camps.add_argument("--overpass-url", help="use this Overpass API endpoint")
    camps.set_defaults(func=_cmd_camps)

    web = sub.add_parser(
        "web", help="Open the web interface (upload GPX files in the browser)")
    web.add_argument("--port", type=int, default=8000,
                     help="port to listen on (default 8000)")
    web.add_argument("--no-browser", action="store_true",
                     help="don't open a browser window")
    web.set_defaults(func=_cmd_web)

    args = parser.parse_args(argv)
    return args.func(args)


def _cmd_web(args: argparse.Namespace) -> int:
    from camproute.web import run  # imports Flask, so only when asked for

    run(port=args.port, open_browser=not args.no_browser)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
