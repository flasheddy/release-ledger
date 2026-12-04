"""Offline read-only chezmoi reconciler tests."""

from __future__ import annotations

import json
import shutil
import socket
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

from release_ledger.cli import main
from release_ledger.config import load_manifest
from release_ledger.exit_codes import (
    EXIT_EX_USAGE,
    EXIT_SCHEMA_ERROR,
    EXIT_SUCCESS,
    EXIT_UNAVAILABLE,
)
from release_ledger.models import ManifestConfig
from release_ledger.reconcile import (
    OrphanedPattern,
    ReconcileError,
    ReconcileResult,
    UnclassifiedEntry,
    reconcile,
)

FIXTURE_TREE = Path(__file__).resolve().parent / "fixtures" / "chezmoi" / "workstation"
CANONICAL_FILES_SCANNED = (
    "archive/pacman-foreign.txt",
    "packages/00-base.txt",
    "packages/10-desktop.txt",
    "packages/20-dev.txt",
    "packages/30-extra.txt",
    "packages/flatpak.txt",
    "toolchains/bun.txt",
    "toolchains/cargo.txt",
    "toolchains/go.txt",
    "toolchains/uv.txt",
)


@pytest.fixture(autouse=True)
def _block_live_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    def blocked(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("live network access is forbidden in tests")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)


@dataclass(frozen=True)
class _Tool:
    name: str
    origin: str = "bootstrap"
    packages: tuple[str, ...] = ()
    enabled: bool = True


_CANONICAL_TOOLS = (
    _Tool("cachy-update", "declared", ("cachy-update",)),
    _Tool("helix", "declared", ("helix",)),
    _Tool("cosmic-epoch", "declared", ("cosmic-*",)),
    _Tool("flatpak-app", "declared", ("com.example.App",)),
    _Tool("ruff", "declared", ("ruff",)),
    _Tool("ty", "declared", ("ty",)),
    _Tool("cargo-nextest", "declared", ("cargo-nextest",)),
    _Tool("go", "declared", ("go",)),
    _Tool("gopls", "declared", ("gopls",)),
    _Tool("uv", "bootstrap", ("uv",)),
    _Tool("rustup", "bootstrap", ("rustup",)),
    _Tool("bun", "bootstrap", ("bun*",)),
    _Tool("archive-keeper", "bootstrap", ("old-pkg",)),
    _Tool("dedupe", "bootstrap", ("duplicate-pkg",)),
)
_CANONICAL_IGNORE = ("ignored-*", "flatpak-*", "cosmic-desktop*", "cargo-binstall")


def _write_manifest(
    tmp_path: Path,
    tools: Sequence[_Tool],
    ignore: Sequence[str] = (),
) -> Path:
    output_dir = tmp_path / "out"
    state_db = output_dir / "state.db"
    lines = [
        "[settings]",
        f"output_dir = {json.dumps(output_dir.as_posix())}",
        f"state_db = {json.dumps(state_db.as_posix())}",
        'allowed_hosts = ["github.com"]',
        'user_agent = "release-ledger-test/1.0"',
        "min_interval_seconds = 0.0",
        "",
    ]
    if ignore:
        lines.extend(["[chezmoi]", f"ignore = {json.dumps(list(ignore))}", ""])
    for tool in tools:
        feed_url = f"https://github.com/example/{tool.name}/releases.atom"
        lines.extend(
            [
                "[[tools]]",
                f"name = {json.dumps(tool.name)}",
                'tier = "core"',
                f"enabled = {str(tool.enabled).lower()}",
                f"feed_url = {json.dumps(feed_url)}",
                'format = "atom"',
                f"origin = {json.dumps(tool.origin)}",
            ]
        )
        if tool.packages:
            lines.append(f"chezmoi_packages = {json.dumps(list(tool.packages))}")
        lines.append("")
    manifest = tmp_path / "tools.toml"
    manifest.write_text("\n".join(lines), encoding="utf-8")
    return manifest


def _load(
    tmp_path: Path,
    tools: Sequence[_Tool],
    ignore: Sequence[str] = (),
) -> ManifestConfig:
    return load_manifest(_write_manifest(tmp_path, tools, ignore))


def _write_tree(root: Path, files: Mapping[str, str | bytes]) -> None:
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")


