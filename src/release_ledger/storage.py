"""STRICT SQLite schema, read-only reader, and single-transaction sync writer."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast
from urllib.parse import quote

from release_ledger.exit_codes import (
    EXIT_EMPTY_BATCH,
    EXIT_SCHEMA_ERROR,
    EXIT_SUCCESS,
    EXIT_UNAVAILABLE,
)
from release_ledger.feeds import FeedEntry
from release_ledger.models import AckScope, DigestTier, StatusToolState, SyncStatus, ToolConfig

SCHEMA_VERSION = 1
REQUIRED_TABLES = frozenset({"tools", "releases", "sync_runs"})

_DDL_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS tools (
        name TEXT PRIMARY KEY CHECK (length(name) > 0),
        tier TEXT NOT NULL CHECK (tier IN ('core', 'secondary')),
        format TEXT NOT NULL CHECK (format IN ('atom', 'rss')),
        origin TEXT NOT NULL CHECK (
            origin IN ('declared', 'bootstrap', 'transitive', 'umbrella')
        ),
        feed_url TEXT NOT NULL CHECK (feed_url LIKE 'https://%'),
        etag TEXT NULL,
        last_modified TEXT NULL,
        last_checked_at TEXT NULL CHECK (
            last_checked_at IS NULL
            OR (length(last_checked_at) = 20
                AND last_checked_at LIKE '____-__-__T__:__:__Z')
        ),
        last_synced_at TEXT NULL CHECK (
            last_synced_at IS NULL
            OR (length(last_synced_at) = 20
                AND last_synced_at LIKE '____-__-__T__:__:__Z')
        ),
        last_status TEXT NOT NULL CHECK (
            last_status IN ('ok', 'not_modified', 'schema_error', 'unavailable')
        ),
        last_error TEXT NULL
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS releases (
        tool TEXT NOT NULL REFERENCES tools(name) ON DELETE CASCADE,
        release_id TEXT NOT NULL CHECK (length(release_id) > 0),
        tag TEXT NOT NULL CHECK (length(tag) > 0),
        title TEXT NOT NULL CHECK (length(title) > 0),
        url TEXT NOT NULL CHECK (url LIKE 'https://%'),
        published_at TEXT NOT NULL CHECK (
            length(published_at) = 20
            AND published_at LIKE '____-__-__T__:__:__Z'
        ),
        body_md TEXT NOT NULL,
        content_hash TEXT NOT NULL CHECK (
            length(content_hash) = 64
            AND content_hash NOT GLOB '*[^0-9a-f]*'
        ),
        first_seen_at TEXT NOT NULL CHECK (
            length(first_seen_at) = 20
            AND first_seen_at LIKE '____-__-__T__:__:__Z'
        ),
        acked_at TEXT NULL CHECK (
            acked_at IS NULL
            OR (length(acked_at) = 20
                AND acked_at LIKE '____-__-__T__:__:__Z')
        ),
        PRIMARY KEY (tool, release_id)
    ) STRICT
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_releases_unacked
        ON releases (acked_at, published_at DESC, tool, release_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_runs (
        run_id INTEGER PRIMARY KEY,
        started_at TEXT NOT NULL CHECK (
            length(started_at) = 20
            AND started_at LIKE '____-__-__T__:__:__Z'
        ),
        finished_at TEXT NOT NULL CHECK (
            length(finished_at) = 20
            AND finished_at LIKE '____-__-__T__:__:__Z'
        ),
        exit_code INTEGER NOT NULL CHECK (exit_code IN (0, 1, 3, 69)),
        tools_requested TEXT NOT NULL,
        tools_checked INTEGER NOT NULL CHECK (tools_checked >= 0),
        tools_succeeded INTEGER NOT NULL CHECK (tools_succeeded >= 0),
        tools_not_modified INTEGER NOT NULL CHECK (tools_not_modified >= 0),
        tools_failed INTEGER NOT NULL CHECK (tools_failed >= 0),
        releases_inserted INTEGER NOT NULL CHECK (releases_inserted >= 0),
        releases_updated INTEGER NOT NULL CHECK (releases_updated >= 0),
        error_summary TEXT NULL
    ) STRICT
    """,
)

