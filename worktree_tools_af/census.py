"""Measure a repository's worktrees: what exists, how big, how idle, who is using it.

This module measures and never removes anything. Two readings are deliberately
conservative: the last-touch scan skips build output, so reinstalling
dependencies does not look like work, and liveness answers "unknown" rather than
"idle" whenever a probe fails.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
from collections.abc import Iterator
from pathlib import Path

_GITHUB_REMOTE_RE = re.compile(
    r"^(?:https://(?:[^@/]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"(?P<slug>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)

# Command lines holding this are this tool, not a user of a worktree.
SELF_MARKER = "worktree_tools_af.lifecycle"
# Git's own file watcher holds the worktree root open; it is not a user either.
FSMONITOR_MARKER = "fsmonitor--daemon"
KEEP_FILE = ".worktree-keep"
KEEP_CONFIG = "worktreeTools.keep"

# Build output: left out of the last-touch scan and of backups while untracked or ignored.
REGENERABLE: frozenset[str] = frozenset({
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache",
    ".ruff_cache", ".mypy_cache", ".grimp_cache", ".svelte-kit", "dist", "build",
    "target", ".turbo", ".vite", "playwright-report", "test-results", "htmlcov",
    ".coverage", ".DS_Store", ".pnpm-store",
})

# Every external call has a ceiling; a call that hits it is a failed measurement.
LSOF_TIMEOUT_S = 30
GIT_TIMEOUT_S = 60
DU_TIMEOUT_S = 120
PS_TIMEOUT_S = 30
LSOF_SNAPSHOT_TIMEOUT_S = 300
GH_TIMEOUT_S = 120


@dataclasses.dataclass(frozen=True)
class PullRequest:
    number: int
    state: str          # OPEN | MERGED | CLOSED | UNKNOWN
    detail: str = ""    # why the state is UNKNOWN

    @property
    def is_finished(self) -> bool:
        return self.state in {"MERGED", "CLOSED"}

    @property
    def is_unknown(self) -> bool:
        return self.state == "UNKNOWN"


@dataclasses.dataclass
class Worktree:
    path: Path
    branch: str | None
    head: str
    is_primary: bool
    exists: bool
    last_touch: float          # epoch seconds, 0.0 when nothing was scanned
    dirty_paths: list[str]     # changed tracked paths plus untracked, repo-relative
    kept_ignored: list[str]    # gitignored, present, not build output
    size_kb: int | None        # None when not measured
    pr: PullRequest | None
    liveness: str              # "idle" | "live" | "unknown"
    live_detail: str
    unpushed: int | None = None    # HEAD commits no remote-tracking ref holds
    unmeasured: str = ""           # non-empty: a measurement failed
    keep: str = ""                 # non-empty: the owner marked it to be kept
    submodules: bool = False       # holds submodule clones, which a forced removal would delete
    nested: bool = False           # another registered worktree lives inside it

    @property
    def age_hours(self) -> float:
        if not self.last_touch:
            return float("inf")
        return (dt.datetime.now(dt.UTC).timestamp() - self.last_touch) / 3600.0

    @property
    def has_work(self) -> bool:
        return bool(self.dirty_paths or self.kept_ignored)


def _is_regenerable(rel: str, prefixes: tuple[str, ...] = ()) -> bool:
    """Whether a worktree-relative path (file or directory) is build output."""
    stripped = rel.rstrip("/")
    for prefix in prefixes:
        base = prefix.rstrip("/")
        if stripped == base or stripped.startswith(base + "/"):
            return True
    return any(part in REGENERABLE or part.endswith(".egg-info") for part in Path(stripped).parts)


def _git(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False,
                          stdin=subprocess.DEVNULL, timeout=GIT_TIMEOUT_S)


def _git_ok(*args: str, cwd: Path) -> str:
    proc = _git(*args, cwd=cwd)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} in {cwd} failed: {proc.stderr.strip()}")
    return proc.stdout


def _primary_checkout(repo: Path) -> Path:
    """The non-linked checkout, i.e. the parent of the shared git common dir."""
    common = _git_ok("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=repo)
    return Path(common.strip()).parent


def _parse_worktree_list(repo: Path) -> list[tuple[Path, str | None, str]]:
    out = _git_ok("worktree", "list", "--porcelain", cwd=repo)
    entries: list[tuple[Path, str | None, str]] = []
    path: Path | None = None
    branch: str | None = None
    head = ""
    for line in [*out.splitlines(), ""]:
        if line.startswith("worktree "):
            path = Path(line[len("worktree "):])
            branch, head = None, ""
        elif line.startswith("HEAD "):
            head = line[len("HEAD "):]
        elif line.startswith("branch "):
            branch = line[len("branch "):].removeprefix("refs/heads/")
        elif line == "" and path is not None:
            entries.append((path, branch, head))
            path, branch, head = None, None, ""
    return entries


def _walk_paths(root: Path):
    """Every file and symlink under root, skipping build output. Symlinks are not followed."""
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    # `.git` is a file in a linked worktree, so names are checked for files too.
                    if entry.name in REGENERABLE:
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(Path(entry.path))
                    else:
                        yield entry
        except (PermissionError, FileNotFoundError, NotADirectoryError):
            continue


def _last_touch(root: Path) -> float:
    newest = 0.0
    for entry in _walk_paths(root):
        try:
            newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
        except (FileNotFoundError, PermissionError):
            continue
    # No file to read (an empty commit): the directory's own age, never "untouched forever".
    return newest or root.stat().st_mtime


def _size_kb(root: Path) -> int | None:
    """Disk use in KiB, or None when du cannot answer. Reported, never a reap input."""
    try:
        proc = subprocess.run(["du", "-sk", str(root)], capture_output=True, text=True,
                              check=False, timeout=DU_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    return int(proc.stdout.split()[0])


def _unpushed(worktree: Path) -> int:
    """Commits on HEAD that no remote-tracking ref holds (all of them when there is no remote)."""
    out = _git_ok("rev-list", "--count", "HEAD", "--not", "--remotes", cwd=worktree).strip()
    if not out.isdigit():
        raise RuntimeError(f"rev-list --count in {worktree} printed {out!r}, not a count")
    return int(out)


def _dirty_paths(worktree: Path, prefixes: tuple[str, ...] = ()) -> list[str]:
    """Every changed tracked path (deletions included) plus untracked files that are not build output."""
    out = _git_ok("status", "--porcelain=v1", "-uall", "--ignore-submodules=none", "-z", cwd=worktree)
    fields = [f for f in out.split("\0") if f]
    paths: set[str] = set()
    index = 0
    while index < len(fields):
        status, name = fields[index][:2], fields[index][3:]
        index += 1
        if ("R" in status or "C" in status) and index < len(fields):
            paths.add(fields[index])      # the next NUL field is the source path
            index += 1
        if status == "??" and _is_regenerable(name, prefixes):
            continue
        paths.add(name)
    return sorted(paths)


def _kept_ignored(worktree: Path, prefixes: tuple[str, ...] = ()) -> list[str]:
    """Gitignored files that are present and are not build output (a `.env`, notes, fixtures)."""
    out = _git_ok("ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z",
                  cwd=worktree)
    kept: list[str] = []
    for raw in out.split("\0"):
        rel = raw.rstrip("/")
        if not rel or _is_regenerable(rel, prefixes):
            continue
        target = worktree / rel
        if target.is_dir() and not target.is_symlink():
            kept.extend(str(Path(e.path).relative_to(worktree)) for e in _walk_paths(target))
        elif target.exists() or target.is_symlink():
            kept.append(rel)
    return sorted(set(kept))


def _keep_marker(worktree: Path) -> str:
    """Why the owner wants this worktree left alone, or "" when they have not said so."""
    if (worktree / KEEP_FILE).exists():
        return KEEP_FILE
    gitdir = _git_ok("rev-parse", "--absolute-git-dir", cwd=worktree).strip()
    if (Path(gitdir) / "locked").exists():
        return "git worktree lock"
    proc = _git("config", "--type=bool", "--get", "extensions.worktreeConfig", cwd=worktree)
    if proc.returncode not in (0, 1):
        raise RuntimeError(f"git config failed: {proc.stderr.strip()}")
    if proc.stdout.strip() == "true":
        proc = _git("config", "--worktree", "--type=bool", "--get", KEEP_CONFIG, cwd=worktree)
        if proc.returncode not in (0, 1):
            raise RuntimeError(f"git config {KEEP_CONFIG} failed: {proc.stderr.strip()}")
        if proc.stdout.strip() == "true":
            return f"git config {KEEP_CONFIG}"
    return ""


def _has_submodule_clones(worktree: Path) -> bool:
    """Whether any submodule repository lives in this worktree or its git dir."""
    gitdir = _git_ok("rev-parse", "--absolute-git-dir", cwd=worktree).strip()
    if (Path(gitdir) / "modules").is_dir():
        return True
    staged = _git_ok("ls-files", "--stage", "-z", cwd=worktree).split("\0")
    return any((worktree / row.split("\t", 1)[1] / ".git").exists()
               for row in staged if row.startswith("160000 "))


def _real_users(pids: list[str], self_marker: str) -> list[str]:
    """Drop this process, its parent, git's fsmonitor daemon, and dead pids."""
    own = {str(os.getpid()), str(os.getppid())}
    users: list[str] = []
    for pid in pids:
        if pid in own:
            continue
        command = subprocess.run(["ps", "-ww", "-o", "command=", "-p", pid],
                                 capture_output=True, text=True, check=False).stdout.strip()
        if not command or FSMONITOR_MARKER in command:
            continue
        if self_marker and self_marker in command:
            continue
        users.append(pid)
    return users