def _copy_fixture(tmp_path: Path) -> Path:
    target = tmp_path / "chezmoi"
    shutil.copytree(FIXTURE_TREE, target)
    return target


def _snapshot(root: Path) -> dict[str, tuple[bool, bytes | None, int]]:
    state: dict[str, tuple[bool, bytes | None, int]] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        is_dir = path.is_dir()
        state[relative] = (
            is_dir,
            None if is_dir else path.read_bytes(),
            path.stat().st_mtime_ns,
        )
    return state


def _assert_partition(result: ReconcileResult) -> None:
    assert result.active_entries + result.archive_entries == (
        result.matched_tools + result.ignored_entries + len(result.unclassified)
    )


def test_clean_fixture_zero_drift(tmp_path: Path) -> None:
    config = _load(tmp_path, _CANONICAL_TOOLS, _CANONICAL_IGNORE)

    result = reconcile(config, FIXTURE_TREE)

    assert result.exit_code == EXIT_SUCCESS
    assert result.chezmoi_dir == str(FIXTURE_TREE.resolve())
    assert result.files_scanned == CANONICAL_FILES_SCANNED
    assert result.active_entries == 18
    assert result.archive_entries == 1
    assert result.matched_tools == 16
    assert result.ignored_entries == 3
    assert result.unclassified == ()
    assert result.orphaned == ()
    _assert_partition(result)