_TOOL_OK_UPSERT = """
    INSERT INTO tools (
        name, tier, format, origin, feed_url, etag, last_modified,
        last_checked_at, last_synced_at, last_status, last_error
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'ok', NULL)
    ON CONFLICT(name) DO UPDATE SET
        tier = excluded.tier,
        format = excluded.format,
        origin = excluded.origin,
        feed_url = excluded.feed_url,
        etag = excluded.etag,
        last_modified = excluded.last_modified,
        last_checked_at = excluded.last_checked_at,
        last_synced_at = excluded.last_synced_at,
        last_status = 'ok',
        last_error = NULL
"""

_TOOL_NOT_MODIFIED_UPSERT = """
    INSERT INTO tools (
        name, tier, format, origin, feed_url, etag, last_modified,
        last_checked_at, last_synced_at, last_status, last_error
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, 'not_modified', NULL)
    ON CONFLICT(name) DO UPDATE SET
        tier = excluded.tier,
        format = excluded.format,
        origin = excluded.origin,
        feed_url = excluded.feed_url,
        etag = excluded.etag,
        last_modified = excluded.last_modified,
        last_checked_at = excluded.last_checked_at,
        last_status = 'not_modified',
        last_error = NULL
"""

_TOOL_FAILURE_UPSERT = """
    INSERT INTO tools (
        name, tier, format, origin, feed_url, etag, last_modified,
        last_checked_at, last_synced_at, last_status, last_error
    ) VALUES (?, ?, ?, ?, ?, NULL, NULL, ?, NULL, ?, ?)
    ON CONFLICT(name) DO UPDATE SET
        tier = excluded.tier,
        format = excluded.format,
        origin = excluded.origin,
        feed_url = excluded.feed_url,
        etag = CASE
            WHEN tools.feed_url = excluded.feed_url THEN tools.etag
            ELSE NULL
        END,
        last_modified = CASE
            WHEN tools.feed_url = excluded.feed_url THEN tools.last_modified
            ELSE NULL
        END,
        last_checked_at = excluded.last_checked_at,
        last_status = excluded.last_status,
        last_error = excluded.last_error
"""

_RELEASE_EXISTS = "SELECT 1 FROM releases WHERE tool = ? AND release_id = ?"

_RELEASE_UPSERT = """
    INSERT INTO releases (
        tool, release_id, tag, title, url, published_at, body_md, content_hash,
        first_seen_at, acked_at
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(tool, release_id) DO UPDATE SET
        tag = excluded.tag,
        title = excluded.title,
        url = excluded.url,
        published_at = excluded.published_at,
        body_md = excluded.body_md,
        content_hash = excluded.content_hash
    WHERE releases.tag != excluded.tag
        OR releases.title != excluded.title
        OR releases.url != excluded.url
        OR releases.published_at != excluded.published_at
        OR releases.content_hash != excluded.content_hash
"""

