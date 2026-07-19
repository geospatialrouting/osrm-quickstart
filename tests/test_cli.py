"""CLI wiring: exit codes, dry-run output, precedence through click."""

from __future__ import annotations

from pathlib import Path

from click.testing import CliRunner

from osrm_quickstart.cli import cli, main


def invoke(*args: str):
    return CliRunner().invoke(cli, list(args), catch_exceptions=False)


def test_help_lists_every_command():
    result = invoke("--help")
    for name in ("run", "download", "build", "serve", "verify", "regions", "clean", "status"):
        assert name in result.output


def test_version_flag():
    assert "osrm-quickstart" in invoke("--version").output


def test_regions_search_finds_berlin():
    result = invoke("regions", "--search", "berlin")
    assert result.exit_code == 0
    assert "europe/germany/berlin" in result.output


def test_regions_search_miss_is_explained():
    result = invoke("regions", "--search", "atlantis")
    assert "No catalogued region" in result.output
    assert "--allow-unknown-region" in result.output


def test_regions_limit_is_applied():
    result = invoke("regions", "--search", "europe", "--limit", "3")
    assert "3 region(s)" in result.output


def test_dry_run_prints_the_full_pipeline(tmp_path: Path):
    result = invoke("run", "--region", "europe/monaco", "--data-dir", str(tmp_path), "--dry-run")
    assert result.exit_code == 0
    assert "osrm-extract" in result.output
    assert "osrm-partition" in result.output
    assert "osrm-customize" in result.output
    assert "osrm-routed" in result.output


def test_dry_run_ch_omits_mld_stages(tmp_path: Path):
    result = invoke(
        "run",
        "--region",
        "europe/monaco",
        "--data-dir",
        str(tmp_path),
        "--algorithm",
        "ch",
        "--dry-run",
    )
    assert "osrm-contract" in result.output
    assert "osrm-partition" not in result.output


def test_dry_run_build_only(tmp_path: Path):
    result = invoke("build", "--region", "europe/monaco", "--data-dir", str(tmp_path), "--dry-run")
    assert "osrm-extract" in result.output
    assert "osrm-routed" not in result.output


def test_dry_run_download_shows_urls(tmp_path: Path):
    result = invoke(
        "download", "--region", "europe/monaco", "--data-dir", str(tmp_path), "--dry-run"
    )
    assert "monaco-latest.osm.pbf" in result.output
    assert ".md5" in result.output


def test_cli_flag_beats_config_file(tmp_path: Path):
    (tmp_path / "osrm-quickstart.toml").write_text("port = 5100\n", encoding="utf-8")
    result = invoke(
        "run",
        "--region",
        "europe/monaco",
        "--data-dir",
        str(tmp_path),
        "--config",
        str(tmp_path / "osrm-quickstart.toml"),
        "--port",
        "7001",
        "--dry-run",
    )
    assert "7001:5000" in result.output.replace("\n", "")


def test_config_file_applies_when_no_flag(tmp_path: Path):
    (tmp_path / "osrm-quickstart.toml").write_text(
        'port = 5123\nalgorithm = "ch"\n', encoding="utf-8"
    )
    result = invoke(
        "run",
        "--region",
        "europe/monaco",
        "--data-dir",
        str(tmp_path),
        "--config",
        str(tmp_path / "osrm-quickstart.toml"),
        "--dry-run",
    )
    assert "osrm-contract" in result.output
    assert "5123:5000" in result.output.replace("\n", "")


def test_unknown_region_exits_with_region_code(tmp_path: Path):
    code = main(
        ["run", "--region", "europe/germany/berlyn", "--data-dir", str(tmp_path), "--dry-run"]
    )
    assert code == 3


def test_invalid_port_exits_with_config_code(tmp_path: Path):
    assert main(["run", "--port", "0", "--data-dir", str(tmp_path), "--dry-run"]) == 2


def test_mismatched_from_to_is_rejected(tmp_path: Path):
    code = main(
        [
            "run",
            "--region",
            "europe/monaco",
            "--data-dir",
            str(tmp_path),
            "--from",
            "1,2",
            "--dry-run",
        ]
    )
    assert code == 1


def test_status_on_empty_directory(tmp_path: Path):
    result = invoke("status", "--data-dir", str(tmp_path))
    assert "No completed stages" in result.output


def test_clean_requires_confirmation(tmp_path: Path):
    (tmp_path / "berlin-latest.osrm").write_bytes(b"x")
    result = CliRunner().invoke(cli, ["clean", "--data-dir", str(tmp_path)], input="n\n")
    assert "Aborted" in result.output
    assert (tmp_path / "berlin-latest.osrm").exists()


def test_clean_with_yes_removes_files(tmp_path: Path):
    (tmp_path / "berlin-latest.osrm").write_bytes(b"x")
    result = invoke("clean", "--data-dir", str(tmp_path), "--yes")
    assert "Removed 1 item" in result.output


def test_clean_keep_extract(tmp_path: Path):
    (tmp_path / "berlin-latest.osm.pbf").write_bytes(b"x")
    (tmp_path / "berlin-latest.osrm").write_bytes(b"y")
    invoke("clean", "--data-dir", str(tmp_path), "--yes", "--keep-extract")
    assert (tmp_path / "berlin-latest.osm.pbf").exists()
    assert not (tmp_path / "berlin-latest.osrm").exists()


def test_clean_missing_directory_is_a_noop(tmp_path: Path):
    result = invoke("clean", "--data-dir", str(tmp_path / "absent"), "--yes")
    assert "nothing to do" in result.output


def test_main_returns_zero_on_success():
    assert main(["regions", "--search", "monaco"]) == 0
