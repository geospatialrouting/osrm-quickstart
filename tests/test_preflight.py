"""Preflight estimation at the boundaries that matter."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from osrm_quickstart.config import Algorithm, Engine, Settings
from osrm_quickstart.errors import PreflightError
from osrm_quickstart.preflight import (
    MEMORY_MULTIPLIER,
    Severity,
    enforce,
    estimate,
    free_disk_mb,
    total_memory_mb,
)

GB = 1024.0


def probes(ram_mb: float | None, disk_mb: float | None = 1_000_000.0):
    return {"memory_probe": lambda: ram_mb, "disk_probe": lambda _p: disk_mb}


def test_small_extract_is_ok(settings: Settings):
    result = estimate(settings, 75.0, **probes(16 * GB))
    assert result.severity is Severity.OK
    assert result.confident is True


def test_ch_on_small_machine_is_critical(settings: Settings):
    ch = replace(settings, algorithm=Algorithm.CH)
    result = estimate(ch, 4100.0, **probes(16 * GB))
    assert result.blocking is True
    assert "OOM-killed" in result.findings[0].message
    assert "--algorithm mld" in (result.findings[0].hint or "")


def test_mld_on_same_machine_is_fine(settings: Settings):
    result = estimate(settings, 4100.0, **probes(64 * GB))
    assert result.blocking is False


def test_mld_recommended_size_is_quoted_in_hint(settings: Settings):
    ch = replace(settings, algorithm=Algorithm.CH)
    result = estimate(ch, 4100.0, **probes(16 * GB))
    expected_gb = 4100.0 * MEMORY_MULTIPLIER[(Engine.OSRM, Algorithm.MLD)] / 1024
    assert f"{expected_gb:.1f} GiB" in (result.findings[0].hint or "")


def test_boundary_just_under_available_ram_warns_not_blocks(settings: Settings):
    # 7x multiplier: 1000 MB extract -> 7000 MB needed. Machine has 8000 MB,
    # usable budget is 6400 MB, so this lands in the warning band.
    result = estimate(settings, 1000.0, **probes(8000.0))
    assert result.severity is Severity.WARNING
    assert result.blocking is False


def test_boundary_just_over_available_ram_blocks(settings: Settings):
    result = estimate(settings, 1200.0, **probes(8000.0))
    assert result.blocking is True


def test_comfortable_headroom_is_ok(settings: Settings):
    result = estimate(settings, 500.0, **probes(8000.0))
    assert result.severity is Severity.OK


def test_trivial_extracts_never_warn_about_memory(settings: Settings):
    """A 2 MB extract must not trip the estimator even on a tiny machine."""
    result = estimate(settings, 2.0, **probes(256.0))
    assert not any(
        "memory" in f.message.lower() and f.severity is not Severity.OK for f in result.findings
    )


def test_disk_shortfall_is_critical(settings: Settings):
    result = estimate(settings, 1000.0, **probes(64 * GB, disk_mb=100.0))
    assert result.blocking is True
    assert any("disk" in f.message for f in result.findings)


def test_unknown_extract_size_yields_note_and_no_estimate(settings: Settings):
    result = estimate(settings, None, **probes(8 * GB))
    assert result.confident is False
    assert result.estimated_ram_mb is None
    assert result.findings[0].severity is Severity.NOTE


def test_unknown_ram_suppresses_memory_findings(settings: Settings):
    result = estimate(replace(settings, algorithm=Algorithm.CH), 4100.0, **probes(None))
    assert result.blocking is False


def test_large_ch_build_gets_time_note(settings: Settings):
    result = estimate(replace(settings, algorithm=Algorithm.CH), 2000.0, **probes(256 * GB))
    assert any("can take hours" in f.message for f in result.findings)


def test_valhalla_uses_its_own_multipliers(settings: Settings):
    valhalla = replace(settings, engine=Engine.VALHALLA, profile="auto")
    result = estimate(valhalla, 1000.0, **probes(64 * GB))
    assert result.estimated_ram_mb == pytest.approx(5000.0)
    assert result.estimated_disk_mb == pytest.approx(13000.0)


def test_ch_needs_more_memory_than_mld(settings: Settings):
    mld = estimate(settings, 1000.0, **probes(256 * GB)).estimated_ram_mb
    ch = estimate(replace(settings, algorithm=Algorithm.CH), 1000.0, **probes(256 * GB))
    assert ch.estimated_ram_mb > mld


def test_enforce_raises_on_blocking(settings: Settings):
    result = estimate(replace(settings, algorithm=Algorithm.CH), 4100.0, **probes(16 * GB))
    with pytest.raises(PreflightError, match="OOM-killed"):
        enforce(result)


def test_enforce_mentions_the_override_flag(settings: Settings):
    result = estimate(replace(settings, algorithm=Algorithm.CH), 4100.0, **probes(16 * GB))
    with pytest.raises(PreflightError) as exc:
        enforce(result)
    assert "--skip-preflight" in str(exc.value)


def test_enforce_allows_override(settings: Settings):
    result = estimate(replace(settings, algorithm=Algorithm.CH), 4100.0, **probes(16 * GB))
    enforce(result, allow=True)


def test_enforce_noop_when_ok(settings: Settings):
    enforce(estimate(settings, 75.0, **probes(16 * GB)))


def test_total_memory_probe_returns_positive_or_none():
    value = total_memory_mb()
    assert value is None or value > 0


def test_free_disk_probe_handles_missing_directory(tmp_path: Path):
    assert free_disk_mb(tmp_path / "not" / "created" / "yet") is not None
