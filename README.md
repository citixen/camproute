# Camplotter

Takes a GPS route, finds campsites within a chosen distance of it, and exports
them as POIs for map apps.

**Status:** step 1, loading GPX files. Campsite search and export come next.

## Requirements

Python 3.11 or newer. No third-party packages are needed yet.

## Try it

```powershell
pip install -e .
camplotter info "C:\path\to\route.gpx"
```

Or without installing:

```powershell
$env:PYTHONPATH = "src"; python -m camplotter info "C:\path\to\route.gpx"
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
$env:PYTHONPATH = "src"; python -m unittest discover -s tests -v
```
