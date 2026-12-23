"""The reaper: nothing unsaved is lost, and the guard refuses past its limits."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from conftest import WT_AF, Project, age, git
from worktree_tools_af import census, config


def wt_af(project: Project, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(WT_AF), *args, "--repo", str(project.clone), "--no-github", "--no-remote",
         "--backup-root", str(project.base / "backups")],
        capture_output=True, text=True, timeout=300)


def test_dirty_is_kept_by_default(project: Project) -> None:
    wt = project.worktree("dirty", branch="dirty")
    (wt / "notes.txt").write_text("only copy\n")
    age(wt)
    proc = wt_af(project, "reap", "--apply")
    assert proc.returncode == 0 and wt.exists(), proc.stdout + proc.stderr
    assert "KEEP dirty" in proc.stdout


def test_reap_dirty_archives_pins_and_restores(project: Project) -> None:
    wt = project.worktree("work", branch="feature")
    head = project.commit(wt)
    (wt / "notes.txt").write_text("only copy\n")
    (wt / ".env").write_text("TOKEN=example\n")
    (wt / "node_modules").mkdir()
    (project.clone / ".git" / "info" / "exclude").write_text("local/\n")
    (wt / "local").mkdir()
    (wt / "local" / "link").symlink_to("../notes.txt")
    age(wt)
    proc = wt_af(project, "reap", "--apply", "--reap-dirty")
    assert proc.returncode == 0 and not wt.exists(), proc.stdout + proc.stderr
    pinned = git(project.clone, "for-each-ref", "--format=%(objectname)", "refs/rescue/")
    assert pinned == head
    proc = wt_af(project, "restore", "feature")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (wt / "notes.txt").read_text() == "only copy\n"
    assert (wt / ".env").read_text() == "TOKEN=example\n"
    assert os.readlink(wt / "local" / "link") == "../notes.txt"


def test_restore_ignores_backups_of_other_repositories(project: Project, tmp_path: Path) -> None:
    (tmp_path / "other").mkdir()
    other = Project(tmp_path / "other")
    wt = project.worktree("work", branch="feature")
    (wt / ".env").write_text("TOKEN=example\n")
    age(wt)
    assert wt_af(project, "reap", "--apply").returncode == 0 and not wt.exists()
    git(other.clone, "branch", "feature")
    proc = subprocess.run(
        [str(WT_AF), "restore", "feature", "--repo", str(other.clone),
         "--backup-root", str(project.base / "backups")],
        capture_output=True, text=True, timeout=300)
    assert proc.returncode == 1 and "no backup" in proc.stderr, proc.stdout + proc.stderr
    assert not wt.exists()


def test_modified_tracked_file_in_a_build_directory_is_work(project: Project) -> None:
    (project.clone / "build").mkdir()
    project.commit(project.clone, "build/script")
    git(project.clone, "push", "-q", "origin", "main")
    git(project.clone, "fetch", "-q", "origin")
    wt = project.worktree("tracked-build", branch="tracked-build")
    (wt / "build" / "script").write_text("edited\n")
    age(wt)
    proc = wt_af(project, "reap", "--apply")
    assert wt.exists() and "KEEP dirty" in proc.stdout, proc.stdout + proc.stderr


def test_nested_repository_is_never_force_removed(project: Project) -> None:
    wt = project.worktree("nested", branch="nested")
    subprocess.run(["git", "init", "-q", str(wt / "inner")], check=True)
    (wt / "inner" / "file").write_text("only copy\n")
    age(wt)
    proc = wt_af(project, "reap", "--apply", "--reap-dirty")
    assert proc.returncode == 1 and (wt / "inner" / "file").exists(), proc.stdout + proc.stderr


def test_new_worktree_without_files_is_not_stale(project: Project) -> None:
    git(project.clone, "checkout", "-q", "--orphan", "empty")
    git(project.clone, "rm", "-qrf", ".")
    git(project.clone, "commit", "-qm", "empty", "--allow-empty")
    git(project.clone, "push", "-q", "origin", "empty")
    git(project.clone, "checkout", "-q", "main")
    wt = project.base / "code" / "bare-tree"
    git(project.clone, "worktree", "add", "-q", str(wt), "empty")
    proc = wt_af(project, "reap", "--apply")
    assert wt.exists() and "KEEP active" in proc.stdout, proc.stdout + proc.stderr


def test_keep_marker_stops_the_reaper(project: Project) -> None:
    wt = project.worktree("mine", branch="mine")
    subprocess.run([str(WT_AF), "keep", str(wt)], check=True, capture_output=True)
    age(wt)
    proc = wt_af(project, "reap", "--apply", "--reap-dirty")
    assert wt.exists() and "keep marker" in proc.stdout, proc.stdout + proc.stderr


def test_register_and_status(project: Project) -> None:
    project.worktree("one", branch="one")
    proc = wt_af(project, "register")
    assert proc.returncode == 0, proc.stderr
    registry = json.loads((project.clone / ".git" / "worktree-tools-af-registry.json").read_text())
    assert [row["branch"] for row in registry["worktrees"]] == ["main", "one"]
    proc = wt_af(project, "status")
    assert "KEEP: active" in proc.stdout, proc.stdout + proc.stderr


def test_guard_cap_and_floor(project: Project) -> None:
    project.worktree("one")
    assert wt_af(project, "guard", "--floor-gb", "0").returncode == 0
    assert "cap reached" in wt_af(project, "guard", "--cap", "1", "--floor-gb", "0").stderr
    assert "disk floor" in wt_af(project, "guard", "--floor-gb", "1000000000").stderr


@pytest.mark.parametrize("text", ["[reap]\ncapp = 3\n", "[reap]\ncap = -1\n", "[other]\n", "not toml ["])
def test_bad_config_is_refused(tmp_path: Path, text: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text(text)
    with pytest.raises(config.ConfigError):
        config.load(path)


def test_example_config_loads() -> None:
    loaded = config.load(WT_AF.parent / "config.example.toml")
    assert loaded.cap == 30 and loaded.push is False


def test_named_config_must_exist(tmp_path: Path) -> None:
    with pytest.raises(config.ConfigError):
        config.load(tmp_path / "absent.toml")


def test_locked_worktree_is_kept(project: Project) -> None:
    wt = project.worktree("locked", branch="locked")
    git(project.clone, "worktree", "lock", str(wt))
    age(wt)
    proc = wt_af(project, "reap", "--apply", "--reap-dirty")
    assert proc.returncode == 0 and wt.exists(), proc.stdout + proc.stderr
    assert "KEEP keep marker" in proc.stdout


def test_submodule_clone_is_never_force_removed(project: Project, tmp_path: Path) -> None:
    (tmp_path / "lib").mkdir()
    library = Project(tmp_path / "lib")
    wt = project.worktree("with-sub", branch="with-sub")
    git(wt, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(library.origin), "sub")
    project.commit(wt / "sub", "local")
    git(wt, "add", ".")
    git(wt, "commit", "-qm", "add submodule", old=True)
    git(wt, "push", "-q", "origin", "with-sub")
    (wt / ".env").write_text("TOKEN=example\n")   # gives the reaper a backup, the old route to --force
    age(wt)
    proc = wt_af(project, "reap", "--apply")
    assert wt.exists() and "KEEP holds submodule clones" in proc.stdout, proc.stdout + proc.stderr


def test_worktree_holding_another_is_kept(project: Project) -> None:
    outer = project.worktree("outer", branch="outer")
    (project.clone / ".git" / "info" / "exclude").write_text("inner/\n")
    inner = outer / "inner"
    git(project.clone, "worktree", "add", "-q", "-b", "inner", str(inner), "origin/main")
    (inner / "notes.txt").write_text("only copy\n")
    age(inner)
    age(outer)
    proc = wt_af(project, "reap", "--apply")
    assert (inner / "notes.txt").exists(), proc.stdout + proc.stderr
    assert "KEEP holds another worktree" in proc.stdout


def test_failing_lsof_is_unknown_not_idle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    exe = tmp_path / "bin" / "lsof"
    exe.parent.mkdir()
    exe.write_text("#!/bin/sh\necho 'lsof: cannot run' >&2\nexit 1\n")
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{exe.parent}{os.pathsep}{os.environ['PATH']}")
    (tmp_path / "wt").mkdir()
    liveness, detail = census._liveness(tmp_path / "wt", census.SELF_MARKER)
    assert liveness == "unknown", detail
