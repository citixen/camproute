"""Command line entry point.

    python -m camplotter info route.gpx [more.gpx ...]
    python -m camplotter camps route.gpx --distance 5km [-o camps.gpx -o camps.kml]
"""

from __future__ import annotations

import argparse
import os
import re
import sys

from camplotter import export, france
from camplotter.campsites import DEFAULT_KINDS, Campsite, find_campsites, plan_search
from camplotter.gpx import GpxError, load_gpx
from camplotter.overpass import (
    DEFAULT_ENDPOINTS,
    OverpassClient,
    OverpassError,
    default_cache_dir,
)

_UNITS = {"m": 1.0, "km": 1000.0, "mi": 1609.344, "": 1000.0}

# --include names -> OSM kinds.
INCLUDE_CHOICES = {
    "caravan": ("caravan_site",),
    "huts": ("wilderness_hut",),
    "shelters": ("shelter",),
    "pitches": ("camp_pitch",),
}
INCLUDE_CHOICES["all"] = tuple(k for v in INCLUDE_CHOICES.values() for k in v)


def parse_include(text: str) -> tuple[str, ...]:
    kinds: list[str] = []
    for name in (x.strip().lower() for x in text.split(",")):
        if not name:
            continue
        if name not in INCLUDE_CHOICES:
            raise argparse.ArgumentTypeError(
                f"unknown --include {name!r}; use {', '.join(INCLUDE_CHOICES)}")
        kinds.extend(INCLUDE_CHOICES[name])
    return tuple(kinds)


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

    extra = [k for group in (args.include or []) for k in group]
    if args.caravan:
        extra.append("caravan_site")
    kinds = DEFAULT_KINDS + tuple(dict.fromkeys(k for k in extra if k not in DEFAULT_KINDS))

    def log(msg: str) -> None:
        print(msg, file=sys.stderr)

    graded = None
    if not args.no_france and france.route_near_france(gpx.lines()):
        try:
            graded = france.load_graded_list(
                None if not args.no_cache else _temp_cache(), log=log).sites
        except france.FranceDataError as exc:
            log(f"WARNING: {exc}; carrying on with OpenStreetMap only")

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
            graded=graded,
            match_log=log if args.verbose else _quiet_detail(log),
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
        for credit in export.credits(sites):
            log(credit)
    return 0


def _quiet_detail(log):
    """Pass on summary lines only (detail lines start with spaces)."""
    return lambda msg: None if msg.startswith(" ") else log(msg)


def _temp_cache():
    import tempfile
    from pathlib import Path
    return Path(tempfile.mkdtemp(prefix="camplotter-france-"))


def _print_table(sites: list[Campsite]) -> None:
    print(f"{len(sites)} campsite{'s' if len(sites) != 1 else ''} found")
    if not sites:
        return
    print(f"{'route km':>8}  {'off km':>6}  name")
    for s in sites:
        bits = []
        if s.kind != "camp_site":
            bits.append(s.label.lower())
        if s.graded:
            bits.append(f"graded {export.grade_text(s)}")
        if s.osm_type is None:
            bits.append("official list only")
        extra = f" ({'; '.join(bits)})" if bits else ""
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
        help="include caravan/motorhome sites (same as --include caravan)")
    camps.add_argument(
        "--include", type=parse_include, action="append", metavar="TYPES",
        help="also list other places to sleep, comma-separated: caravan "
             "(motorhome sites), huts (unstaffed wilderness huts), shelters "
             "(basic huts and lean-tos), pitches (lone camp pitches that aren't "
             "part of a campsite), or all")
    camps.add_argument(
        "--no-france", action="store_true",
        help="don't add France's official list of graded campsites "
             "(Atout France), which is otherwise used on routes through France")
    camps.add_argument(
        "-v", "--verbose", action="store_true",
        help="say which graded French campsites were left out and why")
    camps.add_argument(
        "--no-cache", action="store_true",
        help="always ask Overpass, ignoring saved results from the last 7 days")
    camps.add_argument("--overpass-url", help="use this Overpass API endpoint")
    camps.set_defaults(func=_cmd_camps)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
