"""France's official list of graded campsites (campings classés).

Atout France, the national tourism agency, publishes every graded tourist
accommodation daily on data.gouv.fr under the Licence Ouverte (Etalab open
licence), which allows reuse with credit to the source and its update date:

    https://www.data.gouv.fr/datasets/59c36c6a88ee3826d5998a35/

Camplotter uses the campsite rows: name, address, grade (1 to 5 stars or
"aire naturelle"), number of pitches and website. The list has no
coordinates, so addresses are placed on the map with the government's free
geocoder (Base Adresse Nationale, also Licence Ouverte), in batch CSV
requests. Both downloads are cached on disk.

Graded sites are then merged with OpenStreetMap: a graded site that matches
an OSM campsite (by name and distance, or by website) adds its grade and
pitch count to it; one with no match becomes a campsite of its own, but only
if its address was found to street level. Sites that could only be placed at
their town's centre are used for matching but never added as pins, since the
town centre can be kilometres from the campsite.
"""

from __future__ import annotations

import csv
import dataclasses
import difflib
import io
import json
import re
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path as FsPath
from typing import Callable, Iterable, Sequence
from urllib.parse import urlsplit

from camplotter.campsites import Campsite
from camplotter.geo import RouteIndex
from camplotter.gpx import Point, haversine_m
from camplotter.overpass import USER_AGENT, _ssl_context, default_cache_dir

DATASET_URL = "https://www.data.gouv.fr/datasets/59c36c6a88ee3826d5998a35/"
CSV_URL = ("https://data.classement.atout-france.fr/static/"
           "exportHebergementsClasses/hebergements_classes.csv")
GEOCODER_URLS = (
    "https://data.geopf.fr/geocodage/search/csv",
    "https://api-adresse.data.gouv.fr/search/csv/",
)
LICENCE_URL = "https://www.etalab.gouv.fr/licence-ouverte-open-licence"

LIST_TTL_S = 7 * 24 * 3600
GEOCODE_TTL_S = 180 * 24 * 3600
GEOCODE_BATCH = 2000
MIN_ADDRESS_SCORE = 0.45

# Metropolitan France and Corsica, with a margin. Routes that don't come near
# it skip the download.
FRANCE_BBOX = (41.2, -5.5, 51.3, 9.8)  # south, west, north, east


def attribution(updated: str | None = None) -> str:
    when = f", updated {updated}" if updated else ""
    return ("Graded campsites: Atout France, data.gouv.fr, Licence Ouverte"
            f"{when}. Positions: Base Adresse Nationale")


class FranceDataError(RuntimeError):
    """The graded campsite list could not be downloaded or read."""


@dataclass(frozen=True)
class GradedSite:
    name: str
    address: str
    postcode: str
    commune: str
    grade: str                 # e.g. "3 étoiles" or "Aire naturelle"
    stars: int | None          # 1-5, None for an aire naturelle
    category: str | None       # TOURISME or LOISIRS
    pitches: int | None
    capacity: int | None       # people
    website: str | None
    graded_on: str | None      # date of grading, DD/MM/YYYY as published
    lat: float | None = None
    lon: float | None = None
    precision: str | None = None  # "address", "street", "town" or None if not found
    list_updated: str | None = None  # YYYY-MM-DD the published list was updated

    @property
    def grade_label(self) -> str:
        if self.stars:
            return f"{self.stars} star{'s' if self.stars > 1 else ''}"
        return self.grade.capitalize() if self.grade else "Graded"

    @property
    def full_address(self) -> str:
        return ", ".join(x for x in (self.address, f"{self.postcode} {self.commune}".strip()) if x)

    def geocode_key(self) -> str:
        return "|".join(_norm_text(x) for x in (self.address, self.postcode, self.commune))


@dataclass
class GradedList:
    sites: list[GradedSite]
    updated: str | None  # YYYY-MM-DD of the published file

    @property
    def attribution(self) -> str:
        return attribution(self.updated)


# ------------------------------------------------------------------ loading

def route_near_france(lines: Sequence[Sequence[Point]]) -> bool:
    s, w, n, e = FRANCE_BBOX
    return any(s <= p.lat <= n and w <= p.lon <= e for line in lines for p in line)


