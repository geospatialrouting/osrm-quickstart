"""Health-check retry/timeout behaviour and route response parsing."""

from __future__ import annotations

import pytest

from osrm_quickstart.config import Engine
from osrm_quickstart.errors import VerificationError
from osrm_quickstart.http import FakeTransport, Response
from osrm_quickstart.verify import (
    Coordinate,
    parse_coordinate,
    parse_route,
    route_url,
    sample_pair,
    verify_endpoint,
    wait_for_health,
)

from .conftest import osrm_route_response, valhalla_route_response

BASE = "http://localhost:5000"
A = Coordinate(lon=13.388, lat=52.517)
B = Coordinate(lon=13.397, lat=52.529)


# -- coordinates -------------------------------------------------------------


def test_parse_coordinate_lon_lat_order():
    coord = parse_coordinate("13.388,52.517")
    assert (coord.lon, coord.lat) == (13.388, 52.517)


def test_parse_coordinate_tolerates_spaces():
    assert parse_coordinate(" 13.388 , 52.517 ").lat == 52.517


@pytest.mark.parametrize("bad", ["13.388", "a,b", "1,2,3", ""])
def test_parse_coordinate_rejects_garbage(bad):
    with pytest.raises(VerificationError):
        parse_coordinate(bad)


def test_out_of_range_longitude_rejected():
    with pytest.raises(VerificationError, match="Longitude"):
        Coordinate(lon=200.0, lat=0.0)


def test_out_of_range_latitude_rejected():
    with pytest.raises(VerificationError, match="Latitude"):
        Coordinate(lon=0.0, lat=91.0)


def test_sample_pair_straddles_the_centre():
    start, end = sample_pair((13.4, 52.5), offset=0.02)
    assert start.lon < 13.4 < end.lon
    assert start.lat == end.lat == 52.5


def test_sample_pair_clamps_at_the_antimeridian():
    _, end = sample_pair((179.995, 0.0), offset=0.02)
    assert end.lon <= 180.0


# -- URL construction --------------------------------------------------------


def test_osrm_route_url_shape():
    url = route_url(BASE, Engine.OSRM, A, B, profile="car")
    assert url.startswith(f"{BASE}/route/v1/car/")
    assert "13.388000,52.517000;13.397000,52.529000" in url
    assert url.endswith("?overview=false")


def test_osrm_url_falls_back_to_driving_for_unknown_profile():
    assert "/route/v1/driving/" in route_url(BASE, Engine.OSRM, A, B, profile="truck")


def test_valhalla_route_url_encodes_json_query():
    url = route_url("http://localhost:8002", Engine.VALHALLA, A, B, profile="auto")
    assert url.startswith("http://localhost:8002/route?json=")
    assert "costing" in url
    assert " " not in url


def test_trailing_slash_in_base_url_is_normalised():
    assert route_url(BASE + "/", Engine.OSRM, A, B, profile="car").startswith(BASE + "/route")


# -- response parsing --------------------------------------------------------


def test_parse_osrm_success():
    result = parse_route(
        Engine.OSRM, {"code": "Ok", "routes": [{"distance": 2500, "duration": 300}]}
    )
    assert result.distance_km == 2.5
    assert result.duration_min == 5.0
    assert "2.50 km" in result.summary()


def test_parse_osrm_no_route_error_is_explained():
    with pytest.raises(VerificationError, match="NoRoute"):
        parse_route(Engine.OSRM, {"code": "NoRoute", "message": "no path"})


def test_parse_osrm_no_segment_hint_mentions_extract_bounds():
    with pytest.raises(VerificationError) as exc:
        parse_route(Engine.OSRM, {"code": "NoSegment", "message": "off graph"})
    assert "outside the extract" in str(exc.value)


def test_parse_osrm_empty_routes():
    with pytest.raises(VerificationError, match="empty routes"):
        parse_route(Engine.OSRM, {"code": "Ok", "routes": []})


def test_parse_osrm_missing_fields():
    with pytest.raises(VerificationError, match="missing distance/duration"):
        parse_route(Engine.OSRM, {"code": "Ok", "routes": [{"distance": 1}]})


def test_parse_non_object_payload():
    with pytest.raises(VerificationError, match="expected an object"):
        parse_route(Engine.OSRM, ["not", "an", "object"])


def test_parse_valhalla_success_converts_km_to_metres():
    result = parse_route(Engine.VALHALLA, {"trip": {"summary": {"length": 2.5, "time": 300}}})
    assert result.distance_m == 2500.0
    assert result.duration_s == 300.0


