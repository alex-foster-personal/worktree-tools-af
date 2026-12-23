"""wt-af finds a Python that is new enough, or says what is missing."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import WT_AF

OLD_PYTHON = "#!/bin/sh\necho 'an old python was used for real work' >&2\nexit 1\n"  # fails the version check, as 3.9 does


@pytest.fixture
def bin_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A PATH holding only basic tools and a python3 that is too old."""
    folder = tmp_path / "bin"
    folder.mkdir()
    for tool in ("bash", "dirname", "readlink", "sed", "git", "jq"):
        if found := shutil.which(tool):
            (folder / tool).symlink_to(found)
    old = folder / "python3"
    old.write_text(OLD_PYTHON)
    old.chmod(0o755)
    monkeypatch.setenv("PATH", str(folder))
    monkeypatch.delenv("WT_AF_PYTHON", raising=False)
    return folder


def run(*args: str) -> subprocess.CompletedProcess[str]:
    bash = shutil.which("bash")
    assert bash
    return subprocess.run([bash, str(WT_AF), *args], env=dict(os.environ), capture_output=True, text=True)


@pytest.mark.parametrize("args", [("--help",), ("status",), ("rescue", "--help"), ("sweep", "--dry-run")])
def test_only_an_old_python_is_a_clear_error(bin_dir: Path, args: tuple[str, ...]) -> None:
    done = run(*args)
    assert done.returncode == 2
    assert "needs Python 3.12 or newer" in done.stderr
    assert "old python was used" not in done.stderr


def test_sweep_help_needs_no_python(bin_dir: Path) -> None:
    done = run("sweep", "--help")
    assert done.returncode == 0 and "wt-af sweep" in done.stdout


def test_a_newer_python_beside_the_old_one_is_used(bin_dir: Path) -> None:
    newer = bin_dir / "python3.13"
    newer.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    newer.chmod(0o755)
    done = run("--help")
    assert done.returncode == 0, done.stderr
    assert "register" in done.stdout


def test_a_named_python_that_is_too_old_is_refused(bin_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WT_AF_PYTHON", str(bin_dir / "python3"))
    done = run("--help")
    assert done.returncode == 2 and "WT_AF_PYTHON=" in done.stderr


def test_a_named_python_is_used(bin_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WT_AF_PYTHON", sys.executable)
    assert run("--help").returncode == 0
