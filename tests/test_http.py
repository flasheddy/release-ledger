"""Offline transport tests for the feed fetcher."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import httpx
import pytest

from release_ledger.exit_codes import EXIT_SCHEMA_ERROR, EXIT_UNAVAILABLE
from release_ledger.http import (
    MAX_RETRY_AFTER_SECONDS,
    CachedValidators,
    FeedFetcher,
    FetchError,
)
from release_ledger.models import SettingsConfig, ToolConfig

ACCEPT = (
    "application/atom+xml, application/rss+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5"
)
LAST_MODIFIED = "Wed, 21 Oct 2015 07:28:00 GMT"
NEW_LAST_MODIFIED = "Thu, 22 Oct 2015 07:28:00 GMT"
FIXED_NOW = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)


class _SpyLock(asyncio.Lock):
    def __init__(self, observed: list[bool], semaphore: asyncio.Semaphore) -> None:
        super().__init__()
        self._observed = observed
        self._semaphore = semaphore

    async def __aenter__(self) -> None:
        self._observed.append(self._semaphore.locked())
        await super().__aenter__()


class _SpyStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.iterated = False
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        self.iterated = True
        for chunk in self.chunks:
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


def _settings(**overrides: object) -> SettingsConfig:
    data: dict[str, object] = {
        "output_dir": "out",
        "state_db": "out/state.db",
        "allowed_hosts": ["github.com", "cachyos.org"],
        "user_agent": "release-ledger-test/1.0",
        "min_interval_seconds": 0.0,
    }
    data.update(overrides)
    return SettingsConfig.model_validate(data)


def _tool(
    name: str = "uv",
    *,
    feed_url: str = "https://github.com/astral-sh/uv/releases.atom",
) -> ToolConfig:
    return ToolConfig.model_validate(
        {
            "name": name,
            "tier": "core",
            "feed_url": feed_url,
            "format": "atom",
            "origin": "bootstrap",
        }
    )


async def _ok_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=b"ok", request=request)


def test_client_configuration() -> None:
    async def scenario() -> None:
        fetcher = FeedFetcher(_settings(), transport=httpx.MockTransport(_ok_handler))
        try:
            assert fetcher._client.trust_env is False
            assert fetcher._client.follow_redirects is False
            assert fetcher._client.timeout == httpx.Timeout(20.0)
        finally:
            await fetcher.aclose()
            await fetcher.aclose()

    asyncio.run(scenario())


def test_request_headers() -> None:
    async def scenario() -> None:
        requests: list[httpx.Request] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, content=b"ok", request=request)

        async with FeedFetcher(_settings(), transport=httpx.MockTransport(handler)) as fetcher:
            await fetcher.fetch(_tool())

        assert len(requests) == 1
        headers = requests[0].headers
        assert headers["User-Agent"] == "release-ledger-test/1.0"
        assert headers["Accept"] == ACCEPT
        assert headers["Accept-Encoding"] == "gzip, deflate"

    asyncio.run(scenario())


def test_semaphore_acquired_before_host_lock() -> None:
    async def scenario() -> None:
        observed: list[bool] = []
        async with FeedFetcher(
            _settings(max_concurrency=1), transport=httpx.MockTransport(_ok_handler)
        ) as fetcher:
            pacer = fetcher._pacer_for("github.com")
            pacer.lock = _SpyLock(observed, fetcher._semaphore)
            await fetcher.fetch(_tool())

        assert observed == [True]

    asyncio.run(scenario())


def test_global_concurrency_cap() -> None:
    async def scenario() -> None:
        active = 0
        peak = 0

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            active -= 1
            return httpx.Response(200, content=b"ok", request=request)

        hosts = [f"h{index}.example.com" for index in range(6)]
        tools = [
            _tool(f"tool{index}", feed_url=f"https://{host}/feed")
            for index, host in enumerate(hosts)
        ]
        settings = _settings(
            allowed_hosts=hosts,
            max_concurrency=2,
            min_interval_seconds=0.0,
        )
        async with FeedFetcher(settings, transport=httpx.MockTransport(handler)) as fetcher:
            await asyncio.gather(*(fetcher.fetch(tool) for tool in tools))

        assert peak == 2

    asyncio.run(scenario())


def test_per_host_monotonic_pacing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        values = iter([100.0, 100.1, 100.2])
        sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        monkeypatch.setattr("release_ledger.http._monotonic", lambda: next(values))
        monkeypatch.setattr("release_ledger.http._sleep", fake_sleep)

        settings = _settings(min_interval_seconds=0.5)
        first = _tool("first", feed_url="https://github.com/a/releases.atom")
        second = _tool("second", feed_url="https://github.com/b/releases.atom")
        other = _tool("other", feed_url="https://cachyos.org/rss.xml")
        async with FeedFetcher(settings, transport=httpx.MockTransport(_ok_handler)) as fetcher:
            await fetcher.fetch(first)
            await fetcher.fetch(second)
            await fetcher.fetch(other)

        assert sleeps == [pytest.approx(0.4)]

    asyncio.run(scenario())


def test_weak_etag_and_last_modified_round_trip() -> None:
    async def scenario() -> None:
        requests: list[httpx.Request] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if len(requests) == 1:
                return httpx.Response(
                    200,
                    headers={"eTaG": 'W/"abc"', "lAsT-MoDiFiEd": LAST_MODIFIED},
                    content=b"body",
                    request=request,
                )
            assert request.headers["If-None-Match"] == 'W/"abc"'
            assert request.headers["If-Modified-Since"] == LAST_MODIFIED
            return httpx.Response(
                304,
                headers={"etag": 'W/"abc"', "last-modified": LAST_MODIFIED},
                request=request,
            )

        tool = _tool()
        async with FeedFetcher(_settings(), transport=httpx.MockTransport(handler)) as fetcher:
            first = await fetcher.fetch(tool)
            second = await fetcher.fetch(
                tool,
                cached=CachedValidators(
                    feed_url=tool.feed_url,
                    etag='W/"abc"',
                    last_modified=LAST_MODIFIED,
                ),
            )

        assert first.status == "ok"
        assert first.http_status == 200
        assert first.body == b"body"
        assert first.etag == 'W/"abc"'
        assert first.last_modified == LAST_MODIFIED
        assert second.status == "not_modified"
        assert second.http_status == 304
        assert second.body is None
        assert second.etag == 'W/"abc"'
        assert second.last_modified == LAST_MODIFIED

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("updated_headers", "expected_etag", "expected_last_modified"),
    [
        ({"ETag": 'W/"new"'}, 'W/"new"', LAST_MODIFIED),
        ({"Last-Modified": NEW_LAST_MODIFIED}, 'W/"old"', NEW_LAST_MODIFIED),
        (
            {"ETag": 'W/"new"', "Last-Modified": NEW_LAST_MODIFIED},
            'W/"new"',
            NEW_LAST_MODIFIED,
        ),
    ],
)
def test_valid_304_updates_validators(
    updated_headers: dict[str, str],
    expected_etag: str,
    expected_last_modified: str,
) -> None:
    async def scenario() -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(304, headers=updated_headers, request=request)

        tool = _tool()
        async with FeedFetcher(_settings(), transport=httpx.MockTransport(handler)) as fetcher:
            result = await fetcher.fetch(
                tool,
                cached=CachedValidators(
                    feed_url=tool.feed_url,
                    etag='W/"old"',
                    last_modified=LAST_MODIFIED,
                ),
            )

        assert result.etag == expected_etag
        assert result.last_modified == expected_last_modified

    asyncio.run(scenario())


def test_unexpected_304_without_validators() -> None:
    async def scenario() -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(304, request=request)

        async with FeedFetcher(_settings(), transport=httpx.MockTransport(handler)) as fetcher:
            with pytest.raises(FetchError) as raised:
                await fetcher.fetch(_tool())

        assert raised.value.exit_code == EXIT_UNAVAILABLE
        assert raised.value.http_status == 304

    asyncio.run(scenario())


def test_stale_validators_are_omitted_for_mismatched_feed_url() -> None:
    async def scenario() -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            assert "If-None-Match" not in request.headers
            assert "If-Modified-Since" not in request.headers
            return httpx.Response(304, request=request)

        tool = _tool()
        async with FeedFetcher(_settings(), transport=httpx.MockTransport(handler)) as fetcher:
            with pytest.raises(FetchError) as raised:
                await fetcher.fetch(
                    tool,
                    cached=CachedValidators(
                        feed_url="https://github.com/other/releases.atom",
                        etag='W/"stale"',
                        last_modified=LAST_MODIFIED,
                    ),
                )

        assert raised.value.exit_code == EXIT_UNAVAILABLE

    asyncio.run(scenario())


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect_statuses_are_followed(status: int) -> None:
    async def scenario() -> None:
        requests: list[httpx.Request] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if len(requests) == 1:
                return httpx.Response(
                    status,
                    headers={"Location": "https://github.com/next"},
                    request=request,
                )
            return httpx.Response(200, content=b"ok", request=request)

        tool = _tool(feed_url="https://github.com/start")
        async with FeedFetcher(_settings(), transport=httpx.MockTransport(handler)) as fetcher:
            result = await fetcher.fetch(tool)

        assert result.status == "ok"
        assert len(requests) == 2
        assert str(requests[1].url) == "https://github.com/next"

    asyncio.run(scenario())


def test_allowlisted_multi_hop_redirect() -> None:
    async def scenario() -> None:
        requests: list[httpx.Request] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path == "/a":
                return httpx.Response(
                    302,
                    headers={"Location": "https://cachyos.org/b"},
                    request=request,
                )
            if request.url.path == "/b":
                return httpx.Response(
                    301,
                    headers={"Location": "https://github.com/c"},
                    request=request,
                )
            return httpx.Response(200, content=b"ok", request=request)

        tool = _tool(feed_url="https://github.com/a")
        async with FeedFetcher(_settings(), transport=httpx.MockTransport(handler)) as fetcher:
            result = await fetcher.fetch(tool)

        assert result.status == "ok"
        assert [str(request.url) for request in requests] == [
            "https://github.com/a",
            "https://cachyos.org/b",
            "https://github.com/c",
        ]

    asyncio.run(scenario())


def test_conditional_validators_only_on_hop_zero() -> None:
    async def scenario() -> None:
        requests: list[httpx.Request] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if len(requests) == 1:
                assert request.headers["If-None-Match"] == 'W/"abc"'
                return httpx.Response(
                    302,
                    headers={"Location": "https://github.com/next"},
                    request=request,
                )
            assert "If-None-Match" not in request.headers
            assert "If-Modified-Since" not in request.headers
            return httpx.Response(200, content=b"ok", request=request)

        tool = _tool(feed_url="https://github.com/start")
        async with FeedFetcher(_settings(), transport=httpx.MockTransport(handler)) as fetcher:
            result = await fetcher.fetch(
                tool,
                cached=CachedValidators(
                    feed_url=tool.feed_url,
                    etag='W/"abc"',
                    last_modified=LAST_MODIFIED,
                ),
            )

        assert result.status == "ok"
        assert len(requests) == 2

    asyncio.run(scenario())


def test_min_interval_zero_redirect_relative_location() -> None:
    async def scenario() -> None:
        requests: list[httpx.Request] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if len(requests) == 1:
                return httpx.Response(
                    302,
                    headers={"Location": "/next"},
                    request=request,
                )
            return httpx.Response(200, content=b"ok", request=request)

        tool = _tool(feed_url="https://github.com/start")
        async with FeedFetcher(_settings(), transport=httpx.MockTransport(handler)) as fetcher:
            result = await fetcher.fetch(tool)

        assert result.status == "ok"
        assert str(requests[1].url) == "https://github.com/next"

    asyncio.run(scenario())


def test_max_redirects_zero_rejects_first_redirect() -> None:
    async def scenario() -> None:
        requests: list[httpx.Request] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                302,
                headers={"Location": "https://github.com/next"},
                request=request,
            )

        tool = _tool(feed_url="https://github.com/start")
        async with FeedFetcher(
            _settings(max_redirects=0), transport=httpx.MockTransport(handler)
        ) as fetcher:
            with pytest.raises(FetchError) as raised:
                await fetcher.fetch(tool)

        assert raised.value.exit_code == EXIT_UNAVAILABLE
        assert raised.value.http_status == 302
        assert len(requests) == 1

    asyncio.run(scenario())


def test_max_redirects_overflow() -> None:
    async def scenario() -> None:
        requests: list[httpx.Request] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path == "/start":
                return httpx.Response(
                    302,
                    headers={"Location": "https://github.com/one"},
                    request=request,
                )
            if request.url.path == "/one":
                return httpx.Response(
                    302,
                    headers={"Location": "https://github.com/two"},
                    request=request,
                )
            return httpx.Response(200, content=b"ok", request=request)

        tool = _tool(feed_url="https://github.com/start")
        async with FeedFetcher(
            _settings(max_redirects=1), transport=httpx.MockTransport(handler)
        ) as fetcher:
            with pytest.raises(FetchError) as raised:
                await fetcher.fetch(tool)

        assert raised.value.exit_code == EXIT_UNAVAILABLE
        assert len(requests) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("location", [None, "", "   "])
def test_missing_or_empty_location_fails(location: str | None) -> None:
    async def scenario() -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            headers = {} if location is None else {"Location": location}
            return httpx.Response(302, headers=headers, request=request)

        tool = _tool(feed_url="https://github.com/start")
        async with FeedFetcher(_settings(), transport=httpx.MockTransport(handler)) as fetcher:
            with pytest.raises(FetchError) as raised:
                await fetcher.fetch(tool)

        assert raised.value.exit_code == EXIT_UNAVAILABLE

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "location",
    [
        "http://github.com/next",
        "https://evil.com/next",
        "https://user:pass@github.com/next",
        "https://127.0.0.1/next",
    ],
)
def test_redirect_boundary_errors(location: str) -> None:
    async def scenario() -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"Location": location}, request=request)

        tool = _tool(feed_url="https://github.com/start")
        async with FeedFetcher(_settings(), transport=httpx.MockTransport(handler)) as fetcher:
            with pytest.raises(FetchError) as raised:
                await fetcher.fetch(tool)

        assert raised.value.exit_code == EXIT_SCHEMA_ERROR
        assert raised.value.http_status == 302

    asyncio.run(scenario())


@pytest.mark.parametrize("status", [204, 206, 300, 305, 306, 400, 404, 500])
def test_unexpected_statuses_fail_closed(status: int) -> None:
    async def scenario() -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status, content=b"", request=request)

        async with FeedFetcher(_settings(), transport=httpx.MockTransport(handler)) as fetcher:
            with pytest.raises(FetchError) as raised:
                await fetcher.fetch(_tool())

        assert raised.value.exit_code == EXIT_UNAVAILABLE
        assert raised.value.http_status == status

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "error",
    [
        httpx.ReadTimeout("timeout"),
        httpx.ConnectError("connect"),
        httpx.DecodingError("bad gzip"),
        httpx.StreamError("stream"),
    ],
)
def test_transport_errors(error: Exception) -> None:
    async def scenario() -> None:
        async def handler(_request: httpx.Request) -> httpx.Response:
            raise error

        async with FeedFetcher(_settings(), transport=httpx.MockTransport(handler)) as fetcher:
            with pytest.raises(FetchError) as raised:
                await fetcher.fetch(_tool())

        assert raised.value.exit_code == EXIT_UNAVAILABLE
        assert raised.value.http_status is None

    asyncio.run(scenario())


def test_content_length_precheck_aborts_before_stream() -> None:
    async def scenario() -> None:
        stream = _SpyStream([b"x" * 2048])

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"Content-Length": "2048"},
                stream=stream,
                request=request,
            )

        async with FeedFetcher(
            _settings(max_feed_bytes=1024), transport=httpx.MockTransport(handler)
        ) as fetcher:
            with pytest.raises(FetchError) as raised:
                await fetcher.fetch(_tool())

        assert raised.value.exit_code == EXIT_UNAVAILABLE
        assert raised.value.http_status == 200
        assert stream.iterated is False
        assert stream.closed is True

    asyncio.run(scenario())


def test_non_numeric_content_length_small_body_succeeds() -> None:
    async def scenario() -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"Content-Length": "unknown"},
                content=b"x" * 100,
                request=request,
            )

        async with FeedFetcher(
            _settings(max_feed_bytes=1024), transport=httpx.MockTransport(handler)
        ) as fetcher:
            result = await fetcher.fetch(_tool())

        assert result.status == "ok"
        assert result.body == b"x" * 100

    asyncio.run(scenario())


def test_streamed_cap_aborts_and_closes_stream() -> None:
    async def scenario() -> None:
        stream = _SpyStream([b"a" * 600, b"b" * 600])

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"Content-Length": "unknown"},
                stream=stream,
                request=request,
            )

        async with FeedFetcher(
            _settings(max_feed_bytes=1024), transport=httpx.MockTransport(handler)
        ) as fetcher:
            with pytest.raises(FetchError) as raised:
                await fetcher.fetch(_tool())

        assert raised.value.exit_code == EXIT_UNAVAILABLE
        assert raised.value.http_status == 200
        assert stream.iterated is True
        assert stream.closed is True

    asyncio.run(scenario())


def test_exact_cap_is_allowed() -> None:
    async def scenario() -> None:
        stream = _SpyStream([b"a" * 1024])

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"Content-Length": "unknown"},
                stream=stream,
                request=request,
            )

        async with FeedFetcher(
            _settings(max_feed_bytes=1024), transport=httpx.MockTransport(handler)
        ) as fetcher:
            result = await fetcher.fetch(_tool())

        assert result.body is not None
        assert len(result.body) == 1024

    asyncio.run(scenario())


def test_retry_after_constant_is_thirty_seconds() -> None:
    assert MAX_RETRY_AFTER_SECONDS == 30.0


@pytest.mark.parametrize("status", [429, 503])
def test_retry_after_integer_retries_once(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
) -> None:
    async def scenario() -> None:
        requests: list[httpx.Request] = []
        sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if len(requests) == 1:
                return httpx.Response(
                    status,
                    headers={"Retry-After": "2"},
                    request=request,
                )
            return httpx.Response(200, content=b"ok", request=request)

        monkeypatch.setattr("release_ledger.http._sleep", fake_sleep)
        async with FeedFetcher(_settings(), transport=httpx.MockTransport(handler)) as fetcher:
            result = await fetcher.fetch(_tool())

        assert result.status == "ok"
        assert sleeps == [2.0]
        assert len(requests) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("retry_after", "expected_delay"),
    [
        ("Fri, 04 Dec 2026 12:00:05 GMT", 5.0),
        ("Fri, 04 Dec 2026 20:00:05 +0800", 5.0),
        ("Fri, 04 Dec 2026 12:00:05 -0000", 5.0),
    ],
)
def test_retry_after_http_date(
    monkeypatch: pytest.MonkeyPatch,
    retry_after: str,
    expected_delay: float,
) -> None:
    async def scenario() -> None:
        requests: list[httpx.Request] = []
        sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if len(requests) == 1:
                return httpx.Response(429, headers={"Retry-After": retry_after}, request=request)
            return httpx.Response(200, content=b"ok", request=request)

        monkeypatch.setattr("release_ledger.http._utcnow", lambda: FIXED_NOW)
        monkeypatch.setattr("release_ledger.http._sleep", fake_sleep)
        async with FeedFetcher(_settings(), transport=httpx.MockTransport(handler)) as fetcher:
            result = await fetcher.fetch(_tool())

        assert result.status == "ok"
        assert sleeps == [expected_delay]

    asyncio.run(scenario())


def test_retry_after_http_date_exceeds_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                429,
                headers={"Retry-After": "Fri, 04 Dec 2026 12:00:31 GMT"},
                request=request,
            )

        monkeypatch.setattr("release_ledger.http._utcnow", lambda: FIXED_NOW)
        monkeypatch.setattr("release_ledger.http._sleep", fake_sleep)
        async with FeedFetcher(_settings(), transport=httpx.MockTransport(handler)) as fetcher:
            with pytest.raises(FetchError) as raised:
                await fetcher.fetch(_tool())

        assert raised.value.exit_code == EXIT_UNAVAILABLE
        assert sleeps == []

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "retry_after",
    [
        None,
        "-5",
        "2.5",
        "Fri, 04 Dec 2026 12:00:05",
        "not a date GMT",
        "Fri, 32 Dec 2026 12:00:05 GMT",
    ],
)
def test_invalid_retry_after_fails_without_sleeping(
    monkeypatch: pytest.MonkeyPatch,
    retry_after: str | None,
) -> None:
    async def scenario() -> None:
        sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        async def handler(request: httpx.Request) -> httpx.Response:
            headers = {} if retry_after is None else {"Retry-After": retry_after}
            return httpx.Response(429, headers=headers, request=request)

        monkeypatch.setattr("release_ledger.http._utcnow", lambda: FIXED_NOW)
        monkeypatch.setattr("release_ledger.http._sleep", fake_sleep)
        async with FeedFetcher(_settings(), transport=httpx.MockTransport(handler)) as fetcher:
            with pytest.raises(FetchError) as raised:
                await fetcher.fetch(_tool())

        assert raised.value.exit_code == EXIT_UNAVAILABLE
        assert sleeps == []

    asyncio.run(scenario())


@pytest.mark.parametrize(("retry_after", "allowed"), [("30", True), ("31", False)])
def test_retry_after_cap_boundary(
    monkeypatch: pytest.MonkeyPatch,
    retry_after: str,
    allowed: bool,
) -> None:
    async def scenario() -> None:
        requests: list[httpx.Request] = []
        sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if len(requests) == 1:
                return httpx.Response(503, headers={"Retry-After": retry_after}, request=request)
            return httpx.Response(200, content=b"ok", request=request)

        monkeypatch.setattr("release_ledger.http._sleep", fake_sleep)
        async with FeedFetcher(_settings(), transport=httpx.MockTransport(handler)) as fetcher:
            if allowed:
                result = await fetcher.fetch(_tool())
                assert result.status == "ok"
            else:
                with pytest.raises(FetchError) as raised:
                    await fetcher.fetch(_tool())
                assert raised.value.exit_code == EXIT_UNAVAILABLE
                assert sleeps == []

        if allowed:
            assert sleeps == [30.0]

    asyncio.run(scenario())


@pytest.mark.parametrize("retry_status", [302, 503])
def test_retry_non_success_status_fails(
    monkeypatch: pytest.MonkeyPatch,
    retry_status: int,
) -> None:
    async def scenario() -> None:
        requests: list[httpx.Request] = []
        sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if len(requests) == 1:
                return httpx.Response(429, headers={"Retry-After": "1"}, request=request)
            headers = {"Location": "https://github.com/next"} if retry_status == 302 else {}
            return httpx.Response(retry_status, headers=headers, request=request)

        monkeypatch.setattr("release_ledger.http._sleep", fake_sleep)
        async with FeedFetcher(_settings(), transport=httpx.MockTransport(handler)) as fetcher:
            with pytest.raises(FetchError) as raised:
                await fetcher.fetch(_tool())

        assert raised.value.exit_code == EXIT_UNAVAILABLE
        assert sleeps == [1.0]
        assert len(requests) == 2

    asyncio.run(scenario())


def test_retry_304_with_validators_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        requests: list[httpx.Request] = []

        async def fake_sleep(delay: float) -> None:
            assert delay == 1.0

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if len(requests) == 1:
                return httpx.Response(429, headers={"Retry-After": "1"}, request=request)
            return httpx.Response(304, request=request)

        tool = _tool()
        monkeypatch.setattr("release_ledger.http._sleep", fake_sleep)
        async with FeedFetcher(_settings(), transport=httpx.MockTransport(handler)) as fetcher:
            result = await fetcher.fetch(
                tool,
                cached=CachedValidators(
                    feed_url=tool.feed_url,
                    etag='W/"abc"',
                    last_modified=None,
                ),
            )

        assert result.status == "not_modified"
        assert result.etag == 'W/"abc"'

    asyncio.run(scenario())


def test_retry_reissues_current_redirect_hop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        requests: list[httpx.Request] = []
        sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path == "/feed":
                return httpx.Response(
                    302,
                    headers={"Location": "https://github.com/hop"},
                    request=request,
                )
            if len(requests) == 2:
                return httpx.Response(429, headers={"Retry-After": "1"}, request=request)
            return httpx.Response(200, content=b"ok", request=request)

        monkeypatch.setattr("release_ledger.http._sleep", fake_sleep)
        tool = _tool(feed_url="https://github.com/feed")
        async with FeedFetcher(_settings(), transport=httpx.MockTransport(handler)) as fetcher:
            result = await fetcher.fetch(tool)

        assert result.status == "ok"
        assert [str(request.url) for request in requests] == [
            "https://github.com/feed",
            "https://github.com/hop",
            "https://github.com/hop",
        ]
        assert sleeps == [1.0]

    asyncio.run(scenario())


def test_retry_after_only_sleeps_once(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        requests: list[httpx.Request] = []
        sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(429, headers={"Retry-After": "1"}, request=request)

        monkeypatch.setattr("release_ledger.http._sleep", fake_sleep)
        async with FeedFetcher(_settings(), transport=httpx.MockTransport(handler)) as fetcher:
            with pytest.raises(FetchError) as raised:
                await fetcher.fetch(_tool())

        assert raised.value.exit_code == EXIT_UNAVAILABLE
        assert sleeps == [1.0]
        assert len(requests) == 2

    asyncio.run(scenario())
