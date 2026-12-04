"""CLI contract tests for help, validate, and report behavior."""

from __future__ import annotations

import json
import socket
import sqlite3
import subprocess
import sys
from importlib.metadata import PackageNotFoundError
from pathlib import Path

import pytest

from release_ledger import package_version
from release_ledger.cli import main
from release_ledger.exit_codes import (
    EXIT_EMPTY_BATCH,
    EXIT_EX_USAGE,
    EXIT_SCHEMA_ERROR,
    EXIT_SUCCESS,
    EXIT_UNAVAILABLE,
)
from release_ledger.storage import sync as write_sync_state

FIXED_TS = "2026-12-04T12:00:00Z"
SECOND_TS = "2026-12-04T12:00:05Z"
THIRD_TS = "2026-12-04T12:00:10Z"
FOURTH_TS = "2026-12-04T12:00:15Z"


@pytest.fixture(autouse=True)
def _block_live_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    def blocked(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("live network access is forbidden in tests")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)


REPO_ROOT = Path(__file__).resolve().parents[1]
MINIMAL_MANIFEST = """
[settings]
output_dir = "out"
state_db = "out/state.db"
allowed_hosts = ["github.com"]
user_agent = "release-ledger-test/1.0"

[[tools]]
name = "uv"
tier = "core"
feed_url = "https://github.com/astral-sh/uv/releases.atom"
format = "atom"
origin = "bootstrap"
"""


def _write_manifest(
    path: Path,
    *,
    tool_name: str = "uv",
    output_dir: str = "out",
    state_db: str = "out/state.db",
) -> Path:
    content = MINIMAL_MANIFEST.replace('output_dir = "out"', f'output_dir = "{output_dir}"')
    content = content.replace('state_db = "out/state.db"', f'state_db = "{state_db}"')
    content = content.replace('name = "uv"', f'name = "{tool_name}"')
    path.write_text(content, encoding="utf-8")
    return path


S5_MANIFEST = """
[settings]
output_dir = {output_dir}
state_db = {state_db}
allowed_hosts = ["github.com"]
user_agent = "release-ledger-test/1.0"
min_interval_seconds = 0.0

[[tools]]
name = "alpha"
tier = "core"
feed_url = "https://github.com/example/alpha/releases.atom"
format = "atom"
origin = "bootstrap"
config_paths = ["dot_config/alpha.toml"]

[[tools]]
name = "beta"
tier = "core"
feed_url = "https://github.com/example/beta/releases.atom"
format = "atom"
origin = "bootstrap"

[[tools]]
name = "gamma"
tier = "secondary"
enabled = false
feed_url = "https://github.com/example/gamma/releases.atom"
format = "atom"
origin = "bootstrap"
"""


def _write_s5_manifest(
    tmp_path: Path,
    *,
    state_name: str = "state.db",
) -> tuple[Path, Path]:
    output_dir = tmp_path / "out"
    state_db = output_dir / state_name
    manifest = tmp_path / "tools.toml"
    manifest.write_text(
        S5_MANIFEST.format(
            output_dir=json.dumps(output_dir.as_posix()),
            state_db=json.dumps(state_db.as_posix()),
        ),
        encoding="utf-8",
    )
    return manifest, state_db


def _create_schema(state_db: Path) -> None:
    write_sync_state(
        output_dir=state_db.parent,
        state_db=state_db,
        records=(),
        started_at=FIXED_TS,
        finished_at=FIXED_TS,
        tools_requested=(),
        init_ack=False,
        exit_code=EXIT_SUCCESS,
    )