def test_parse_valhalla_error_document():
    with pytest.raises(VerificationError, match="Valhalla returned an error"):
        parse_route(Engine.VALHALLA, {"error": "No path could be found"})


def test_parse_valhalla_missing_summary():
    with pytest.raises(VerificationError, match="no trip summary"):
        parse_route(Engine.VALHALLA, {"trip": {}})


# -- health polling ----------------------------------------------------------


def health(transport, clock, **kwargs):
    return wait_for_health(
        transport,
        base_url=BASE,
        engine=Engine.OSRM,
        start=A,
        end=B,
        sleeper=clock.sleep,
        clock=clock,
        **kwargs,
    )


def test_healthy_on_first_attempt(clock):
    transport = FakeTransport({"/route/v1/": osrm_route_response()})
    report = health(transport, clock)
    assert report.healthy is True
    assert report.attempts == 1
    assert clock.sleeps == []


def test_retries_until_the_server_comes_up(clock):
    transport = FakeTransport({"/route/v1/": [Response(502), Response(502), osrm_route_response()]})
    report = health(transport, clock, timeout=60.0, interval=2.0)
    assert report.healthy is True
    assert report.attempts == 3
    assert clock.sleeps == [2.0, 2.0]


def test_gives_up_at_the_timeout(clock):
    transport = FakeTransport({"/route/v1/": lambda _r: Response(502)})
    report = health(transport, clock, timeout=10.0, interval=2.0)
    assert report.healthy is False
    assert report.last_error == "HTTP 502"
    assert report.elapsed_s <= 10.0


def test_always_attempts_at_least_once(clock):
    transport = FakeTransport({"/route/v1/": lambda _r: Response(503)})
    report = health(transport, clock, timeout=0.5, interval=1.0)
    assert report.attempts == 1
    assert report.healthy is False


def test_transport_exceptions_are_retried(clock):
    calls = {"n": 0}

    def flaky(_request):
        calls["n"] += 1
        if calls["n"] < 3:
            raise ConnectionRefusedError("connection refused")
        return osrm_route_response()

    transport = FakeTransport({"/route/v1/": flaky})
    report = health(transport, clock, timeout=60.0, interval=1.0)
    assert report.healthy is True
    assert report.attempts == 3


def test_last_error_records_the_transport_failure(clock):
    def always_fail(_request):
        raise ConnectionRefusedError("nope")

    transport = FakeTransport({"/route/v1/": always_fail})
    report = health(transport, clock, timeout=3.0, interval=1.0)
    assert "ConnectionRefusedError" in (report.last_error or "")


def test_non_positive_timeout_rejected(clock):
    with pytest.raises(VerificationError, match="timeout must be positive"):
        health(FakeTransport({"/route/v1/": osrm_route_response()}), clock, timeout=0.0)


def test_non_positive_interval_rejected(clock):
    with pytest.raises(VerificationError, match="interval must be positive"):
        health(FakeTransport({"/route/v1/": osrm_route_response()}), clock, interval=0.0)


def test_verify_endpoint_returns_route(clock):
    transport = FakeTransport({"/route/v1/": osrm_route_response(2500.0, 300.0)})
    route = verify_endpoint(
        transport,
        base_url=BASE,
        engine=Engine.OSRM,
        start=A,
        end=B,
        sleeper=clock.sleep,
        clock=clock,
    )
    assert route.distance_km == 2.5


def test_verify_endpoint_raises_with_docker_logs_hint(clock):
    transport = FakeTransport({"/route/v1/": lambda _r: Response(502)})
    with pytest.raises(VerificationError) as exc:
        verify_endpoint(
            transport,
            base_url=BASE,
            engine=Engine.OSRM,
            start=A,
            end=B,
            timeout=4.0,
            interval=2.0,
            sleeper=clock.sleep,
            clock=clock,
        )
    assert "docker logs" in str(exc.value)


def test_verify_endpoint_valhalla(clock):
    transport = FakeTransport({"/route?json=": valhalla_route_response(2.5, 300.0)})
    route = verify_endpoint(
        transport,
        base_url="http://localhost:8002",
        engine=Engine.VALHALLA,
        start=A,
        end=B,
        profile="auto",
        sleeper=clock.sleep,
        clock=clock,
    )
    assert route.distance_km == pytest.approx(2.5)
    assert route.engine is Engine.VALHALLA
