# Notes for coding agents

- `wt-af` dispatches to `worktree_tools_af/`: `worktree_sweep.sh` (sweep, keep), `lifecycle.py` (reaper, guard), `census.py` (measurement only), `rescue.py`, `config.py`.
- Test: `.venv/bin/python -m pytest` (setup in the README). Tests use temporary repositories; never point the tool at real ones while developing without `--dry-run`.
- Anything that cannot be measured must end in KEEP.
- `worktree_sweep.sh` stays compatible with bash 3.2. Python is stdlib only.
- A new setting goes in `config.py`, `config.example.toml` and the README.
