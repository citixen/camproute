# Camplotter

Takes a GPS route, finds campsites within a chosen distance of it, and exports
them as POIs for map apps.

**Status:** GPX loading, campsite search and export to map apps work.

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
camplotter camps route.gpx -d 2km -o camps.gpx -o camps.kml
camplotter camps route.gpx -d 3mi --caravan            # include caravan/motorhome sites
camplotter camps route.gpx --include huts,shelters     # also huts and lean-tos
```

Prints every campsite within the distance, in route order, with how far along
the route it is and how far off it. On routes through France, French campsites
also show their official grade and pitch count (see below). Distances accept `m`, `km` or `mi`; a bare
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
the data licence requires, plus Atout France when French graded campsites are
included; keep those credits if you share the files. CSV files also have
`grade` and `pitches` columns.

### Other places to sleep

By default only campsites are listed. `--include` adds other kinds, comma
separated (or repeat it); each is labelled in the table and in the exported
files, and has its own Garmin symbol and Google icon:

| `--include` | What it adds (OpenStreetMap tag) |
|-------------|-----------------------------------|
| `caravan` | Caravan and motorhome sites, `tourism=caravan_site` (same as `--caravan`) |
| `huts` | Unstaffed wilderness huts, `tourism=wilderness_hut` |
| `shelters` | Shelters you can sleep in: basic huts and lean-tos, `amenity=shelter` with `shelter_type=basic_hut` or `lean_to` (not bus stops or picnic roofs) |
| `pitches` | Lone camp pitches (`tourism=camp_pitch`) that aren't part of a campsite, such as trekking or bivouac spots |
| `all` | All of the above |

Places tagged `access=private` or `access=no` are always left out. Sites for
members only (e.g. club sites) or that need a permit or booking are kept, and
their description says so. Shelters, huts and pitches within about 100
metres of one another are shown once.

### French graded campsites

On routes through France, Camplotter also uses France's official list of
graded campsites (*campings classés*), published daily by Atout France on
[data.gouv.fr](https://www.data.gouv.fr/datasets/59c36c6a88ee3826d5998a35/)
under the Licence Ouverte. It gives each campsite's grade (1 to 5 stars, or
*aire naturelle*), number of pitches, address and website.

The list has no coordinates, so addresses are placed with the government's
free geocoder (Base Adresse Nationale). The first run downloads the list
(about 4 MB) and geocodes all 5,500 campsites in a few batch requests, which
takes about a minute; both are cached in `%LOCALAPPDATA%\camplotter\france`
(the list for 7 days, positions for 180 days).

Each French site is then matched with OpenStreetMap by name and distance (or
the same website):

- **Matched:** the OSM campsite keeps its position and gains the grade and
  pitch count.
- **Not in OSM:** added as a campsite of its own, marked "official list only",
  if its address was found to street level. Those placed by street only are
  marked approximate.
- **Only its town found:** used for matching but never added, as the town
  centre can be kilometres from the campsite. `-v` lists these.

On Canterbury to Andermatt at 5 km this grades 56 of the campsites found and
adds 4 that OpenStreetMap doesn't have. `--no-france` turns it off. Exports
credit Atout France and the Base Adresse Nationale wherever French data is
used, alongside OpenStreetMap.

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
