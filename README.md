# Camplotter

Takes a GPS route, finds campsites within a chosen distance of it, and exports
them as POIs for map apps.

**Status:** GPX loading, campsite search and export to map apps work.

## Requirements

Python 3.11 or newer, plus two packages that `pip install -e .` installs:
[truststore](https://pypi.org/project/truststore/), which lets Python check
HTTPS certificates with the Windows/macOS certificate store, and
[Flask](https://flask.palletsprojects.com/) for the web interface.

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

## Web interface

```powershell
camplotter web
```

Opens Camplotter in your browser at http://127.0.0.1:8000. Choose one or
more GPX files, set the distance (km or miles) and whether to include caravan
sites, then **Find campsites**. A progress page follows the search (a long
route can take a couple of minutes the first time, and the public
OpenStreetMap server is sometimes busy, which the page tells you about). When
it's done you get a **Download CSV** button, the other formats below, and a
table of the campsites. Press Ctrl+C in the terminal to stop it.

Several files (for example the stages of a trip) are searched one after
another and combined in the order you picked them. The CSV and JSON then get
a `route` column saying which file each campsite came from; route km counts
from the start of that file, and a campsite near two files is listed once,
under the first.

### Limits

So one upload can't tie up the public OpenStreetMap servers for hours, the web
interface checks each search before it starts and explains anything over a
limit:

| Limit | Default | Environment variable |
| --- | --- | --- |
| Total route length, all files together | 3,000 km | `CAMPLOTTER_MAX_ROUTE_KM` |
| Distance from the route | 20 km | `CAMPLOTTER_MAX_DISTANCE_KM` |
| Size of each GPX file | 10 MB | `CAMPLOTTER_MAX_FILE_MB` |
| Files per upload | 5 | `CAMPLOTTER_MAX_FILES` |
| Searches one person can have waiting or running | 5 | `CAMPLOTTER_MAX_QUEUED` |

Set a variable before starting the web interface to change a limit, or to 0 to
turn it off:

```powershell
$env:CAMPLOTTER_MAX_ROUTE_KM = "5000"
camplotter web
```

Each browser's searches run one at a time: start another while one is running
and it waits its turn, with the progress page saying so. Only one search runs
at a time overall, too. The command line (`camplotter camps`) has no limits.

It only listens on your own computer (127.0.0.1), and results are kept in
memory for 6 hours or until you stop it. `--port 8080` picks another port,
`--no-browser` skips opening the browser. It's built with
[Flask](https://flask.palletsprojects.com/), which `pip install -e .` installs.

## Finding campsites

```powershell
camplotter camps "C:\path\to\route.gpx" --distance 5km
camplotter camps route.gpx -d 2km -o camps.gpx -o camps.kml
camplotter camps route.gpx -d 3mi --caravan            # include caravan/motorhome sites
```

Prints every campsite within the distance, in route order, with how far along
the route it is and how far off it. Distances accept `m`, `km` or `mi`; a bare
number is km; the default is 5 km and the maximum 50 km.

## Exporting to map apps

`-o FILE` saves the campsites; the extension picks the format, and you can
repeat `-o` to write several at once. `--with-route` also puts the route
itself into GPX, KML/KMZ and GeoJSON files, so one file shows both.

| File | Use it with |
|------|-------------|
| `.gpx` | Garmin devices (copy to `Garmin\NewFiles` on the device) and Garmin BaseCamp, OsmAnd, Organic Maps, Locus Map, Gaia GPS, most outdoor apps |
| `.kml` / `.kmz` | Google My Maps (import into a layer), Google Earth, Organic Maps, maps.me |
| `.geojson` | Web maps such as uMap or geojson.io |
| `.csv` | Excel; Google My Maps also imports it (pick `lat`/`lon` as the position) |
| `.json` | Scripts; includes every OpenStreetMap tag |

Each campsite becomes a waypoint/placemark named after the site (unnamed sites
are called e.g. "Campsite km 412" after their position along the route), with
a note of its route km, how far off route it is, website, phone and
OpenStreetMap link. GPX waypoints use Garmin's `Campground` symbol (`RV Park`
for caravan sites) so they show with a tent icon on Garmin units. GPX output
validates against the GPX 1.1 schema.

Things to know about the apps:

- **Komoot and Strava** keep only the line when you import a GPX, not its
  waypoints. Plan the route there, then load the campsites into the app or
  device you navigate with.
- **Garmin devices** hold a limited number of saved locations (check your
  model), so a long route at a wide distance may need a smaller `-d`. The
  default 5 km on Canterbury to Andermatt gives 229.
- **Google My Maps** imports up to 2,000 points per layer.

Every export credits OpenStreetMap ("© OpenStreetMap contributors, ODbL"), as
the data licence requires; keep that credit if you share the files.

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
