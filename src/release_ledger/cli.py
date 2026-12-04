"""Command-line entry point and sync orchestration."""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import NoReturn

import httpx

from release_ledger import package_version
from release_ledger.config import ConfigError, load_manifest, resolve_output_paths
from release_ledger.exit_codes import (
    EXIT_EMPTY_BATCH,
    EXIT_EX_USAGE,
    EXIT_SCHEMA_ERROR,
    EXIT_SUCCESS,
    EXIT_UNAVAILABLE,
    resolve_batch_exit,
)
from release_ledger.feeds import FeedEntry, FeedParseError, filter_entries, parse_feed
from release_ledger.http import CachedValidators, FeedFetcher, FetchError
from release_ledger.models import (
    AckReport,
    AckScope,
    DigestRelease,
    DigestReport,
    DigestTier,
    GenericError,
    OrphanedEntry,
    ReconcileReport,
    SettingsConfig,
    StatusReport,
    StatusSync,
    StatusTool,
    SyncReport,
    SyncStatus,
    SyncToolResult,
    ToolConfig,
    UnclassifiedEntry,
    ValidateReport,
)
from release_ledger.reconcile import ReconcileError
from release_ledger.reconcile import reconcile as reconcile_chezmoi
from release_ledger.render import (
    render_ack_report,
    render_digest_report,
    render_generic_error,
    render_reconcile_report,
    render_status_report,
    render_sync_report,
    render_validate_report,
)
from release_ledger.storage import (
    StorageError,
    SyncCache,
    SyncCounts,
    ToolSyncRecord,
    plan_release_counts,
    read_digest,
    read_status,
    read_sync_cache,
)
from release_ledger.storage import ack as acknowledge_releases
from release_ledger.storage import sync as write_sync_state


class _UsageArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        sys.stderr.write(f"error: {message}\n")
        raise SystemExit(EXIT_EX_USAGE)


def _add_common_subcommand_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--manifest",
        type=Path,
        default=argparse.SUPPRESS,
        metavar="PATH",
        help="path to the TOML manifest (default: tools.toml)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="emit one JSON object instead of human-readable output",
    )


