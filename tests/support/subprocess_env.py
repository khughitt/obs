"""Key-by-key subprocess environments for tests, never copied from `os.environ`."""
import os
from pathlib import Path


def subprocess_env(home: Path | str, *, xdg_config_home: Path | str | None = None,
                   xdg_state_home: Path | str | None = None,
                   git: bool = False, **extra: str | None) -> dict[str, str]:
    """Build a subprocess environment key by key without inheriting `os.environ`.

    Always sets `PATH` and a test-owned `HOME`. When `git=True`, isolates git from host
    config (`GIT_CONFIG_GLOBAL=/dev/null`, `GIT_CONFIG_NOSYSTEM=1`). Explicit keys in
    `**extra` (including `PATH`, `HOME`, or fake credentials) replace defaults; `None`
    values are omitted.
    """
    env = {"PATH": os.environ["PATH"], "HOME": str(home)}
    if xdg_config_home is not None:
        env["XDG_CONFIG_HOME"] = str(xdg_config_home)
    if xdg_state_home is not None:
        env["XDG_STATE_HOME"] = str(xdg_state_home)
    if git:
        env["GIT_CONFIG_GLOBAL"] = "/dev/null"
        env["GIT_CONFIG_NOSYSTEM"] = "1"
    for key, value in extra.items():
        if value is not None:
            env[key] = str(value)
    return env
