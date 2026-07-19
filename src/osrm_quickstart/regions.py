"""Geofabrik region resolution.

Geofabrik publishes OSM extracts at predictable URLs derived from a slash
separated path (``europe/germany/berlin``). Resolving a region is therefore
pure string work -- no network -- which is exactly why it lives in its own
module and is trivially testable.

The bundled catalog is a curated subset, not a mirror of Geofabrik's full index.
It exists for three reasons: to power ``regions search`` offline, to supply a
size hint for the memory preflight before a single byte is downloaded, and to
supply a plausible sample coordinate for the post-build route verification.
Unknown-but-well-formed paths are still resolvable via ``allow_unknown`` so the
tool never blocks you from a region we simply have not catalogued.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Iterable
from dataclasses import dataclass

from .errors import RegionError

GEOFABRIK_BASE = "https://download.geofabrik.de"

#: Geofabrik path segments are lowercase ASCII words joined by hyphens.
_SEGMENT_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

#: Geofabrik nests at most continent/country/subregion/sub-subregion
#: (e.g. europe/great-britain/england/greater-london).
_MAX_DEPTH = 4


@dataclass(frozen=True, slots=True)
class Region:
    """A catalogued Geofabrik extract.

    ``size_mb`` is the approximate compressed ``.osm.pbf`` size and drives the
    preflight estimate. ``center`` is a representative ``(lon, lat)`` inside the
    extract, used to synthesise a sample routing request during verification.
    """

    path: str
    name: str
    size_mb: float
    center: tuple[float, float]

    @property
    def slug(self) -> str:
        """Last path segment -- the basename used for on-disk artefacts."""
        return self.path.rsplit("/", 1)[-1]


@dataclass(frozen=True, slots=True)
class ResolvedRegion:
    """A region resolved to concrete download URLs.

    ``catalogued`` records whether the path was known ahead of time; the
    preflight downgrades its confidence when it is not.
    """

    path: str
    pbf_url: str
    md5_url: str
    filename: str
    size_mb: float | None
    center: tuple[float, float] | None
    catalogued: bool

    @property
    def slug(self) -> str:
        """Basename used for the ``.osm.pbf`` and derived graph files."""
        return self.path.rsplit("/", 1)[-1]


def _r(path: str, name: str, size_mb: float, lon: float, lat: float) -> Region:
    return Region(path=path, name=name, size_mb=size_mb, center=(lon, lat))


#: Curated catalog. Sizes are approximate and drift as OSM grows; they are used
#: only for order-of-magnitude preflight guidance, never for correctness.
CATALOG: tuple[Region, ...] = (
    # Continents / very large extracts
    _r("africa", "Africa", 5600, 20.0, 0.0),
    _r("antarctica", "Antarctica", 35, 0.0, -80.0),
    _r("asia", "Asia", 12000, 100.0, 30.0),
    _r("australia-oceania", "Australia and Oceania", 1200, 145.0, -30.0),
    _r("central-america", "Central America", 700, -87.0, 14.0),
    _r("europe", "Europe", 28000, 15.0, 50.0),
    _r("north-america", "North America", 14000, -100.0, 45.0),
    _r("south-america", "South America", 3200, -60.0, -15.0),
    _r("russia", "Russia", 4200, 45.0, 56.0),
    # Europe
    _r("europe/albania", "Albania", 110, 19.82, 41.33),
    _r("europe/andorra", "Andorra", 9, 1.52, 42.51),
    _r("europe/austria", "Austria", 850, 16.37, 48.21),
    _r("europe/belarus", "Belarus", 400, 27.57, 53.90),
    _r("europe/belgium", "Belgium", 640, 4.35, 50.85),
    _r("europe/bulgaria", "Bulgaria", 260, 23.32, 42.70),
    _r("europe/croatia", "Croatia", 280, 15.98, 45.81),
    _r("europe/czech-republic", "Czech Republic", 800, 14.44, 50.08),
    _r("europe/denmark", "Denmark", 400, 12.57, 55.68),
    _r("europe/estonia", "Estonia", 170, 24.75, 59.44),
    _r("europe/finland", "Finland", 550, 24.94, 60.17),
    _r("europe/france", "France", 4300, 2.35, 48.86),
    _r("europe/germany", "Germany", 4100, 13.40, 52.52),
    _r("europe/great-britain", "Great Britain", 1900, -0.13, 51.51),
    _r("europe/greece", "Greece", 350, 23.73, 37.98),
    _r("europe/hungary", "Hungary", 320, 19.04, 47.50),
    _r("europe/iceland", "Iceland", 60, -21.94, 64.15),
    _r("europe/ireland-and-northern-ireland", "Ireland", 230, -6.26, 53.35),
    _r("europe/italy", "Italy", 2000, 12.50, 41.90),
    _r("europe/latvia", "Latvia", 150, 24.11, 56.95),
    _r("europe/lithuania", "Lithuania", 190, 25.28, 54.69),
    _r("europe/luxembourg", "Luxembourg", 45, 6.13, 49.61),
    _r("europe/malta", "Malta", 14, 14.51, 35.90),
    _r("europe/monaco", "Monaco", 2, 7.42, 43.74),
    _r("europe/netherlands", "Netherlands", 1500, 4.90, 52.37),
    _r("europe/norway", "Norway", 1300, 10.75, 59.91),
    _r("europe/poland", "Poland", 1700, 21.01, 52.23),
    _r("europe/portugal", "Portugal", 330, -9.14, 38.72),
    _r("europe/romania", "Romania", 450, 26.10, 44.43),
    _r("europe/serbia", "Serbia", 130, 20.46, 44.79),
    _r("europe/slovakia", "Slovakia", 250, 17.11, 48.15),
    _r("europe/slovenia", "Slovenia", 180, 14.51, 46.06),
    _r("europe/spain", "Spain", 1200, -3.70, 40.42),
    _r("europe/sweden", "Sweden", 800, 18.07, 59.33),
    _r("europe/switzerland", "Switzerland", 500, 8.54, 47.38),
    _r("europe/turkey", "Turkey", 620, 28.98, 41.01),
    _r("europe/ukraine", "Ukraine", 700, 30.52, 50.45),
    # Europe -> Germany (the classic OSRM tutorial targets)
    _r("europe/germany/baden-wuerttemberg", "Baden-Wurttemberg", 620, 9.18, 48.78),
    _r("europe/germany/bayern", "Bayern", 780, 11.58, 48.14),
    _r("europe/germany/berlin", "Berlin", 75, 13.40, 52.52),
    _r("europe/germany/brandenburg", "Brandenburg", 180, 13.06, 52.40),
    _r("europe/germany/bremen", "Bremen", 22, 8.81, 53.08),
    _r("europe/germany/hamburg", "Hamburg", 45, 9.99, 53.55),
    _r("europe/germany/hessen", "Hessen", 330, 8.68, 50.11),
    _r("europe/germany/niedersachsen", "Niedersachsen", 620, 9.73, 52.38),
    _r("europe/germany/nordrhein-westfalen", "Nordrhein-Westfalen", 700, 6.96, 50.94),
    _r("europe/germany/rheinland-pfalz", "Rheinland-Pfalz", 280, 8.24, 50.00),
    _r("europe/germany/saarland", "Saarland", 55, 6.99, 49.24),
    _r("europe/germany/sachsen", "Sachsen", 280, 13.74, 51.05),
    _r("europe/germany/sachsen-anhalt", "Sachsen-Anhalt", 190, 11.63, 52.12),
    _r("europe/germany/schleswig-holstein", "Schleswig-Holstein", 200, 10.14, 54.32),
    _r("europe/germany/thueringen", "Thueringen", 190, 11.03, 50.98),
    # Europe -> Great Britain / France / Italy subregions
    _r("europe/great-britain/england", "England", 1400, -0.13, 51.51),
    _r("europe/great-britain/england/greater-london", "Greater London", 110, -0.13, 51.51),
    _r("europe/great-britain/scotland", "Scotland", 230, -3.19, 55.95),
    _r("europe/great-britain/wales", "Wales", 130, -3.18, 51.48),
    _r("europe/france/ile-de-france", "Ile-de-France", 260, 2.35, 48.86),
    _r("europe/france/provence-alpes-cote-d-azur", "Provence-Alpes-Cote d'Azur", 240, 5.37, 43.30),
    _r("europe/italy/nord-ovest", "Italy North-West", 470, 9.19, 45.46),
    _r("europe/italy/centro", "Italy Centre", 430, 12.50, 41.90),
    _r("europe/spain/cataluna", "Cataluna", 190, 2.17, 41.39),
    # North America
    _r("north-america/canada", "Canada", 3900, -79.38, 43.65),
    _r("north-america/mexico", "Mexico", 900, -99.13, 19.43),
    _r("north-america/us", "United States", 10000, -95.0, 39.0),
    _r("north-america/us/california", "California", 1200, -118.24, 34.05),
    _r("north-america/us/colorado", "Colorado", 300, -104.99, 39.74),
    _r("north-america/us/florida", "Florida", 500, -80.19, 25.76),
    _r("north-america/us/illinois", "Illinois", 400, -87.63, 41.88),
    _r("north-america/us/massachusetts", "Massachusetts", 230, -71.06, 42.36),
    _r("north-america/us/new-york", "New York", 500, -74.01, 40.71),
    _r("north-america/us/oregon", "Oregon", 260, -122.68, 45.52),
    _r("north-america/us/texas", "Texas", 900, -97.74, 30.27),
    _r("north-america/us/washington", "Washington", 320, -122.33, 47.61),
    # Rest of world
    _r("asia/china", "China", 1900, 116.40, 39.90),
    _r("asia/india", "India", 1300, 77.21, 28.61),
    _r("asia/indonesia", "Indonesia", 700, 106.85, -6.21),
    _r("asia/japan", "Japan", 1700, 139.69, 35.69),
    _r("asia/south-korea", "South Korea", 250, 126.98, 37.57),
    _r("asia/thailand", "Thailand", 400, 100.50, 13.76),
    _r("asia/vietnam", "Vietnam", 250, 105.83, 21.03),
    _r("africa/egypt", "Egypt", 130, 31.24, 30.04),
    _r("africa/kenya", "Kenya", 140, 36.82, -1.29),
    _r("africa/morocco", "Morocco", 110, -6.85, 34.02),
    _r("africa/nigeria", "Nigeria", 180, 3.38, 6.52),
    _r("africa/south-africa", "South Africa", 260, 18.42, -33.92),
    _r("australia-oceania/australia", "Australia", 800, 151.21, -33.87),
    _r("australia-oceania/new-zealand", "New Zealand", 250, 174.76, -36.85),
    _r("south-america/argentina", "Argentina", 400, -58.38, -34.60),
    _r("south-america/brazil", "Brazil", 1600, -46.63, -23.55),
    _r("south-america/chile", "Chile", 250, -70.65, -33.45),
    _r("south-america/colombia", "Colombia", 220, -74.07, 4.71),
    _r("south-america/peru", "Peru", 180, -77.04, -12.05),
)

_BY_PATH: dict[str, Region] = {r.path: r for r in CATALOG}
_BY_SLUG: dict[str, list[Region]] = {}
for _region in CATALOG:
    _BY_SLUG.setdefault(_region.slug, []).append(_region)


def normalise(raw: str) -> str:
    """Canonicalise user input into a Geofabrik path.

    Accepts leading/trailing slashes, backslashes (Windows paste), uppercase and
    surrounding whitespace, because all of those are things people actually
    type. Returns the lowercase slash-joined form.
    """
    cleaned = raw.strip().replace("\\", "/").strip("/")
    return re.sub(r"/{2,}", "/", cleaned).lower()


def validate_path(path: str) -> list[str]:
    """Validate a normalised region path and return its segments.

    Raises :class:`RegionError` with a specific message rather than a generic
    "bad region" so the user can see which segment offended.
    """
    if not path:
        raise RegionError("Region must not be empty.", hint="Try 'europe/germany/berlin'.")
    segments = path.split("/")
    if len(segments) > _MAX_DEPTH:
        raise RegionError(
            f"Region path {path!r} has {len(segments)} segments; "
            f"Geofabrik nests at most {_MAX_DEPTH}.",
            hint="Drop the deepest segment, e.g. 'europe/germany/berlin'.",
        )
    for segment in segments:
        if not _SEGMENT_RE.match(segment):
            raise RegionError(
                f"Invalid region segment {segment!r} in {path!r}.",
                hint="Segments are lowercase letters, digits and single hyphens.",
            )
    return segments


def suggest(path: str, limit: int = 5) -> list[str]:
    """Return catalogued paths similar to ``path``.

    Matches on both the full path and the final segment, so a bare ``berlin``
    still suggests ``europe/germany/berlin``.
    """
    candidates = list(_BY_PATH)
    close = difflib.get_close_matches(path, candidates, n=limit, cutoff=0.55)
    tail = path.rsplit("/", 1)[-1]
    for slug, regions in _BY_SLUG.items():
        if slug == tail or (tail and slug.startswith(tail)):
            for region in regions:
                if region.path not in close:
                    close.append(region.path)
    return close[:limit]


def lookup(raw: str) -> Region | None:
    """Return the catalog entry for ``raw``, or ``None`` if uncatalogued.

    Falls back to a unique final-segment match so ``berlin`` resolves without
    the operator having to remember the continent prefix.
    """
    path = normalise(raw)
    if path in _BY_PATH:
        return _BY_PATH[path]
    matches = _BY_SLUG.get(path)
    if matches and len(matches) == 1:
        return matches[0]
    return None


def resolve(raw: str, *, allow_unknown: bool = False) -> ResolvedRegion:
    """Resolve a region string to Geofabrik PBF and MD5 URLs.

    Catalogued regions resolve directly. Uncatalogued but well-formed paths are
    rejected by default -- a typo silently producing a 404 three minutes into a
    download is a worse experience than an upfront error -- but ``allow_unknown``
    lets you address any path Geofabrik serves.
    """
    path = normalise(raw)
    region = lookup(path)
    if region is not None:
        path = region.path
    else:
        validate_path(path)
        if not allow_unknown:
            options = suggest(path)
            hint = (
                f"Did you mean: {', '.join(options)}?"
                if options
                else "Run 'osrm-quickstart regions --search <term>' to browse the catalog."
            )
            raise RegionError(
                f"Unknown region {raw!r}.",
                hint=f"{hint} Pass --allow-unknown to use it anyway.",
            )

    slug = path.rsplit("/", 1)[-1]
    filename = f"{slug}-latest.osm.pbf"
    pbf_url = f"{GEOFABRIK_BASE}/{path}-latest.osm.pbf"
    return ResolvedRegion(
        path=path,
        pbf_url=pbf_url,
        md5_url=f"{pbf_url}.md5",
        filename=filename,
        size_mb=region.size_mb if region else None,
        center=region.center if region else None,
        catalogued=region is not None,
    )


def search(term: str, limit: int = 25) -> list[Region]:
    """Case-insensitive substring search across catalog paths and names."""
    needle = term.strip().lower()
    if not needle:
        return sorted(CATALOG, key=lambda r: r.path)[:limit]
    hits = [r for r in CATALOG if needle in r.path.lower() or needle in r.name.lower()]
    return sorted(hits, key=lambda r: (len(r.path), r.path))[:limit]


def all_regions() -> Iterable[Region]:
    """Iterate the whole catalog in stable path order."""
    return sorted(CATALOG, key=lambda r: r.path)
