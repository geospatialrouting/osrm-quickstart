"""Resumable, checksum-verified extract download.

OSM extracts are large enough that a failed download in the last 5% is a real
cost, so this module resumes with HTTP range requests against a ``.part`` file
and only promotes it to the final name once the MD5 sidecar matches. A valid
local copy short-circuits the whole thing, which is what makes ``run`` cheap to
re-invoke.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .errors import ChecksumError, DownloadError
from .http import Response, Transport

#: Read/write buffer for local hashing. 1 MiB keeps hashing IO-bound, not
#: syscall-bound, on multi-gigabyte planet subsets.
CHUNK = 1024 * 1024

ProgressCallback = Callable[[int, int | None], None]


@dataclass(slots=True)
class DownloadResult:
    """Outcome of a download attempt.

    ``resumed`` and ``skipped`` are surfaced in the CLI summary because "did it
    actually re-download 4 GB?" is the first question anyone asks.
    """

    path: Path
    size_bytes: int
    md5: str | None
    skipped: bool = False
    resumed: bool = False
    verified: bool = False


def md5_of_file(path: Path, *, chunk_size: int = CHUNK) -> str:
    """Return the hex MD5 of a file, read incrementally.

    MD5 is not a security control here -- it is the checksum Geofabrik
    publishes, and it is used solely to detect truncated or corrupted transfers.
    """
    digest = hashlib.md5()
    with path.open("rb") as handle:
        while chunk := handle.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def parse_md5_sidecar(text: str) -> str:
    """Extract the digest from a ``.md5`` sidecar body.

    Geofabrik serves the coreutils format ``<hex>  <filename>``; some mirrors
    emit the BSD ``MD5 (file) = <hex>`` form. Both are accepted.
    """
    stripped = text.strip()
    if not stripped:
        raise DownloadError("Checksum sidecar was empty.")
    bsd = re.search(r"=\s*([0-9a-fA-F]{32})\s*$", stripped)
    if bsd:
        return bsd.group(1).lower()
    token = stripped.split()[0]
    if not re.fullmatch(r"[0-9a-fA-F]{32}", token):
        raise DownloadError(
            f"Could not parse an MD5 digest from checksum sidecar: {stripped[:80]!r}"
        )
    return token.lower()


def fetch_expected_md5(transport: Transport, md5_url: str, *, timeout: float = 30.0) -> str:
    """Download and parse the ``.md5`` sidecar for an extract."""
    resp = transport.request("GET", md5_url, timeout=timeout)
    if not resp.ok:
        raise DownloadError(
            f"Checksum sidecar {md5_url} returned HTTP {resp.status_code}.",
            hint="The region path may be wrong, or the mirror may be mid-rotation.",
        )
    return parse_md5_sidecar(resp.text)


def verify_file(path: Path, expected_md5: str) -> str:
    """Verify ``path`` against ``expected_md5``, returning the actual digest.

    Raises :class:`ChecksumError` on mismatch so callers can distinguish a
    corrupt artefact (delete and refetch) from a transport failure (retry).
    """
    actual = md5_of_file(path)
    if actual != expected_md5.lower():
        raise ChecksumError(
            f"Checksum mismatch for {path.name}: expected {expected_md5}, got {actual}.",
            hint="The download is corrupt or truncated. Re-run with --force to refetch.",
        )
    return actual


def download_extract(
    transport: Transport,
    *,
    url: str,
    md5_url: str | None,
    dest: Path,
    resume: bool = True,
    verify: bool = True,
    force: bool = False,
    progress: ProgressCallback | None = None,
    timeout: float = 60.0,
) -> DownloadResult:
    """Download ``url`` to ``dest`` with resume and MD5 verification.

    Order of operations matters and is deliberate:

    1. Fetch the expected digest first, so a valid local file can be confirmed
       without transferring the extract at all.
    2. If ``dest`` already validates, return immediately (``skipped=True``).
    3. Otherwise resume into ``dest.part`` using a ``Range`` header; a mirror
       that answers ``200`` instead of ``206`` is handled by restarting cleanly
       rather than concatenating a duplicate prefix -- silently producing a
       corrupt file is the failure mode this guards against.
    4. Verify, then atomically rename into place.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")

    expected: str | None = None
    if md5_url and verify:
        expected = fetch_expected_md5(transport, md5_url, timeout=timeout)

    if force:
        for stale in (dest, part):
            stale.unlink(missing_ok=True)
    elif dest.exists():
        if expected is None:
            return DownloadResult(
                path=dest, size_bytes=dest.stat().st_size, md5=None, skipped=True, verified=False
            )
        actual = md5_of_file(dest)
        if actual == expected:
            return DownloadResult(
                path=dest,
                size_bytes=dest.stat().st_size,
                md5=actual,
                skipped=True,
                verified=True,
            )
        dest.unlink()

    offset = part.stat().st_size if (resume and part.exists()) else 0
    if not resume:
        part.unlink(missing_ok=True)
        offset = 0

    headers: dict[str, str] = {}
    if offset:
        headers["Range"] = f"bytes={offset}-"

    resp: Response | None = transport.request(
        "GET", url, headers=headers, stream=True, timeout=timeout
    )

    if resp.status_code == 416:
        # Server says the range is unsatisfiable: our .part is at or past EOF.
        # Treat it as complete and let verification adjudicate.
        if not part.exists():
            raise DownloadError(f"Server rejected range request for {url} (HTTP 416).")
        resp = None
    elif not resp.ok:
        raise DownloadError(
            f"Download of {url} failed with HTTP {resp.status_code}.",
            hint="Check the region path; Geofabrik returns 404 for unknown extracts.",
        )

    resumed = False
    if resp is not None:
        if offset and resp.status_code != 206:
            # Mirror ignored the Range header and is sending the whole body.
            part.unlink(missing_ok=True)
            offset = 0
        else:
            resumed = bool(offset)

        total = _content_total(resp.header("Content-Length"), resp.header("Content-Range"), offset)
        written = offset
        mode = "ab" if offset else "wb"
        with part.open(mode) as handle:
            for chunk in resp.iter_bytes():
                handle.write(chunk)
                written += len(chunk)
                if progress is not None:
                    progress(written, total)
        if total is not None and written != total:
            raise DownloadError(
                f"Truncated download for {url}: expected {total} bytes, wrote {written}.",
                hint="Re-run to resume from where the transfer stopped.",
            )

    if not part.exists():
        raise DownloadError(f"No data was written while downloading {url}.")

    verified = False
    if expected is not None:
        verify_file(part, expected)
        verified = True

    os.replace(part, dest)
    return DownloadResult(
        path=dest,
        size_bytes=dest.stat().st_size,
        md5=expected,
        skipped=False,
        resumed=resumed,
        verified=verified,
    )


def _content_total(content_length: str, content_range: str, offset: int) -> int | None:
    """Compute the expected final file size from response headers.

    ``Content-Range: bytes 100-999/1000`` gives the absolute total; a bare
    ``Content-Length`` on a resumed request only covers the remainder, so the
    offset has to be added back.
    """
    if content_range:
        match = re.search(r"/(\d+)\s*$", content_range)
        if match:
            return int(match.group(1))
    if content_length.isdigit():
        return int(content_length) + offset
    return None
