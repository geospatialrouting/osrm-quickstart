"""Container execution seam.

The pipeline never shells out directly. It builds :class:`ContainerCommand`
objects, renders them to argv, and hands them to a :class:`Runner`. In
production that is :class:`DockerRunner`; in tests it is
:class:`RecordingRunner`, which lets the entire plan-construction and
orchestration path be asserted without Docker installed. ``--dry-run`` is just a
third consumer of the same rendering, which is why the printed commands are
guaranteed to be the ones that would really run.
"""

from __future__ import annotations

import shlex
import shutil
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, runtime_checkable

from .errors import DockerUnavailableError, RunnerError


@dataclass(frozen=True, slots=True)
class Mount:
    """A host-to-container bind mount.

    Host paths are resolved to absolute form at construction time because Docker
    rejects relative bind sources, and the resulting error message is famously
    unhelpful.
    """

    host: Path
    container: str
    read_only: bool = False

    def to_arg(self) -> str:
        """Render as the value of a ``-v`` flag."""
        suffix = ":ro" if self.read_only else ""
        return f"{Path(self.host).expanduser().resolve()}:{self.container}{suffix}"


@dataclass(frozen=True, slots=True)
class PortBinding:
    """A published container port."""

    host: int
    container: int

    def to_arg(self) -> str:
        """Render as the value of a ``-p`` flag."""
        return f"{self.host}:{self.container}"


@dataclass(frozen=True, slots=True)
class ContainerCommand:
    """One ``docker run`` invocation in a build plan.

    ``stage`` is the resume key written to ``state.json``; ``description`` is
    what the user sees. Keeping both on the command means the plan is entirely
    self-describing and the orchestrator needs no side table.
    """

    stage: str
    description: str
    image: str
    args: Sequence[str] = ()
    mounts: Sequence[Mount] = ()
    ports: Sequence[PortBinding] = ()
    env: dict[str, str] = field(default_factory=dict)
    memory: str | None = None
    detach: bool = False
    name: str | None = None
    remove: bool = True
    entrypoint: str | None = None

    def to_argv(self) -> list[str]:
        """Render the full ``docker`` argv.

        Flag order is fixed (and covered by tests) so ``--dry-run`` output is
        stable enough to diff between runs and paste into a shell script.
        """
        argv: list[str] = ["docker", "run"]
        if self.detach:
            argv.append("-d")
        if self.remove and not self.detach:
            argv.append("--rm")
        if self.name:
            argv += ["--name", self.name]
        if self.memory:
            argv += ["--memory", self.memory]
        for mount in self.mounts:
            argv += ["-v", mount.to_arg()]
        for port in self.ports:
            argv += ["-p", port.to_arg()]
        for key in sorted(self.env):
            argv += ["-e", f"{key}={self.env[key]}"]
        if self.entrypoint:
            argv += ["--entrypoint", self.entrypoint]
        argv.append(self.image)
        argv.extend(self.args)
        return argv

    def to_shell(self) -> str:
        """Render a copy-pasteable shell one-liner."""
        return shlex.join(self.to_argv())


@dataclass(slots=True)
class CommandResult:
    """Result of executing a :class:`ContainerCommand`."""

    command: ContainerCommand
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    container_id: str | None = None

    @property
    def ok(self) -> bool:
        """True when the container exited cleanly."""
        return self.exit_code == 0


@runtime_checkable
class Runner(Protocol):
    """Capability to execute container commands."""

    def available(self) -> bool:
        """Whether the container runtime can be used right now."""
        ...

    def run(self, command: ContainerCommand) -> CommandResult:
        """Execute one command to completion (or to detach)."""
        ...

    def stop(self, name: str) -> None:
        """Stop and remove a detached container by name."""
        ...


