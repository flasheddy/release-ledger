"""Smoke tests for the domain-neutral CLI harness."""

from __future__ import annotations

import subprocess
import sys
from importlib.metadata import PackageNotFoundError

import pytest

from release_ledger import package_version
from release_ledger.cli import main
from release_ledger.exit_codes import EXIT_EX_USAGE, EXIT_SUCCESS


def test_help_exits_success(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--help"]) == EXIT_SUCCESS
    assert "usage:" in capsys.readouterr().out.lower()


def test_no_args_exits_success() -> None:
    assert main([]) == EXIT_SUCCESS


def test_package_version_falls_back_without_distribution_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(name: str) -> str:
        raise PackageNotFoundError(name)

    monkeypatch.setattr("release_ledger.version", missing)
    assert package_version() == "0.0.0+unknown"


def test_invalid_option_exits_usage() -> None:
    assert main(["--definitely-not-a-flag"]) == EXIT_EX_USAGE


def test_module_entrypoint_exits_success() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "release_ledger", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == EXIT_SUCCESS
    assert "usage:" in result.stdout.lower()