def _build_parser() -> _UsageArgumentParser:
    parser = _UsageArgumentParser(
        prog="release-ledger",
        description="Deterministic offline release tracking for curated upstream feeds.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=Path("tools.toml"),
        metavar="PATH",
        help="path to the TOML manifest (default: tools.toml)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit one JSON object instead of human-readable output",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {package_version()}",
    )

    subparsers = parser.add_subparsers(dest="command", metavar="<subcommand>")
    validate_parser = subparsers.add_parser(
        "validate",
        help="validate the manifest schema and boundary rules",
        allow_abbrev=False,
    )
    _add_common_subcommand_arguments(validate_parser)

    sync_parser = subparsers.add_parser(
        "sync",
        help="fetch enabled feeds and persist release history",
        allow_abbrev=False,
    )
    _add_common_subcommand_arguments(sync_parser)
    sync_parser.add_argument(
        "--tool",
        action="append",
        default=[],
        metavar="NAME",
        help="sync the named tool even when disabled (repeatable)",
    )
    sync_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="fetch and report changes without writing state",
    )
    sync_parser.add_argument(
        "--init-ack",
        action="store_true",
        help="acknowledge releases inserted by this sync",
    )

    reconcile_parser = subparsers.add_parser(
        "reconcile",
        help="audit chezmoi package coverage without writing state",
        allow_abbrev=False,
    )
    _add_common_subcommand_arguments(reconcile_parser)
    reconcile_parser.add_argument(
        "--chezmoi-dir",
        type=Path,
        required=True,
        metavar="PATH",
        help="path to the chezmoi source directory",
    )

    digest_parser = subparsers.add_parser(
        "digest",
        help="show unacknowledged releases grouped by tier and tool",
        allow_abbrev=False,
    )
    _add_common_subcommand_arguments(digest_parser)
    digest_parser.add_argument(
        "--tool",
        action="append",
        default=[],
        metavar="NAME",
        help="restrict the digest to the named tool (repeatable)",
    )
    digest_parser.add_argument(
        "--tier",
        choices=["core", "secondary"],
        default=None,
        metavar="TIER",
        help="restrict the digest to one tier (core or secondary)",
    )
    digest_parser.add_argument(
        "--all",
        action="store_true",
        dest="include_acked",
        help="include already acknowledged releases",
    )
    digest_parser.add_argument(
        "--limit",
        type=int,
        default=None,
        metavar="N",
        help="return at most N releases",
    )

    ack_parser = subparsers.add_parser(
        "ack",
        help="acknowledge releases for one or more tools",
        allow_abbrev=False,
    )
    _add_common_subcommand_arguments(ack_parser)
    ack_parser.add_argument(
        "--tool",
        action="append",
        default=[],
        metavar="NAME",
        help="acknowledge unread releases for the named tool (repeatable)",
    )
    ack_parser.add_argument(
        "--all",
        action="store_true",
        dest="ack_all",
        help="acknowledge every unread release",
    )
    ack_parser.add_argument(
        "--release",
        default=None,
        metavar="RELEASE_ID",
        help="acknowledge one release; requires a single --tool",
    )

    status_parser = subparsers.add_parser(
        "status",
        help="summarize the latest sync and per-tool state",
        allow_abbrev=False,
    )
    _add_common_subcommand_arguments(status_parser)
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    """Run the CLI and return a canonical exit code."""
    parser = _build_parser()
    arguments = list(argv) if argv is not None else sys.argv[1:]
    if not arguments:
        parser.print_help()
        return EXIT_SUCCESS

    try:
        args = parser.parse_args(arguments)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_EX_USAGE

    if args.command is None:
        parser.print_help()
        return EXIT_SUCCESS
    if args.command == "validate":
        return _run_validate(Path(args.manifest), json_output=bool(args.json))
    if args.command == "sync":
        return _run_sync(
            Path(args.manifest),
            tool_names=tuple(args.tool),
            dry_run=bool(args.dry_run),
            init_ack=bool(args.init_ack),
            json_output=bool(args.json),
            transport=transport,
        )
    if args.command == "reconcile":
        return _run_reconcile(
            Path(args.manifest),
            Path(args.chezmoi_dir),
            json_output=bool(args.json),
        )
    if args.command == "digest":
        return _run_digest(
            Path(args.manifest),
            tool_names=tuple(args.tool),
            tier=args.tier,
            include_acked=bool(args.include_acked),
            limit=args.limit,
            json_output=bool(args.json),
        )
    if args.command == "ack":
        return _run_ack(
            Path(args.manifest),
            tool_names=tuple(args.tool),
            include_all=bool(args.ack_all),
            release_id=args.release,
            json_output=bool(args.json),
        )
    if args.command == "status":
        return _run_status(Path(args.manifest), json_output=bool(args.json))
    parser.error(f"unsupported command: {args.command}")


def _run_validate(manifest: Path, *, json_output: bool) -> int:
    try:
        config = load_manifest(manifest)
        resolve_output_paths(config.settings)
    except ConfigError as exc:
        if exc.exit_code == EXIT_SCHEMA_ERROR:
            report = ValidateReport(
                ok=False,
                exit_code=EXIT_SCHEMA_ERROR,
                manifest=str(manifest),
                tools_total=0,
                tools_enabled=0,
                allowed_hosts=[],
                errors=list(exc.errors),
            )
            _write_stdout(render_validate_report(report, json_output=json_output))
            return EXIT_SCHEMA_ERROR
        error = GenericError(exit_code=exc.exit_code, error="; ".join(exc.errors))
        _write_generic_error(error, json_output=json_output)
        return exc.exit_code
    except OSError as exc:
        error = GenericError(
            exit_code=EXIT_UNAVAILABLE,
            error=f"cannot read manifest {manifest}: {exc}",
        )
        _write_generic_error(error, json_output=json_output)
        return EXIT_UNAVAILABLE

    report = ValidateReport(
        ok=True,
        exit_code=EXIT_SUCCESS,
        manifest=str(manifest),
        tools_total=len(config.tools),
        tools_enabled=sum(1 for tool in config.tools if tool.enabled),
        allowed_hosts=list(config.settings.allowed_hosts),
        errors=[],
    )
    _write_stdout(render_validate_report(report, json_output=json_output))
    return EXIT_SUCCESS


