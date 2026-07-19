"""Plan construction: stage sets, argv order, mounts, ports, profiles."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from osrm_quickstart.config import Algorithm, Engine, Settings
from osrm_quickstart.errors import ConfigError
from osrm_quickstart.plan import (
    CONTAINER_DATA,
    OSRM_PORT,
    VALHALLA_PORT,
    build_plan,
    describe,
    osrm_profile_arg,
)
from osrm_quickstart.regions import resolve
from osrm_quickstart.runner import ContainerCommand, Mount, PortBinding


def plan_for(settings: Settings, region_path: str = "europe/germany/berlin"):
    return build_plan(settings, resolve(region_path))


# -- OSRM stage sets ---------------------------------------------------------


def test_mld_stage_order(settings: Settings):
    plan = plan_for(settings)
    assert plan.stages == ("extract", "partition", "customize", "serve")


def test_ch_stage_order(settings: Settings):
    plan = plan_for(replace(settings, algorithm=Algorithm.CH))
    assert plan.stages == ("extract", "contract", "serve")


def test_ch_never_emits_mld_stages(settings: Settings):
    plan = plan_for(replace(settings, algorithm=Algorithm.CH))
    joined = " ".join(plan.shell_script().split())
    assert "osrm-partition" not in joined
    assert "osrm-customize" not in joined


def test_mld_never_emits_contract(settings: Settings):
    joined = plan_for(settings).shell_script()
    assert "osrm-contract" not in joined


def test_serve_passes_matching_algorithm_flag(settings: Settings):
    for algorithm in (Algorithm.MLD, Algorithm.CH):
        plan = plan_for(replace(settings, algorithm=algorithm))
        assert ["--algorithm", algorithm.value] == list(plan.serve.args[1:3])


# -- argv rendering ----------------------------------------------------------


def test_extract_argv_shape(settings: Settings, data_dir: Path):
    plan = plan_for(settings)
    argv = plan.build[0].to_argv()
    assert argv[:3] == ["docker", "run", "--rm"]
    assert "-v" in argv
    assert f"{data_dir.resolve()}:{CONTAINER_DATA}" in argv
    assert argv[-3:] == [
        "-p",
        "/opt/car.lua",
        f"{CONTAINER_DATA}/berlin-latest.osm.pbf",
    ]


def test_serve_argv_detaches_names_and_publishes(settings: Settings):
    plan = plan_for(replace(settings, port=6001, container_name="rt"))
    argv = plan.serve.to_argv()
    assert argv[:3] == ["docker", "run", "-d"]
    assert "--rm" not in argv
    assert argv[3:5] == ["--name", "rt"]
    assert f"6001:{OSRM_PORT}" in argv
    assert plan.base_url == "http://localhost:6001"


def test_memory_limit_is_applied_to_every_stage(settings: Settings):
    plan = plan_for(replace(settings, memory_limit="12g"))
    for command in plan.commands:
        argv = command.to_argv()
        assert argv[argv.index("--memory") : argv.index("--memory") + 2] == ["--memory", "12g"]


def test_no_memory_flag_when_unset(settings: Settings):
    assert all("--memory" not in c.to_argv() for c in plan_for(settings).commands)


def test_image_override_used_everywhere(settings: Settings):
    plan = plan_for(replace(settings, image="local/osrm:dev"))
    assert all(c.image == "local/osrm:dev" for c in plan.commands)


def test_mount_paths_are_absolute(settings: Settings, tmp_path: Path):
    relative = replace(settings, data_dir=Path("./relative-data"))
    plan = build_plan(relative, resolve("europe/monaco"))
    mount_arg = plan.build[0].mounts[0].to_arg()
    assert mount_arg.startswith("/")


def test_shell_rendering_is_quoted():
    command = ContainerCommand(
        stage="x",
        description="d",
        image="img",
        args=["sh", "-c", "echo hello world"],
        mounts=(Mount(host=Path("/tmp"), container="/data"),),
    )
    assert "'echo hello world'" in command.to_shell()


def test_env_vars_render_sorted():
    command = ContainerCommand(stage="x", description="d", image="img", env={"B": "2", "A": "1"})
    argv = command.to_argv()
    assert argv[argv.index("-e") : argv.index("-e") + 4] == ["-e", "A=1", "-e", "B=2"]


def test_readonly_mount_suffix():
    mount = Mount(host=Path("/tmp"), container="/data", read_only=True)
    assert mount.to_arg().endswith(":/data:ro")


def test_port_binding_arg():
    assert PortBinding(host=8080, container=5000).to_arg() == "8080:5000"


# -- profiles ----------------------------------------------------------------


@pytest.mark.parametrize("profile", ["car", "bicycle", "foot"])
def test_builtin_profiles_map_into_image(profile):
    assert osrm_profile_arg(profile) == f"/opt/{profile}.lua"


def test_custom_lua_profile_resolved_through_mount():
    assert osrm_profile_arg("profiles/traffic-car.lua") == f"{CONTAINER_DATA}/traffic-car.lua"


def test_custom_profile_appears_in_extract_command(settings: Settings):
    plan = plan_for(replace(settings, profile="my-car.lua"))
    assert f"{CONTAINER_DATA}/my-car.lua" in plan.build[0].args


# -- Valhalla ----------------------------------------------------------------


def valhalla_settings(settings: Settings) -> Settings:
    return replace(settings, engine=Engine.VALHALLA, profile="auto", port=8002).validate()


def test_valhalla_stage_order(settings: Settings):
    plan = plan_for(valhalla_settings(settings))
    assert plan.stages == ("config", "tiles", "serve")


def test_valhalla_config_stage_writes_into_mount(settings: Settings):
    plan = plan_for(valhalla_settings(settings))
    script = plan.build[0].args[-1]
    assert "valhalla_build_config" in script
    assert f"> {CONTAINER_DATA}/valhalla.json" in script
    assert plan.build[0].entrypoint == ""


def test_valhalla_tiles_stage_uses_pbf_and_config(settings: Settings):
    plan = plan_for(valhalla_settings(settings))
    assert plan.build[1].args == [
        "valhalla_build_tiles",
        "-c",
        f"{CONTAINER_DATA}/valhalla.json",
        f"{CONTAINER_DATA}/berlin-latest.osm.pbf",
    ]


def test_valhalla_serve_publishes_8002(settings: Settings):
    plan = plan_for(valhalla_settings(settings))
    assert plan.container_port == VALHALLA_PORT
    assert f"8002:{VALHALLA_PORT}" in plan.serve.to_argv()
    assert plan.serve.args == ["valhalla_service", f"{CONTAINER_DATA}/valhalla.json", "1"]


def test_valhalla_uses_valhalla_image_by_default(settings: Settings):
    plan = plan_for(valhalla_settings(settings))
    assert "valhalla" in plan.serve.image


def test_unsupported_engine_rejected(settings: Settings):
    broken = replace(settings)
    object.__setattr__(broken, "engine", "sharpshooter")
    with pytest.raises(ConfigError, match="Unsupported engine"):
        build_plan(broken, resolve("europe/monaco"))


# -- plan helpers ------------------------------------------------------------


def test_shell_script_is_runnable_shape(settings: Settings):
    script = plan_for(settings).shell_script()
    assert script.startswith("#!/usr/bin/env bash\nset -euo pipefail")
    assert script.count("docker run") == 4
    assert script.endswith("\n")


def test_describe_prefixes_stage_names(settings: Settings):
    lines = describe(plan_for(settings).commands)
    assert lines[0].startswith("extract: docker run")


def test_pbf_path_is_inside_data_dir(settings: Settings, data_dir: Path):
    plan = plan_for(settings)
    assert plan.pbf_path == data_dir.resolve() / "berlin-latest.osm.pbf"
