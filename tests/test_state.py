"""Resume state: fingerprinting, persistence, invalidation and --force."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from osrm_quickstart.config import Algorithm, Engine, Settings
from osrm_quickstart.errors import StateError
from osrm_quickstart.state import (
    STATE_FILENAME,
    BuildState,
    fingerprint,
    load_state,
    prepare_state,
    save_state,
)


def test_fingerprint_is_stable(settings: Settings):
    assert fingerprint(settings, "europe/germany/berlin") == fingerprint(
        settings, "europe/germany/berlin"
    )


@pytest.mark.parametrize(
    "change",
    [
        {"algorithm": Algorithm.CH},
        {"profile": "bicycle"},
        {"engine": Engine.VALHALLA, "profile": "auto"},
    ],
)
def test_fingerprint_changes_with_build_inputs(settings: Settings, change):
    base = fingerprint(settings, "europe/germany/berlin")
    assert fingerprint(replace(settings, **change), "europe/germany/berlin") != base


def test_fingerprint_changes_with_region(settings: Settings):
    assert fingerprint(settings, "europe/monaco") != fingerprint(settings, "europe/germany/berlin")


def test_fingerprint_changes_with_pbf_checksum(settings: Settings):
    a = fingerprint(settings, "europe/monaco", "aaa")
    b = fingerprint(settings, "europe/monaco", "bbb")
    assert a != b


def test_algorithm_ignored_for_valhalla_fingerprint(settings: Settings):
    valhalla = replace(settings, engine=Engine.VALHALLA, profile="auto")
    mld = fingerprint(valhalla, "europe/monaco")
    ch = fingerprint(replace(valhalla, algorithm=Algorithm.CH), "europe/monaco")
    assert mld == ch


def test_load_missing_state_returns_empty(data_dir: Path):
    assert load_state(data_dir).stages == {}


def test_save_then_load_roundtrip(data_dir: Path):
    state = BuildState(fingerprint="abc", region="europe/monaco")
    state.mark("extract", duration_s=12.5)
    save_state(data_dir, state)
    loaded = load_state(data_dir)
    assert loaded.fingerprint == "abc"
    assert loaded.is_complete("extract")
    assert loaded.stages["extract"].duration_s == 12.5


def test_saved_file_is_readable_json(data_dir: Path):
    state = BuildState(fingerprint="abc")
    state.mark("extract")
    path = save_state(data_dir, state)
    assert path.name == STATE_FILENAME
    assert json.loads(path.read_text())["fingerprint"] == "abc"


def test_no_temp_file_left_behind(data_dir: Path):
    save_state(data_dir, BuildState(fingerprint="abc"))
    assert list(data_dir.glob("*.tmp")) == []


def test_corrupt_state_raises_with_recovery_hint(data_dir: Path):
    (data_dir / STATE_FILENAME).write_text("{not json", encoding="utf-8")
    with pytest.raises(StateError, match="Could not read"):
        load_state(data_dir)


def test_non_object_state_rejected(data_dir: Path):
    (data_dir / STATE_FILENAME).write_text("[1,2,3]", encoding="utf-8")
    with pytest.raises(StateError, match="JSON object"):
        load_state(data_dir)


def test_future_version_resets_silently(data_dir: Path):
    (data_dir / STATE_FILENAME).write_text(
        json.dumps({"version": 999, "stages": {"extract": {}}}), encoding="utf-8"
    )
    assert load_state(data_dir).stages == {}


def test_prepare_keeps_stages_when_fingerprint_matches(data_dir: Path, settings: Settings):
    first = prepare_state(data_dir, settings, "europe/germany/berlin")
    first.mark("extract")
    save_state(data_dir, first)
    second = prepare_state(data_dir, settings, "europe/germany/berlin")
    assert second.is_complete("extract")


def test_prepare_clears_stages_when_algorithm_changes(data_dir: Path, settings: Settings):
    first = prepare_state(data_dir, settings, "europe/germany/berlin")
    first.mark("extract")
    save_state(data_dir, first)
    changed = prepare_state(
        data_dir, replace(settings, algorithm=Algorithm.CH), "europe/germany/berlin"
    )
    assert changed.stages == {}


def test_prepare_clears_stages_when_pbf_checksum_changes(data_dir: Path, settings: Settings):
    first = prepare_state(data_dir, settings, "europe/germany/berlin", pbf_md5="old")
    first.mark("extract")
    save_state(data_dir, first)
    refreshed = prepare_state(data_dir, settings, "europe/germany/berlin", pbf_md5="new")
    assert refreshed.stages == {}


def test_force_clears_stages(data_dir: Path, settings: Settings):
    first = prepare_state(data_dir, settings, "europe/germany/berlin")
    first.mark("extract")
    save_state(data_dir, first)
    forced = prepare_state(data_dir, settings, "europe/germany/berlin", force=True)
    assert forced.stages == {}


def test_prepare_records_identity_fields(data_dir: Path, settings: Settings):
    state = prepare_state(data_dir, settings, "europe/germany/berlin", pbf_md5="d")
    assert state.region == "europe/germany/berlin"
    assert state.engine == "osrm"
    assert state.algorithm == "mld"
    assert state.pbf_md5 == "d"


def test_clear_keeps_identity(data_dir: Path, settings: Settings):
    state = prepare_state(data_dir, settings, "europe/germany/berlin")
    state.mark("extract")
    state.clear()
    assert state.stages == {}
    assert state.region == "europe/germany/berlin"


def test_matches_rejects_empty_fingerprint():
    assert BuildState().matches("") is False
