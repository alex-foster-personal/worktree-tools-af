"""Settings from one TOML file. Stdlib only and runnable as a script, so the sweep can call it.

`python3 config.py dump [--config FILE]` prints `key<TAB>value` lines for the shell.
"""
from __future__ import annotations

import argparse
import dataclasses
import os
import sys
import tomllib
from pathlib import Path

DEFAULT_PATH = "~/.config/worktree-tools-af/config.toml"
ENV_VAR = "WORKTREE_TOOLS_AF_CONFIG"


class ConfigError(RuntimeError):
    """The configuration file cannot be used as written."""


@dataclasses.dataclass
class Config:
    roots: list[str] = dataclasses.field(default_factory=list)
    scan_depth: int = 4
    idle_hours: int = 24
    pushed_idle_hours: int = 72
    state_dir: str = "~/.local/state/worktree-tools-af"
    stale_hours: int = 72
    cap: int = 30
    floor_gb: float = 10.0
    github: bool = True
    backup_root: str = "~/.cache/worktree-tools-af/backups"
    backup_remote: str = ""
    backup_remote_dir: str = "worktree-backups"
    regenerable_prefixes: list[str] = dataclasses.field(default_factory=list)
    push: bool = False
    expiry_days: int = 7


SECTIONS: dict[str, tuple[str, ...]] = {
    "sweep": ("roots", "scan_depth", "idle_hours", "pushed_idle_hours", "state_dir"),
    "reap": ("stale_hours", "cap", "floor_gb", "github", "backup_root", "backup_remote",
             "backup_remote_dir", "regenerable_prefixes"),
    "rescue": ("push", "expiry_days"),
}


def _checked(key: str, value: object, default: object) -> object:
    if isinstance(default, bool):
        ok = isinstance(value, bool)
    elif isinstance(default, int):
        ok = type(value) is int and value >= 0
    elif isinstance(default, float):
        ok = type(value) in (int, float) and value >= 0
    elif isinstance(default, list):
        ok = isinstance(value, list) and all(isinstance(v, str) and v for v in value)
    else:
        ok = isinstance(value, str)
    if not ok:
        raise ConfigError(f"{key}: wrong type or negative value: {value!r}")
    return value


def load(path: str | Path | None = None) -> Config:
    """Read `path`, else $WORKTREE_TOOLS_AF_CONFIG, else the default file if it exists.

    A file that was named and is missing is an error.
    """
    named = path or os.environ.get(ENV_VAR)
    target = Path(named or DEFAULT_PATH).expanduser()
    config = Config()
    if not target.exists():
        if named:
            raise ConfigError(f"config file not found: {target}")
    else:
        try:
            data = tomllib.loads(target.read_text())
        except (tomllib.TOMLDecodeError, OSError) as exc:
            raise ConfigError(f"cannot read {target}: {exc}") from exc
        for section, values in data.items():
            if section not in SECTIONS or not isinstance(values, dict):
                raise ConfigError(f"{target}: unknown section [{section}]")
            for key, value in values.items():
                if key not in SECTIONS[section]:
                    raise ConfigError(f"{target}: unknown key {key} in [{section}]")
                setattr(config, key, _checked(key, value, getattr(config, key)))
    for key in ("state_dir", "backup_root"):
        setattr(config, key, os.path.expanduser(getattr(config, key)))
    config.roots = [os.path.expanduser(root) for root in config.roots]
    return config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="print settings for the sweep")
    parser.add_argument("command", choices=["dump"])
    parser.add_argument("--config", default=None)
    args = parser.parse_args(argv)
    try:
        config = load(args.config)
    except ConfigError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2
    for root in config.roots:
        print(f"root\t{root}")
    for key in ("scan_depth", "idle_hours", "pushed_idle_hours", "state_dir", "expiry_days"):
        print(f"{key}\t{getattr(config, key)}")
    print(f"push\t{int(config.push)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
