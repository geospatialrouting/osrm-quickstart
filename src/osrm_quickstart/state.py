"""Idempotent resume state.

A build is expensive, so ``state.json`` in the data directory records which
stages completed and under what inputs. Re-running ``run`` after a crash (or
after simply closing the laptop) then skips straight to the first incomplete
stage.

Correctness hinges on the *fingerprint*: stage completion is only reusable when
the inputs that produced it are unchanged. Switching profile, algorithm or
engine changes the fingerprint and invalidates everything, which prevents the
genuinely nasty failure of serving a bicycle graph that was labelled ``car``.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .config import Engine, Settings
from .errors import StateError

STATE_FILENAME = "state.json"

#: Bumped when the on-disk shape changes incompatibly.
STATE_VERSION = 1


def fingerprint(settings: Settings, region_path: str, pbf_md5: str | None = None) -> str:
    """Return a short hash of every input that affects build artefacts.

    The PBF checksum is included when known so a refreshed Geofabrik extract
    invalidates a stale graph automatically.
    """
    parts = [
        region_path,
        settings.engine.value,
        settings.algorithm.value if settings.engine is Engine.OSRM else "-",
        settings.profile,
        pbf_md5 or "-",
    ]
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:16]


@dataclass(slots=True)
class StageRecord:
    """When a stage completed and how long it took."""

    stage: str
    completed_at: float
    duration_s: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        """Serialise for ``state.json``."""
        return asdict(self)


@dataclass(slots=True)
class BuildState:
    """The persisted state of a data directory.

    Not a general cache: it is scoped to exactly one data directory and one
    fingerprint at a time, because a data directory holds exactly one graph.
    """

    version: int = STATE_VERSION
    fingerprint: str = ""
    region: str = ""
    engine: str = ""
    algorithm: str = ""
    profile: str = ""
    pbf_md5: str | None = None
    stages: dict[str, StageRecord] = field(default_factory=dict)
    updated_at: float = 0.0

    def is_complete(self, stage: str) -> bool:
        """Whether ``stage`` already finished for the current fingerprint."""
        return stage in self.stages

    def mark(self, stage: str, duration_s: float = 0.0) -> None:
        """Record ``stage`` as complete."""
        self.stages[stage] = StageRecord(
            stage=stage, completed_at=time.time(), duration_s=duration_s
        )
        self.updated_at = time.time()

    def clear(self) -> None:
        """Forget all stage completions, keeping identity fields."""
        self.stages.clear()
        self.updated_at = time.time()

    def matches(self, expected: str) -> bool:
        """Whether the recorded fingerprint equals ``expected``."""
        return bool(self.fingerprint) and self.fingerprint == expected

    def to_json(self) -> dict[str, Any]:
        """Serialise the whole state."""
        return {
            "version": self.version,
            "fingerprint": self.fingerprint,
            "region": self.region,
            "engine": self.engine,
            "algorithm": self.algorithm,
            "profile": self.profile,
            "pbf_md5": self.pbf_md5,
            "updated_at": self.updated_at,
            "stages": {k: v.as_dict() for k, v in sorted(self.stages.items())},
        }


def state_path(data_dir: Path) -> Path:
    """Location of the state file for a data directory."""
    return Path(data_dir) / STATE_FILENAME


def load_state(data_dir: Path) -> BuildState:
    """Read ``state.json``, returning a fresh state when absent.

    A malformed file is an error rather than a silent reset: silently discarding
    state would trigger a surprise multi-hour rebuild, and the user deserves to
    know their data directory was tampered with.
    """
    path = state_path(data_dir)
    if not path.exists():
        return BuildState()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
        raise StateError(
            f"Could not read {path}: {exc}",
            hint="Delete the file (or run 'clean') to start from a fresh state.",
        ) from exc
    if not isinstance(raw, dict):
        raise StateError(f"{path} does not contain a JSON object.")
    if raw.get("version") != STATE_VERSION:
        # A version bump means we cannot trust the stage records; start over
        # rather than risk skipping a stage whose semantics changed.
        return BuildState()

    stages: dict[str, StageRecord] = {}
    for name, entry in (raw.get("stages") or {}).items():
        if isinstance(entry, dict):
            stages[name] = StageRecord(
                stage=str(entry.get("stage", name)),
                completed_at=float(entry.get("completed_at", 0.0)),
                duration_s=float(entry.get("duration_s", 0.0)),
            )
    return BuildState(
        version=STATE_VERSION,
        fingerprint=str(raw.get("fingerprint", "")),
        region=str(raw.get("region", "")),
        engine=str(raw.get("engine", "")),
        algorithm=str(raw.get("algorithm", "")),
        profile=str(raw.get("profile", "")),
        pbf_md5=raw.get("pbf_md5"),
        stages=stages,
        updated_at=float(raw.get("updated_at", 0.0)),
    )


def save_state(data_dir: Path, state: BuildState) -> Path:
    """Atomically write ``state.json``.

    Written via a temp file and ``os.replace`` so a crash mid-write cannot leave
    a half-serialised state that would fail to load on the next run.
    """
    directory = Path(data_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = state_path(directory)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state.to_json(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def prepare_state(
    data_dir: Path,
    settings: Settings,
    region_path: str,
    *,
    pbf_md5: str | None = None,
    force: bool = False,
) -> BuildState:
    """Load state and reconcile it with the current inputs.

    Returns a state whose stage records may be trusted: either the fingerprint
    matched, or the records were cleared because something material changed.
    """
    expected = fingerprint(settings, region_path, pbf_md5)
    state = load_state(data_dir)
    if force or not state.matches(expected):
        state.clear()
    state.version = STATE_VERSION
    state.fingerprint = expected
    state.region = region_path
    state.engine = settings.engine.value
    state.algorithm = settings.algorithm.value if settings.engine is Engine.OSRM else ""
    state.profile = settings.profile
    state.pbf_md5 = pbf_md5
    return state
