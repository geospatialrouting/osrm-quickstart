"""Pipeline orchestration.

Ties together region resolution, download, preflight, planning, container
execution, state persistence and verification. Every collaborator is injected
(:class:`Transport`, :class:`Runner`, an ``emit`` callback), so the entire
orchestration -- including resume, force, failure and dry-run paths -- runs in
tests with no Docker, no network and no clock.
"""

from __future__ import annotations

import shutil
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from . import preflight as preflight_mod
from .config import Engine, Settings
from .download import DownloadResult, download_extract
from .errors import QuickstartError, RunnerError
from .http import Transport
from .plan import Plan, build_plan
from .regions import ResolvedRegion, resolve
from .runner import CommandResult, ContainerCommand, Runner, check_runner
from .state import BuildState, prepare_state, save_state
from .verify import Coordinate, RouteResult, sample_pair, verify_endpoint

Emit = Callable[[str], None]


@dataclass(slots=True)
class PipelineReport:
    """Everything a caller (CLI or library user) needs after a run."""

    region: ResolvedRegion
    plan: Plan
    preflight: preflight_mod.Preflight | None = None
    download: DownloadResult | None = None
    executed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    route: RouteResult | None = None
    dry_run: bool = False
    served: bool = False

    @property
    def base_url(self) -> str:
        """URL the endpoint is (or would be) served on."""
        return self.plan.base_url


