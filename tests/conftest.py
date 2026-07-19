"""Shared fixtures.

Everything here builds objects that let a test exercise real code paths without
Docker, network or wall-clock time.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from osrm_quickstart.config import Algorithm, Engine, Settings
from osrm_quickstart.http import FakeTransport, Response
from osrm_quickstart.regions import resolve
from osrm_quickstart.runner import RecordingRunner


@pytest.fixture()
def data_dir(tmp_path: Path) -> Path:
    """An empty data directory."""
    target = tmp_path / "osrm-data"
    target.mkdir()
    return target


@pytest.fixture()
def settings(data_dir: Path) -> Settings:
    """Default OSRM/MLD settings pointing at a temp data directory."""
    return Settings(
        region="europe/germany/berlin",
        engine=Engine.OSRM,
        algorithm=Algorithm.MLD,
        profile="car",
        data_dir=data_dir,
        port=5000,
    ).validate()


@pytest.fixture()
def berlin():
    """The resolved Berlin region -- the canonical small test extract."""
    return resolve("europe/germany/berlin")


@pytest.fixture()
def runner() -> RecordingRunner:
    """A recording container runner."""
    return RecordingRunner()


@pytest.fixture()
def clock():
    """A monotonic fake clock plus a sleeper that advances it."""

    class Clock:
        def __init__(self) -> None:
            self.now = 0.0
            self.sleeps: list[float] = []

        def __call__(self) -> float:
            return self.now

        def sleep(self, seconds: float) -> None:
            self.sleeps.append(seconds)
            self.now += seconds

    return Clock()


def make_pbf_transport(payload: bytes, *, url: str, md5_url: str) -> FakeTransport:
    """A transport serving ``payload`` at ``url`` with a matching MD5 sidecar."""
    digest = hashlib.md5(payload).hexdigest()
    transport = FakeTransport()
    transport.add(md5_url, Response(200, body=f"{digest}  extract.osm.pbf\n".encode()))
    transport.add(
        url,
        Response(200, headers={"Content-Length": str(len(payload))}, body=payload),
    )
    return transport


def osrm_route_response(distance: float = 1234.5, duration: float = 98.7) -> Response:
    """A well-formed OSRM ``/route`` success body."""
    body = (
        f'{{"code":"Ok","routes":[{{"distance":{distance},"duration":{duration},'
        f'"legs":[]}}],"waypoints":[]}}'
    ).encode()
    return Response(200, body=body)


def valhalla_route_response(length_km: float = 1.2345, time_s: float = 98.7) -> Response:
    """A well-formed Valhalla ``/route`` success body."""
    body = (
        f'{{"trip":{{"summary":{{"length":{length_km},"time":{time_s}}},"status":0}}}}'
    ).encode()
    return Response(200, body=body)
