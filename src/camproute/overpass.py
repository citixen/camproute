"""Small client for the OpenStreetMap Overpass API.

Standard library only. Responses are cached on disk so re-running a search on
the same route (or tweaking output options) doesn't hit the public servers
again, which the Overpass operators ask clients to avoid.
"""

from __future__ import annotations

import hashlib
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path as FsPath
from typing import Callable, Sequence


DEFAULT_ENDPOINTS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
)
USER_AGENT = "camproute/0.1 (campsite finder for GPX routes)"
RETRY_STATUS = {429, 502, 503, 504}

def _ssl_context() -> ssl.SSLContext:
    """Verify HTTPS with the operating system's certificate store.

    Python's bundled defaults can't fetch missing root certificates the way
    Windows does, which shows up as "certificate has expired" errors against
    sites that curl or a browser open fine. truststore makes Python use the
    OS verifier instead.
    """
    try:
        import truststore
    except ImportError:
        return ssl.create_default_context()
    return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


# A fetcher takes an Overpass QL query and returns the decoded JSON response.
Fetcher = Callable[[str], dict]


class OverpassError(RuntimeError):
    """The Overpass API could not answer a query."""


BBox = tuple[float, float, float, float]  # (south, west, north, east)


def bbox_query(
    bboxes: Sequence[BBox],
    tag_filters: Sequence[str],
    timeout_s: int = 180,
) -> str:
    """Overpass QL for OSM objects matching any of ``tag_filters`` inside any
    of ``bboxes``.

    ``tag_filters`` are Overpass tag selectors such as ``["tourism"="camp_site"]``.
    Ways and relations (campsite outlines) come back with a centre point.

    Bounding boxes are used rather than Overpass's ``around`` filter because
    ``around`` a long polyline is very slow on the public servers (a 150 km
    piece of route timed out after 3 minutes), whereas a tag lookup in a box is
    quick. Results are filtered to the exact distance locally.
    """
    if not bboxes:
        raise ValueError("no bounding boxes")
    if not tag_filters:
        raise ValueError("no tag filters")
    return multi_bbox_query([(bboxes, tag_filters)], timeout_s)


def multi_bbox_query(
    parts: Sequence[tuple[Sequence[BBox], Sequence[str]]],
    timeout_s: int = 180,
) -> str:
    """Like ``bbox_query``, but each (boxes, tag filters) pair has its own
    boxes, so one query can look for campsites in a wide corridor and for
    toilets in a narrow one. Pairs with no boxes or no filters are skipped."""
    selects = "".join(
        f"nwr{f}({s:.5f},{w:.5f},{n:.5f},{e:.5f});"
        for bboxes, tag_filters in parts
        for (s, w, n, e) in bboxes
        for f in tag_filters
    )
    if not selects:
        raise ValueError("nothing to search for")
    return f"[out:json][timeout:{timeout_s}];({selects});out center tags;"


def default_cache_dir() -> FsPath:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or FsPath.home() / "AppData" / "Local"
    else:
        base = os.environ.get("XDG_CACHE_HOME") or FsPath.home() / ".cache"
    return FsPath(base) / "camproute" / "overpass"


class OverpassClient:
    """Callable fetcher with retries, endpoint fallback and a disk cache."""

    def __init__(
        self,
        endpoints: Sequence[str] = DEFAULT_ENDPOINTS,
        cache_dir: FsPath | None = None,
        cache_ttl_s: float = 7 * 24 * 3600,
        retries: int = 3,
        pause_s: float = 1.0,
        log: Callable[[str], None] | None = None,
    ):
        if not endpoints:
            raise ValueError("need at least one endpoint")
        self.endpoints = list(endpoints)
        self.cache_dir = cache_dir
        self.cache_ttl_s = cache_ttl_s
        self.retries = retries
        self.pause_s = pause_s
        self.log = log or (lambda msg: None)
        self._last_request = 0.0
        self._ssl = _ssl_context()

    def __call__(self, query: str) -> dict:
        cached = self._cache_get(query)
        if cached is not None:
            return cached
        result = self._fetch(query)
        self._cache_put(query, result)
        return result

    # -- network -----------------------------------------------------------

    def _fetch(self, query: str) -> dict:
        body = urllib.parse.urlencode({"data": query}).encode()
        errors: list[str] = []
        for endpoint in self.endpoints:
            for attempt in range(self.retries):
                # Be polite: one request at a time with a short gap.
                wait = self.pause_s - (time.monotonic() - self._last_request)
                if wait > 0:
                    time.sleep(wait)
                self._last_request = time.monotonic()
                try:
                    req = urllib.request.Request(
                        endpoint,
                        data=body,
                        headers={
                            "User-Agent": USER_AGENT,
                            "Content-Type": "application/x-www-form-urlencoded",
                        },
                    )
                    with urllib.request.urlopen(req, timeout=300, context=self._ssl) as resp:
                        data = json.load(resp)
                except urllib.error.HTTPError as exc:
                    errors.append(f"{endpoint}: HTTP {exc.code}")
                    if exc.code not in RETRY_STATUS:
                        break  # e.g. 400 bad query: retrying won't help here
                except (urllib.error.URLError, TimeoutError, OSError) as exc:
                    errors.append(f"{endpoint}: {getattr(exc, 'reason', exc)}")
                except json.JSONDecodeError:
                    errors.append(f"{endpoint}: response was not JSON")
                else:
                    remark = data.get("remark", "")
                    if "error" not in remark.lower():
                        return data
                    # Overpass reports timeouts / memory limits as a 200 with a remark.
                    errors.append(f"{endpoint}: {remark.strip()}")
                backoff = 5 * 3**attempt
                if attempt + 1 < self.retries:
                    self.log(f"  Overpass busy ({errors[-1]}), retrying in {backoff}s")
                    time.sleep(backoff)
            self.log(f"  giving up on {endpoint}")
        raise OverpassError("Overpass query failed: " + "; ".join(errors[-4:]))

    # -- cache ------------------------------------------------------------

    def _cache_path(self, query: str) -> FsPath | None:
        if self.cache_dir is None:
            return None
        key = hashlib.sha256(query.encode()).hexdigest()[:32]
        return self.cache_dir / f"{key}.json"

    def _cache_get(self, query: str) -> dict | None:
        path = self._cache_path(query)
        if path is None or not path.exists():
            return None
        if time.time() - path.stat().st_mtime > self.cache_ttl_s:
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def _cache_put(self, query: str, data: dict) -> None:
        path = self._cache_path(query)
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            tmp.replace(path)
        except OSError:
            pass  # caching is best effort
