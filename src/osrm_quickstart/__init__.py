"""osrm-quickstart: one command from region name to verified routing endpoint.

The package is deliberately layered so each concern is independently testable:

``regions``    Geofabrik path -> download URLs (pure string logic)
``http``       the only network seam; fake it in tests
``download``   resumable, MD5-verified extract fetch
``preflight``  memory/disk estimation and OOM avoidance
``plan``       pure construction of the container pipeline
``runner``     the only container-execution seam; fake it in tests
``state``      idempotent resume records
``verify``     health checking and sample route parsing
``pipeline``   orchestration over all of the above
"""

from __future__ import annotations

from .config import Algorithm, Engine, Settings, resolve_settings
from .errors import QuickstartError
from .pipeline import Pipeline, PipelineReport
from .plan import Plan, build_plan
from .regions import Region, ResolvedRegion, resolve, search
from .runner import ContainerCommand, DockerRunner, RecordingRunner, Runner

__version__ = "0.1.0"

__all__ = [
    "Algorithm",
    "ContainerCommand",
    "DockerRunner",
    "Engine",
    "Pipeline",
    "PipelineReport",
    "Plan",
    "QuickstartError",
    "RecordingRunner",
    "Region",
    "ResolvedRegion",
    "Runner",
    "Settings",
    "__version__",
    "build_plan",
    "resolve",
    "resolve_settings",
    "search",
]
