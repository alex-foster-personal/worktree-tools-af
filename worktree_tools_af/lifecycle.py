"""Worktree registry, last-touch reaper and creation guard for one repository.

`register`, `status`, `reap --dry-run|--apply`, `restore`, `guard`; all take
`--repo <any checkout of the repo>`.

The reaper separates regenerable build output from work that exists nowhere
else. Uncommitted work and unpushed commits are KEEP unless --reap-dirty. Before
a removal it archives changed, untracked and ignored files that are not build
output, pins local-only commits under refs/rescue/, and re-checks that nothing is
using the worktree. It never runs `git stash`, `git reset` or `git add`.
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import hashlib
import json
import shlex
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

from worktree_tools_af import census
from worktree_tools_af import config as settings
from worktree_tools_af.census import (
    Worktree,
    _git,
    _git_ok,
    _parse_worktree_list,
    _primary_checkout,
    collect,
    recheck,
)
from worktree_tools_af.rescue import write_rescue

ARCHIVE_SUFFIX = ".tar.gz"
REGISTRY_NAME = "worktree-tools-af-registry.json"
REMOTE_PROBE_TIMEOUT_S = 10
RSYNC_TIMEOUT_S = 600


@dataclasses.dataclass(frozen=True)
class Verdict:
    action: str   # "KEEP" | "REAP"
    reason: str


def classify(worktree: Worktree, stale_hours: int, *, reap_dirty: bool = False) -> Verdict:
    """KEEP unless every guard is measured and passes.

    `reap_dirty` allows archive-then-reap for uncommitted and unpushed work only.
    """
    if worktree.is_primary:
        return Verdict("KEEP", "primary checkout")
    if not worktree.exists:
        return Verdict("KEEP", "path missing; run `git worktree prune`")
    if worktree.unmeasured:
        return Verdict("KEEP", f"UNKNOWN: measurement failed ({worktree.unmeasured})")
    if worktree.keep:
        return Verdict("KEEP", f"keep marker ({worktree.keep})")
    if worktree.submodules:
        return Verdict("KEEP", "holds submodule clones (not backed up)")
    if worktree.nested:
        return Verdict("KEEP", "holds another worktree")
    if worktree.liveness == "live":
        return Verdict("KEEP", f"live ({worktree.live_detail})")
    if worktree.liveness == "unknown":
        return Verdict("KEEP", f"liveness UNKNOWN ({worktree.live_detail})")
    if worktree.age_hours < stale_hours:
        return Verdict("KEEP", f"active ({worktree.age_hours:.0f}h < {stale_hours}h)")
    if worktree.pr is not None and worktree.pr.is_unknown:
        return Verdict("KEEP", f"PR state UNKNOWN ({worktree.pr.detail})")
    if worktree.pr is not None and not worktree.pr.is_finished:
        return Verdict("KEEP", f"pr-open (#{worktree.pr.number})")
    if not reap_dirty:
        if worktree.dirty_paths:
            return Verdict("KEEP", f"dirty ({len(worktree.dirty_paths)} uncommitted path(s))")
        if worktree.unpushed is None:
            return Verdict("KEEP", "unpushed commits UNKNOWN (not measured)")
        if worktree.unpushed:
            return Verdict("KEEP", f"unpushed ({worktree.unpushed} commit(s) on no remote branch)")
    pr_note = f"PR #{worktree.pr.number} {worktree.pr.state.lower()}" if worktree.pr else "no PR"
    return Verdict("REAP", f"stale {worktree.age_hours:.0f}h, {pr_note}")


def _present(root: Path, rel: str) -> bool:
    target = root / rel
    return target.exists() or target.is_symlink()


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _edited_since_backup(root: Path, digests: dict[str, str]) -> list[str]:
    """Archived paths whose bytes on disk no longer match the archive."""
    return sorted(rel for rel, digest in digests.items()
                  if not (root / rel).is_file() or _digest(root / rel) != digest)


def _common_dir(repo: Path) -> Path:
    common = _git_ok("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=repo)
    return Path(common.strip()).resolve()


def back_up(worktree: Worktree, paths: list[str], backup_root: Path, *,
            remote: str, remote_dir: str) -> dict:
    """Archive `paths`, check the archive lists them, and record their digests."""
    for rel in paths:
        if (worktree.path / rel).is_dir() and not (worktree.path / rel).is_symlink():
            raise RuntimeError(f"cannot archive directory {rel} (submodule or nested repository)")
    backup_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    label = (worktree.branch or worktree.head[:12] or "detached").replace("/", "--")
    name = f"{label}-{dt.datetime.now(dt.UTC).strftime('%Y%m%dT%H%M%S%fZ')}"
    compressed = backup_root / f"{name}{ARCHIVE_SUFFIX}"
    with tarfile.open(compressed, "x:gz") as tar:
        for rel in paths:
            tar.add(worktree.path / rel, arcname=rel, recursive=False)
    with tarfile.open(compressed, "r:gz") as tar:
        missing = sorted(set(paths) - {m.name for m in tar.getmembers()})
    if missing:
        compressed.unlink(missing_ok=True)
        raise RuntimeError(f"archive is missing {len(missing)} path(s), first: {missing[:3]}")
    manifest = {
        "repo": str(_common_dir(worktree.path)),
        "branch": worktree.branch,
        "head": worktree.head,
        "worktree": str(worktree.path),
        "archive": compressed.name,
        "created_utc": dt.datetime.now(dt.UTC).isoformat(),
        "paths": paths,
        "sha256": {rel: _digest(worktree.path / rel) for rel in paths if (worktree.path / rel).is_file()},
        "archive_bytes": compressed.stat().st_size,
    }
    manifest_path = backup_root / f"{name}.manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=1) + "\n")
    manifest["remote"] = _copy_off_machine([compressed, manifest_path], remote, remote_dir)
    return manifest


def _copy_off_machine(files: list[Path], remote: str, remote_dir: str) -> str:
    if not remote:
        return "skipped (no backup_remote)"
    try:
        probe = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={REMOTE_PROBE_TIMEOUT_S}",
             "--", remote, f"mkdir -p -- {shlex.quote(remote_dir)}"],
            capture_output=True, text=True, check=False, timeout=REMOTE_PROBE_TIMEOUT_S + 5)
        if probe.returncode != 0:
            return f"unreachable ({probe.stderr.strip()[:80] or 'no answer'}); local copy only"
        copy = subprocess.run(["rsync", "-a", "--", *map(str, files), f"{remote}:{remote_dir}/"],
                              capture_output=True, text=True, check=False, timeout=RSYNC_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"copy failed ({str(exc)[:80]}); local copy only"
    if copy.returncode != 0:
        return f"rsync failed ({copy.stderr.strip()[:80]}); local copy only"
    return f"{remote}:{remote_dir}/{files[0].name}"


def registry_path(repo: Path) -> Path:
    return _common_dir(repo) / REGISTRY_NAME


def write_registry(repo: Path, worktrees: list[Worktree], stale_hours: int) -> Path:
    target = registry_path(repo)
    previous: dict[str, dict] = {}
    if target.exists():
        previous = {e["path"]: e for e in json.loads(target.read_text())["worktrees"]}
    now = dt.datetime.now(dt.UTC).isoformat()
    rows = []
    for worktree in worktrees:
        key = str(worktree.path)
        rows.append({
            "path": key,
            "branch": worktree.branch,
            "pr": worktree.pr.number if worktree.pr else None,
            "pr_state": worktree.pr.state if worktree.pr else None,
            "first_seen": previous.get(key, {}).get("first_seen", now),
            "last_scan": now,
            "last_touch": worktree.last_touch,
            "size_kb": worktree.size_kb,
            "dirty": len(worktree.dirty_paths),
            "kept_ignored": len(worktree.kept_ignored),
            "verdict": dataclasses.asdict(classify(worktree, stale_hours)),
        })
    target.write_text(json.dumps(
        {"generated_utc": now, "stale_hours": stale_hours, "worktrees": rows}, indent=1) + "\n")
    return target


def free_gb(path: Path) -> float:
    return shutil.disk_usage(path).free / 1024**3


def _fmt_age(hours: float) -> str:
    if hours == float("inf"):
        return "never"
    return f"{hours:.0f}h" if hours < 48 else f"{hours / 24:.1f}d"


def render_table(worktrees: list[Worktree], stale_hours: int) -> str:
    header = ("PATH", "BRANCH", "PR", "SIZE", "TOUCHED", "DIRTY", "VERDICT")
    rows = [header, tuple("-" * len(h) for h in header)]
    for worktree in sorted(worktrees, key=lambda w: -w.age_hours):
        verdict = classify(worktree, stale_hours)
        rows.append((
            str(worktree.path).replace(str(Path.home()), "~"),
            worktree.branch or f"({worktree.head[:8]} detached)",
            f"#{worktree.pr.number} {worktree.pr.state[:4].lower()}" if worktree.pr else "-",
            "-" if worktree.size_kb is None else f"{worktree.size_kb / 1024**2:.2f}G",
            _fmt_age(worktree.age_hours),
            (f"{len(worktree.dirty_paths)}+{len(worktree.kept_ignored)}i"
             if worktree.has_work else "clean"),
            f"{verdict.action}: {verdict.reason}",
        ))
    widths = [max(len(r[i]) for r in rows) for i in range(len(header))]
    return "\n".join("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip()
                     for row in rows)


def _collect(args: argparse.Namespace) -> list[Worktree]:
    return collect(args.repo, use_github=args.github, with_size=args.size,
                   stale_hours=args.stale_hours, prefixes=tuple(args.config.regenerable_prefixes))


def cmd_register(args: argparse.Namespace) -> int:
    worktrees = _collect(args)
    target = write_registry(args.repo, worktrees, args.stale_hours)
    reapable = sum(1 for w in worktrees if classify(w, args.stale_hours).action == "REAP")
    print(f"registered {len(worktrees)} worktree(s) -> {target}")
    print(f"{reapable} currently classify as REAP; see `wt-af reap --dry-run`")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    worktrees = _collect(args)
    if args.json:
        print(json.dumps([{**dataclasses.asdict(w), "path": str(w.path),
                           "verdict": dataclasses.asdict(classify(w, args.stale_hours))}
                          for w in worktrees], indent=1, default=str))
        return 0
    print(render_table(worktrees, args.stale_hours))
    linked = [w for w in worktrees if w.exists and not w.is_primary]
    active = [w for w in linked if w.age_hours < args.stale_hours]
    print(f"\n{len(linked)} linked worktree(s), {len(active)} active "
          f"(touched < {args.stale_hours}h), cap {args.cap}")
    sized = [w.size_kb for w in worktrees if w.size_kb]
    if sized:
        print(f"{sum(sized) / 1024**2:.1f}G across measured worktrees; "
              f"{free_gb(args.repo):.1f}G free on disk (floor {args.floor_gb:.0f}G)")
    return 0


def _log(log_path: Path, record: dict) -> None:
    with log_path.open("a") as handle:
        handle.write(json.dumps(record) + "\n")


def _abort_reap(record: dict, log_path: Path, reason: str) -> None:
    """Leave the worktree standing and say why."""
    record["removed"] = False
    record["aborted"] = reason
    if "backup" in record:
        record["backup_orphaned"] = True
    print(f"    [ABORT] {reason}; left standing")
    _log(log_path, record)


def _last_commit(worktree: Worktree) -> str:
    proc = _git("log", "-1", "--format=%h %cI %s", "--abbrev=12", cwd=worktree.path)
    return proc.stdout.strip() if proc.returncode == 0 else f"UNKNOWN ({proc.stderr.strip()[:80]})"


def _verdict_tally(worktrees: list[Worktree], stale_hours: int, reap_dirty: bool) -> str:
    counts: dict[str, int] = {}
    for worktree in worktrees:
        verdict = classify(worktree, stale_hours, reap_dirty=reap_dirty)
        label = verdict.action if verdict.action == "REAP" else (
            f"KEEP {verdict.reason.split(' (')[0].split(':')[0]}")
        counts[label] = counts.get(label, 0) + 1
    return ", ".join(f"{label} {n}" for label, n in sorted(counts.items(), key=lambda kv: -kv[1]))


def _changed_now(path: Path, reap_dirty: bool, prefixes: tuple[str, ...]) -> str:
    """Fresh read right before removal: why to abort, or "" when nothing stops it."""
    try:
        if marker := census._keep_marker(path):
            return f"keep marker added ({marker})"
        if census._has_submodule_clones(path):
            return "submodule clones appeared"
        if reap_dirty:
            return ""
        dirty = census._dirty_paths(path, prefixes)
        unpushed = census._unpushed(path)
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        return f"state UNKNOWN at removal time ({exc})"
    if dirty:
        return f"dirty at removal time ({len(dirty)} path(s), e.g. {dirty[:3]})"
    if unpushed:
        return f"unpushed at removal time ({unpushed} commit(s))"
    return ""


def _reap_one(args: argparse.Namespace, worktree: Worktree, record: dict, log_path: Path) -> bool:
    """Re-check, rescue, archive, remove. True only when the worktree was removed."""
    prefixes = tuple(args.config.regenerable_prefixes)
    liveness, detail, fresh_paths = recheck(worktree.path, prefixes)
    record["recheck"] = {"liveness": liveness, "detail": detail, "paths": fresh_paths}
    if liveness != "idle":
        _abort_reap(record, log_path, f"liveness={liveness} at removal time ({detail})")
        return False
    if reason := _changed_now(worktree.path, args.reap_dirty, prefixes):
        _abort_reap(record, log_path, reason)
        return False
    rescue = write_rescue(worktree.path, push=args.config.push and not args.no_remote)
    record["rescue"] = rescue.as_dict()
    if rescue.local_only:
        print(f"    rescue   {rescue.ref or '(not written)'} ({rescue.local_only} local-only "
              f"commit(s); gitleaks {rescue.gitleaks}; pushed {rescue.pushed})")
    if not rescue.ok:
        _abort_reap(record, log_path,
                    f"rescue refused ({rescue.error or 'gitleaks ' + rescue.gitleaks})")
        return False
    present = [rel for rel in fresh_paths if _present(worktree.path, rel)]
    if present:
        record["backup"] = back_up(
            worktree, present, args.backup_root,
            remote="" if args.no_remote else args.config.backup_remote,
            remote_dir=args.config.backup_remote_dir)
        print(f"    saved    {record['backup']['archive']} -> {record['backup']['remote']}")

    # Unforced first: git's own refusal is a second line of defence.
    removal = _git("worktree", "remove", str(worktree.path), cwd=args.repo)
    if removal.returncode != 0 and "backup" in record:
        live_now, _detail, latest_paths = recheck(worktree.path, prefixes)
        new_paths = sorted(set(latest_paths) - set(fresh_paths))
        edited = _edited_since_backup(worktree.path, record["backup"]["sha256"])
        if live_now != "idle" or new_paths or edited:
            _abort_reap(record, log_path, f"changed just before --force (liveness={live_now}, "
                                          f"new={new_paths}, edited={edited})")
            return False
        removal = _git("worktree", "remove", "--force", str(worktree.path), cwd=args.repo)
        record["forced"] = True
    record["removed"] = removal.returncode == 0
    if record["removed"]:
        print(f"    removed  git worktree remove{' --force' if record.get('forced') else ''}")
    else:
        record["error"] = removal.stderr.strip()
        print(f"    [ERROR] git worktree remove refused: {removal.stderr.strip()}")
    _log(log_path, record)
    return record["removed"]


def cmd_reap(args: argparse.Namespace) -> int:
    worktrees = _collect(args)
    targets = [w for w in worktrees
               if classify(w, args.stale_hours, reap_dirty=args.reap_dirty).action == "REAP"]
    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"[reap {mode}] {len(targets)} of {len(worktrees)} worktree(s) are stale and finished")
    print(f"[reap {mode}] verdicts: {_verdict_tally(worktrees, args.stale_hours, args.reap_dirty)}")
    if not targets:
        return 0
    total_kb, failed = 0, 0
    log_path = args.backup_root / "reap-log.jsonl"
    for worktree in targets:
        verdict = classify(worktree, args.stale_hours, reap_dirty=args.reap_dirty)
        paths = sorted(set(worktree.dirty_paths) | set(worktree.kept_ignored))
        size = worktree.size_kb or 0
        last_commit = _last_commit(worktree)
        print(f"\n  {worktree.path}")
        print(f"    branch   {worktree.branch or '(detached ' + worktree.head[:8] + ')'}")
        print(f"    commit   {last_commit}")
        print(f"    why      {verdict.reason}")
        print(f"    size     {size / 1024**2:.2f}G")
        print(f"    backup   {len(paths)} path(s)"
              + (f", e.g. {paths[:3]}" if paths else " (nothing to save)"))
        if not args.apply:
            total_kb += size
            continue
        record: dict = {"worktree": str(worktree.path), "branch": worktree.branch,
                        "head": worktree.head, "last_commit": last_commit,
                        "reason": verdict.reason, "size_kb": size,
                        "utc": dt.datetime.now(dt.UTC).isoformat()}
        args.backup_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            removed = _reap_one(args, worktree, record, log_path)
        except (RuntimeError, OSError, subprocess.TimeoutExpired, tarfile.TarError) as exc:
            _abort_reap(record, log_path, str(exc))
            removed = False
        total_kb += size if removed else 0
        failed += not removed
    print(f"\n[reap {mode}] {total_kb / 1024**2:.1f}G "
          f"{'recovered' if args.apply else 'would be recovered'}; "
          f"free now {free_gb(args.repo):.1f}G")
    if not args.apply:
        print("nothing was changed. Re-run with --apply to back up and remove.")
    return 1 if failed else 0


def cmd_restore(args: argparse.Namespace) -> int:
    """Recreate a worktree for a branch (or 12-character SHA) and unpack its newest archive."""
    found = []
    repo = str(_common_dir(args.repo))   # backup_root is shared by every repository
    for path in args.backup_root.glob("*.manifest.json"):
        manifest = json.loads(path.read_text())
        if manifest.get("repo") == repo and args.branch in (manifest["branch"], manifest["head"][:12]):
            found.append((manifest["created_utc"], path.name, manifest))
    if not found:
        print(f"[ERROR] no backup for '{args.branch}' under {args.backup_root}", file=sys.stderr)
        return 1
    _, name, manifest = max(found)
    target = Path(args.into) if args.into else Path(manifest["worktree"])
    if target.exists():
        print(f"[ERROR] {target} already exists; pass --into <new-path>", file=sys.stderr)
        return 1
    ref = manifest["branch"] or manifest["head"]
    add = _git("worktree", "add", str(target.resolve()), ref, cwd=args.repo)
    if add.returncode != 0:
        print(f"[ERROR] git worktree add failed: {add.stderr.strip()}", file=sys.stderr)
        return 1
    with tarfile.open(args.backup_root / manifest["archive"], "r:gz") as tar:
        # The archive is this tool's own; "tar" keeps modes and refuses paths outside the target.
        tar.extractall(target, filter="tar")
    mismatched = _edited_since_backup(target, manifest["sha256"])
    if mismatched:
        print(f"[ERROR] {len(mismatched)} restored file(s) do not match: {mismatched[:5]}",
              file=sys.stderr)
        return 1
    print(f"restored {len(manifest['paths'])} path(s) into {target}; "
          f"all {len(manifest['sha256'])} file digests match {name}")
    return 0


def cmd_guard(args: argparse.Namespace) -> int:
    """Cheap check to run before `git worktree add`: a count and the free disk."""
    primary = _primary_checkout(args.repo).resolve()
    live = [p for p, _, _ in _parse_worktree_list(args.repo)
            if p.is_dir() and p.resolve() != primary]
    free = free_gb(args.repo)
    failures: list[str] = []
    if len(live) >= args.cap:
        failures.append(f"worktree cap reached: {len(live)} live, cap {args.cap}")
    if free < args.floor_gb:
        failures.append(f"disk floor breached: {free:.1f}G free, floor {args.floor_gb:.0f}G")
    if failures:
        print("[ERROR] refusing to create another worktree:", file=sys.stderr)
        for failure in failures:
            print(f"  - {failure}", file=sys.stderr)
        print("\nFree one up first: wt-af reap --repo <checkout> --dry-run", file=sys.stderr)
        return 1
    print(f"[wt-guard] OK: {len(live)} live worktree(s) of {args.cap}, {free:.1f}G free "
          f"(floor {args.floor_gb:.0f}G)")
    return 0


def _shared_flags(*, with_defaults: bool) -> argparse.ArgumentParser:
    """Flags accepted on either side of the subcommand.

    Subparsers get no defaults, or they would overwrite values given before the subcommand.
    """
    def default(value: object) -> object:
        return value if with_defaults else argparse.SUPPRESS

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--repo", type=Path, default=default(None),
                        help="any checkout of the repo (required)")
    common.add_argument("--config", default=default(None), help="settings file (TOML)")
    common.add_argument("--stale-hours", type=int, default=default(None))
    common.add_argument("--cap", type=int, default=default(None))
    common.add_argument("--floor-gb", type=float, default=default(None))
    common.add_argument("--backup-root", type=Path, default=default(None))
    common.add_argument("--no-remote", action="store_true", default=default(False),
                        help="copy nothing off this machine")
    common.add_argument("--no-github", dest="github", action="store_false", default=default(None),
                        help="skip PR lookup; every branch then counts as 'no PR'")
    common.add_argument("--no-size", dest="size", action="store_false", default=default(True),
                        help="skip du, which is slow")
    return common


def build_parser() -> argparse.ArgumentParser:
    common = _shared_flags(with_defaults=False)
    parser = argparse.ArgumentParser(prog="wt-af", description="worktree registry, reaper and guard",
                                     parents=[_shared_flags(with_defaults=True)])
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("register", parents=[common]).set_defaults(func=cmd_register)
    status = subparsers.add_parser("status", parents=[common])
    status.add_argument("--json", action="store_true")
    status.set_defaults(func=cmd_status)
    reap = subparsers.add_parser("reap", parents=[common])
    group = reap.add_mutually_exclusive_group(required=True)
    group.add_argument("--dry-run", action="store_true")
    group.add_argument("--apply", action="store_true")
    reap.add_argument("--reap-dirty", action="store_true",
                      help="also reap stale worktrees with uncommitted changes or unpushed commits, "
                           "after archiving the files and pinning the commits")
    reap.set_defaults(func=cmd_reap)
    restore = subparsers.add_parser("restore", parents=[common])
    restore.add_argument("branch", help="branch name, or 12-character SHA for a detached worktree")
    restore.add_argument("--into", default=None)
    restore.set_defaults(func=cmd_restore)
    subparsers.add_parser("guard", parents=[common]).set_defaults(func=cmd_guard)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.repo is None:
        parser.error("--repo is required: name a checkout of the repo whose worktrees to manage")
    try:
        args.config = settings.load(args.config)
        for key in ("stale_hours", "cap", "floor_gb", "github"):
            if getattr(args, key) is None:
                setattr(args, key, getattr(args.config, key))
        if args.backup_root is None:
            args.backup_root = Path(args.config.backup_root)
        return int(args.func(args))
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
