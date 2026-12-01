"""Command line entry point.

    python -m camplotter info route.gpx [more.gpx ...]
"""

from __future__ import annotations

import argparse
import sys

from camplotter.gpx import GpxError, load_gpx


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="camplotter")
    sub = parser.add_subparsers(dest="command", required=True)

    info = sub.add_parser("info", help="Summarise one or more GPX files")
    info.add_argument("files", nargs="+")
    info.set_defaults(func=_cmd_info)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