class Pipeline:
    """Runs the download -> build -> serve -> verify sequence.

    Instances are cheap and single-use per invocation; state is read from and
    written to disk rather than held across runs so an interrupted process loses
    nothing.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        transport: Transport,
        runner: Runner,
        emit: Emit | None = None,
        sleeper: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self.transport = transport
        self.runner = runner
        self.emit = emit or (lambda _message: None)
        self.sleeper = sleeper
        self.clock = clock

    # -- pieces ---------------------------------------------------------

    def resolve_region(self) -> ResolvedRegion:
        """Resolve the configured region string to download URLs."""
        return resolve(self.settings.region, allow_unknown=self.settings.allow_unknown_region)

    def plan_for(self, region: ResolvedRegion) -> Plan:
        """Build the container plan for a resolved region."""
        return build_plan(self.settings, region)

    def preflight(
        self, region: ResolvedRegion, *, extract_mb: float | None = None
    ) -> preflight_mod.Preflight:
        """Estimate resources, preferring a real on-disk size when available.

        A downloaded PBF is authoritative; the catalog figure is only a stand-in
        for the pre-download case.
        """
        if extract_mb is None:
            pbf = Path(self.settings.data_dir).expanduser().resolve() / region.filename
            extract_mb = pbf.stat().st_size / preflight_mod.MB if pbf.exists() else region.size_mb
        return preflight_mod.estimate(self.settings, extract_mb)

    def download(
        self,
        region: ResolvedRegion,
        *,
        progress: Callable[[int, int | None], None] | None = None,
    ) -> DownloadResult:
        """Fetch (or validate an existing) extract into the data directory."""
        data_dir = Path(self.settings.data_dir).expanduser().resolve()
        return download_extract(
            self.transport,
            url=region.pbf_url,
            md5_url=region.md5_url if self.settings.verify_checksum else None,
            dest=data_dir / region.filename,
            resume=self.settings.resume_download,
            verify=self.settings.verify_checksum,
            force=self.settings.force,
            progress=progress,
            timeout=self.settings.request_timeout,
        )

    def _execute(
        self, commands: Sequence[ContainerCommand], state: BuildState, report: PipelineReport
    ) -> None:
        """Run commands in order, honouring resume state and recording results."""
        data_dir = Path(self.settings.data_dir).expanduser().resolve()
        for command in commands:
            if not self.settings.force and state.is_complete(command.stage):
                report.skipped.append(command.stage)
                self.emit(f"skip  {command.stage}: already complete (use --force to rebuild)")
                continue
            self.emit(f"run   {command.stage}: {command.description}")
            started = self.clock()
            result = self.runner.run(command)
            self._raise_for_result(result)
            state.mark(command.stage, duration_s=self.clock() - started)
            save_state(data_dir, state)
            report.executed.append(command.stage)

    @staticmethod
    def _raise_for_result(result: CommandResult) -> None:
        """Translate a non-zero container exit into a directive error.

        Exit code 137 is by far the most common OSRM failure and means the
        kernel OOM-killer intervened; saying so saves the user an hour.
        """
        if result.ok:
            return
        stage = result.command.stage
        if result.exit_code == 137:
            raise RunnerError(
                f"Stage '{stage}' was killed (exit 137) -- almost certainly out of memory.",
                hint=(
                    "Use --algorithm mld, choose a smaller region, or raise Docker's memory limit."
                ),
            )
        tail = "\n".join(result.stdout.splitlines()[-15:])
        raise RunnerError(
            f"Stage '{stage}' failed with exit code {result.exit_code}."
            + (f"\nLast output:\n{tail}" if tail else ""),
            hint=f"Reproduce with: {result.command.to_shell()}",
        )

    def probe_coordinates(
        self, region: ResolvedRegion, override: tuple[Coordinate, Coordinate] | None = None
    ) -> tuple[Coordinate, Coordinate] | None:
        """Choose the coordinate pair used to verify the endpoint."""
        if override is not None:
            return override
        if region.center is None:
            return None
        return sample_pair(region.center)

    def verify(
        self, plan: Plan, region: ResolvedRegion, coords: tuple[Coordinate, Coordinate] | None
    ) -> RouteResult | None:
        """Wait for health and issue a sample route request."""
        pair = self.probe_coordinates(region, coords)
        if pair is None:
            self.emit(
                "note  no sample coordinates for this region; "
                "pass --from/--to to verify automatically"
            )
            return None
        start, end = pair
        return verify_endpoint(
            self.transport,
            base_url=plan.base_url,
            engine=self.settings.engine,
            start=start,
            end=end,
            profile=self.settings.profile if self.settings.engine is Engine.VALHALLA else "car",
            timeout=self.settings.health_timeout,
            interval=self.settings.health_interval,
            request_timeout=min(self.settings.request_timeout, 30.0),
            sleeper=self.sleeper,
            clock=self.clock,
        )

    # -- whole pipeline --------------------------------------------------

    def run(
        self,
        *,
        do_download: bool = True,
        do_build: bool = True,
        do_serve: bool = True,
        skip_preflight: bool = False,
        coords: tuple[Coordinate, Coordinate] | None = None,
        progress: Callable[[int, int | None], None] | None = None,
    ) -> PipelineReport:
        """Execute the requested portion of the pipeline.

        The stage toggles exist so the ``download``/``build``/``serve``
        subcommands are the same code path as ``run``, guaranteeing they cannot
        drift apart.
        """
        region = self.resolve_region()
        plan = self.plan_for(region)
        report = PipelineReport(region=region, plan=plan, dry_run=self.settings.dry_run)

        if self.settings.dry_run:
            report.preflight = self.preflight(region)
            selected: list[ContainerCommand] = []
            if do_build:
                selected.extend(plan.build)
            if do_serve:
                selected.append(plan.serve)
            for command in selected:
                self.emit(command.to_shell())
            report.executed = [c.stage for c in selected]
            return report

        check_runner(self.runner)

        if do_download:
            report.download = self.download(region, progress=progress)
            extract_mb = report.download.size_bytes / preflight_mod.MB
        else:
            extract_mb = None

        report.preflight = self.preflight(region, extract_mb=extract_mb)
        for finding in report.preflight.findings:
            if finding.severity is not preflight_mod.Severity.OK:
                self.emit(f"{finding.severity.value:<8} {finding.message}")
        preflight_mod.enforce(report.preflight, allow=skip_preflight)

        data_dir = Path(self.settings.data_dir).expanduser().resolve()
        md5 = report.download.md5 if report.download else None
        state = prepare_state(
            data_dir, self.settings, region.path, pbf_md5=md5, force=self.settings.force
        )
        save_state(data_dir, state)

        if do_build:
            self._execute(plan.build, state, report)

        if do_serve:
            # Serving is never resumable: a previous run's container is gone,
            # so the stage record must not suppress it.
            self.emit(f"run   serve: {plan.serve.description}")
            result = self.runner.run(plan.serve)
            self._raise_for_result(result)
            report.executed.append("serve")
            report.served = True
            self.emit(f"note  endpoint listening on {plan.base_url}")

            if self.settings.verify:
                report.route = self.verify(plan, region, coords)

        return report

    def stop(self) -> None:
        """Stop the served container, if any."""
        self.runner.stop(self.settings.container_name)


def clean(data_dir: Path, *, keep_extract: bool = False) -> list[Path]:
    """Remove build artefacts from a data directory.

    The extract can be kept because re-downloading gigabytes to rebuild a graph
    is the expensive part; graph files themselves are cheap to regenerate.
    """
    directory = Path(data_dir).expanduser().resolve()
    if not directory.exists():
        return []
    removed: list[Path] = []
    for entry in sorted(directory.iterdir()):
        if keep_extract and entry.name.endswith(".osm.pbf"):
            continue
        try:
            if entry.is_dir():
                shutil.rmtree(entry)
            else:
                entry.unlink()
        except OSError as exc:
            raise QuickstartError(f"Could not remove {entry}: {exc}") from exc
        removed.append(entry)
    return removed
