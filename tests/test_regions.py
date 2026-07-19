"""Region resolution: catalog hits, nested paths, invalid input, suggestions."""

from __future__ import annotations

import pytest

from osrm_quickstart.errors import RegionError
from osrm_quickstart.regions import (
    CATALOG,
    all_regions,
    lookup,
    normalise,
    resolve,
    search,
    suggest,
    validate_path,
)


def test_resolves_nested_catalogued_path():
    region = resolve("europe/germany/berlin")
    assert region.path == "europe/germany/berlin"
    assert region.pbf_url == "https://download.geofabrik.de/europe/germany/berlin-latest.osm.pbf"
    assert region.md5_url == region.pbf_url + ".md5"
    assert region.filename == "berlin-latest.osm.pbf"
    assert region.catalogued is True


def test_resolves_top_level_continent():
    region = resolve("africa")
    assert region.path == "africa"
    assert region.filename == "africa-latest.osm.pbf"
    assert region.slug == "africa"


@pytest.mark.parametrize(
    "raw",
    [
        "/europe/germany/berlin/",
        "EUROPE/Germany/Berlin",
        " europe/germany/berlin ",
        r"europe\germany\berlin",
    ],
)
def test_normalisation_accepts_sloppy_input(raw):
    assert resolve(raw).path == "europe/germany/berlin"


def test_bare_slug_resolves_when_unambiguous():
    assert resolve("berlin").path == "europe/germany/berlin"
    assert resolve("monaco").path == "europe/monaco"


def test_unknown_region_rejected_with_suggestions():
    with pytest.raises(RegionError) as exc:
        resolve("europe/germany/berlyn")
    assert "Unknown region" in str(exc.value)
    assert "europe/germany/berlin" in str(exc.value)


def test_unknown_region_allowed_explicitly():
    region = resolve("europe/germany/berlyn", allow_unknown=True)
    assert region.catalogued is False
    assert region.size_mb is None
    assert region.center is None
    assert region.pbf_url.endswith("europe/germany/berlyn-latest.osm.pbf")


def test_empty_region_rejected():
    with pytest.raises(RegionError, match="must not be empty"):
        resolve("")


@pytest.mark.parametrize(
    "bad",
    ["europe/Germany!/berlin", "europe//../berlin", "europe/germany/-berlin", "europe/ger many"],
)
def test_invalid_segments_rejected(bad):
    with pytest.raises(RegionError):
        resolve(bad, allow_unknown=True)


def test_too_deep_path_rejected():
    with pytest.raises(RegionError, match="nests at most"):
        resolve("europe/germany/berlin/mitte/nord", allow_unknown=True)


def test_validate_path_returns_segments():
    assert validate_path("europe/germany/berlin") == ["europe", "germany", "berlin"]


def test_normalise_collapses_repeated_slashes():
    assert normalise("europe//germany///berlin") == "europe/germany/berlin"


def test_lookup_returns_none_for_uncatalogued():
    assert lookup("europe/germany/nowhere") is None


def test_suggest_matches_on_trailing_segment():
    assert "europe/germany/hamburg" in suggest("hamburg")


def test_search_matches_name_and_path():
    assert any(r.path == "europe/germany/berlin" for r in search("berlin"))
    assert any(r.path == "north-america/us/california" for r in search("California"))


def test_search_empty_term_returns_catalog_head():
    assert len(search("", limit=5)) == 5


def test_search_limit_respected():
    assert len(search("europe", limit=3)) == 3


def test_catalog_paths_are_unique_and_well_formed():
    paths = [r.path for r in CATALOG]
    assert len(paths) == len(set(paths))
    for region in CATALOG:
        validate_path(region.path)


def test_catalog_centres_are_plausible():
    for region in CATALOG:
        lon, lat = region.center
        assert -180.0 <= lon <= 180.0
        assert -90.0 <= lat <= 90.0
        assert region.size_mb > 0


def test_all_regions_is_sorted():
    paths = [r.path for r in all_regions()]
    assert paths == sorted(paths)
