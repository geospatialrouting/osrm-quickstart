"""Allow ``python -m osrm_quickstart`` from a local checkout."""

from __future__ import annotations

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
