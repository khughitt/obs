"""HQ store declarations, obs overrides, and normalized transcript discovery."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess

from obs import decoder


# obs's one harness registry: every harness obs indexes, reports and selects with
# --harness. HQ's pinned decoder owns each harness's native records; what obs keeps per
# harness is listed here, so adding a harness starts in this file.
HARNESSES = ("claude-code", "codex", "agy", "pi")
LABELS = {"claude-code": "Claude Code", "codex": "Codex", "agy": "Antigravity", "pi": "Pi"}
# Reader support follows a separate producer profile.
READER_HARNESSES = ("claude-code", "codex")
# The harnesses the decoder has no reader profile for yet, each with the obs task that
# adds it to session-logs.
READER_PENDING = {"agy": "obs-b09712", "pi": "obs-cf54d7"}
# The reader's wire labels an explicit file of no known format "unknown"; the reader
# accepts that label so it can report the file as an unknown format.
READER_WIRE = READER_HARNESSES + ("unknown",)
OVERRIDES = {"claude-code": "OBS_CLAUDE_PROJECTS", "codex": "OBS_CODEX_SESSIONS",
             "agy": "OBS_AGY_BRAIN", "pi": "OBS_PI_SESSIONS"}


CHECKOUT = Path(__file__).resolve().parents[3]


@dataclass(frozen=True)
class Store:
    harness: str
    home: str
    profile: str
    kind: str
    home_path: Path
    path: Path


def _absolute_path(value):
    if not isinstance(value, str) or "\0" in value:
        raise ValueError("expected an absolute path")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("expected an absolute path without '..'")
    return path


def declared_roots(env, harnesses) -> list[Store]:
    """Read schema 1 from HQ without looking for directories on disk."""
    command = ["hq", "homes", "--json"]
    try:
        result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=10)
        if result.returncode:
            raise ValueError(result.stderr.strip() or f"exit {result.returncode}")
        payload = json.loads(result.stdout)
        if not isinstance(payload, dict) or type(payload.get("schema")) is not int or payload["schema"] != 1:
            raise ValueError("expected registry schema 1")
        homes = payload.get("homes")
        if not isinstance(homes, dict) or not homes:
            raise ValueError("expected a nonempty homes object")
        by_harness = {harness: [] for harness in HARNESSES}
        paths = set()
        for name, entry in homes.items():
            try:
                harness = entry["harness"]
                profile = entry["profile"]
                home = _absolute_path(entry["path"])
                kinds = ("live", "archived") if harness == "codex" else ("live",)
                stores = entry["stores"]
                if (not name or name == "file" or any(char in name for char in ":/\0")
                        or harness not in HARNESSES or profile not in ("personal", "work")
                        or not isinstance(stores, dict) or set(stores) != set(kinds)):
                    raise ValueError("invalid home name, harness, profile or store kinds")
                for kind in kinds:
                    path = _absolute_path(stores[kind])
                    if path == home or not path.is_relative_to(home) or path in paths:
                        raise ValueError(f"store {path} must be unique and lie under its declared home")
                    paths.add(path)
                    by_harness[harness].append(Store(harness, name, profile, kind, home, path))
            except (TypeError, KeyError, ValueError) as error:
                raise ValueError(f"home {name!r}: {error}") from error
        for harness in harnesses:
            if not by_harness[harness]:
                raise ValueError(f"no declared stores for {harness}")
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        raise decoder.DecoderError(f"hq homes --json: {error}") from error
    return [root for harness in harnesses for root in by_harness[harness]]


def configured_roots(env, *, harnesses=HARNESSES):
    """Replace a harness's HQ stores when its OBS override is set."""
    defaults = tuple(harness for harness in harnesses if not env.get(OVERRIDES[harness]))
    declarations = declared_roots(env, defaults) if defaults else []
    roots = []
    for harness in harnesses:
        override = env.get(OVERRIDES[harness])
        if override and harness == 'codex':
            # HQ discovers from its package directory. Keep the caller's logical store paths.
            selected = [Path(path).absolute() for path in override.split(os.pathsep) if path]
            if not selected:
                raise decoder.DecoderError(f"{OVERRIDES[harness]} contains no store paths")
        elif override:
            selected = [override]
        else:
            selected = [root.path for root in declarations if root.harness == harness]
        roots.extend({'harness': harness, 'path': str(path)} for path in selected)
    return roots


def store_origin(env, harness) -> str:
    """How `configured_roots` chose this harness's roots in `env`: `override` when its OBS_*
    variable is set (non-empty), else `default`, the stores declared by HQ."""
    return "override" if env.get(OVERRIDES[harness]) else "default"


def store_roots(env, *, discovered=None, harnesses=HARNESSES) -> dict[str, list[Path]]:
    """Return each selected harness's configured or discovered roots."""
    rows = (configured_roots(env, harnesses=harnesses) if discovered is None else
            [row for row in discovered if row['object'] == 'root'])
    return {harness: [Path(row['path']) for row in rows if row['harness'] == harness]
            for harness in harnesses}


def discover(env, checkout, *, roots=None, harnesses=HARNESSES, since_ms: int | None = None):
    """HQ owns locations and enumeration; OBS overrides replace their populations.
    Without explicit roots, only the selected harnesses' configured roots are listed."""
    if roots is None:
        roots = configured_roots(env, harnesses=harnesses)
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
