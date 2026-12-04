"""Offline storage, sync, report-query, and fault-injection tests."""

from __future__ import annotations

import json
import socket
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from html import escape
from pathlib import Path

import httpx
import pytest

from release_ledger import cli as cli_module
from release_ledger import storage
from release_ledger.cli import main
from release_ledger.exit_codes import (
    EXIT_EMPTY_BATCH,
    EXIT_EX_USAGE,
    EXIT_SCHEMA_ERROR,
    EXIT_SUCCESS,
    EXIT_UNAVAILABLE,
)
from release_ledger.feeds import content_hash
from release_ledger.storage import (
    StorageError,
    ack,
    plan_release_counts,
    read_digest,
    read_status,
    read_sync_cache,
    sync,
)

FIXED_TS = "2026-12-04T12:00:00Z"
SECOND_TS = "2026-12-04T12:00:05Z"
THIRD_TS = "2026-12-04T12:00:10Z"
FOURTH_TS = "2026-12-04T12:00:15Z"
ATOM_NS = "http://www.w3.org/2005/Atom"


@pytest.fixture(autouse=True)
def _block_live_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    def blocked(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("live network access is forbidden in tests")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)


@dataclass(frozen=True)
class _ToolSpec:
    name: str
    enabled: bool = True
    feed_url: str | None = None


@dataclass(frozen=True)
class _Entry:
    tag: str
    title: str | None = None
    body: str = "<p>Notes</p>"
    published_at: str = "2026-12-01T00:00:00Z"
    release_id: str | None = None


@dataclass(frozen=True)
class _Route:
    status: int = 200
    body: bytes = b""
    headers: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class _BatchCase:
    route: _Route
    expected_exit: int
    expected_status: str


def _feed_url(name: str) -> str:
    return f"https://github.com/example/{name}/releases.atom"


def _write_manifest(
    tmp_path: Path,
    specs: Sequence[_ToolSpec],
    *,
    state_name: str = "state.db",
    output_name: str = "out",
) -> tuple[Path, Path, Path]:
    output_dir = tmp_path / output_name
    state_db = output_dir / state_name
    lines = [
        "[settings]",
        f"output_dir = {json.dumps(output_dir.as_posix())}",
        f"state_db = {json.dumps(state_db.as_posix())}",
        'allowed_hosts = ["github.com"]',
        'user_agent = "release-ledger-test/1.0"',
        "min_interval_seconds = 0.0",
        "",
    ]
    for spec in specs:
        lines.extend(
            [
                "[[tools]]",
                f"name = {json.dumps(spec.name)}",
                'tier = "core"',
                f"enabled = {str(spec.enabled).lower()}",
                f"feed_url = {json.dumps(spec.feed_url or _feed_url(spec.name))}",
                'format = "atom"',
                'origin = "bootstrap"',
                "",
            ]
        )
    manifest = tmp_path / "tools.toml"
    manifest.write_text("\n".join(lines), encoding="utf-8")
    return manifest, output_dir, state_db


def _atom_feed(entries: Sequence[_Entry], *, repo: str = "example/uv") -> bytes:
    items: list[str] = []
    for entry in entries:
        title = entry.title or entry.tag
        release_id = entry.release_id or f"tag:github.com,2008:Repository/1/{entry.tag}"
        url = f"https://github.com/{repo}/releases/tag/{entry.tag}"
        items.append(
            "<entry>"
            f"<id>{escape(release_id)}</id>"
            f"<title>{escape(title)}</title>"
            f'<link href="{escape(url)}" rel="alternate" type="text/html"/>'
            f"<published>{entry.published_at}</published>"
            f'<content type="html">{escape(entry.body)}</content>'
            "</entry>"
        )
    document = (
        f'<?xml version="1.0" encoding="utf-8"?><feed xmlns="{ATOM_NS}">{"".join(items)}</feed>'
    )
    return document.encode("utf-8")


def _transport(
    routes: dict[str, _Route],
    calls: list[str] | None = None,
) -> httpx.MockTransport:
    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if calls is not None:
            calls.append(url)
        route = routes.get(url)
        if route is None:
            return httpx.Response(404, request=request)
        return httpx.Response(
            route.status,
            content=route.body,
            headers=dict(route.headers),
            request=request,
        )

    return httpx.MockTransport(handler)


def _freeze_clock(monkeypatch: pytest.MonkeyPatch, timestamps: Sequence[str]) -> None:
    values = iter(timestamps)
    last = timestamps[-1]

    def now() -> str:
        try:
            return next(values)
        except StopIteration:
            return last

    monkeypatch.setattr(cli_module, "_utcnow", now)


def _run_sync(
    manifest: Path,
    transport: httpx.AsyncBaseTransport,
    *extra: str,
) -> int:
    return main(["--manifest", str(manifest), "sync", *extra], transport=transport)


def _query(
    state_db: Path,
    sql: str,
    parameters: tuple[object, ...] = (),
) -> list[tuple[object, ...]]:
    connection = sqlite3.connect(state_db)
    try:
        return [tuple(row) for row in connection.execute(sql, parameters)]
    finally:
        connection.close()


def _snapshot(state_db: Path) -> dict[str, list[tuple[object, ...]]]:
    return {
        "version": _query(state_db, "PRAGMA user_version"),
        "tools": _query(state_db, "SELECT * FROM tools ORDER BY name"),
        "releases": _query(state_db, "SELECT * FROM releases ORDER BY tool, release_id"),
        "sync_runs": _query(state_db, "SELECT * FROM sync_runs ORDER BY run_id"),
    }


def _bare_db(tmp_path: Path) -> Path:
    state_db = tmp_path / "out" / "state.db"
    sync(
        output_dir=state_db.parent,
        state_db=state_db,
        records=(),
        started_at=FIXED_TS,
        finished_at=FIXED_TS,
        tools_requested=(),
        init_ack=False,
        exit_code=EXIT_SUCCESS,
    )
    return state_db


def _insert_tool(connection: sqlite3.Connection, **overrides: object) -> None:
    values: dict[str, object] = {
        "name": "uv",
        "tier": "core",
        "format": "atom",
        "origin": "bootstrap",
        "feed_url": "https://github.com/example/uv/releases.atom",
        "last_status": "ok",
        "last_checked_at": None,
        "last_synced_at": None,
        "last_error": None,
    }
    values.update(overrides)
    connection.execute(
        "INSERT INTO tools (name, tier, format, origin, feed_url, last_status, "
        "last_checked_at, last_synced_at, last_error) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            values["name"],
            values["tier"],
            values["format"],
            values["origin"],
            values["feed_url"],
            values["last_status"],
            values["last_checked_at"],
            values["last_synced_at"],
            values["last_error"],
        ),
    )


def _insert_release(connection: sqlite3.Connection, **overrides: object) -> None:
    values: dict[str, object] = {
        "tool": "uv",
        "release_id": "release-1",
        "tag": "v1",
        "title": "v1",
        "url": "https://github.com/example/uv/releases/tag/v1",
        "published_at": "2026-12-01T00:00:00Z",
        "body_md": "Notes",
        "content_hash": "a" * 64,
        "first_seen_at": "2026-12-04T00:00:00Z",
        "acked_at": None,
    }
    values.update(overrides)
    connection.execute(
        "INSERT INTO releases (tool, release_id, tag, title, url, published_at, body_md, "
        "content_hash, first_seen_at, acked_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            values["tool"],
            values["release_id"],
            values["tag"],
            values["title"],
            values["url"],
            values["published_at"],
            values["body_md"],
            values["content_hash"],
            values["first_seen_at"],
            values["acked_at"],
        ),
    )


def _insert_sync_run(connection: sqlite3.Connection, **overrides: object) -> None:
    values: dict[str, object] = {
        "run_id": 1,
        "started_at": FIXED_TS,
        "finished_at": FIXED_TS,
        "exit_code": EXIT_SUCCESS,
        "tools_requested": "[]",
        "tools_checked": 0,
        "tools_succeeded": 0,
        "tools_not_modified": 0,
        "tools_failed": 0,
        "releases_inserted": 0,
        "releases_updated": 0,
        "error_summary": None,
    }
    values.update(overrides)
    connection.execute(
        "INSERT INTO sync_runs (run_id, started_at, finished_at, exit_code, tools_requested, "
        "tools_checked, tools_succeeded, tools_not_modified, tools_failed, releases_inserted, "
        "releases_updated, error_summary) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        tuple(values.values()),
    )


def test_pragma_user_version_and_strict_tables(tmp_path: Path) -> None:
    state_db = _bare_db(tmp_path)
    assert _query(state_db, "PRAGMA user_version") == [(1,)]
    strict = {
        str(row[1]): row[5]
        for row in _query(state_db, "PRAGMA table_list")
        if row[1] in {"tools", "releases", "sync_runs"}
    }
    assert strict == {"tools": 1, "releases": 1, "sync_runs": 1}