def test_cli_json_clean_matches_frozen_schema(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest = _write_manifest(tmp_path, _CANONICAL_TOOLS, _CANONICAL_IGNORE)

    exit_code = main(
        [
            "--manifest",
            str(manifest),
            "reconcile",
            "--chezmoi-dir",
            str(FIXTURE_TREE),
            "--json",
        ]
    )

    assert exit_code == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(captured.out) == {
        "ok": True,
        "exit_code": 0,
        "chezmoi_dir": str(FIXTURE_TREE.resolve()),
        "files_scanned": list(CANONICAL_FILES_SCANNED),
        "active_entries": 18,
        "archive_entries": 1,
        "matched_tools": 16,
        "ignored_entries": 3,
        "unclassified": [],
        "orphaned": [],
    }


def test_cli_text_clean_summary(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    manifest = _write_manifest(tmp_path, _CANONICAL_TOOLS, _CANONICAL_IGNORE)

    exit_code = main(["--manifest", str(manifest), "reconcile", "--chezmoi-dir", str(FIXTURE_TREE)])

    assert exit_code == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.out == ("OK: 19 chezmoi entries reconciled (0 unclassified, 0 orphaned).\n")
    assert captured.err == ""


@pytest.mark.parametrize("position", ["before", "after"])
def test_json_is_accepted_before_or_after_subcommand(
    position: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest = _write_manifest(tmp_path, _CANONICAL_TOOLS, _CANONICAL_IGNORE)
    argv = ["--manifest", str(manifest)]
    if position == "before":
        argv.append("--json")
    argv.extend(["reconcile", "--chezmoi-dir", str(FIXTURE_TREE)])
    if position == "after":
        argv.append("--json")

    assert main(argv) == EXIT_SUCCESS
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["files_scanned"] == list(CANONICAL_FILES_SCANNED)


def test_cli_json_reports_resolved_chezmoi_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tree = _copy_fixture(tmp_path)
    manifest = _write_manifest(tmp_path, _CANONICAL_TOOLS, _CANONICAL_IGNORE)
    monkeypatch.chdir(tmp_path)

    assert (
        main(
            [
                "--manifest",
                str(manifest),
                "reconcile",
                "--chezmoi-dir",
                "chezmoi",
                "--json",
            ]
        )
        == EXIT_SUCCESS
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["chezmoi_dir"] == str(tree.resolve())


def test_hook00_strips_inline_comments_and_trims(tmp_path: Path) -> None:
    tree = tmp_path / "chezmoi"
    _write_tree(
        tree,
        {
            "packages/00-base.txt": (
                "# full comment\n"
                "   # indented comment\n"
                "pkg-a # inline\n"
                "pkg-b#tight\n"
                "   \n"
                "pkg-c   \n"
            )
        },
    )
    config = _load(
        tmp_path,
        (_Tool("boot", "bootstrap", ("pkg-a", "pkg-b", "pkg-c")),),
    )

    result = reconcile(config, tree)

    assert result.exit_code == EXIT_SUCCESS
    assert result.active_entries == 3
    assert result.matched_tools == 3
    assert result.unclassified == ()


def test_hook00_applies_to_flatpak(tmp_path: Path) -> None:
    tree = tmp_path / "chezmoi"
    _write_tree(tree, {"packages/flatpak.txt": "com.example.App # inline note\n"})
    config = _load(tmp_path, (_Tool("flatpak", "bootstrap", ("com.example.App",)),))

    result = reconcile(config, tree)

    assert result.exit_code == EXIT_SUCCESS
    assert result.active_entries == 1
    assert result.matched_tools == 1


def test_hook00_applies_to_archive(tmp_path: Path) -> None:
    tree = tmp_path / "chezmoi"
    _write_tree(tree, {"archive/pacman-foreign.txt": "old-pkg # inline note\n"})
    config = _load(tmp_path, (_Tool("archive", "bootstrap", ("old-pkg",)),))

    result = reconcile(config, tree)

    assert result.exit_code == EXIT_SUCCESS
    assert result.archive_entries == 1
    assert result.matched_tools == 1


@pytest.mark.parametrize("toolchain", ["uv", "cargo", "bun", "go"])
def test_hook10_skips_only_column_one_comments(toolchain: str, tmp_path: Path) -> None:
    tree = tmp_path / "chezmoi"
    _write_tree(
        tree,
        {f"toolchains/{toolchain}.txt": ("# column-one comment\n   #indented-hash\npkg#inline\n")},
    )
    config = _load(
        tmp_path,
        (_Tool("boot", "bootstrap", ("#indented-hash", "pkg#inline")),),
    )

    result = reconcile(config, tree)

    assert result.exit_code == EXIT_SUCCESS
    assert result.active_entries == 2
    assert result.matched_tools == 2


def test_hook10_preserves_inline_hash_and_spaces(tmp_path: Path) -> None:
    tree = tmp_path / "chezmoi"
    _write_tree(tree, {"toolchains/uv.txt": "pkg-space # kept\n"})
    config = _load(tmp_path, (_Tool("boot", "bootstrap"),))

    result = reconcile(config, tree)

    assert result.exit_code == EXIT_SCHEMA_ERROR
    assert result.active_entries == 1
    assert result.unclassified == (
        UnclassifiedEntry(source_file="toolchains/uv.txt", package="pkg-space # kept"),
    )


def test_tracked_pattern_wins_over_ignore(tmp_path: Path) -> None:
    tree = tmp_path / "chezmoi"
    _write_tree(tree, {"packages/00-base.txt": "cosmic-desktop\n"})
    config = _load(
        tmp_path,
        (_Tool("cosmic-epoch", "declared", ("cosmic-*",)),),
        ("cosmic-desktop*",),
    )

    result = reconcile(config, tree)

    assert result.exit_code == EXIT_SUCCESS
    assert result.matched_tools == 1
    assert result.ignored_entries == 0
    assert result.unclassified == ()
    _assert_partition(result)


def test_disabled_tool_packages_still_match(tmp_path: Path) -> None:
    tree = tmp_path / "chezmoi"
    _write_tree(tree, {"packages/00-base.txt": "present-pkg\n"})
    config = _load(
        tmp_path,
        (_Tool("disabled-tool", "declared", ("present-pkg",), enabled=False),),
    )

    result = reconcile(config, tree)

    assert result.exit_code == EXIT_SUCCESS
    assert result.matched_tools == 1
    assert result.orphaned == ()


def test_entry_matching_multiple_tools_counts_once(tmp_path: Path) -> None:
    tree = tmp_path / "chezmoi"
    _write_tree(tree, {"packages/00-base.txt": "shared\n"})
    config = _load(
        tmp_path,
        (
            _Tool("alpha", "declared", ("sh*",)),
            _Tool("beta", "declared", ("*ed",)),
        ),
    )

    result = reconcile(config, tree)

    assert result.exit_code == EXIT_SUCCESS
    assert result.matched_tools == 1
    assert result.orphaned == ()
    _assert_partition(result)


def test_duplicate_lines_deduped_per_file(tmp_path: Path) -> None:
    tree = tmp_path / "chezmoi"
    _write_tree(tree, {"packages/00-base.txt": "dup\ndup\n"})
    config = _load(tmp_path, (_Tool("boot", "bootstrap", ("dup",)),))

    result = reconcile(config, tree)

    assert result.exit_code == EXIT_SUCCESS
    assert result.active_entries == 1
    assert result.matched_tools == 1


def test_unclassified_active_and_archive_sorted(tmp_path: Path) -> None:
    tree = tmp_path / "chezmoi"
    _write_tree(
        tree,
        {
            "packages/00-base.txt": "zzz\naaa\n",
            "packages/10-desktop.txt": "bbb\n",
            "archive/pacman-foreign.txt": "mmm\n",
        },
    )
    config = _load(tmp_path, (_Tool("boot", "bootstrap"),))

    result = reconcile(config, tree)

    assert result.exit_code == EXIT_SCHEMA_ERROR
    assert result.unclassified == (
        UnclassifiedEntry(source_file="archive/pacman-foreign.txt", package="mmm"),
        UnclassifiedEntry(source_file="packages/00-base.txt", package="aaa"),
        UnclassifiedEntry(source_file="packages/00-base.txt", package="zzz"),
        UnclassifiedEntry(source_file="packages/10-desktop.txt", package="bbb"),
    )
    assert result.active_entries == 3
    assert result.archive_entries == 1
    assert result.matched_tools == 0
    assert result.ignored_entries == 0
    _assert_partition(result)


def test_declared_orphans_scan_archive_and_active(tmp_path: Path) -> None:
    tree = tmp_path / "chezmoi"
    _write_tree(
        tree,
        {
            "packages/00-base.txt": "present-pkg\n",
            "archive/pacman-foreign.txt": "archive-only-pkg\n",
        },
    )
    config = _load(
        tmp_path,
        (
            _Tool("declared-present", "declared", ("present-pkg",)),
            _Tool("declared-missing", "declared", ("missing-pkg",)),
            _Tool("declared-archive", "declared", ("archive-only-pkg",)),
            _Tool("disabled-declared", "declared", ("disabled-pkg",), enabled=False),
            _Tool("boot", "bootstrap", ("boot-missing",)),
            _Tool("rust", "transitive"),
            _Tool("cachyos", "umbrella"),
        ),
    )

    result = reconcile(config, tree)

    assert result.exit_code == EXIT_SCHEMA_ERROR
    # archive/pacman-foreign.txt participates in orphan detection (Hook 00 AUR
    # install list), so a declared pattern present only there is satisfied.
    assert (
        OrphanedPattern(tool="declared-archive", pattern="archive-only-pkg") not in result.orphaned
    )
    # A declared pattern absent from every scanned file is orphaned.
    assert result.orphaned == (
        OrphanedPattern(tool="declared-missing", pattern="missing-pkg"),
        OrphanedPattern(tool="disabled-declared", pattern="disabled-pkg"),
    )
    assert result.matched_tools == 2
    assert result.active_entries == 1
    assert result.archive_entries == 1
    _assert_partition(result)


def test_bootstrap_absent_from_tree_is_not_orphaned(tmp_path: Path) -> None:
    tree = tmp_path / "chezmoi"
    _write_tree(tree, {"packages/00-base.txt": "present-pkg\n"})
    config = _load(
        tmp_path,
        (
            _Tool("present", "declared", ("present-pkg",)),
            _Tool("boot", "bootstrap", ("absent-pkg",)),
        ),
    )

    result = reconcile(config, tree)

    assert result.exit_code == EXIT_SUCCESS
    assert result.orphaned == ()
    assert result.matched_tools == 1


def test_matching_is_case_sensitive(tmp_path: Path) -> None:
    tree = tmp_path / "chezmoi"
    _write_tree(tree, {"packages/00-base.txt": "UV\n"})
    config = _load(tmp_path, (_Tool("helix", "declared", ("uv",)),))

    result = reconcile(config, tree)

    assert result.exit_code == EXIT_SCHEMA_ERROR
    assert result.unclassified == (
        UnclassifiedEntry(source_file="packages/00-base.txt", package="UV"),
    )
    assert result.orphaned == (OrphanedPattern(tool="helix", pattern="uv"),)


def test_only_declared_inventory_paths_are_scanned(tmp_path: Path) -> None:
    tree = tmp_path / "chezmoi"
    _write_tree(
        tree,
        {
            "packages/flatpak.txt": "flatpak-pkg\n",
            "packages/40-not-scanned.txt": "ignored-entry\n",
            "toolchains/node.txt": "ignored-entry\n",
        },
    )
    (tree / "packages" / "00-directory.txt").mkdir()
    config = _load(tmp_path, (_Tool("boot", "bootstrap", ("flatpak-pkg",)),))

    result = reconcile(config, tree)

    assert result.exit_code == EXIT_SUCCESS
    assert result.files_scanned == ("packages/flatpak.txt",)
    assert result.active_entries == 1
    assert result.matched_tools == 1


def test_non_directory_inventory_parent_is_ignored(tmp_path: Path) -> None:
    tree = tmp_path / "chezmoi"
    _write_tree(tree, {"packages/flatpak.txt": "flatpak-pkg\n"})
    (tree / "toolchains").write_text("not a directory", encoding="utf-8")
    config = _load(tmp_path, (_Tool("boot", "bootstrap", ("flatpak-pkg",)),))

    result = reconcile(config, tree)

    assert result.exit_code == EXIT_SUCCESS
    assert result.files_scanned == ("packages/flatpak.txt",)


@pytest.mark.parametrize("declared", [False, True])
def test_empty_existing_inventory_files_are_scanned(
    declared: bool,
    tmp_path: Path,
) -> None:
    tree = tmp_path / "chezmoi"
    _write_tree(tree, {"packages/00-base.txt": "", "toolchains/uv.txt": ""})
    tools = (_Tool("helix", "declared", ("helix",)),) if declared else (_Tool("boot", "bootstrap"),)

    result = reconcile(_load(tmp_path, tools), tree)

    assert result.files_scanned == ("packages/00-base.txt", "toolchains/uv.txt")
    assert result.active_entries == 0
    if declared:
        assert result.exit_code == EXIT_SCHEMA_ERROR
        assert result.orphaned == (OrphanedPattern(tool="helix", pattern="helix"),)
    else:
        assert result.exit_code == EXIT_SUCCESS
        assert result.orphaned == ()


@pytest.mark.parametrize("kind", ["missing", "file", "empty"])
def test_invalid_chezmoi_dir_is_usage_error(kind: str, tmp_path: Path) -> None:
    config = _load(tmp_path, (_Tool("boot", "bootstrap"),))
    target = tmp_path / "chezmoi"
    if kind == "file":
        target.write_text("not a directory", encoding="utf-8")
    elif kind == "empty":
        target.mkdir()

    with pytest.raises(ReconcileError) as exc_info:
        reconcile(config, target)

    assert exc_info.value.exit_code == EXIT_EX_USAGE


def test_chezmoi_dir_below_regular_file_is_usage_error(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    config = _load(tmp_path, (_Tool("boot", "bootstrap"),))

    with pytest.raises(ReconcileError) as exc_info:
        reconcile(config, blocker / "chezmoi")

    assert exc_info.value.exit_code == EXIT_EX_USAGE


def test_cli_invalid_chezmoi_dir_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    manifest = _write_manifest(tmp_path, (_Tool("boot", "bootstrap"),))
    missing = tmp_path / "missing"

    exit_code = main(
        [
            "--manifest",
            str(manifest),
            "reconcile",
            "--chezmoi-dir",
            str(missing),
            "--json",
        ]
    )

    assert exit_code == EXIT_EX_USAGE
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["exit_code"] == EXIT_EX_USAGE
    assert "error" in payload


def test_cli_invalid_chezmoi_dir_text_uses_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest = _write_manifest(tmp_path, (_Tool("boot", "bootstrap"),))

    exit_code = main(
        [
            "--manifest",
            str(manifest),
            "reconcile",
            "--chezmoi-dir",
            str(tmp_path / "missing"),
        ]
    )

    assert exit_code == EXIT_EX_USAGE
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Error:" in captured.err


def test_unreadable_inventory_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = tmp_path / "chezmoi"
    inventory = tree / "packages" / "00-base.txt"
    _write_tree(tree, {"packages/00-base.txt": "pkg\n"})
    config = _load(tmp_path, (_Tool("boot", "bootstrap"),))

    original_read_text = Path.read_text

    def denied(self: Path, encoding: str | None = None, errors: str | None = None) -> str:
        if self == inventory:
            raise PermissionError("denied")
        return original_read_text(self, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", denied)

    with pytest.raises(ReconcileError) as exc_info:
        reconcile(config, tree)

    assert exc_info.value.exit_code == EXIT_UNAVAILABLE


def test_unreadable_packages_directory_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = tmp_path / "chezmoi"
    _write_tree(tree, {"packages/00-base.txt": "pkg\n"})
    config = _load(tmp_path, (_Tool("boot", "bootstrap"),))
    packages_dir = (tree / "packages").resolve()

    original_iterdir = Path.iterdir

    def denied(self: Path) -> Iterator[Path]:
        if self == packages_dir:
            raise PermissionError("denied")
        return original_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", denied)

    with pytest.raises(ReconcileError) as exc_info:
        reconcile(config, tree)

    assert exc_info.value.exit_code == EXIT_UNAVAILABLE


def test_cli_unreadable_inventory_json_is_generic_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tree = tmp_path / "chezmoi"
    inventory = tree / "packages" / "00-base.txt"
    _write_tree(tree, {"packages/00-base.txt": "pkg\n"})
    manifest = _write_manifest(tmp_path, (_Tool("boot", "bootstrap"),))

    original_read_text = Path.read_text

    def denied(self: Path, encoding: str | None = None, errors: str | None = None) -> str:
        if self == inventory:
            raise PermissionError("denied")
        return original_read_text(self, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", denied)

    exit_code = main(
        ["--manifest", str(manifest), "reconcile", "--chezmoi-dir", str(tree), "--json"]
    )

    assert exit_code == EXIT_UNAVAILABLE
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["exit_code"] == EXIT_UNAVAILABLE
    assert "chezmoi_dir" not in payload


def test_invalid_utf8_inventory_is_schema_error(tmp_path: Path) -> None:
    tree = tmp_path / "chezmoi"
    _write_tree(tree, {"packages/00-base.txt": b"\xff\xfe"})
    config = _load(tmp_path, (_Tool("boot", "bootstrap"),))

    with pytest.raises(ReconcileError) as exc_info:
        reconcile(config, tree)

    assert exc_info.value.exit_code == EXIT_SCHEMA_ERROR


def test_cli_invalid_utf8_inventory_is_generic_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = tmp_path / "chezmoi"
    _write_tree(tree, {"packages/00-base.txt": b"\xff\xfe"})
    manifest = _write_manifest(tmp_path, (_Tool("boot", "bootstrap"),))

    exit_code = main(
        ["--manifest", str(manifest), "reconcile", "--chezmoi-dir", str(tree), "--json"]
    )

    assert exit_code == EXIT_SCHEMA_ERROR
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["exit_code"] == EXIT_SCHEMA_ERROR
    assert "chezmoi_dir" not in payload


def test_inventory_file_symlink_escape_is_schema_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = tmp_path / "chezmoi"
    _write_tree(tree, {"packages/00-base.txt": "placeholder\n"})
    inventory = tree / "packages" / "00-base.txt"
    inventory.unlink()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside-pkg\n", encoding="utf-8")
    inventory.symlink_to(outside)
    manifest = _write_manifest(tmp_path, (_Tool("boot", "bootstrap"),))

    exit_code = main(
        ["--manifest", str(manifest), "reconcile", "--chezmoi-dir", str(tree), "--json"]
    )

    assert exit_code == EXIT_SCHEMA_ERROR
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["exit_code"] == EXIT_SCHEMA_ERROR
    assert "chezmoi_dir" not in payload


def test_packages_parent_symlink_escape_is_schema_error(tmp_path: Path) -> None:
    tree = tmp_path / "chezmoi"
    tree.mkdir()
    outside = tmp_path / "outside-packages"
    _write_tree(outside, {"00-base.txt": "outside-pkg\n"})
    (tree / "packages").symlink_to(outside)
    config = _load(tmp_path, (_Tool("boot", "bootstrap"),))

    with pytest.raises(ReconcileError) as exc_info:
        reconcile(config, tree)

    assert exc_info.value.exit_code == EXIT_SCHEMA_ERROR


def test_inventory_symlink_inside_is_allowed(tmp_path: Path) -> None:
    tree = tmp_path / "chezmoi"
    _write_tree(tree, {"real/00-base.txt": "inside-pkg\n"})
    (tree / "packages").mkdir()
    (tree / "packages" / "00-base.txt").symlink_to(tree / "real" / "00-base.txt")
    config = _load(tmp_path, (_Tool("boot", "bootstrap", ("inside-pkg",)),))

    result = reconcile(config, tree)

    assert result.exit_code == EXIT_SUCCESS
    assert result.files_scanned == ("packages/00-base.txt",)
    assert result.active_entries == 1


def test_dangling_inventory_symlink_escape_is_schema_error(tmp_path: Path) -> None:
    tree = tmp_path / "chezmoi"
    (tree / "packages").mkdir(parents=True)
    (tree / "packages" / "00-base.txt").symlink_to(tmp_path / "missing.txt")
    config = _load(tmp_path, (_Tool("boot", "bootstrap"),))

    with pytest.raises(ReconcileError) as exc_info:
        reconcile(config, tree)

    assert exc_info.value.exit_code == EXIT_SCHEMA_ERROR


def test_dangling_inventory_symlink_inside_is_ignored(tmp_path: Path) -> None:
    tree = tmp_path / "chezmoi"
    (tree / "packages").mkdir(parents=True)
    (tree / "packages" / "00-base.txt").symlink_to(tree / "missing.txt")
    config = _load(tmp_path, (_Tool("boot", "bootstrap"),))

    with pytest.raises(ReconcileError) as exc_info:
        reconcile(config, tree)

    assert exc_info.value.exit_code == EXIT_EX_USAGE


def test_reconcile_never_touches_git_or_private_dot_ssh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = _copy_fixture(tmp_path)
    sentinel = b"\xff\xfe\x00not-utf8"
    (tree / ".git").mkdir()
    (tree / ".git" / "config").write_bytes(sentinel)
    (tree / "private_dot_ssh").mkdir()
    (tree / "private_dot_ssh" / "id_ed25519").write_bytes(sentinel)
    manifest = _write_manifest(tmp_path, _CANONICAL_TOOLS, _CANONICAL_IGNORE)
    before = _snapshot(tree)

    listed: list[Path] = []
    original_iterdir = Path.iterdir

    def recording(self: Path) -> Iterator[Path]:
        listed.append(self)
        return original_iterdir(self)

    def forbidden_connect(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("reconcile must not open SQLite")

    monkeypatch.setattr(Path, "iterdir", recording)
    monkeypatch.setattr(sqlite3, "connect", forbidden_connect)

    result = reconcile(load_manifest(manifest), tree)

    assert result.exit_code == EXIT_SUCCESS
    assert [path.resolve() for path in listed] == [(tree / "packages").resolve()]
    assert _snapshot(tree) == before
    assert not (tmp_path / "out").exists()


def test_cli_text_drift_sections(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    tree = tmp_path / "chezmoi"
    _write_tree(tree, {"packages/00-base.txt": "rogue-pkg\n"})
    manifest = _write_manifest(tmp_path, (_Tool("helix", "declared", ("helix",)),))

    exit_code = main(["--manifest", str(manifest), "reconcile", "--chezmoi-dir", str(tree)])

    assert exit_code == EXIT_SCHEMA_ERROR
    captured = capsys.readouterr()
    assert captured.out == (
        "Unclassified:\n  packages/00-base.txt: rogue-pkg\n\nOrphaned:\n  helix: helix\n"
    )
    assert captured.err == ""


def test_cli_text_only_unclassified_section(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = tmp_path / "chezmoi"
    _write_tree(tree, {"packages/00-base.txt": "rogue-pkg\n"})
    manifest = _write_manifest(tmp_path, (_Tool("boot", "bootstrap"),))

    assert (
        main(["--manifest", str(manifest), "reconcile", "--chezmoi-dir", str(tree)])
        == EXIT_SCHEMA_ERROR
    )
    assert capsys.readouterr().out == ("Unclassified:\n  packages/00-base.txt: rogue-pkg\n")


def test_cli_text_only_orphaned_section(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    tree = tmp_path / "chezmoi"
    _write_tree(tree, {"packages/00-base.txt": "present-pkg\n"})
    manifest = _write_manifest(
        tmp_path,
        (
            _Tool("boot", "bootstrap", ("present-pkg",)),
            _Tool("helix", "declared", ("helix",)),
        ),
    )

    assert (
        main(["--manifest", str(manifest), "reconcile", "--chezmoi-dir", str(tree)])
        == EXIT_SCHEMA_ERROR
    )
    assert capsys.readouterr().out == "Orphaned:\n  helix: helix\n"


def test_cli_json_drift_is_reconcile_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = tmp_path / "chezmoi"
    _write_tree(tree, {"packages/00-base.txt": "rogue-pkg\n"})
    manifest = _write_manifest(tmp_path, (_Tool("helix", "declared", ("helix",)),))

    exit_code = main(
        ["--manifest", str(manifest), "reconcile", "--chezmoi-dir", str(tree), "--json"]
    )

    assert exit_code == EXIT_SCHEMA_ERROR
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["exit_code"] == EXIT_SCHEMA_ERROR
    assert payload["unclassified"] == [
        {"source_file": "packages/00-base.txt", "package": "rogue-pkg"}
    ]
    assert payload["orphaned"] == [{"tool": "helix", "pattern": "helix"}]
    assert "error" not in payload


def test_manifest_errors_precede_chezmoi_preflight(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest = tmp_path / "tools.toml"
    manifest.write_text("not = [", encoding="utf-8")
    missing = tmp_path / "missing"

    exit_code = main(
        [
            "--manifest",
            str(manifest),
            "reconcile",
            "--chezmoi-dir",
            str(missing),
            "--json",
        ]
    )

    assert exit_code == EXIT_SCHEMA_ERROR
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["exit_code"] == EXIT_SCHEMA_ERROR


def test_unreadable_manifest_is_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest = _write_manifest(tmp_path, (_Tool("boot", "bootstrap"),))
    tree = tmp_path / "chezmoi"
    _write_tree(tree, {"packages/00-base.txt": "pkg\n"})

    original_read_text = Path.read_text

    def denied(self: Path, encoding: str | None = None, errors: str | None = None) -> str:
        if self == manifest:
            raise PermissionError("denied")
        return original_read_text(self, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", denied)

    exit_code = main(
        ["--manifest", str(manifest), "reconcile", "--chezmoi-dir", str(tree), "--json"]
    )

    assert exit_code == EXIT_UNAVAILABLE
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["exit_code"] == EXIT_UNAVAILABLE


@pytest.mark.parametrize(
    "argv",
    [
        ["reconcile"],
        ["--json", "reconcile"],
        ["reconcile", "--json"],
    ],
)
def test_missing_chezmoi_dir_is_preparse_usage_error(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(argv) == EXIT_EX_USAGE
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "usage:" in captured.err.lower()


def test_chezmoi_dir_abbreviation_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["reconcile", "--chezmoi-d", str(tmp_path)]) == EXIT_EX_USAGE
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "usage:" in captured.err.lower()


def test_reconcile_help_is_plain_text(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["reconcile", "--help"]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert "usage:" in captured.out.lower()
    assert "chezmoi-dir" in captured.out
    assert not captured.out.lstrip().startswith("{")
    assert captured.err == ""


@pytest.mark.parametrize(
    "argv",
    [
        ["reconcile", "--json", "--help"],
        ["--json", "reconcile", "--help"],
    ],
)
def test_reconcile_help_ignores_json(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert main(argv) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert "usage:" in captured.out.lower()
    assert not captured.out.lstrip().startswith("{")
    assert captured.err == ""


def test_manifest_flag_after_reconcile_subcommand(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest = _write_manifest(tmp_path, _CANONICAL_TOOLS, _CANONICAL_IGNORE)

    exit_code = main(
        [
            "reconcile",
            "--chezmoi-dir",
            str(FIXTURE_TREE),
            "--manifest",
            str(manifest),
            "--json",
        ]
    )

    assert exit_code == EXIT_SUCCESS
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["active_entries"] == 18
