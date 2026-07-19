"""Container pipeline planning.

A :class:`Plan` is a pure value: given settings and a resolved region it
describes every container invocation needed to turn a ``.osm.pbf`` into a
running routing endpoint. Nothing here touches Docker, the network or the
filesystem, so the whole of the interesting behaviour -- flag order, mount
paths, MLD vs CH stage sets, Valhalla's config/tiles/serve sequence -- is
testable in milliseconds.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .config import Algorithm, Engine, Settings
from .errors import ConfigError
from .regions import ResolvedRegion
from .runner import ContainerCommand, Mount, PortBinding

#: Where the data directory is mounted inside every container.
CONTAINER_DATA = "/data"

#: OSRM's official image ships its Lua profiles under /opt.
OSRM_PROFILE_DIR = "/opt"

#: Valhalla's default HTTP port inside the container.
VALHALLA_PORT = 8002

#: OSRM's default HTTP port inside the container.
OSRM_PORT = 5000


@dataclass(frozen=True, slots=True)
class Plan:
    """An ordered container pipeline plus the paths it operates on.

    ``build`` and ``serve`` are kept separate so ``build`` can run to completion
    and exit while ``serve`` detaches, and so ``osrm-quickstart serve`` can be
    invoked on a previously built graph without replanning the build.
    """

    engine: Engine
    region: ResolvedRegion
    data_dir: Path
    pbf_path: Path
    build: tuple[ContainerCommand, ...]
    serve: ContainerCommand
    host_port: int
    container_port: int

    @property
    def commands(self) -> tuple[ContainerCommand, ...]:
        """Every command in execution order, build then serve."""
        return (*self.build, self.serve)

    @property
    def stages(self) -> tuple[str, ...]:
        """Stage names in execution order."""
        return tuple(c.stage for c in self.commands)

    @property
    def base_url(self) -> str:
        """Base URL the served endpoint will listen on."""
        return f"http://localhost:{self.host_port}"

    def shell_script(self) -> str:
        """Render the plan as an annotated, copy-pasteable shell script."""
        lines = ["#!/usr/bin/env bash", "set -euo pipefail", ""]
        for command in self.commands:
            lines.append(f"# {command.description}")
            lines.append(command.to_shell())
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"


def _container_path(name: str) -> str:
    """Join a filename onto the in-container data mount."""
    return f"{CONTAINER_DATA}/{name}"


def osrm_profile_arg(profile: str) -> str:
    """Return the ``-p`` argument for an OSRM profile.

    Built-in names map to the Lua files inside the image; anything containing a
    slash or ending in ``.lua`` is treated as a user-supplied profile that has
    been placed in the data directory, and is addressed through the mount.
    """
    if profile.endswith(".lua") or "/" in profile:
        return _container_path(Path(profile).name)
    return f"{OSRM_PROFILE_DIR}/{profile}.lua"


def _osrm_build_stages(settings: Settings, base: str, mount: Mount) -> tuple[ContainerCommand, ...]:
    """Build the OSRM preprocessing chain for the selected algorithm.

    MLD needs ``partition`` then ``customize``; CH needs ``contract``. Emitting
    the wrong pair is the classic OSRM mistake -- ``osrm-routed`` then refuses to
    start with a message about missing datasources -- so the two chains are kept
    explicitly separate rather than parameterised into one fuzzy list.
    """
    image = settings.effective_image
    pbf = _container_path(base + "-latest.osm.pbf")
    osrm = _container_path(base + "-latest.osrm")
    memory = settings.memory_limit

    extract = ContainerCommand(
        stage="extract",
        description=f"Extract the road network using the {settings.profile} profile",
        image=image,
        args=["osrm-extract", "-p", osrm_profile_arg(settings.profile), pbf],
        mounts=(mount,),
        memory=memory,
    )

    if settings.algorithm is Algorithm.MLD:
        return (
            extract,
            ContainerCommand(
                stage="partition",
                description="Partition the graph into multi-level cells (MLD)",
                image=image,
                args=["osrm-partition", osrm],
                mounts=(mount,),
                memory=memory,
            ),
            ContainerCommand(
                stage="customize",
                description="Customize cell weights (MLD)",
                image=image,
                args=["osrm-customize", osrm],
                mounts=(mount,),
                memory=memory,
            ),
        )

    return (
        extract,
        ContainerCommand(
            stage="contract",
            description="Build contraction hierarchies (CH)",
            image=image,
            args=["osrm-contract", osrm],
            mounts=(mount,),
            memory=memory,
        ),
    )


def _osrm_plan(settings: Settings, region: ResolvedRegion, data_dir: Path) -> Plan:
    """Assemble the full OSRM plan."""
    base = region.slug
    mount = Mount(host=data_dir, container=CONTAINER_DATA)
    osrm = _container_path(base + "-latest.osrm")

    serve = ContainerCommand(
        stage="serve",
        description=f"Serve the graph with osrm-routed ({settings.algorithm.value.upper()})",
        image=settings.effective_image,
        args=[
            "osrm-routed",
            "--algorithm",
            settings.algorithm.value,
            "--port",
            str(OSRM_PORT),
            osrm,
        ],
        mounts=(mount,),
        ports=(PortBinding(host=settings.port, container=OSRM_PORT),),
        memory=settings.memory_limit,
        detach=True,
        name=settings.container_name,
        remove=False,
    )

    return Plan(
        engine=Engine.OSRM,
        region=region,
        data_dir=data_dir,
        pbf_path=data_dir / region.filename,
        build=_osrm_build_stages(settings, base, mount),
        serve=serve,
        host_port=settings.port,
        container_port=OSRM_PORT,
    )


def _valhalla_plan(settings: Settings, region: ResolvedRegion, data_dir: Path) -> Plan:
    """Assemble the full Valhalla plan.

    Valhalla's pipeline is config-then-tiles-then-serve. The config is generated
    into the mounted data directory so that a rebuild reuses the same tile
    layout and so operators can hand-edit it between stages -- the main reason
    anyone chooses Valhalla over OSRM in the first place.
    """
    image = settings.effective_image
    mount = Mount(host=data_dir, container=CONTAINER_DATA)
    pbf = _container_path(region.filename)
    config = _container_path("valhalla.json")
    tile_dir = _container_path("valhalla_tiles")
    tile_extract = _container_path("valhalla_tiles.tar")

    build = (
        ContainerCommand(
            stage="config",
            description="Generate valhalla.json",
            image=image,
            args=[
                "sh",
                "-c",
                " ".join(
                    [
                        "valhalla_build_config",
                        f"--mjolnir-tile-dir {tile_dir}",
                        f"--mjolnir-tile-extract {tile_extract}",
                        f"--mjolnir-timezone {tile_dir}/timezones.sqlite",
                        f"--mjolnir-admin {tile_dir}/admins.sqlite",
                        f"> {config}",
                    ]
                ),
            ],
            mounts=(mount,),
            entrypoint="",
            memory=settings.memory_limit,
        ),
        ContainerCommand(
            stage="tiles",
            description="Build routing tiles from the extract",
            image=image,
            args=["valhalla_build_tiles", "-c", config, pbf],
            mounts=(mount,),
            memory=settings.memory_limit,
        ),
    )

    serve = ContainerCommand(
        stage="serve",
        description="Serve the tiles with valhalla_service",
        image=image,
        args=["valhalla_service", config, "1"],
        mounts=(mount,),
        ports=(PortBinding(host=settings.port, container=VALHALLA_PORT),),
        memory=settings.memory_limit,
        detach=True,
        name=settings.container_name,
        remove=False,
    )

    return Plan(
        engine=Engine.VALHALLA,
        region=region,
        data_dir=data_dir,
        pbf_path=data_dir / region.filename,
        build=build,
        serve=serve,
        host_port=settings.port,
        container_port=VALHALLA_PORT,
    )


def build_plan(settings: Settings, region: ResolvedRegion) -> Plan:
    """Construct the container pipeline for ``settings`` and ``region``.

    The data directory is resolved to an absolute path here because every mount
    in the plan derives from it and Docker will not accept a relative source.
    """
    data_dir = Path(settings.data_dir).expanduser().resolve()
    if settings.engine is Engine.OSRM:
        return _osrm_plan(settings, region, data_dir)
    if settings.engine is Engine.VALHALLA:
        return _valhalla_plan(settings, region, data_dir)
    raise ConfigError(f"Unsupported engine {settings.engine!r}.")


def describe(commands: Sequence[ContainerCommand]) -> list[str]:
    """Return ``stage: shell command`` lines for display."""
    return [f"{c.stage}: {c.to_shell()}" for c in commands]
