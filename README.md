# worktree-tools-af

Command line tools that sweep, register and safely reap git worktrees, and pin unpushed commits under rescue refs before removing anything. They are for people who run many coding agents and end up with dozens or hundreds of worktrees filling the disk.

Started Sun 6 Sep 2026 as a private tool. This public copy was cleaned up and published, with a fresh history, on Wed 23 Dec 2026.

![A sweep removes a finished git worktree and keeps unsaved ones; a forced removal pins two unpushed commits and backs up files first, and a restore brings everything back.](docs/demo.svg)

## Requirements

- Linux (see Known gaps for macOS)
- Python 3.12 or newer, no third-party packages. If `python3` is older, `wt-af` looks for `python3.14`, `python3.13` and `python3.12`; set `WT_AF_PYTHON` to choose one
- git, bash, jq, `ps`, `pgrep`, `lsof`
- Optional: [`gh`](https://cli.github.com/), signed in, for pull request state on github.com repositories
- Optional: [gitleaks](https://github.com/gitleaks/gitleaks) 8.19 or newer, to scan rescued commits
- Optional: `ssh` and `rsync`, to copy backups to another machine

## Install

```bash
git clone https://github.com/alex-foster-personal/worktree-tools-af.git
cd worktree-tools-af
./wt-af sweep --dry-run --root ~/projects
```

Nothing is installed; `./wt-af` runs from the clone. Add the clone to your `PATH` if you want to type `wt-af`.

## Settings

```bash
mkdir -p ~/.config/worktree-tools-af
cp config.example.toml ~/.config/worktree-tools-af/config.toml
```

Edit the copy. The example explains each key. Another file can be named with `--config` or `WORKTREE_TOOLS_AF_CONFIG`. Unknown keys and missing named files are errors. The sweep has no default root: set `[sweep] roots` or pass `--root`.

## Use

There are two ways to remove worktrees. Run either with `--dry-run` first.

### Sweep: many repositories, conservative, no backup

```bash
wt-af sweep --dry-run                      # roots from the config file
wt-af sweep --root ~/projects --no-fetch
wt-af keep ~/projects/example-app-wt       # never sweep or reap this one
wt-af unkeep ~/projects/example-app-wt
```

The sweep removes a linked worktree only if all of these hold:

- it is under one of the roots
- it has no keep marker, is not locked and has no other worktree of the same repository inside it
- it has no changed or untracked files, and no commit that is missing from every remote
- its HEAD is merged into origin's default branch, or it is on a local branch, reachable from an origin ref and idle for `pushed_idle_hours` (72)
- no readable process works in it or names it, and no launchd, systemd or crontab definition names it
- it has not been touched for `idle_hours` (24), or `pushed_idle_hours` when unmerged. "Touched" means the last commit, the worktree's top directory and git's index, HEAD and reflog, not edits to ignored files
- every commit in its submodule clones is on a remote

**Ignored files (such as `.env`) are deleted with the worktree and are not backed up.** Branches are never deleted.

Each worktree gets one tab-separated line: verdict, reason, path, detail. A run exits 3 if anything could not be measured or removed; a checkout whose `.git` cannot be read is listed as SKIP and does not change the exit code. A live run writes `sweep.log`, `last-run.json` and `runs.jsonl` to `state_dir`. A dry run writes no state, but still contacts origin. `--no-fetch` skips the fetch; origin is still asked for its default branch.

To run it daily, add a crontab line yourself, for example (adjust the path to your clone):

```
30 4 * * * $HOME/worktree-tools-af/wt-af sweep >> $HOME/worktree-sweep.log 2>&1
```

### Registry and reaper: one repository, with backups

```bash
wt-af status --repo ~/projects/example-app           # table with a verdict per worktree
wt-af register --repo ~/projects/example-app         # save it in the repo's git dir
wt-af reap --repo ~/projects/example-app --dry-run
wt-af reap --repo ~/projects/example-app --apply
wt-af reap --repo ~/projects/example-app --apply --reap-dirty
wt-af restore feature/login --repo ~/projects/example-app
wt-af guard --repo ~/projects/example-app && git -C ~/projects/example-app worktree add ../example-app-fix -b fix
```

Add `--no-github` for repositories that are not on github.com, or if `gh` is not installed.

The reaper removes worktrees untouched for `stale_hours` (72) that are not in use, have no keep marker, are not locked and have no open pull request. It keeps any worktree that holds a submodule clone or another worktree. Unlike the sweep, it does not require the work to be merged. Uncommitted changes and unpushed commits keep a worktree unless you pass `--reap-dirty`. Before removing, it archives changed, untracked and ignored files to `backup_root`.

`guard` exits 1 when the repository already has `cap` linked worktrees or free disk is under `floor_gb`. It only advises; nothing calls it for you.

### Rescue refs

```bash
wt-af rescue list --git-dir ~/projects/example-app/.git
wt-af rescue write --worktree ~/projects/example-app-fix
wt-af rescue expire --git-dir ~/projects/example-app/.git --days 30
git worktree add ../recovered <ref-from-list>
```

## How it works

- Before the reaper removes a worktree with commits on no remote, it writes `refs/rescue/<tool>/<branch>-<UTC time>` in the shared git dir and reads it back. If that fails, the worktree stays.
- If gitleaks is installed it scans those commits. A finding keeps the worktree.
- Rescue refs stay local unless `[rescue] push = true`. Then a ref is pushed to origin only after gitleaks passes and no rescued file is over 5 MB.
- **The sweep deletes rescue refs older than `expiry_days` (7).** With `push = true` and fetching on, it also deletes expired rescue refs on origin, including ones other clones pushed. Set `expiry_days = 0` to keep them all.
- The backup destination on another machine is off by default. To turn it on, set `backup_remote` to a `user@host` address that SSH can reach. Backups can contain secrets from ignored files.
- Liveness comes from `ps` and `lsof` or `/proc`. A failed probe means the worktree is kept.

## Test

```bash
python3 -m venv .venv
.venv/bin/pip install 'pytest>=8'
.venv/bin/python -m pytest
```

The tests create real repositories in temporary directories. They can take several minutes where `lsof` is slow.

## Uninstall

Delete the clone, any crontab line you added, `~/.config/worktree-tools-af`, `~/.local/state/worktree-tools-af` and, once you no longer need the backups, `~/.cache/worktree-tools-af`. In your repositories, `.git/worktree-tools-af-registry.json`, `refs/rescue/*` and the `/.worktree-keep` line in `.git/info/exclude` can also be removed.

## Known gaps

- Tested on Linux (WSL2) only. There are code paths for macOS, but this copy has not been run there.
- Liveness is a snapshot. Processes of other users may be invisible, and an agent or editor that works on a worktree without holding a file there or naming its path is not seen.
- The reaper does not check launchd, systemd or crontab definitions; only the sweep does. The sweep skips definitions it cannot read.
- Backups hold files, not git state. Staged content that differs from the file on disk can be lost, and a file deletion is not recorded.
- Untracked or ignored files and directories with build-output names (`build`, `dist`, `target`, `node_modules`, `.venv` and others, listed in `census.py`) are treated as disposable, even if you wrote files there.
- The history of a repository nested inside an ignored directory is not archived.
- `restore` finds only backups made from the same repository, at the path it had then.
- `restore` works only for a removal that archived at least one file. A clean worktree leaves no backup; use `git worktree add` with its branch or rescue ref.
- `restore` needs the branch, or for a detached worktree the commit, to still exist. After a rescue ref expires, git may eventually discard an unreferenced commit.
- Pull request state works for github.com only.
- A linked worktree in a repository whose `origin` cannot be reached is reported UNKNOWN by the sweep, and the run exits 3.
- No scheduler installer is included.

## Licence

Apache-2.0, see [LICENSE](LICENSE). Copyright 2026 Alex Foster.