def _liveness(worktree: Path, self_marker: str) -> tuple[str, str]:
    """Is any process using this worktree? A probe that cannot answer returns "unknown"."""
    for tool in ("pgrep", "lsof"):
        if shutil.which(tool) is None:
            return "unknown", f"{tool} not installed"
    try:
        pgrep = subprocess.run(["pgrep", "-f", re.escape(str(worktree))], capture_output=True,
                               text=True, check=False, timeout=PS_TIMEOUT_S)
        if pgrep.returncode > 1:
            return "unknown", f"pgrep exited {pgrep.returncode}"
        pids = _real_users(pgrep.stdout.split(), self_marker)
        if pids:
            return "live", f"pgrep pids {','.join(pids)}"
        lsof = subprocess.run(["lsof", "-w", "-n", "-P", "-t", "+D", str(worktree)], capture_output=True,
                              text=True, check=False, timeout=LSOF_TIMEOUT_S)
    except subprocess.TimeoutExpired as exc:
        return "unknown", f"liveness probe timed out: {exc.cmd[0]}"
    # lsof exits 1 when nothing is open, so only a complaint or another status marks a failure.
    if lsof.returncode not in (0, 1) or (
            lsof.returncode == 1 and not lsof.stdout.strip() and lsof.stderr.strip()):
        return "unknown", f"lsof exited {lsof.returncode}: {lsof.stderr.strip()[:120]}"
    open_pids = _real_users(lsof.stdout.split(), self_marker)
    if open_pids:
        return "live", f"lsof pids {','.join(open_pids)}"
    return "idle", ""


