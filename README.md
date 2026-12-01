# Camplotter

Takes a GPS route, finds campsites within a chosen distance of it, and exports
them as POIs for map apps.

**Status:** step 1, loading GPX files. Campsite search and export come next.

## Requirements

Python 3.11 or newer. No third-party packages are needed yet.

## Setup

Create the virtual environment once, then activate it in each new terminal:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .
```

If PowerShell refuses to run `Activate.ps1`, run
`Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once.

## Try it

```powershell
camplotter info "C:\path\to\route.gpx"
```

## Using the loader

```python
from camplotter import load_gpx

gpx = load_gpx("route.gpx")
gpx.name, gpx.creator
gpx.tracks, gpx.routes, gpx.waypoints
gpx.lines()      # every continuous line (track segment or route), as lists of Point
gpx.length_m     # metres, gaps between segments not counted
gpx.bounds()     # (min_lat, min_lon, max_lat, max_lon)
```

Handles GPX 1.0 and 1.1 tracks (`trk/trkseg/trkpt`), routes (`rte/rtept`) and
waypoints (`wpt`), with or without the GPX namespace, and ignores vendor
extensions (heart rate, cadence, etc). Bad elevations or timestamps are dropped
rather than failing the file; missing or out-of-range coordinates raise
`GpxError`.

## Tests

```powershell
python -m unittest discover -s tests -v
```
