"""TOML manifest loading and read-only output-path validation."""

from __future__ import annotations

import tomllib
from collections.abc import Sequence
from pathlib import Path

from pydantic import ValidationError

from release_ledger.exit_codes import EXIT_EX_USAGE, EXIT_SCHEMA_ERROR
from release_ledger.models import (
    ChezmoiConfig,
    ManifestConfig,
    SettingsConfig,
    ToolConfig,
)

_CONFIG_ERROR_CODES = frozenset({EXIT_SCHEMA_ERROR, EXIT_EX_USAGE})


class ConfigError(Exception):
    """A manifest or path-shape error with a fixed schema/usage exit code."""

    errors: tuple[str, ...]
    exit_code: int

    def __init__(self, errors: Sequence[str], *, exit_code: int) -> None:
        messages = tuple(str(error) for error in errors)
        if not messages:
            raise ValueError("ConfigError requires at least one error message")
        if exit_code not in _CONFIG_ERROR_CODES:
            raise ValueError("ConfigError exit_code must be 1 or 64")
        self.errors = messages
        self.exit_code = exit_code
        super().__init__("\n".join(messages))


def load_manifest(path: Path) -> ManifestConfig:
    """Parse and validate a UTF-8 TOML manifest.

    Missing and directory paths raise ``ConfigError`` with exit ``64``. Invalid
    UTF-8, TOML, or schema/boundary content raises ``ConfigError`` with exit
    ``1``. Permission and other I/O failures propagate as ``OSError`` so the
    CLI can map them to exit ``69``.
    """
    if not path.is_file():
        raise ConfigError(
            [f"manifest not found or not a regular file: {path}"],
            exit_code=EXIT_EX_USAGE,
        )

    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigError(
            [f"manifest is not valid UTF-8: {path}: {exc}"],
            exit_code=EXIT_SCHEMA_ERROR,
        ) from exc

    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(
            [f"invalid TOML in {path}: {exc}"],
            exit_code=EXIT_SCHEMA_ERROR,
        ) from exc

    try:
        return ManifestConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(
            _format_validation_errors(exc),
            exit_code=EXIT_SCHEMA_ERROR,
        ) from exc


def resolve_output_paths(settings: SettingsConfig) -> tuple[Path, Path]:
    """Resolve output paths and enforce read-only filesystem shape checks.

    No directories or files are created. Lexical confinement of ``state_db``
    inside ``output_dir`` is enforced by ``SettingsConfig``; this function adds
    the operational path-shape checks required before any writer opens.
    """
    output_dir = Path(settings.output_dir).resolve()
    state_db = Path(settings.state_db).resolve()

    if output_dir.is_file():
        raise ConfigError(
            [f"output_dir must not be an existing regular file: {output_dir}"],
            exit_code=EXIT_EX_USAGE,
        )
    if not output_dir.parent.is_dir():
        raise ConfigError(
            [f"output_dir parent must be an existing directory: {output_dir.parent}"],
            exit_code=EXIT_EX_USAGE,
        )
    if state_db.is_dir():
        raise ConfigError(
            [f"state_db must not be an existing directory: {state_db}"],
            exit_code=EXIT_EX_USAGE,
        )
    return output_dir, state_db


def _format_validation_errors(error: ValidationError) -> list[str]:
    messages: list[str] = []
    for detail in error.errors():
        location = ".".join(str(part) for part in detail["loc"])
        prefix = location or "manifest"
        messages.append(f"{prefix}: {detail['msg']}")
    return messages


__all__ = [
    "ChezmoiConfig",
    "ConfigError",
    "ManifestConfig",
    "SettingsConfig",
    "ToolConfig",
    "load_manifest",
    "resolve_output_paths",
]
