"""Rescue refs: pin a worktree's local-only commits before the reaper removes it.

A removal can orphan work when HEAD holds commits no remote has: a detached HEAD
has no branch, and a later branch cleanup can drop either. So the reaper first
writes, in the repository's common git dir,

    refs/rescue/<tool>/<branch or detached-<sha12>>-<YYYYmmddTHHMMSSZ>

reads it back, and refuses the removal when that fails. gitleaks, when installed,
scans exactly the rescued commits; a finding also refuses the removal. Pushing
the ref to origin is opt-in and happens only after gitleaks passes and no rescued
blob is over the size cap.

`expire` deletes rescue refs by the UTC stamp in their name, not the commit date.
Stdlib only and runnable as a plain script, so the sweep can call it.
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

RESCUE_NS = "refs/rescue"
EXPIRY_DAYS = 7
BLOB_CAP_BYTES = 5 * 1024 * 1024
STAMP_FMT = "%Y%m%dT%H%M%SZ"
STAMP_RE = re.compile(r"-(\d{8}T\d{6}Z)$")
GITLEAKS_LEAK_EXIT = 77      # passed as --exit-code so a finding is distinct from an error
GIT_TIMEOUT_S = 120
REMOTE_ENV = {
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o ConnectTimeout=20",
}


def _git(cwd: Path, *args: str, remote: bool = False) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, **REMOTE_ENV} if remote else None
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                          check=False, env=env, stdin=subprocess.DEVNULL, timeout=GIT_TIMEOUT_S)


def utc_stamp(now: dt.datetime | None = None) -> str:
    return (now or dt.datetime.now(dt.UTC)).astimezone(dt.UTC).strftime(STAMP_FMT)


def tool_for_path(path: Path) -> str:
    """Which coding agent's directory a worktree lives in, used to group refs."""
    parts = Path(path).parts
    for tool in ("grok", "codex", "cursor", "claude"):
        if f".{tool}" in parts:
            return tool
    return "other"


@dataclasses.dataclass
class Rescue:
    """What a rescue attempt established. `ok` is what the reaper gates on."""

    worktree: str
    tool: str
    head: str = ""
    local_only: int = 0
    ref: str = ""
    written: bool = False
    gitleaks: str = "UNKNOWN"           # PASS | FAIL | UNKNOWN
    gitleaks_detail: str = ""
    over_cap: list[str] = dataclasses.field(default_factory=list)
    pushed: str = "no"                  # yes | no | skipped:<why> | failed:<why>
    error: str = ""

    @property
    def ok(self) -> bool:
        """Removal may proceed: nothing to rescue, or the ref is written and no secret was found."""
        if self.error:
            return False
        if self.local_only == 0:
            return True
        return self.written and self.gitleaks != "FAIL"

    def as_dict(self) -> dict:
        return {**dataclasses.asdict(self), "ok": self.ok}


def _local_only(worktree: Path, head: str) -> int:
    proc = _git(worktree, "rev-list", "--count", head, "--not", "--remotes")
    out = proc.stdout.strip()
    if proc.returncode != 0 or not out.isdigit():
        raise RuntimeError(f"rev-list --count failed: {proc.stderr.strip() or out!r}")
    return int(out)


def _ref_name(tool: str, branch: str | None, head: str, stamp: str) -> str:
    label = branch or f"detached-{head[:12]}"
    safe_tool = re.sub(r"[^A-Za-z0-9._-]", "-", tool) or "other"
    return f"{RESCUE_NS}/{safe_tool}/{label}-{stamp}"


def _blobs_over_cap(worktree: Path, head: str, cap: int) -> list[str]:
    objs = _git(worktree, "rev-list", "--objects", head, "--not", "--remotes")
    if objs.returncode != 0:
        raise RuntimeError(f"rev-list --objects failed: {objs.stderr.strip()}")
    names: dict[str, str] = {}
    for line in objs.stdout.splitlines():
        sha, _, name = line.partition(" ")
        if sha:
            names[sha] = name
    if not names:
        return []
    proc = subprocess.run(["git", "-C", str(worktree), "cat-file",
                           "--batch-check=%(objectname) %(objecttype) %(objectsize)"],
                          input="\n".join(names) + "\n", capture_output=True, text=True,
                          check=False, timeout=GIT_TIMEOUT_S)
    if proc.returncode != 0:
        raise RuntimeError(f"cat-file --batch-check failed: {proc.stderr.strip()}")
    over = []
    for line in proc.stdout.splitlines():
        fields = line.split()
        if len(fields) == 3 and fields[1] == "blob" and int(fields[2]) > cap:
            over.append(f"{names.get(fields[0]) or fields[0]} ({int(fields[2])} B)")
    return sorted(over)