def _run_reconcile(manifest: Path, chezmoi_dir: Path, *, json_output: bool) -> int:
    try:
        config = load_manifest(manifest)
    except ConfigError as exc:
        return _fail(exc.exit_code, "; ".join(exc.errors), json_output=json_output)
    except OSError as exc:
        return _fail(
            EXIT_UNAVAILABLE,
            f"cannot read manifest {manifest}: {exc}",
            json_output=json_output,
        )

    try:
        result = reconcile_chezmoi(config, chezmoi_dir)
    except ReconcileError as exc:
        return _fail(exc.exit_code, str(exc), json_output=json_output)

    report = ReconcileReport(
        ok=result.exit_code == EXIT_SUCCESS,
        exit_code=result.exit_code,
        chezmoi_dir=result.chezmoi_dir,
        files_scanned=list(result.files_scanned),
        active_entries=result.active_entries,
        archive_entries=result.archive_entries,
        matched_tools=result.matched_tools,
        ignored_entries=result.ignored_entries,
        unclassified=[
            UnclassifiedEntry(source_file=entry.source_file, package=entry.package)
            for entry in result.unclassified
        ],
        orphaned=[
            OrphanedEntry(tool=entry.tool, pattern=entry.pattern) for entry in result.orphaned
        ],
    )
    _write_stdout(render_reconcile_report(report, json_output=json_output))
    return result.exit_code


def _run_digest(
    manifest: Path,
    *,
    tool_names: Sequence[str],
    tier: DigestTier | None,
    include_acked: bool,
    limit: int | None,
    json_output: bool,
) -> int:
    if limit is not None and limit < 1:
        return _fail(EXIT_EX_USAGE, "--limit must be at least 1", json_output=json_output)
    try:
        config = load_manifest(manifest)
    except ConfigError as exc:
        return _fail(exc.exit_code, "; ".join(exc.errors), json_output=json_output)
    except OSError as exc:
        return _fail(
            EXIT_UNAVAILABLE,
            f"cannot read manifest {manifest}: {exc}",
            json_output=json_output,
        )

    try:
        _output_dir, state_db = resolve_output_paths(config.settings)
    except ConfigError as exc:
        return _fail(exc.exit_code, "; ".join(exc.errors), json_output=json_output)

    try:
        requested = _validate_tool_names(config.tools, tool_names)
    except ValueError as exc:
        return _fail(EXIT_EX_USAGE, str(exc), json_output=json_output)

    try:
        query = read_digest(
            state_db,
            tools=requested or None,
            tier=tier,
            include_acked=include_acked,
            limit=limit,
        )
    except StorageError as exc:
        return _fail(exc.exit_code, str(exc), json_output=json_output)

    config_paths = {tool.name: list(tool.config_paths) for tool in config.tools}
    report = DigestReport(
        ok=True,
        exit_code=EXIT_SUCCESS,
        tier=tier,
        limit=limit,
        include_acked=include_acked,
        total_matching=query.total_matching,
        returned_count=len(query.releases),
        releases=[
            DigestRelease(
                tool=row.tool,
                tier=row.tier,
                release_id=row.release_id,
                tag=row.tag,
                title=row.title,
                url=row.url,
                published_at=row.published_at,
                first_seen_at=row.first_seen_at,
                acked_at=row.acked_at,
                content_hash=row.content_hash,
                body_md=row.body_md,
                config_paths=config_paths.get(row.tool, []),
            )
            for row in query.releases
        ],
    )
    _write_stdout(render_digest_report(report, json_output=json_output))
    return EXIT_SUCCESS


def _ack_flag_error(
    *,
    include_all: bool,
    tool_names: Sequence[str],
    release_id: str | None,
) -> str | None:
    if include_all and tool_names:
        return "--all cannot be combined with --tool"
    if not include_all and not tool_names:
        return "ack requires exactly one of --all or --tool"
    if release_id is not None:
        if include_all:
            return "--release cannot be combined with --all"
        if len(tool_names) != 1:
            return "--release requires a single --tool"
    return None


