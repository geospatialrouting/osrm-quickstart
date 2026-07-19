"""Runner seam: availability checks, recording, and Docker error translation."""

from __future__ import annotations

from pathlib import Path

import pytest

from osrm_quickstart.errors import DockerUnavailableError, RunnerError
from osrm_quickstart.runner import (
    CommandResult,
    ContainerCommand,
    DockerRunner,
    Mount,
    RecordingRunner,
    Runner,
    check_runner,
)


def command(stage: str = "extract") -> ContainerCommand:
    return ContainerCommand(
        stage=stage,
        description="d",
        image="img",
        args=["osrm-extract", "/data/x.osm.pbf"],
        mounts=(Mount(host=Path("/tmp"), container="/data"),),
    )


def test_recording_runner_satisfies_the_protocol():
    assert isinstance(RecordingRunner(), Runner)


def test_docker_runner_satisfies_the_protocol():
    assert isinstance(DockerRunner(), Runner)


def test_recording_runner_captures_commands():
    runner = RecordingRunner()
    runner.run(command("extract"))
    runner.run(command("partition"))
    assert runner.stages == ["extract", "partition"]
    assert all(line.startswith("docker run") for line in runner.shell_lines)


def test_recording_runner_returns_scripted_exit_codes():
    runner = RecordingRunner(exit_codes={"extract": 137})
    result = runner.run(command())
    assert result.exit_code == 137
    assert result.ok is False


def test_recording_runner_reports_container_id_only_when_detached():
    runner = RecordingRunner()
    assert runner.run(command()).container_id is None
    detached = ContainerCommand(stage="serve", description="d", image="img", detach=True)
    assert runner.run(detached).container_id == "fake-serve"


def test_recording_runner_records_stops():
    runner = RecordingRunner()
    runner.stop("osrm-quickstart")
    assert runner.stopped == ["osrm-quickstart"]


def test_check_runner_raises_when_unavailable():
    with pytest.raises(DockerUnavailableError):
        check_runner(RecordingRunner(docker_available=False))


def test_check_runner_passes_when_available():
    check_runner(RecordingRunner())


def test_check_runner_falls_back_to_available_for_bare_runners():
    class Bare:
        def available(self) -> bool:
            return False

        def run(self, cmd):  # pragma: no cover - never reached
            raise AssertionError

        def stop(self, name):  # pragma: no cover - never reached
            raise AssertionError

    with pytest.raises(RunnerError):
        check_runner(Bare())


def test_docker_runner_reports_missing_binary(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _name: None)
    runner = DockerRunner(binary="definitely-not-docker")
    assert runner.available() is False
    with pytest.raises(DockerUnavailableError, match="was not found on PATH"):
        runner.ensure_available()


def test_docker_runner_reports_dead_daemon(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _name: "/usr/bin/docker")
    monkeypatch.setattr(DockerRunner, "available", lambda _self: False)
    with pytest.raises(DockerUnavailableError, match="daemon is not responding"):
        DockerRunner().ensure_available()


def test_docker_runner_run_wraps_os_error(monkeypatch):
    def boom(*_args, **_kwargs):
        raise OSError("permission denied")

    monkeypatch.setattr("subprocess.Popen", boom)
    with pytest.raises(DockerUnavailableError, match="permission denied"):
        DockerRunner().run(command())


def test_command_result_ok_property():
    assert CommandResult(command=command(), exit_code=0).ok is True
    assert CommandResult(command=command(), exit_code=1).ok is False
