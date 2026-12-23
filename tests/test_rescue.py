"""Rescue refs: pinned before removal, pushed only when asked and clean, expired by name."""
from __future__ import annotations

import datetime as dt
import os
from pathlib import Path

import pytest

from conftest import Project, git
from worktree_tools_af import rescue


def fake_gitleaks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    exe = tmp_path / "bin" / "gitleaks"
    exe.parent.mkdir()
    exe.write_text(f"#!/bin/sh\n{body}\n")
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{exe.parent}{os.pathsep}{os.environ['PATH']}")


@pytest.mark.parametrize(("body", "push", "gitleaks", "pushed", "ok"), [
    ('echo "1 commits scanned." >&2', True, "PASS", "yes", True),
    ('echo "1 commits scanned." >&2', False, "PASS", "skipped:push is off", True),
    (f"exit {rescue.GITLEAKS_LEAK_EXIT}", True, "FAIL", "skipped:gitleaks FAIL", False),
    ("exit 1", True, "UNKNOWN", "skipped:gitleaks UNKNOWN", True),
])
def test_write(project: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
               body: str, push: bool, gitleaks: str, pushed: str, ok: bool) -> None:
    wt = project.worktree("work", branch="feature")
    head = project.commit(wt)
    fake_gitleaks(tmp_path, monkeypatch, body)
    result = rescue.write_rescue(wt, tool="codex", push=push,
                                 now=dt.datetime(2030, 1, 2, 3, 4, 5, tzinfo=dt.UTC))
    assert result.ref == "refs/rescue/codex/feature-20300102T030405Z"
    assert git(project.clone, "rev-parse", result.ref) == head
    assert (result.gitleaks, result.pushed, result.ok) == (gitleaks, pushed, ok), result
    assert bool(git(project.clone, "ls-remote", "origin", result.ref)) == (pushed == "yes")


def test_unwritable_namespace_is_not_ok(project: Project) -> None:
    wt = project.worktree("work", branch="feature")
    project.commit(wt)
    (project.clone / ".git" / "refs" / "rescue").write_text("not a directory\n")
    assert not rescue.write_rescue(wt).ok


def test_expire(project: Project) -> None:
    git_dir = project.clone / ".git"
    for name in ("a-20300101T000000Z", "b-20300109T000000Z", "c-unstamped"):
        git(project.clone, "update-ref", f"refs/rescue/other/{name}", "HEAD")
    now = dt.datetime(2030, 1, 10, tzinfo=dt.UTC)
    assert rescue.expire(git_dir, days=0, now=now)["expired"] == []
    summary = rescue.expire(git_dir, now=now)
    assert summary["expired"] == ["refs/rescue/other/a-20300101T000000Z"]
    assert summary["kept"] == 1 and len(summary["unknown"]) == 1