def _open_files() -> dict[str, list[str]]:
    """pid -> every path it holds open, from one system-wide `lsof -F pn`."""
    proc = subprocess.run(["lsof", "-w", "-n", "-P", "-F", "pn"], capture_output=True, text=True,
                          check=False, stdin=subprocess.DEVNULL, timeout=LSOF_SNAPSHOT_TIMEOUT_S)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError(f"lsof -F pn exited {proc.returncode} "
                           f"({proc.stderr.strip()[:120] or 'no output'})")
    files: dict[str, list[str]] = {}
    pid = ""
    for line in proc.stdout.splitlines():
        if line.startswith("p"):
            pid = line[1:]
            files.setdefault(pid, [])
        elif line.startswith("n/") and pid:
            files[pid].append(line[1:])
    return files


def _process_table() -> dict[str, str]:
    """pid -> full command line, from one `ps`."""
    proc = subprocess.run(["ps", "-A", "-ww", "-o", "pid=", "-o", "args="], capture_output=True,
                          text=True, check=False, stdin=subprocess.DEVNULL, timeout=PS_TIMEOUT_S)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError(f"ps -A exited {proc.returncode} "
                           f"({proc.stderr.strip()[:120] or 'no output'})")
    table: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        pid, _, command = line.strip().partition(" ")
        if pid.isdigit():
            table[pid] = command.strip()
    return table


def _ancestors(path: str) -> Iterator[str]:
    current = path
    while current and current != "/":
        yield current
        current = current[:current.rfind("/")]


def liveness_snapshot(paths: list[Path], self_marker: str) -> dict[Path, tuple[str, str]]:
    """Liveness for a whole worktree set from one lsof and one ps.

    lsof runs before ps, so every pid lsof saw is either in the table or gone.
    If either fails, every worktree is "unknown".
    """
    if not paths:
        return {}
    try:
        if shutil.which("lsof") is None:
            raise RuntimeError("lsof not installed")
        open_files = _open_files()
        commands = _process_table()
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        reason = f"liveness snapshot failed: {exc}"
        return {path: ("unknown", reason) for path in paths}

    own = {str(os.getpid()), str(os.getppid())}
    users = {pid: command for pid, command in commands.items()
             if pid not in own and FSMONITOR_MARKER not in command
             and not (self_marker and self_marker in command)}
    keys: dict[str, Path] = {}
    for path in paths:
        keys[str(path)] = path
        keys[str(path.resolve())] = path
    argv_pids: dict[Path, set[str]] = {path: set() for path in paths}
    file_pids: dict[Path, set[str]] = {path: set() for path in paths}
    for pid, command in users.items():
        for key, path in keys.items():
            if key in command:
                argv_pids[path].add(pid)
    for pid, names in open_files.items():
        if pid not in users:
            continue
        for name in names:
            for ancestor in _ancestors(name):
                if ancestor in keys:
                    file_pids[keys[ancestor]].add(pid)

    result: dict[Path, tuple[str, str]] = {}
    for path in paths:
        if argv_pids[path]:
            result[path] = ("live", f"argv pids {','.join(sorted(argv_pids[path]))}")
        elif file_pids[path]:
            result[path] = ("live", f"lsof pids {','.join(sorted(file_pids[path]))}")
        else:
            result[path] = ("idle", "")
    return result


