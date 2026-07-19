"""Download: checksum parsing/verification, resume, skip, truncation, failures."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from osrm_quickstart.download import (
    download_extract,
    fetch_expected_md5,
    md5_of_file,
    parse_md5_sidecar,
    verify_file,
)
from osrm_quickstart.errors import ChecksumError, DownloadError
from osrm_quickstart.http import FakeTransport, Response

URL = "https://download.geofabrik.de/europe/monaco-latest.osm.pbf"
MD5_URL = URL + ".md5"
PAYLOAD = b"\x10\x00PBF-payload-bytes" * 64
DIGEST = hashlib.md5(PAYLOAD).hexdigest()


def sidecar(digest: str = DIGEST) -> Response:
    return Response(200, body=f"{digest}  monaco-latest.osm.pbf\n".encode())


def whole_body() -> Response:
    return Response(200, headers={"Content-Length": str(len(PAYLOAD))}, body=PAYLOAD)


# -- checksum parsing --------------------------------------------------------


def test_parse_coreutils_sidecar():
    assert parse_md5_sidecar(f"{DIGEST}  file.osm.pbf\n") == DIGEST


def test_parse_bsd_sidecar():
    assert parse_md5_sidecar(f"MD5 (file.osm.pbf) = {DIGEST}") == DIGEST


def test_parse_sidecar_uppercases_are_normalised():
    assert parse_md5_sidecar(f"{DIGEST.upper()}  f") == DIGEST


def test_parse_empty_sidecar_fails():
    with pytest.raises(DownloadError, match="empty"):
        parse_md5_sidecar("   \n")


def test_parse_garbage_sidecar_fails():
    with pytest.raises(DownloadError, match="Could not parse"):
        parse_md5_sidecar("<html>404 not found</html>")


def test_fetch_sidecar_http_error():
    transport = FakeTransport({MD5_URL: Response(404)})
    with pytest.raises(DownloadError, match="404"):
        fetch_expected_md5(transport, MD5_URL)


# -- file verification -------------------------------------------------------


def test_md5_of_file_matches_hashlib(tmp_path: Path):
    path = tmp_path / "f.bin"
    path.write_bytes(PAYLOAD)
    assert md5_of_file(path, chunk_size=7) == DIGEST


def test_verify_file_passes(tmp_path: Path):
    path = tmp_path / "f.bin"
    path.write_bytes(PAYLOAD)
    assert verify_file(path, DIGEST.upper()) == DIGEST


def test_verify_file_mismatch_raises(tmp_path: Path):
    path = tmp_path / "f.bin"
    path.write_bytes(b"corrupt")
    with pytest.raises(ChecksumError, match="Checksum mismatch"):
        verify_file(path, DIGEST)


# -- download flow -----------------------------------------------------------


def test_fresh_download_verifies_and_writes(tmp_path: Path):
    transport = FakeTransport({MD5_URL: sidecar(), URL: whole_body()})
    dest = tmp_path / "monaco-latest.osm.pbf"
    result = download_extract(transport, url=URL, md5_url=MD5_URL, dest=dest)
    assert dest.read_bytes() == PAYLOAD
    assert result.verified and not result.skipped and not result.resumed
    assert result.md5 == DIGEST
    assert not dest.with_suffix(".pbf.part").exists()


def test_existing_valid_file_is_skipped(tmp_path: Path):
    dest = tmp_path / "monaco-latest.osm.pbf"
    dest.write_bytes(PAYLOAD)
    transport = FakeTransport({MD5_URL: sidecar(), URL: whole_body()})
    result = download_extract(transport, url=URL, md5_url=MD5_URL, dest=dest)
    assert result.skipped is True
    assert [r.url for r in transport.requests] == [MD5_URL]


def test_existing_corrupt_file_is_refetched(tmp_path: Path):
    dest = tmp_path / "monaco-latest.osm.pbf"
    dest.write_bytes(b"stale")
    transport = FakeTransport({MD5_URL: sidecar(), URL: whole_body()})
    result = download_extract(transport, url=URL, md5_url=MD5_URL, dest=dest)
    assert result.skipped is False
    assert dest.read_bytes() == PAYLOAD


def test_resume_sends_range_and_appends(tmp_path: Path):
    dest = tmp_path / "monaco-latest.osm.pbf"
    part = dest.with_suffix(dest.suffix + ".part")
    split = 100
    part.write_bytes(PAYLOAD[:split])
    remainder = PAYLOAD[split:]
    transport = FakeTransport(
        {
            MD5_URL: sidecar(),
            URL: Response(
                206,
                headers={
                    "Content-Length": str(len(remainder)),
                    "Content-Range": f"bytes {split}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}",
                },
                body=remainder,
            ),
        }
    )
    result = download_extract(transport, url=URL, md5_url=MD5_URL, dest=dest)
    assert result.resumed is True
    assert dest.read_bytes() == PAYLOAD
    range_header = transport.requests[-1].headers["Range"]
    assert range_header == f"bytes={split}-"


def test_server_ignoring_range_restarts_cleanly(tmp_path: Path):
    """A 200 answer to a Range request must not be appended to the partial file."""
    dest = tmp_path / "monaco-latest.osm.pbf"
    part = dest.with_suffix(dest.suffix + ".part")
    part.write_bytes(PAYLOAD[:100])
    transport = FakeTransport({MD5_URL: sidecar(), URL: whole_body()})
    result = download_extract(transport, url=URL, md5_url=MD5_URL, dest=dest)
    assert result.resumed is False
    assert dest.read_bytes() == PAYLOAD


def test_resume_disabled_discards_partial(tmp_path: Path):
    dest = tmp_path / "monaco-latest.osm.pbf"
    part = dest.with_suffix(dest.suffix + ".part")
    part.write_bytes(b"junk")
    transport = FakeTransport({MD5_URL: sidecar(), URL: whole_body()})
    download_extract(transport, url=URL, md5_url=MD5_URL, dest=dest, resume=False)
    assert dest.read_bytes() == PAYLOAD
    assert "Range" not in transport.requests[-1].headers


def test_force_ignores_valid_existing_file(tmp_path: Path):
    dest = tmp_path / "monaco-latest.osm.pbf"
    dest.write_bytes(PAYLOAD)
    transport = FakeTransport({MD5_URL: sidecar(), URL: whole_body()})
    result = download_extract(transport, url=URL, md5_url=MD5_URL, dest=dest, force=True)
    assert result.skipped is False
    assert any(r.url == URL for r in transport.requests)


def test_404_raises_download_error(tmp_path: Path):
    transport = FakeTransport({MD5_URL: sidecar(), URL: Response(404)})
    with pytest.raises(DownloadError, match="404"):
        download_extract(
            transport, url=URL, md5_url=MD5_URL, dest=tmp_path / "monaco-latest.osm.pbf"
        )


def test_truncated_body_detected(tmp_path: Path):
    transport = FakeTransport(
        {
            MD5_URL: sidecar(),
            URL: Response(200, headers={"Content-Length": str(len(PAYLOAD))}, body=PAYLOAD[:-10]),
        }
    )
    with pytest.raises(DownloadError, match="Truncated"):
        download_extract(
            transport, url=URL, md5_url=MD5_URL, dest=tmp_path / "monaco-latest.osm.pbf"
        )


def test_corrupt_body_fails_checksum_and_leaves_no_final_file(tmp_path: Path):
    dest = tmp_path / "monaco-latest.osm.pbf"
    body = b"x" * len(PAYLOAD)
    transport = FakeTransport(
        {
            MD5_URL: sidecar(),
            URL: Response(200, headers={"Content-Length": str(len(body))}, body=body),
        }
    )
    with pytest.raises(ChecksumError):
        download_extract(transport, url=URL, md5_url=MD5_URL, dest=dest)
    assert not dest.exists()


def test_verification_disabled_skips_sidecar(tmp_path: Path):
    transport = FakeTransport({URL: whole_body()})
    result = download_extract(
        transport, url=URL, md5_url=None, dest=tmp_path / "monaco-latest.osm.pbf", verify=False
    )
    assert result.verified is False
    assert all(r.url != MD5_URL for r in transport.requests)


def test_progress_callback_reports_monotonic_totals(tmp_path: Path):
    chunks = [PAYLOAD[:200], PAYLOAD[200:800], PAYLOAD[800:]]
    transport = FakeTransport(
        {
            MD5_URL: sidecar(),
            URL: Response(
                200, headers={"Content-Length": str(len(PAYLOAD))}, body=PAYLOAD, chunks=chunks
            ),
        }
    )
    seen: list[tuple[int, int | None]] = []
    download_extract(
        transport,
        url=URL,
        md5_url=MD5_URL,
        dest=tmp_path / "monaco-latest.osm.pbf",
        progress=lambda done, total: seen.append((done, total)),
    )
    assert [d for d, _ in seen] == [200, 800, len(PAYLOAD)]
    assert all(total == len(PAYLOAD) for _, total in seen)


def test_range_unsatisfiable_uses_existing_partial(tmp_path: Path):
    dest = tmp_path / "monaco-latest.osm.pbf"
    part = dest.with_suffix(dest.suffix + ".part")
    part.write_bytes(PAYLOAD)
    transport = FakeTransport({MD5_URL: sidecar(), URL: Response(416)})
    result = download_extract(transport, url=URL, md5_url=MD5_URL, dest=dest)
    assert result.verified is True
    assert dest.read_bytes() == PAYLOAD


def test_download_creates_missing_parent_directory(tmp_path: Path):
    dest = tmp_path / "nested" / "deeper" / "monaco-latest.osm.pbf"
    transport = FakeTransport({MD5_URL: sidecar(), URL: whole_body()})
    download_extract(transport, url=URL, md5_url=MD5_URL, dest=dest)
    assert dest.exists()
