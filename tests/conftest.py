"""Real git repositories in tmp dirs. All names and addresses are made up."""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WT_AF = ROOT / "wt-af"
OLD = int(time.time()) - 200 * 3600


def git(cwd: Path, *args: str, old: bool = False) -> str:
    env = dict(os.environ)
    if old:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = f"@{OLD} +0000"
    return subprocess.run(["git", "-C", str(cwd), *args], env=env, check=True,
                          capture_output=True, text=True).stdout.strip()


def age(wt: Path) -> None:
    """Backdate everything either tool reads as a last touch."""
    gitdir = Path(git(wt, "rev-parse", "--absolute-git-dir"))
    for path in [wt, *wt.rglob("*"), gitdir / "index", gitdir / "HEAD", gitdir / "logs" / "HEAD"]:
        if path.exists() or path.is_symlink():
            os.utime(path, (OLD, OLD), follow_symlinks=False)


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """No test reads the real home directory, git config or settings file."""
    home = tmp_path / "home"
    home.mkdir()
    values = {
        "HOME": str(home), "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Example Person", "GIT_AUTHOR_EMAIL": "person@example.com",
        "GIT_COMMITTER_NAME": "Example Person", "GIT_COMMITTER_EMAIL": "person@example.com",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("WORKTREE_TOOLS_AF_CONFIG", raising=False)
    return home


class Project:
    def __init__(self, base: Path) -> None:
        self.base = base
        self.origin = base / "origin.git"
        self.root = base / "code"
        self.clone = self.root / "sample"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.clone)], check=True,
                       capture_output=True)
        git(self.clone, "symbolic-ref", "HEAD", "refs/heads/main")
        (self.clone / "README").write_text("sample\n")
        (self.clone / ".gitignore").write_text("node_modules/\n.env\n")
        git(self.clone, "add", ".")
        git(self.clone, "commit", "-qm", "first", old=True)
        git(self.clone, "push", "-q", "origin", "main")

    def worktree(self, name: str, *, branch: str | None = None) -> Path:
        wt = self.root / name
        head = ["-b", branch] if branch else ["--detach"]
        git(self.clone, "worktree", "add", "-q", *head, str(wt), "origin/main")
        return wt

    def commit(self, wt: Path, name: str = "work") -> str:
        (wt / name).write_text("example\n")
        git(wt, "add", name)
        git(wt, "commit", "-qm", f"add {name}", old=True)
        return git(wt, "rev-parse", "HEAD")


@pytest.fixture
def project(tmp_path: Path) -> Project:
    return Project(tmp_path)