def _run_ack(
    manifest: Path,
    *,
    tool_names: Sequence[str],
    include_all: bool,
    release_id: str | None,
    json_output: bool,
) -> int:
    flag_error = _ack_flag_error(
        include_all=include_all,
        tool_names=tool_names,
        release_id=release_id,
    )
    if flag_error is not None:
        return _fail(EXIT_EX_USAGE, flag_error, json_output=json_output)

    try:
        config = load_manifest(manifest)
    except ConfigError as exc:
        return _fail(exc.exit_code, "; ".join(exc.errors), json_output=json_output)
    except OSError as exc:
        return _fail(
            EXIT_UNAVAILABLE,
            f"cannot read manifest {manifest}: {exc}",
            json_output=json_output,
        )

    try:
        _output_dir, state_db = resolve_output_paths(config.settings)
    except ConfigError as exc:
        return _fail(exc.exit_code, "; ".join(exc.errors), json_output=json_output)

    try:
        requested = _validate_tool_names(config.tools, tool_names)
    except ValueError as exc:
        return _fail(EXIT_EX_USAGE, str(exc), json_output=json_output)

    scope: AckScope = "all" if include_all else ("release" if release_id is not None else "tool")
    acked_at = _utcnow()
    try:
        result = acknowledge_releases(
            state_db,
            scope=scope,
            tools=requested,
            release_id=release_id,
            acked_at=acked_at,
        )
    except StorageError as exc:
        return _fail(exc.exit_code, str(exc), json_output=json_output)

    report_tools = list(result.tools) if scope == "all" else sorted(requested)
    if result.not_found:
        report = AckReport(
            ok=False,
            exit_code=EXIT_EMPTY_BATCH,
            scope=scope,
            tools=report_tools,
            release_id=release_id,
            acked_count=0,
            acked_at=None,
        )
        _write_stdout(render_ack_report(report, json_output=json_output))
        return EXIT_EMPTY_BATCH

    report = AckReport(
        ok=True,
        exit_code=EXIT_SUCCESS,
        scope=scope,
        tools=report_tools,
        release_id=release_id,
        acked_count=result.acked_count,
        acked_at=acked_at if result.acked_count > 0 else None,
    )
    _write_stdout(render_ack_report(report, json_output=json_output))
    return EXIT_SUCCESS


def _run_status(manifest: Path, *, json_output: bool) -> int:
    try:
        config = load_manifest(manifest)
    except ConfigError as exc:
        return _fail(exc.exit_code, "; ".join(exc.errors), json_output=json_output)
    except OSError as exc:
        return _fail(
            EXIT_UNAVAILABLE,
            f"cannot read manifest {manifest}: {exc}",
            json_output=json_output,
        )

    try:
        _output_dir, state_db = resolve_output_paths(config.settings)
    except ConfigError as exc:
        return _fail(exc.exit_code, "; ".join(exc.errors), json_output=json_output)

    try:
        snapshot = read_status(state_db)
    except StorageError as exc:
        return _fail(exc.exit_code, str(exc), json_output=json_output)

    tools: list[StatusTool] = []
    for tool in config.tools:
        state = snapshot.tools.get(tool.name)
        if state is None:
            tools.append(
                StatusTool(
                    name=tool.name,
                    tier=tool.tier,
                    enabled=tool.enabled,
                    last_status="never_synced",
                    last_checked_at=None,
                    last_synced_at=None,
                    total_releases=0,
                    unacked_releases=0,
                    last_error=None,
                )
            )
            continue
        tools.append(
            StatusTool(
                name=tool.name,
                tier=tool.tier,
                enabled=tool.enabled,
                last_status=state.last_status,
                last_checked_at=state.last_checked_at,
                last_synced_at=state.last_synced_at,
                total_releases=state.total_releases,
                unacked_releases=state.unacked_releases,
                last_error=state.last_error,
            )
        )

    last_sync = None
    if snapshot.last_sync is not None:
        last_sync = StatusSync(
            run_id=snapshot.last_sync.run_id,
            started_at=snapshot.last_sync.started_at,
            finished_at=snapshot.last_sync.finished_at,
            exit_code=snapshot.last_sync.exit_code,
            releases_inserted=snapshot.last_sync.releases_inserted,
            releases_updated=snapshot.last_sync.releases_updated,
        )
    report = StatusReport(
        ok=True,
        exit_code=EXIT_SUCCESS,
        state_db=config.settings.state_db,
        configured_tools=len(config.tools),
        enabled_tools=sum(1 for tool in config.tools if tool.enabled),
        tracked_tools_in_db=snapshot.tracked_tools_in_db,
        total_releases=snapshot.total_releases,
        unacked_releases=snapshot.unacked_releases,
        last_sync=last_sync,
        tools=tools,
    )
    _write_stdout(render_status_report(report, json_output=json_output))
    return EXIT_SUCCESS