def _insert_tool(connection: sqlite3.Connection, **overrides: object) -> None:
    values: dict[str, object] = {
        "name": "alpha",
        "tier": "core",
        "format": "atom",
        "origin": "bootstrap",
        "feed_url": "https://github.com/example/alpha/releases.atom",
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


def _release_url(tool: str, tag: str) -> str:
    return f"https://github.com/example/{tool}/releases/tag/{tag}"


def _insert_release(connection: sqlite3.Connection, **overrides: object) -> None:
    values: dict[str, object] = {
        "tool": "alpha",
        "release_id": "a1",
        "tag": "a1",
        "title": "a1",
        "url": "https://github.com/example/alpha/releases/tag/a1",
        "published_at": "2026-12-01T00:00:00Z",
        "body_md": "Notes",
        "content_hash": "a" * 64,
        "first_seen_at": FIXED_TS,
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


def _seed_reports_db(
    tmp_path: Path,
    *,
    include_gamma: bool = True,
) -> tuple[Path, Path]:
    manifest, state_db = _write_s5_manifest(tmp_path)
    _create_schema(state_db)
    connection = sqlite3.connect(state_db)
    try:
        _insert_tool(
            connection,
            name="alpha",
            tier="core",
            last_status="ok",
            last_checked_at=FIXED_TS,
            last_synced_at=FIXED_TS,
        )
        _insert_tool(
            connection,
            name="beta",
            tier="core",
            last_status="schema_error",
            last_checked_at=SECOND_TS,
            last_error="bad feed",
        )
        if include_gamma:
            _insert_tool(
                connection,
                name="gamma",
                tier="secondary",
                last_status="ok",
                last_checked_at=THIRD_TS,
                last_synced_at=THIRD_TS,
            )
        _insert_release(
            connection,
            tool="alpha",
            release_id="a-older",
            tag="a-older",
            title="A older",
            url=_release_url("alpha", "a-older"),
            published_at="2026-12-01T00:00:00Z",
            body_md="Notes older",
        )
        _insert_release(
            connection,
            tool="alpha",
            release_id="a-newer",
            tag="a-newer",
            title="A newer",
            url=_release_url("alpha", "a-newer"),
            published_at="2026-12-02T00:00:00Z",
            body_md="Notes newer",
        )
        _insert_release(
            connection,
            tool="beta",
            release_id="b-newest",
            tag="b-newest",
            title="B newest",
            url=_release_url("beta", "b-newest"),
            published_at="2026-12-02T00:00:00Z",
            body_md="Notes beta",
        )
        _insert_release(
            connection,
            tool="beta",
            release_id="b-acked",
            tag="b-acked",
            title="B acked",
            url=_release_url("beta", "b-acked"),
            published_at="2026-12-03T00:00:00Z",
            body_md="Notes acked",
            acked_at=FIXED_TS,
        )
        if include_gamma:
            _insert_release(
                connection,
                tool="gamma",
                release_id="g-one",
                tag="1.0",
                title="1.0",
                url=_release_url("gamma", "1.0"),
                published_at="2026-12-04T00:00:00Z",
                body_md="",
            )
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
            tools_checked=3,
            releases_inserted=5,
            releases_updated=1,
        )
        connection.commit()
    finally:
        connection.close()
    return manifest, state_db


def test_help_exits_success(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--help"]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert "usage:" in captured.out.lower()
    assert captured.err == ""


def test_no_args_exits_success(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert "usage:" in captured.out.lower()
    assert captured.err == ""


def test_no_args_with_json_prints_plain_help(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["--json"]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert "usage:" in captured.out.lower()
    assert captured.err == ""


def test_version_exits_success(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--version"]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.out.startswith("release-ledger ")
    assert captured.err == ""


@pytest.mark.parametrize(
    "argv",
    [
        ["--json", "--help"],
        ["--help", "--json"],
    ],
)
def test_help_ignores_json(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert main(argv) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert "usage:" in captured.out.lower()
    assert not captured.out.lstrip().startswith("{")
    assert captured.err == ""


@pytest.mark.parametrize(
    "argv",
    [
        ["--json", "--version"],
        ["--version", "--json"],
    ],
)
def test_version_ignores_json(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert main(argv) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.out.startswith("release-ledger ")
    assert not captured.out.lstrip().startswith("{")
    assert captured.err == ""


def test_package_version_falls_back_without_distribution_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(name: str) -> str:
        raise PackageNotFoundError(name)

    monkeypatch.setattr("release_ledger.version", missing)
    assert package_version() == "0.0.0+unknown"


def test_invalid_option_exits_usage() -> None:
    assert main(["--definitely-not-a-flag"]) == EXIT_EX_USAGE


def test_validate_text_ok(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(REPO_ROOT)

    assert main(["validate"]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.out == "OK: validated 36 tools (36 enabled) from tools.toml\n"
    assert captured.err == ""


@pytest.mark.parametrize(
    "argv",
    [
        ["validate", "--json"],
        ["--json", "validate"],
    ],
)
def test_validate_json_ok(
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(REPO_ROOT)

    assert main(argv) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload == {
        "ok": True,
        "exit_code": 0,
        "manifest": "tools.toml",
        "tools_total": 36,
        "tools_enabled": 36,
        "allowed_hosts": ["cachyos.org", "github.com"],
        "errors": [],
    }


@pytest.mark.parametrize("position", ["before", "after"])
def test_validate_manifest_can_precede_or_follow_subcommand(
    position: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest = _write_manifest(
        tmp_path / "tools.toml",
        output_dir=str(tmp_path / "out"),
        state_db=str(tmp_path / "out" / "state.db"),
    )
    argv = (
        ["--manifest", str(manifest), "validate", "--json"]
        if position == "before"
        else ["validate", "--manifest", str(manifest), "--json"]
    )

    assert main(argv) == EXIT_SUCCESS
    payload = json.loads(capsys.readouterr().out)
    assert payload["manifest"] == str(manifest)
    assert payload["tools_total"] == 1
    assert payload["allowed_hosts"] == ["github.com"]


def test_subcommand_manifest_overrides_root_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root_manifest = _write_manifest(tmp_path / "root.toml", tool_name="uv")
    sub_manifest = _write_manifest(tmp_path / "sub.toml", tool_name="ruff")
    monkeypatch.chdir(tmp_path)

    assert (
        main(
            [
                "--manifest",
                str(root_manifest),
                "validate",
                "--manifest",
                str(sub_manifest),
                "--json",
            ]
        )
        == EXIT_SUCCESS
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["manifest"] == str(sub_manifest)


def test_validate_invalid_manifest_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest = tmp_path / "tools.toml"
    manifest.write_text("not = [", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert main(["--manifest", str(manifest), "validate", "--json"]) == EXIT_SCHEMA_ERROR
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["exit_code"] == EXIT_SCHEMA_ERROR
    assert payload["manifest"] == str(manifest)
    assert payload["tools_total"] == 0
    assert payload["tools_enabled"] == 0
    assert payload["allowed_hosts"] == []
    assert payload["errors"]


def test_validate_invalid_utf8_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    manifest = tmp_path / "tools.toml"
    manifest.write_bytes(b"\xff\xfeinvalid")

    assert main(["--manifest", str(manifest), "validate", "--json"]) == EXIT_SCHEMA_ERROR
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["exit_code"] == EXIT_SCHEMA_ERROR
    assert payload["tools_total"] == 0
    assert payload["tools_enabled"] == 0
    assert payload["allowed_hosts"] == []
    assert payload["errors"]


def test_validate_state_db_escape_is_schema_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest = _write_manifest(tmp_path / "tools.toml", state_db="other/state.db")
    monkeypatch.chdir(tmp_path)

    assert main(["--manifest", str(manifest), "validate", "--json"]) == EXIT_SCHEMA_ERROR
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["exit_code"] == EXIT_SCHEMA_ERROR
    assert payload["tools_total"] == 0
    assert payload["errors"]


def test_validate_invalid_manifest_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest = tmp_path / "tools.toml"
    manifest.write_text("not = [", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert main(["--manifest", str(manifest), "validate"]) == EXIT_SCHEMA_ERROR
    captured = capsys.readouterr()
    assert captured.err == ""
    bullet_lines = captured.out.strip().splitlines()
    assert bullet_lines
    assert all(line.startswith("- ") for line in bullet_lines)
    assert "invalid TOML" in captured.out


def test_validate_missing_manifest_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = tmp_path / "missing.toml"

    assert main(["--manifest", str(missing), "validate", "--json"]) == EXIT_EX_USAGE
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["exit_code"] == EXIT_EX_USAGE
    assert str(missing) in payload["error"]


def test_validate_directory_manifest_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--manifest", str(tmp_path), "validate", "--json"]) == EXIT_EX_USAGE
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["exit_code"] == EXIT_EX_USAGE


def test_validate_missing_manifest_text(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = tmp_path / "missing.toml"

    assert main(["--manifest", str(missing), "validate"]) == EXIT_EX_USAGE
    captured = capsys.readouterr()
    assert captured.out == ""
    assert str(missing) in captured.err


def test_validate_unreadable_manifest_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest = _write_manifest(tmp_path / "tools.toml")

    original_read_text = Path.read_text

    def denied(self: Path, encoding: str | None = None, errors: str | None = None) -> str:
        if self == manifest:
            raise PermissionError("denied")
        return original_read_text(self, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", denied)

    assert main(["--manifest", str(manifest), "validate", "--json"]) == EXIT_UNAVAILABLE
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["exit_code"] == EXIT_UNAVAILABLE
    assert "denied" in payload["error"]


def test_validate_invalid_output_path_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest = _write_manifest(tmp_path / "tools.toml")
    (tmp_path / "out").write_text("blocker", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert main(["--manifest", str(manifest), "validate", "--json"]) == EXIT_EX_USAGE
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["exit_code"] == EXIT_EX_USAGE
    assert "output_dir" in payload["error"]


def test_validate_does_not_create_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest = _write_manifest(tmp_path / "tools.toml")
    monkeypatch.chdir(tmp_path)

    assert main(["validate", "--manifest", str(manifest)]) == EXIT_SUCCESS
    assert "OK: validated 1 tools (1 enabled)" in capsys.readouterr().out
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize(
    "argv",
    [
        ["--mani", "tools.toml"],
        ["validate", "--mani", "tools.toml"],
        ["--js", "validate"],
        ["validate", "--js"],
        ["digest", "--tie", "core"],
        ["digest", "--lim", "1"],
        ["ack", "--al"],
        ["status", "--mani", "tools.toml"],
    ],
)
def test_allow_abbrev_is_disabled(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert main(argv) == EXIT_EX_USAGE
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "usage:" in captured.err.lower()


@pytest.mark.parametrize(
    "argv",
    [
        ["--nope"],
        ["validate", "--nope"],
        ["nope"],
        ["validate", "extra"],
        ["--manifest"],
        ["digest", "--limit"],
        ["digest", "--limit", "abc"],
        ["digest", "--tier", "beta"],
        ["ack", "--release"],
        ["status", "extra"],
    ],
)
def test_parse_errors_are_usage_errors(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert main(argv) == EXIT_EX_USAGE
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "usage:" in captured.err.lower()


@pytest.mark.parametrize(
    "argv",
    [
        ["validate", "--help"],
        ["validate", "--json", "--help"],
    ],
)
def test_validate_help_is_plain_text(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert main(argv) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert "usage:" in captured.out.lower()
    assert not captured.out.lstrip().startswith("{")
    assert captured.err == ""


def test_module_entrypoint_exits_success() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "release_ledger", "--help"],
        capture_output=True,
        text=True,
        check=False,
        cwd=REPO_ROOT,
    )
    assert result.returncode == EXIT_SUCCESS
    assert "usage:" in result.stdout.lower()


def test_module_entrypoint_validate_json() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "release_ledger", "validate", "--json"],
        capture_output=True,
        text=True,
        check=False,
        cwd=REPO_ROOT,
    )
    assert result.returncode == EXIT_SUCCESS
    assert result.stderr == ""
    payload = json.loads(result.stdout)
    assert payload["tools_total"] == 36
    assert payload["tools_enabled"] == 36


def test_digest_json_contract(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _state_db = _seed_reports_db(tmp_path)

    assert main(["--manifest", str(manifest), "digest", "--json"]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert set(payload) == {
        "ok",
        "exit_code",
        "tier",
        "limit",
        "include_acked",
        "total_matching",
        "returned_count",
        "releases",
    }
    assert payload["ok"] is True
    assert payload["exit_code"] == EXIT_SUCCESS
    assert payload["tier"] is None
    assert payload["limit"] is None
    assert payload["include_acked"] is False
    assert payload["total_matching"] == 4
    assert payload["returned_count"] == 4
    assert [release["release_id"] for release in payload["releases"]] == [
        "a-newer",
        "b-newest",
        "a-older",
        "g-one",
    ]
    assert payload["releases"][0] == {
        "tool": "alpha",
        "tier": "core",
        "release_id": "a-newer",
        "tag": "a-newer",
        "title": "A newer",
        "url": "https://github.com/example/alpha/releases/tag/a-newer",
        "published_at": "2026-12-02T00:00:00Z",
        "first_seen_at": FIXED_TS,
        "acked_at": None,
        "content_hash": "a" * 64,
        "body_md": "Notes newer",
        "config_paths": ["dot_config/alpha.toml"],
    }
    assert payload["releases"][2]["config_paths"] == ["dot_config/alpha.toml"]
    assert payload["releases"][1]["config_paths"] == []


def test_digest_text_groups_by_tier_then_tool(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _state_db = _seed_reports_db(tmp_path)

    assert main(["--manifest", str(manifest), "digest"]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out == (
        "Core\n"
        "\n"
        "alpha\n"
        "Config: dot_config/alpha.toml\n"
        "A newer (a-newer)\n"
        "Published: 2026-12-02T00:00:00Z\n"
        "URL: https://github.com/example/alpha/releases/tag/a-newer\n"
        "Notes newer\n"
        "\n"
        "A older (a-older)\n"
        "Published: 2026-12-01T00:00:00Z\n"
        "URL: https://github.com/example/alpha/releases/tag/a-older\n"
        "Notes older\n"
        "\n"
        "beta\n"
        "B newest (b-newest)\n"
        "Published: 2026-12-02T00:00:00Z\n"
        "URL: https://github.com/example/beta/releases/tag/b-newest\n"
        "Notes beta\n"
        "\n"
        "Secondary\n"
        "\n"
        "gamma\n"
        "1.0\n"
        "Published: 2026-12-04T00:00:00Z\n"
        "URL: https://github.com/example/gamma/releases/tag/1.0\n"
        "(no release notes)\n"
    )


@pytest.mark.parametrize(
    ("extra", "tier", "limit", "include_acked", "total_matching", "returned_count"),
    [
        ([], None, None, False, 4, 4),
        (["--all"], None, None, True, 5, 5),
        (["--tier", "core"], "core", None, False, 3, 3),
        (["--limit", "2"], None, 2, False, 4, 2),
        (["--tool", "alpha"], None, None, False, 2, 2),
        (["--tool", "alpha", "--tool", "alpha", "--limit", "1"], None, 1, False, 2, 1),
        (["--tool", "alpha", "--tier", "core"], "core", None, False, 2, 2),
        (["--tool", "alpha", "--tier", "secondary"], "secondary", None, False, 0, 0),
    ],
)
def test_digest_filter_echoes(  # noqa: PLR0917
    extra: list[str],
    tier: str | None,
    limit: int | None,
    include_acked: bool,
    total_matching: int,
    returned_count: int,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _state_db = _seed_reports_db(tmp_path)

    assert main(["--manifest", str(manifest), "digest", *extra, "--json"]) == EXIT_SUCCESS
    payload = json.loads(capsys.readouterr().out)
    assert payload["tier"] == tier
    assert payload["limit"] == limit
    assert payload["include_acked"] is include_acked
    assert payload["total_matching"] == total_matching
    assert payload["returned_count"] == returned_count
    assert len(payload["releases"]) == returned_count


def test_digest_empty_text_and_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, state_db = _write_s5_manifest(tmp_path)
    _create_schema(state_db)

    assert main(["--manifest", str(manifest), "digest"]) == EXIT_SUCCESS
    assert capsys.readouterr().out == "No unacknowledged releases.\n"

    assert main(["--manifest", str(manifest), "digest", "--all", "--json"]) == EXIT_SUCCESS
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["total_matching"] == 0
    assert payload["returned_count"] == 0
    assert payload["releases"] == []


def test_digest_includes_persisted_tool_missing_from_manifest(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, state_db = _seed_reports_db(tmp_path)
    connection = sqlite3.connect(state_db)
    try:
        _insert_tool(connection, name="delta", tier="secondary")
        _insert_release(
            connection,
            tool="delta",
            release_id="d1",
            tag="d1",
            title="D one",
            url=_release_url("delta", "d1"),
            published_at="2026-12-05T00:00:00Z",
            body_md="",
        )
        connection.commit()
    finally:
        connection.close()

    assert main(["--manifest", str(manifest), "digest", "--json"]) == EXIT_SUCCESS
    payload = json.loads(capsys.readouterr().out)
    delta = next(release for release in payload["releases"] if release["tool"] == "delta")
    assert delta["tier"] == "secondary"
    assert delta["config_paths"] == []
    assert payload["total_matching"] == 5


@pytest.mark.parametrize(
    "extra",
    [
        ["--tool", "nope"],
        ["--limit", "0"],
        ["--limit", "-1"],
    ],
)
def test_digest_post_parse_errors_are_generic_json(
    extra: list[str],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _state_db = _write_s5_manifest(tmp_path)

    assert main(["--manifest", str(manifest), "digest", *extra, "--json"]) == EXIT_EX_USAGE
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["exit_code"] == EXIT_EX_USAGE
    assert payload["error"]


def test_status_json_contract(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, state_db = _seed_reports_db(tmp_path, include_gamma=False)

    assert main(["--manifest", str(manifest), "status", "--json"]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload == {
        "ok": True,
        "exit_code": EXIT_SUCCESS,
        "state_db": str(state_db),
        "configured_tools": 3,
        "enabled_tools": 2,
        "tracked_tools_in_db": 2,
        "total_releases": 4,
        "unacked_releases": 3,
        "last_sync": {
            "run_id": 2,
            "started_at": SECOND_TS,
            "finished_at": THIRD_TS,
            "exit_code": EXIT_SUCCESS,
            "releases_inserted": 5,
            "releases_updated": 1,
        },
        "tools": [
            {
                "name": "alpha",
                "tier": "core",
                "enabled": True,
                "last_status": "ok",
                "last_checked_at": FIXED_TS,
                "last_synced_at": FIXED_TS,
                "total_releases": 2,
                "unacked_releases": 2,
                "last_error": None,
            },
            {
                "name": "beta",
                "tier": "core",
                "enabled": True,
                "last_status": "schema_error",
                "last_checked_at": SECOND_TS,
                "last_synced_at": None,
                "total_releases": 2,
                "unacked_releases": 1,
                "last_error": "bad feed",
            },
            {
                "name": "gamma",
                "tier": "secondary",
                "enabled": False,
                "last_status": "never_synced",
                "last_checked_at": None,
                "last_synced_at": None,
                "total_releases": 0,
                "unacked_releases": 0,
                "last_error": None,
            },
        ],
    }


def test_status_text_contract(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _state_db = _seed_reports_db(tmp_path, include_gamma=False)

    assert main(["--manifest", str(manifest), "status"]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out == (
        f"Last sync: #2 finished {THIRD_TS} exit 0 (+5 new, ~1 updated)\n"
        "\n"
        "TOOL | TIER | ENABLED | STATUS | CHECKED | SYNCED | RELEASES | UNACKED\n"
        f"alpha | core | yes | ok | {FIXED_TS} | {FIXED_TS} | 2 | 2\n"
        f"beta | core | yes | schema_error | {SECOND_TS} | - | 2 | 1\n"
        "gamma | secondary | no | never_synced | - | - | 0 | 0\n"
    )


def test_status_without_sync_runs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, state_db = _write_s5_manifest(tmp_path)
    _create_schema(state_db)
    connection = sqlite3.connect(state_db)
    try:
        connection.execute("DELETE FROM sync_runs")
        connection.commit()
    finally:
        connection.close()

    assert main(["--manifest", str(manifest), "status", "--json"]) == EXIT_SUCCESS
    payload = json.loads(capsys.readouterr().out)
    assert payload["last_sync"] is None
    assert payload["tracked_tools_in_db"] == 0
    assert [tool["last_status"] for tool in payload["tools"]] == [
        "never_synced",
        "never_synced",
        "never_synced",
    ]

    assert main(["--manifest", str(manifest), "status"]) == EXIT_SUCCESS
    output = capsys.readouterr().out
    assert output.startswith("Last sync: never\n\nTOOL | TIER | ENABLED | STATUS")


def test_ack_all_json_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _state_db = _seed_reports_db(tmp_path)
    monkeypatch.setattr("release_ledger.cli._utcnow", lambda: FOURTH_TS)

    assert main(["--manifest", str(manifest), "ack", "--all", "--json"]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(captured.out) == {
        "ok": True,
        "exit_code": EXIT_SUCCESS,
        "scope": "all",
        "tools": ["alpha", "beta", "gamma"],
        "release_id": None,
        "acked_count": 4,
        "acked_at": FOURTH_TS,
    }


def test_ack_all_text_and_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _state_db = _seed_reports_db(tmp_path)
    monkeypatch.setattr("release_ledger.cli._utcnow", lambda: FOURTH_TS)

    assert main(["--manifest", str(manifest), "ack", "--all"]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out == f"Acknowledged 4 release(s) at {FOURTH_TS}.\n"

    assert main(["--manifest", str(manifest), "ack", "--all"]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out == "Acknowledged 0 release(s).\n"


def test_ack_tool_scope_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _state_db = _seed_reports_db(tmp_path)
    monkeypatch.setattr("release_ledger.cli._utcnow", lambda: FOURTH_TS)

    assert (
        main(
            [
                "--manifest",
                str(manifest),
                "ack",
                "--tool",
                "beta",
                "--tool",
                "alpha",
                "--json",
            ]
        )
        == EXIT_SUCCESS
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "ok": True,
        "exit_code": EXIT_SUCCESS,
        "scope": "tool",
        "tools": ["alpha", "beta"],
        "release_id": None,
        "acked_count": 3,
        "acked_at": FOURTH_TS,
    }


def test_ack_release_scope_json_and_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _state_db = _seed_reports_db(tmp_path)
    monkeypatch.setattr("release_ledger.cli._utcnow", lambda: FOURTH_TS)

    assert (
        main(
            [
                "--manifest",
                str(manifest),
                "ack",
                "--tool",
                "alpha",
                "--release",
                "a-newer",
                "--json",
            ]
        )
        == EXIT_SUCCESS
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "ok": True,
        "exit_code": EXIT_SUCCESS,
        "scope": "release",
        "tools": ["alpha"],
        "release_id": "a-newer",
        "acked_count": 1,
        "acked_at": FOURTH_TS,
    }

    assert (
        main(
            [
                "--manifest",
                str(manifest),
                "ack",
                "--tool",
                "alpha",
                "--release",
                "a-newer",
                "--json",
            ]
        )
        == EXIT_SUCCESS
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["acked_count"] == 0
    assert payload["acked_at"] is None

    assert (
        main(
            [
                "--manifest",
                str(manifest),
                "ack",
                "--tool",
                "alpha",
                "--release",
                "nope",
                "--json",
            ]
        )
        == EXIT_EMPTY_BATCH
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "ok": False,
        "exit_code": EXIT_EMPTY_BATCH,
        "scope": "release",
        "tools": ["alpha"],
        "release_id": "nope",
        "acked_count": 0,
        "acked_at": None,
    }


def test_ack_release_missing_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _state_db = _seed_reports_db(tmp_path)
    monkeypatch.setattr("release_ledger.cli._utcnow", lambda: FOURTH_TS)

    assert (
        main(
            [
                "--manifest",
                str(manifest),
                "ack",
                "--tool",
                "alpha",
                "--release",
                "nope",
            ]
        )
        == EXIT_EMPTY_BATCH
    )
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out == "Release not found: alpha nope.\n"


@pytest.mark.parametrize(
    "extra",
    [
        [],
        ["--all", "--tool", "alpha"],
        ["--release", "a-newer"],
        ["--all", "--release", "a-newer"],
        ["--tool", "alpha", "--tool", "beta", "--release", "a-newer"],
        ["--tool", "alpha", "--tool", "alpha", "--release", "a-newer"],
        ["--tool", "nope"],
    ],
)
def test_ack_flag_errors_are_generic_json(
    extra: list[str],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _state_db = _write_s5_manifest(tmp_path)

    assert main(["--manifest", str(manifest), "ack", *extra, "--json"]) == EXIT_EX_USAGE
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["exit_code"] == EXIT_EX_USAGE
    assert payload["error"]


@pytest.mark.parametrize(
    "argv",
    [
        ["digest", "--json"],
        ["ack", "--all", "--json"],
        ["status", "--json"],
    ],
)
def test_s5_missing_database_is_generic_error(
    argv: list[str],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, state_db = _write_s5_manifest(tmp_path)

    assert main(["--manifest", str(manifest), *argv]) == EXIT_UNAVAILABLE
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["exit_code"] == EXIT_UNAVAILABLE
    assert "state database not found" in payload["error"]
    assert not state_db.exists()


def test_s5_missing_database_text_uses_stderr(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _state_db = _write_s5_manifest(tmp_path)

    assert main(["--manifest", str(manifest), "status"]) == EXIT_UNAVAILABLE
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "state database not found" in captured.err


@pytest.mark.parametrize(
    "argv",
    [
        ["digest", "--json"],
        ["ack", "--all", "--json"],
        ["status", "--json"],
    ],
)
def test_s5_schema_version_mismatch_is_generic_error(
    argv: list[str],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, state_db = _seed_reports_db(tmp_path)
    connection = sqlite3.connect(state_db)
    try:
        connection.execute("PRAGMA user_version = 2")
        connection.commit()
    finally:
        connection.close()

    assert main(["--manifest", str(manifest), *argv]) == EXIT_SCHEMA_ERROR
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["exit_code"] == EXIT_SCHEMA_ERROR
    assert "user_version" in payload["error"]


@pytest.mark.parametrize(
    "argv",
    [
        ["digest", "--json"],
        ["ack", "--all", "--json"],
        ["status", "--json"],
    ],
)
def test_s5_path_preflight_is_usage_error(
    argv: list[str],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, state_db = _write_s5_manifest(tmp_path)
    state_db.parent.mkdir(parents=True)
    state_db.mkdir()

    assert main(["--manifest", str(manifest), *argv]) == EXIT_EX_USAGE
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["exit_code"] == EXIT_EX_USAGE


@pytest.mark.parametrize("subcommand", ["digest", "ack", "status"])
def test_s5_help_is_plain_text_under_json(
    subcommand: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main([subcommand, "--json", "--help"]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert "usage:" in captured.out.lower()
    assert not captured.out.lstrip().startswith("{")
    assert captured.err == ""


@pytest.mark.parametrize(
    ("subcommand", "extra"),
    [
        ("digest", []),
        ("ack", ["--all"]),
        ("status", []),
    ],
)
@pytest.mark.parametrize("position", ["before", "after"])
def test_s5_manifest_and_json_precede_or_follow_subcommand(  # noqa: PLR0917
    subcommand: str,
    extra: list[str],
    position: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest, _state_db = _seed_reports_db(tmp_path)
    argv = (
        ["--manifest", str(manifest), "--json", subcommand, *extra]
        if position == "before"
        else [subcommand, *extra, "--manifest", str(manifest), "--json"]
    )

    assert main(argv) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["exit_code"] == EXIT_SUCCESS