def parse_csv(text: str) -> list[GradedSite]:
    """Campsite rows of the Atout France export."""
    text = text.lstrip("﻿")
    reader = csv.DictReader(io.StringIO(text), delimiter=";")
    sites = []
    for row in reader:
        row = {_norm_header(k): (v or "").strip() for k, v in row.items() if k}
        if _norm_text(row.get("typologie etablissement", "")) != "camping":
            continue
        grade = _blank(row.get("classement"))
        m = re.match(r"(\d)", grade or "")
        sites.append(GradedSite(
            name=row.get("nom commercial", ""),
            address=_blank(row.get("adresse")) or "",
            postcode=row.get("code postal", ""),
            commune=row.get("commune", ""),
            grade=grade or "",
            stars=int(m.group(1)) if m else None,
            category=_blank(row.get("categorie")),
            pitches=_int(row.get("nombre d'emplacements")),
            capacity=_int(row.get("capacite d'accueil (personnes)")),
            website=_website(row.get("site internet")),
            graded_on=_blank(row.get("date de classement")),
        ))
    return sites


def load_graded_list(
    cache_dir: FsPath | None = None,
    *,
    geocode: bool = True,
    log: Callable[[str], None] = lambda msg: None,
    opener: Callable[..., object] | None = None,
) -> GradedList:
    """Download (or read from cache) the list and give each site a position."""
    cache_dir = cache_dir if cache_dir is not None else default_cache_dir().parent / "france"
    http = _Http(opener)
    text, updated = _cached_list(cache_dir, http, log)
    sites = [dataclasses.replace(s, list_updated=updated) for s in parse_csv(text)]
    if geocode:
        sites = geocode_sites(sites, cache_dir / "geocode.json", http, log)
    return GradedList(sites=sites, updated=updated)


def _cached_list(cache_dir: FsPath, http: "_Http", log) -> tuple[str, str | None]:
    path = cache_dir / "hebergements_classes.csv"
    meta_path = cache_dir / "hebergements_classes.json"
    fresh = path.exists() and time.time() - path.stat().st_mtime < LIST_TTL_S
    if not fresh:
        log("Downloading France's graded campsite list (Atout France)")
        try:
            body, headers = http.get(CSV_URL)
            updated = _http_date(headers.get("Last-Modified"))
            cache_dir.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
            meta_path.write_text(json.dumps({"updated": updated}), encoding="utf-8")
        except (OSError, urllib.error.URLError) as exc:
            if not path.exists():
                raise FranceDataError(f"couldn't download {CSV_URL}: {exc}") from exc
            log(f"  download failed ({exc}); using the copy from "
                f"{datetime.fromtimestamp(path.stat().st_mtime):%Y-%m-%d}")
    try:
        updated = json.loads(meta_path.read_text(encoding="utf-8")).get("updated")
    except (OSError, ValueError):
        updated = None
    return path.read_bytes().decode("utf-8", errors="replace"), updated


# ---------------------------------------------------------------- geocoding

def geocode_sites(
    sites: list[GradedSite],
    cache_path: FsPath,
    http: "_Http",
    log: Callable[[str], None] = lambda msg: None,
) -> list[GradedSite]:
    cache = _load_json(cache_path)
    now = time.time()
    todo = {s.geocode_key(): s for s in sites
            if not _fresh(cache.get(s.geocode_key()), now)}
    if todo:
        log(f"Placing {len(todo)} graded campsites on the map "
            "(Base Adresse Nationale; saved for next time)")
        found = _geocode_addresses(list(todo.values()), http, log)
        missing = [s for k, s in todo.items() if k not in found]
        if missing:
            found.update(_geocode_towns(missing, http, log))
        for key in todo:
            cache[key] = {"t": now, "r": found.get(key)}
        _save_json(cache_path, cache)

    out = []
    for s in sites:
        r = (cache.get(s.geocode_key()) or {}).get("r")
        if r:
            s = dataclasses.replace(s, lat=r[0], lon=r[1], precision=r[2])
        out.append(s)
    return out


def _geocode_addresses(sites, http, log) -> dict[str, list]:
    rows = [{"key": s.geocode_key(), "adresse": s.address, "city": s.commune,
             "postcode": s.postcode} for s in sites if s.address]
    found = {}
    for res in _batch(rows, ["adresse", "city"], {"postcode": "postcode"}, http, log):
        try:
            score = float(res.get("result_score") or 0)
            lat, lon = float(res["latitude"]), float(res["longitude"])
        except (KeyError, ValueError):
            continue
        rtype = res.get("result_type")
        if res.get("result_status", "ok") != "ok" or score < MIN_ADDRESS_SCORE:
            continue
        if rtype in ("housenumber", "locality"):
            found[res["key"]] = [lat, lon, "address"]
        elif rtype == "street":
            found[res["key"]] = [lat, lon, "street"]
    return found


def _geocode_towns(sites, http, log) -> dict[str, list]:
    rows = [{"key": s.geocode_key(), "city": s.commune, "postcode": s.postcode,
             "type": "municipality"} for s in sites if s.commune]
    found = {}
    for res in _batch(rows, ["city"], {"postcode": "postcode", "type": "type"}, http, log):
        try:
            lat, lon = float(res["latitude"]), float(res["longitude"])
        except (KeyError, ValueError):
            continue
        if res.get("result_type") == "municipality":
            found[res["key"]] = [lat, lon, "town"]
    return found


