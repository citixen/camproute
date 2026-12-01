"""A small local web interface: upload GPX files, watch the search, download.

Run it with ``camproute web`` (or ``python -m camproute.web``); it opens
http://127.0.0.1:8000 in the browser. It only listens on this computer.

Flask was chosen because it's one small, well-known package that handles file
uploads and templates, and its built-in server is fine for one person on their
own PC. The search itself runs in a background thread; the job page polls a
JSON status URL once a second to drive the progress bar, so there's no
websocket or task queue to set up.

Several GPX files can be uploaded at once (for example the stages of one
trip). Each is searched separately; the results are combined in upload order,
and a campsite near two files is listed once, under the first.

Uploads are checked against the limits in ``camproute.web.limits`` (route
length, distance, file size and count) before anything is searched. Each
browser gets a cookie naming it, and its searches run one at a time; later
ones wait their turn.
"""

from __future__ import annotations

import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable, Iterable

from flask import Flask, abort, g, jsonify, redirect, render_template, request, url_for, Response

from camproute import export
from camproute.campsites import (
    DEFAULT_KINDS,
    MAX_AMENITY_DISTANCE_M,
    Campsite,
    count_text,
    find_campsites,
    plan_search,
)
from camproute.gpx import GpxData, GpxError, Point, parse_gpx
from camproute.overpass import Fetcher, OverpassClient, OverpassError, default_cache_dir
from camproute.web.limits import Limits

USER_COOKIE = "camproute_user"
KEEP_JOBS_S = 6 * 3600  # finished searches stay downloadable this long

FORMAT_INFO = [
    # (format, label, what it's for)
    ("csv", "CSV", "Excel, Google Sheets; Google My Maps imports it too"),
    ("gpx", "GPX", "Garmin devices and BaseCamp, OsmAnd, Organic Maps, Locus, Gaia GPS"),
    ("kml", "KML", "Google My Maps, Google Earth, Organic Maps"),
    ("kmz", "KMZ", "Zipped KML, for apps or email that prefer it"),
    ("geojson", "GeoJSON", "Web maps such as uMap or geojson.io"),
    ("json", "JSON", "Scripts; includes every OpenStreetMap tag"),
]
ROUTE_FORMATS = {"gpx", "kml", "kmz", "geojson"}  # can carry the route line too
UNITS = {"km": 1000.0, "mi": 1609.344}

# Toilets and drinking water: (form field, kind, label), each with its own
# distance picked from AMENITY_DISTANCES (metres; 0 = don't search).
AMENITY_FIELDS = [
    ("toilets", "toilets", "Public toilets"),
    ("water", "drinking_water", "Drinking water"),
]
AMENITY_DISTANCES = [0, 100, 250, 500, 1000]
# Small labels beside a name in the results table (campsites get none).
KIND_TAGS = {"caravan_site": "caravan", "toilets": "toilets", "drinking_water": "water"}


@dataclass
class RouteFile:
    name: str          # shown to the user and used in the "route" column
    gpx: GpxData

    @property
    def length_km(self) -> float:
        return self.gpx.length_m / 1000


