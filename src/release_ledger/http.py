"""Async HTTP transport with manual redirects, pacing, and size caps."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from email.utils import parsedate_tz
from time import monotonic as _monotonic
from typing import Literal, Self
from urllib.parse import urljoin, urlsplit

import httpx

from release_ledger.boundary import BoundaryError, normalize_host, validate_https_url
from release_ledger.exit_codes import EXIT_SCHEMA_ERROR, EXIT_UNAVAILABLE
from release_ledger.models import SettingsConfig, ToolConfig

MAX_RETRY_AFTER_SECONDS = 30.0

_ACCEPT = (
    "application/atom+xml, application/rss+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5"
)
_ACCEPT_ENCODING = "gzip, deflate"
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_RETRY_STATUSES = frozenset({429, 503})
_TRAILING_ZONE_RE = re.compile(
    r"\s(?:[+-]\d{4}|UT|GMT|UTC|EST|EDT|CST|CDT|MST|MDT|PST|PDT|Z)$",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class CachedValidators:
    """Previously stored conditional-fetch validators."""

    feed_url: str
    etag: str | None = None
    last_modified: str | None = None


@dataclass(frozen=True, slots=True)
class FetchResult:
    """Terminal result for one logical feed fetch."""

    status: Literal["ok", "not_modified"]
    http_status: int
    body: bytes | None
    etag: str | None
    last_modified: str | None


@dataclass(frozen=True, slots=True)
class _RawResponse:
    status: int
    body: bytes
    etag: str | None
    last_modified: str | None
    location: str | None
    retry_after: str | None


@dataclass(slots=True)
class _HostPacer:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_started_monotonic: float | None = None


class FetchError(Exception):
    """A classified transport or redirect failure."""

    exit_code: int
    http_status: int | None

    def __init__(
        self,
        message: str,
        *,
        exit_code: int,
        http_status: int | None = None,
    ) -> None:
        self.exit_code = exit_code
        self.http_status = http_status
        super().__init__(message)


class FeedFetcher:
    """Shared async HTTP client for all configured feed tools."""

    def __init__(
        self,
        settings: SettingsConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._semaphore = asyncio.Semaphore(settings.max_concurrency)
        self._pacers: dict[str, _HostPacer] = {}
        self._client = httpx.AsyncClient(
            follow_redirects=False,
            trust_env=False,
            timeout=httpx.Timeout(settings.timeout_seconds),
            headers={
                "User-Agent": settings.user_agent,
                "Accept": _ACCEPT,
                "Accept-Encoding": _ACCEPT_ENCODING,
            },
            transport=transport,
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def fetch(
        self,
        tool: ToolConfig,
        *,
        cached: CachedValidators | None = None,
    ) -> FetchResult:
        """Fetch one feed, following redirects and honoring one retry."""
        try:
            return await self._fetch(tool, cached=cached)
        except FetchError:
            raise
        except (httpx.HTTPError, httpx.StreamError) as exc:
            raise FetchError(
                f"transport failure for tool {tool.name}: {exc}",
                exit_code=EXIT_UNAVAILABLE,
            ) from exc

    async def _fetch(
        self,
        tool: ToolConfig,
        *,
        cached: CachedValidators | None,
    ) -> FetchResult:
        validators = cached if cached and cached.feed_url == tool.feed_url else None
        current_url = tool.feed_url
        redirects = 0
        retried = False

        while True:
            headers = _conditional_headers(validators) if redirects == 0 else {}
            response = await self._request(current_url, headers)
            if retried and response.status not in {200, 304}:
                raise self._unexpected(tool, response.status)

            if response.status == 304:
                if not headers:
                    raise self._unexpected(tool, response.status)
                return FetchResult(
                    status="not_modified",
                    http_status=response.status,
                    body=None,
                    etag=response.etag if response.etag is not None else _cached_etag(validators),
                    last_modified=response.last_modified
                    if response.last_modified is not None
                    else _cached_last_modified(validators),
                )

            if response.status == 200:
                return FetchResult(
                    status="ok",
                    http_status=response.status,
                    body=response.body,
                    etag=response.etag,
                    last_modified=response.last_modified,
                )

            if response.status in _RETRY_STATUSES and not retried:
                delay = _parse_retry_after(response.retry_after)
                await _sleep(delay)
                retried = True
                continue

            if response.status in _REDIRECT_STATUSES:
                if redirects + 1 > self._settings.max_redirects:
                    raise FetchError(
                        f"too many redirects for tool {tool.name}",
                        exit_code=EXIT_UNAVAILABLE,
                        http_status=response.status,
                    )
                current_url = self._redirect_target(tool, current_url, response)
                redirects += 1
                continue

            raise self._unexpected(tool, response.status)

    def _redirect_target(
        self,
        tool: ToolConfig,
        current_url: str,
        response: _RawResponse,
    ) -> str:
        location = (response.location or "").strip()
        if not location:
            raise self._unexpected(tool, response.status)
        next_url = urljoin(current_url, location)
        try:
            validate_https_url(
                next_url,
                context=f"tools[{tool.name}].feed_url redirect",
                allowed_hosts=self._settings.allowed_hosts,
            )
        except BoundaryError as exc:
            raise FetchError(
                str(exc),
                exit_code=EXIT_SCHEMA_ERROR,
                http_status=response.status,
            ) from exc
        return next_url

    async def _request(self, url: str, headers: dict[str, str]) -> _RawResponse:
        hostname = urlsplit(url).hostname
        if hostname is None:
            raise FetchError(
                f"feed URL has no hostname: {url}",
                exit_code=EXIT_SCHEMA_ERROR,
            )
        try:
            host = normalize_host(hostname, context="feed host")
        except BoundaryError as exc:
            raise FetchError(str(exc), exit_code=EXIT_SCHEMA_ERROR) from exc

        async with self._semaphore:
            pacer = self._pacer_for(host)
            async with pacer.lock:
                await self._wait_for_pacing(pacer)
                async with self._client.stream("GET", url, headers=headers) as response:
                    return await self._read_response(response)

    def _pacer_for(self, host: str) -> _HostPacer:
        pacer = self._pacers.get(host)
        if pacer is None:
            pacer = _HostPacer()
            self._pacers[host] = pacer
        return pacer

    async def _wait_for_pacing(self, pacer: _HostPacer) -> None:
        now = _monotonic()
        interval = float(self._settings.min_interval_seconds)
        if pacer.last_started_monotonic is not None:
            remaining = interval - (now - pacer.last_started_monotonic)
            if remaining > 0:
                await _sleep(remaining)
                now += remaining
        pacer.last_started_monotonic = now

    async def _read_response(self, response: httpx.Response) -> _RawResponse:
        status = response.status_code
        body = b""
        if status == 200:
            self._check_content_length(response)
            body = await self._read_capped(response)
        return _RawResponse(
            status=status,
            body=body,
            etag=response.headers.get("etag"),
            last_modified=response.headers.get("last-modified"),
            location=response.headers.get("location"),
            retry_after=response.headers.get("retry-after"),
        )

    def _check_content_length(self, response: httpx.Response) -> None:
        raw = response.headers.get("content-length")
        if raw is None or not raw.isdigit():
            return
        if int(raw) > self._settings.max_feed_bytes:
            raise FetchError(
                "feed exceeds max_feed_bytes",
                exit_code=EXIT_UNAVAILABLE,
                http_status=response.status_code,
            )

    async def _read_capped(self, response: httpx.Response) -> bytes:
        chunks: list[bytes] = []
        total_bytes = 0
        async for chunk in response.aiter_bytes():
            total_bytes += len(chunk)
            if total_bytes > self._settings.max_feed_bytes:
                raise FetchError(
                    "feed exceeds max_feed_bytes",
                    exit_code=EXIT_UNAVAILABLE,
                    http_status=response.status_code,
                )
            chunks.append(chunk)
        return b"".join(chunks)

    @staticmethod
    def _unexpected(tool: ToolConfig, status: int) -> FetchError:
        return FetchError(
            f"unexpected HTTP status {status} for tool {tool.name}",
            exit_code=EXIT_UNAVAILABLE,
            http_status=status,
        )


def _conditional_headers(validators: CachedValidators | None) -> dict[str, str]:
    headers: dict[str, str] = {}
    if validators is None:
        return headers
    if validators.etag is not None:
        headers["If-None-Match"] = validators.etag
    if validators.last_modified is not None:
        headers["If-Modified-Since"] = validators.last_modified
    return headers


def _cached_etag(validators: CachedValidators | None) -> str | None:
    return validators.etag if validators is not None else None


def _cached_last_modified(validators: CachedValidators | None) -> str | None:
    return validators.last_modified if validators is not None else None


def _parse_retry_after(raw_header: str | None) -> float:
    if raw_header is None:
        raise FetchError("missing Retry-After", exit_code=EXIT_UNAVAILABLE)
    raw = raw_header.strip()
    if raw.isascii() and raw.isdigit():
        delay = float(raw)
    else:
        if _TRAILING_ZONE_RE.search(raw) is None:
            raise FetchError(
                "Retry-After must include an explicit timezone",
                exit_code=EXIT_UNAVAILABLE,
            )
        parts = parsedate_tz(raw)
        if parts is None or parts[9] is None:
            raise FetchError("invalid Retry-After", exit_code=EXIT_UNAVAILABLE)
        try:
            retry_at = datetime(
                *parts[:6],
                tzinfo=timezone(timedelta(seconds=parts[9])),
            )
        except ValueError as exc:
            raise FetchError(
                "invalid Retry-After calendar date",
                exit_code=EXIT_UNAVAILABLE,
            ) from exc
        delay = max(0.0, (retry_at.astimezone(UTC) - _utcnow()).total_seconds())
    if delay > MAX_RETRY_AFTER_SECONDS:
        raise FetchError(
            "Retry-After exceeds MAX_RETRY_AFTER_SECONDS",
            exit_code=EXIT_UNAVAILABLE,
        )
    return delay


async def _sleep(delay: float) -> None:
    await asyncio.sleep(delay)


def _utcnow() -> datetime:
    return datetime.now(UTC)


__all__ = [
    "MAX_RETRY_AFTER_SECONDS",
    "CachedValidators",
    "FeedFetcher",
    "FetchError",
    "FetchResult",
]
