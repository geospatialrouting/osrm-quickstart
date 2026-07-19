"""End-to-end orchestration with a fake transport and a recording runner."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path

import pytest

from osrm_quickstart.config import Algorithm, Engine, Settings
from osrm_quickstart.errors import (
    DockerUnavailableError,
    PreflightError,
    RegionError,
    RunnerError,
    VerificationError,
)
from osrm_quickstart.http import FakeTransport, Response
from osrm_quickstart.pipeline import Pipeline, clean
from osrm_quickstart.runner import RecordingRunner
from osrm_quickstart.state import load_state

from .conftest import osrm_route_response

PBF = b"osm-pbf-bytes" * 512
DIGEST = hashlib.md5(PBF).hexdigest()


def transport_for(
    region_path: str = "europe/germany/berlin", slug: str = "berlin"
) -> FakeTransport:
    """A transport that serves the extract, its checksum and a route response."""
    transport = FakeTransport()
    transport.add(
        f"{region_path}-latest.osm.pbf.md5", Response(200, body=f"{DIGEST}  x\n".encode())
    )
    transport.add(
        f"{region_path}-latest.osm.pbf",
        Response(200, headers={"Content-Length": str(len(PBF))}, body=PBF),
    )
    transport.add("/route/v1/", osrm_route_response(2500.0, 300.0))
    transport.add(
        "/route?json=", Response(200, body=b'{"trip":{"summary":{"length":2.5,"time":300}}}')
    )
    return transport


def make(settings: Settings, transport=None, runner=None, clock=None) -> Pipeline:
    kwargs = {}
    if clock is not None:
        kwargs = {"sleeper": clock.sleep, "clock": clock}
    return Pipeline(
        settings,
        transport=transport or transport_for(),
        runner=runner or RecordingRunner(),
        **kwargs,
    )


# -- happy path --------------------------------------------------------------


def test_full_run_executes_every_stage(settings: Settings, clock):
    runner = RecordingRunner()
    report = make(settings, runner=runner, clock=clock).run()
    assert runner.stages == ["extract", "partition", "customize", "serve"]
    assert report.served is True
    assert report.route is not None
    assert report.route.distance_km == 2.5


def test_full_run_downloads_and_verifies(settings: Settings, clock):
    report = make(settings, clock=clock).run()
    assert report.download is not None
    assert report.download.verified is True
    assert (Path(settings.data_dir) / "berlin-latest.osm.pbf").exists()


def test_ch_run_uses_contract_stage(settings: Settings, clock):
    runner = RecordingRunner()
    ch = replace(settings, algorithm=Algorithm.CH)
    make(ch, runner=runner, clock=clock).run(skip_preflight=True)
    assert runner.stages == ["extract", "contract", "serve"]


def test_valhalla_run_uses_its_own_stages(settings: Settings, clock):
    runner = RecordingRunner()
    valhalla = replace(settings, engine=Engine.VALHALLA, profile="auto", port=8002).validate()
    report = make(valhalla, runner=runner, clock=clock).run()
    assert runner.stages == ["config", "tiles", "serve"]
    assert report.route is not None


def test_state_file_records_completed_stages(settings: Settings, clock):
    make(settings, clock=clock).run()
    state = load_state(Path(settings.data_dir))
    assert set(state.stages) == {"extract", "partition", "customize"}


# -- resume / force ----------------------------------------------------------


def test_second_run_skips_completed_build_stages(settings: Settings, clock):
    make(settings, clock=clock).run()
    runner = RecordingRunner()
    report = make(settings, runner=runner, clock=clock).run()
    assert runner.stages == ["serve"]
    assert report.skipped == ["extract", "partition", "customize"]


def test_serve_is_never_skipped_on_resume(settings: Settings, clock):
    make(settings, clock=clock).run()
    runner = RecordingRunner()
    make(settings, runner=runner, clock=clock).run()
    assert "serve" in runner.stages


def test_force_rebuilds_everything(settings: Settings, clock):
    make(settings, clock=clock).run()
    runner = RecordingRunner()
    forced = replace(settings, force=True)
    report = make(forced, runner=runner, clock=clock).run()
    assert runner.stages == ["extract", "partition", "customize", "serve"]
    assert report.skipped == []


def test_switching_algorithm_invalidates_resume(settings: Settings, clock):
    make(settings, clock=clock).run()
    runner = RecordingRunner()
    ch = replace(settings, algorithm=Algorithm.CH)
    make(ch, runner=runner, clock=clock).run(skip_preflight=True)
    assert runner.stages == ["extract", "contract", "serve"]


def test_switching_profile_invalidates_resume(settings: Settings, clock):
    make(settings, clock=clock).run()
    runner = RecordingRunner()
    make(replace(settings, profile="bicycle"), runner=runner, clock=clock).run()
    assert "extract" in runner.stages


# -- stage selection ---------------------------------------------------------


def test_download_only_runs_no_containers(settings: Settings, clock):
    runner = RecordingRunner()
    report = make(settings, runner=runner, clock=clock).run(do_build=False, do_serve=False)
    assert runner.commands == []
    assert report.download is not None


def test_build_only_does_not_serve(settings: Settings, clock):
    make(settings, clock=clock).run(do_build=False, do_serve=False)
    runner = RecordingRunner()
    report = make(settings, runner=runner, clock=clock).run(do_download=False, do_serve=False)
    assert runner.stages == ["extract", "partition", "customize"]
    assert report.served is False


def test_serve_only_starts_one_container(settings: Settings, clock):
    make(settings, clock=clock).run(do_build=False, do_serve=False)
    runner = RecordingRunner()
    report = make(settings, runner=runner, clock=clock).run(do_download=False, do_build=False)
    assert runner.stages == ["serve"]
    assert report.served is True


# -- dry run -----------------------------------------------------------------


def test_dry_run_executes_nothing(settings: Settings):
    runner = RecordingRunner()
    lines: list[str] = []
    dry = replace(settings, dry_run=True)
    report = Pipeline(dry, transport=FakeTransport(), runner=runner, emit=lines.append).run()
    assert runner.commands == []
    assert report.executed == ["extract", "partition", "customize", "serve"]


def test_dry_run_prints_real_docker_commands(settings: Settings):
    lines: list[str] = []
    dry = replace(settings, dry_run=True)
    Pipeline(dry, transport=FakeTransport(), runner=RecordingRunner(), emit=lines.append).run()
    assert all(line.startswith("docker run ") for line in lines)
    assert "osrm-extract" in lines[0]
    assert "osrm-routed" in lines[-1]


def test_dry_run_never_touches_the_network(settings: Settings):
    transport = FakeTransport()
    dry = replace(settings, dry_run=True)
    Pipeline(dry, transport=transport, runner=RecordingRunner()).run()
    assert transport.requests == []


def test_dry_run_honours_stage_selection(settings: Settings):
    lines: list[str] = []
    dry = replace(settings, dry_run=True)
    Pipeline(dry, transport=FakeTransport(), runner=RecordingRunner(), emit=lines.append).run(
        do_serve=False
    )
    assert len(lines) == 3


# -- failure paths -----------------------------------------------------------


def test_missing_docker_is_reported(settings: Settings):
    runner = RecordingRunner(docker_available=False)
    with pytest.raises(DockerUnavailableError):
        make(settings, runner=runner).run()


def test_container_non_zero_exit_reports_stage_and_repro(settings: Settings, clock):
    runner = RecordingRunner(exit_codes={"partition": 3}, outputs={"partition": "boom\n"})
    with pytest.raises(RunnerError) as exc:
        make(settings, runner=runner, clock=clock).run()
    message = str(exc.value)
    assert "Stage 'partition' failed with exit code 3" in message
    assert "osrm-partition" in message
    assert "boom" in message


def test_oom_exit_137_is_explained(settings: Settings, clock):
    runner = RecordingRunner(exit_codes={"extract": 137})
    with pytest.raises(RunnerError) as exc:
        make(settings, runner=runner, clock=clock).run()
    assert "out of memory" in str(exc.value)
    assert "--algorithm mld" in str(exc.value)


def test_failed_stage_is_not_recorded_as_complete(settings: Settings, clock):
    runner = RecordingRunner(exit_codes={"partition": 1})
    with pytest.raises(RunnerError):
        make(settings, runner=runner, clock=clock).run()
    state = load_state(Path(settings.data_dir))
    assert state.is_complete("extract")
    assert not state.is_complete("partition")


def test_corrupt_pbf_aborts_before_any_container(settings: Settings):
    runner = RecordingRunner()
    transport = FakeTransport()
    transport.add("berlin-latest.osm.pbf.md5", Response(200, body=b"%s  x\n" % (b"0" * 32)))
    transport.add(
        "berlin-latest.osm.pbf",
        Response(200, headers={"Content-Length": str(len(PBF))}, body=PBF),
    )
    with pytest.raises(Exception, match="Checksum mismatch"):
        make(settings, transport=transport, runner=runner).run()
    assert runner.commands == []


def test_invalid_region_fails_fast(settings: Settings):
    runner = RecordingRunner()
    with pytest.raises(RegionError):
        make(replace(settings, region="europe/germany/berlyn"), runner=runner).run()
    assert runner.commands == []


def test_preflight_blocks_oversized_ch_build(data_dir: Path, monkeypatch, clock):
    from osrm_quickstart import preflight as preflight_mod

    monkeypatch.setattr(preflight_mod, "total_memory_mb", lambda: 2048.0)
    big = Settings(
        region="europe/germany",
        algorithm=Algorithm.CH,
        data_dir=data_dir,
    ).validate()
    transport = transport_for("europe/germany", "germany")
    runner = RecordingRunner()
    with pytest.raises(PreflightError, match="OOM-killed"):
        Pipeline(big, transport=transport, runner=runner, sleeper=clock.sleep, clock=clock).run(
            do_download=False
        )
    assert runner.commands == []


def test_skip_preflight_allows_the_build(data_dir: Path, monkeypatch, clock):
    from osrm_quickstart import preflight as preflight_mod

    monkeypatch.setattr(preflight_mod, "total_memory_mb", lambda: 2048.0)
    big = Settings(region="europe/germany", algorithm=Algorithm.CH, data_dir=data_dir).validate()
    runner = RecordingRunner()
    Pipeline(
        big,
        transport=transport_for("europe/germany", "germany"),
        runner=runner,
        sleeper=clock.sleep,
        clock=clock,
    ).run(do_download=False, skip_preflight=True)
    assert "contract" in runner.stages


def test_unhealthy_endpoint_raises(settings: Settings, clock):
    transport = transport_for()
    transport.add("/route/v1/", lambda _r: Response(502))
    quick = replace(settings, health_timeout=4.0, health_interval=2.0)
    with pytest.raises(VerificationError, match="did not become healthy"):
        make(quick, transport=transport, clock=clock).run()


def test_verification_can_be_disabled(settings: Settings, clock):
    transport = transport_for()
    transport.add("/route/v1/", lambda _r: Response(502))
    report = make(replace(settings, verify=False), transport=transport, clock=clock).run()
    assert report.route is None
    assert report.served is True


def test_uncatalogued_region_skips_automatic_verification(settings: Settings, clock):
    notes: list[str] = []
    custom = replace(settings, region="europe/germany/nowhereville", allow_unknown_region=True)
    transport = transport_for("europe/germany/nowhereville", "nowhereville")
    report = Pipeline(
        custom,
        transport=transport,
        runner=RecordingRunner(),
        emit=notes.append,
        sleeper=clock.sleep,
        clock=clock,
    ).run()
    assert report.route is None
    assert any("--from/--to" in note for note in notes)


def test_explicit_coordinates_are_used(settings: Settings, clock):
    from osrm_quickstart.verify import Coordinate

    transport = transport_for()
    coords = (Coordinate(lon=13.0, lat=52.0), Coordinate(lon=13.1, lat=52.1))
    make(settings, transport=transport, clock=clock).run(coords=coords)
    route_request = next(r for r in transport.requests if "/route/v1/" in r.url)
    assert "13.000000,52.000000;13.100000,52.100000" in route_request.url


# -- helpers -----------------------------------------------------------------


def test_stop_delegates_to_the_runner(settings: Settings):
    runner = RecordingRunner()
    make(settings, runner=runner).stop()
    assert runner.stopped == [settings.container_name]


def test_clean_removes_everything(data_dir: Path):
    (data_dir / "berlin-latest.osm.pbf").write_bytes(b"x")
    (data_dir / "berlin-latest.osrm.nbg").write_bytes(b"y")
    (data_dir / "valhalla_tiles").mkdir()
    removed = clean(data_dir)
    assert len(removed) == 3
    assert list(data_dir.iterdir()) == []


def test_clean_can_keep_the_extract(data_dir: Path):
    pbf = data_dir / "berlin-latest.osm.pbf"
    pbf.write_bytes(b"x")
    (data_dir / "berlin-latest.osrm.nbg").write_bytes(b"y")
    clean(data_dir, keep_extract=True)
    assert pbf.exists()
    assert list(data_dir.iterdir()) == [pbf]


def test_clean_on_missing_directory_is_a_noop(tmp_path: Path):
    assert clean(tmp_path / "absent") == []
