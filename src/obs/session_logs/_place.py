"""Where a session's transcripts are for the session-logs reader: the store roots
and their names, obs's index facts, normalized discovery, every candidate file for an id and
its availability. Read-only: it never writes to a store or to obs's state directory."""
from collections import defaultdict
from dataclasses import dataclass, field
import glob
import hashlib
import os
from pathlib import Path
import sqlite3
import stat

from obs.harness import stores
from obs.index import db
from obs.session_logs._lines import Place, lines
from obs import decoder

STALE_MS = 2 * 3_600_000  # twice the hourly index timer's period
NAMING_RULE = "home: HQ registry key; profile and store: declared by hq homes; ref path: home-relative"
RELATIONS = ("own", "child", "inherited", "alias", "mismatch")
_CHUNK = 1 << 20
OUTSIDE_SAMPLE = 20
# Reader identity has its own window; project header selection may stop earlier.
PEEK_LINES = 50  # how far a file is read for its own recorded identity


@dataclass(frozen=True)
class Root:
    harness: str
    home: str
    profile: str
    store: str
    path: Path
    home_path: Path
    env: dict = field(default_factory=dict, compare=False, repr=False)
    client: object = field(default=None, compare=False, repr=False)
    observed: dict = field(default_factory=dict, compare=False, repr=False)

    @property
    def label(self) -> str:
        return f"{self.home}:{self.path.relative_to(self.home_path).as_posix()}"


CHECKOUT = Path(__file__).resolve().parents[3]


def refusal(harness: str) -> str:
    """Why session-logs cannot read `harness` yet, naming the task that adds its reader."""
    return f"{stores.LABELS[harness]} session-logs needs reader support: {stores.READER_PENDING[harness]}"


def _unreadable_identity(row: dict) -> tuple[str, str] | None:
    """The session id a discovered file of a harness without a reader names, if any."""
    if row.get("object") != "file" or row.get("harness") not in stores.READER_PENDING:
        return None
    ident = row.get("filename_identity")
    value = ident.get("conversation") if isinstance(ident, dict) else None
    return (value, row["harness"]) if isinstance(value, str) else None


def roots(env: dict, client=None) -> list[Root]:
    """The decoder's ordered root and listing evidence, with obs's run context."""
    declarations = {str(store.path): store for store in stores.declared_roots(env, stores.HARNESSES)}
    requested = [{"harness": store.harness, "path": path} for path, store in declarations.items()]
    found = decoder.discover(env, CHECKOUT, roots=requested, harnesses=stores.HARNESSES)
    observed_roots = {row["path"]: row for row in found if row["object"] == "root"}
    if ({path: row["harness"] for path, row in observed_roots.items()}
            != {path: store.harness for path, store in declarations.items()}):
        raise decoder.DecoderError("The decoder did not report the HQ-declared store roots")
    unsupported = dict(ident for row in found if (ident := _unreadable_identity(row)) is not None)
    unsupported_homes = {store.home: store.harness for store in declarations.values()
                         if store.harness in stores.READER_PENDING}
    roots = []
    for path, entry in declarations.items():
        if entry.harness in stores.READER_HARNESSES:
            roots.append(Root(entry.harness, entry.home, entry.profile, entry.kind, entry.path,
                              entry.home_path, env, client,
                              {"root": observed_roots[path], "files": [], "unsupported_sessions": unsupported,
                               "unsupported_homes": unsupported_homes}))
    for row in found:
        if row["object"] == "file":
            root = _root_of(Path(row["path"]), roots)
            if root is not None and row["harness"] == root.harness:
                root.observed["files"].append(row)
    return roots


class StateDirError(Exception):
    pass


class UnsupportedHome(ValueError):
    pass


def require_readable_homes(homes, roots):
    unreadable = roots[0].observed.get("unsupported_homes", {}) if roots else {}
    for home in homes:
        if home in unreadable:
            raise UnsupportedHome(refusal(unreadable[home]))


def state_dir(given: str | None, env: dict) -> Path:
    """obs's rule (`obs._state_dir`): --state-dir, else $XDG_STATE_HOME/obs, else
    ~/.local/state/obs. A relative XDG_STATE_HOME is refused, as obs refuses it."""
    if given is not None:
        return Path(given)
    base = env.get("XDG_STATE_HOME")
    if base and not Path(base).is_absolute():
        raise StateDirError(f"XDG_STATE_HOME must be absolute, not {base!r}")
    home = Path(env["HOME"]) if env.get("HOME") else Path.home()
    return (Path(base) if base else home / ".local/state") / "obs"