_SYNC_RUN_INSERT = """
    INSERT INTO sync_runs (
        started_at, finished_at, exit_code, tools_requested, tools_checked,
        tools_succeeded, tools_not_modified, tools_failed, releases_inserted,
        releases_updated, error_summary
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


class StorageError(Exception):
    """A classified SQLite schema or operational failure."""

    exit_code: int

    def __init__(self, message: str, *, exit_code: int) -> None:
        self.exit_code = exit_code
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class CachedTool:
    """Persisted tool metadata and conditional-fetch validators."""

    name: str
    feed_url: str
    etag: str | None
    last_modified: str | None


@dataclass(frozen=True, slots=True)
class CachedRelease:
    """Persisted mutable release fields used for dry-run comparisons."""

    tag: str
    title: str
    url: str
    published_at: str
    content_hash: str


@dataclass(frozen=True, slots=True)
class SyncCache:
    """All state read before network I/O."""

    tools: Mapping[str, CachedTool]
    releases: Mapping[tuple[str, str], CachedRelease]


@dataclass(frozen=True, slots=True)
class ToolSyncRecord:
    """One checked tool and its fully processed feed entries."""

    tool: ToolConfig
    status: SyncStatus
    exit_code: int
    http_status: int | None
    etag: str | None
    last_modified: str | None
    error: str | None
    entries_fetched: int
    entries_matched: int
    entries: tuple[FeedEntry, ...]


@dataclass(frozen=True, slots=True)
class SyncCounts:
    """Inserted and updated release totals for a sync or dry-run plan."""

    inserted: int
    updated: int
    per_tool: Mapping[str, tuple[int, int]]


@dataclass(frozen=True, slots=True)
class DigestRow:
    """One joined release/tool row returned by the digest query."""

    tool: str
    tier: DigestTier
    release_id: str
    tag: str
    title: str
    url: str
    published_at: str
    first_seen_at: str
    acked_at: str | None
    content_hash: str
    body_md: str


@dataclass(frozen=True, slots=True)
class DigestQuery:
    """Digest rows after filtering plus the pre-limit match count."""

    total_matching: int
    releases: tuple[DigestRow, ...]


@dataclass(frozen=True, slots=True)
class AckResult:
    """Outcome of one acknowledgment transaction."""

    tools: tuple[str, ...]
    acked_count: int
    not_found: bool = False


@dataclass(frozen=True, slots=True)
class SyncRunSummary:
    """Latest persisted sync run summary."""

    run_id: int
    started_at: str
    finished_at: str
    exit_code: int
    releases_inserted: int
    releases_updated: int


@dataclass(frozen=True, slots=True)
class ToolState:
    """Persisted tool status and release counts."""

    last_status: StatusToolState
    last_checked_at: str | None
    last_synced_at: str | None
    total_releases: int
    unacked_releases: int
    last_error: str | None


@dataclass(frozen=True, slots=True)
class StatusSnapshot:
    """All state needed to build a `status` report."""

    tracked_tools_in_db: int
    total_releases: int
    unacked_releases: int
    last_sync: SyncRunSummary | None
    tools: Mapping[str, ToolState]


def read_sync_cache(state_db: Path) -> SyncCache | None:
    """Read cached validators and release signatures through a read-only URI.

    Returns ``None`` only when the database file does not exist. An existing
    database with unsupported schema state fails closed with exit ``1``.
    """
    if not state_db.exists():
        return None
    connection: sqlite3.Connection | None = None
    try:
        connection = _open_reader(state_db)
        _configure_reader(connection)
        _require_schema(connection)
        tools = {
            str(row[0]): CachedTool(
                name=str(row[0]),
                feed_url=str(row[1]),
                etag=None if row[2] is None else str(row[2]),
                last_modified=None if row[3] is None else str(row[3]),
            )
            for row in connection.execute("SELECT name, feed_url, etag, last_modified FROM tools")
        }
        releases = {
            (str(row[0]), str(row[1])): CachedRelease(
                tag=str(row[2]),
                title=str(row[3]),
                url=str(row[4]),
                published_at=str(row[5]),
                content_hash=str(row[6]),
            )
            for row in connection.execute(
                "SELECT tool, release_id, tag, title, url, published_at, content_hash FROM releases"
            )
        }
        return SyncCache(tools=tools, releases=releases)
    except StorageError:
        raise
    except (sqlite3.Error, OSError) as exc:
        raise StorageError(
            f"cannot read state database {state_db}: {exc}",
            exit_code=EXIT_UNAVAILABLE,
        ) from exc
    finally:
        if connection is not None:
            connection.close()


def read_digest(
    state_db: Path,
    *,
    tools: Sequence[str] | None,
    tier: DigestTier | None,
    include_acked: bool,
    limit: int | None,
) -> DigestQuery:
    """Read digest rows through a read-only URI, newest-first within tier."""
    _require_existing_db(state_db)
    clauses: list[str] = []
    parameters: list[object] = []
    if tools:
        placeholders = ", ".join("?" for _ in tools)
        clauses.append(f"r.tool IN ({placeholders})")
        parameters.extend(tools)
    if tier is not None:
        clauses.append("t.tier = ?")
        parameters.append(tier)
    if not include_acked:
        clauses.append("r.acked_at IS NULL")
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    count_sql = f"SELECT COUNT(*) FROM releases r JOIN tools t ON t.name = r.tool{where}"
    select_sql = (
        "SELECT r.tool, t.tier, r.release_id, r.tag, r.title, r.url, r.published_at, "
        "r.first_seen_at, r.acked_at, r.content_hash, r.body_md "
        f"FROM releases r JOIN tools t ON t.name = r.tool{where} "
        "ORDER BY t.tier ASC, r.published_at DESC, r.tool ASC, r.release_id ASC"
    )
    if limit is not None:
        select_sql += " LIMIT ?"
    connection: sqlite3.Connection | None = None
    try:
        connection = _open_reader(state_db)
        _configure_reader(connection)
        _require_schema(connection)
        count_row = connection.execute(count_sql, parameters).fetchone()
        total_matching = 0 if count_row is None else int(count_row[0])
        select_parameters = [*parameters, limit] if limit is not None else parameters
        rows = connection.execute(select_sql, select_parameters).fetchall()
        return DigestQuery(
            total_matching=total_matching,
            releases=tuple(_digest_row(row) for row in rows),
        )
    except StorageError:
        raise
    except (sqlite3.Error, OSError) as exc:
        raise StorageError(
            f"cannot read state database {state_db}: {exc}",
            exit_code=EXIT_UNAVAILABLE,
        ) from exc
    finally:
        if connection is not None:
            connection.close()


def read_status(state_db: Path) -> StatusSnapshot:
    """Read persisted status totals and latest sync summary read-only."""
    _require_existing_db(state_db)
    connection: sqlite3.Connection | None = None
    try:
        connection = _open_reader(state_db)
        _configure_reader(connection)
        _require_schema(connection)
        tracked_tools = _scalar(connection, "SELECT COUNT(*) FROM tools")
        total_releases, unacked_releases = _release_totals(connection)
        return StatusSnapshot(
            tracked_tools_in_db=tracked_tools,
            total_releases=total_releases,
            unacked_releases=unacked_releases,
            last_sync=_last_sync_run(connection),
            tools=_tool_states(connection),
        )
    except StorageError:
        raise
    except (sqlite3.Error, OSError) as exc:
        raise StorageError(
            f"cannot read state database {state_db}: {exc}",
            exit_code=EXIT_UNAVAILABLE,
        ) from exc
    finally:
        if connection is not None:
            connection.close()


def ack(
    state_db: Path,
    *,
    scope: AckScope,
    tools: Sequence[str],
    release_id: str | None,
    acked_at: str,
) -> AckResult:
    """Mark matching unacknowledged releases in one immediate transaction."""
    _require_existing_db(state_db)
    connection: sqlite3.Connection | None = None
    try:
        connection = _open_writer(state_db)
        _configure_writer(connection)
        _require_schema(connection)
        return _transaction_value(
            connection,
            lambda: _apply_ack(
                connection,
                scope=scope,
                tools=tools,
                release_id=release_id,
                acked_at=acked_at,
            ),
        )
    except StorageError:
        raise
    except (sqlite3.Error, OSError) as exc:
        raise StorageError(
            f"state database write failed for {state_db}: {exc}",
            exit_code=EXIT_UNAVAILABLE,
        ) from exc
    finally:
        if connection is not None:
            connection.close()


def plan_release_counts(
    cache: SyncCache | None,
    records: Sequence[ToolSyncRecord],
) -> SyncCounts:
    """Compute dry-run insert/update counts without touching the database."""
    inserted = 0
    updated = 0
    per_tool: dict[str, tuple[int, int]] = {}
    for record in records:
        tool_inserted = 0
        tool_updated = 0
        if record.status == "ok":
            for entry in record.entries:
                existing = (
                    cache.releases.get((record.tool.name, entry.release_id))
                    if cache is not None
                    else None
                )
                if existing is None:
                    tool_inserted += 1
                elif _release_differs(existing, entry):
                    tool_updated += 1
        per_tool[record.tool.name] = (tool_inserted, tool_updated)
        inserted += tool_inserted
        updated += tool_updated
    return SyncCounts(inserted=inserted, updated=updated, per_tool=per_tool)


def sync(
    *,
    output_dir: Path,
    state_db: Path,
    records: Sequence[ToolSyncRecord],
    started_at: str,
    finished_at: str,
    tools_requested: Sequence[str],
    init_ack: bool,
    exit_code: int,
) -> SyncCounts:
    """Commit all tools, releases, and sync_runs mutations atomically."""
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        state_db.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise StorageError(
            f"cannot create output directory {output_dir}: {exc}",
            exit_code=EXIT_UNAVAILABLE,
        ) from exc

    created_db = not state_db.exists()
    owns_new_db = False
    try:
        try:
            _sweep_temp_files(state_db.parent, state_db.name)
        except OSError as exc:
            raise StorageError(
                f"cannot sweep temporary files in {state_db.parent}: {exc}",
                exit_code=EXIT_UNAVAILABLE,
            ) from exc

        connection: sqlite3.Connection | None = None
        try:
            connection = _open_writer(state_db)
            _configure_writer(connection)
            owns_new_db = created_db and _bootstrappable(connection)
            _ensure_schema(connection)
            return _write_batch(
                connection,
                records=records,
                started_at=started_at,
                finished_at=finished_at,
                tools_requested=tools_requested,
                init_ack=init_ack,
                exit_code=exit_code,
            )
        except StorageError:
            raise
        except (sqlite3.Error, OSError) as exc:
            raise StorageError(
                f"state database write failed for {state_db}: {exc}",
                exit_code=EXIT_UNAVAILABLE,
            ) from exc
        finally:
            if connection is not None:
                connection.close()
    except BaseException:
        if owns_new_db:
            _remove_db_files(state_db)
        raise


def _reader_uri(state_db: Path) -> str:
    quoted = quote(state_db.resolve().as_posix(), safe="/")
    return f"file:{quoted}?mode=ro"


def _open_reader(state_db: Path) -> sqlite3.Connection:
    return sqlite3.connect(_reader_uri(state_db), uri=True, isolation_level=None)


def _configure_reader(connection: sqlite3.Connection) -> None:
    connection.execute("PRAGMA query_only = ON")
    connection.execute("PRAGMA foreign_keys = ON")


def _open_writer(state_db: Path) -> sqlite3.Connection:
    return sqlite3.connect(state_db, isolation_level=None)


def _configure_writer(connection: sqlite3.Connection) -> None:
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA synchronous = NORMAL")
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 5000")


def _require_schema(connection: sqlite3.Connection) -> None:
    version = _user_version(connection)
    if version != SCHEMA_VERSION:
        raise StorageError(
            f"unsupported state database user_version: {version}",
            exit_code=EXIT_SCHEMA_ERROR,
        )
    missing = _missing_tables(connection)
    if missing:
        raise StorageError(
            f"state database is missing required table(s): {', '.join(missing)}",
            exit_code=EXIT_SCHEMA_ERROR,
        )


def _ensure_schema(connection: sqlite3.Connection) -> None:
    version = _user_version(connection)
    if version == 0:
        if _table_count(connection) != 0:
            raise StorageError(
                "existing state database has user_version 0 and contains unknown table(s); "
                "refusing to bootstrap",
                exit_code=EXIT_SCHEMA_ERROR,
            )
        _transaction(connection, lambda: _apply_schema(connection))
        return
    if version != SCHEMA_VERSION:
        raise StorageError(
            f"unsupported state database user_version: {version}",
            exit_code=EXIT_SCHEMA_ERROR,
        )
    missing = _missing_tables(connection)
    if missing:
        raise StorageError(
            f"state database is missing required table(s): {', '.join(missing)}",
            exit_code=EXIT_SCHEMA_ERROR,
        )


def _apply_schema(connection: sqlite3.Connection) -> None:
    for statement in _DDL_STATEMENTS:
        connection.execute(statement)
    connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _user_version(connection: sqlite3.Connection) -> int:
    row = connection.execute("PRAGMA user_version").fetchone()
    return 0 if row is None else int(row[0])


def _table_count(connection: sqlite3.Connection) -> int:
    row = connection.execute("SELECT COUNT(*) FROM sqlite_master WHERE type = 'table'").fetchone()
    return 0 if row is None else int(row[0])


def _bootstrappable(connection: sqlite3.Connection) -> bool:
    """True when the database is an empty, uninitialized file safe to bootstrap."""
    return _user_version(connection) == 0 and _table_count(connection) == 0


def _missing_tables(connection: sqlite3.Connection) -> list[str]:
    names = {
        str(row[0])
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    return sorted(REQUIRED_TABLES - names)


def _transaction(connection: sqlite3.Connection, work: Callable[[], None]) -> None:
    connection.execute("BEGIN IMMEDIATE")
    try:
        work()
        _commit(connection)
    except BaseException:
        _rollback(connection)
        raise


def _transaction_value[T](connection: sqlite3.Connection, work: Callable[[], T]) -> T:
    connection.execute("BEGIN IMMEDIATE")
    try:
        result = work()
        _commit(connection)
    except BaseException:
        _rollback(connection)
        raise
    return result


def _require_existing_db(state_db: Path) -> None:
    if not state_db.is_file():
        raise StorageError(
            f"state database not found at {state_db}; run 'release-ledger sync' first",
            exit_code=EXIT_UNAVAILABLE,
        )


def _digest_row(row: Sequence[object]) -> DigestRow:
    return DigestRow(
        tool=str(row[0]),
        tier=cast(DigestTier, str(row[1])),
        release_id=str(row[2]),
        tag=str(row[3]),
        title=str(row[4]),
        url=str(row[5]),
        published_at=str(row[6]),
        first_seen_at=str(row[7]),
        acked_at=None if row[8] is None else str(row[8]),
        content_hash=str(row[9]),
        body_md=str(row[10]),
    )


def _scalar(
    connection: sqlite3.Connection,
    sql: str,
    parameters: Sequence[object] = (),
) -> int:
    row = connection.execute(sql, parameters).fetchone()
    return 0 if row is None else int(row[0])


def _release_totals(connection: sqlite3.Connection) -> tuple[int, int]:
    row = connection.execute(
        "SELECT COUNT(*), COALESCE(SUM(acked_at IS NULL), 0) FROM releases"
    ).fetchone()
    if row is None:
        return (0, 0)
    return (int(row[0]), int(row[1]))


def _tool_states(connection: sqlite3.Connection) -> Mapping[str, ToolState]:
    counts = {
        str(row[0]): (int(row[1]), int(row[2]))
        for row in connection.execute(
            "SELECT tool, COUNT(*), COALESCE(SUM(acked_at IS NULL), 0) FROM releases GROUP BY tool"
        )
    }
    states: dict[str, ToolState] = {}
    for row in connection.execute(
        "SELECT name, last_status, last_checked_at, last_synced_at, last_error FROM tools"
    ):
        name = str(row[0])
        total, unacked = counts.get(name, (0, 0))
        states[name] = ToolState(
            last_status=cast(StatusToolState, str(row[1])),
            last_checked_at=None if row[2] is None else str(row[2]),
            last_synced_at=None if row[3] is None else str(row[3]),
            total_releases=total,
            unacked_releases=unacked,
            last_error=None if row[4] is None else str(row[4]),
        )
    return states


def _last_sync_run(connection: sqlite3.Connection) -> SyncRunSummary | None:
    row = connection.execute(
        "SELECT run_id, started_at, finished_at, exit_code, releases_inserted, "
        "releases_updated FROM sync_runs ORDER BY run_id DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    return SyncRunSummary(
        run_id=int(row[0]),
        started_at=str(row[1]),
        finished_at=str(row[2]),
        exit_code=int(row[3]),
        releases_inserted=int(row[4]),
        releases_updated=int(row[5]),
    )


def _apply_ack(
    connection: sqlite3.Connection,
    *,
    scope: AckScope,
    tools: Sequence[str],
    release_id: str | None,
    acked_at: str,
) -> AckResult:
    if scope == "release":
        return _ack_release(
            connection,
            tool=tools[0],
            release_id=release_id,
            acked_at=acked_at,
        )
    if scope == "all":
        updated_tools = tuple(
            str(row[0])
            for row in connection.execute(
                "SELECT DISTINCT tool FROM releases WHERE acked_at IS NULL ORDER BY tool"
            )
        )
        cursor = connection.execute(
            "UPDATE releases SET acked_at = ? WHERE acked_at IS NULL",
            (acked_at,),
        )
        return AckResult(tools=updated_tools, acked_count=cursor.rowcount)
    requested = tuple(sorted(tools))
    if not requested:
        return AckResult(tools=(), acked_count=0)
    placeholders = ", ".join("?" for _ in requested)
    cursor = connection.execute(
        f"UPDATE releases SET acked_at = ? WHERE acked_at IS NULL AND tool IN ({placeholders})",
        (acked_at, *requested),
    )
    return AckResult(tools=requested, acked_count=cursor.rowcount)


def _ack_release(
    connection: sqlite3.Connection,
    *,
    tool: str,
    release_id: str | None,
    acked_at: str,
) -> AckResult:
    exists = connection.execute(
        "SELECT 1 FROM releases WHERE tool = ? AND release_id = ?",
        (tool, release_id),
    ).fetchone()
    if exists is None:
        return AckResult(tools=(tool,), acked_count=0, not_found=True)
    cursor = connection.execute(
        "UPDATE releases SET acked_at = ? WHERE tool = ? AND release_id = ? AND acked_at IS NULL",
        (acked_at, tool, release_id),
    )
    return AckResult(tools=(tool,), acked_count=cursor.rowcount)


def _commit(connection: sqlite3.Connection) -> None:
    connection.execute("COMMIT")


def _rollback(connection: sqlite3.Connection) -> None:
    with contextlib.suppress(sqlite3.Error):
        connection.execute("ROLLBACK")


def _write_batch(
    connection: sqlite3.Connection,
    *,
    records: Sequence[ToolSyncRecord],
    started_at: str,
    finished_at: str,
    tools_requested: Sequence[str],
    init_ack: bool,
    exit_code: int,
) -> SyncCounts:
    inserted = 0
    updated = 0
    per_tool: dict[str, tuple[int, int]] = {}
    connection.execute("BEGIN IMMEDIATE")
    try:
        for record in records:
            tool_inserted, tool_updated = _write_record(
                connection,
                record,
                finished_at=finished_at,
                init_ack=init_ack,
            )
            per_tool[record.tool.name] = (tool_inserted, tool_updated)
            inserted += tool_inserted
            updated += tool_updated
        connection.execute(
            _SYNC_RUN_INSERT,
            (
                started_at,
                finished_at,
                exit_code,
                json.dumps(list(tools_requested), separators=(",", ":")),
                len(records),
                sum(1 for record in records if record.status == "ok"),
                sum(1 for record in records if record.status == "not_modified"),
                sum(1 for record in records if record.status in {"schema_error", "unavailable"}),
                inserted,
                updated,
                _error_summary(exit_code, records),
            ),
        )
        _commit(connection)
    except BaseException:
        _rollback(connection)
        raise
    return SyncCounts(inserted=inserted, updated=updated, per_tool=per_tool)


def _write_record(
    connection: sqlite3.Connection,
    record: ToolSyncRecord,
    *,
    finished_at: str,
    init_ack: bool,
) -> tuple[int, int]:
    _upsert_tool(connection, record, finished_at=finished_at)
    if record.status != "ok":
        return (0, 0)
    inserted = 0
    updated = 0
    for entry in record.entries:
        change = _upsert_release(
            connection,
            record,
            entry,
            finished_at=finished_at,
            init_ack=init_ack,
        )
        if change == "inserted":
            inserted += 1
        elif change == "updated":
            updated += 1
    return (inserted, updated)


def _upsert_tool(
    connection: sqlite3.Connection,
    record: ToolSyncRecord,
    *,
    finished_at: str,
) -> None:
    tool = record.tool
    if record.status == "ok":
        connection.execute(
            _TOOL_OK_UPSERT,
            (
                tool.name,
                tool.tier,
                tool.format,
                tool.origin,
                tool.feed_url,
                record.etag,
                record.last_modified,
                finished_at,
                finished_at,
            ),
        )
        return
    if record.status == "not_modified":
        connection.execute(
            _TOOL_NOT_MODIFIED_UPSERT,
            (
                tool.name,
                tool.tier,
                tool.format,
                tool.origin,
                tool.feed_url,
                record.etag,
                record.last_modified,
                finished_at,
            ),
        )
        return
    connection.execute(
        _TOOL_FAILURE_UPSERT,
        (
            tool.name,
            tool.tier,
            tool.format,
            tool.origin,
            tool.feed_url,
            finished_at,
            record.status,
            record.error,
        ),
    )


def _upsert_release(
    connection: sqlite3.Connection,
    record: ToolSyncRecord,
    entry: FeedEntry,
    *,
    finished_at: str,
    init_ack: bool,
) -> Literal["inserted", "updated", "unchanged"]:
    exists = (
        connection.execute(
            _RELEASE_EXISTS,
            (record.tool.name, entry.release_id),
        ).fetchone()
        is not None
    )
    cursor = connection.execute(
        _RELEASE_UPSERT,
        (
            record.tool.name,
            entry.release_id,
            entry.tag,
            entry.title,
            entry.url,
            entry.published_at,
            entry.body_md,
            entry.content_hash,
            finished_at,
            finished_at if init_ack else None,
        ),
    )
    if cursor.rowcount != 1:
        return "unchanged"
    return "updated" if exists else "inserted"


def _release_differs(existing: CachedRelease, entry: FeedEntry) -> bool:
    return (
        existing.tag != entry.tag
        or existing.title != entry.title
        or existing.url != entry.url
        or existing.published_at != entry.published_at
        or existing.content_hash != entry.content_hash
    )


def _error_summary(exit_code: int, records: Sequence[ToolSyncRecord]) -> str | None:
    if exit_code == EXIT_SUCCESS:
        return None
    if exit_code == EXIT_EMPTY_BATCH:
        return "no enabled tools to sync"
    return "; ".join(
        f"{record.tool.name}: {record.error}" for record in records if record.error is not None
    )


def _sweep_temp_files(parent: Path, state_name: str) -> None:
    prefix = f".{state_name}."
    for child in parent.iterdir():
        if child.name.startswith(prefix) and child.name.endswith(".tmp") and child.is_file():
            child.unlink(missing_ok=True)


def _remove_db_files(state_db: Path) -> None:
    for path in (state_db, Path(f"{state_db}-wal"), Path(f"{state_db}-shm")):
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


__all__ = [
    "REQUIRED_TABLES",
    "SCHEMA_VERSION",
    "AckResult",
    "CachedRelease",
    "CachedTool",
    "DigestQuery",
    "DigestRow",
    "StatusSnapshot",
    "StorageError",
    "SyncCache",
    "SyncCounts",
    "SyncRunSummary",
    "ToolState",
    "ToolSyncRecord",
    "ack",
    "plan_release_counts",
    "read_digest",
    "read_status",
    "read_sync_cache",
    "sync",
]
