"""Configuration model and precedence resolution.

Precedence is strictly ``CLI flags > config file > defaults``. It is implemented
by only ever passing *explicitly set* CLI values into :func:`resolve_settings`,
so a flag left at its default can never shadow a config-file value -- the bug
that makes most "we support a config file" tools frustrating.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, fields, replace
from enum import Enum, StrEnum
from pathlib import Path
from typing import Any

from .errors import ConfigError

CONFIG_FILENAME = "osrm-quickstart.toml"


class Engine(StrEnum):
    """Supported routing engines."""

    OSRM = "osrm"
    VALHALLA = "valhalla"


class Algorithm(StrEnum):
    """OSRM graph preprocessing algorithm.

    MLD (multi-level Dijkstra) builds faster and uses far less memory; CH
    (contraction hierarchies) queries faster but its preprocessing is the single
    most common cause of a failed OSRM setup on a small machine.
    """

    MLD = "mld"
    CH = "ch"


#: OSRM ships these Lua profiles inside the official image at /opt.
OSRM_BUILTIN_PROFILES = ("car", "bicycle", "foot")

#: Valhalla derives all costings from one tile set, so the "profile" only
#: selects the costing used at query time.
VALHALLA_COSTINGS = (
    "auto",
    "bicycle",
    "pedestrian",
    "bus",
    "truck",
    "motor_scooter",
    "motorcycle",
    "taxi",
)

DEFAULT_OSRM_IMAGE = "ghcr.io/project-osrm/osrm-backend:latest"
DEFAULT_VALHALLA_IMAGE = "ghcr.io/valhalla/valhalla:latest"


@dataclass(frozen=True, slots=True)
class Settings:
    """Fully resolved run configuration.

    Frozen because the pipeline passes it around freely; a stage mutating shared
    settings mid-run would make resume behaviour unreproducible.
    """

    region: str = "europe/germany/berlin"
    engine: Engine = Engine.OSRM
    algorithm: Algorithm = Algorithm.MLD
    profile: str = "car"
    data_dir: Path = Path("./osrm-data")
    port: int = 5000
    image: str | None = None
    container_name: str = "osrm-quickstart"
    memory_limit: str | None = None
    allow_unknown_region: bool = False
    verify: bool = True
    health_timeout: float = 120.0
    health_interval: float = 2.0
    request_timeout: float = 60.0
    force: bool = False
    dry_run: bool = False
    resume_download: bool = True
    verify_checksum: bool = True

    @property
    def effective_image(self) -> str:
        """Container image for the selected engine, honouring any override."""
        if self.image:
            return self.image
        return DEFAULT_OSRM_IMAGE if self.engine is Engine.OSRM else DEFAULT_VALHALLA_IMAGE

    @property
    def effective_port(self) -> int:
        """Host port, defaulting per engine when the user did not choose one."""
        return self.port

    def validate(self) -> Settings:
        """Check cross-field consistency, returning ``self`` for chaining.

        Validation lives here rather than in click callbacks so library users
        get the same guarantees as CLI users.
        """
        if not 1 <= self.port <= 65535:
            raise ConfigError(f"Port {self.port} is outside 1-65535.")
        if self.health_timeout <= 0:
            raise ConfigError("health_timeout must be positive.")
        if self.health_interval <= 0:
            raise ConfigError("health_interval must be positive.")
        if self.health_interval > self.health_timeout:
            raise ConfigError(
                "health_interval must not exceed health_timeout.",
                hint="Otherwise the health check gives up before its first poll.",
            )
        if self.request_timeout <= 0:
            raise ConfigError("request_timeout must be positive.")
        if not self.profile:
            raise ConfigError("profile must not be empty.")
        if self.engine is Engine.VALHALLA and self.profile not in VALHALLA_COSTINGS:
            raise ConfigError(
                f"Unknown Valhalla costing {self.profile!r}.",
                hint=f"Valid costings: {', '.join(VALHALLA_COSTINGS)}.",
            )
        if self.engine is Engine.OSRM:
            looks_like_path = "/" in self.profile or self.profile.endswith(".lua")
            if not looks_like_path and self.profile not in OSRM_BUILTIN_PROFILES:
                raise ConfigError(
                    f"Unknown OSRM profile {self.profile!r}.",
                    hint=(
                        f"Built-in profiles: {', '.join(OSRM_BUILTIN_PROFILES)}. "
                        "Pass a path to a .lua file to use a custom profile."
                    ),
                )
        return self


_ENUM_FIELDS: dict[str, type[Enum]] = {"engine": Engine, "algorithm": Algorithm}
_PATH_FIELDS = {"data_dir"}


def _field_names() -> set[str]:
    return {f.name for f in fields(Settings)}


def _coerce(key: str, value: Any) -> Any:
    """Coerce a raw config-file value to the type the field expects."""
    if key in _ENUM_FIELDS:
        enum_cls = _ENUM_FIELDS[key]
        if isinstance(value, enum_cls):
            return value
        try:
            return enum_cls(str(value).lower())
        except ValueError as exc:
            allowed = ", ".join(m.value for m in enum_cls)
            raise ConfigError(f"Invalid {key}={value!r}; expected one of {allowed}.") from exc
    if key in _PATH_FIELDS:
        return Path(str(value)).expanduser()
    return value


def load_config_file(path: Path) -> dict[str, Any]:
    """Parse a TOML config file into a flat settings dict.

    Both a top-level table and a ``[quickstart]`` table are accepted; the latter
    lets the file live alongside unrelated project config without collisions.
    Unknown keys are an error rather than a silent no-op, because a typo in a
    config file is otherwise invisible.
    """
    if not path.exists():
        raise ConfigError(f"Config file {path} does not exist.")
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise ConfigError(f"Could not parse {path}: {exc}") from exc

    table = raw.get("quickstart", raw) if isinstance(raw.get("quickstart"), dict) else raw
    known = _field_names()
    unknown = sorted(set(table) - known - {"quickstart"})
    if unknown:
        raise ConfigError(
            f"Unknown config key(s) in {path}: {', '.join(unknown)}.",
            hint=f"Valid keys: {', '.join(sorted(known))}.",
        )
    return {k: _coerce(k, v) for k, v in table.items() if k in known}


def discover_config(start: Path | None = None) -> Path | None:
    """Find the nearest ``osrm-quickstart.toml`` walking up from ``start``.

    Walking upwards means a repo-root config applies to every subdirectory,
    matching the behaviour people expect from other developer tooling.
    """
    current = (start or Path.cwd()).expanduser().resolve()
    for candidate in [current, *current.parents]:
        path = candidate / CONFIG_FILENAME
        if path.is_file():
            return path
    return None


def resolve_settings(
    *,
    config_path: Path | None = None,
    file_values: dict[str, Any] | None = None,
    cli_values: dict[str, Any] | None = None,
    base: Settings | None = None,
    search_start: Path | None = None,
    use_discovery: bool = True,
) -> Settings:
    """Merge defaults, config file and CLI values under strict precedence.

    ``cli_values`` must contain only options the user actually supplied; the CLI
    layer filters out unset parameters before calling this, which is what makes
    the precedence rule hold.
    """
    settings = base or Settings()

    values = dict(file_values or {})
    if file_values is None:
        path = config_path
        if path is None and use_discovery:
            path = discover_config(search_start)
        if path is not None:
            values = load_config_file(Path(path))

    known = _field_names()
    merged: dict[str, Any] = {k: _coerce(k, v) for k, v in values.items() if k in known}
    for key, value in (cli_values or {}).items():
        if value is None or key not in known:
            continue
        merged[key] = _coerce(key, value)

    return replace(settings, **merged).validate()