@dataclass
class IndexFacts:
    state: str
    reason: str
    schema: int | None
    last_complete_run_ms: int | None
    coverage_start: dict[Path, int | None] = field(default_factory=dict)
    files: dict[str, dict] = field(default_factory=dict)
    sessions: list[dict] = field(default_factory=list)
    task_rows: dict[str, list[dict]] = field(default_factory=dict)
    # File rows under no root this environment names (an index built with another HOME):
    # never placed, only counted, with the first OUTSIDE_SAMPLE paths kept.
    rows_outside_roots: int = 0
    outside_root_paths: list[str] = field(default_factory=list)
    unsupported_sessions: dict[str, str] = field(default_factory=dict)


_FILES = ("SELECT file_id, harness, path, read_path, missing_since_ms, byte_offset, size, "
          "indexed_at_ms, span_sha256, span_stable, CASE WHEN harness = 'codex' THEN "
          "json_extract(parser_state, '$.identity.thread_id') END AS thread_id FROM files "
          "WHERE harness IN ({})")
_SESSIONS = ("SELECT file_id, harness, session_id, parent_session, subagent, start_ms, end_ms, "
             "cwd FROM sessions WHERE harness IN ({})")
_TASKS = ("SELECT file_id, harness, session_id, call_id, seq, at_ms, verb, task_id, status "
          "FROM task_commands WHERE task_id IN ({}) ORDER BY task_id, at_ms, file_id, call_id, seq")


def _unusable(state: str, reason: str, roots: list[Root], schema: int | None = None) -> IndexFacts:
    return IndexFacts(state, reason, schema, None, {root.path: None for root in roots})


def _user_version(path: Path) -> int | None:
    try:
        conn = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)
        try:
            return conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _root_of(path: Path, roots: list[Root]) -> Root | None:
    parts = path.parts  # a parts prefix: Path.is_relative_to is slow over every index row
    held = [root for root in roots if parts[:len(root.path.parts)] == root.path.parts]
    return max(held, key=lambda root: len(root.path.parts)) if held else None


def root_for_ref(home: str, relpath: str, roots: list[Root]) -> Root | None:
    """Locate the most specific declared store covering a home-relative ref."""
    parents = Path(relpath).parents
    held = [root for root in roots if root.home == home
            and root.path.relative_to(root.home_path) in parents]
    return max(held, key=lambda root: len(root.path.parts), default=None)


def read_index(obs_state: Path, now_ms: int, roots: list[Root], task_ids: list[str]) -> IndexFacts:
    """Every index fact a run needs, read in one snapshot before any walk."""
    path = Path(obs_state) / "index.sqlite"
    if not path.is_file():
        return _unusable("absent", f"no index.sqlite in {obs_state}", roots)
    try:
        conn = db.open_index_readonly(Path(obs_state))
    except ValueError as error:
        return _unusable("unsupported_schema", str(error), roots, _user_version(path))
    except sqlite3.Error as error:
        return _unusable("unreadable", f"{type(error).__name__}: {error}", roots)
    try:
        conn.row_factory = sqlite3.Row
        with db.read_snapshot(conn):
            # The index also holds harnesses this reader has no profile for; their rows
            # are neither its candidates nor evidence about its roots.
            read = ", ".join("?" for _ in stores.READER_HARNESSES)
            files = {row["path"]: dict(row)
                     for row in conn.execute(_FILES.format(read), stores.READER_HARNESSES)}
            sessions = [dict(row)
                        for row in conn.execute(_SESSIONS.format(read), stores.READER_HARNESSES)]
            unsupported = dict(conn.execute(
                f"SELECT DISTINCT session_id, harness FROM sessions WHERE harness NOT IN ({read})",
                stores.READER_HARNESSES).fetchall())
            last = conn.execute(
                "SELECT MAX(finished_ms) FROM index_runs WHERE complete = 1").fetchone()[0]
            task_rows = {task_id: [] for task_id in task_ids}
            if task_ids:
                query = _TASKS.format(", ".join("?" for _ in task_ids))
                for row in conn.execute(query, list(task_ids)):
                    task_rows[row["task_id"]].append(dict(row))
    except sqlite3.Error as error:
        return _unusable("unreadable", f"{type(error).__name__}: {error}", roots)
    finally:
        conn.close()
    coverage = {root.path: None for root in roots}
    outside = []
    for row in files.values() if roots else ():
        root = _root_of(Path(row["path"]), roots)
        if root is None:
            outside.append(row["path"])
            continue
        start = coverage[root.path]
        coverage[root.path] = (row["indexed_at_ms"] if start is None
                               else min(start, row["indexed_at_ms"]))
    if last is None:
        state, reason = "stale", "the index records no complete run"
    elif now_ms - last > STALE_MS:
        state = "stale"
        reason = f"the last complete run ended {(now_ms - last) // 60_000} minutes ago"
    else:
        state, reason = "used", ""
    return IndexFacts(state, reason, db.CURRENT_SCHEMA, last, coverage, files, sessions,
                      task_rows, len(outside), sorted(outside)[:OUTSIDE_SAMPLE], unsupported)