def repo_slug(repo: Path) -> str:
    """`owner/name` of the GitHub `origin` remote. Never a guess."""
    proc = _git("remote", "get-url", "origin", cwd=repo)
    url = proc.stdout.strip()
    if proc.returncode != 0 or not url:
        raise RuntimeError(f"cannot read PR state: {repo} has no 'origin' remote; "
                           "re-run with --no-github")
    match = _GITHUB_REMOTE_RE.match(url)
    if match is None:
        raise RuntimeError(f"cannot read PR state: origin of {repo} is not a github.com remote; "
                           "re-run with --no-github")
    return match.group("slug")


def _gh_api(*args: str) -> str:
    """One REST `gh api` call, or a RuntimeError saying why there was no answer."""
    try:
        proc = subprocess.run(["gh", "api", *args], capture_output=True, text=True, check=False,
                              stdin=subprocess.DEVNULL, timeout=GH_TIMEOUT_S)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"gh api timed out after {GH_TIMEOUT_S}s") from exc
    if proc.returncode != 0:
        raise RuntimeError(f"gh api exited {proc.returncode}: "
                           f"{(proc.stderr.strip() or proc.stdout.strip())[:160]}")
    return proc.stdout


@dataclasses.dataclass
class PrIndex:
    """Which pull request a worktree belongs to.

    Open PRs keep a worktree, so all of them are read and matched by branch name
    and by head SHA. Merged or closed state is asked per stale branch. `error`
    means the open list could not be read, so every answer is UNKNOWN.
    """

    enabled: bool
    slug: str = ""
    by_branch: dict[str, PullRequest] = dataclasses.field(default_factory=dict)
    by_head: dict[str, PullRequest] = dataclasses.field(default_factory=dict)
    error: str = ""

    def open_for(self, branch: str | None, head: str) -> PullRequest | None:
        if not self.enabled:
            return None
        if self.error:
            return PullRequest(0, "UNKNOWN", self.error)
        return self.by_branch.get(branch or "") or self.by_head.get(head)

    def finished_for(self, branch: str) -> PullRequest | None:
        """The newest closed PR from `branch`; None when it never had one."""
        if not self.enabled:
            return None
        if self.error:
            return PullRequest(0, "UNKNOWN", self.error)
        owner = self.slug.split("/")[0]
        head = urllib.parse.quote(f"{owner}:{branch}", safe=":")
        try:
            out = _gh_api(f"repos/{self.slug}/pulls?state=closed&per_page=1&head={head}",
                          "--jq", '.[0] | if . == null then "none" '
                                  'else "\\(.number) \\(.merged_at != null)" end').strip()
        except RuntimeError as exc:
            return PullRequest(0, "UNKNOWN", str(exc))
        if out == "none":
            return None
        number, _, merged = out.partition(" ")
        if not number.isdigit() or merged not in {"true", "false"}:
            return PullRequest(0, "UNKNOWN", f"unparseable PR lookup: {out[:80]!r}")
        return PullRequest(int(number), "MERGED" if merged == "true" else "CLOSED")


def _pr_index(use_github: bool, repo: Path) -> PrIndex:
    if not use_github:
        return PrIndex(enabled=False)
    slug = repo_slug(repo)
    if shutil.which("gh") is None:
        raise RuntimeError("gh is not installed; re-run with --no-github to skip PR state")
    index = PrIndex(enabled=True, slug=slug)
    try:
        out = _gh_api("--paginate", f"repos/{slug}/pulls?state=open&per_page=100",
                      "--jq", '.[] | "\\(.number) \\(.head.sha) \\(.head.ref)"')
    except RuntimeError as exc:
        index.error = f"open-PR list unreadable: {exc}"
        return index
    for line in out.splitlines():
        number, sha, ref = (line.split(" ", 2) + ["", ""])[:3]
        if not number.isdigit() or not sha:
            index.error = f"open-PR list has an unparseable row: {line[:80]!r}"
            return index
        pull = PullRequest(int(number), "OPEN")
        index.by_head[sha] = pull
        if ref and (ref not in index.by_branch or pull.number > index.by_branch[ref].number):
            index.by_branch[ref] = pull
    return index


