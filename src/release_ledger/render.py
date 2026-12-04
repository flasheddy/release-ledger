"""Deterministic text and JSON renderers for CLI reports."""

from __future__ import annotations

import json

from pydantic import BaseModel

from release_ledger.exit_codes import EXIT_EMPTY_BATCH
from release_ledger.models import (
    AckReport,
    DigestRelease,
    DigestReport,
    GenericError,
    ReconcileReport,
    StatusReport,
    SyncReport,
    ValidateReport,
)

_STATUS_LABELS = {
    "ok": "ok",
    "not_modified": "304",
    "schema_error": "err",
    "unavailable": "err",
}


def render_validate_report(report: ValidateReport, *, json_output: bool) -> str:
    """Render a validate report as one JSON object or human-readable text."""
    if json_output:
        return _render_json(report)
    if report.ok:
        return (
            f"OK: validated {report.tools_total} tools "
            f"({report.tools_enabled} enabled) from {report.manifest}\n"
        )
    if not report.errors:
        return "Validation failed.\n"
    return "".join(f"- {error}\n" for error in report.errors)


def render_sync_report(report: SyncReport, *, json_output: bool) -> str:
    """Render a sync report as one JSON object or human-readable text."""
    if json_output:
        return _render_json(report)
    lines = [
        f"[{_STATUS_LABELS[result.status]}] {result.tool}: "
        f"+{result.releases_inserted} new, ~{result.releases_updated} updated"
        for result in report.results
    ]
    if report.exit_code == EXIT_EMPTY_BATCH and not report.results:
        lines.append("No enabled tools to sync.")
    else:
        prefix = "Dry-run:" if report.dry_run else "Totals:"
        lines.append(
            f"{prefix} {report.tools_checked} checked, {report.tools_succeeded} ok, "
            f"{report.tools_not_modified} not modified, {report.tools_failed} failed, "
            f"+{report.releases_inserted} new, ~{report.releases_updated} updated"
        )
    return "\n".join(lines) + "\n"


def render_generic_error(error: GenericError, *, json_output: bool) -> str:
    """Render a post-parse fallback error as JSON or human-readable text."""
    if json_output:
        return _render_json(error)
    return f"Error: {error.error}\n"


def render_reconcile_report(report: ReconcileReport, *, json_output: bool) -> str:
    """Render a reconcile report as one JSON object or human-readable text."""
    if json_output:
        return _render_json(report)
    if report.ok:
        total = report.active_entries + report.archive_entries
        return f"OK: {total} chezmoi entries reconciled (0 unclassified, 0 orphaned).\n"
    sections: list[str] = []
    if report.unclassified:
        lines = ["Unclassified:"]
        lines.extend(f"  {entry.source_file}: {entry.package}" for entry in report.unclassified)
        sections.append("\n".join(lines))
    if report.orphaned:
        lines = ["Orphaned:"]
        lines.extend(f"  {entry.tool}: {entry.pattern}" for entry in report.orphaned)
        sections.append("\n".join(lines))
    return "\n\n".join(sections) + "\n"


def render_digest_report(report: DigestReport, *, json_output: bool) -> str:
    """Render a digest report as one JSON object or human-readable text."""
    if json_output:
        return _render_json(report)
    if not report.releases:
        return "No unacknowledged releases.\n"

    by_tier: dict[str, dict[str, list[DigestRelease]]] = {}
    for release in report.releases:
        by_tier.setdefault(release.tier, {}).setdefault(release.tool, []).append(release)

    sections: list[str] = []
    for tier, label in (("core", "Core"), ("secondary", "Secondary")):
        tool_groups = by_tier.get(tier)
        if not tool_groups:
            continue
        ordered_tools = sorted(tool_groups.items(), key=lambda item: item[0])
        ordered_tools.sort(key=lambda item: item[1][0].published_at, reverse=True)
        groups: list[str] = []
        for tool, releases in ordered_tools:
            lines = [tool]
            if releases[0].config_paths:
                lines.append(f"Config: {', '.join(releases[0].config_paths)}")
            header = "\n".join(lines)
            release_blocks = [_digest_release_block(release) for release in releases]
            groups.append(header + "\n" + "\n\n".join(release_blocks))
        sections.append(label + "\n\n" + "\n\n".join(groups))
    return "\n\n".join(sections) + "\n"


def _digest_release_block(release: DigestRelease) -> str:
    heading = release.title if release.title == release.tag else f"{release.title} ({release.tag})"
    return "\n".join(
        [
            heading,
            f"Published: {release.published_at}",
            f"URL: {release.url}",
            release.body_md if release.body_md else "(no release notes)",
        ]
    )


def render_ack_report(report: AckReport, *, json_output: bool) -> str:
    """Render an acknowledgment report as one JSON object or human-readable text."""
    if json_output:
        return _render_json(report)
    if report.exit_code == EXIT_EMPTY_BATCH:
        return f"Release not found: {report.tools[0]} {report.release_id}.\n"
    if report.acked_count > 0:
        return f"Acknowledged {report.acked_count} release(s) at {report.acked_at}.\n"
    return "Acknowledged 0 release(s).\n"


def render_status_report(report: StatusReport, *, json_output: bool) -> str:
    """Render a status report as one JSON object or human-readable text."""
    if json_output:
        return _render_json(report)
    if report.last_sync is None:
        lines = ["Last sync: never"]
    else:
        sync = report.last_sync
        lines = [
            f"Last sync: #{sync.run_id} finished {sync.finished_at} exit {sync.exit_code} "
            f"(+{sync.releases_inserted} new, ~{sync.releases_updated} updated)"
        ]
    lines.append("")
    lines.append("TOOL | TIER | ENABLED | STATUS | CHECKED | SYNCED | RELEASES | UNACKED")
    for tool in report.tools:
        lines.append(
            " | ".join(
                [
                    tool.name,
                    tool.tier,
                    "yes" if tool.enabled else "no",
                    tool.last_status,
                    tool.last_checked_at or "-",
                    tool.last_synced_at or "-",
                    str(tool.total_releases),
                    str(tool.unacked_releases),
                ]
            )
        )
    return "\n".join(lines) + "\n"


def _render_json(report: BaseModel) -> str:
    return json.dumps(report.model_dump(mode="json"), ensure_ascii=False) + "\n"


__all__ = [
    "render_ack_report",
    "render_digest_report",
    "render_generic_error",
    "render_reconcile_report",
    "render_status_report",
    "render_sync_report",
    "render_validate_report",
]
