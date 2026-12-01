# Camplotter

Takes a GPS route, finds campsites within a chosen distance of it, and exports
them as POIs for map apps.

**Status:** GPX loading and campsite search work. Export to map apps comes next.

## Requirements

Python 3.11 or newer. The only third-party package is
[truststore](https://pypi.org/project/truststore/), which lets Python check
HTTPS certificates with the Windows/macOS certificate store; `pip install -e .`
installs it.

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

## Finding campsites

```powershell
camplotter camps "C:\path\to\route.gpx" --distance 5km
camplotter camps route.gpx -d 2km --output camps.csv   # or camps.json
camplotter camps route.gpx -d 3mi --caravan            # include caravan/motorhome sites
```

Prints every campsite within the distance, in route order, with how far along
the route it is and how far off it. `--output` also saves a CSV (opens in
Excel) or a JSON file with all the OpenStreetMap tags. Distances accept `m`,
`km` or `mi`; a bare number is km; the default is 5 km and the maximum 50 km.

### Where the data comes from

Campsites come from [OpenStreetMap](https://www.openstreetmap.org)
(`tourism=camp_site`, plus `tourism=caravan_site` with `--caravan`) through the
free [Overpass API](https://wiki.openstreetmap.org/wiki/Overpass_API). OSM was
chosen because it covers every country on a multi-country route in one place,
needs no API key, and allows reuse (ODbL: credit "© OpenStreetMap
contributors" if you share the results). Coverage is good across western
Europe, but small or new sites can be missing and many entries have no name.

### How long routes are handled

Rather than one huge query, the corridor around the route (the route plus the
search distance either side) is covered with roughly 10 km tiles, merged into
strips and sent as a few bounding-box queries of at most about 10,000 km² each.
Every result is then checked against the full-resolution route, so nothing
outside the distance is reported. A 1,500 km route at 5 km takes 3 queries,
usually 1 to 3 minutes depending on how busy the public server is.

Results are cached for 7 days in `%LOCALAPPDATA%\camplotter\overpass`, so
running the same search again is instant. `--no-cache` forces a fresh lookup;
`--overpass-url` picks a different Overpass server.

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

Searching from Python:

```python
from camplotter import find_campsites, load_gpx
from camplotter.overpass import OverpassClient, default_cache_dir

sites = find_campsites(load_gpx("route.gpx"), 5000,
                       OverpassClient(cache_dir=default_cache_dir()))
for s in sites:
    s.display_name, s.lat, s.lon, s.distance_m, s.along_m, s.osm_url, s.tags
```

## Tests

```powershell
python -m unittest discover -s tests -v
```