@pytest.mark.parametrize(
    ("table", "expected"),
    [
        (
            "tools",
            [
                ("name", "TEXT", 1, 1),
                ("tier", "TEXT", 1, 0),
                ("format", "TEXT", 1, 0),
                ("origin", "TEXT", 1, 0),
                ("feed_url", "TEXT", 1, 0),
                ("etag", "TEXT", 0, 0),
                ("last_modified", "TEXT", 0, 0),
                ("last_checked_at", "TEXT", 0, 0),
                ("last_synced_at", "TEXT", 0, 0),
                ("last_status", "TEXT", 1, 0),
                ("last_error", "TEXT", 0, 0),
            ],
        ),
        (
            "releases",
            [
                ("tool", "TEXT", 1, 1),
                ("release_id", "TEXT", 1, 2),
                ("tag", "TEXT", 1, 0),
                ("title", "TEXT", 1, 0),
                ("url", "TEXT", 1, 0),
                ("published_at", "TEXT", 1, 0),
                ("body_md", "TEXT", 1, 0),
                ("content_hash", "TEXT", 1, 0),
                ("first_seen_at", "TEXT", 1, 0),
                ("acked_at", "TEXT", 0, 0),
            ],
        ),
        (
            "sync_runs",
            [
                ("run_id", "INTEGER", 0, 1),
                ("started_at", "TEXT", 1, 0),
                ("finished_at", "TEXT", 1, 0),
                ("exit_code", "INTEGER", 1, 0),
                ("tools_requested", "TEXT", 1, 0),
                ("tools_checked", "INTEGER", 1, 0),
                ("tools_succeeded", "INTEGER", 1, 0),
                ("tools_not_modified", "INTEGER", 1, 0),
                ("tools_failed", "INTEGER", 1, 0),
                ("releases_inserted", "INTEGER", 1, 0),
                ("releases_updated", "INTEGER", 1, 0),
                ("error_summary", "TEXT", 0, 0),
            ],
        ),
    ],
)
def test_table_column_contract(
    table: str,
    expected: list[tuple[str, str, int, int]],
    tmp_path: Path,
) -> None:
    state_db = _bare_db(tmp_path)
    actual = [
        (str(row[1]), str(row[2]), row[3], row[5])
        for row in _query(state_db, f"PRAGMA table_info({table})")
    ]
    assert actual == expected


def test_release_foreign_key_cascade_and_index(tmp_path: Path) -> None:
    state_db = _bare_db(tmp_path)
    connection = sqlite3.connect(state_db)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        _insert_tool(connection)
        _insert_release(connection)
        foreign_keys = connection.execute("PRAGMA foreign_key_list(releases)").fetchall()
        assert foreign_keys == [(0, 0, "tools", "tool", "name", "NO ACTION", "CASCADE", "NONE")]
        index_names = {
            str(row[1]) for row in connection.execute("PRAGMA index_list(releases)").fetchall()
        }
        assert "idx_releases_unacked" in index_names
        index_columns = [
            str(row[2])
            for row in connection.execute("PRAGMA index_info(idx_releases_unacked)").fetchall()
        ]
        assert index_columns == ["acked_at", "published_at", "tool", "release_id"]
        connection.execute("DELETE FROM tools WHERE name = 'uv'")
        assert connection.execute("SELECT COUNT(*) FROM releases").fetchone() == (0,)
    finally:
        connection.close()


@pytest.mark.parametrize(
    "overrides",
    [
        {"name": ""},
        {"name": b"uv"},
        {"tier": "other"},
        {"format": "json"},
        {"origin": "other"},
        {"feed_url": "http://github.com/x"},
        {"last_status": "never_synced"},
        {"last_checked_at": "short"},
        {"last_synced_at": "short"},
    ],
)
def test_tools_check_constraints(
    overrides: dict[str, object],
    tmp_path: Path,
) -> None:
    state_db = _bare_db(tmp_path)
    connection = sqlite3.connect(state_db)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            _insert_tool(connection, **overrides)
    finally:
        connection.close()


@pytest.mark.parametrize(
    "overrides",
    [
        {"tool": "missing"},
        {"tool": 1},
        {"release_id": ""},
        {"tag": ""},
        {"title": ""},
        {"url": "http://github.com/x"},
        {"published_at": "short"},
        {"content_hash": "a" * 63},
        {"content_hash": "A" * 64},
        {"content_hash": "g" * 64},
        {"first_seen_at": "short"},
        {"acked_at": "short"},
    ],
)
def test_releases_check_constraints(
    overrides: dict[str, object],
    tmp_path: Path,
) -> None:
    state_db = _bare_db(tmp_path)
    connection = sqlite3.connect(state_db)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        _insert_tool(connection)
        with pytest.raises(sqlite3.IntegrityError):
            _insert_release(connection, **overrides)
    finally:
        connection.close()


@pytest.mark.parametrize(
    "overrides",
    [
        {"started_at": "short"},
        {"finished_at": "short"},
        {"exit_code": EXIT_EX_USAGE},
        {"exit_code": b"0"},
        {"tools_requested": None},
        {"tools_checked": -1},
        {"tools_succeeded": -1},
        {"tools_not_modified": -1},
        {"tools_failed": -1},
        {"releases_inserted": -1},
        {"releases_updated": -1},
        {"run_id": "one"},
    ],
)
def test_sync_runs_check_constraints(
    overrides: dict[str, object],
    tmp_path: Path,
) -> None:
    state_db = _bare_db(tmp_path)
    connection = sqlite3.connect(state_db)
    try:
        connection.execute("DELETE FROM sync_runs")
        with pytest.raises(sqlite3.IntegrityError):
            _insert_sync_run(connection, **overrides)
    finally:
        connection.close()


@pytest.mark.parametrize("exit_code", [EXIT_SUCCESS, EXIT_SCHEMA_ERROR, EXIT_EMPTY_BATCH, 69])
def test_sync_runs_accepts_contract_exit_codes(exit_code: int, tmp_path: Path) -> None:
    state_db = _bare_db(tmp_path)
    connection = sqlite3.connect(state_db)
    try:
        connection.execute("DELETE FROM sync_runs")
        _insert_sync_run(connection, exit_code=exit_code)
        assert connection.execute("SELECT exit_code FROM sync_runs").fetchone() == (exit_code,)
    finally:
        connection.close()


def test_reader_uri_escapes_special_characters(tmp_path: Path) -> None:
    state_db = tmp_path / "out" / "state %?#.db"
    uri = storage._reader_uri(state_db)
    assert uri.startswith("file:")
    assert uri.endswith("?mode=ro")
    assert "%25" in uri
    assert "%3F" in uri
    assert "%23" in uri
    assert "%20" in uri
    assert "immutable" not in uri


@pytest.mark.parametrize(
    "state_name",
    ["state db.db", "state%db.db", "state?db.db", "state#db.db", "st%ate?# db.db"],
)
def test_reader_round_trips_special_paths(state_name: str, tmp_path: Path) -> None:
    manifest, _output_dir, state_db = _write_manifest(
        tmp_path,
        [_ToolSpec("uv")],
        state_name=state_name,
    )
    transport = _transport({_feed_url("uv"): _Route(body=_atom_feed([_Entry("v1")]))})
    assert _run_sync(manifest, transport, "--json") == EXIT_SUCCESS
    assert state_db.is_file()
    cache = read_sync_cache(state_db)
    assert cache is not None
    assert cache.tools["uv"].feed_url == _feed_url("uv")
    assert ("uv", "tag:github.com,2008:Repository/1/v1") in cache.releases


def test_reader_executes_only_read_only_pragmas(tmp_path: Path) -> None:
    state_db = _bare_db(tmp_path)
    statements: list[str] = []
    real_open = storage._open_reader

    def traced(path: Path) -> sqlite3.Connection:
        connection = real_open(path)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(storage, "_open_reader", traced)
    try:
        read_sync_cache(state_db)
    finally:
        monkeypatch.undo()
    joined = "\n".join(statements).lower()
    assert "query_only = on" in joined
    assert "foreign_keys = on" in joined
    assert "journal_mode" not in joined
    assert "immutable" not in joined


@pytest.mark.parametrize("version", [0, 2])
def test_reader_rejects_wrong_user_version(version: int, tmp_path: Path) -> None:
    state_db = _bare_db(tmp_path)
    connection = sqlite3.connect(state_db)
    try:
        connection.execute(f"PRAGMA user_version = {version}")
    finally:
        connection.close()
    with pytest.raises(StorageError) as error:
        read_sync_cache(state_db)
    assert error.value.exit_code == EXIT_SCHEMA_ERROR