@dataclass
class Job:
    id: str
    routes: list[RouteFile]
    distance_m: float
    distance_label: str
    kinds: tuple[str, ...]
    amenities: dict[str, float] = field(default_factory=dict)  # kind -> metres
    owner: str = ""               # who asked: the browser's cookie
    state: str = "queued"         # queued, running, done, error
    message: str = "Waiting to start"
    note: str = ""                # e.g. "server busy, retrying"; cleared on the next query
    done_queries: int = 0
    total_queries: int = 0
    current_route: int = 0        # 1-based while running
    sites: list[Campsite] = field(default_factory=list)
    site_routes: list[str] = field(default_factory=list)
    error: str | None = None
    created: float = field(default_factory=time.time)
    started: float | None = None
    finished: float | None = None

    @property
    def title(self) -> str:
        names = [r.name for r in self.routes]
        return names[0] if len(names) == 1 else f"{names[0]} + {len(names) - 1} more"

    @property
    def active(self) -> bool:
        return self.state in ("queued", "running")

    @property
    def multi(self) -> bool:
        return len(self.routes) > 1

    @property
    def amenity_parts(self) -> list[str]:
        """['toilets within 500 m', 'drinking water within 1 km'] for the
        amenities searched for."""
        return [f"{label} within {_metres_text(self.amenities[kind])}"
                for kind, label in (("toilets", "toilets"),
                                    ("drinking_water", "drinking water"))
                if kind in self.amenities]

    def status(self) -> dict:
        now = self.finished or time.time()
        return {
            "state": self.state,
            "message": self.message,
            "note": self.note,
            "done": self.done_queries,
            "total": self.total_queries,
            "route": self.current_route,
            "routes": len(self.routes),
            "count": len(self.sites),
            "error": self.error,
            "elapsed": round(now - self.started) if self.started else 0,
        }


class JobRunner:
    """Holds jobs in memory and runs each in a background thread.

    Jobs start in the order they were submitted, but never two from the same
    person at once, and at most ``max_running`` in all (1 by default, so the
    public Overpass servers only see one search from us at a time)."""

    def __init__(self, fetcher_factory: Callable[[Callable[[str], None]], Fetcher],
                 max_running: int = 1):
        self.fetcher_factory = fetcher_factory
        self.max_running = max_running
        self.jobs: dict[str, Job] = {}
        self._queue: list[Job] = []                 # waiting, oldest first
        self._cond = threading.Condition()          # guards jobs and _queue

    def submit(self, job: Job, max_active: int = 0) -> None:
        """Queue a job. Raises TooManyJobs if its owner already has
        ``max_active`` (0: no limit) searches waiting or running."""
        with self._cond:
            self._prune()
            if max_active and self.active_count(job.owner) >= max_active:
                raise TooManyJobs(max_active)
            self.jobs[job.id] = job
            self._queue.append(job)
            self._update_waiting()
        threading.Thread(target=self._run, args=(job,), daemon=True,
                         name=f"camproute-job-{job.id[:8]}").start()

    def get(self, job_id: str) -> Job | None:
        with self._cond:
            return self.jobs.get(job_id)

    def active_count(self, owner: str) -> int:
        with self._cond:
            return sum(1 for j in self.jobs.values() if j.owner == owner and j.active)

    def _prune(self) -> None:
        cutoff = time.time() - KEEP_JOBS_S
        for jid in [j.id for j in self.jobs.values()
                    if j.finished and j.finished < cutoff]:
            del self.jobs[jid]

    def _running(self) -> list[Job]:
        return [j for j in self.jobs.values() if j.state == "running"]

    def _next_jobs(self) -> list[Job]:
        """The queued jobs that may start now, oldest first."""
        running = self._running()
        busy = {j.owner for j in running}
        free = (self.max_running - len(running)) if self.max_running else len(self._queue)
        ready = []
        for job in self._queue:
            if len(ready) >= free:
                break
            if job.owner not in busy:
                ready.append(job)
                busy.add(job.owner)
        return ready

    def _update_waiting(self) -> None:
        """Tell each queued job why it's waiting."""
        ready = self._next_jobs()
        busy = {j.owner for j in self._running()}
        for pos, job in enumerate(self._queue):
            if job in ready:
                continue
            mine = [j for j in self._queue[:pos] if j.owner == job.owner]
            if job.owner in busy or mine:
                n = len(mine) + (job.owner in busy)
                job.message = ("Waiting for your earlier search to finish" if n == 1
                               else f"Waiting for your {n} earlier searches to finish")
            else:
                job.message = "Waiting for another search to finish"

    def _run(self, job: Job) -> None:
        with self._cond:
            while job not in self._next_jobs():
                self._cond.wait()
            self._queue.remove(job)
            job.state = "running"
            job.started = time.time()
            self._update_waiting()
        try:
            self._search(job)
        except OverpassError as exc:
            job.state, job.error = "error", str(exc)
            job.message = "The OpenStreetMap server didn't answer"
        except Exception as exc:  # report anything else rather than hang the page
            job.state, job.error = "error", f"{type(exc).__name__}: {exc}"
            job.message = "Something went wrong"
        else:
            job.state = "done"
            job.message = f"Found {count_text(job.sites, job.amenities)}"
        finally:
            job.note = ""
            job.finished = time.time()
            with self._cond:
                self._update_waiting()
                self._cond.notify_all()

    def _search(self, job: Job) -> None:
        job.message = "Planning the search"
        per_route = [len(plan_search(r.gpx.lines(), job.distance_m, job.kinds,
                                     amenities=job.amenities).queries)
                     for r in job.routes]
        job.total_queries = sum(per_route)

        def log(msg: str) -> None:
            job.note = friendly_log(msg)

        fetch = self.fetcher_factory(log)
        seen: set[tuple[str, int]] = set()
        before = 0
        for i, route in enumerate(job.routes, 1):
            job.current_route = i
            prefix = f"{route.name}: " if job.multi else ""

            def progress(q: int, n: int, before=before, prefix=prefix) -> None:
                job.done_queries = before + q - 1
                job.note = ""
                job.message = (f"{prefix}searching OpenStreetMap, "
                               f"query {q} of {n}")

            sites = find_campsites(route.gpx, job.distance_m, fetch, job.kinds,
                                   progress=progress, amenities=job.amenities)
            before += per_route[i - 1]
            job.done_queries = before
            for s in sites:
                key = (s.osm_type, s.osm_id)
                if key in seen:
                    continue
                seen.add(key)
                job.sites.append(s)
                job.site_routes.append(route.name)


