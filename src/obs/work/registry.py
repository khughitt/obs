"""The tasks project registry obs reads."""

from pathlib import Path
import tomllib


def registry_path(env):
    """The tasks registry file obs reads, or None when no config home is known."""
    if env.get("XDG_CONFIG_HOME"):
        return Path(env["XDG_CONFIG_HOME"]) / "tasks" / "projects.toml"
    if env.get("HOME"):
        return Path(env["HOME"]) / ".config" / "tasks" / "projects.toml"
    return None


def registry(env) -> dict[str, Path]:
    """Return the tasks project registry, or an empty mapping when absent."""
    path = registry_path(env)
    if path is None or not path.is_file():
        return {}
    projects = tomllib.loads(path.read_text()).get("projects", {})
    return {prefix: Path(root).expanduser().resolve() for prefix, root in projects.items()}
