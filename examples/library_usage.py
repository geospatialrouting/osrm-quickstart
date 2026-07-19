"""Use osrm-quickstart as a library rather than a CLI.

Two things this demonstrates that are hard to get from the CLI alone:

1. Building a plan and inspecting it without running anything -- handy if you
   want to emit the docker commands into your own CI pipeline or Makefile.
2. Driving the whole pipeline with substituted collaborators, which is exactly
   how the test suite runs with no Docker and no network.

Run it with ``python examples/library_usage.py`` from a checkout.
"""

from __future__ import annotations

from pathlib import Path

from osrm_quickstart import Settings, build_plan
from osrm_quickstart.config import Algorithm, Engine
from osrm_quickstart.pipeline import Pipeline
from osrm_quickstart.preflight import estimate
from osrm_quickstart.regions import resolve
from osrm_quickstart.runner import RecordingRunner


def show_plan() -> None:
    """Print the docker pipeline for a Berlin MLD build without running it."""
    settings = Settings(
        region="europe/germany/berlin",
        engine=Engine.OSRM,
        algorithm=Algorithm.MLD,
        profile="car",
        data_dir=Path("./osrm-data"),
    ).validate()

    region = resolve(settings.region)
    plan = build_plan(settings, region)

    print(f"Region:   {region.path}  ({region.size_mb:.0f} MiB extract)")
    print(f"Endpoint: {plan.base_url}")
    print(f"Stages:   {', '.join(plan.stages)}\n")
    print(plan.shell_script())


def show_preflight() -> None:
    """Compare the memory profile of CH and MLD for the same extract."""
    for algorithm in (Algorithm.MLD, Algorithm.CH):
        settings = Settings(algorithm=algorithm, data_dir=Path("./osrm-data")).validate()
        result = estimate(settings, extract_mb=1500.0, memory_probe=lambda: 16 * 1024.0)
        print(f"{algorithm.value.upper():>4}: ~{result.estimated_ram_mb / 1024:.1f} GiB peak RAM")
        for finding in result.findings:
            print(f"      [{finding.severity.value}] {finding.message}")
    print()


def dry_run_pipeline() -> None:
    """Run the orchestrator with a recording runner: no Docker is touched."""
    settings = Settings(dry_run=True, data_dir=Path("./osrm-data")).validate()
    runner = RecordingRunner()
    pipeline = Pipeline(settings, transport=None, runner=runner, emit=print)  # type: ignore[arg-type]
    report = pipeline.run()
    print(f"\nWould execute: {', '.join(report.executed)}")
    print(f"Actually executed: {len(runner.commands)} container(s)")


if __name__ == "__main__":
    show_plan()
    show_preflight()
    dry_run_pipeline()
