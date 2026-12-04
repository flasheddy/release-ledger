"""Read-only chezmoi inventory reconciler."""

from __future__ import annotations

import fnmatch
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from release_ledger.exit_codes import (
    EXIT_EX_USAGE,
    EXIT_SCHEMA_ERROR,
    EXIT_SUCCESS,
    EXIT_UNAVAILABLE,
)
from release_ledger.models import ManifestConfig

InventoryHook = Literal["hook00", "hook10"]
InventoryScope = Literal["active", "archive"]

_ERROR_CODES = frozenset({EXIT_SCHEMA_ERROR, EXIT_EX_USAGE, EXIT_UNAVAILABLE})
_PACKAGE_GLOBS = ("00-*.txt", "10-*.txt", "20-*.txt", "30-*.txt")


@dataclass(frozen=True, slots=True)
class InventoryFile:
    """One declared inventory location and its comment rules."""

    source_file: str
    scope: InventoryScope
    hook: InventoryHook


_EXACT_INVENTORY = (
    InventoryFile("packages/flatpak.txt", "active", "hook00"),
    InventoryFile("archive/pacman-foreign.txt", "archive", "hook00"),
    InventoryFile("toolchains/uv.txt", "active", "hook10"),
    InventoryFile("toolchains/cargo.txt", "active", "hook10"),
    InventoryFile("toolchains/bun.txt", "active", "hook10"),
    InventoryFile("toolchains/go.txt", "active", "hook10"),
)


class ReconcileError(Exception):
    """A classified chezmoi inventory failure."""

    exit_code: int

    def __init__(self, message: str, *, exit_code: int) -> None:
        if exit_code not in _ERROR_CODES:
            raise ValueError("ReconcileError exit_code must be 1, 64, or 69")
        self.exit_code = exit_code
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class UnclassifiedEntry:
    """An inventory entry matching neither a tool pattern nor an ignore glob."""

    source_file: str
    package: str


@dataclass(frozen=True, slots=True)
class OrphanedPattern:
    """A declared tool pattern matching zero scanned inventory entries."""

    tool: str
    pattern: str


@dataclass(frozen=True, slots=True)
class ReconcileResult:
    """Read-only reconciliation totals and drift lists."""

    chezmoi_dir: str
    files_scanned: tuple[str, ...]
    active_entries: int
    archive_entries: int
    matched_tools: int
    ignored_entries: int
    unclassified: tuple[UnclassifiedEntry, ...]
    orphaned: tuple[OrphanedPattern, ...]
    exit_code: int


@dataclass(frozen=True, slots=True)
class _Candidate:
    spec: InventoryFile
    path: Path


def reconcile(config: ManifestConfig, chezmoi_dir: Path) -> ReconcileResult:
    """Audit a chezmoi tree read-only against the manifest package patterns."""
    base = _resolve_base(chezmoi_dir)
    candidates = _discover_inventory(base)
    if not candidates:
        raise ReconcileError(
            f"no chezmoi inventory files found under {base}",
            exit_code=EXIT_EX_USAGE,
        )

    scanned = [
        (candidate.spec, _read_inventory(candidate.path, candidate.spec.hook))
        for candidate in candidates
    ]
    active_pairs = [
        (spec.source_file, package)
        for spec, entries in scanned
        if spec.scope == "active"
        for package in entries
    ]
    archive_pairs = [
        (spec.source_file, package)
        for spec, entries in scanned
        if spec.scope == "archive"
        for package in entries
    ]
    matched, ignored, unclassified = _classify(config, active_pairs, archive_pairs)
    orphaned = _collect_orphans(config, (*active_pairs, *archive_pairs))
    exit_code = EXIT_SCHEMA_ERROR if unclassified or orphaned else EXIT_SUCCESS

    return ReconcileResult(
        chezmoi_dir=str(base),
        files_scanned=tuple(candidate.spec.source_file for candidate in candidates),
        active_entries=len(active_pairs),
        archive_entries=len(archive_pairs),
        matched_tools=matched,
        ignored_entries=ignored,
        unclassified=tuple(unclassified),
        orphaned=tuple(orphaned),
        exit_code=exit_code,
    )


def _resolve_base(chezmoi_dir: Path) -> Path:
    try:
        info = chezmoi_dir.stat()
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise ReconcileError(
            f"chezmoi directory not found: {chezmoi_dir}",
            exit_code=EXIT_EX_USAGE,
        ) from exc
    except OSError as exc:
        raise ReconcileError(
            f"cannot inspect chezmoi directory {chezmoi_dir}: {exc}",
            exit_code=EXIT_UNAVAILABLE,
        ) from exc
    if not stat.S_ISDIR(info.st_mode):
        raise ReconcileError(
            f"chezmoi directory is not a directory: {chezmoi_dir}",
            exit_code=EXIT_EX_USAGE,
        )
    try:
        return chezmoi_dir.resolve()
    except OSError as exc:
        raise ReconcileError(
            f"cannot resolve chezmoi directory {chezmoi_dir}: {exc}",
            exit_code=EXIT_UNAVAILABLE,
        ) from exc