def unreadable_session(session_id: str, roots: list[Root], facts: IndexFacts) -> str | None:
    """The harness without a reader whose discovered or indexed session `session_id` names."""
    for known in (facts.unsupported_sessions,
                  *(root.observed.get("unsupported_sessions", {}) for root in roots)):
        if session_id in known:
            return known[session_id]
    return None


@dataclass
class Listing:
    roots: list[dict]
    files: list[Path]
    aliases: list[Path]
    skipped_by_mtime: int


def root_state(root: Root) -> tuple[str, OSError | None]:
    """Generic directory availability; transcript listing belongs to the decoder."""
    try:
        info = os.stat(root.path)
    except FileNotFoundError:
        return "absent", None
    except OSError as error:
        return "unreadable", error
    if not stat.S_ISDIR(info.st_mode):
        return "unreadable", NotADirectoryError(f"{root.path} is not a directory")
    return "searched", None


def _discover(roots):
    if not roots:
        return []
    return decoder.discover(roots[0].env, CHECKOUT,
                            roots=[{"harness": root.harness, "path": str(root.path)} for root in roots], harnesses=stores.HARNESSES)


def _coverage_entry(root: Root, row: dict) -> dict:
    entry = {key: value for key, value in row.items()
             if key not in {"schema", "decoder", "object", "path", "aliases"}}
    entry.update(home=root.home, profile=root.profile, store=root.store, files=0, bytes=0)
    return entry


def list_files(roots: list[Root], since_ms: int | None, fresh=True) -> Listing:
    """Apply the reader's mtime selection to normalized discovery evidence."""
    evidence = _discover(roots) if fresh else [item for root in roots
        for item in [root.observed["root"], *root.observed["files"]]]
    declared = {str(root.path): root for root in roots}
    entries, files, aliases, skipped = [], [], [], 0
    for row in evidence:
        if row["object"] == "root":
            entries.append(_coverage_entry(declared[row["path"]], row))
            aliases.extend(Path(item["path"]) for item in row.get("aliases", []))
            continue
        root = _root_of(Path(row["path"]), roots)
        entry = entries[next(n for n, item in enumerate(roots) if item.path == root.path)]
        if since_ms is not None and row.get("mtime_ns") is not None and row["mtime_ns"] // 1_000_000 < since_ms:
            skipped += 1
            continue
        files.append(Path(row["path"]))
        entry["files"] += 1
        entry["bytes"] += row.get("size") or 0
    return Listing(entries, files, aliases, skipped)


def discovery_states(roots):
    """Coverage for id lookup uses the same normalized root observations."""
    return [dict(_coverage_entry(root, root.observed["root"]), root=root.label) for root in roots]


def _output(path: Path, root: Root, size: int):
    source = {"path": str(path), "size": size, "read_path": str(path.absolute()), "state": None}
    args = [{"harness": root.harness, "path": str(root.path)}]
    if root.client is not None:
        output = root.client.request([source], roots=args, cross_file=False)[0]
        root.client.held.pop(source["path"], None)
        return output
    with decoder.Client(root.env, CHECKOUT, harnesses=stores.READER_WIRE) as client:
        return client.request([source], roots=args, cross_file=False)[0]


def _filename(path: Path, roots: list[Root]) -> dict | None:
    root = _root_of(path, roots)
    if root is None:
        return None
    for row in [*root.observed["files"], *root.observed["root"].get("aliases", [])]:
        if row["path"] == str(path):
            return row
    return _output(path, root, 0).objects["file"]


def filename_identity(path: Path, roots: list[Root]) -> dict | None:
    item = _filename(path, roots)
    return item["filename_identity"] if item is not None else None


def path_facts(path: Path, roots: list[Root]) -> dict:
    item = _filename(path, roots)
    if item is None:
        raise ValueError(f"{path} is under no store root")
    return item["path_facts"]


def place_of(path: Path, roots: list[Root], store: str | None = None) -> Place:
    """The logical place of a path under a root, whether or not the file exists; the ref
    path is relative to the declared home directory."""
    root = _root_of(path, roots)
    if root is None:
        raise ValueError(f"{path} is under no store root")
    return Place(root.harness, root.home, root.profile, store or root.store,
                 path.relative_to(root.home_path).as_posix(), path)


