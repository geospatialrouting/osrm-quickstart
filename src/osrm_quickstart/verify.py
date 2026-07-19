"""Endpoint health checking and sample route verification.

"The container started" is not the same as "the graph loaded and routes". OSRM
binds its port before it has finished memory-mapping a large graph, so a naive
check passes and the first real request fails. This module polls until an actual
route request succeeds, then reports distance and duration -- which also catches
the case where the graph built from the wrong profile and every route is empty.

All I/O goes through the :class:`Transport` seam and time through injected
``sleeper``/``clock`` callables, so retry and timeout behaviour is unit-tested
without waiting a single real second.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from .config import Engine
from .errors import VerificationError
from .http import Transport


@dataclass(frozen=True, slots=True)
class Coordinate:
    """A WGS84 longitude/latitude pair.

    Longitude first, matching GeoJSON and both routing engines' query formats --
    the ordering that causes more support tickets than any other in geospatial
    work, hence the explicit type.
    """

    lon: float
    lat: float

    def __post_init__(self) -> None:
        if not -180.0 <= self.lon <= 180.0:
            raise VerificationError(f"Longitude {self.lon} is outside -180..180.")
        if not -90.0 <= self.lat <= 90.0:
            raise VerificationError(f"Latitude {self.lat} is outside -90..90.")

    def __str__(self) -> str:
        return f"{self.lon:.6f},{self.lat:.6f}"


@dataclass(frozen=True, slots=True)
class RouteResult:
    """A successful sample route."""

    distance_m: float
    duration_s: float
    engine: Engine
    raw: dict[str, Any]

    @property
    def distance_km(self) -> float:
        """Distance in kilometres."""
        return self.distance_m / 1000.0

    @property
    def duration_min(self) -> float:
        """Duration in minutes."""
        return self.duration_s / 60.0

    def summary(self) -> str:
        """One-line human summary used by the CLI."""
        return f"{self.distance_km:.2f} km in {self.duration_min:.1f} min ({self.engine.value})"


def parse_coordinate(text: str) -> Coordinate:
    """Parse ``lon,lat`` into a :class:`Coordinate`."""
    parts = [p.strip() for p in text.split(",")]
    if len(parts) != 2:
        raise VerificationError(
            f"Could not parse coordinate {text!r}.", hint="Use 'lon,lat', e.g. '13.388,52.517'."
        )
    try:
        return Coordinate(lon=float(parts[0]), lat=float(parts[1]))
    except ValueError as exc:
        raise VerificationError(f"Coordinate {text!r} is not numeric.") from exc


def sample_pair(center: tuple[float, float], offset: float = 0.02) -> tuple[Coordinate, Coordinate]:
    """Derive two nearby probe points from a region centre.

    A small east-west offset keeps both endpoints inside the extract while being
    far enough apart that a real road route exists between them.
    """
    lon, lat = center
    return (
        Coordinate(lon=lon - offset, lat=lat),
        Coordinate(lon=min(180.0, max(-180.0, lon + offset)), lat=lat),
    )


def route_url(
    base_url: str, engine: Engine, start: Coordinate, end: Coordinate, *, profile: str
) -> str:
    """Build a route request URL for the given engine.

    OSRM takes coordinates in the path; Valhalla takes a JSON document in the
    query string. Keeping both here means the rest of the package is engine
    agnostic.
    """
    base = base_url.rstrip("/")
    if engine is Engine.OSRM:
        osrm_profile = profile if profile in {"car", "bicycle", "foot"} else "driving"
        return f"{base}/route/v1/{osrm_profile}/{start};{end}?overview=false"
    payload = json.dumps(
        {
            "locations": [
                {"lat": start.lat, "lon": start.lon},
                {"lat": end.lat, "lon": end.lon},
            ],
            "costing": profile,
            "directions_options": {"units": "kilometers"},
        },
        separators=(",", ":"),
    )
    return f"{base}/route?json={quote(payload)}"


def parse_route(engine: Engine, payload: Any) -> RouteResult:
    """Extract distance and duration from an engine's route response.

    Raises :class:`VerificationError` with the engine's own message when the
    response is an error document, because "NoRoute" tells the operator far more
    than "verification failed".
    """
    if not isinstance(payload, dict):
        raise VerificationError(f"Route response was {type(payload).__name__}, expected an object.")

    if engine is Engine.OSRM:
        code = payload.get("code")
        if code != "Ok":
            message = payload.get("message") or "no message"
            raise VerificationError(
                f"OSRM returned code {code!r}: {message}",
                hint=(
                    "'NoSegment' usually means the coordinates fall outside the extract; "
                    "'NoRoute' means the graph has no path between them."
                ),
            )
        routes = payload.get("routes") or []
        if not routes:
            raise VerificationError("OSRM returned an empty routes array.")
        route = routes[0]
        try:
            return RouteResult(
                distance_m=float(route["distance"]),
                duration_s=float(route["duration"]),
                engine=engine,
                raw=payload,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise VerificationError(f"OSRM route was missing distance/duration: {exc}") from exc

    error = payload.get("error")
    if error:
        raise VerificationError(f"Valhalla returned an error: {error}")
    summary = ((payload.get("trip") or {}).get("summary")) or {}
    if "length" not in summary or "time" not in summary:
        raise VerificationError(
            "Valhalla response contained no trip summary.",
            hint="The tile set may not cover the requested coordinates.",
        )
    try:
        # Valhalla reports length in the requested units; we always ask for km.
        return RouteResult(
            distance_m=float(summary["length"]) * 1000.0,
            duration_s=float(summary["time"]),
            engine=engine,
            raw=payload,
        )
    except (TypeError, ValueError) as exc:
        raise VerificationError(f"Valhalla trip summary was malformed: {exc}") from exc


@dataclass(slots=True)
class HealthReport:
    """Outcome of waiting for an endpoint to become healthy."""

    healthy: bool
    attempts: int
    elapsed_s: float
    last_error: str | None = None
    route: RouteResult | None = None


def wait_for_health(
    transport: Transport,
    *,
    base_url: str,
    engine: Engine,
    start: Coordinate,
    end: Coordinate,
    profile: str = "car",
    timeout: float = 120.0,
    interval: float = 2.0,
    request_timeout: float = 10.0,
    sleeper: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> HealthReport:
    """Poll the endpoint until a real route request succeeds or time runs out.

    Always makes at least one attempt, even with an aggressive timeout, so a
    misconfigured timeout produces a real error message rather than a vacuous
    "gave up after 0 attempts".
    """
    if timeout <= 0:
        raise VerificationError("Health-check timeout must be positive.")
    if interval <= 0:
        raise VerificationError("Health-check interval must be positive.")

    url = route_url(base_url, engine, start, end, profile=profile)
    started = clock()
    attempts = 0
    last_error: str | None = None

    while True:
        attempts += 1
        try:
            response = transport.request("GET", url, timeout=request_timeout)
            if response.ok:
                route = parse_route(engine, response.json())
                return HealthReport(
                    healthy=True,
                    attempts=attempts,
                    elapsed_s=clock() - started,
                    route=route,
                )
            last_error = f"HTTP {response.status_code}"
        except VerificationError as exc:
            # A parse-level failure with a 2xx body means the server is up but
            # not serving usable routes: report it verbatim, do not keep polling
            # forever on a condition that will not change.
            last_error = str(exc)
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"

        elapsed = clock() - started
        if elapsed + interval > timeout:
            return HealthReport(
                healthy=False, attempts=attempts, elapsed_s=elapsed, last_error=last_error
            )
        sleeper(interval)


def verify_endpoint(
    transport: Transport,
    *,
    base_url: str,
    engine: Engine,
    start: Coordinate,
    end: Coordinate,
    profile: str = "car",
    timeout: float = 120.0,
    interval: float = 2.0,
    request_timeout: float = 10.0,
    sleeper: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> RouteResult:
    """Wait for health and return the sample route, or raise with context."""
    report = wait_for_health(
        transport,
        base_url=base_url,
        engine=engine,
        start=start,
        end=end,
        profile=profile,
        timeout=timeout,
        interval=interval,
        request_timeout=request_timeout,
        sleeper=sleeper,
        clock=clock,
    )
    if not report.healthy or report.route is None:
        raise VerificationError(
            (
                f"{engine.value} endpoint at {base_url} did not become healthy after "
                f"{report.attempts} attempt(s) in {report.elapsed_s:.0f}s. "
                f"Last error: {report.last_error}"
            ),
            hint=(
                "Check container logs with 'docker logs <name>'. A graph built with a "
                "different algorithm than osrm-routed was started with is a common cause."
            ),
        )
    return report.route