def test_reader_rejects_zero_byte_database(tmp_path: Path) -> None:
    state_db = tmp_path / "out" / "state.db"
    state_db.parent.mkdir()
    state_db.touch()

    with pytest.raises(StorageError) as error:
        read_sync_cache(state_db)

    assert error.value.exit_code == EXIT_SCHEMA_ERROR


def test_reader_rejects_missing_required_table(tmp_path: Path) -> None:
    state_db = _bare_db(tmp_path)
    connection = sqlite3.connect(state_db)
    try:
        connection.execute("DROP TABLE sync_runs")
    finally:
        connection.close()
    with pytest.raises(StorageError) as error:
        read_sync_cache(state_db)
    assert error.value.exit_code == EXIT_SCHEMA_ERROR


def test_reader_missing_file_returns_none(tmp_path: Path) -> None:
    assert read_sync_cache(tmp_path / "missing" / "state.db") is None


def test_writer_pragmas_and_transaction_shape(tmp_path: Path) -> None:
    state_db = tmp_path / "out" / "state.db"
    statements: list[str] = []
    real_open = storage._open_writer

    def traced(path: Path) -> sqlite3.Connection:
        connection = real_open(path)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(storage, "_open_writer", traced)
    try:
        sync(
            output_dir=state_db.parent,
            state_db=state_db,
            records=(),
            started_at=FIXED_TS,
            finished_at=SECOND_TS,
            tools_requested=(),
            init_ack=False,
            exit_code=EXIT_SUCCESS,
        )
    finally:
        monkeypatch.undo()
    joined = "\n".join(statements).lower()
    assert "journal_mode = wal" in joined
    assert "synchronous = normal" in joined
    assert "foreign_keys = on" in joined
    assert "busy_timeout = 5000" in joined
    assert "begin immediate" in joined
    assert "commit" in joined
    assert "immutable" not in joined


def test_sync_success_persists_rows_and_json_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _output_dir, state_db = _write_manifest(tmp_path, [_ToolSpec("uv")])
    _freeze_clock(monkeypatch, (FIXED_TS, SECOND_TS))
    route = _Route(
        body=_atom_feed([_Entry("v1"), _Entry("v2")]),
        headers=(("etag", 'W/"etag-1"'), ("last-modified", "Wed, 21 Oct 2015 07:28:00 GMT")),
    )
    calls: list[str] = []

    assert _run_sync(manifest, _transport({_feed_url("uv"): route}, calls), "--json") == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload == {
        "ok": True,
        "exit_code": 0,
        "dry_run": False,
        "init_ack": False,
        "started_at": FIXED_TS,
        "finished_at": SECOND_TS,
        "tools_checked": 1,
        "tools_succeeded": 1,
        "tools_not_modified": 0,
        "tools_failed": 0,
        "releases_inserted": 2,
        "releases_updated": 0,
        "results": [
            {
                "tool": "uv",
                "status": "ok",
                "exit_code": 0,
                "http_status": 200,
                "entries_fetched": 2,
                "entries_matched": 2,
                "releases_inserted": 2,
                "releases_updated": 0,
                "error": None,
            }
        ],
    }
    assert calls == [_feed_url("uv")]
    tools = _query(state_db, "SELECT name, feed_url, etag, last_modified, last_status FROM tools")
    assert tools == [
        (
            "uv",
            _feed_url("uv"),
            'W/"etag-1"',
            "Wed, 21 Oct 2015 07:28:00 GMT",
            "ok",
        )
    ]
    releases = _query(
        state_db,
        "SELECT tool, release_id, tag, title, first_seen_at, acked_at FROM releases "
        "ORDER BY release_id",
    )
    assert releases == [
        ("uv", "tag:github.com,2008:Repository/1/v1", "v1", "v1", SECOND_TS, None),
        ("uv", "tag:github.com,2008:Repository/1/v2", "v2", "v2", SECOND_TS, None),
    ]
    sync_runs = _query(
        state_db,
        "SELECT started_at, finished_at, exit_code, tools_requested, tools_checked, "
        "tools_succeeded, tools_not_modified, tools_failed, releases_inserted, "
        "releases_updated, error_summary FROM sync_runs",
    )
    assert sync_runs == [(FIXED_TS, SECOND_TS, 0, "[]", 1, 1, 0, 0, 2, 0, None)]


def test_init_ack_stamps_only_new_rows_on_empty_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _output_dir, state_db = _write_manifest(tmp_path, [_ToolSpec("uv")])
    _freeze_clock(monkeypatch, (FIXED_TS, SECOND_TS))
    transport = _transport({_feed_url("uv"): _Route(body=_atom_feed([_Entry("v1")]))})

    assert _run_sync(manifest, transport, "--init-ack", "--json") == EXIT_SUCCESS
    capsys.readouterr()
    rows = _query(state_db, "SELECT first_seen_at, acked_at FROM releases")
    assert rows == [(SECOND_TS, SECOND_TS)]


def test_init_ack_never_alters_existing_unacked_or_acked_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _output_dir, state_db = _write_manifest(tmp_path, [_ToolSpec("uv")])
    _freeze_clock(monkeypatch, (FIXED_TS, SECOND_TS, THIRD_TS, FOURTH_TS))
    first = _transport({_feed_url("uv"): _Route(body=_atom_feed([_Entry("v1")]))})
    second = _transport({_feed_url("uv"): _Route(body=_atom_feed([_Entry("v1"), _Entry("v2")]))})

    assert _run_sync(manifest, first, "--init-ack", "--json") == EXIT_SUCCESS
    capsys.readouterr()
    assert _run_sync(manifest, second, "--init-ack", "--json") == EXIT_SUCCESS
    capsys.readouterr()
    rows = _query(
        state_db,
        "SELECT release_id, first_seen_at, acked_at FROM releases ORDER BY release_id",
    )
    assert rows == [
        ("tag:github.com,2008:Repository/1/v1", SECOND_TS, SECOND_TS),
        ("tag:github.com,2008:Repository/1/v2", FOURTH_TS, FOURTH_TS),
    ]