def _batch(rows, columns, filters, http, log) -> Iterable[dict]:
    if not rows:
        return
    fields = list(rows[0])
    for start in range(0, len(rows), GEOCODE_BATCH):
        chunk = rows[start:start + GEOCODE_BATCH]
        buf = io.StringIO(newline="")
        w = csv.DictWriter(buf, fieldnames=fields, delimiter=";")
        w.writeheader()
        w.writerows(chunk)
        form = [("columns", c) for c in columns] + list(filters.items())
        body = buf.getvalue().encode("utf-8")
        last_error = None
        for url in GEOCODER_URLS:
            try:
                text = http.post_csv(url, body, form)
                break
            except (OSError, urllib.error.URLError) as exc:
                last_error = exc
                log(f"  geocoder {url} failed: {exc}")
        else:
            raise FranceDataError(f"couldn't geocode addresses: {last_error}")
        yield from csv.DictReader(io.StringIO(text.lstrip("﻿")), delimiter=";")
        if start + GEOCODE_BATCH < len(rows):
            log(f"  {start + len(chunk)}/{len(rows)}")


def _fresh(entry, now) -> bool:
    return bool(entry) and now - entry.get("t", 0) < GEOCODE_TTL_S


# ---------------------------------------------------------------- merging

# Words that say "campsite" in some language, or are too common to tell
# campsites apart; they are ignored when comparing names.
_NAME_STOPWORDS = {
    "camping", "campings", "camp", "site", "campsite", "camping-car", "car",
    "municipal", "municipale", "aire", "naturelle", "naturel", "de", "du", "des",
    "la", "le", "les", "l", "d", "et", "en", "au", "aux", "sur", "sous", "the",
    "a", "parc", "domaine", "village", "vacances", "resort", "flower", "sites",
    "yelloh", "huttopia", "sandaya", "siblu", "capfun", "tohapi", "campeole",
    "onlycamp", "europe", "ville", "glamping", "nature",
}

MATCH_ANY_NAME_M = 150.0       # this close, it's the same site whatever the names
MATCH_UNNAMED_M = 500.0        # an unnamed OSM site this close is the same site
MATCH_NAME_M = {"address": 2000.0, "street": 3000.0, "town": 6000.0}
MATCH_WEBSITE_M = 10_000.0
NAME_SIMILARITY = 0.6


def merge_graded(
    osm_sites: list[Campsite],
    graded: Sequence[GradedSite],
    index: RouteIndex,
    distance_m: float,
    log: Callable[[str], None] | None = None,
) -> list[Campsite]:
    """OSM sites with matching graded sites attached, plus unmatched graded
    sites near the route as sites of their own.

    ``osm_sites`` should include campsites somewhat beyond ``distance_m`` so a
    graded site near the edge can match one just outside it (and then drop
    out with it).
    """
    log = log or (lambda msg: None)
    hosts = [i for i, s in enumerate(osm_sites) if s.kind in ("camp_site", "caravan_site")]
    reach = distance_m + max(MATCH_NAME_M.values())
    near: list[tuple[GradedSite, object]] = []
    for g in graded:
        if g.lat is None:
            continue
        n = index.nearest(Point(g.lat, g.lon), max_distance_m=reach)
        if n is not None:
            near.append((g, n))

    # Score every plausible pair, then take the best pairs first so each site
    # is used once.
    pairs = []
    for gi, (g, _) in enumerate(near):
        for oi in hosts:
            score = match_score(g, osm_sites[oi])
            if score is not None:
                pairs.append((score, gi, oi))
    pairs.sort(reverse=True)
    used_g, used_o = set(), set()
    out = list(osm_sites)
    for _, gi, oi in pairs:
        if gi in used_g or oi in used_o:
            continue
        used_g.add(gi)
        used_o.add(oi)
        out[oi] = dataclasses.replace(out[oi], graded=near[gi][0])

    added = town_only = 0
    for gi, (g, n) in enumerate(near):
        if gi in used_g or n.distance_m > distance_m:
            continue
        if g.precision == "town":
            town_only += 1
            log(f"  not added (only its town could be placed): {g.name}, {g.commune}")
            continue
        added += 1
        out.append(Campsite(
            osm_type=None, osm_id=None, lat=g.lat, lon=g.lon, kind="camp_site",
            name=_title_case(g.name), distance_m=n.distance_m, along_m=n.along_m,
            tags={}, graded=g,
        ))
    log(f"Graded campsites (France): {len(used_g)} matched OpenStreetMap, "
        f"{added} added, {town_only} skipped (position only known to town level)")
    return out


