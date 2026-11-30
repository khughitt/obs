"""Configured store roots and normalized discovery from the pinned producer."""

import os
from pathlib import Path
import subprocess

from obs import decoder


HARNESSES = ("claude-code", "codex", "agy")
INDEX_HARNESSES = HARNESSES + ("pi",)
DECODED = INDEX_HARNESSES
# Reader support follows a separate producer profile.
READER_HARNESSES = ("claude-code", "codex")
# The reader's wire labels an explicit file of no known format "unknown"; the reader
# accepts that label so it can report the file as an unknown format.
READER_WIRE = READER_HARNESSES + ("unknown",)
OVERRIDES = {"claude-code": "OBS_CLAUDE_PROJECTS", "codex": "OBS_CODEX_SESSIONS",
             "agy": "OBS_AGY_BRAIN", "pi": "OBS_PI_SESSIONS"}


CHECKOUT = Path(__file__).resolve().parents[3]


def configured_roots(env, checkout, *, harnesses=HARNESSES):
    """Apply OBS configuration to the producer's home-relative root declarations."""
    home = Path(env.get("HOME", "~")).expanduser()
    declarations = decoder.capabilities(env, checkout)['harnesses']
    roots = []
    for harness in harnesses:
        paths = declarations[harness]['discovery']['default_roots']
        if (not isinstance(paths, list) or not paths or any(
                not isinstance(p, str) or not p or Path(p).is_absolute() or '..' in Path(p).parts
                for p in paths)):
            raise decoder.DecoderError(f'Invalid declared roots for {harness}')
        override = env.get(OVERRIDES[harness])
        if override and harness == 'codex':
            # HQ discovers from its package directory. Keep the caller's logical store paths.
            selected = [Path(path).absolute() for path in override.split(os.pathsep) if path]
        elif override:
            selected = [override]
        else:
            selected = [home / path for path in paths]
        roots.extend({'harness': harness, 'path': str(path)} for path in selected)
    return roots


def store_origin(env, harness) -> str:
    """How `configured_roots` chose this harness's roots in `env`: `override` when its OBS_*
    variable is set (non-empty), else `default`, the producer's declared home-relative roots."""
    return "override" if env.get(OVERRIDES[harness]) else "default"


def store_roots(env, *, discovered=None, harnesses=HARNESSES) -> dict[str, list[Path]]:
    """Return each selected harness's configured or discovered roots."""
    rows = (configured_roots(env, CHECKOUT, harnesses=harnesses) if discovered is None else
            [row for row in discovered if row['object'] == 'root'])
    return {harness: [Path(row['path']) for row in rows if row['harness'] == harness]
            for harness in harnesses}


def discover(env, checkout, *, roots=None, harnesses=HARNESSES, since_ms: int | None = None):
    """HQ owns locations and enumeration; OBS overrides replace their populations.
    Without explicit roots, only the selected harnesses' configured roots are listed."""
    if roots is None:
        roots = configured_roots(env, checkout, harnesses=harnesses)
    return decoder.discover(env, checkout, roots=roots, harnesses=harnesses, since_ms=since_ms)


def discovered_files(discovered):
    """Keep the producer's selected population, failing visibly on incomplete listings."""
    files = {}
    for row in discovered:
        if row["object"] == "root":
            if row["state"] not in ("searched", "absent") or row.get("errors"):
                raise decoder.DecoderError(f"Store discovery failed for {row['path']}: {row.get('first_errors', row['state'])}")
        elif row["object"] == "file":
            if row["state"] not in ("listed", "vanished"):
                raise decoder.DecoderError(f"Store source failed for {row['path']}: {row.get('error', row['state'])}")
            if row.get("copy") is None:
                files[Path(row["path"])] = row
    return files


def worktrees(roots) -> dict[str, list[Path] | None]:
    """Every root's worktrees, or None for a root whose git-worktree listing failed."""
    found = {}
    for prefix, root in roots.items():
        result = subprocess.run(
            ["git", "-C", str(root), "worktree", "list", "--porcelain"],
            text=True, capture_output=True, check=False,
        )
        if result.returncode and (root / ".git").exists():
            found[prefix] = None
            continue
        found[prefix] = [Path(line[9:]).resolve() for line in result.stdout.splitlines()
                         if line.startswith("worktree ")]
    return found
