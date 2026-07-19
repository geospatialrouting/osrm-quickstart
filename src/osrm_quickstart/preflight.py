"""Memory and disk preflight estimation.

The single most common OSRM failure is running ``osrm-contract`` on a machine
that cannot hold the contraction hierarchy: the container is OOM-killed, Docker
reports a bare exit code 137, and the user has no idea why. This module turns
that into an upfront, actionable warning -- usually "use MLD instead" -- before
a multi-gigabyte download and an hour of CPU are spent.

The multipliers are empirical rules of thumb over the *compressed* PBF size.
They are intentionally conservative: a false warning costs a sentence of output,
a missed warning costs an hour.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .config import Algorithm, Engine, Settings
from .errors import PreflightError

MB = 1024 * 1024

#: Peak RSS multiplier over compressed PBF size, per engine/algorithm.
#: CH contraction dominates; MLD's partition/customize is far flatter.
MEMORY_MULTIPLIER: dict[tuple[Engine, Algorithm | None], float] = {
    (Engine.OSRM, Algorithm.CH): 14.0,
    (Engine.OSRM, Algorithm.MLD): 7.0,
    (Engine.VALHALLA, None): 5.0,
}

#: Disk multiplier over compressed PBF size, including the PBF itself.
DISK_MULTIPLIER: dict[tuple[Engine, Algorithm | None], float] = {
    (Engine.OSRM, Algorithm.CH): 11.0,
    (Engine.OSRM, Algorithm.MLD): 9.0,
    (Engine.VALHALLA, None): 13.0,
}

#: Below this, no machine that can run Docker will struggle.
TRIVIAL_MB = 60.0

#: Fraction of total RAM we assume is actually available to the build.
USABLE_RAM_FRACTION = 0.8


class Severity(StrEnum):
    """How loudly a preflight finding should be reported."""

    OK = "ok"
    NOTE = "note"
    WARNING = "warning"
    CRITICAL = "critical"


@dataclass(frozen=True, slots=True)
class Finding:
    """One preflight observation."""

    severity: Severity
    message: str
    hint: str | None = None


@dataclass(frozen=True, slots=True)
class Preflight:
    """Result of estimating resources for a planned build."""

    extract_mb: float | None
    estimated_ram_mb: float | None
    estimated_disk_mb: float | None
    available_ram_mb: float | None
    available_disk_mb: float | None
    findings: tuple[Finding, ...]
    confident: bool

    @property
    def severity(self) -> Severity:
        """The worst severity among the findings."""
        order = [Severity.OK, Severity.NOTE, Severity.WARNING, Severity.CRITICAL]
        worst = Severity.OK
        for finding in self.findings:
            if order.index(finding.severity) > order.index(worst):
                worst = finding.severity
        return worst

    @property
    def blocking(self) -> bool:
        """True when the build is very unlikely to succeed as configured."""
        return self.severity is Severity.CRITICAL


def total_memory_mb() -> float | None:
    """Best-effort total physical RAM in MiB.

    Uses ``sysconf`` where available and falls back to ``/proc/meminfo``; returns
    ``None`` rather than guessing when neither works, so callers can degrade to
    an unconfident estimate instead of printing a fabricated number.
    """
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
        if pages > 0 and page_size > 0:
            return pages * page_size / MB
    except (ValueError, OSError, AttributeError):
        pass
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                return float(line.split()[1]) / 1024.0
    except (OSError, ValueError, IndexError):
        pass
    return None


def free_disk_mb(path: Path) -> float | None:
    """Free space in MiB on the filesystem holding ``path``.

    Walks up to the nearest existing ancestor so a not-yet-created data
    directory still yields a usable number.
    """
    candidate = Path(path).expanduser().resolve()
    for target in [candidate, *candidate.parents]:
        if target.exists():
            try:
                return shutil.disk_usage(target).free / MB
            except OSError:
                return None
    return None


def _key(settings: Settings) -> tuple[Engine, Algorithm | None]:
    if settings.engine is Engine.OSRM:
        return (Engine.OSRM, settings.algorithm)
    return (settings.engine, None)


def estimate(
    settings: Settings,
    extract_mb: float | None,
    *,
    memory_probe: Callable[[], float | None] | None = None,
    disk_probe: Callable[[Path], float | None] | None = None,
) -> Preflight:
    """Estimate build resources and produce findings.

    Both probes are injectable so tests can drive exact boundary conditions --
    "8 GB RAM, 700 MB extract, CH" -- rather than depending on the host machine.
    """
    memory_probe = memory_probe or total_memory_mb
    disk_probe = disk_probe or free_disk_mb

    key = _key(settings)
    ram_multiplier = MEMORY_MULTIPLIER[key]
    disk_multiplier = DISK_MULTIPLIER[key]

    available_ram = memory_probe()
    available_disk = disk_probe(Path(settings.data_dir))

    findings: list[Finding] = []
    confident = extract_mb is not None

    if extract_mb is None:
        findings.append(
            Finding(
                Severity.NOTE,
                "Extract size is unknown, so memory and disk needs could not be estimated.",
                hint="Run 'download' first, or use a catalogued region for an upfront estimate.",
            )
        )
        return Preflight(
            extract_mb=None,
            estimated_ram_mb=None,
            estimated_disk_mb=None,
            available_ram_mb=available_ram,
            available_disk_mb=available_disk,
            findings=tuple(findings),
            confident=False,
        )

    needed_ram = extract_mb * ram_multiplier
    needed_disk = extract_mb * disk_multiplier

    if available_ram is not None and extract_mb > TRIVIAL_MB:
        usable = available_ram * USABLE_RAM_FRACTION
        if needed_ram > available_ram:
            if settings.engine is Engine.OSRM and settings.algorithm is Algorithm.CH:
                mld_need = extract_mb * MEMORY_MULTIPLIER[(Engine.OSRM, Algorithm.MLD)]
                findings.append(
                    Finding(
                        Severity.CRITICAL,
                        (
                            f"CH preprocessing needs roughly {needed_ram / 1024:.1f} GiB but this "
                            f"machine has {available_ram / 1024:.1f} GiB. "
                            "osrm-contract will very likely be OOM-killed (exit code 137)."
                        ),
                        hint=(
                            f"Use --algorithm mld instead (~{mld_need / 1024:.1f} GiB), "
                            "or build on a larger machine."
                        ),
                    )
                )
            else:
                findings.append(
                    Finding(
                        Severity.CRITICAL,
                        (
                            f"The build needs roughly {needed_ram / 1024:.1f} GiB but this machine "
                            f"has {available_ram / 1024:.1f} GiB."
                        ),
                        hint="Pick a smaller region, or build on a larger machine.",
                    )
                )
        elif needed_ram > usable:
            findings.append(
                Finding(
                    Severity.WARNING,
                    (
                        f"Estimated peak memory {needed_ram / 1024:.1f} GiB is close to the "
                        f"{available_ram / 1024:.1f} GiB on this machine."
                    ),
                    hint="Close other memory-hungry processes before starting the build.",
                )
            )

    if available_disk is not None and needed_disk > available_disk:
        findings.append(
            Finding(
                Severity.CRITICAL,
                (
                    f"The build needs roughly {needed_disk / 1024:.1f} GiB of disk but only "
                    f"{available_disk / 1024:.1f} GiB is free under {settings.data_dir}."
                ),
                hint="Free space or point --data-dir at a larger filesystem.",
            )
        )

    if (
        settings.engine is Engine.OSRM
        and settings.algorithm is Algorithm.CH
        and extract_mb > 1500
        and not any(f.severity is Severity.CRITICAL for f in findings)
    ):
        findings.append(
            Finding(
                Severity.NOTE,
                f"CH preprocessing on a {extract_mb / 1024:.1f} GiB extract can take hours.",
                hint="MLD builds far faster and supports live traffic updates.",
            )
        )

    if not findings:
        findings.append(
            Finding(
                Severity.OK,
                (
                    f"Estimated peak memory {needed_ram / 1024:.1f} GiB and "
                    f"{needed_disk / 1024:.1f} GiB of disk; both fit comfortably."
                ),
            )
        )

    return Preflight(
        extract_mb=extract_mb,
        estimated_ram_mb=needed_ram,
        estimated_disk_mb=needed_disk,
        available_ram_mb=available_ram,
        available_disk_mb=available_disk,
        findings=tuple(findings),
        confident=confident,
    )


def enforce(preflight: Preflight, *, allow: bool = False) -> None:
    """Raise unless the preflight passes or the caller opted to override."""
    if preflight.blocking and not allow:
        first = next(f for f in preflight.findings if f.severity is Severity.CRITICAL)
        raise PreflightError(
            first.message,
            hint=(first.hint or "") + " Pass --skip-preflight to build anyway.",
        )