def _discover_inventory(base: Path) -> tuple[_Candidate, ...]:
    discovered: dict[str, _Candidate] = {}
    for spec in _EXACT_INVENTORY:
        path = _confined_file(base, spec.source_file)
        if path is not None:
            discovered[spec.source_file] = _Candidate(spec=spec, path=path)
    for spec in _discover_package_files(base):
        path = _confined_file(base, spec.source_file)
        if path is not None:
            discovered[spec.source_file] = _Candidate(spec=spec, path=path)
    return tuple(discovered[name] for name in sorted(discovered))


def _discover_package_files(base: Path) -> tuple[InventoryFile, ...]:
    packages_dir = base / "packages"
    resolved_dir = _confined_path(base, packages_dir)
    if resolved_dir is None:
        return ()
    try:
        info = resolved_dir.stat()
    except FileNotFoundError:
        return ()
    except OSError as exc:
        raise ReconcileError(
            f"cannot stat chezmoi inventory directory {packages_dir}: {exc}",
            exit_code=EXIT_UNAVAILABLE,
        ) from exc
    if not stat.S_ISDIR(info.st_mode):
        return ()
    try:
        names = sorted(entry.name for entry in resolved_dir.iterdir())
    except OSError as exc:
        raise ReconcileError(
            f"cannot list chezmoi inventory directory {packages_dir}: {exc}",
            exit_code=EXIT_UNAVAILABLE,
        ) from exc
    return tuple(
        InventoryFile(f"packages/{name}", "active", "hook00")
        for name in names
        if any(fnmatch.fnmatchcase(name, pattern) for pattern in _PACKAGE_GLOBS)
    )


def _confined_path(base: Path, path: Path) -> Path | None:
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        raise ReconcileError(
            f"cannot inspect chezmoi inventory path {path}: {exc}",
            exit_code=EXIT_UNAVAILABLE,
        ) from exc
    try:
        resolved = path.resolve()
    except OSError as exc:
        raise ReconcileError(
            f"cannot resolve chezmoi inventory path {path}: {exc}",
            exit_code=EXIT_UNAVAILABLE,
        ) from exc
    if not resolved.is_relative_to(base):
        raise ReconcileError(
            f"chezmoi inventory path escapes the source directory: {path}",
            exit_code=EXIT_SCHEMA_ERROR,
        )
    return resolved


def _confined_file(base: Path, relative: str) -> Path | None:
    resolved = _confined_path(base, base / relative)
    if resolved is None:
        return None
    try:
        info = resolved.stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ReconcileError(
            f"cannot stat chezmoi inventory file {relative}: {exc}",
            exit_code=EXIT_UNAVAILABLE,
        ) from exc
    if not stat.S_ISREG(info.st_mode):
        return None
    return resolved


def _read_inventory(path: Path, hook: InventoryHook) -> tuple[str, ...]:
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ReconcileError(
            f"chezmoi inventory file is not valid UTF-8: {path}",
            exit_code=EXIT_SCHEMA_ERROR,
        ) from exc
    except OSError as exc:
        raise ReconcileError(
            f"cannot read chezmoi inventory file {path}: {exc}",
            exit_code=EXIT_UNAVAILABLE,
        ) from exc
    if hook == "hook00":
        return _parse_hook00(text)
    return _parse_hook10(text)


def _parse_hook00(text: str) -> tuple[str, ...]:
    entries: list[str] = []
    for raw_line in text.splitlines():
        entry = raw_line.split("#", 1)[0].strip()
        if entry:
            entries.append(entry)
    return tuple(dict.fromkeys(entries))


def _parse_hook10(text: str) -> tuple[str, ...]:
    entries: list[str] = []
    for raw_line in text.splitlines():
        if raw_line.startswith("#"):
            continue
        entry = raw_line.strip()
        if entry:
            entries.append(entry)
    return tuple(dict.fromkeys(entries))


def _classify(
    config: ManifestConfig,
    active_pairs: Sequence[tuple[str, str]],
    archive_pairs: Sequence[tuple[str, str]],
) -> tuple[int, int, list[UnclassifiedEntry]]:
    tool_patterns = tuple(pattern for tool in config.tools for pattern in tool.chezmoi_packages)
    matched = 0
    ignored = 0
    unclassified: list[UnclassifiedEntry] = []
    for source_file, package in (*active_pairs, *archive_pairs):
        if any(fnmatch.fnmatchcase(package, pattern) for pattern in tool_patterns):
            matched += 1
        elif any(fnmatch.fnmatchcase(package, pattern) for pattern in config.chezmoi.ignore):
            ignored += 1
        else:
            unclassified.append(UnclassifiedEntry(source_file=source_file, package=package))
    unclassified.sort(key=lambda entry: (entry.source_file, entry.package))
    return matched, ignored, unclassified


def _collect_orphans(
    config: ManifestConfig,
    inventory_pairs: Sequence[tuple[str, str]],
) -> list[OrphanedPattern]:
    orphaned: list[OrphanedPattern] = []
    for tool in config.tools:
        if tool.origin != "declared":
            continue
        orphaned.extend(
            OrphanedPattern(tool=tool.name, pattern=pattern)
            for pattern in tool.chezmoi_packages
            if not any(fnmatch.fnmatchcase(package, pattern) for _, package in inventory_pairs)
        )
    orphaned.sort(key=lambda entry: (entry.tool, entry.pattern))
    return orphaned


__all__ = [
    "InventoryFile",
    "InventoryHook",
    "InventoryScope",
    "OrphanedPattern",
    "ReconcileError",
    "ReconcileResult",
    "UnclassifiedEntry",
    "reconcile",
]