def _gitleaks(worktree: Path, head: str) -> tuple[str, str]:
    """PASS only on a clean exit that scanned commits; a finding is FAIL; anything else UNKNOWN."""
    exe = shutil.which("gitleaks")
    if exe is None:
        return "UNKNOWN", "gitleaks not on PATH"
    try:
        proc = subprocess.run(
            [exe, "git", "--no-banner", "--redact", "--exit-code", str(GITLEAKS_LEAK_EXIT),
             f"--log-opts={head} --not --remotes", str(worktree)],
            capture_output=True, text=True, check=False, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "UNKNOWN", f"gitleaks did not run: {exc}"
    out = (proc.stdout + proc.stderr).strip()
    if proc.returncode == GITLEAKS_LEAK_EXIT:
        return "FAIL", "gitleaks reported findings in the rescued commits"
    if proc.returncode != 0:
        return "UNKNOWN", f"gitleaks exit {proc.returncode}: {out[-200:]}"
    scanned = re.search(r"(\d+) commits? scanned", out)
    if scanned and int(scanned.group(1)) == 0:
        return "UNKNOWN", "gitleaks exited 0 but scanned 0 commits"
    return "PASS", scanned.group(0) if scanned else "exit 0"


def _push(worktree: Path, ref: str, head: str) -> str:
    if _git(worktree, "remote", "get-url", "origin").returncode != 0:
        return "skipped:no origin remote"
    push = _git(worktree, "push", "--quiet", "origin", f"{ref}:{ref}", remote=True)
    if push.returncode != 0:
        return f"failed:{(push.stderr.strip().splitlines() or ['push refused'])[-1][:160]}"
    back = _git(worktree, "ls-remote", "origin", ref, remote=True)
    if back.returncode != 0 or back.stdout.split()[:1] != [head]:
        return "failed:ls-remote read-back did not return the rescued SHA"
    return "yes"


def write_rescue(worktree: Path, *, tool: str | None = None, push: bool = False,
                 cap: int = BLOB_CAP_BYTES, now: dt.datetime | None = None) -> Rescue:
    """Pin `worktree`'s HEAD under refs/rescue/ when it holds commits on no remote."""
    worktree = Path(worktree)
    result = Rescue(worktree=str(worktree), tool=tool or tool_for_path(worktree))
    try:
        head = _git(worktree, "rev-parse", "--verify", "HEAD^{commit}")
        if head.returncode != 0:
            raise RuntimeError(f"rev-parse HEAD failed: {head.stderr.strip()}")
        result.head = head.stdout.strip()
        result.local_only = _local_only(worktree, result.head)
        if result.local_only == 0:
            result.pushed = "skipped:nothing local-only"
            return result
        branch_proc = _git(worktree, "symbolic-ref", "-q", "--short", "HEAD")
        branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else None
        ref = _ref_name(result.tool, branch, result.head, utc_stamp(now))
        if _git(worktree, "check-ref-format", ref).returncode != 0:
            ref = _ref_name(result.tool, None, result.head, utc_stamp(now))
        result.ref = ref
        # Create-only (empty old value): never overwrite another rescue.
        made = _git(worktree, "update-ref", "-m", "rescue before reap", ref, result.head, "")
        if made.returncode != 0:
            raise RuntimeError(f"update-ref {ref} failed: {made.stderr.strip()}")
        back = _git(worktree, "rev-parse", "--verify", f"{ref}^{{commit}}")
        if back.returncode != 0 or back.stdout.strip() != result.head:
            raise RuntimeError(f"read-back of {ref} did not return {result.head}")
        result.written = True
        result.gitleaks, result.gitleaks_detail = _gitleaks(worktree, result.head)
        result.over_cap = _blobs_over_cap(worktree, result.head, cap)
        if not push:
            result.pushed = "skipped:push is off"
        elif result.gitleaks != "PASS":
            result.pushed = f"skipped:gitleaks {result.gitleaks}"
        elif result.over_cap:
            result.pushed = f"skipped:{len(result.over_cap)} blob(s) over {cap} B"
        else:
            result.pushed = _push(worktree, ref, result.head)
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        result.error = str(exc)
    return result


def list_rescues(git_dir: Path) -> list[tuple[str, str]]:
    proc = subprocess.run(["git", f"--git-dir={git_dir}", "for-each-ref",
                           "--format=%(refname) %(objectname)", RESCUE_NS + "/"],
                          capture_output=True, text=True, check=False, timeout=GIT_TIMEOUT_S)
    if proc.returncode != 0:
        raise RuntimeError(f"for-each-ref failed: {proc.stderr.strip()}")
    return [tuple(line.split(" ", 1)) for line in proc.stdout.splitlines() if line]  # type: ignore[misc]


def _stamp_of(ref: str) -> dt.datetime | None:
    match = STAMP_RE.search(ref)
    if not match:
        return None
    try:
        return dt.datetime.strptime(match.group(1), STAMP_FMT).replace(tzinfo=dt.UTC)
    except ValueError:
        return None


def expire(git_dir: Path, *, days: int = EXPIRY_DAYS, remote: bool = False,
           now: dt.datetime | None = None) -> dict:
    """Delete rescue refs older than `days` (0 deletes none); keep and report unstamped ones."""
    summary: dict = {"expired": [], "kept": 0, "unknown": [], "remote": "not asked"}
    if days <= 0:
        summary["kept"] = len(list_rescues(git_dir))
        return summary
    cutoff = (now or dt.datetime.now(dt.UTC)) - dt.timedelta(days=days)
    for ref, sha in list_rescues(git_dir):
        stamp = _stamp_of(ref)
        if stamp is None:
            summary["unknown"].append(f"{ref}: no parsable UTC stamp, kept")
            continue
        if stamp >= cutoff:
            summary["kept"] += 1
            continue
        gone = subprocess.run(["git", f"--git-dir={git_dir}", "update-ref", "-d", ref, sha],
                              capture_output=True, text=True, check=False, timeout=GIT_TIMEOUT_S)
        if gone.returncode != 0:
            summary["unknown"].append(f"{ref}: delete failed: {gone.stderr.strip()}")
        else:
            summary["expired"].append(ref)
    if remote:
        summary["remote"] = _expire_remote(git_dir, cutoff)
    return summary


def _expire_remote(git_dir: Path, cutoff: dt.datetime) -> str:
    env = {**os.environ, **REMOTE_ENV}
    base = ["git", f"--git-dir={git_dir}"]

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([*base, *args], capture_output=True, text=True, check=False,
                              env=env, stdin=subprocess.DEVNULL, timeout=GIT_TIMEOUT_S)

    if run("remote", "get-url", "origin").returncode != 0:
        return "skipped:no origin remote"
    listed = run("ls-remote", "origin", RESCUE_NS + "/*")
    if listed.returncode != 0:
        return f"UNKNOWN:ls-remote failed: {listed.stderr.strip()[:160]}"
    stale = [line.split()[1] for line in listed.stdout.splitlines()
             if len(line.split()) == 2 and (s := _stamp_of(line.split()[1])) and s < cutoff]
    if not stale:
        return "ok:0 deleted"
    pushed = run("push", "--quiet", "origin", *[f":{ref}" for ref in stale])
    if pushed.returncode != 0:
        return f"failed:{pushed.stderr.strip()[:160]}"
    return f"ok:{len(stale)} deleted"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="wt-af rescue", description="rescue refs")
    sub = parser.add_subparsers(dest="command", required=True)
    write = sub.add_parser("write", help="pin a worktree's local-only commits")
    write.add_argument("--worktree", type=Path, required=True)
    write.add_argument("--tool", default=None)
    write.add_argument("--push", action="store_true", help="also push the ref to origin")
    lst = sub.add_parser("list", help="every rescue ref in a repo")
    lst.add_argument("--git-dir", type=Path, required=True)
    exp = sub.add_parser("expire", help="delete old rescue refs")
    exp.add_argument("--git-dir", type=Path, required=True)
    exp.add_argument("--days", type=int, default=EXPIRY_DAYS, help="0 deletes nothing")
    exp.add_argument("--remote", action="store_true", help="also delete expired refs on origin")
    args = parser.parse_args(argv)
    try:
        if args.command == "write":
            result = write_rescue(args.worktree, tool=args.tool, push=args.push)
            print(json.dumps(result.as_dict()))
            return 0 if result.ok else 1
        if args.command == "list":
            for ref, sha in list_rescues(args.git_dir):
                print(f"{sha}\t{ref}")
            return 0
        summary = expire(args.git_dir, days=args.days, remote=args.remote)
        print(json.dumps(summary))
        return 3 if summary["unknown"] or str(summary["remote"]).startswith(("UNKNOWN", "failed")) else 0
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        print(f"UNKNOWN: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