def _run_sync(
    manifest: Path,
    *,
    tool_names: Sequence[str],
    dry_run: bool,
    init_ack: bool,
    json_output: bool,
    transport: httpx.AsyncBaseTransport | None,
) -> int:
    if dry_run and init_ack:
        return _fail(
            EXIT_EX_USAGE,
            "--dry-run cannot be combined with --init-ack",
            json_output=json_output,
        )
    try:
        config = load_manifest(manifest)
    except ConfigError as exc:
        return _fail(exc.exit_code, "; ".join(exc.errors), json_output=json_output)
    except OSError as exc:
        return _fail(
            EXIT_UNAVAILABLE,
            f"cannot read manifest {manifest}: {exc}",
            json_output=json_output,
        )

    try:
        output_dir, state_db = resolve_output_paths(config.settings)
    except ConfigError as exc:
        return _fail(exc.exit_code, "; ".join(exc.errors), json_output=json_output)

    try:
        selected, requested = _select_tools(config.tools, tool_names)
    except ValueError as exc:
        return _fail(EXIT_EX_USAGE, str(exc), json_output=json_output)

    try:
        cache = read_sync_cache(state_db) if state_db.exists() else None
    except StorageError as exc:
        return _fail(exc.exit_code, str(exc), json_output=json_output)

    started_at = _utcnow()
    if not selected:
        return _run_empty_batch(
            output_dir=output_dir,
            state_db=state_db,
            requested=requested,
            dry_run=dry_run,
            init_ack=init_ack,
            json_output=json_output,
            started_at=started_at,
            finished_at=_utcnow(),
        )

    records = asyncio.run(
        _fetch_records(
            config.settings,
            selected,
            cache=cache,
            transport=transport,
        )
    )
    finished_at = _utcnow()
    exit_code = resolve_batch_exit(record.exit_code for record in records)
    if dry_run:
        counts = plan_release_counts(cache, records)
    else:
        try:
            counts = write_sync_state(
                output_dir=output_dir,
                state_db=state_db,
                records=records,
                started_at=started_at,
                finished_at=finished_at,
                tools_requested=requested,
                init_ack=init_ack,
                exit_code=exit_code,
            )
        except StorageError as exc:
            return _fail(exc.exit_code, str(exc), json_output=json_output)

    report = _build_sync_report(
        records=records,
        counts=counts,
        dry_run=dry_run,
        init_ack=init_ack,
        started_at=started_at,
        finished_at=finished_at,
        exit_code=exit_code,
    )
    _emit_sync_report(report, json_output=json_output)
    return exit_code


def _run_empty_batch(
    *,
    output_dir: Path,
    state_db: Path,
    requested: Sequence[str],
    dry_run: bool,
    init_ack: bool,
    json_output: bool,
    started_at: str,
    finished_at: str,
) -> int:
    counts = SyncCounts(inserted=0, updated=0, per_tool={})
    exit_code = EXIT_EMPTY_BATCH
    if not dry_run:
        try:
            counts = write_sync_state(
                output_dir=output_dir,
                state_db=state_db,
                records=(),
                started_at=started_at,
                finished_at=finished_at,
                tools_requested=requested,
                init_ack=init_ack,
                exit_code=exit_code,
            )
        except StorageError as exc:
            return _fail(exc.exit_code, str(exc), json_output=json_output)
    report = _build_sync_report(
        records=(),
        counts=counts,
        dry_run=dry_run,
        init_ack=init_ack,
        started_at=started_at,
        finished_at=finished_at,
        exit_code=exit_code,
    )
    _emit_sync_report(report, json_output=json_output)
    return exit_code


def _select_tools(
    tools: Sequence[ToolConfig],
    names: Sequence[str],
) -> tuple[list[ToolConfig], list[str]]:
    if not names:
        return [tool for tool in tools if tool.enabled], []
    requested = _validate_tool_names(tools, names)
    by_name = {tool.name: tool for tool in tools}
    return [by_name[name] for name in requested], list(requested)


def _validate_tool_names(
    tools: Sequence[ToolConfig],
    names: Sequence[str],
) -> tuple[str, ...]:
    known = {tool.name for tool in tools}
    unknown = [name for name in names if name not in known]
    if unknown:
        raise ValueError(f"unknown --tool name(s): {', '.join(unknown)}")
    return tuple(dict.fromkeys(names))


async def _fetch_records(
    settings: SettingsConfig,
    tools: Sequence[ToolConfig],
    *,
    cache: SyncCache | None,
    transport: httpx.AsyncBaseTransport | None,
) -> tuple[ToolSyncRecord, ...]:
    async with FeedFetcher(settings, transport=transport) as fetcher:
        return tuple(await asyncio.gather(*(_fetch_one(fetcher, tool, cache) for tool in tools)))