def _progress(message: str) -> None:
    print(f"[census] {message}", file=sys.stderr, flush=True)


def recheck(worktree: Path, prefixes: tuple[str, ...] = ()) -> tuple[str, str, list[str]]:
    """Fresh liveness and file read, taken immediately before a removal."""
    liveness, detail = _liveness(worktree, SELF_MARKER)
    paths = sorted(set(_dirty_paths(worktree, prefixes)) | set(_kept_ignored(worktree, prefixes)))
    return liveness, detail, paths


def _own_size_kb(path: Path, children: list[Path]) -> int | None:
    """This worktree's size minus any worktree nested inside it."""
    sizes = [_size_kb(path), *(_size_kb(child) for child in children)]
    if any(size is None for size in sizes):
        return None
    return sizes[0] - sum(sizes[1:])


def _measure(path: Path, branch: str | None, head: str, *, is_primary: bool,
             liveness: tuple[str, str], prs: PrIndex, size_kb: int | None,
             prefixes: tuple[str, ...], nested: bool) -> Worktree:
    """Every per-worktree reading; any failed call makes the whole row UNKNOWN."""
    try:
        return Worktree(
            path=path, branch=branch, head=head, is_primary=is_primary, exists=True,
            last_touch=_last_touch(path),
            dirty_paths=_dirty_paths(path, prefixes),
            kept_ignored=_kept_ignored(path, prefixes),
            size_kb=size_kb, pr=prs.open_for(branch, head),
            liveness=liveness[0], live_detail=liveness[1],
            unpushed=_unpushed(path), keep=_keep_marker(path),
            submodules=_has_submodule_clones(path), nested=nested,
        )
    except (RuntimeError, subprocess.TimeoutExpired, OSError) as exc:
        return Worktree(
            path=path, branch=branch, head=head, is_primary=is_primary, exists=True,
            last_touch=0.0, dirty_paths=[], kept_ignored=[], size_kb=size_kb,
            pr=None, liveness=liveness[0], live_detail=liveness[1],
            unmeasured=f"{type(exc).__name__}: {str(exc)[:160]}",
        )


def collect(repo: Path, *, use_github: bool, with_size: bool, stale_hours: float,
            prefixes: tuple[str, ...] = ()) -> list[Worktree]:
    """Measure every worktree of `repo`, with progress on stderr."""
    started = time.monotonic()
    primary = _primary_checkout(repo)
    entries = _parse_worktree_list(repo)
    _progress(f"{len(entries)} worktree(s) listed")
    prs = _pr_index(use_github, repo)
    _progress(f"open PRs: {len(prs.by_head)} read" if prs.enabled and not prs.error
              else f"open PRs: {prs.error or 'skipped'}")
    nested: dict[Path, list[Path]] = {p: [] for p, _, _ in entries}
    for path, _, _ in entries:
        for other, children in nested.items():
            if other != path and str(path).startswith(str(other) + os.sep):
                children.append(path)

    linked = [p for p, _, _ in entries if p.is_dir() and p.resolve() != primary.resolve()]
    live = liveness_snapshot(linked, SELF_MARKER)

    worktrees: list[Worktree] = []
    for number, (path, branch, head) in enumerate(entries, 1):
        is_primary = path.resolve() == primary.resolve()
        if not path.is_dir():
            worktrees.append(Worktree(
                path=path, branch=branch, head=head, is_primary=is_primary, exists=False,
                last_touch=0.0, dirty_paths=[], kept_ignored=[], size_kb=0,
                pr=prs.open_for(branch, head), liveness="idle", live_detail="",
            ))
            continue
        size = _own_size_kb(path, nested[path]) if with_size else None
        worktrees.append(_measure(
            path, branch, head, is_primary=is_primary,
            liveness=("idle", "") if is_primary else live[path], prs=prs, size_kb=size,
            prefixes=prefixes, nested=any(child.is_dir() for child in nested[path])))
        _progress(f"{number}/{len(entries)} {path}")

    candidates = [w for w in worktrees
                  if w.exists and not w.is_primary and not w.unmeasured and w.branch
                  and w.pr is None and w.age_hours >= stale_hours]
    for worktree in candidates:
        worktree.pr = prs.finished_for(worktree.branch or "")
    _progress(f"census done in {time.monotonic() - started:.1f}s")
    return worktrees