@dataclass
class Candidate:
    place: Place
    relation: str
    identity: str
    identity_basis: str
    state: str
    missing_since_ms: int | None
    read_path: Path | None
    file_id: int | None
    target: Path | None = None  # an alias's link target, never read
    path_facts: dict | None = None


def _check_id(session_id: str) -> None:
    if not session_id or "/" in session_id or ":" in session_id or session_id in (".", "..") or "\0" in session_id:
        raise ValueError(f"{session_id!r} is not a session id")


def _native(session_id: str, roots: list[Root]) -> set[Path]:
    """Select candidate names from the decoder's complete native listing."""
    if roots and all(root.client is None for root in roots):
        evidence = _discover(roots)
        for root in roots:
            root.observed["root"] = next(row for row in evidence
                if row["object"] == "root" and row["path"] == str(root.path))
            root.observed["files"] = [row for row in evidence if row["object"] == "file"
                and _root_of(Path(row["path"]), roots) == root]
    found = set()
    for root in roots:
        for item in [*root.observed["files"], *root.observed["root"].get("aliases", [])]:
            path = Path(item["path"])
            lookup = item.get("filename_lookup")
            if lookup is not None and session_id in lookup["session_ids"]:
                found.add(path)
    return found


def _peek_identity(path: Path, harness: str, root: Root) -> str | None:
    """The historical first-50-lines policy over a normalized identity observation."""
    size = sum(len(line.raw) for _n, line in zip(range(PEEK_LINES), lines(path, os.stat(path).st_size)))
    output = _output(path, root, size)
    if output.status == "vanished":
        raise FileNotFoundError(str(path))
    if output.status == "unreadable":
        raise PermissionError(str(path))
    identity = output.objects["session"]["header"].get("recorded_identity")
    return identity["session"] if identity is not None and identity["line"] <= PEEK_LINES else None


def _identity(path: Path, root: Root, row: dict | None, source: Path | None, naming: dict | None) -> tuple[str, str]:
    """The file's own identity. Claude: the file name (a child's is `agent-<id>`).
    Codex: the first session_meta's id read from the file when it is readable, else the
    index's record of it (parser_state), else the rollout's file name."""
    # Retained reader measurement policy: recorded identity, then declared index metadata, then naming.
    if root.harness == "codex":
        if source is not None:
            recorded = _peek_identity(source, "codex", root)
            if recorded:
                return recorded, "session_meta"
        if row and row.get("thread_id"):
            return row["thread_id"], "index"
        claimed = filename_identity(path, [root])
        return (claimed["thread"] if claimed else path.stem), "file_name"
    return naming["session"], "file_name"


def _recorded(root: Root, rows: list[dict], source: Path | None, identity: str,
              basis: str) -> tuple[str, str]:
    """A mismatch's identity: what the file itself records, else what the index holds for
    it. A Codex identity is already the recorded one."""
    if root.harness == "codex":
        return identity, basis
    if source is not None:
        recorded = _peek_identity(source, "claude-code", root)
        if recorded:
            return recorded, "session_id"
    if rows:
        return rows[0]["session_id"], "index"
    return identity, basis


def _relation(path: Path, root: Root, identity: str, session_id: str, wanted: set[str],
              rows: list[dict], naming: dict | None) -> str | None:
    if path.is_symlink():
        return "alias"
    if identity in wanted:
        return "own"
    if naming is not None and naming["subagent"] and naming["parent"] == session_id:
        return "child"
    if any(row["session_id"] == identity and row["parent_session"] == session_id for row in rows):
        return "child"
    if any(row["session_id"] in wanted for row in rows):
        return "inherited"
    return None


def _readable(path: Path) -> bool:
    try:
        with open(path, "rb"):
            return True
    except OSError:
        return False


def _availability(path: Path, roots: list[Root], row: dict | None) -> tuple[str, Place, Path | None]:
    """The state, the place, and the file to read (None when none can be read). A
    missing file's readable `read_path` copy is read as `store: replayed` under the
    logical path; a link is never read."""
    place = place_of(path, roots)
    if path.is_symlink():
        return ("readable" if path.exists() else "missing"), place, None
    if not os.path.lexists(path):
        if row is not None and row.get("read_path"):
            copy = Path(row["read_path"])
            if _readable(copy):
                replayed = Place(place.harness, place.home, place.profile, "replayed",
                                 place.relpath, copy)
                return ("changed" if changed(copy, row) else "readable"), replayed, copy
        return "missing", place, None
    if not _readable(path):
        return "unreadable", place, None
    return ("changed" if row is not None and changed(path, row) else "readable"), place, path