class DockerRunner:
    """Executes commands through the Docker CLI.

    The CLI is used rather than the Docker SDK so the tool has no non-pure-Python
    dependency and so ``--dry-run`` output is literally the command being run.
    Log lines are streamed to ``log`` as they arrive; long OSRM builds are opaque
    otherwise.
    """

    def __init__(
        self,
        *,
        binary: str = "docker",
        log: Callable[[str], None] | None = None,
        timeout: float | None = None,
    ) -> None:
        self.binary = binary
        self.log = log or (lambda _line: None)
        self.timeout = timeout

    def available(self) -> bool:
        """True when the Docker binary exists and the daemon answers."""
        if shutil.which(self.binary) is None:
            return False
        try:
            proc = subprocess.run(
                [self.binary, "info", "--format", "{{.ServerVersion}}"],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return proc.returncode == 0

    def ensure_available(self) -> None:
        """Raise a directive error when Docker cannot be used."""
        if shutil.which(self.binary) is None:
            raise DockerUnavailableError(
                f"Docker CLI {self.binary!r} was not found on PATH.",
                hint="Install Docker Engine or Docker Desktop, or pass --dry-run.",
            )
        if not self.available():
            raise DockerUnavailableError(
                "The Docker daemon is not responding.",
                hint="Start Docker (e.g. 'sudo systemctl start docker') and retry.",
            )

    def run(self, command: ContainerCommand) -> CommandResult:
        """Run one command, streaming output line by line."""
        argv = command.to_argv()
        if argv[0] != self.binary:
            argv = [self.binary, *argv[1:]]
        try:
            proc = subprocess.Popen(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
        except OSError as exc:
            raise DockerUnavailableError(
                f"Could not start {self.binary}: {exc}",
                hint="Verify Docker is installed and your user may access the socket.",
            ) from exc

        lines: list[str] = []
        assert proc.stdout is not None
        for line in proc.stdout:
            text = line.rstrip("\n")
            lines.append(text)
            self.log(text)
        exit_code = proc.wait(timeout=self.timeout)

        output = "\n".join(lines)
        container_id = lines[-1].strip() if (command.detach and lines) else None
        return CommandResult(
            command=command, exit_code=exit_code, stdout=output, container_id=container_id
        )

    def stop(self, name: str) -> None:
        """Best-effort stop of a detached container.

        Failures are swallowed: stopping a container that is already gone is the
        normal case during cleanup and should not mask the real error.
        """
        for action in ("stop", "rm"):
            try:
                subprocess.run(
                    [self.binary, action, name],
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                return


class RecordingRunner:
    """In-memory :class:`Runner` that records commands instead of running them.

    Used by the test suite and by ``--dry-run``. Exit codes can be scripted per
    stage so failure paths (``osrm-extract`` OOM-killed, corrupt PBF) are
    testable without Docker.
    """

    def __init__(
        self,
        *,
        exit_codes: dict[str, int] | None = None,
        outputs: dict[str, str] | None = None,
        docker_available: bool = True,
    ) -> None:
        self.commands: list[ContainerCommand] = []
        self.stopped: list[str] = []
        self.exit_codes = dict(exit_codes or {})
        self.outputs = dict(outputs or {})
        self._available = docker_available

    def available(self) -> bool:
        """Report the scripted availability."""
        return self._available

    def ensure_available(self) -> None:
        """Mirror :meth:`DockerRunner.ensure_available` for interchangeability."""
        if not self._available:
            raise DockerUnavailableError("Docker is unavailable (RecordingRunner).")

    def run(self, command: ContainerCommand) -> CommandResult:
        """Record the command and return its scripted result."""
        self.commands.append(command)
        code = self.exit_codes.get(command.stage, 0)
        output = self.outputs.get(command.stage, "")
        return CommandResult(
            command=command,
            exit_code=code,
            stdout=output,
            container_id=f"fake-{command.stage}" if command.detach else None,
        )

    def stop(self, name: str) -> None:
        """Record the stop request."""
        self.stopped.append(name)

    @property
    def stages(self) -> list[str]:
        """Stage names in execution order -- the usual test assertion."""
        return [c.stage for c in self.commands]

    @property
    def shell_lines(self) -> list[str]:
        """Rendered shell commands in execution order."""
        return [c.to_shell() for c in self.commands]


def check_runner(runner: Runner) -> None:
    """Raise a helpful error if ``runner`` cannot execute anything."""
    ensure = getattr(runner, "ensure_available", None)
    if callable(ensure):
        ensure()
        return
    if not runner.available():
        raise RunnerError("The configured container runner is unavailable.")
