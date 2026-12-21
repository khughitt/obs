"""Place indexed write groups in uninterrupted stamped ownership windows."""

from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from obs.collect._subjects import Target, Unknown
from obs.decoder import proof
from obs.index import db
from obs.outcomes import derive
from obs.work import claims


@dataclass(frozen=True)
class Scope:
    task: str
    holder: str
    start: int
    cutoff: int


class Ownership:
    def __init__(self, events, parents, now, commands=()):
        self.parents = parents
        windows = claims.windows(events, commands, lambda _: now)
        self.held = claims.Holding(windows, {})
        starts = defaultdict(set)
        closes = set()
        for event in events:
            key = event["task_id"], event["at_ms"] // 1000
            if event["kind"] in ("start", "resume"):
                starts[key].add(event["session_key"])
            elif event["kind"] in ("park", "close"):
                closes.add(key)
        self.ties = {k for k, holders in starts.items() if len(holders) > 1 or k in closes}

    def scope(self, task, cutoff):
        found = [w for w in self.held.by_task.get(task, ())
                 if w["evidence"] == "observed" and w["start_ms"] < cutoff <= w["end_ms"]]
        if len(found) != 1:
            raise Unknown("incomplete")
        window, = found
        second = window["start_ms"] // 1000
        if ((task, second) in self.ties or window["ended_by"] != "end" and
                window["end_ms"] // 1000 == cutoff // 1000):
            raise Unknown("incomplete")
        return Scope(task, window["session"], (second + 1) * 1000, cutoff)

    def eligible(self, scope, session, start, end):
        if not scope.start <= start <= end < scope.cutoff:
            return False
        chain = set()
        while session:
            if session in chain:
                return False
            chain.add(session)
            parents = self.parents.get(session, set())
            if len(parents) > 1:
                return False
            session = next(iter(parents), None)
        if scope.holder not in chain:
            return False
        return all(w["task_id"] == scope.task for key in chain for w in self.held.by_session.get(key, ())
                   if w["start_ms"] <= end and w["end_ms"] >= start)


@dataclass(frozen=True)
class Selection:
    target: Target
    absolute: str
    scope: Scope
    writes: tuple


def _rows(conn, sql, args=()):
    cursor = conn.execute(sql, args)
    columns = [col[0] for col in cursor.description]
    for row in cursor:
        yield dict(zip(columns, row))


def unlinked(row):
    return (db.DECODER_EXTRACTOR == f"decoder:{proof.PIN}"
            and row["extractors"] == db.extractor_stamp("codex") and not row["has_call"]
            and row["harness"] == "codex" and row["status"] == "ok" and row["tool"] is None
            and row["call_id"].startswith("exec-") and len(row["call_id"]) > 5)


def group_id(write):
    return tuple(write[k] for k in ("file_id", "harness", "session_id", "call_id"))


def _canonical(canon, harness, session):
    key = f"{harness}:{session}"
    return canon.get(key, key)


def _checkout_roots(repository, digest, checkouts):
    """Choose root spellings from trusted placement before looking at any write."""
    if not digest:
        return repository, {repository}
    roots = {Path(path).resolve() for path in checkouts}
    matches = [p for p in roots if sha256(str(p).encode()).hexdigest() == digest]
    if len(matches) != 1:
        raise Unknown("incomplete")
    root, = matches
    aliases = {root}
    # A storage link can outlive a deleted checkout. Never resolve a descendant
    # supplied by an indexed write, even when it points back to this same root.
    logical = repository / ".worktrees"
    storage = logical.resolve()
    if root != repository and storage in root.parents:
        alias = logical / root.relative_to(storage)
        if alias.resolve() == root:
            aliases.add(alias)
    return root, aliases


class _Aliases:
    """Recover the checkout prefix of a recorded path, without resolving its relative part."""

    def __init__(self, conn):
        self.recorded = defaultdict(set)
        self.files = defaultdict(set)
        self.resolved = {}
        for raw, project, checkout, relative in conn.execute("""
                SELECT input, json_extract(result,'$.root'), json_extract(result,'$.worktree'),
                       json_extract(result,'$.relpath') FROM names
                WHERE json_extract(result,'$.status')='resolved' AND json_extract(result,'$.kind')='path'"""):
            if not project or relative is None or not raw.startswith("/"):
                continue
            self.files[Path(checkout or project), relative].add(raw)
            suffix = "/" + relative if relative else ""
            if raw.endswith(suffix):
                prefix = Path(raw.removesuffix(suffix))
                self.recorded[prefix].add(Path(checkout or project))

    def _resolve(self, path):
        if path not in self.resolved:
            try:
                self.resolved[path] = path.resolve()
            except (OSError, RuntimeError, ValueError):
                self.resolved[path] = None
        return self.resolved[path]

    def match(self, raw, relative, repository, root, placements, boundaries):
        """True for the reviewed file, False for a confirmed other place, None when unproven.

        Only the spelling the writer used can rule a write out, and only from the nearest root
        that Git or the registry lists. Resolver answers and current links can block credit on
        the reviewed file. They can change later, so they never rule a write out.
        """
        path, suffix = Path(raw), "/" + relative
        plain = str(path) == raw and ".." not in path.parts
        candidate = Path(raw.removesuffix(suffix) or "/") if plain and raw.endswith(suffix) else None
        recorded = self.recorded.get(candidate, set())
        if candidate in placements:
            return True if not recorded or recorded == {root} else None
        reached = (root in recorded or raw in self.files.get((root, relative), ())
                   or self._resolve(path) == self._resolve(root / relative))
        home = next((p for p in path.parents if p in boundaries), None)
        listed = home is not None and not (home == repository and path.is_relative_to(repository / ".worktrees"))
        if listed or candidate is None:
            return None if reached else False
        verified = recorded == {root} and self._resolve(candidate) == root
        return True if verified and self._through_project(candidate, repository, placements) else None

    def _through_project(self, candidate, repository, placements):
        """Whether an alias of the project itself leads to a known spelling of the root."""
        return any(self._resolve(p) == repository and repository / candidate.relative_to(p) in placements
                   for p in (candidate, *candidate.parents))


class Index:
    """One pass over path locators. Only load full operations for matching files."""

    @classmethod
    def load(cls, conn, now, boundaries=()):
        canon = derive.canonical_sessions(conn)
        events = list(_rows(conn, """SELECT task_id, at_ms, kind, session_key FROM task_events
            WHERE kind IN ('start','resume','park','close') ORDER BY task_id, note_index"""))
        for event in events:
            key = event["session_key"]
            event["session_key"] = canon.get(key, key)
        parents = defaultdict(set)
        for h, sid, parent in conn.execute("SELECT harness,session_id,parent_session FROM sessions "
                                           "WHERE superseded_by IS NULL AND parent_session IS NOT NULL"):
            parents[_canonical(canon, h, sid)].add(_canonical(canon, h, parent))
        commands = [dict(session=_canonical(canon, h, sid), task_id=task, at_ms=at, verb=verb)
                    for h, sid, task, at, verb in conn.execute(
                        "SELECT harness,session_id,task_id,at_ms,verb FROM task_commands WHERE status='ok'")
                    if verb in claims.COMMAND_ACTIONS]
        return cls(conn, canon, Ownership(events, parents, now, commands), boundaries)

    def __init__(self, conn, canon, owners, boundaries=()):
        self.conn = conn
        self.canon = canon
        self.owners = owners
        self.boundaries = set(boundaries)
        self.aliases = _Aliases(conn)
        self.files_by_path = defaultdict(set)
        self.by_name = defaultdict(set)
        self.calls = defaultdict(set)
        for path, file_id, harness, call in conn.execute("SELECT path,file_id,harness,call_id FROM file_writes"):
            if path and path.startswith("/"):
                self.files_by_path[path].add(file_id)
                self.by_name[path.rsplit("/", 1)[-1]].add(path)
            self.calls[harness, call].add(file_id)
        self.loaded = set()
        self.operations = defaultdict(list)
        self.paths = defaultdict(list)
        self.turn_cache = {}

    def _load_file(self, file_id):
        if file_id in self.loaded:
            return
        for row in _rows(self.conn, """
                SELECT w.*, c.at_ms AS start, c.tool, c.response_id, c.result_bytes, c.duration_ms, c.is_error,
                       c.interrupted, c.exit_code, c.truncation, c.command_count, c.failure_mode,
                       EXISTS(SELECT 1 FROM tool_calls x WHERE x.file_id=w.file_id AND x.call_id=w.call_id) AS has_call,
                       t.model, t.effort, f.extractors, s.parent_session
                FROM file_writes w LEFT JOIN tool_calls c USING(file_id,harness,session_id,call_id)
                LEFT JOIN sessions s USING(file_id,harness,session_id)
                LEFT JOIN turns t USING(file_id,harness,session_id,response_id)
                LEFT JOIN files f ON f.file_id=w.file_id
                WHERE w.file_id=? ORDER BY w.call_id,w.seq""", (file_id,)):
            row["session"] = _canonical(self.canon, row["harness"], row["session_id"])
            row["duplicate"] = len(self.calls[row["harness"], row["call_id"]]) > 1
            self.operations[group_id(row)].append(row)
            self.paths[row["path"]].append(row)
        self.loaded.add(file_id)

    def group(self, write):
        return self.operations[group_id(write)]

    def turns(self, session):
        if session not in self.turn_cache:
            found = {}
            sources = {session} | {s for s, canonical in self.canon.items() if canonical == session}
            for source in sorted(sources):
                for file_id, response, at, model in self.conn.execute(
                        "SELECT file_id,response_id,at_ms,model FROM turns WHERE harness=? AND session_id=?",
                        source.split(":", 1)):
                    if response not in found or found[response][0] < file_id:
                        found[response] = file_id, at, model
            self.turn_cache[session] = [(at, model) for _, at, model in found.values()]
        return self.turn_cache[session]

    def select(self, task, root, targets, digest=None, checkouts=()):
        repository = root
        root, placements = _checkout_roots(repository, digest, checkouts)
        boundaries = self.boundaries | {repository, root}
        result = []
        for target in targets:
            scope = self.owners.scope(task, target.cutoff)
            absolute = str(root / target.path)
            writes = []
            named = self.by_name[target.path.rsplit("/", 1)[-1]] | self.aliases.files.get((root, target.path), set())
            for raw in sorted(named):
                match = self.aliases.match(raw, target.path, repository, root, placements, boundaries)
                if match is False:
                    continue
                for file_id in self.files_by_path.get(raw, ()):
                    self._load_file(file_id)
                for row in self.paths.get(raw, ()):
                    if row["status"] == "failed":
                        continue
                    at = row["at_ms"]
                    start = row["start"] if row["start"] is not None else at
                    end = max(start + (row["duration_ms"] or 0), at)
                    unbounded = (row["duration_ms"] is None or row["duration_ms"] < 0) and not unlinked(row)
                    if min(start, at) < scope.cutoff and (unbounded or end >= scope.start):
                        if match is None:
                            raise Unknown("incomplete")
                        writes.append(row)
            result.append(Selection(target, absolute, scope, tuple(writes)))
        return tuple(result)