def candidates(session_id: str, roots: list[Root], facts: IndexFacts) -> list[Candidate]:
    """Every candidate file for an id from the native walk and the index: own
    first, then child, inherited, alias and mismatch, each in root order. A `mismatch` is a
    file a source matched whose own identity bears no relation to the id (a rollout named
    for the id that records another): listed, never read as the session. Without a usable
    index the facts are empty, so Codex children and gone files are not listed. Index rows
    under no root are not placed; IndexFacts counts them."""
    _check_id(session_id)
    # Public query aliases apply to identity claims, independently of filenames.
    agent = session_id[len("agent-"):] if session_id.startswith("agent-") else session_id
    wanted = {session_id, f"agent-{agent}"}
    by_id = {row["file_id"]: row for row in facts.files.values()
             if _root_of(Path(row["path"]), roots) is not None}
    rows_of = defaultdict(list)
    for row in facts.sessions:
        rows_of[row["file_id"]].append(row)
    paths = {str(path): path for path in _native(session_id, roots)}
    for file_id, rows in rows_of.items():
        row = by_id.get(file_id)
        if row is None:
            continue
        own = row.get("thread_id")
        # A parent named on a Codex file's inherited session_meta is its ancestor's, not its own.
        if any(r["session_id"] in wanted or (r["parent_session"] == session_id
                                             and (own is None or r["session_id"] == own))
               for r in rows):
            paths.setdefault(row["path"], Path(row["path"]))
    for row in by_id.values():
        if row.get("thread_id") == session_id:
            paths.setdefault(row["path"], Path(row["path"]))

    order = {root.path: n for n, root in enumerate(roots)}
    found = []
    for text, path in paths.items():
        root = _root_of(path, roots)  # every gathered path lies under a root
        row = facts.files.get(text)
        rows = rows_of.get(row["file_id"], []) if row else []
        naming = path_facts(path, roots)
        try:
            state, place, source = _availability(path, roots, row)
            identity, basis = _identity(path, root, row, source, naming)
            relation = _relation(path, root, identity, session_id, wanted, rows, naming)
            if relation is None:
                relation = "mismatch"
                identity, basis = _recorded(root, rows, source, identity, basis)
            target = path.parent / path.readlink() if relation == "alias" else None
        except OSError as error:
            state = "vanished" if isinstance(error, FileNotFoundError) else "unreadable"
            place = place_of(path, roots)
            identity, basis = _identity(path, root, row, None, naming)
            relation = _relation(path, root, identity, session_id, wanted, rows, naming) or "mismatch"
            target = None
        alias = relation == "alias"
        candidate = Candidate(
            place, relation, identity, basis, state,
            row["missing_since_ms"] if row else None,
            Path(row["read_path"]) if row and row.get("read_path") and not alias else None,
            row["file_id"] if row else None,
            target=target, path_facts=naming)
        found.append(((RELATIONS.index(relation), order[root.path], place.relpath), candidate))
    return [candidate for _key, candidate in sorted(found, key=lambda pair: pair[0])]


def _size_at_open(path: Path) -> int:
    with open(path, "rb") as handle:
        return os.fstat(handle.fileno()).st_size


def open_listed(path: Path, roots: list[Root]) -> tuple[Path, int] | None:
    """The path read and its size at open. A listed file gone since the listing is looked
    for once, by name, in its home's other Codex root (a rollout can move to or from the
    archive mid-run); None means it vanished. Other errors propagate."""
    try:
        return path, _size_at_open(path)
    except FileNotFoundError:
        if os.path.lexists(path):
            raise
    root = _root_of(path, roots)
    if root is None or root.harness != "codex":
        return None
    for other in roots:
        if other.harness != "codex" or other.home != root.home or other.path == root.path:
            continue
        for moved in sorted(other.path.glob("**/" + glob.escape(path.name))):
            if moved.is_symlink():
                continue
            try:
                return moved, _size_at_open(moved)
            except FileNotFoundError:
                continue
    return None


def changed(path: Path, row: dict) -> bool:
    """Whether the bytes up to the row's `byte_offset` no longer hash to its `span_sha256`
    (SHA-256 over exactly the indexed complete lines). Only a `span_stable` row is checked;
    a file now shorter than the span has changed."""
    if not row.get("span_stable") or not row.get("span_sha256"):
        return False
    hasher = hashlib.sha256()
    remaining = row["byte_offset"]
    with open(path, "rb") as handle:
        while remaining:
            chunk = handle.read(min(_CHUNK, remaining))
            if not chunk:
                return True
            hasher.update(chunk)
            remaining -= len(chunk)
    return hasher.hexdigest() != row["span_sha256"]