class TooManyJobs(Exception):
    def __init__(self, limit: int):
        super().__init__(f"You already have {limit} search{'es' if limit != 1 else ''} "
                         "waiting or running. Wait for one to finish, then try again.")


def friendly_log(msg: str) -> str:
    """Turn the Overpass client's log lines into something for the progress page."""
    msg = msg.strip()
    m = re.match(r"Overpass busy \((.*)\), retrying in (\d+)s", msg)
    if m:
        return f"The OpenStreetMap server is busy; trying again in {m.group(2)} s"
    if msg.startswith("giving up on"):
        return "That OpenStreetMap server isn't answering; trying another one"
    return msg


def _default_fetcher_factory(log: Callable[[str], None]) -> Fetcher:
    return OverpassClient(cache_dir=default_cache_dir(), log=log)


def parse_distance_form(value: str, unit: str, limits: Limits | None = None) -> float:
    """Distance in metres from the form's number and unit. Raises ValueError."""
    limits = limits or Limits()
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError("Enter a distance, for example 5") from None
    if unit not in UNITS:
        raise ValueError("Pick km or miles")
    metres = number * UNITS[unit]
    if not metres > 0:
        raise ValueError("The distance must be more than zero")
    if limits.max_distance_m and metres > limits.max_distance_m:
        raise ValueError(f"The distance can be at most {limits.distance_text()}")
    return metres


def parse_amenity_form(form) -> dict[str, float]:
    """{kind: metres} for the amenities the form asks for. Raises ValueError."""
    out: dict[str, float] = {}
    for name, kind, label in AMENITY_FIELDS:
        raw = (form.get(name) or "0").strip()
        try:
            metres = float(raw)
        except ValueError:
            raise ValueError(f"Pick a distance for {label.lower()}") from None
        if not 0 <= metres <= MAX_AMENITY_DISTANCE_M:
            raise ValueError(f"{label} can be searched up to "
                             f"{_metres_text(MAX_AMENITY_DISTANCE_M)} from the route")
        if metres:
            out[kind] = metres
    return out


def _metres_text(m: float) -> str:
    return f"{m / 1000:g} km" if m >= 1000 else f"{m:g} m"


def _route_name(filename: str, gpx: GpxData) -> str:
    stem = os.path.splitext(os.path.basename(filename or ""))[0]
    return (gpx.name or stem or "Route").strip()