def test_init_ack_leaves_existing_unacked_rows_null(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _output_dir, state_db = _write_manifest(tmp_path, [_ToolSpec("uv")])
    _freeze_clock(monkeypatch, (FIXED_TS, SECOND_TS, THIRD_TS, FOURTH_TS))
    first = _transport({_feed_url("uv"): _Route(body=_atom_feed([_Entry("v1")]))})
    second = _transport({_feed_url("uv"): _Route(body=_atom_feed([_Entry("v1"), _Entry("v2")]))})

    assert _run_sync(manifest, first, "--json") == EXIT_SUCCESS
    capsys.readouterr()
    assert _run_sync(manifest, second, "--init-ack", "--json") == EXIT_SUCCESS
    capsys.readouterr()
    rows = _query(
        state_db,
        "SELECT release_id, first_seen_at, acked_at FROM releases ORDER BY release_id",
    )
    assert rows == [
        ("tag:github.com,2008:Repository/1/v1", SECOND_TS, None),
        ("tag:github.com,2008:Repository/1/v2", FOURTH_TS, FOURTH_TS),
    ]


def test_release_edit_updates_mutable_fields_without_resetting_ack(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _output_dir, state_db = _write_manifest(tmp_path, [_ToolSpec("uv")])
    _freeze_clock(monkeypatch, (FIXED_TS, SECOND_TS, THIRD_TS, FOURTH_TS))
    first = _transport({_feed_url("uv"): _Route(body=_atom_feed([_Entry("v1")]))})
    edited = _Entry(
        "v1.1",
        title="v1.1 edited",
        body="<p>Changed notes</p>",
        published_at="2026-12-02T00:00:00Z",
        release_id="tag:github.com,2008:Repository/1/v1",
    )
    second = _transport({_feed_url("uv"): _Route(body=_atom_feed([edited]))})

    assert _run_sync(manifest, first, "--init-ack", "--json") == EXIT_SUCCESS
    capsys.readouterr()
    assert _run_sync(manifest, second, "--json") == EXIT_SUCCESS
    payload = json.loads(capsys.readouterr().out)
    assert payload["releases_inserted"] == 0
    assert payload["releases_updated"] == 1
    rows = _query(
        state_db,
        "SELECT tag, title, url, published_at, body_md, content_hash, first_seen_at, acked_at "
        "FROM releases",
    )
    assert rows == [
        (
            "v1.1",
            "v1.1 edited",
            "https://github.com/example/uv/releases/tag/v1.1",
            "2026-12-02T00:00:00Z",
            "Changed notes",
            content_hash("Changed notes"),
            SECOND_TS,
            SECOND_TS,
        )
    ]


def test_identical_resync_is_a_noop_and_preserves_ack(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _output_dir, state_db = _write_manifest(tmp_path, [_ToolSpec("uv")])
    _freeze_clock(monkeypatch, (FIXED_TS, SECOND_TS, THIRD_TS, FOURTH_TS))
    transport = _transport({_feed_url("uv"): _Route(body=_atom_feed([_Entry("v1")]))})

    assert _run_sync(manifest, transport, "--init-ack", "--json") == EXIT_SUCCESS
    capsys.readouterr()
    before = _query(state_db, "SELECT * FROM releases")
    assert _run_sync(manifest, transport, "--json") == EXIT_SUCCESS
    payload = json.loads(capsys.readouterr().out)
    assert payload["releases_inserted"] == 0
    assert payload["releases_updated"] == 0
    assert _query(state_db, "SELECT * FROM releases") == before


def test_not_modified_preserves_validators_and_last_synced_at(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _output_dir, state_db = _write_manifest(tmp_path, [_ToolSpec("uv")])
    _freeze_clock(monkeypatch, (FIXED_TS, SECOND_TS, THIRD_TS, FOURTH_TS))
    first = _Route(
        body=_atom_feed([_Entry("v1")]),
        headers=(("etag", 'W/"etag-1"'), ("last-modified", "Wed, 21 Oct 2015 07:28:00 GMT")),
    )
    assert _run_sync(manifest, _transport({_feed_url("uv"): first}), "--json") == EXIT_SUCCESS
    capsys.readouterr()

    async def conditional_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["if-none-match"] == 'W/"etag-1"'
        assert request.headers["if-modified-since"] == "Wed, 21 Oct 2015 07:28:00 GMT"
        return httpx.Response(304, request=request)

    assert _run_sync(manifest, httpx.MockTransport(conditional_handler), "--json") == EXIT_SUCCESS
    payload = json.loads(capsys.readouterr().out)
    assert payload["results"][0]["status"] == "not_modified"
    assert payload["results"][0]["http_status"] == 304
    assert payload["releases_inserted"] == 0
    assert payload["tools_succeeded"] == 0
    assert payload["tools_not_modified"] == 1
    assert _query(state_db, "SELECT exit_code FROM sync_runs ORDER BY run_id DESC LIMIT 1") == [
        (0,)
    ]
    row = _query(
        state_db,
        "SELECT etag, last_modified, last_checked_at, last_synced_at, last_status, last_error "
        "FROM tools",
    )
    assert row == [
        (
            'W/"etag-1"',
            "Wed, 21 Oct 2015 07:28:00 GMT",
            FOURTH_TS,
            SECOND_TS,
            "not_modified",
            None,
        )
    ]


def test_failure_preserves_validators_for_same_feed_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _output_dir, state_db = _write_manifest(tmp_path, [_ToolSpec("uv")])
    _freeze_clock(monkeypatch, (FIXED_TS, SECOND_TS, THIRD_TS, FOURTH_TS))
    first = _Route(
        body=_atom_feed([_Entry("v1")]),
        headers=(("etag", 'W/"etag-1"'), ("last-modified", "Wed, 21 Oct 2015 07:28:00 GMT")),
    )
    assert _run_sync(manifest, _transport({_feed_url("uv"): first}), "--json") == EXIT_SUCCESS
    capsys.readouterr()
    failing = _transport({_feed_url("uv"): _Route(status=500)})
    assert _run_sync(manifest, failing, "--json") == EXIT_UNAVAILABLE
    capsys.readouterr()
    row = _query(
        state_db,
        "SELECT feed_url, etag, last_modified, last_checked_at, last_synced_at, last_status, "
        "last_error FROM tools",
    )
    assert row[0][1:3] == ('W/"etag-1"', "Wed, 21 Oct 2015 07:28:00 GMT")
    assert row[0][3] == FOURTH_TS
    assert row[0][4] == SECOND_TS
    assert row[0][5] == "unavailable"
    assert row[0][6] is not None


def test_failure_resets_validators_when_feed_url_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _output_dir, state_db = _write_manifest(tmp_path, [_ToolSpec("uv")])
    _freeze_clock(monkeypatch, (FIXED_TS, SECOND_TS, THIRD_TS, FOURTH_TS))
    first = _Route(
        body=_atom_feed([_Entry("v1")]),
        headers=(("etag", 'W/"etag-1"'), ("last-modified", "Wed, 21 Oct 2015 07:28:00 GMT")),
    )
    assert _run_sync(manifest, _transport({_feed_url("uv"): first}), "--json") == EXIT_SUCCESS
    capsys.readouterr()

    new_url = "https://github.com/example/uv-new/releases.atom"
    manifest, _output_dir, _state_db = _write_manifest(
        tmp_path,
        [_ToolSpec("uv", feed_url=new_url)],
    )
    calls: list[str] = []
    failing = _transport({new_url: _Route(status=500)}, calls)
    assert _run_sync(manifest, failing, "--json") == EXIT_UNAVAILABLE
    capsys.readouterr()
    assert calls == [new_url]
    row = _query(
        state_db,
        "SELECT feed_url, etag, last_modified, last_synced_at, last_status FROM tools",
    )
    assert row == [(new_url, None, None, SECOND_TS, "unavailable")]


def test_explicit_tool_runs_disabled_tool_and_dedupes_requested(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _output_dir, state_db = _write_manifest(
        tmp_path,
        [_ToolSpec("uv", enabled=False), _ToolSpec("ruff")],
    )
    _freeze_clock(monkeypatch, (FIXED_TS, SECOND_TS))
    routes = {
        _feed_url("uv"): _Route(body=_atom_feed([_Entry("v1")], repo="example/uv")),
        _feed_url("ruff"): _Route(body=_atom_feed([_Entry("v1")], repo="example/ruff")),
    }
    calls: list[str] = []
    assert (
        _run_sync(
            manifest,
            _transport(routes, calls),
            "--tool",
            "uv",
            "--tool",
            "uv",
            "--tool",
            "ruff",
            "--json",
        )
        == EXIT_SUCCESS
    )
    payload = json.loads(capsys.readouterr().out)
    assert [result["tool"] for result in payload["results"]] == ["uv", "ruff"]
    assert sorted(calls) == sorted(routes)
    sync_run = _query(state_db, "SELECT tools_requested, tools_checked FROM sync_runs")
    assert sync_run == [('["uv","ruff"]', 2)]


def test_default_sync_skips_disabled_tools(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest, _output_dir, _state_db = _write_manifest(
        tmp_path,
        [_ToolSpec("uv", enabled=False), _ToolSpec("ruff")],
    )
    _freeze_clock(monkeypatch, (FIXED_TS, SECOND_TS))
    routes = {
        _feed_url("uv"): _Route(body=_atom_feed([_Entry("v1")], repo="example/uv")),
        _feed_url("ruff"): _Route(body=_atom_feed([_Entry("v1")], repo="example/ruff")),
    }
    calls: list[str] = []
    assert _run_sync(manifest, _transport(routes, calls), "--json") == EXIT_SUCCESS
    assert calls == [_feed_url("ruff")]


def test_zero_enabled_persists_sync_run_exit_three(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, output_dir, state_db = _write_manifest(
        tmp_path,
        [_ToolSpec("uv", enabled=False)],
    )
    _freeze_clock(monkeypatch, (FIXED_TS, SECOND_TS))
    calls: list[str] = []
    transport = _transport({_feed_url("uv"): _Route(body=_atom_feed([_Entry("v1")]))}, calls)

    assert _run_sync(manifest, transport, "--json") == EXIT_EMPTY_BATCH
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload == {
        "ok": False,
        "exit_code": 3,
        "dry_run": False,
        "init_ack": False,
        "started_at": FIXED_TS,
        "finished_at": SECOND_TS,
        "tools_checked": 0,
        "tools_succeeded": 0,
        "tools_not_modified": 0,
        "tools_failed": 0,
        "releases_inserted": 0,
        "releases_updated": 0,
        "results": [],
    }
    assert calls == []
    assert output_dir.is_dir()
    assert state_db.is_file()
    assert _query(state_db, "SELECT COUNT(*) FROM tools") == [(0,)]
    assert _query(state_db, "SELECT COUNT(*) FROM releases") == [(0,)]
    assert _query(
        state_db,
        "SELECT exit_code, tools_requested, tools_checked, error_summary FROM sync_runs",
    ) == [(EXIT_EMPTY_BATCH, "[]", 0, "no enabled tools to sync")]


def test_zero_enabled_dry_run_is_zero_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, output_dir, state_db = _write_manifest(
        tmp_path,
        [_ToolSpec("uv", enabled=False)],
    )
    _freeze_clock(monkeypatch, (FIXED_TS, SECOND_TS))
    assert _run_sync(manifest, _transport({}), "--dry-run", "--json") == EXIT_EMPTY_BATCH
    capsys.readouterr()
    assert not output_dir.exists()
    assert not state_db.exists()


def test_existing_wrong_user_version_fails_before_network(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, output_dir, state_db = _write_manifest(tmp_path, [_ToolSpec("uv")])
    output_dir.mkdir()
    connection = sqlite3.connect(state_db)
    try:
        connection.execute("CREATE TABLE junk (value TEXT) STRICT")
        connection.execute("PRAGMA user_version = 0")
    finally:
        connection.close()
    calls: list[str] = []
    assert _run_sync(manifest, _transport({}, calls), "--json") == EXIT_SCHEMA_ERROR
    assert calls == []
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["exit_code"] == EXIT_SCHEMA_ERROR


def test_unknown_tool_exits_usage_before_network(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, output_dir, _state_db = _write_manifest(tmp_path, [_ToolSpec("uv")])
    calls: list[str] = []
    assert (
        _run_sync(manifest, _transport({}, calls), "--tool", "missing", "--json") == EXIT_EX_USAGE
    )
    assert calls == []
    assert not output_dir.exists()
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["exit_code"] == EXIT_EX_USAGE


def test_dry_run_and_init_ack_are_mutually_exclusive(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, output_dir, _state_db = _write_manifest(tmp_path, [_ToolSpec("uv")])
    calls: list[str] = []
    assert (
        _run_sync(manifest, _transport({}, calls), "--dry-run", "--init-ack", "--json")
        == EXIT_EX_USAGE
    )
    assert calls == []
    assert not output_dir.exists()
    payload = json.loads(capsys.readouterr().out)
    assert payload["exit_code"] == EXIT_EX_USAGE


@pytest.mark.parametrize("case", ["output-file", "state-directory", "missing-parent"])
def test_path_preflight_usage_errors(
    case: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if case == "output-file":
        blocker = tmp_path / "out"
        blocker.write_text("blocker", encoding="utf-8")
        manifest, _output_dir, _state_db = _write_manifest(tmp_path, [_ToolSpec("uv")])
    elif case == "state-directory":
        manifest, output_dir, state_db = _write_manifest(tmp_path, [_ToolSpec("uv")])
        output_dir.mkdir()
        state_db.mkdir()
    else:
        manifest, _output_dir, _state_db = _write_manifest(
            tmp_path,
            [_ToolSpec("uv")],
            output_name="missing/out",
        )
    calls: list[str] = []
    assert _run_sync(manifest, _transport({}, calls), "--json") == EXIT_EX_USAGE
    assert calls == []
    payload = json.loads(capsys.readouterr().out)
    assert payload["exit_code"] == EXIT_EX_USAGE


def test_dry_run_new_database_counts_all_as_new_and_writes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, output_dir, state_db = _write_manifest(tmp_path, [_ToolSpec("uv")])
    _freeze_clock(monkeypatch, (FIXED_TS, SECOND_TS))
    calls: list[str] = []
    route = _Route(body=_atom_feed([_Entry("v1"), _Entry("v2")]))
    assert (
        _run_sync(manifest, _transport({_feed_url("uv"): route}, calls), "--dry-run", "--json")
        == EXIT_SUCCESS
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["releases_inserted"] == 2
    assert payload["releases_updated"] == 0
    assert calls == [_feed_url("uv")]
    assert not output_dir.exists()
    assert not state_db.exists()


def test_dry_run_existing_database_counts_changes_without_writing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _output_dir, state_db = _write_manifest(tmp_path, [_ToolSpec("uv")])
    _freeze_clock(monkeypatch, (FIXED_TS, SECOND_TS, THIRD_TS, FOURTH_TS))
    first = _transport({_feed_url("uv"): _Route(body=_atom_feed([_Entry("v1")]))})
    assert _run_sync(manifest, first, "--json") == EXIT_SUCCESS
    capsys.readouterr()
    decoy = state_db.parent / ".state.db.dry-run.tmp"
    decoy.write_text("temp", encoding="utf-8")
    before = _snapshot(state_db)
    changed = _Entry("v1", title="v1 edited")
    dry = _transport({_feed_url("uv"): _Route(body=_atom_feed([changed, _Entry("v2")]))})
    assert _run_sync(manifest, dry, "--dry-run", "--json") == EXIT_SUCCESS
    payload = json.loads(capsys.readouterr().out)
    assert payload["releases_inserted"] == 1
    assert payload["releases_updated"] == 1
    assert _snapshot(state_db) == before
    assert _query(state_db, "SELECT COUNT(*) FROM sync_runs") == [(1,)]
    assert decoy.exists()


def test_startup_sweep_removes_only_scoped_temp_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, output_dir, _state_db = _write_manifest(tmp_path, [_ToolSpec("uv")])
    output_dir.mkdir()
    scoped = [
        output_dir / ".state.db.dead.tmp",
        output_dir / ".state.db.?weird.tmp",
        output_dir / ".state.db.%x.tmp",
    ]
    unrelated = [
        output_dir / "other.tmp",
        output_dir / ".other.db.dead.tmp",
    ]
    for path in scoped + unrelated:
        path.write_text("temp", encoding="utf-8")
    scoped_dir = output_dir / ".state.db.directory.tmp"
    scoped_dir.mkdir()
    _freeze_clock(monkeypatch, (FIXED_TS, SECOND_TS))
    transport = _transport({_feed_url("uv"): _Route(body=_atom_feed([_Entry("v1")]))})
    assert _run_sync(manifest, transport, "--json") == EXIT_SUCCESS
    capsys.readouterr()
    assert all(not path.exists() for path in scoped)
    assert all(path.exists() for path in unrelated)
    assert scoped_dir.is_dir()


@pytest.mark.parametrize(
    "case",
    [
        _BatchCase(_Route(body=_atom_feed([_Entry("v1")])), EXIT_SUCCESS, "ok"),
        _BatchCase(_Route(status=500), EXIT_UNAVAILABLE, "unavailable"),
        _BatchCase(_Route(body=b"<feed"), EXIT_SCHEMA_ERROR, "schema_error"),
    ],
)
def test_batch_exit_precedence_and_status_mapping(
    case: _BatchCase,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _output_dir, state_db = _write_manifest(tmp_path, [_ToolSpec("uv")])
    assert (
        _run_sync(manifest, _transport({_feed_url("uv"): case.route}), "--json")
        == case.expected_exit
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["results"][0]["status"] == case.expected_status
    assert payload["results"][0]["http_status"] == case.route.status
    sync_run = _query(state_db, "SELECT exit_code, releases_inserted FROM sync_runs")
    assert sync_run == [(case.expected_exit, 1 if case.expected_exit == 0 else 0)]


def test_partial_failure_uses_schema_error_precedence_and_error_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _output_dir, state_db = _write_manifest(
        tmp_path,
        [_ToolSpec("uv"), _ToolSpec("ruff")],
    )
    _freeze_clock(monkeypatch, (FIXED_TS, SECOND_TS))
    routes = {
        _feed_url("uv"): _Route(status=500),
        _feed_url("ruff"): _Route(body=b"<feed"),
    }
    assert _run_sync(manifest, _transport(routes), "--json") == EXIT_SCHEMA_ERROR
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["tools_checked"] == 2
    assert payload["tools_failed"] == 2
    assert [result["http_status"] for result in payload["results"]] == [500, 200]
    assert [result["status"] for result in payload["results"]] == ["unavailable", "schema_error"]
    assert _query(state_db, "SELECT name, last_status FROM tools ORDER BY name") == [
        ("ruff", "schema_error"),
        ("uv", "unavailable"),
    ]
    sync_run = _query(state_db, "SELECT exit_code, error_summary FROM sync_runs")
    assert sync_run[0][0] == EXIT_SCHEMA_ERROR
    summary = str(sync_run[0][1])
    assert summary.startswith("uv: ")
    assert "; ruff: " in summary


def test_text_output_format_and_error_streams(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _output_dir, _state_db = _write_manifest(
        tmp_path,
        [_ToolSpec("uv"), _ToolSpec("ruff")],
    )
    _freeze_clock(monkeypatch, (FIXED_TS, SECOND_TS))
    routes = {
        _feed_url("uv"): _Route(body=_atom_feed([_Entry("v1")])),
        _feed_url("ruff"): _Route(status=500),
    }
    assert _run_sync(manifest, _transport(routes)) == EXIT_UNAVAILABLE
    captured = capsys.readouterr()
    assert "[ok] uv: +1 new, ~0 updated" in captured.out
    assert "[err] ruff: +0 new, ~0 updated" in captured.out
    assert "Totals: 2 checked, 1 ok, 0 not modified, 1 failed, +1 new, ~0 updated" in captured.out
    assert "Error: ruff: " in captured.err


def test_json_mode_keeps_stderr_empty_for_tool_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _output_dir, state_db = _write_manifest(tmp_path, [_ToolSpec("uv")])
    _freeze_clock(monkeypatch, (FIXED_TS, SECOND_TS))
    assert (
        _run_sync(manifest, _transport({_feed_url("uv"): _Route(status=500)}), "--json")
        == EXIT_UNAVAILABLE
    )
    assert capsys.readouterr().err == ""
    sync_run = _query(state_db, "SELECT exit_code, error_summary FROM sync_runs")
    assert sync_run[0][0] == EXIT_UNAVAILABLE
    assert str(sync_run[0][1]).startswith("uv: ")


def test_commit_failure_preserves_prior_committed_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _output_dir, state_db = _write_manifest(tmp_path, [_ToolSpec("uv")])
    _freeze_clock(monkeypatch, (FIXED_TS, SECOND_TS))
    first = _transport({_feed_url("uv"): _Route(body=_atom_feed([_Entry("v1")]))})
    assert _run_sync(manifest, first, "--json") == EXIT_SUCCESS
    capsys.readouterr()
    before = _snapshot(state_db)

    connections: list[sqlite3.Connection] = []
    real_reader = storage._open_reader
    real_writer = storage._open_writer

    def recording_reader(path: Path) -> sqlite3.Connection:
        connection = real_reader(path)
        connections.append(connection)
        return connection

    def recording_writer(path: Path) -> sqlite3.Connection:
        connection = real_writer(path)
        connections.append(connection)
        return connection

    def failing_commit(_connection: sqlite3.Connection) -> None:
        raise sqlite3.OperationalError("injected commit failure")

    monkeypatch.setattr(storage, "_open_reader", recording_reader)
    monkeypatch.setattr(storage, "_open_writer", recording_writer)
    monkeypatch.setattr(storage, "_commit", failing_commit)
    second = _transport({_feed_url("uv"): _Route(body=_atom_feed([_Entry("v1"), _Entry("v2")]))})
    assert _run_sync(manifest, second, "--json") == EXIT_UNAVAILABLE
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["exit_code"] == EXIT_UNAVAILABLE
    assert _snapshot(state_db) == before
    assert connections
    for connection in connections:
        with pytest.raises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")


def test_bootstrap_commit_failure_removes_new_database(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, output_dir, state_db = _write_manifest(tmp_path, [_ToolSpec("uv")])
    _freeze_clock(monkeypatch, (FIXED_TS, SECOND_TS))
    connections: list[sqlite3.Connection] = []
    real_writer = storage._open_writer

    def recording_writer(path: Path) -> sqlite3.Connection:
        connection = real_writer(path)
        connections.append(connection)
        return connection

    def failing_commit(_connection: sqlite3.Connection) -> None:
        raise sqlite3.OperationalError("injected bootstrap failure")

    monkeypatch.setattr(storage, "_open_writer", recording_writer)
    monkeypatch.setattr(storage, "_commit", failing_commit)
    transport = _transport({_feed_url("uv"): _Route(body=_atom_feed([_Entry("v1")]))})
    assert _run_sync(manifest, transport, "--json") == EXIT_UNAVAILABLE
    assert capsys.readouterr().err == ""
    assert output_dir.is_dir()
    assert not state_db.exists()
    assert not Path(f"{state_db}-wal").exists()
    assert not Path(f"{state_db}-shm").exists()
    assert connections
    for connection in connections:
        with pytest.raises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")


def test_data_commit_failure_after_bootstrap_removes_new_database(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _output_dir, state_db = _write_manifest(tmp_path, [_ToolSpec("uv")])
    _freeze_clock(monkeypatch, (FIXED_TS, SECOND_TS))
    real_commit = storage._commit
    calls = {"count": 0}

    def failing_second_commit(connection: sqlite3.Connection) -> None:
        calls["count"] += 1
        if calls["count"] == 2:
            raise sqlite3.OperationalError("injected data commit failure")
        real_commit(connection)

    monkeypatch.setattr(storage, "_commit", failing_second_commit)
    transport = _transport({_feed_url("uv"): _Route(body=_atom_feed([_Entry("v1")]))})
    assert _run_sync(manifest, transport, "--json") == EXIT_UNAVAILABLE
    capsys.readouterr()
    assert not state_db.exists()
    assert not Path(f"{state_db}-wal").exists()
    assert not Path(f"{state_db}-shm").exists()
    assert calls["count"] == 2


def test_keyboard_interrupt_rolls_back_and_cleans_up(tmp_path: Path) -> None:
    state_db = tmp_path / "out" / "state.db"
    connections: list[sqlite3.Connection] = []
    real_writer = storage._open_writer

    def recording_writer(path: Path) -> sqlite3.Connection:
        connection = real_writer(path)
        connections.append(connection)
        return connection

    def interrupting_commit(_connection: sqlite3.Connection) -> None:
        raise KeyboardInterrupt

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(storage, "_open_writer", recording_writer)
    monkeypatch.setattr(storage, "_commit", interrupting_commit)
    try:
        with pytest.raises(KeyboardInterrupt):
            sync(
                output_dir=state_db.parent,
                state_db=state_db,
                records=(),
                started_at=FIXED_TS,
                finished_at=SECOND_TS,
                tools_requested=(),
                init_ack=False,
                exit_code=EXIT_SUCCESS,
            )
    finally:
        monkeypatch.undo()
    assert not state_db.exists()
    assert not Path(f"{state_db}-wal").exists()
    assert not Path(f"{state_db}-shm").exists()
    assert connections
    for connection in connections:
        with pytest.raises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")


@pytest.mark.parametrize("version", [0, 2])
def test_writer_rejects_wrong_user_version_on_existing_database(
    version: int,
    tmp_path: Path,
) -> None:
    state_db = _bare_db(tmp_path)
    connection = sqlite3.connect(state_db)
    try:
        connection.execute(f"PRAGMA user_version = {version}")
    finally:
        connection.close()
    with pytest.raises(StorageError) as error:
        sync(
            output_dir=state_db.parent,
            state_db=state_db,
            records=(),
            started_at=FIXED_TS,
            finished_at=SECOND_TS,
            tools_requested=(),
            init_ack=False,
            exit_code=EXIT_SUCCESS,
        )
    assert error.value.exit_code == EXIT_SCHEMA_ERROR


@pytest.mark.parametrize("kind", ["zero-byte", "empty-db"])
def test_sync_bootstraps_preexisting_empty_database(kind: str, tmp_path: Path) -> None:
    state_db = tmp_path / "out" / "state.db"
    state_db.parent.mkdir()
    if kind == "zero-byte":
        state_db.touch()
    else:
        connection = sqlite3.connect(state_db)
        try:
            connection.execute("CREATE TABLE scratch (value TEXT) STRICT")
            connection.execute("DROP TABLE scratch")
        finally:
            connection.close()

    counts = sync(
        output_dir=state_db.parent,
        state_db=state_db,
        records=(),
        started_at=FIXED_TS,
        finished_at=SECOND_TS,
        tools_requested=(),
        init_ack=False,
        exit_code=EXIT_SUCCESS,
    )

    assert counts.inserted == 0
    assert _query(state_db, "PRAGMA user_version") == [(1,)]
    assert _query(state_db, "SELECT COUNT(*) FROM tools") == [(0,)]
    assert _query(state_db, "SELECT COUNT(*) FROM sync_runs") == [(1,)]


def test_sync_zero_version_foreign_table_fails_closed_and_preserves_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_db = tmp_path / "out" / "state.db"
    state_db.parent.mkdir()
    connection = sqlite3.connect(state_db)
    try:
        connection.execute("CREATE TABLE junk (value TEXT) STRICT")
    finally:
        connection.close()

    real_exists = Path.exists

    def racing_exists(self: Path) -> bool:
        if self == state_db:
            return False
        return real_exists(self)

    removed: list[Path] = []
    real_remove = storage._remove_db_files

    def recording_remove(path: Path) -> None:
        removed.append(path)
        real_remove(path)

    monkeypatch.setattr(Path, "exists", racing_exists)
    monkeypatch.setattr(storage, "_remove_db_files", recording_remove)

    with pytest.raises(StorageError) as error:
        sync(
            output_dir=state_db.parent,
            state_db=state_db,
            records=(),
            started_at=FIXED_TS,
            finished_at=SECOND_TS,
            tools_requested=(),
            init_ack=False,
            exit_code=EXIT_SUCCESS,
        )

    assert error.value.exit_code == EXIT_SCHEMA_ERROR
    assert "user_version 0" in str(error.value)
    assert removed == []
    assert state_db.is_file()
    assert _query(state_db, "PRAGMA user_version") == [(0,)]
    assert _query(state_db, "SELECT name FROM sqlite_master WHERE type = 'table'") == [("junk",)]


def test_ack_rejects_zero_byte_database_without_bootstrapping(tmp_path: Path) -> None:
    state_db = tmp_path / "out" / "state.db"
    state_db.parent.mkdir()
    state_db.touch()

    with pytest.raises(StorageError) as error:
        ack(state_db, scope="all", tools=(), release_id=None, acked_at=FIXED_TS)

    assert error.value.exit_code == EXIT_SCHEMA_ERROR
    assert _query(state_db, "PRAGMA user_version") == [(0,)]
    assert _query(state_db, "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table'") == [(0,)]


def test_plan_release_counts_matches_upsert_predicate(tmp_path: Path) -> None:
    state_db = _bare_db(tmp_path)
    cache = read_sync_cache(state_db)
    assert cache is not None
    assert plan_release_counts(cache, ()).inserted == 0
    assert plan_release_counts(cache, ()).updated == 0


def test_source_contains_no_forbidden_tokens() -> None:
    source_dir = Path(__file__).resolve().parents[1] / "src" / "release_ledger"
    for path in source_dir.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "immutable=1" not in text
        if path.name != "boundary.py":
            assert "load_dotenv" not in text


def test_sync_help_is_plain_text_under_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _output_dir, _state_db = _write_manifest(tmp_path, [_ToolSpec("uv")])
    assert (
        main(["--manifest", str(manifest), "sync", "--json", "--help"], transport=_transport({}))
        == EXIT_SUCCESS
    )
    captured = capsys.readouterr()
    assert "usage:" in captured.out.lower()
    assert not captured.out.lstrip().startswith("{")


def _seed_report_db(tmp_path: Path) -> Path:
    state_db = _bare_db(tmp_path)
    connection = sqlite3.connect(state_db)
    try:
        _insert_tool(connection, name="alpha", tier="core")
        _insert_tool(connection, name="beta", tier="core")
        _insert_tool(connection, name="gamma", tier="secondary")
        _insert_release(
            connection,
            tool="alpha",
            release_id="a-older",
            tag="a-older",
            title="A older",
            published_at="2026-12-01T00:00:00Z",
            body_md="Notes older",
        )
        _insert_release(
            connection,
            tool="alpha",
            release_id="a-newer",
            tag="a-newer",
            title="A newer",
            published_at="2026-12-02T00:00:00Z",
            body_md="Notes newer",
        )
        _insert_release(
            connection,
            tool="beta",
            release_id="b-newest",
            tag="b-newest",
            title="B newest",
            published_at="2026-12-02T00:00:00Z",
            body_md="Notes beta",
        )
        _insert_release(
            connection,
            tool="beta",
            release_id="b-acked",
            tag="b-acked",
            title="B acked",
            published_at="2026-12-03T00:00:00Z",
            body_md="Notes acked",
            acked_at=FIXED_TS,
        )
        _insert_release(
            connection,
            tool="gamma",
            release_id="g-one",
            tag="g-one",
            title="G one",
            published_at="2026-12-04T00:00:00Z",
            body_md="",
        )
        connection.commit()
    finally:
        connection.close()
    return state_db


def test_digest_filters_and_orders(tmp_path: Path) -> None:
    state_db = _seed_report_db(tmp_path)

    result = read_digest(state_db, tools=None, tier=None, include_acked=False, limit=None)

    assert result.total_matching == 4
    assert [(row.tool, row.release_id) for row in result.releases] == [
        ("alpha", "a-newer"),
        ("beta", "b-newest"),
        ("alpha", "a-older"),
        ("gamma", "g-one"),
    ]
    assert result.releases[0].tier == "core"
    assert result.releases[0].body_md == "Notes newer"


def test_digest_include_acked_tier_tool_and_limit(tmp_path: Path) -> None:
    state_db = _seed_report_db(tmp_path)

    every_row = read_digest(state_db, tools=None, tier=None, include_acked=True, limit=None)
    assert every_row.total_matching == 5
    assert [(row.tool, row.release_id) for row in every_row.releases] == [
        ("beta", "b-acked"),
        ("alpha", "a-newer"),
        ("beta", "b-newest"),
        ("alpha", "a-older"),
        ("gamma", "g-one"),
    ]

    core = read_digest(state_db, tools=None, tier="core", include_acked=False, limit=None)
    assert core.total_matching == 3
    assert [(row.tool, row.release_id) for row in core.releases] == [
        ("alpha", "a-newer"),
        ("beta", "b-newest"),
        ("alpha", "a-older"),
    ]

    alpha = read_digest(state_db, tools=["alpha"], tier=None, include_acked=False, limit=None)
    assert alpha.total_matching == 2
    assert [row.release_id for row in alpha.releases] == ["a-newer", "a-older"]

    limited = read_digest(state_db, tools=None, tier=None, include_acked=False, limit=2)
    assert limited.total_matching == 4
    assert [row.release_id for row in limited.releases] == ["a-newer", "b-newest"]


def test_digest_empty_result_and_missing_database(tmp_path: Path) -> None:
    state_db = _bare_db(tmp_path)
    result = read_digest(state_db, tools=None, tier=None, include_acked=False, limit=None)
    assert result.total_matching == 0
    assert result.releases == ()

    missing = tmp_path / "missing" / "state.db"
    with pytest.raises(StorageError) as error:
        read_digest(missing, tools=None, tier=None, include_acked=False, limit=None)
    assert error.value.exit_code == EXIT_UNAVAILABLE
    assert "state database not found" in str(error.value)
    assert not missing.exists()


def test_status_totals_and_latest_sync(tmp_path: Path) -> None:
    state_db = _bare_db(tmp_path)
    connection = sqlite3.connect(state_db)
    try:
        _insert_tool(
            connection,
            name="alpha",
            last_status="ok",
            last_checked_at=FIXED_TS,
            last_synced_at=FIXED_TS,
        )
        _insert_tool(
            connection,
            name="beta",
            last_status="unavailable",
            last_checked_at=SECOND_TS,
            last_error="timeout",
        )
        _insert_release(connection, tool="alpha", release_id="a1")
        _insert_release(
            connection,
            tool="alpha",
            release_id="a2",
            acked_at=THIRD_TS,
        )
        _insert_release(connection, tool="beta", release_id="b1")
        connection.execute("DELETE FROM sync_runs")
        _insert_sync_run(
            connection,
            run_id=1,
            started_at=FIXED_TS,
            finished_at=SECOND_TS,
            tools_checked=2,
            releases_inserted=2,
        )
        _insert_sync_run(
            connection,
            run_id=2,
            started_at=SECOND_TS,
            finished_at=THIRD_TS,
            tools_checked=2,
            releases_inserted=3,
            releases_updated=1,
        )
        connection.commit()
    finally:
        connection.close()

    snapshot = read_status(state_db)

    assert snapshot.tracked_tools_in_db == 2
    assert snapshot.total_releases == 3
    assert snapshot.unacked_releases == 2
    assert snapshot.last_sync is not None
    assert snapshot.last_sync.run_id == 2
    assert snapshot.last_sync.finished_at == THIRD_TS
    assert snapshot.last_sync.releases_inserted == 3
    assert snapshot.last_sync.releases_updated == 1

    alpha = snapshot.tools["alpha"]
    assert alpha.last_status == "ok"
    assert alpha.last_checked_at == FIXED_TS
    assert alpha.last_synced_at == FIXED_TS
    assert alpha.total_releases == 2
    assert alpha.unacked_releases == 1
    assert alpha.last_error is None

    beta = snapshot.tools["beta"]
    assert beta.last_status == "unavailable"
    assert beta.last_checked_at == SECOND_TS
    assert beta.last_synced_at is None
    assert beta.total_releases == 1
    assert beta.unacked_releases == 1
    assert beta.last_error == "timeout"


def test_status_without_sync_runs_or_tools(tmp_path: Path) -> None:
    state_db = _bare_db(tmp_path)
    connection = sqlite3.connect(state_db)
    try:
        connection.execute("DELETE FROM sync_runs")
        connection.commit()
    finally:
        connection.close()

    snapshot = read_status(state_db)

    assert snapshot.tracked_tools_in_db == 0
    assert snapshot.total_releases == 0
    assert snapshot.unacked_releases == 0
    assert snapshot.last_sync is None
    assert snapshot.tools == {}


def test_status_missing_database_is_unavailable(tmp_path: Path) -> None:
    missing = tmp_path / "out" / "state.db"
    with pytest.raises(StorageError) as error:
        read_status(missing)
    assert error.value.exit_code == EXIT_UNAVAILABLE
    assert not missing.exists()


def test_ack_all_updates_unacked_rows_and_reports_sorted_tools(tmp_path: Path) -> None:
    state_db = _seed_report_db(tmp_path)

    result = ack(state_db, scope="all", tools=(), release_id=None, acked_at=FOURTH_TS)

    assert result.tools == ("alpha", "beta", "gamma")
    assert result.acked_count == 4
    assert result.not_found is False
    rows = {
        str(row[0]): None if row[1] is None else str(row[1])
        for row in _query(state_db, "SELECT release_id, acked_at FROM releases ORDER BY release_id")
    }
    assert rows == {
        "a-newer": FOURTH_TS,
        "a-older": FOURTH_TS,
        "b-acked": FIXED_TS,
        "b-newest": FOURTH_TS,
        "g-one": FOURTH_TS,
    }

    again = ack(state_db, scope="all", tools=(), release_id=None, acked_at=THIRD_TS)
    assert again.tools == ()
    assert again.acked_count == 0


def test_ack_tool_scope_filters_and_is_idempotent(tmp_path: Path) -> None:
    state_db = _seed_report_db(tmp_path)

    result = ack(state_db, scope="tool", tools=("beta",), release_id=None, acked_at=THIRD_TS)
    assert result.tools == ("beta",)
    assert result.acked_count == 1

    again = ack(state_db, scope="tool", tools=("beta",), release_id=None, acked_at=FOURTH_TS)
    assert again.acked_count == 0

    multiple = ack(
        state_db,
        scope="tool",
        tools=("gamma", "alpha"),
        release_id=None,
        acked_at=FOURTH_TS,
    )
    assert multiple.tools == ("alpha", "gamma")
    assert multiple.acked_count == 3


def test_ack_release_scope_marks_existing_and_reports_missing(tmp_path: Path) -> None:
    state_db = _seed_report_db(tmp_path)

    result = ack(
        state_db,
        scope="release",
        tools=("alpha",),
        release_id="a-newer",
        acked_at=THIRD_TS,
    )
    assert result.tools == ("alpha",)
    assert result.acked_count == 1
    assert result.not_found is False

    again = ack(
        state_db,
        scope="release",
        tools=("alpha",),
        release_id="a-newer",
        acked_at=FOURTH_TS,
    )
    assert again.acked_count == 0
    assert again.not_found is False

    missing = ack(
        state_db,
        scope="release",
        tools=("alpha",),
        release_id="does-not-exist",
        acked_at=FOURTH_TS,
    )
    assert missing.acked_count == 0
    assert missing.not_found is True

    already_acked = ack(
        state_db,
        scope="release",
        tools=("beta",),
        release_id="b-acked",
        acked_at=FOURTH_TS,
    )
    assert already_acked.acked_count == 0
    assert already_acked.not_found is False


def test_ack_missing_database_does_not_create_files(tmp_path: Path) -> None:
    missing = tmp_path / "out" / "state.db"
    with pytest.raises(StorageError) as error:
        ack(missing, scope="all", tools=(), release_id=None, acked_at=FIXED_TS)
    assert error.value.exit_code == EXIT_UNAVAILABLE
    assert "state database not found" in str(error.value)
    assert not missing.exists()
    assert not missing.parent.exists()


def test_ack_uses_single_immediate_transaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_db = _seed_report_db(tmp_path)
    statements: list[str] = []
    real_open = storage._open_writer

    def traced(path: Path) -> sqlite3.Connection:
        connection = real_open(path)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(storage, "_open_writer", traced)
    ack(state_db, scope="all", tools=(), release_id=None, acked_at=THIRD_TS)

    joined = "\n".join(statements).lower()
    assert "begin immediate" in joined
    assert "update releases" in joined
    assert "commit" in joined
    assert "create table" not in joined


def test_ack_commit_failure_rolls_back_and_preserves_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_db = _seed_report_db(tmp_path)
    before = _snapshot(state_db)
    connections: list[sqlite3.Connection] = []
    real_open = storage._open_writer

    def recording(path: Path) -> sqlite3.Connection:
        connection = real_open(path)
        connections.append(connection)
        return connection

    def failing_commit(_connection: sqlite3.Connection) -> None:
        raise sqlite3.OperationalError("injected ack commit failure")

    monkeypatch.setattr(storage, "_open_writer", recording)
    monkeypatch.setattr(storage, "_commit", failing_commit)

    with pytest.raises(StorageError) as error:
        ack(state_db, scope="all", tools=(), release_id=None, acked_at=THIRD_TS)

    assert error.value.exit_code == EXIT_UNAVAILABLE
    assert _snapshot(state_db) == before
    assert connections
    for connection in connections:
        with pytest.raises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")


def test_ack_keyboard_interrupt_rolls_back_and_closes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_db = _seed_report_db(tmp_path)
    before = _snapshot(state_db)
    connections: list[sqlite3.Connection] = []
    real_open = storage._open_writer

    def recording(path: Path) -> sqlite3.Connection:
        connection = real_open(path)
        connections.append(connection)
        return connection

    def interrupting_commit(_connection: sqlite3.Connection) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(storage, "_open_writer", recording)
    monkeypatch.setattr(storage, "_commit", interrupting_commit)

    with pytest.raises(KeyboardInterrupt):
        ack(state_db, scope="all", tools=(), release_id=None, acked_at=THIRD_TS)

    assert _snapshot(state_db) == before
    assert connections
    for connection in connections:
        with pytest.raises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")


def test_report_readers_execute_only_read_only_pragmas(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_db = _seed_report_db(tmp_path)
    statements: list[str] = []
    real_open = storage._open_reader

    def traced(path: Path) -> sqlite3.Connection:
        connection = real_open(path)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(storage, "_open_reader", traced)
    read_digest(state_db, tools=None, tier=None, include_acked=False, limit=None)
    read_status(state_db)

    joined = "\n".join(statements).lower()
    assert "query_only = on" in joined
    assert "foreign_keys = on" in joined
    assert "journal_mode" not in joined
    assert "immutable" not in joined


def test_reports_handle_special_database_paths(tmp_path: Path) -> None:
    state_db = tmp_path / "out" / "state %?#.db"
    sync(
        output_dir=state_db.parent,
        state_db=state_db,
        records=(),
        started_at=FIXED_TS,
        finished_at=FIXED_TS,
        tools_requested=(),
        init_ack=False,
        exit_code=EXIT_SUCCESS,
    )
    connection = sqlite3.connect(state_db)
    try:
        _insert_tool(connection, name="uv")
        _insert_release(connection, tool="uv", release_id="v1")
        connection.commit()
    finally:
        connection.close()

    digest_result = read_digest(
        state_db,
        tools=None,
        tier=None,
        include_acked=False,
        limit=None,
    )
    assert digest_result.total_matching == 1

    snapshot = read_status(state_db)
    assert snapshot.total_releases == 1

    ack_result = ack(state_db, scope="all", tools=(), release_id=None, acked_at=SECOND_TS)
    assert ack_result.acked_count == 1


@pytest.mark.parametrize("version", [0, 2])
def test_report_commands_reject_wrong_user_version(version: int, tmp_path: Path) -> None:
    state_db = _bare_db(tmp_path)
    connection = sqlite3.connect(state_db)
    try:
        connection.execute(f"PRAGMA user_version = {version}")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(StorageError) as digest_error:
        read_digest(state_db, tools=None, tier=None, include_acked=False, limit=None)
    assert digest_error.value.exit_code == EXIT_SCHEMA_ERROR

    with pytest.raises(StorageError) as status_error:
        read_status(state_db)
    assert status_error.value.exit_code == EXIT_SCHEMA_ERROR

    with pytest.raises(StorageError) as ack_error:
        ack(state_db, scope="all", tools=(), release_id=None, acked_at=FIXED_TS)
    assert ack_error.value.exit_code == EXIT_SCHEMA_ERROR


def test_report_commands_reject_missing_required_table(tmp_path: Path) -> None:
    state_db = _bare_db(tmp_path)
    connection = sqlite3.connect(state_db)
    try:
        connection.execute("DROP TABLE sync_runs")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(StorageError) as digest_error:
        read_digest(state_db, tools=None, tier=None, include_acked=False, limit=None)
    assert digest_error.value.exit_code == EXIT_SCHEMA_ERROR

    with pytest.raises(StorageError) as status_error:
        read_status(state_db)
    assert status_error.value.exit_code == EXIT_SCHEMA_ERROR

    with pytest.raises(StorageError) as ack_error:
        ack(state_db, scope="all", tools=(), release_id=None, acked_at=FIXED_TS)
    assert ack_error.value.exit_code == EXIT_SCHEMA_ERROR


def test_report_commands_map_corrupt_database_to_unavailable(tmp_path: Path) -> None:
    state_db = tmp_path / "out" / "state.db"
    state_db.parent.mkdir()
    state_db.write_bytes(b"not a sqlite database")

    with pytest.raises(StorageError) as digest_error:
        read_digest(state_db, tools=None, tier=None, include_acked=False, limit=None)
    assert digest_error.value.exit_code == EXIT_UNAVAILABLE

    with pytest.raises(StorageError) as status_error:
        read_status(state_db)
    assert status_error.value.exit_code == EXIT_UNAVAILABLE

    with pytest.raises(StorageError) as ack_error:
        ack(state_db, scope="all", tools=(), release_id=None, acked_at=FIXED_TS)
    assert ack_error.value.exit_code == EXIT_UNAVAILABLE
