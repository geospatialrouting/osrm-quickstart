"""Config precedence, validation and file parsing."""

from __future__ import annotations

from pathlib import Path

import pytest

from osrm_quickstart.config import (
    Algorithm,
    Engine,
    Settings,
    discover_config,
    load_config_file,
    resolve_settings,
)
from osrm_quickstart.errors import ConfigError


def write_config(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    return path


# -- precedence --------------------------------------------------------------


def test_defaults_apply_when_nothing_supplied():
    settings = resolve_settings(file_values={}, cli_values={})
    assert settings.engine is Engine.OSRM
    assert settings.algorithm is Algorithm.MLD
    assert settings.port == 5000


def test_config_file_overrides_defaults(tmp_path: Path):
    config = write_config(
        tmp_path / "osrm-quickstart.toml", 'region = "europe/monaco"\nport = 5100\n'
    )
    settings = resolve_settings(config_path=config, cli_values={})
    assert settings.region == "europe/monaco"
    assert settings.port == 5100


def test_cli_overrides_config_file(tmp_path: Path):
    config = write_config(
        tmp_path / "osrm-quickstart.toml", 'region = "europe/monaco"\nport = 5100\n'
    )
    settings = resolve_settings(config_path=config, cli_values={"port": 6000})
    assert settings.region == "europe/monaco"
    assert settings.port == 6000


def test_cli_none_values_do_not_shadow_config(tmp_path: Path):
    config = write_config(tmp_path / "osrm-quickstart.toml", "port = 5100\n")
    settings = resolve_settings(config_path=config, cli_values={"port": None, "profile": None})
    assert settings.port == 5100
    assert settings.profile == "car"


def test_quickstart_table_is_supported(tmp_path: Path):
    config = write_config(
        tmp_path / "osrm-quickstart.toml",
        '[quickstart]\nengine = "valhalla"\nprofile = "bicycle"\n',
    )
    settings = resolve_settings(config_path=config, cli_values={})
    assert settings.engine is Engine.VALHALLA
    assert settings.profile == "bicycle"


def test_enum_strings_are_coerced_from_file(tmp_path: Path):
    config = write_config(tmp_path / "osrm-quickstart.toml", 'algorithm = "CH"\n')
    assert resolve_settings(config_path=config, cli_values={}).algorithm is Algorithm.CH


def test_data_dir_from_file_becomes_path(tmp_path: Path):
    config = write_config(tmp_path / "osrm-quickstart.toml", 'data_dir = "./graphs"\n')
    assert resolve_settings(config_path=config, cli_values={}).data_dir == Path("./graphs")


def test_base_settings_are_respected():
    base = Settings(container_name="custom")
    settings = resolve_settings(base=base, file_values={}, cli_values={"port": 5200})
    assert settings.container_name == "custom"
    assert settings.port == 5200


# -- file errors -------------------------------------------------------------


def test_missing_config_file_is_an_error(tmp_path: Path):
    with pytest.raises(ConfigError, match="does not exist"):
        load_config_file(tmp_path / "nope.toml")


def test_malformed_toml_is_an_error(tmp_path: Path):
    config = write_config(tmp_path / "osrm-quickstart.toml", "region = [unclosed\n")
    with pytest.raises(ConfigError, match="Could not parse"):
        load_config_file(config)


def test_unknown_key_is_rejected(tmp_path: Path):
    config = write_config(tmp_path / "osrm-quickstart.toml", 'regoin = "europe/monaco"\n')
    with pytest.raises(ConfigError, match="Unknown config key"):
        load_config_file(config)


def test_invalid_enum_value_is_rejected(tmp_path: Path):
    config = write_config(tmp_path / "osrm-quickstart.toml", 'engine = "graphhopper"\n')
    with pytest.raises(ConfigError, match="Invalid engine"):
        resolve_settings(config_path=config, cli_values={})


# -- discovery ---------------------------------------------------------------


def test_discovery_walks_upwards(tmp_path: Path):
    write_config(tmp_path / "osrm-quickstart.toml", "port = 5300\n")
    nested = tmp_path / "a" / "b"
    nested.mkdir(parents=True)
    assert discover_config(nested) == tmp_path / "osrm-quickstart.toml"


def test_discovery_returns_none_when_absent(tmp_path: Path):
    assert discover_config(tmp_path) is None


def test_resolve_uses_discovery(tmp_path: Path):
    write_config(tmp_path / "osrm-quickstart.toml", "port = 5400\n")
    settings = resolve_settings(cli_values={}, search_start=tmp_path)
    assert settings.port == 5400


def test_discovery_can_be_disabled(tmp_path: Path):
    write_config(tmp_path / "osrm-quickstart.toml", "port = 5400\n")
    settings = resolve_settings(cli_values={}, search_start=tmp_path, use_discovery=False)
    assert settings.port == 5000


# -- validation --------------------------------------------------------------


@pytest.mark.parametrize("port", [0, -1, 70000])
def test_invalid_port_rejected(port):
    with pytest.raises(ConfigError, match="outside 1-65535"):
        Settings(port=port).validate()


def test_interval_larger_than_timeout_rejected():
    with pytest.raises(ConfigError, match="health_interval must not exceed"):
        Settings(health_timeout=5.0, health_interval=10.0).validate()


@pytest.mark.parametrize("field", ["health_timeout", "health_interval", "request_timeout"])
def test_non_positive_timings_rejected(field):
    with pytest.raises(ConfigError, match="must be positive"):
        Settings(**{field: 0.0}).validate()


def test_unknown_osrm_profile_rejected():
    with pytest.raises(ConfigError, match="Unknown OSRM profile"):
        Settings(profile="hovercraft").validate()


def test_custom_lua_profile_accepted():
    assert Settings(profile="profiles/traffic.lua").validate().profile.endswith(".lua")


def test_unknown_valhalla_costing_rejected():
    with pytest.raises(ConfigError, match="Unknown Valhalla costing"):
        Settings(engine=Engine.VALHALLA, profile="car").validate()


def test_valhalla_costing_accepted():
    assert Settings(engine=Engine.VALHALLA, profile="truck").validate().profile == "truck"


def test_empty_profile_rejected():
    with pytest.raises(ConfigError, match="profile must not be empty"):
        Settings(profile="").validate()


def test_effective_image_defaults_per_engine():
    assert "osrm" in Settings().effective_image
    assert "valhalla" in Settings(engine=Engine.VALHALLA, profile="auto").effective_image


def test_effective_image_honours_override():
    assert Settings(image="me/osrm:1").effective_image == "me/osrm:1"


def test_settings_are_immutable():
    settings = Settings()
    with pytest.raises((AttributeError, TypeError)):
        settings.port = 1234  # type: ignore[misc]
