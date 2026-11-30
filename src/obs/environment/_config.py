"""The `[environment]` table of `ops/obs.toml`: the directories and runtimes the resolver reads."""

from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import tomllib

from obs import state

DIR_KEYS = ("bin_dirs", "skill_dirs", "system_dirs")


class NotConfigured(Exception):
    """The configuration file has no `[environment]` table."""


@dataclass(frozen=True)
class Config:
    bin_dirs: tuple[Path, ...]
    skill_dirs: tuple[Path, ...]
    system_dirs: tuple[Path, ...]
    runtimes: dict[str, Path]
    wrappers: frozenset[str]
    sha256: str


def _absolute(value, where, home):
    """`value` with a leading `~` or `~/` taken from `home`; anything not absolute then raises."""
    if not isinstance(value, str):
        raise ValueError(f"{where} must be a string")
    if value == "~" or value.startswith("~/"):
        if not home:
            raise ValueError(f"{where} starts with ~ but HOME is not set")
        value = home + value[1:]
    if not Path(value).is_absolute():
        raise ValueError(f"{where} must be absolute after ~ expansion, not {value!r}")
    return Path(value)


def load(env: Mapping[str, str]) -> Config:
    """The `[environment]` table of the file `obs.spend.config` reads. No table raises
    NotConfigured; an unknown or missing key, a wrong type, or a directory that is not absolute
    after `~` expansion raises ValueError."""
    path = state.config_file(env)
    data = tomllib.loads(path.read_text()) if path.is_file() else {}
    if "environment" not in data:
        raise NotConfigured(f"{path} has no [environment] table")
    table = data["environment"]
    if not isinstance(table, dict):
        raise ValueError("environment must be a table")
    unknown = sorted(set(table) - {*DIR_KEYS, "runtimes", "wrappers"})
    if unknown:
        raise ValueError(f"unknown environment keys: {', '.join(unknown)}")
    missing = [key for key in DIR_KEYS if key not in table]
    if missing:
        raise ValueError(f"missing environment keys: {', '.join(missing)}")
    home = env.get("HOME")
    dirs = {}
    for key in DIR_KEYS:
        if not isinstance(table[key], list):
            raise ValueError(f"environment.{key} must be a list of directories")
        dirs[key] = tuple(_absolute(value, f"environment.{key}", home) for value in table[key])
    runtimes = table.get("runtimes", {})
    if not isinstance(runtimes, dict):
        raise ValueError("environment.runtimes must be a table of paths")
    runtimes = {name: _absolute(value, f"environment.runtimes.{name}", home) for name, value in runtimes.items()}
    wrappers = table.get("wrappers", [])
    if not isinstance(wrappers, list) or not all(
            isinstance(name, str) and name and "/" not in name and name not in (".", "..")
            for name in wrappers):
        raise ValueError("environment.wrappers must be a list of executable names")
    # Every value is now a string, list or table of strings, so the table serializes.
    canonical = json.dumps(table, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return Config(**dirs, runtimes=runtimes, wrappers=frozenset(wrappers),
                  sha256=hashlib.sha256(canonical).hexdigest())
