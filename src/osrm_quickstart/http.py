"""HTTP transport seam.

Everything that touches the network goes through :class:`Transport`. The real
implementation wraps ``httpx``; tests inject :class:`FakeTransport` and drive
resume, checksum and health-check logic without a socket. Keeping the seam this
narrow -- one method, one response shape -- is what makes the rest of the
package testable offline, which is a hard requirement for this project.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from .errors import DownloadError


@dataclass(slots=True)
class Response:
    """A minimal HTTP response.

    Deliberately not an ``httpx.Response``: the surface the package needs is
    tiny, and a plain dataclass means a fake is three lines rather than a mock
    framework.
    """

    status_code: int
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    chunks: list[bytes] | None = None

    def header(self, name: str, default: str = "") -> str:
        """Case-insensitive header lookup."""
        lowered = name.lower()
        for key, value in self.headers.items():
            if key.lower() == lowered:
                return value
        return default

    def iter_bytes(self) -> Iterator[bytes]:
        """Yield the body, honouring an explicit chunk split when provided.

        Tests use ``chunks`` to simulate a connection dying mid-stream.
        """
        if self.chunks is not None:
            yield from self.chunks
        elif self.body:
            yield self.body

    @property
    def text(self) -> str:
        """Body decoded as UTF-8, replacing undecodable bytes."""
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        """Parse the body as JSON, raising :class:`DownloadError` if malformed."""
        try:
            return json.loads(self.body or b"null")
        except json.JSONDecodeError as exc:
            raise DownloadError(f"Response was not valid JSON: {exc}") from exc

    @property
    def ok(self) -> bool:
        """True for 2xx status codes."""
        return 200 <= self.status_code < 300


@runtime_checkable
class Transport(Protocol):
    """The only network capability the package requires."""

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        stream: bool = False,
        timeout: float = 30.0,
    ) -> Response:
        """Perform one HTTP request and return a :class:`Response`."""
        ...


class HttpxTransport:
    """``httpx``-backed :class:`Transport` used in production.

    ``httpx`` is imported lazily so that importing the package (and running the
    test suite) never requires the dependency to be present at import time of
    modules that only need the protocol.
    """

    def __init__(self, *, follow_redirects: bool = True, user_agent: str | None = None) -> None:
        self.follow_redirects = follow_redirects
        self.user_agent = user_agent or "osrm-quickstart"

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        stream: bool = False,
        timeout: float = 30.0,
    ) -> Response:
        """Issue the request, buffering streamed bodies chunk by chunk.

        Streamed responses are materialised into ``chunks`` rather than a single
        ``body`` so the downloader can flush incrementally to disk while the
        fake transport reproduces the same shape.
        """
        import httpx

        merged = {"User-Agent": self.user_agent, **(headers or {})}
        try:
            with httpx.Client(follow_redirects=self.follow_redirects, timeout=timeout) as client:
                if stream:
                    with client.stream(method, url, headers=merged) as resp:
                        chunks = list(resp.iter_bytes()) if resp.status_code < 400 else []
                        return Response(
                            status_code=resp.status_code,
                            headers=dict(resp.headers),
                            body=b"".join(chunks),
                            chunks=chunks,
                        )
                resp = client.request(method, url, headers=merged)
                return Response(
                    status_code=resp.status_code,
                    headers=dict(resp.headers),
                    body=resp.content,
                )
        except httpx.HTTPError as exc:
            raise DownloadError(
                f"HTTP {method} {url} failed: {exc}",
                hint="Check network connectivity and any proxy settings.",
            ) from exc


@dataclass(slots=True)
class RecordedRequest:
    """One request captured by :class:`FakeTransport`."""

    method: str
    url: str
    headers: dict[str, str]
    stream: bool


class FakeTransport:
    """Scripted :class:`Transport` for tests and ``--dry-run`` verification.

    Routes are matched by exact URL first, then by substring, so a test can
    register ``"/route/v1/"`` once and satisfy every generated route request.
    A route may be a :class:`Response`, a callable taking the
    :class:`RecordedRequest`, or a list consumed one entry per call (which is
    how retry and resume behaviour gets exercised).
    """

    def __init__(self, routes: dict[str, Any] | None = None) -> None:
        self.routes: dict[str, Any] = dict(routes or {})
        self.requests: list[RecordedRequest] = []

    def add(self, url_fragment: str, response: Any) -> None:
        """Register a response (or response sequence) for a URL fragment."""
        self.routes[url_fragment] = response

    def _match(self, url: str) -> Any:
        if url in self.routes:
            return self.routes[url]
        for fragment, value in self.routes.items():
            if fragment in url:
                return value
        raise AssertionError(f"FakeTransport has no route for {url!r}")

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        stream: bool = False,
        timeout: float = 30.0,
    ) -> Response:
        """Return the scripted response and record the call for assertions."""
        record = RecordedRequest(method=method, url=url, headers=dict(headers or {}), stream=stream)
        self.requests.append(record)
        value = self._match(url)
        if isinstance(value, list):
            if not value:
                raise AssertionError(f"FakeTransport exhausted responses for {url!r}")
            value = value.pop(0)
        if callable(value):
            value = value(record)
        if not isinstance(value, Response):
            raise AssertionError(f"FakeTransport route for {url!r} produced {type(value)!r}")
        return value
