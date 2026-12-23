"""The sweep: the eligible worktree really goes, and each keep rule keeps for its own reason."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from conftest import WT_AF, Project, age, git


def sweep(project: Project, *args: str) -> tuple[int, dict[str, tuple[str, str]], str]:
    proc = subprocess.run(
        [str(WT_AF), "sweep", "--root", str(project.root), "--state-dir", str(project.base / "state"), *args],
        capture_output=True, text=True, timeout=300)
    verdicts = {}
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) == 4:
            verdicts[os.path.realpath(parts[2])] = (parts[0], parts[1])
    return proc.returncode, verdicts, proc.stdout + proc.stderr


def verdict(verdicts: dict, wt: Path) -> tuple[str, str]:
    return verdicts.get(os.path.realpath(wt), ("ABSENT", ""))


def test_merged_idle_worktree_is_removed_and_branch_stays(project: Project) -> None:
    wt = project.worktree("done", branch="topic")
    age(wt)
    rc, verdicts, out = sweep(project)
    assert verdict(verdicts, wt) == ("REMOVED", "eligible"), out
    assert not wt.exists() and rc == 0, out
    assert git(project.clone, "branch", "--list", "topic")
    summary = json.loads((project.base / "state" / "last-run.json").read_text())
    assert summary["removed"] == 1, summary


def test_dry_run_removes_and_records_nothing(project: Project) -> None:
    wt = project.worktree("done")
    age(wt)
    _, verdicts, out = sweep(project, "--dry-run")
    assert verdict(verdicts, wt) == ("WOULD-REMOVE", "eligible"), out
    assert wt.exists() and not (project.base / "state").exists()


def test_dirty_unpushed_recent_and_locked_are_kept(project: Project) -> None:
    dirty = project.worktree("dirty")
    (dirty / "notes.txt").write_text("only copy\n")
    unpushed = project.worktree("unpushed", branch="local-only")
    project.commit(unpushed)
    locked = project.worktree("locked")
    git(project.clone, "worktree", "lock", str(locked))
    for wt in (dirty, unpushed, locked):
        age(wt)
    recent = project.worktree("recent")
    _, verdicts, out = sweep(project)
    assert verdict(verdicts, dirty) == ("KEEP", "dirty"), out
    assert verdict(verdicts, unpushed) == ("KEEP", "unpushed"), out
    assert verdict(verdicts, locked) == ("KEEP", "locked"), out
    assert verdict(verdicts, recent) == ("KEEP", "recent"), out


def test_untracked_files_count_even_when_git_is_told_to_hide_them(project: Project) -> None:
    git(project.clone, "config", "status.showUntrackedFiles", "no")
    wt = project.worktree("hidden")
    (wt / "notes.txt").write_text("only copy\n")
    age(wt)
    _, verdicts, out = sweep(project)
    assert verdict(verdicts, wt) == ("KEEP", "dirty"), out


def test_keep_and_unkeep(project: Project) -> None:
    wt = project.worktree("mine")
    subprocess.run([str(WT_AF), "keep", str(wt)], check=True, capture_output=True)
    assert git(wt, "status", "--porcelain") == ""
    age(wt)
    _, verdicts, out = sweep(project)
    assert verdict(verdicts, wt) == ("KEEP", "keep-marker"), out
    subprocess.run([str(WT_AF), "unkeep", str(wt)], check=True, capture_output=True)
    age(wt)
    _, verdicts, out = sweep(project)
    assert verdict(verdicts, wt) == ("REMOVED", "eligible"), out


def test_process_working_in_a_worktree_keeps_it(project: Project) -> None:
    wt = project.worktree("busy")
    age(wt)
    sleeper = subprocess.Popen(["sleep", "60"], cwd=wt)
    try:
        _, verdicts, out = sweep(project)
    finally:
        sleeper.terminate()
        sleeper.wait()
    assert verdict(verdicts, wt) == ("KEEP", "live-process"), out


@pytest.mark.parametrize(("extra", "expected"), [
    ([], ("REMOVED", "pushed-idle")),
    (["--unmerged-pushed-idle-hours", "0"], ("KEEP", "unmerged")),
])
def test_pushed_but_unmerged(project: Project, extra: list[str], expected: tuple[str, str]) -> None:
    wt = project.worktree("review", branch="review")
    project.commit(wt)
    git(wt, "push", "-q", "origin", "review")
    age(wt)
    _, verdicts, out = sweep(project, *extra)
    assert verdict(verdicts, wt) == expected, out


def test_submodule_with_a_detached_local_commit_is_kept(project: Project) -> None:
    (project.base / "lib").mkdir()
    library = Project(project.base / "lib")
    wt = project.worktree("with-sub", branch="with-sub")
    git(wt, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(library.origin), "sub")
    git(wt / "sub", "checkout", "-q", "--detach")
    project.commit(wt / "sub", "local")
    git(wt, "add", ".")
    git(wt, "commit", "-qm", "add submodule", old=True)
    git(wt, "push", "-q", "origin", "with-sub")
    age(wt)
    _, verdicts, out = sweep(project)
    assert verdict(verdicts, wt) == ("KEEP", "submodule-unpushed"), out
    assert wt.exists()


def test_old_rescue_refs_expire_and_new_ones_stay(project: Project) -> None:
    old = "refs/rescue/other/a-20200101T000000Z"
    new = "refs/rescue/other/b-20990101T000000Z"
    for ref in (old, new):
        git(project.clone, "update-ref", ref, "HEAD")
    rc, _, out = sweep(project)
    assert git(project.clone, "for-each-ref", "--format=%(refname)", "refs/rescue/") == new, out
    assert rc == 0, out


def test_no_roots_is_an_error(project: Project) -> None:
    proc = subprocess.run([str(WT_AF), "sweep", "--dry-run"], capture_output=True, text=True)
    assert proc.returncode == 2 and "no roots" in proc.stderr


def test_roots_come_from_the_config_file(project: Project) -> None:
    wt = project.worktree("done")
    age(wt)
    config = project.base / "config.toml"
    config.write_text(f'[sweep]\nroots = ["{project.root}"]\n')
    proc = subprocess.run([str(WT_AF), "sweep", "--dry-run", "--config", str(config)],
                          capture_output=True, text=True)
    assert "WOULD-REMOVE\teligible" in proc.stdout, proc.stdout + proc.stderr


def test_worktree_holding_another_is_kept(project: Project) -> None:
    outer = project.worktree("outer")
    (project.clone / ".git" / "info" / "exclude").write_text("inner/\n")
    inner = outer / "inner"
    git(project.clone, "worktree", "add", "-q", "--detach", str(inner), "origin/main")
    (inner / "notes.txt").write_text("only copy\n")
    age(inner)
    age(outer)
    _, verdicts, out = sweep(project)
    assert verdict(verdicts, outer) == ("KEEP", "holds-worktree"), out
    assert (inner / "notes.txt").exists()
