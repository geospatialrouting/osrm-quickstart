"""Command-line interface.

The CLI is a thin adapter: it collects *explicitly supplied* options, hands them
to :func:`osrm_quickstart.config.resolve_settings` for precedence resolution,
and renders results with ``rich``. Keeping logic out of this module is what lets
the test suite cover behaviour without invoking click at all.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import click
from rich.console import Console
from rich.progress import BarColumn, DownloadColumn, Progress, TextColumn, TimeRemainingColumn
from rich.table import Table

from . import __version__
from .config import Algorithm, Engine, Settings, resolve_settings
from .errors import QuickstartError
from .http import HttpxTransport, Transport
from .pipeline import Pipeline, PipelineReport
from .pipeline import clean as clean_dir
from .plan import build_plan
from .preflight import Severity
from .regions import all_regions, resolve, search
from .runner import DockerRunner, RecordingRunner, Runner
from .state import load_state
from .verify import Coordinate, parse_coordinate

console = Console()
err_console = Console(stderr=True)

SEVERITY_STYLE = {
    Severity.OK: "green",
    Severity.NOTE: "cyan",
    Severity.WARNING: "yellow",
    Severity.CRITICAL: "bold red",
}


def _emit(message: str) -> None:
    """Print a pipeline line without rich wrapping it.

    ``soft_wrap`` matters: dry-run output is meant to be copy-pasted into a
    shell, and a hard-wrapped docker command would not run.
    """
    console.print(message, highlight=False, soft_wrap=True)


def _supplied(ctx: click.Context, keys: Sequence[str], values: dict[str, Any]) -> dict[str, Any]:
    """Keep only options the user actually set on the command line.

    click reports the provenance of every parameter; filtering on it is what
    makes ``CLI > config file > defaults`` hold, instead of defaults silently
    overwriting config-file values.
    """
    out: dict[str, Any] = {}
    for key in keys:
        if values.get(key) is None:
            continue
        if ctx.get_parameter_source(key) is click.core.ParameterSource.DEFAULT:
            continue
        out[key] = values[key]
    return out


_SETTING_KEYS = (
    "region",
    "engine",
    "algorithm",
    "profile",
    "data_dir",
    "port",
    "image",
    "container_name",
    "memory_limit",
    "allow_unknown_region",
    "verify",
    "health_timeout",
    "health_interval",
    "request_timeout",
    "force",
    "dry_run",
    "resume_download",
    "verify_checksum",
)


def _settings_from(ctx: click.Context, params: dict[str, Any]) -> Settings:
    """Resolve final settings for a command invocation."""
    config_path = params.get("config")
    return resolve_settings(
        config_path=Path(config_path) if config_path else None,
        cli_values=_supplied(ctx, _SETTING_KEYS, params),
        use_discovery=config_path is None,
    )


def _make_transport() -> Transport:
    return HttpxTransport(user_agent=f"osrm-quickstart/{__version__}")


def _make_runner(settings: Settings) -> Runner:
    """Return a real Docker runner, or a recorder when dry-running."""
    if settings.dry_run:
        return RecordingRunner()
    return DockerRunner(log=lambda line: console.print(f"  [dim]{line}[/dim]", highlight=False))


def _coord_pair(start: str | None, end: str | None) -> tuple[Coordinate, Coordinate] | None:
    if start is None and end is None:
        return None
    if start is None or end is None:
        raise QuickstartError(
            "--from and --to must be supplied together.",
            hint="Example: --from 13.388,52.517 --to 13.397,52.529",
        )
    return parse_coordinate(start), parse_coordinate(end)


def _render_preflight(report: PipelineReport) -> None:
    pre = report.preflight
    if pre is None:
        return
    for finding in pre.findings:
        style = SEVERITY_STYLE[finding.severity]
        console.print(f"[{style}]{finding.severity.value}[/{style}] {finding.message}")
        if finding.hint:
            console.print(f"         [dim]{finding.hint}[/dim]")


def _render_summary(report: PipelineReport) -> None:
    table = Table(show_header=False, box=None, pad_edge=False)
    table.add_row("Region", report.region.path)
    table.add_row("Engine", report.plan.engine.value)
    table.add_row("Data dir", str(report.plan.data_dir))
    if report.download:
        size_mb = report.download.size_bytes / (1024 * 1024)
        state = "reused" if report.download.skipped else "downloaded"
        verified = " (md5 verified)" if report.download.verified else ""
        table.add_row("Extract", f"{size_mb:,.1f} MiB {state}{verified}")
    if report.executed:
        table.add_row("Would run" if report.dry_run else "Ran", ", ".join(report.executed))
    if report.skipped:
        table.add_row("Skipped", ", ".join(report.skipped))
    if report.served:
        table.add_row("Endpoint", report.base_url)
    if report.route:
        table.add_row("Sample route", report.route.summary())
    console.print(table)


def _progress_bar():
    return Progress(
        TextColumn("[bold blue]{task.description}"),
        BarColumn(),
        DownloadColumn(),
        TimeRemainingColumn(),
        console=console,
        transient=True,
    )


# -- shared option decorators ------------------------------------------------


def common_options(func):
    """Attach the options every pipeline subcommand shares."""
    decorators = [
        click.option("--region", "-r", help="Geofabrik region path, e.g. europe/germany/berlin."),
        click.option(
            "--engine",
            type=click.Choice([e.value for e in Engine]),
            help="Routing engine to build and serve.",
        ),
        click.option(
            "--algorithm",
            "-a",
            type=click.Choice([a.value for a in Algorithm]),
            help="OSRM preprocessing algorithm (MLD is far cheaper to build).",
        ),
        click.option("--profile", "-p", help="OSRM Lua profile or Valhalla costing."),
        click.option(
            "--data-dir",
            "-d",
            type=click.Path(file_okay=False, path_type=Path),
            help="Directory for the extract, graph and state file.",
        ),
        click.option("--port", type=int, help="Host port to publish the endpoint on."),
        click.option("--image", help="Override the container image."),
        click.option("--container-name", help="Name for the served container."),
        click.option("--memory-limit", help="Docker --memory value for every stage, e.g. 8g."),
        click.option(
            "--allow-unknown-region",
            is_flag=True,
            default=None,
            help="Accept a region path that is not in the bundled catalog.",
        ),
        click.option(
            "--force", is_flag=True, default=None, help="Ignore resume state and rebuild."
        ),
        click.option(
            "--dry-run",
            is_flag=True,
            default=None,
            help="Print the docker commands instead of running them.",
        ),
        click.option(
            "--config",
            type=click.Path(dir_okay=False, path_type=Path),
            help="Path to osrm-quickstart.toml (default: nearest one found upwards).",
        ),
    ]
    for decorator in reversed(decorators):
        func = decorator(func)
    return func


def verify_options(func):
    """Attach options that control health checking and verification."""
    decorators = [
        click.option(
            "--verify/--no-verify", "verify", default=None, help="Verify with a sample route."
        ),
        click.option("--from", "from_", help="Sample route origin as lon,lat."),
        click.option("--to", "to", help="Sample route destination as lon,lat."),
        click.option(
            "--health-timeout", type=float, help="Seconds to wait for a healthy endpoint."
        ),
        click.option("--health-interval", type=float, help="Seconds between health polls."),
    ]
    for decorator in reversed(decorators):
        func = decorator(func)
    return func


# -- commands ----------------------------------------------------------------


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__, prog_name="osrm-quickstart")
def cli() -> None:
    """Build and serve a local OSRM or Valhalla routing endpoint in one command.

    Background on the container pipeline and profile tuning:
    https://www.geospatialrouting.com/python-routing-engines-isochrone-mapping/deploying-osrm-with-docker-for-local-routing/
    """


@cli.command()
@common_options
@verify_options
@click.option("--skip-preflight", is_flag=True, help="Build even if the machine looks too small.")
@click.pass_context
def run(ctx: click.Context, **params: Any) -> None:
    """Download, build, serve and verify -- the whole pipeline."""
    settings = _settings_from(ctx, params)
    coords = _coord_pair(params.get("from_"), params.get("to"))
    pipeline = Pipeline(
        settings, transport=_make_transport(), runner=_make_runner(settings), emit=_emit
    )
    with _progress_bar() as progress:
        task = progress.add_task("extract", total=None)

        def on_progress(done: int, total: int | None) -> None:
            progress.update(task, completed=done, total=total)

        report = pipeline.run(
            skip_preflight=bool(params.get("skip_preflight")),
            coords=coords,
            progress=None if settings.dry_run else on_progress,
        )
    if not settings.dry_run:
        _render_preflight(report)
    _render_summary(report)


@cli.command()
@common_options
@click.pass_context
def download(ctx: click.Context, **params: Any) -> None:
    """Download and MD5-verify the region extract only."""
    settings = _settings_from(ctx, params)
    pipeline = Pipeline(
        settings, transport=_make_transport(), runner=_make_runner(settings), emit=_emit
    )
    region = pipeline.resolve_region()
    if settings.dry_run:
        console.print(f"GET {region.pbf_url}")
        console.print(f"GET {region.md5_url}")
        return
    with _progress_bar() as progress:
        task = progress.add_task(region.slug, total=None)
        result = pipeline.download(
            region, progress=lambda done, total: progress.update(task, completed=done, total=total)
        )
    verb = "Reused" if result.skipped else ("Resumed and completed" if result.resumed else "Wrote")
    console.print(
        f"{verb} {result.path} "
        f"({result.size_bytes / (1024 * 1024):,.1f} MiB"
        f"{', md5 verified' if result.verified else ''})"
    )


@cli.command()
@common_options
@click.option("--skip-preflight", is_flag=True, help="Build even if the machine looks too small.")
@click.pass_context
def build(ctx: click.Context, **params: Any) -> None:
    """Run the graph preprocessing stages against an already-downloaded extract."""
    settings = _settings_from(ctx, params)
    pipeline = Pipeline(
        settings, transport=_make_transport(), runner=_make_runner(settings), emit=_emit
    )
    report = pipeline.run(
        do_download=False,
        do_serve=False,
        skip_preflight=bool(params.get("skip_preflight")),
    )
    if not settings.dry_run:
        _render_preflight(report)
    _render_summary(report)


@cli.command()
@common_options
@verify_options
@click.pass_context
def serve(ctx: click.Context, **params: Any) -> None:
    """Start the routing endpoint from an already-built graph."""
    settings = _settings_from(ctx, params)
    coords = _coord_pair(params.get("from_"), params.get("to"))
    pipeline = Pipeline(
        settings, transport=_make_transport(), runner=_make_runner(settings), emit=_emit
    )
    report = pipeline.run(do_download=False, do_build=False, coords=coords)
    _render_summary(report)


@cli.command()
@common_options
@verify_options
@click.pass_context
def verify(ctx: click.Context, **params: Any) -> None:
    """Issue a sample route against an already-running endpoint."""
    settings = _settings_from(ctx, params)
    coords = _coord_pair(params.get("from_"), params.get("to"))
    region = resolve(settings.region, allow_unknown=settings.allow_unknown_region)
    plan = build_plan(settings, region)
    pipeline = Pipeline(settings, transport=_make_transport(), runner=RecordingRunner(), emit=_emit)
    route = pipeline.verify(plan, region, coords)
    if route is None:
        raise QuickstartError(
            "No sample coordinates are known for this region.",
            hint="Pass --from lon,lat --to lon,lat.",
        )
    console.print(f"[green]ok[/green] {plan.base_url} -> {route.summary()}")


@cli.command()
@click.option("--search", "term", help="Filter the catalog by substring.")
@click.option("--limit", type=int, default=30, show_default=True, help="Maximum rows to show.")
@click.option("--all", "show_all", is_flag=True, help="List the whole bundled catalog.")
def regions(term: str | None, limit: int, show_all: bool) -> None:
    """Search the bundled Geofabrik region catalog."""
    rows = list(all_regions()) if show_all else search(term or "", limit=limit)
    if not rows:
        console.print(f"[yellow]No catalogued region matches {term!r}.[/yellow]")
        console.print("[dim]Any Geofabrik path works with --allow-unknown-region.[/dim]")
        return
    table = Table(title=None)
    table.add_column("Region path", style="cyan", no_wrap=True)
    table.add_column("Name")
    table.add_column("Approx. PBF", justify="right")
    for region in rows[: None if show_all else limit]:
        size = (
            f"{region.size_mb / 1024:.1f} GiB"
            if region.size_mb >= 1024
            else f"{region.size_mb:.0f} MiB"
        )
        table.add_row(region.path, region.name, size)
    console.print(table)
    console.print(f"[dim]{len(rows)} region(s). Sizes are approximate.[/dim]")


@cli.command()
@common_options
@click.option("--keep-extract", is_flag=True, help="Keep the .osm.pbf; remove everything else.")
@click.option("--yes", "-y", is_flag=True, help="Do not prompt for confirmation.")
@click.pass_context
def clean(ctx: click.Context, keep_extract: bool, yes: bool, **params: Any) -> None:
    """Delete build artefacts (and optionally the extract) from the data directory."""
    settings = _settings_from(ctx, params)
    target = Path(settings.data_dir).expanduser().resolve()
    if not target.exists():
        console.print(f"[dim]{target} does not exist; nothing to do.[/dim]")
        return
    if not yes and not click.confirm(f"Remove build artefacts from {target}?", default=False):
        console.print("Aborted.")
        return
    removed = clean_dir(target, keep_extract=keep_extract)
    console.print(f"Removed {len(removed)} item(s) from {target}.")


@cli.command()
@common_options
@click.pass_context
def status(ctx: click.Context, **params: Any) -> None:
    """Show resume state for the data directory."""
    settings = _settings_from(ctx, params)
    target = Path(settings.data_dir).expanduser().resolve()
    state = load_state(target)
    if not state.stages:
        console.print(f"[dim]No completed stages recorded in {target}.[/dim]")
        return
    table = Table(title=f"{state.region or 'unknown region'} ({state.engine} {state.algorithm})")
    table.add_column("Stage", style="cyan")
    table.add_column("Duration", justify="right")
    for name, record in state.stages.items():
        table.add_row(name, f"{record.duration_s:.0f}s")
    console.print(table)


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point that maps :class:`QuickstartError` to a stable exit code."""
    try:
        cli.main(args=list(argv) if argv is not None else None, standalone_mode=False)
    except QuickstartError as exc:
        err_console.print(f"[bold red]error[/bold red] {exc}")
        return exc.exit_code
    except click.ClickException as exc:
        exc.show()
        return exc.exit_code
    except click.exceptions.Abort:
        err_console.print("Aborted.")
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
