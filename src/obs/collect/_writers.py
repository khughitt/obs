"""Place indexed write groups in uninterrupted stamped ownership windows."""

from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import os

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


class Index:
    """One pass over path locators. Only load full operations for matching files."""

    @classmethod
    def load(cls, conn, now):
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
        return cls(conn, canon, Ownership(events, parents, now, commands))

    def __init__(self, conn, canon, owners):
        self.conn = conn
        self.canon = canon
        self.owners = owners
        self.by_name = defaultdict(lambda: defaultdict(set))
        self.calls = defaultdict(set)
        for path, file_id, harness, call in conn.execute("SELECT path,file_id,harness,call_id FROM file_writes"):
            if path and path.startswith("/"):
                self.by_name[os.path.basename(path)][path].add(file_id)
            self.calls[harness, call].add(file_id)
        self.loaded = set()
        self.operations = defaultdict(list)
        self.paths = defaultdict(list)
        self.turn_cache = {}
        self.paths_resolved = {}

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

    def _resolved(self, path):
        if path not in self.paths_resolved:
            try:
                self.paths_resolved[path] = str(Path(path).resolve())
            except (OSError, RuntimeError, ValueError):
                self.paths_resolved[path] = None
        return self.paths_resolved[path]

    def select(self, task, root, targets, digest=None, checkouts=()):
        if digest:
            roots = {str(Path(path).resolve()) for path in checkouts}
            matches = [d for d in roots if sha256(d.encode()).hexdigest() == digest]
            if len(matches) != 1:
                raise Unknown("incomplete")
            root = Path(matches[0])
        result = []
        for target in targets:
            scope = self.owners.scope(task, target.cutoff)
            absolute = str(root / target.path)
            aliases = set()
            for raw, files in self.by_name[os.path.basename(target.path)].items():
                # Verify only the checkout alias. Today's links below it cannot rename an old write.
                suffix = "/" + target.path
                if not raw.endswith(suffix) or raw.startswith("//") or os.path.normpath(raw) != raw:
                    continue
                candidate = raw[:-len(suffix)] or "/"
                if raw == absolute or (not Path(candidate).is_relative_to(root)
                                       and self._resolved(candidate) == str(root)):
                    aliases.add(raw)
                    for file_id in files:
                        self._load_file(file_id)
            writes = []
            for raw in sorted(aliases):
                for row in self.paths[raw]:
                    if row["status"] == "failed":
                        continue
                    at = row["at_ms"]
                    start = row["start"] if row["start"] is not None else at
                    end = max(start + (row["duration_ms"] or 0), at)
                    unbounded = (row["duration_ms"] is None or row["duration_ms"] < 0) and not unlinked(row)
                    if min(start, at) < scope.cutoff and (unbounded or end >= scope.start):
                        writes.append(row)
            result.append(Selection(target, absolute, scope, tuple(writes)))
        return tuple(result)
