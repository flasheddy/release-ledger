"""Manifest schema, boundary validation, and output-path tests."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest
from pydantic import ValidationError

from release_ledger.config import ConfigError, load_manifest, resolve_output_paths
from release_ledger.models import (
    ChezmoiConfig,
    ManifestConfig,
    SettingsConfig,
    ToolConfig,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOLS_TOML = REPO_ROOT / "tools.toml"
REGEX_FIELDS = (
    "include_tag_regex",
    "exclude_tag_regex",
    "include_title_regex",
    "exclude_title_regex",
)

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


def _settings_data(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "output_dir": "out",
        "state_db": "out/state.db",
        "allowed_hosts": ["github.com"],
        "user_agent": "release-ledger-test/1.0",
    }
    data.update(overrides)
    return data


def _tool_data(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "name": "uv",
        "tier": "core",
        "feed_url": "https://github.com/astral-sh/uv/releases.atom",
        "format": "atom",
        "origin": "bootstrap",
    }
    data.update(overrides)
    return data


def _manifest_data(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "settings": _settings_data(),
        "chezmoi": {"ignore": []},
        "tools": [_tool_data()],
    }
    data.update(overrides)
    return data


def _regex_patterns(config: ManifestConfig) -> list[str]:
    patterns: list[str] = []
    for tool in config.tools:
        patterns.extend(
            value
            for value in (
                tool.include_tag_regex,
                tool.exclude_tag_regex,
                tool.include_title_regex,
                tool.exclude_title_regex,
            )
            if value is not None
        )
    return patterns


def test_canonical_manifest_parses_and_matches_registry() -> None:
    config = load_manifest(TOOLS_TOML)

    assert isinstance(config, ManifestConfig)
    assert len(config.tools) == 36
    assert sum(tool.enabled for tool in config.tools) == 36
    assert len(config.chezmoi.ignore) == 165
    assert len(set(config.chezmoi.ignore)) == 165
    assert config.settings.allowed_hosts == ("cachyos.org", "github.com")
    assert sum(tool.format == "rss" for tool in config.tools) == 1
    assert sum(tool.format == "atom" for tool in config.tools) == 35
    assert len({tool.name for tool in config.tools}) == 36


def test_canonical_regexes_compile() -> None:
    config = load_manifest(TOOLS_TOML)
    patterns = _regex_patterns(config)
    regex_tools = [
        tool
        for tool in config.tools
        if any(getattr(tool, field) is not None for field in REGEX_FIELDS)
    ]

    assert len(regex_tools) == 12
    assert len(patterns) == 15
    for pattern in patterns:
        re.compile(pattern)


def test_canonical_package_patterns_are_disjoint_from_ignore() -> None:
    config = load_manifest(TOOLS_TOML)
    package_patterns = {pattern for tool in config.tools for pattern in tool.chezmoi_packages}

    assert len(package_patterns) == 33
    assert package_patterns.isdisjoint(config.chezmoi.ignore)


def test_canonical_tools_toml_is_valid_toml() -> None:
    data = tomllib.loads(TOOLS_TOML.read_text(encoding="utf-8"))

    assert len(data["tools"]) == 36
    assert len(data["chezmoi"]["ignore"]) == 165


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("timeout_seconds", 20),
        ("timeout_seconds", 120),
        ("min_interval_seconds", 0),
        ("min_interval_seconds", 1),
        ("min_interval_seconds", 60),
    ],
)
def test_numeric_defaults_coerce_integers_to_float(field: str, value: int) -> None:
    settings = SettingsConfig.model_validate(_settings_data(**{field: value}))

    assert isinstance(getattr(settings, field), float)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("timeout_seconds", 0),
        ("timeout_seconds", -1),
        ("timeout_seconds", 120.1),
        ("timeout_seconds", True),
        ("min_interval_seconds", -0.1),
        ("min_interval_seconds", 60.1),
        ("max_concurrency", 0),
        ("max_concurrency", 17),
        ("max_concurrency", True),
        ("max_feed_bytes", 1023),
        ("max_feed_bytes", 16777217),
        ("max_redirects", -1),
        ("max_redirects", 11),
    ],
)
def test_invalid_numeric_settings_are_rejected(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        SettingsConfig.model_validate(_settings_data(**{field: value}))


@pytest.mark.parametrize("output_dir", ["", "   ", "out\x00"])
def test_invalid_output_dir_is_rejected(output_dir: str) -> None:
    with pytest.raises(ValidationError):
        SettingsConfig.model_validate(_settings_data(output_dir=output_dir))


@pytest.mark.parametrize(
    "state_db",
    ["", "out\x00", "other/state.db", "out/../state.db", "out"],
)
def test_state_db_must_reside_strictly_inside_output_dir(state_db: str) -> None:
    with pytest.raises(ValidationError):
        SettingsConfig.model_validate(_settings_data(state_db=state_db))


@pytest.mark.parametrize(
    "allowed_hosts",
    [
        [],
        ["127.0.0.1"],
        ["localhost"],
        ["https://github.com"],
        ["github.com", "GitHub.com."],
    ],
)
def test_invalid_allowed_hosts_are_rejected(allowed_hosts: list[str]) -> None:
    with pytest.raises(ValidationError):
        SettingsConfig.model_validate(_settings_data(allowed_hosts=allowed_hosts))


@pytest.mark.parametrize(
    "user_agent",
    ["", "   ", "release-ledger\r\n", "release-ledger\t1.0", "release-ledger\x00"],
)
def test_invalid_user_agent_controls_are_rejected(user_agent: str) -> None:
    with pytest.raises(ValidationError):
        SettingsConfig.model_validate(_settings_data(user_agent=user_agent))


@pytest.mark.parametrize("name", ["a", "ab", "a-b", "a1", "a" * 64])
def test_valid_tool_names_are_accepted(name: str) -> None:
    ToolConfig.model_validate(_tool_data(name=name))


@pytest.mark.parametrize("name", ["", "-a", "a-", "A", "a_b", "a.b", "a" * 65])
def test_invalid_tool_names_are_rejected(name: str) -> None:
    with pytest.raises(ValidationError):
        ToolConfig.model_validate(_tool_data(name=name))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("tier", "other"),
        ("format", "xml"),
        ("origin", "other"),
        ("enabled", "true"),
    ],
)
def test_invalid_tool_literals_are_rejected(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        ToolConfig.model_validate(_tool_data(**{field: value}))


@pytest.mark.parametrize(
    "feed_url",
    [
        "http://github.com/astral-sh/uv/releases.atom",
        "https://user:pass@github.com/astral-sh/uv/releases.atom",
        "https://127.0.0.1/feed",
        "https://localhost/feed",
        "https://github.com:0/feed",
        "https:///feed",
    ],
)
def test_invalid_feed_urls_are_rejected(feed_url: str) -> None:
    with pytest.raises(ValidationError):
        ToolConfig.model_validate(_tool_data(feed_url=feed_url))


def test_unallowlisted_feed_url_is_rejected_by_manifest() -> None:
    data = _manifest_data(
        tools=[_tool_data(feed_url="https://example.com/astral-sh/uv/releases.atom")]
    )

    with pytest.raises(ValidationError, match="not allowlisted"):
        ManifestConfig.model_validate(data)


@pytest.mark.parametrize("field", REGEX_FIELDS)
def test_empty_regex_is_rejected(field: str) -> None:
    with pytest.raises(ValidationError):
        ToolConfig.model_validate(_tool_data(**{field: ""}))


@pytest.mark.parametrize("field", REGEX_FIELDS)
def test_invalid_regex_is_rejected(field: str) -> None:
    with pytest.raises(ValidationError):
        ToolConfig.model_validate(_tool_data(**{field: "("}))


@pytest.mark.parametrize("field", REGEX_FIELDS)
def test_valid_regex_is_accepted(field: str) -> None:
    tool = ToolConfig.model_validate(_tool_data(**{field: "(?i)release"}))

    assert getattr(tool, field) == "(?i)release"


@pytest.mark.parametrize(
    ("origin", "packages", "accepted"),
    [
        ("declared", [], False),
        ("declared", ["foo"], True),
        ("bootstrap", [], True),
        ("bootstrap", ["foo"], True),
        ("transitive", [], True),
        ("transitive", ["foo"], False),
        ("umbrella", [], True),
        ("umbrella", ["foo"], False),
    ],
)
def test_origin_package_alignment(origin: str, packages: list[str], accepted: bool) -> None:
    data = _tool_data(origin=origin, chezmoi_packages=packages)

    if accepted:
        ToolConfig.model_validate(data)
    else:
        with pytest.raises(ValidationError):
            ToolConfig.model_validate(data)


@pytest.mark.parametrize(
    "packages",
    [[""], [" "], [" foo"], ["foo "], ["foo bar"], ["foo", "foo"]],
)
def test_invalid_chezmoi_packages_are_rejected(packages: list[str]) -> None:
    with pytest.raises(ValidationError):
        ToolConfig.model_validate(_tool_data(origin="declared", chezmoi_packages=packages))


@pytest.mark.parametrize(
    "config_path",
    [
        "",
        " ",
        " foo",
        "foo ",
        "/foo",
        "foo/",
        "foo\\bar",
        "foo//bar",
        "foo/./bar",
        "foo/../bar",
        ".",
        "..",
        ".git/config",
        "private_dot_ssh/key",
    ],
)
def test_invalid_config_paths_are_rejected(config_path: str) -> None:
    with pytest.raises(ValidationError):
        ToolConfig.model_validate(_tool_data(config_paths=[config_path]))


@pytest.mark.parametrize(
    "config_path",
    [
        "dot_config/helix/config.toml",
        ".chezmoi.toml.tmpl",
        "dot_config/opencode",
    ],
)
def test_valid_config_paths_are_accepted(config_path: str) -> None:
    tool = ToolConfig.model_validate(_tool_data(config_paths=[config_path]))

    assert tool.config_paths == (config_path,)


def test_empty_config_paths_list_is_accepted() -> None:
    tool = ToolConfig.model_validate(_tool_data(config_paths=[]))

    assert tool.config_paths == ()


@pytest.mark.parametrize(
    "ignore",
    [[""], [" "], [" foo"], ["foo "], ["foo bar"], ["foo", "foo"]],
)
def test_invalid_ignore_entries_are_rejected(ignore: list[str]) -> None:
    with pytest.raises(ValidationError):
        ChezmoiConfig.model_validate({"ignore": ignore})


def test_empty_ignore_list_is_accepted() -> None:
    config = ChezmoiConfig.model_validate({"ignore": []})

    assert config.ignore == ()


def test_empty_tools_are_rejected() -> None:
    with pytest.raises(ValidationError):
        ManifestConfig.model_validate(_manifest_data(tools=[]))


def test_duplicate_tool_names_are_rejected() -> None:
    data = _manifest_data(tools=[_tool_data(name="uv"), _tool_data(name="uv")])

    with pytest.raises(ValidationError, match="duplicate tool name"):
        ManifestConfig.model_validate(data)


def test_exact_package_ignore_overlap_is_rejected() -> None:
    data = _manifest_data(
        tools=[
            _tool_data(origin="declared", chezmoi_packages=["foo"]),
        ],
        chezmoi={"ignore": ["foo"]},
    )

    with pytest.raises(ValidationError, match="disjoint"):
        ManifestConfig.model_validate(data)


def test_glob_overlap_without_exact_string_overlap_is_accepted() -> None:
    data = _manifest_data(
        tools=[
            _tool_data(origin="declared", chezmoi_packages=["foo*"]),
        ],
        chezmoi={"ignore": ["foobar"]},
    )

    ManifestConfig.model_validate(data)


def test_optional_chezmoi_section_defaults_to_empty_ignore() -> None:
    data = _manifest_data()
    del data["chezmoi"]

    config = ManifestConfig.model_validate(data)

    assert config.chezmoi.ignore == ()


def test_load_manifest_missing_path_exits_64(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as error:
        load_manifest(tmp_path / "missing.toml")

    assert error.value.exit_code == 64


def test_load_manifest_directory_exits_64(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as error:
        load_manifest(tmp_path)

    assert error.value.exit_code == 64


def test_load_manifest_invalid_toml_exits_1(tmp_path: Path) -> None:
    manifest = tmp_path / "tools.toml"
    manifest.write_text("not = [", encoding="utf-8")

    with pytest.raises(ConfigError) as error:
        load_manifest(manifest)

    assert error.value.exit_code == 1


def test_load_manifest_invalid_schema_exits_1(tmp_path: Path) -> None:
    manifest = tmp_path / "tools.toml"
    manifest.write_text(
        '[settings]\nallowed_hosts = []\nuser_agent = ""\n',
        encoding="utf-8",
    )

    with pytest.raises(ConfigError) as error:
        load_manifest(manifest)

    assert error.value.exit_code == 1


def test_load_manifest_invalid_utf8_exits_1(tmp_path: Path) -> None:
    manifest = tmp_path / "tools.toml"
    manifest.write_bytes(b"\xff\xfeinvalid")

    with pytest.raises(ConfigError) as error:
        load_manifest(manifest)

    assert error.value.exit_code == 1


def test_load_manifest_propagates_oserror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = tmp_path / "tools.toml"
    manifest.write_text(MINIMAL_MANIFEST, encoding="utf-8")

    original_read_text = Path.read_text

    def denied(self: Path, encoding: str | None = None, errors: str | None = None) -> str:
        if self == manifest:
            raise PermissionError("denied")
        return original_read_text(self, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", denied)

    with pytest.raises(PermissionError):
        load_manifest(manifest)


def test_load_manifest_minimal_document(tmp_path: Path) -> None:
    manifest = tmp_path / "tools.toml"
    manifest.write_text(MINIMAL_MANIFEST, encoding="utf-8")

    config = load_manifest(manifest)

    assert len(config.tools) == 1
    assert config.tools[0].name == "uv"
    assert config.chezmoi.ignore == ()


def test_config_error_rejects_unmapped_exit_codes() -> None:
    with pytest.raises(ValueError, match="exit_code"):
        ConfigError(["bad"], exit_code=0)


def test_config_error_accepts_mapped_exit_codes() -> None:
    assert ConfigError(["bad"], exit_code=1).exit_code == 1
    assert ConfigError(["bad"], exit_code=64).exit_code == 64


def test_resolve_output_paths_returns_resolved_paths_without_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    settings = SettingsConfig.model_validate(_settings_data())

    output_dir, state_db = resolve_output_paths(settings)

    assert output_dir == (tmp_path / "out").resolve()
    assert state_db == (tmp_path / "out" / "state.db").resolve()
    assert not (tmp_path / "out").exists()


def test_resolve_output_paths_rejects_output_dir_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "out").write_text("blocker", encoding="utf-8")
    settings = SettingsConfig.model_validate(_settings_data())

    with pytest.raises(ConfigError) as error:
        resolve_output_paths(settings)

    assert error.value.exit_code == 64


def test_resolve_output_paths_rejects_missing_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    settings = SettingsConfig.model_validate(
        _settings_data(output_dir="missing/out", state_db="missing/out/state.db")
    )

    with pytest.raises(ConfigError) as error:
        resolve_output_paths(settings)

    assert error.value.exit_code == 64


def test_resolve_output_paths_rejects_non_directory_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "blocker").write_text("file", encoding="utf-8")
    settings = SettingsConfig.model_validate(
        _settings_data(
            output_dir="blocker/out",
            state_db="blocker/out/state.db",
        )
    )

    with pytest.raises(ConfigError) as error:
        resolve_output_paths(settings)

    assert error.value.exit_code == 64


def test_resolve_output_paths_rejects_state_db_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "out" / "state.db").mkdir(parents=True)
    settings = SettingsConfig.model_validate(_settings_data())

    with pytest.raises(ConfigError) as error:
        resolve_output_paths(settings)

    assert error.value.exit_code == 64