def match_score(g: GradedSite, s: Campsite) -> float | None:
    """How sure we are that graded site ``g`` is OSM site ``s`` (higher is
    surer), or None if they're not the same place."""
    d = haversine_m(Point(g.lat, g.lon), Point(s.lat, s.lon))
    sim = name_similarity(g.name, s.name or "") if s.name else 0.0
    same_web = _domain(g.website) is not None and _domain(g.website) == _domain(s.website_osm)
    name_reach = MATCH_NAME_M.get(g.precision or "town", 0.0)
    closeness = 1.0 - min(d / 10_000.0, 1.0)  # tie-breaker
    if same_web and d <= MATCH_WEBSITE_M:
        return 3.0 + sim + closeness
    if sim >= NAME_SIMILARITY and d <= name_reach:
        return 2.0 + sim + closeness
    if g.precision != "town":
        if d <= MATCH_ANY_NAME_M:
            return 1.5 + sim + closeness
        if not s.name and d <= MATCH_UNNAMED_M:
            return 1.0 + closeness
    return None


def name_similarity(a: str, b: str) -> float:
    ta, tb = _name_tokens(a), _name_tokens(b)
    if not ta or not tb:
        return 0.0
    ja = " ".join(sorted(ta))
    jb = " ".join(sorted(tb))
    ratio = difflib.SequenceMatcher(None, ja, jb).ratio()
    overlap = len(ta & tb) / min(len(ta), len(tb))
    return max(ratio, overlap)


def _name_tokens(name: str) -> set[str]:
    words = re.split(r"[^a-z0-9]+", _norm_text(name))
    return {w for w in words if w and w not in _NAME_STOPWORDS and len(w) > 1}


# ---------------------------------------------------------------- helpers

def _norm_text(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", s.lower().replace("’", "'")).strip()


def _norm_header(h: str) -> str:
    return _norm_text(h.lstrip("﻿"))


def _blank(v: str | None) -> str | None:
    v = (v or "").strip()
    return None if v in ("", "-") else v


def _int(v: str | None) -> int | None:
    v = _blank(v)
    try:
        return int(v.replace(" ", "")) if v else None
    except ValueError:
        return None


def _website(v: str | None) -> str | None:
    v = _blank(v)
    if not v or "." not in v:
        return None
    if not re.match(r"https?://", v, re.I):
        v = "http://" + v
    return v


def _domain(url: str | None) -> str | None:
    if not url:
        return None
    if not re.match(r"[a-z]+://", url, re.I):
        url = "http://" + url
    host = (urlsplit(url).hostname or "").lower()
    host = host.removeprefix("www.")
    return host or None


def _title_case(name: str) -> str:
    """The list shouts names in capitals; show them as 'Camping Des Varennes'.
    Mixed-case names are left alone."""
    if name and name.upper() == name:
        small = {"de", "du", "des", "la", "le", "les", "et", "en", "au", "aux", "sur", "d", "l"}
        words = re.split(r"(\W+)", name.lower())
        out = []
        for i, w in enumerate(words):
            out.append(w if (i and w in small) else w[:1].upper() + w[1:])
        return "".join(out)
    return name


def _http_date(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return parsedate_to_datetime(value).astimezone(timezone.utc).date().isoformat()
    except (TypeError, ValueError):
        return None


def _load_json(path: FsPath) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_json(path: FsPath, data: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


class _Http:
    def __init__(self, opener=None):
        self._open = opener or urllib.request.urlopen
        self._ssl = _ssl_context() if opener is None else None

    def _urlopen(self, req, timeout):
        if self._ssl is not None:
            return self._open(req, timeout=timeout, context=self._ssl)
        return self._open(req, timeout=timeout)

    def get(self, url: str) -> tuple[bytes, dict]:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with self._urlopen(req, 120) as resp:
            return resp.read(), dict(resp.headers)

    def post_csv(self, url: str, csv_body: bytes, form: list[tuple[str, str]]) -> str:
        boundary = uuid.uuid4().hex
        parts = []
        for name, value in form:
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"'
                         f"\r\n\r\n{value}\r\n".encode())
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="data"; '
                     f'filename="sites.csv"\r\nContent-Type: text/csv\r\n\r\n'.encode())
        parts.append(csv_body + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        req = urllib.request.Request(
            url, data=b"".join(parts),
            headers={"User-Agent": USER_AGENT,
                     "Content-Type": f"multipart/form-data; boundary={boundary}"})
        with self._urlopen(req, 300) as resp:
            return resp.read().decode("utf-8", errors="replace")
