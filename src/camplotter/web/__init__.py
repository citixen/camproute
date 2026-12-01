"""A small local web interface: upload GPX files, watch the search, download.

Run it with ``camplotter web`` (or ``python -m camplotter.web``); it opens
http://127.0.0.1:8000 in the browser. It only listens on this computer.

Flask was chosen because it's one small, well-known package that handles file
uploads and templates, and its built-in server is fine for one person on their
own PC. The search itself runs in a background thread; the job page polls a
JSON status URL once a second to drive the progress bar, so there's no
websocket or task queue to set up.

Several GPX files can be uploaded at once (for example the stages of one
trip). Each is searched separately; the results are combined in upload order,
and a campsite near two files is listed once, under the first.
"""

from __future__ import annotations

import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable, Iterable

from flask import Flask, abort, jsonify, redirect, render_template, request, url_for, Response

from camplotter import export
from camplotter.campsites import DEFAULT_KINDS, Campsite, find_campsites, plan_search
from camplotter.gpx import GpxData, GpxError, Point, parse_gpx
from camplotter.overpass import Fetcher, OverpassClient, OverpassError, default_cache_dir

MAX_UPLOAD_MB = 50
MAX_FILES = 20
MAX_DISTANCE_M = 50_000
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
    def multi(self) -> bool:
        return len(self.routes) > 1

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
    """Holds jobs in memory and runs them one at a time in background threads,
    so two browser tabs don't hit the public Overpass server at once."""

    def __init__(self, fetcher_factory: Callable[[Callable[[str], None]], Fetcher]):
        self.fetcher_factory = fetcher_factory
        self.jobs: dict[str, Job] = {}
        self._lock = threading.Lock()       # guards self.jobs
        self._run_lock = threading.Lock()   # one search at a time

    def submit(self, job: Job) -> None:
        with self._lock:
            self._prune()
            self.jobs[job.id] = job
        threading.Thread(target=self._run, args=(job,), daemon=True,
                         name=f"camplotter-job-{job.id[:8]}").start()

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self.jobs.get(job_id)

    def _prune(self) -> None:
        cutoff = time.time() - KEEP_JOBS_S
        for jid in [j.id for j in self.jobs.values()
                    if j.finished and j.finished < cutoff]:
            del self.jobs[jid]

    def _run(self, job: Job) -> None:
        if self._run_lock.locked():
            job.message = "Waiting for another search to finish"
        with self._run_lock:
            job.state = "running"
            job.started = time.time()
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
                job.message = f"Found {len(job.sites)} campsite{'s' if len(job.sites) != 1 else ''}"
            finally:
                job.note = ""
                job.finished = time.time()

    def _search(self, job: Job) -> None:
        job.message = "Planning the search"
        per_route = [len(plan_search(r.gpx.lines(), job.distance_m, job.kinds).queries)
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
                                   progress=progress)
            before += per_route[i - 1]
            job.done_queries = before
            for s in sites:
                key = (s.osm_type, s.osm_id)
                if key in seen:
                    continue
                seen.add(key)
                job.sites.append(s)
                job.site_routes.append(route.name)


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


def parse_distance_form(value: str, unit: str) -> float:
    """Distance in metres from the form's number and unit. Raises ValueError."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError("Enter a distance, for example 5") from None
    if unit not in UNITS:
        raise ValueError("Pick km or miles")
    metres = number * UNITS[unit]
    if not metres > 0:
        raise ValueError("The distance must be more than zero")
    if metres > MAX_DISTANCE_M:
        raise ValueError("The distance can be at most 50 km (31 miles)")
    return metres


def _route_name(filename: str, gpx: GpxData) -> str:
    stem = os.path.splitext(os.path.basename(filename or ""))[0]
    return (gpx.name or stem or "Route").strip()


def _download_name(job: Job, fmt: str) -> str:
    base = re.sub(r"[^\w\-]+", "_", job.routes[0].name, flags=re.UNICODE).strip("_")[:60]
    if job.multi:
        base += f"_and_{len(job.routes) - 1}_more"
    return f"campsites_{base or 'route'}_{job.distance_label.replace(' ', '')}.{fmt}"


def create_app(fetcher_factory: Callable[[Callable[[str], None]], Fetcher] | None = None) -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024
    runner = JobRunner(fetcher_factory or _default_fetcher_factory)
    app.extensions["camplotter_runner"] = runner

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

    def form_page(error: str | None = None, status: int = 200):
        return render_template(
            "index.html", error=error, form=request.form,
            max_mb=MAX_UPLOAD_MB, max_files=MAX_FILES,
        ), status

    @app.get("/")
    def index():
        return form_page()

    @app.post("/search")
    def search():
        uploads = [f for f in request.files.getlist("gpx") if f and f.filename]
        if not uploads:
            return form_page("Choose at least one GPX file.", 400)
        if len(uploads) > MAX_FILES:
            return form_page(f"Upload at most {MAX_FILES} files at a time.", 400)
        try:
            distance_m = parse_distance_form(request.form.get("distance", ""),
                                             request.form.get("unit", "km"))
        except ValueError as exc:
            return form_page(str(exc), 400)

        routes: list[RouteFile] = []
        problems: list[str] = []
        for up in uploads:
            try:
                gpx = parse_gpx(up.read())
            except GpxError as exc:
                problems.append(f"{up.filename}: not a GPX file we can read ({exc})")
                continue
            if gpx.point_count == 0:
                problems.append(f"{up.filename}: has no track or route to search along")
                continue
            routes.append(RouteFile(_route_name(up.filename, gpx), gpx))
        if problems:
            return form_page(" ".join(problems), 400)

        unit = request.form.get("unit", "km")
        number = distance_m / UNITS[unit]
        kinds = DEFAULT_KINDS + (("caravan_site",) if request.form.get("caravan") else ())
        job = Job(
            id=uuid.uuid4().hex,
            routes=routes,
            distance_m=distance_m,
            distance_label=f"{number:g} {'miles' if unit == 'mi' and number != 1 else unit}",
            kinds=kinds,
        )
        runner.submit(job)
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
            title=f"Campsites: {job.title}",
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
        return form_page(f"Those files are too big; the limit is {MAX_UPLOAD_MB} MB in total.", 413)

    return app


def main(argv: Iterable[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="camplotter web",
                                     description="Run the Camplotter web interface")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--no-browser", action="store_true",
                        help="don't open a browser window")
    args = parser.parse_args(list(argv) if argv is not None else None)
    run(port=args.port, open_browser=not args.no_browser)
    return 0


def run(port: int = 8000, open_browser: bool = True) -> None:
    import webbrowser

    url = f"http://127.0.0.1:{port}/"
    print(f"Camplotter is running at {url}  (press Ctrl+C to stop)")
    if open_browser:
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    # Only this computer can connect (127.0.0.1). threaded so the progress
    # page keeps answering while a search runs.
    create_app().run(host="127.0.0.1", port=port, threaded=True, debug=False)
