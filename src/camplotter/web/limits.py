"""Limits on what the web interface accepts, so one upload can't tie up the
public OpenStreetMap servers (or this computer) for hours.

Every limit is checked before a search starts, and anything over a limit gets
a plain message on the form instead. The command line has no limits.

The defaults can be changed with environment variables (set them before
``camplotter web``), or by passing a ``Limits`` to ``create_app``. Setting a
limit to 0 turns it off.

====================================  =======  ==================================
Environment variable                  Default  Meaning
====================================  =======  ==================================
``CAMPLOTTER_MAX_ROUTE_KM``           3000     total route length, all files
``CAMPLOTTER_MAX_DISTANCE_KM``        20       search distance either side
``CAMPLOTTER_MAX_FILE_MB``            10       size of each GPX file
``CAMPLOTTER_MAX_FILES``              5        files per upload
``CAMPLOTTER_MAX_QUEUED``             5        searches one person can have
                                               waiting or running at once
====================================  =======  ==================================
"""

from __future__ import annotations

import os
from dataclasses import dataclass, fields

MILE_M = 1609.344

ENV_VARS = {
    "max_route_km": "CAMPLOTTER_MAX_ROUTE_KM",
    "max_distance_km": "CAMPLOTTER_MAX_DISTANCE_KM",
    "max_file_mb": "CAMPLOTTER_MAX_FILE_MB",
    "max_files": "CAMPLOTTER_MAX_FILES",
    "max_queued": "CAMPLOTTER_MAX_QUEUED",
}


@dataclass(frozen=True)
class Limits:
    max_route_km: float = 3000      # total length of all the uploaded routes
    max_distance_km: float = 20     # search distance from the route
    max_file_mb: float = 10         # each file
    max_files: int = 5              # files per upload
    max_queued: int = 5             # one person's searches waiting or running

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> "Limits":
        """Defaults, overridden by any CAMPLOTTER_MAX_* environment variables.
        Raises ValueError naming the variable if one isn't a number >= 0."""
        environ = os.environ if environ is None else environ
        values = {}
        for f in fields(cls):
            raw = environ.get(ENV_VARS[f.name], "").strip()
            if not raw:
                continue
            try:
                value = float(raw)
            except ValueError:
                value = -1.0
            if not value >= 0 or value == float("inf"):
                raise ValueError(f"{ENV_VARS[f.name]} must be a number, 0 or more "
                                 f"(0 means no limit); got {raw!r}")
            values[f.name] = int(value) if f.type == "int" else value
        return cls(**values)

    # Limits in the units the code works in; None means no limit.

    @property
    def max_distance_m(self) -> float | None:
        return self.max_distance_km * 1000 if self.max_distance_km else None

    @property
    def max_file_bytes(self) -> int | None:
        return int(self.max_file_mb * 1024 * 1024) if self.max_file_mb else None

    @property
    def max_request_bytes(self) -> int | None:
        """For Flask's MAX_CONTENT_LENGTH: every file at the limit, plus room
        for the form fields. The per-file check gives the clearer message."""
        if not (self.max_file_bytes and self.max_files):
            return None
        return self.max_file_bytes * self.max_files + 1024 * 1024

    # Wording for messages and the form's hints.

    def distance_text(self) -> str:
        km = self.max_distance_km
        return f"{km:g} km ({km * 1000 / MILE_M:.0f} miles)"

    def route_text(self) -> str:
        km = self.max_route_km
        return f"{km:,.0f} km ({km * 1000 / MILE_M:,.0f} miles)"

    def file_text(self) -> str:
        return f"{self.max_file_mb:g} MB"
