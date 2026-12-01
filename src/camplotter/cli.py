"""Command line entry point.

    python -m camplotter info route.gpx [more.gpx ...]
    python -m camplotter camps route.gpx --distance 5km [--output camps.csv]
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys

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
    if args.output:
        try:
            _write_output(sites, args.output)
        except OSError as exc:
            print(f"ERROR writing {args.output}: {exc}", file=sys.stderr)
            return 1
        log(f"Wrote {len(sites)} campsites to {args.output}")
    return 0


def _print_table(sites: list[Campsite]) -> None:
    print(f"{len(sites)} campsite{'s' if len(sites) != 1 else ''} found")
    if not sites:
        return
    print(f"{'route km':>8}  {'off km':>6}  name")
    for s in sites:
        extra = " (caravan site)" if s.kind == "caravan_site" else ""
        print(f"{s.along_m / 1000:8.1f}  {s.distance_m / 1000:6.2f}  {s.display_name}{extra}")


CSV_FIELDS = [
    "name", "kind", "lat", "lon", "route_km", "off_route_km",
    "website", "phone", "osm_url",
]


def _row(s: Campsite) -> dict:
    return {
        "name": s.name or "",
        "kind": s.kind,
        "lat": round(s.lat, 7),
        "lon": round(s.lon, 7),
        "route_km": round(s.along_m / 1000, 2),
        "off_route_km": round(s.distance_m / 1000, 3),
        "website": s.website or "",
        "phone": s.phone or "",
        "osm_url": s.osm_url,
    }


def _write_output(sites: list[Campsite], path: str) -> None:
    if path.lower().endswith(".json"):
        data = [{**_row(s), "osm_type": s.osm_type, "osm_id": s.osm_id, "tags": s.tags}
                for s in sites]
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
    else:
        # utf-8-sig so Excel shows accented names correctly
        with open(path, "w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
            writer.writeheader()
            writer.writerows(_row(s) for s in sites)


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
        "-o", "--output", help="also save results to a .csv or .json file")
    camps.add_argument(
        "--caravan", action="store_true",
        help="include caravan/motorhome sites (tourism=caravan_site)")
    camps.add_argument(
        "--no-cache", action="store_true",
        help="always ask Overpass, ignoring saved results from the last 7 days")
    camps.add_argument("--overpass-url", help="use this Overpass API endpoint")
    camps.set_defaults(func=_cmd_camps)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
