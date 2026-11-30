"""Discover the static files Claude Code and Codex load at session start."""

import json
from pathlib import Path
import shlex
import tomllib


def _home(env):
    return Path(env.get("HOME", "~")).expanduser()


def _checkout(root: Path) -> Path:
    root = Path(root)
    config = root / "tasks" / ".config.toml"
    try:
        path = tomllib.loads(config.read_text()).get("checkout", {}).get("path")
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, AttributeError):
        path = None
    if isinstance(path, str) and path:
        return (root / Path(path).expanduser()).resolve()
    return root


def _existing(candidates):
    return [(scope, path) for scope, path in candidates if path.is_file()]


def _commands(settings_paths):
    commands = []
    for path in settings_paths:
        if not path.is_file():
            continue
        settings = json.loads(path.read_text())
        for group_index, group in enumerate(
                settings.get("hooks", {}).get("SessionStart", [])):
            for hook_index, hook in enumerate(group.get("hooks", [])):
                if hook.get("type") == "command" and isinstance(hook.get("command"), str):
                    origin = f"{path}#SessionStart/{group_index}/{hook_index}"
                    commands.append((origin, hook["command"]))
    return commands


def _global_settings(home):
    return sorted(home.glob(".claude*/settings.json"))


def _global_skills(home):
    paths = {
        *home.glob(".claude/skills/**/SKILL.md"),
        *home.glob(".claude-work/skills/**/SKILL.md"),
        *home.glob(".claude*/plugins/cache/*/*/*/skills/*/SKILL.md"),
    }
    return sorted(path for path in paths if path.is_file())


def _project_skills(root):
    return sorted(path for path in (root / ".claude" / "skills").glob("**/SKILL.md")
                  if path.is_file())


def claude_files(root: Path, env) -> list[tuple[str, Path]]:
    root = _checkout(root)
    home = _home(env)
    config = Path(env["CLAUDE_CONFIG_DIR"]) if env.get("CLAUDE_CONFIG_DIR") else home / ".claude"
    global_paths = (config / "CLAUDE.md", home / ".claude-work" / "CLAUDE.md")
    candidates = [
        *(("global", path) for path in global_paths),
        ("project", root / "CLAUDE.md"),
        ("project", root / "AGENTS.md"),
        ("project", root / ".claude" / "CLAUDE.md"),
    ]
    candidates.extend(("project", path) for path in sorted(
        (root / ".claude" / "rules").glob("*.md")))
    for parent in root.parents:
        candidates.extend(("ancestor", path) for path in
                          (parent / "CLAUDE.md", parent / "AGENTS.md")
                          if path not in global_paths)
    files = _existing(candidates)
    files.extend(("skill", path) for path in _global_skills(home))
    files.extend(("skill", path) for path in _project_skills(root))
    files.extend(("hook", Path(origin)) for origin, _ in _commands(
        [*_global_settings(home), root / ".claude" / "settings.json"]))
    return files


def codex_files(root: Path, env) -> list[tuple[str, Path]]:
    root = _checkout(root)
    home = _home(env)
    global_agents = home / ".codex" / "AGENTS.md"
    candidates = [
        ("global", global_agents),
        ("global", home / ".codex" / "config.toml"),
        ("project", root / "AGENTS.md"),
    ]
    candidates.extend(("project", path) for path in sorted((root / ".codex").glob("*.md")))
    candidates.extend(("ancestor", parent / "AGENTS.md") for parent in root.parents
                      if parent / "AGENTS.md" != global_agents)
    return _existing(candidates)


def _description_bytes(path):
    lines = path.read_bytes().splitlines()
    if not lines or lines[0].strip() != b"---":
        return None
    for line in lines[1:]:
        if line.strip() == b"---":
            break
        if line.startswith(b"description:"):
            return len(line)
    return None


def _bytes(path):
    return path.stat().st_size


def _mentions(command, path, home, root=None):
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    for word in words:
        if word.startswith("~/"):
            candidate = home / word[2:]
        else:
            candidate = Path(word)
            if root is not None and not candidate.is_absolute():
                candidate = root / candidate
        if candidate == path:
            return True
    return False


def _row(harness, project, scope, path, size, now_ms, source=""):
    return {"harness": harness, "project": project, "scope": scope,
            "path": str(path), "bytes": size, "swept_at_ms": now_ms,
            "source": source}


def sweep(conn, roots: dict[str, Path], env, now_ms: int) -> list[dict]:
    home = _home(env)
    rows = []

    config = Path(env["CLAUDE_CONFIG_DIR"]) if env.get("CLAUDE_CONFIG_DIR") else home / ".claude"
    for scope, path in _existing([
            ("global", config / "CLAUDE.md"),
            ("global", home / ".claude-work" / "CLAUDE.md")]):
        rows.append(_row("claude-code", "", scope, path, _bytes(path), now_ms))
    for scope, path in _existing([
            ("global", home / ".codex" / "AGENTS.md"),
            ("global", home / ".codex" / "config.toml")]):
        rows.append(_row("codex", "", scope, path, _bytes(path), now_ms))

    global_hooks = _commands(_global_settings(home))
    global_commands = [command for _, command in global_hooks]
    global_skills = _global_skills(home)
    for path in global_skills:
        size = _description_bytes(path)
        if size is not None:
            rows.append(_row("claude-code", "", "skill", path, size, now_ms,
                             "description"))
        if any(_mentions(command, path, home) for command in global_commands):
            rows.append(_row("claude-code", "", "skill", path, _bytes(path),
                             now_ms, "body"))
    rows.extend(_row("claude-code", "", "hook", origin, len(command.encode()), now_ms,
                     "command") for origin, command in global_hooks)

    for project, root in roots.items():
        root = _checkout(root)
        project_hooks = _commands([root / ".claude" / "settings.json"])
        project_commands = [command for _, command in project_hooks]
        local_skills = _project_skills(root)
        for scope, path in claude_files(root, {**env, "HOME": str(home)}):
            if scope in {"global", "skill", "hook"}:
                continue
            rows.append(_row("claude-code", project, scope, path, _bytes(path),
                             now_ms))
        for path in local_skills:
            size = _description_bytes(path)
            if size is not None:
                rows.append(_row("claude-code", project, "skill", path, size, now_ms,
                                 "description"))
            if any(_mentions(command, path, home, root)
                   for command in [*global_commands, *project_commands]):
                rows.append(_row("claude-code", project, "skill", path,
                                 _bytes(path), now_ms, "body"))
        for path in global_skills:
            if any(_mentions(command, path, home, root)
                   for command in project_commands):
                rows.append(_row("claude-code", project, "skill", path,
                                 _bytes(path), now_ms, "body"))
        rows.extend(_row("claude-code", project, "hook", origin,
                         len(command.encode()), now_ms, "command")
                    for origin, command in project_hooks)

        for scope, path in codex_files(root, {**env, "HOME": str(home)}):
            if scope == "global":
                continue
            rows.append(_row("codex", project, scope, path, _bytes(path), now_ms))

    unique = {(row["harness"], row["project"], row["path"], row["source"]): row
              for row in rows}
    rows = sorted(unique.values(), key=lambda row: (
        row["project"], row["harness"], -row["bytes"], row["path"], row["source"]))
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DELETE FROM context_files")
        conn.executemany(
            "INSERT INTO context_files "
            "(harness, project, scope, path, bytes, swept_at_ms, source) "
            "VALUES (:harness, :project, :scope, :path, :bytes, :swept_at_ms, :source)",
            rows,
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return rows
