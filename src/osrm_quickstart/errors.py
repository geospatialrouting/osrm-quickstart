"""Exception hierarchy for osrm-quickstart.

Every failure mode the tool can hit gets its own type so the CLI can map it to a
useful exit code and a message that tells the operator what to do next. Callers
embedding the library can catch :class:`QuickstartError` and be sure they have
caught everything the package raises deliberately.
"""

from __future__ import annotations


class QuickstartError(Exception):
    """Base class for all errors raised deliberately by this package.

    Carries an optional ``hint`` because most pipeline failures have an obvious
    remedy (switch algorithm, free disk, install Docker) and printing it next to
    the error saves the user a web search.
    """

    exit_code: int = 1

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint

    def __str__(self) -> str:
        if self.hint:
            return f"{self.message}\nHint: {self.hint}"
        return self.message


class ConfigError(QuickstartError):
    """Raised when the config file or a flag combination is invalid."""

    exit_code = 2


class RegionError(QuickstartError):
    """Raised when a region string cannot be turned into a Geofabrik URL."""

    exit_code = 3


class DownloadError(QuickstartError):
    """Raised when the extract could not be fetched from the mirror."""

    exit_code = 4


class ChecksumError(DownloadError):
    """Raised when a downloaded extract fails MD5 verification.

    Separate from :class:`DownloadError` because the remedy differs: a checksum
    failure means the local file must be discarded, not merely retried in place.
    """

    exit_code = 5


class RunnerError(QuickstartError):
    """Raised when a container command fails or the runtime is unusable."""

    exit_code = 6


class DockerUnavailableError(RunnerError):
    """Raised when the Docker CLI is missing or the daemon is unreachable."""

    exit_code = 7


class PreflightError(QuickstartError):
    """Raised when the machine cannot plausibly complete the requested build."""

    exit_code = 8


class VerificationError(QuickstartError):
    """Raised when the served endpoint never became healthy or routed badly."""

    exit_code = 9


class StateError(QuickstartError):
    """Raised when the on-disk state file is unreadable or incompatible."""

    exit_code = 10
