# Camproute

Takes a GPS route (a GPX file), finds campsites within a chosen distance of
it (and, if you like, public toilets and drinking water close to it), and
exports them as POIs for map apps and GPS devices. Use it from the
command line or through a small web page that runs on your own computer.

Campsite data comes from [OpenStreetMap](https://www.openstreetmap.org); see
[Where the data comes from](#where-the-data-comes-from).

## Requirements

- [Python](https://www.python.org/downloads/) 3.11 or newer
- [Git](https://git-scm.com/downloads), to clone the repository
- An internet connection (campsites are looked up on the public Overpass API)

It runs on Windows, macOS and Linux. `pip install -e .` installs the two
dependencies: [truststore](https://pypi.org/project/truststore/), which lets
Python check HTTPS certificates with the operating system's certificate store,
and [Flask](https://flask.palletsprojects.com/) for the web interface.

## Setup

Clone the repository and create a virtual environment in it once:

**Windows (PowerShell)**

```powershell
git clone https://github.com/citixen/camproute.git
cd camproute
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .
```

If PowerShell refuses to run `Activate.ps1`, run
`Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once.

**macOS and Linux**

```bash
git clone https://github.com/citixen/camproute.git
cd camproute
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

On Debian or Ubuntu you may need `sudo apt install python3-venv` first.

In each new terminal, activate the environment again
(`.\.venv\Scripts\Activate.ps1` on Windows, `source .venv/bin/activate` on
macOS and Linux) before running `camproute`. Check it works with:

```
camproute info path/to/route.gpx
```

The examples below use `route.gpx`; give the full path if the file is
somewhere else, for example `"C:\Users\you\Downloads\route.gpx"` or
`~/Downloads/route.gpx`.

## Web interface

```
camproute web
```

Opens Camproute in your browser at http://127.0.0.1:8000. Choose one or
more GPX files, set the distance (km or miles) and whether to include caravan
sites, optionally pick distances for public toilets and drinking water (each
up to 1 km, or "Don't include"), then **Find campsites**. A progress page follows the search (a long
route can take a couple of minutes the first time, and the public
OpenStreetMap server is sometimes busy, which the page tells you about). When
it's done you get a **Download CSV** button, the other formats below, and a
table of the campsites. Press Ctrl+C in the terminal to stop it.

Several files (for example the stages of a trip) are searched one after
another and combined in the order you picked them. The CSV and JSON then get
a `route` column saying which file each campsite came from; route km counts
from the start of that file, and a campsite near two files is listed once,
under the first.

It only listens on your own computer (127.0.0.1), and results are kept in
memory for 6 hours or until you stop it. `--port 8080` picks another port,
`--no-browser` skips opening the browser.

### Limits

So one upload can't tie up the public OpenStreetMap servers for hours, the web
interface checks each search before it starts and explains anything over a
limit:

| Limit | Default | Environment variable |
| --- | --- | --- |
| Total route length, all files together | 3,000 km | `CAMPROUTE_MAX_ROUTE_KM` |
| Distance from the route | 20 km | `CAMPROUTE_MAX_DISTANCE_KM` |
| Size of each GPX file | 10 MB | `CAMPROUTE_MAX_FILE_MB` |
| Files per upload | 5 | `CAMPROUTE_MAX_FILES` |
| Searches one person can have waiting or running | 5 | `CAMPROUTE_MAX_QUEUED` |

Set a variable before starting the web interface to change a limit, or set it
to 0 to turn that limit off:

```powershell
# Windows (PowerShell)
$env:CAMPROUTE_MAX_ROUTE_KM = "5000"
camproute web
```

```bash
# macOS and Linux
CAMPROUTE_MAX_ROUTE_KM=5000 camproute web
```

Each browser's searches run one at a time: start another while one is running
and it waits its turn, with the progress page saying so. Only one search runs
at a time overall, too. The command line (`camproute camps`) has no limits.

## Finding campsites from the command line

```
camproute camps route.gpx --distance 5km
camproute camps route.gpx -d 2km -o camps.gpx -o camps.kml
camproute camps route.gpx -d 3mi --caravan
camproute camps route.gpx -d 5km --toilets 500m --water
```

Prints every campsite within the distance, in route order, with how far along
the route it is and how far off it. Distances accept `m`, `km` or `mi`; a bare
number is km; the default is 5 km and the maximum 50 km. `--caravan` also
includes caravan and motorhome sites.

`--toilets` and `--water` also find public toilets and drinking water (taps,
fountains, springs marked as drinkable), each within its own distance of up
to 1 km; on its own each means 1 km, or give a distance such as
`--toilets 300m`. Put them after the GPX file. Private ones (`access=private`
or `access=no`) are left out. With either, the table gains a type column.
`camproute camps --help` lists every option.

## Exporting to map apps

`-o FILE` saves the campsites; the extension picks the format, and you can
repeat `-o` to write several at once. `--with-route` also puts the route
itself into GPX, KML/KMZ and GeoJSON files, so one file shows both.

| File | Use it with |
|------|-------------|
| `.gpx` | Garmin devices (copy to `Garmin/NewFiles` on the device) and Garmin BaseCamp, OsmAnd, Organic Maps, Locus Map, Gaia GPS, most outdoor apps |
| `.kml` / `.kmz` | Google My Maps (import into a layer), Google Earth, Organic Maps, maps.me |
| `.geojson` | Web maps such as uMap or geojson.io |
| `.csv` | Excel; Google My Maps also imports it (pick `lat`/`lon` as the position) |
| `.json` | Scripts; includes every OpenStreetMap tag |

Each campsite becomes a waypoint/placemark named after the site (unnamed sites
are called e.g. "Campsite km 412" after their position along the route), with
a note of its route km, how far off route it is, website, phone and
OpenStreetMap link. Toilets and drinking water work the same way ("Toilets km
87", "Drinking water km 90"). GPX waypoints use Garmin's `Campground` symbol
(`RV Park` for caravan sites, `Restroom` for toilets, `Drinking Water` for
water) so they show with a matching icon on Garmin units, and their `<type>`
says what they are. KML/KMZ use a separate icon for each type, and CSV,
GeoJSON and JSON have a `type` column (`Campsite`, `Caravan site`, `Toilets`,
`Drinking water`) next to the OSM `kind`. GPX output
validates against the GPX 1.1 schema.

Things to know about the apps:

- **Komoot and Strava** keep only the line when you import a GPX, not its
  waypoints. Plan the route there, then load the campsites into the app or
  device you navigate with.
- **Garmin devices** hold a limited number of saved locations (check your
  model), so a long route at a wide distance may need a smaller `-d`. As a
  guide, a route of roughly 1,000 km across western Europe found about 230 at 5 km.
- **Google My Maps** imports up to 2,000 points per layer.

## Where the data comes from

Campsites come from [OpenStreetMap](https://www.openstreetmap.org)
(`tourism=camp_site`, plus `tourism=caravan_site` with `--caravan`; toilets
are `amenity=toilets` and drinking water `amenity=drinking_water`) through the
free [Overpass API](https://wiki.openstreetmap.org/wiki/Overpass_API). OSM was
chosen because it covers every country on a multi-country route in one place,
needs no API key, and allows reuse. Coverage is good across western Europe,
but small or new sites can be missing and many entries have no name.

The data is © OpenStreetMap contributors and available under the
[Open Database Licence (ODbL)](https://www.openstreetmap.org/copyright).
Every export includes the credit "© OpenStreetMap contributors, ODbL"; keep it
if you share the files or anything made from them.

The public Overpass servers are shared and run by volunteers, so please keep
searches reasonable. The web interface's limits are there for that reason.

### How long routes are handled

Rather than one huge query, the corridor around the route (the route plus the
search distance either side) is covered with roughly 10 km tiles, merged into
strips and sent as a few bounding-box queries of at most about 10,000 km² each.
Every result is then checked against the full-resolution route, so nothing
outside the distance is reported. A 1,500 km route at 5 km takes 3 queries,
usually 1 to 3 minutes depending on how busy the public server is.

Toilets and drinking water are fetched in the same queries, but over a narrow
corridor of 2.5 km tiles that covers just their own distance (at most 1 km),
so a wide campsite search doesn't pull in every toilet in a 40 km band. They
add at most a query or so to a long route.

Results are cached for 7 days, so running the same search again is instant.
The cache is in `%LOCALAPPDATA%\camproute\overpass` on Windows and
`~/.cache/camproute/overpass` on macOS and Linux (or under `$XDG_CACHE_HOME`
if set). `--no-cache` forces a fresh lookup; `--overpass-url` picks a
different Overpass server.

## Using it from Python

```python
from camproute import load_gpx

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
from camproute import find_campsites, load_gpx
from camproute.overpass import OverpassClient, default_cache_dir

sites = find_campsites(load_gpx("route.gpx"), 5000,
                       OverpassClient(cache_dir=default_cache_dir()))
for s in sites:
    s.display_name, s.lat, s.lon, s.distance_m, s.along_m, s.osm_url, s.tags
```

Pass `amenities={"toilets": 500, "drinking_water": 1000}` (metres, at most
1,000 each) to find those too; they come back in the same list, with
`s.kind` set to `toilets` or `drinking_water`.

## Tests

With the virtual environment active:

```
python -m unittest discover -s tests -v
```

The tests use small made-up GPX files and a stand-in for the Overpass server, so they
don't need the internet.

## Licence

The code is under the [MIT licence](LICENSE). Campsite data in the results
is © OpenStreetMap contributors under the
[ODbL](https://www.openstreetmap.org/copyright).