async def _fetch_one(
    fetcher: FeedFetcher,
    tool: ToolConfig,
    cache: SyncCache | None,
) -> ToolSyncRecord:
    validators: CachedValidators | None = None
    if cache is not None:
        cached = cache.tools.get(tool.name)
        if cached is not None and cached.feed_url == tool.feed_url:
            validators = CachedValidators(
                feed_url=cached.feed_url,
                etag=cached.etag,
                last_modified=cached.last_modified,
            )
    http_status: int | None = None
    try:
        fetched = await fetcher.fetch(tool, cached=validators)
        http_status = fetched.http_status
        if fetched.status == "not_modified":
            return _make_record(
                tool,
                status="not_modified",
                exit_code=EXIT_SUCCESS,
                http_status=fetched.http_status,
                etag=fetched.etag,
                last_modified=fetched.last_modified,
            )
        entries = parse_feed(fetched.body if fetched.body is not None else b"", tool=tool)
        matched = filter_entries(entries, tool=tool)
        return _make_record(
            tool,
            status="ok",
            exit_code=EXIT_SUCCESS,
            http_status=fetched.http_status,
            etag=fetched.etag,
            last_modified=fetched.last_modified,
            entries_fetched=len(entries),
            entries_matched=len(matched),
            entries=matched,
        )
    except FetchError as exc:
        failure_status: SyncStatus = (
            "schema_error" if exc.exit_code == EXIT_SCHEMA_ERROR else "unavailable"
        )
        return _make_record(
            tool,
            status=failure_status,
            exit_code=exc.exit_code,
            http_status=exc.http_status,
            error=str(exc),
        )
    except FeedParseError as exc:
        return _make_record(
            tool,
            status="schema_error",
            exit_code=EXIT_SCHEMA_ERROR,
            http_status=http_status,
            error=str(exc),
        )


def _make_record(
    tool: ToolConfig,
    *,
    status: SyncStatus,
    exit_code: int,
    http_status: int | None,
    etag: str | None = None,
    last_modified: str | None = None,
    error: str | None = None,
    entries_fetched: int = 0,
    entries_matched: int = 0,
    entries: tuple[FeedEntry, ...] = (),
) -> ToolSyncRecord:
    return ToolSyncRecord(
        tool=tool,
        status=status,
        exit_code=exit_code,
        http_status=http_status,
        etag=etag,
        last_modified=last_modified,
        error=error,
        entries_fetched=entries_fetched,
        entries_matched=entries_matched,
        entries=entries,
    )


def _build_sync_report(
    *,
    records: Sequence[ToolSyncRecord],
    counts: SyncCounts,
    dry_run: bool,
    init_ack: bool,
    started_at: str,
    finished_at: str,
    exit_code: int,
) -> SyncReport:
    results: list[SyncToolResult] = []
    for record in records:
        tool_inserted, tool_updated = counts.per_tool.get(record.tool.name, (0, 0))
        results.append(
            SyncToolResult(
                tool=record.tool.name,
                status=record.status,
                exit_code=record.exit_code,
                http_status=record.http_status,
                entries_fetched=record.entries_fetched,
                entries_matched=record.entries_matched,
                releases_inserted=tool_inserted,
                releases_updated=tool_updated,
                error=record.error,
            )
        )
    return SyncReport(
        ok=exit_code == EXIT_SUCCESS,
        exit_code=exit_code,
        dry_run=dry_run,
        init_ack=init_ack,
        started_at=started_at,
        finished_at=finished_at,
        tools_checked=len(records),
        tools_succeeded=sum(1 for record in records if record.status == "ok"),
        tools_not_modified=sum(1 for record in records if record.status == "not_modified"),
        tools_failed=sum(
            1 for record in records if record.status in {"schema_error", "unavailable"}
        ),
        releases_inserted=counts.inserted,
        releases_updated=counts.updated,
        results=results,
    )


def _emit_sync_report(report: SyncReport, *, json_output: bool) -> None:
    _write_stdout(render_sync_report(report, json_output=json_output))
    if json_output:
        return
    for result in report.results:
        if result.error is not None:
            sys.stderr.write(f"Error: {result.tool}: {result.error}\n")


def _fail(exit_code: int, message: str, *, json_output: bool) -> int:
    error = GenericError(exit_code=exit_code, error=message)
    _write_generic_error(error, json_output=json_output)
    return exit_code


def _utcnow() -> str:
    return datetime.now(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_generic_error(error: GenericError, *, json_output: bool) -> None:
    rendered = render_generic_error(error, json_output=json_output)
    if json_output:
        _write_stdout(rendered)
    else:
        sys.stderr.write(rendered)


def _write_stdout(text: str) -> None:
    sys.stdout.write(text)


if __name__ == "__main__":
    raise SystemExit(main())