def _download_name(job: Job, fmt: str) -> str:
    base = re.sub(r"[^\w\-]+", "_", job.routes[0].name, flags=re.UNICODE).strip("_")[:60]
    if job.multi:
        base += f"_and_{len(job.routes) - 1}_more"
    return f"campsites_{base or 'route'}_{job.distance_label.replace(' ', '')}.{fmt}"


def create_app(fetcher_factory: Callable[[Callable[[str], None]], Fetcher] | None = None,
               limits: Limits | None = None, max_running: int = 1) -> Flask:
    """``limits`` defaults to ``Limits.from_env()``."""
    limits = limits or Limits.from_env()
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = limits.max_request_bytes
    runner = JobRunner(fetcher_factory or _default_fetcher_factory, max_running)
    app.extensions["camproute_runner"] = runner
    app.extensions["camproute_limits"] = limits

    def owner() -> str:
        """Who's asking: a random id kept in a cookie. A browser without one
        gets a new id now, set on this response."""
        cookie = request.cookies.get(USER_COOKIE, "")
        if re.fullmatch(r"[0-9a-f]{32}", cookie):
            return cookie
        if "camproute_user" not in g:
            g.camproute_user = uuid.uuid4().hex
        return g.camproute_user

    @app.after_request
    def _set_user_cookie(response: Response) -> Response:
        if not re.fullmatch(r"[0-9a-f]{32}", request.cookies.get(USER_COOKIE, "")):
            response.set_cookie(USER_COOKIE, owner(), max_age=365 * 86400,
                                httponly=True, samesite="Lax")
        return response

    @app.template_filter("web_url")
    def web_url(value: str | None) -> str | None:
        """A website tag as a safe http(s) link, or None. OSM often has
        'www.example.com' without a scheme; anything else odd is dropped."""
        if not value:
            return None
        value = value.split(";")[0].strip()
        if re.match(r"(?i)https?://", value):
            return value
        if re.match(r"(?i)www\.[^\s/]+\.[a-z]", value):
            return "https://" + value
        return None

    @app.context_processor
    def _globals() -> dict:
        return {
            "attribution": export.ATTRIBUTION,
            "copyright_url": export.COPYRIGHT_URL,
            "odbl_url": export.ODBL_URL,
        }

    def form_page(error: str | None = None, status: int = 200, form=None):
        return render_template(
            "index.html", error=error, limits=limits,
            amenity_fields=AMENITY_FIELDS, amenity_distances=AMENITY_DISTANCES,
            metres_text=_metres_text,
            form=request.form if form is None else form,
        ), status

    @app.get("/")
    def index():
        return form_page()

    @app.post("/search")
    def search():
        uploads = [f for f in request.files.getlist("gpx") if f and f.filename]
        if not uploads:
            return form_page("Choose at least one GPX file.", 400)
        if limits.max_files and len(uploads) > limits.max_files:
            return form_page(f"You chose {len(uploads)} files; upload at most "
                             f"{limits.max_files} at a time.", 400)
        try:
            distance_m = parse_distance_form(request.form.get("distance", ""),
                                             request.form.get("unit", "km"), limits)
            amenities = parse_amenity_form(request.form)
        except ValueError as exc:
            return form_page(str(exc), 400)

        contents = [(up.filename, up.read()) for up in uploads]
        too_big = [f"{name} is {len(data) / 1024 / 1024:.1f} MB"
                   for name, data in contents
                   if limits.max_file_bytes and len(data) > limits.max_file_bytes]
        if too_big:
            return form_page(f"{'; '.join(too_big)}. Each file can be at most "
                             f"{limits.file_text()}.", 400)

        routes: list[RouteFile] = []
        problems: list[str] = []
        for filename, data in contents:
            try:
                gpx = parse_gpx(data)
            except GpxError as exc:
                problems.append(f"{filename}: not a GPX file we can read ({exc})")
                continue
            if gpx.point_count == 0:
                problems.append(f"{filename}: has no track or route to search along")
                continue
            routes.append(RouteFile(_route_name(filename, gpx), gpx))
        if problems:
            return form_page(" ".join(problems), 400)

        total_km = sum(r.length_km for r in routes)
        if limits.max_route_km and total_km > limits.max_route_km:
            what = "That route is" if len(routes) == 1 else "Those routes add up to"
            return form_page(
                f"{what} {total_km:,.0f} km; the limit is {limits.route_text()} "
                "in total. Search part of the trip at a time.", 400)

        unit = request.form.get("unit", "km")
        number = distance_m / UNITS[unit]
        kinds = DEFAULT_KINDS + (("caravan_site",) if request.form.get("caravan") else ())
        job = Job(
            id=uuid.uuid4().hex,
            routes=routes,
            distance_m=distance_m,
            distance_label=f"{number:g} {'miles' if unit == 'mi' and number != 1 else unit}",
            kinds=kinds,
            amenities=amenities,
            owner=owner(),
        )
        try:
            runner.submit(job, limits.max_queued)
        except TooManyJobs as exc:
            return form_page(str(exc), 429)
        return redirect(url_for("job_page", job_id=job.id), code=303)

    def get_job(job_id: str) -> Job:
        job = runner.get(job_id)
        if job is None:
            abort(404)
        return job

    @app.get("/jobs/<job_id>")
    def job_page(job_id: str):
        job = get_job(job_id)
        rows = list(zip(job.sites, job.site_routes)) if job.state == "done" else []
        return render_template(
            "job.html", job=job, rows=rows, formats=FORMAT_INFO,
            route_formats=ROUTE_FORMATS, poi_name=export.poi_name,
            kind_tags=KIND_TAGS,
        )

    @app.get("/jobs/<job_id>/status")
    def job_status(job_id: str):
        return jsonify(get_job(job_id).status())

    @app.get("/jobs/<job_id>/download.<fmt>")
    def download(job_id: str, fmt: str):
        job = get_job(job_id)
        if job.state != "done" or fmt not in export.FORMATS:
            abort(404)
        with_route = fmt in ROUTE_FORMATS and request.args.get("route") == "1"
        route: list[list[Point]] | None = (
            [line for r in job.routes for line in r.gpx.lines()] if with_route else None)
        data = export.render(
            job.sites, fmt,
            title=f"{'Campsites and facilities' if job.amenities else 'Campsites'}: {job.title}",
            route=route,
            routes=job.site_routes if job.multi else None,
        )
        mime = {
            "csv": "text/csv",  # Flask adds charset=utf-8
            "json": "application/json",
            "geojson": "application/geo+json",
            "gpx": "application/gpx+xml",
            "kml": "application/vnd.google-earth.kml+xml",
            "kmz": "application/vnd.google-earth.kmz",
        }[fmt]
        return Response(data, mimetype=mime, headers={
            "Content-Disposition": f'attachment; filename="{_download_name(job, fmt)}"',
        })

    @app.errorhandler(413)
    def too_big(_exc):
        return form_page(f"Those files are too big. Each file can be at most "
                         f"{limits.file_text()}, and you can upload "
                         f"{limits.max_files} at a time.", 413,
                         form={})  # the oversized form can't be read back

    return app


def main(argv: Iterable[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="camproute web",
                                     description="Run the Camproute web interface")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--no-browser", action="store_true",
                        help="don't open a browser window")
    args = parser.parse_args(list(argv) if argv is not None else None)
    run(port=args.port, open_browser=not args.no_browser)
    return 0


def run(port: int = 8000, open_browser: bool = True) -> None:
    import webbrowser

    url = f"http://127.0.0.1:{port}/"
    print(f"Camproute is running at {url}  (press Ctrl+C to stop)")
    if open_browser:
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    # Only this computer can connect (127.0.0.1). threaded so the progress
    # page keeps answering while a search runs.
    create_app().run(host="127.0.0.1", port=port, threaded=True, debug=False)
