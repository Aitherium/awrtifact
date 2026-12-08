"""Smoke tests for top-level CLI flags (`--version`, `--self-test`)."""

from __future__ import annotations

import subprocess
import sys

import pytest

from awrtifact import __version__, _doctor, cli


def test_cli_version_flag(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0
    out = capsys.readouterr().out.strip()
    assert out == __version__


def test_cli_self_test_flag(capsys: pytest.CaptureFixture[str]) -> None:
    rc = cli.main(["--self-test"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "PASS" in out
    assert f"awrtifact {__version__} self-test: OK" in out


def test_doctor_self_test_delegates(capsys: pytest.CaptureFixture[str]) -> None:
    rc = _doctor.main(["--self-test"])
    assert rc == 0
    out = capsys.readouterr().out
    assert f"awrtifact {__version__} self-test: OK" in out


def test_cli_missing_command_exits_2() -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main([])
    assert exc.value.code == 2


def test_module_entrypoint_version_and_self_test() -> None:
    ver = subprocess.run(
        [sys.executable, "-m", "awrtifact", "--version"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ver.returncode == 0
    assert ver.stdout.strip() == __version__

    st = subprocess.run(
        [sys.executable, "-m", "awrtifact", "--self-test"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert st.returncode == 0
    assert "self-test: OK" in st.stdout
