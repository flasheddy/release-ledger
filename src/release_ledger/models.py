"""Strict Pydantic models for the v1 manifest and report contracts."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    ValidationInfo,
    field_validator,
    model_validator,
)

from release_ledger.boundary import normalize_host, validate_https_url

SyncStatus = Literal["ok", "not_modified", "schema_error", "unavailable"]
DigestTier = Literal["core", "secondary"]
AckScope = Literal["all", "tool", "release"]
StatusToolState = Literal["ok", "not_modified", "schema_error", "unavailable", "never_synced"]

_TOOL_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
_REGEX_FIELDS = (
    "include_tag_regex",
    "exclude_tag_regex",
    "include_title_regex",
    "exclude_title_regex",
)
_FORBIDDEN_PATH_ROOTS = frozenset({".git", "private_dot_ssh"})


class SettingsConfig(BaseModel):
    """Validated `[settings]` section."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    output_dir: StrictStr = "out"
    state_db: StrictStr = "out/state.db"
    allowed_hosts: tuple[StrictStr, ...] = Field(strict=False)
    user_agent: StrictStr
    timeout_seconds: StrictFloat | StrictInt = 20.0
    max_concurrency: StrictInt = Field(default=4, ge=1, le=16)
    min_interval_seconds: StrictFloat | StrictInt = 0.5
    max_feed_bytes: StrictInt = Field(default=4194304, ge=1024, le=16777216)
    max_redirects: StrictInt = Field(default=3, ge=0, le=10)

    @field_validator("output_dir")
    @classmethod
    def _validate_output_dir(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("settings.output_dir must be non-empty after trimming")
        if "\x00" in value:
            raise ValueError("settings.output_dir must not contain NUL bytes")
        return value

    @field_validator("state_db")
    @classmethod
    def _validate_state_db(cls, value: str) -> str:
        if not value:
            raise ValueError("settings.state_db must be non-empty")
        if "\x00" in value:
            raise ValueError("settings.state_db must not contain NUL bytes")
        return value

    @field_validator("allowed_hosts")
    @classmethod
    def _validate_allowed_hosts(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value:
            raise ValueError("settings.allowed_hosts must not be empty")
        normalized = tuple(normalize_host(host, context="settings.allowed_hosts") for host in value)
        if len(set(normalized)) != len(normalized):
            raise ValueError(
                "settings.allowed_hosts must not contain duplicates after normalization"
            )
        return normalized

    @field_validator("user_agent")
    @classmethod
    def _validate_user_agent(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("settings.user_agent must be non-empty after trimming")
        if any(unicodedata.category(character) == "Cc" for character in value):
            raise ValueError("settings.user_agent must not contain control characters")
        return value

    @field_validator("timeout_seconds")
    @classmethod
    def _validate_timeout_seconds(cls, value: float | int) -> float:
        timeout = float(value)
        if not 0.0 < timeout <= 120.0:
            raise ValueError("settings.timeout_seconds must be greater than 0 and at most 120")
        return timeout

    @field_validator("min_interval_seconds")
    @classmethod
    def _validate_min_interval_seconds(cls, value: float | int) -> float:
        interval = float(value)
        if not 0.0 <= interval <= 60.0:
            raise ValueError("settings.min_interval_seconds must be between 0 and 60 inclusive")
        return interval

    @model_validator(mode="after")
    def _validate_state_db_confinement(self) -> Self:
        output_dir_path = Path(self.output_dir).resolve()
        state_db_path = Path(self.state_db).resolve()
        if state_db_path == output_dir_path or not state_db_path.is_relative_to(output_dir_path):
            raise ValueError("settings.state_db must reside strictly inside settings.output_dir")
        return self


class ToolConfig(BaseModel):
    """Validated `[[tools]]` entry."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    name: StrictStr
    tier: Literal["core", "secondary"]
    enabled: StrictBool = True
    feed_url: StrictStr
    format: Literal["atom", "rss"]
    origin: Literal["declared", "bootstrap", "transitive", "umbrella"]
    include_tag_regex: StrictStr | None = None
    exclude_tag_regex: StrictStr | None = None
    include_title_regex: StrictStr | None = None
    exclude_title_regex: StrictStr | None = None
    chezmoi_packages: tuple[StrictStr, ...] = Field(default=(), strict=False)
    config_paths: tuple[StrictStr, ...] = Field(default=(), strict=False)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if _TOOL_NAME_RE.fullmatch(value) is None:
            raise ValueError("tools.name must match ^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
        return value

    @field_validator("feed_url")
    @classmethod
    def _validate_feed_url(cls, value: str, info: ValidationInfo) -> str:
        name = info.data.get("name")
        context = f"tools[{name}].feed_url" if isinstance(name, str) else "tools.feed_url"
        validate_https_url(value, context=context)
        return value

    @field_validator(*_REGEX_FIELDS)
    @classmethod
    def _validate_regex(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value:
            raise ValueError("tools regex fields must be non-empty when provided")
        try:
            re.compile(value)
        except re.error as exc:
            raise ValueError(f"invalid regular expression: {exc}") from exc
        return value

    @field_validator("chezmoi_packages")
    @classmethod
    def _validate_chezmoi_packages(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        _validate_patterns(value, context="tools.chezmoi_packages")
        return value

    @field_validator("config_paths")
    @classmethod
    def _validate_config_paths(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for path in value:
            _validate_config_path(path)
        return value

    @model_validator(mode="after")
    def _validate_origin_alignment(self) -> Self:
        if self.origin == "declared" and not self.chezmoi_packages:
            raise ValueError("tools.origin 'declared' requires at least one chezmoi_packages entry")
        if self.origin in {"transitive", "umbrella"} and self.chezmoi_packages:
            raise ValueError(f"tools.origin {self.origin!r} must not declare chezmoi_packages")
        return self


class ChezmoiConfig(BaseModel):
    """Validated `[chezmoi]` section."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    ignore: tuple[StrictStr, ...] = Field(default=(), strict=False)

    @field_validator("ignore")
    @classmethod
    def _validate_ignore(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        _validate_patterns(value, context="chezmoi.ignore")
        return value


class ManifestConfig(BaseModel):
    """Root manifest model enforcing cross-field invariants."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    settings: SettingsConfig
    chezmoi: ChezmoiConfig = Field(default_factory=ChezmoiConfig)
    tools: tuple[ToolConfig, ...] = Field(strict=False, min_length=1)

    @model_validator(mode="after")
    def _validate_manifest(self) -> Self:
        names = [tool.name for tool in self.tools]
        duplicates = sorted(name for name, count in Counter(names).items() if count > 1)
        if duplicates:
            raise ValueError(f"duplicate tool name(s): {', '.join(duplicates)}")

        for tool in self.tools:
            validate_https_url(
                tool.feed_url,
                context=f"tools[{tool.name}].feed_url",
                allowed_hosts=self.settings.allowed_hosts,
            )

        tool_patterns = {pattern for tool in self.tools for pattern in tool.chezmoi_packages}
        overlap = tool_patterns & set(self.chezmoi.ignore)
        if overlap:
            raise ValueError(
                "tools.chezmoi_packages must be disjoint from [chezmoi].ignore: "
                f"{', '.join(sorted(overlap))}"
            )
        return self


class ValidateReport(BaseModel):
    """Frozen `validate --json` report."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    ok: bool
    exit_code: int
    manifest: str
    tools_total: int
    tools_enabled: int
    allowed_hosts: list[str]
    errors: list[str]


class GenericError(BaseModel):
    """Frozen post-parse fallback error report."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    ok: Literal[False] = False
    exit_code: int
    error: str


class SyncToolResult(BaseModel):
    """Frozen per-tool `sync --json` result."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    tool: str
    status: SyncStatus
    exit_code: int
    http_status: int | None
    entries_fetched: int
    entries_matched: int
    releases_inserted: int
    releases_updated: int
    error: str | None


class SyncReport(BaseModel):
    """Frozen `sync --json` report."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    ok: bool
    exit_code: int
    dry_run: bool
    init_ack: bool
    started_at: str
    finished_at: str
    tools_checked: int
    tools_succeeded: int
    tools_not_modified: int
    tools_failed: int
    releases_inserted: int
    releases_updated: int
    results: list[SyncToolResult]


class DigestRelease(BaseModel):
    """Frozen `digest --json` release row."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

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
    config_paths: list[str]


class DigestReport(BaseModel):
    """Frozen `digest --json` report."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    ok: bool
    exit_code: int
    tier: DigestTier | None
    limit: int | None
    include_acked: bool
    total_matching: int
    returned_count: int
    releases: list[DigestRelease]


class AckReport(BaseModel):
    """Frozen `ack --json` report."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    ok: bool
    exit_code: int
    scope: AckScope
    tools: list[str]
    release_id: str | None
    acked_count: int
    acked_at: str | None


class StatusSync(BaseModel):
    """Frozen `status --json` latest sync summary."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    run_id: int
    started_at: str
    finished_at: str
    exit_code: int
    releases_inserted: int
    releases_updated: int


class StatusTool(BaseModel):
    """Frozen `status --json` configured tool state."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    name: str
    tier: DigestTier
    enabled: bool
    last_status: StatusToolState
    last_checked_at: str | None
    last_synced_at: str | None
    total_releases: int
    unacked_releases: int
    last_error: str | None


class StatusReport(BaseModel):
    """Frozen `status --json` report."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    ok: bool
    exit_code: int
    state_db: str
    configured_tools: int
    enabled_tools: int
    tracked_tools_in_db: int
    total_releases: int
    unacked_releases: int
    last_sync: StatusSync | None
    tools: list[StatusTool]


class UnclassifiedEntry(BaseModel):
    """Frozen `reconcile --json` unclassified inventory entry."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    source_file: str
    package: str


class OrphanedEntry(BaseModel):
    """Frozen `reconcile --json` orphaned declared pattern."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    tool: str
    pattern: str


class ReconcileReport(BaseModel):
    """Frozen `reconcile --json` report."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    ok: bool
    exit_code: int
    chezmoi_dir: str
    files_scanned: list[str]
    active_entries: int
    archive_entries: int
    matched_tools: int
    ignored_entries: int
    unclassified: list[UnclassifiedEntry]
    orphaned: list[OrphanedEntry]


def _validate_patterns(patterns: tuple[str, ...], *, context: str) -> None:
    seen: set[str] = set()
    for pattern in patterns:
        if not pattern or any(character.isspace() for character in pattern):
            raise ValueError(f"{context} entries must be non-empty and whitespace-free")
        if pattern in seen:
            raise ValueError(f"{context} must not contain duplicate pattern {pattern!r}")
        seen.add(pattern)


def _validate_config_path(path: str) -> None:
    if not path:
        raise ValueError("tools.config_paths entries must be non-empty")
    if path.strip() != path:
        raise ValueError("tools.config_paths entries must not have surrounding whitespace")
    if path.startswith("/"):
        raise ValueError("tools.config_paths entries must be relative")
    if path.endswith("/"):
        raise ValueError("tools.config_paths entries must not end with '/'")
    if "\\" in path:
        raise ValueError("tools.config_paths entries must use POSIX separators")
    parts = path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError("tools.config_paths entries must not contain empty, '.', or '..' segments")
    if parts[0] in _FORBIDDEN_PATH_ROOTS:
        raise ValueError("tools.config_paths entries must not target .git or private_dot_ssh")


__all__ = [
    "AckReport",
    "AckScope",
    "ChezmoiConfig",
    "DigestRelease",
    "DigestReport",
    "DigestTier",
    "GenericError",
    "ManifestConfig",
    "OrphanedEntry",
    "ReconcileReport",
    "SettingsConfig",
    "StatusReport",
    "StatusSync",
    "StatusTool",
    "StatusToolState",
    "SyncReport",
    "SyncStatus",
    "SyncToolResult",
    "ToolConfig",
    "UnclassifiedEntry",
    "ValidateReport",
]
