# Contributing

Thanks for taking a look. Issues and pull requests are both welcome.

## Setup

```bash
git clone https://github.com/geospatialrouting/osrm-quickstart.git
cd osrm-quickstart
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

## Before you open a PR

```bash
ruff check .
ruff format .
pytest -q
```

CI runs exactly these three on Python 3.11, 3.12 and 3.13.

## The one rule that matters

**The test suite must never need Docker or a network.**

This is the constraint the whole package is designed around, and it is what
keeps the suite at under a second. Two seams make it work:

- `osrm_quickstart.runner.Runner` — anything that executes a container goes
  through it. Tests use `RecordingRunner`, which captures `ContainerCommand`
  objects and returns scripted exit codes.
- `osrm_quickstart.http.Transport` — anything that makes an HTTP request goes
  through it. Tests use `FakeTransport`, which maps URL fragments to scripted
  `Response` objects, callables, or lists consumed one per call.

If you find yourself wanting to run a container or hit a URL from a test, the
right move is almost always to push that work behind one of these seams and test
the pure logic instead. `plan.py` is the model: it constructs the entire
container pipeline as data, so stage ordering, mount paths and flag order are
all assertable without executing anything.

## Where things live

| Module | Responsibility |
| --- | --- |
| `regions.py` | Region string → Geofabrik URLs. Pure string logic. |
| `http.py` | The `Transport` protocol, the httpx implementation and the fake. |
| `download.py` | Resume, MD5 verification, atomic rename. |
| `preflight.py` | Memory and disk estimation. Probes are injectable. |
| `plan.py` | Pure construction of the container pipeline. |
| `runner.py` | The `Runner` protocol, the Docker implementation and the recorder. |
| `state.py` | Fingerprinting and `state.json` persistence. |
| `verify.py` | Health polling and route response parsing. Clock is injectable. |
| `pipeline.py` | Orchestration. Every collaborator is injected. |
| `cli.py` | A thin click adapter. Keep logic out of it. |

## Style

- Type hints throughout, including on private helpers.
- Docstrings on every public function and class, explaining *why* the code is
  shaped the way it is. "Returns the region" is not useful; "rejects
  uncatalogued paths by default because a typo producing a 404 three minutes
  into a download is worse than an upfront error" is.
- Error messages should tell the user what to do next. `QuickstartError` takes a
  `hint` for exactly this — use it.
- No bare `except:`. Catch the specific exceptions you can handle.
- Tests should assert behaviour, not implementation. Prefer one test per
  interesting case over one test with ten assertions.

## Adding a region

Add a `_r(path, name, size_mb, lon, lat)` entry to `CATALOG` in `regions.py`.
The size is the approximate compressed `.osm.pbf` in MiB and feeds the preflight
estimate; the coordinate is any point inside the extract that sits near roads,
and is used to synthesise the post-build verification route.

## Adding an engine

You need three things: a stage list in `plan.py`, a URL builder and response
parser in `verify.py`, and multipliers in `preflight.py`. Add the enum member to
`config.py` and validate its profile/costing names there. The orchestrator in
`pipeline.py` should need no changes at all — if it does, the abstraction is
wrong and it is worth saying so in the PR.
