"""Command line entry point.

    python -m camplotter info route.gpx [more.gpx ...]
    python -m camplotter camps route.gpx --distance 5km [-o camps.gpx -o camps.kml]
    python -m camplotter web
"""

from __future__ import annotations

import argparse
import os
import re
import sys

from camplotter import export
from camplotter.campsites import DEFAULT_KINDS, Campsite, find_campsites, plan_search
from camplotter.gpx import GpxError, load_gpx
from camplotter.overpass import (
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
    def log(msg: str) -> None:
        print(msg, file=sys.stderr)

    client = OverpassClient(
        endpoints=[args.overpass_url] if args.overpass_url else DEFAULT_ENDPOINTS,
        cache_dir=None if args.no_cache else default_cache_dir(),
        log=log,
    )
    plan = plan_search(gpx.lines(), args.distance, kinds)
    log(f"{gpx.name or args.file}: {gpx.length_m / 1000:.0f} km, "
        f"searching {args.distance / 1000:g} km either side "
        f"in {len(plan.queries)} Overpass quer{'y' if len(plan.queries) == 1 else 'ies'}")

    try:
        sites = find_campsites(
            gpx, args.distance, client, kinds,
            progress=lambda i, n: log(f"  query {i}/{n}"),
        )
    except OverpassError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    _print_table(sites)
    title = gpx.name or os.path.splitext(os.path.basename(args.file))[0]
    route = gpx.lines() if args.with_route else None
    for path in outputs:
        try:
            export.write(sites, path, title=f"Campsites: {title}", route=route)
        except OSError as exc:
            print(f"ERROR writing {path}: {exc}", file=sys.stderr)
            return 1
        log(f"Wrote {len(sites)} campsites to {path}")
    if sites:
        log(export.ATTRIBUTION)
    return 0


def _print_table(sites: list[Campsite]) -> None:
    print(f"{len(sites)} campsite{'s' if len(sites) != 1 else ''} found")
    if not sites:
        return
    print(f"{'route km':>8}  {'off km':>6}  name")
    for s in sites:
        extra = " (caravan site)" if s.kind == "caravan_site" else ""
        print(f"{s.along_m / 1000:8.1f}  {s.distance_m / 1000:6.2f}  {s.display_name}{extra}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="camplotter")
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
    from camplotter.web import run  # imports Flask, so only when asked for

    run(port=args.port, open_browser=not args.no_browser)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
