"""Execution-environment queries over the index: one session's harness facts, initial
instruction hashes, tool identities and declared tools (`show`), the sessions of a window
grouped by one component's value (`diff`), and the components a window holds
(`components`). They only read the index.

Every value is a leaf `{value, class, basis, at_ms, reason}`. A known value has the
evidence class `observed`, `claimed` or `inferred` and `reason` null. An unknown one has
class `unknown`, its `value` names the outcome (`unknown`, `not_observed`, `unbound`,
`association_unknown`, `declared_unobserved`, ...) and `reason` says why. A session's own
stamps and the host baseline stay apart everywhere: a baseline observation never stands for
a session's own value, and never joins a stamped group."""

from collections import defaultdict
import json
import os
import sqlite3

from obs.environment import declarations, sample
from obs.index import db
from obs.intervals import union
from obs.views import apply
from obs.work import activity

# The measured instruction pieces (spec §5.2): Claude's prompt_snapshot embeds per-session
# values, and every other kind is outside the environment.
ALLOWLIST = {"claude-code": ("instructions", "skill_listing", "hook_additional_context"),
             "codex": ("base_instructions", "user_injection:# AGENTS.md")}
# The record that attaches pending pieces to a session's first response (harness/index.py):
# Claude's assistant record opening it, Codex's terminal usage record closing it, so a Codex
# piece recorded between the first assistant message and its usage counts as initial.
ANCHORS = {"claude-code": "assistant_record", "codex": "terminal_usage"}
BINDING_BASIS = "store_location_claim"
BASELINE_LIMIT = ("the host baseline is the indexing host's samples around the session's start, never the "
                  "session's own environment; nothing is asserted between samples")
# This build's decoder pin. Its validator requires `text_parts` on every injection piece
# (decoder 26 onward), so NULL parts in a file read under it are a non-text piece; a file
# read under any other pin is not known to have been read for parts.
DECODER = next(token for token in db.EXTRACTORS.split(",") if token.startswith("decoder:"))
SIMPLE = ("harness", "harness_version", "model", "effort")
SESSION_SQL = ("SELECT s.harness, s.session_id, s.file_id, s.start_ms, s.end_ms, s.subagent, "
               "f.read_path, {origin}, {host} FROM sessions s JOIN files f ON f.file_id = s.file_id "
               "WHERE s.superseded_by IS NULL")


class SessionError(LookupError):
    """A session key that names no current session (`not_indexed`), several
    (`ambiguous_session`, with their `file_ids`), or is not `<harness>:<session id>`."""

    def __init__(self, kind, detail, file_ids=()):
        super().__init__(detail)
        self.kind = kind
        self.file_ids = list(file_ids)


def _leaf(value, cls, basis, at_ms=None, reason=None):
    return {"value": value, "class": cls, "basis": basis, "at_ms": at_ms, "reason": reason}


def _unknown(outcome, basis, reason, at_ms=None):
    return _leaf(outcome, "unknown", basis, at_ms, reason)


def _host_binding(replayed, origin):
    """Whether the session's file is this host's harness writing its own store. The only
    evidence obs has is the location claim of the store root the file was admitted from, as
    the index recorded it (`files.store_origin`) when it last read the file; the querying
    process's environment is never consulted. NULL is a file indexed before obs recorded it."""
    if replayed or origin == "replay":
        return _unknown("unbound", BINDING_BASIS, "replayed")
    if origin == "override":
        return _unknown("unbound", BINDING_BASIS, "root_override")
    if origin is None:
        return _unknown("unbound", BINDING_BASIS, "root_context_unrecorded")
    if origin != "default":
        raise ValueError(f"unknown files.store_origin {origin!r}")
    return _leaf("default_store", "claimed", BINDING_BASIS)


def _sessions_sql(conn):
    """Older indexes may lack one or both admission-context columns."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(files)")}
    return SESSION_SQL.format(origin="f.store_origin" if "store_origin" in columns else "NULL",
                              host="f.index_host" if "index_host" in columns else "NULL")


def _session(row):
    harness, session_id, file_id, start, end, subagent, read_path, origin, host = row
    return {"harness": harness, "session_id": session_id, "file_id": file_id, "start_ms": start,
            "end_ms": end, "subagent": None if subagent is None else bool(subagent),
            "replayed": read_path is not None, "index_host": host,
            "host_binding": _host_binding(read_path is not None, origin)}


def _key(sess):
    return f"{sess['harness']}:{sess['session_id']}"


def session(conn, session_key) -> dict:
    """The one current `sessions` row of `<harness>:<session id>`, subagent and unknown-role
    rows included: {harness, session_id, file_id, start_ms, end_ms, subagent, replayed,
    index_host, host_binding}. Raises SessionError when it is not exactly one."""
    harness, separator, session_id = session_key.partition(":")
    if not separator or not harness or not session_id:
        raise SessionError("invalid_session_key", f"{session_key!r} is not <harness>:<session id>")
    rows = conn.execute(_sessions_sql(conn) + " AND s.harness = ? AND s.session_id = ? ORDER BY s.file_id",
                        (harness, session_id)).fetchall()
    if not rows:
        raise SessionError("not_indexed", f"{session_key} is not indexed")
    if len(rows) > 1:
        ids = [row[2] for row in rows]
        raise SessionError("ambiguous_session",
                           f"{session_key} has {len(rows)} current rows, in files {ids}", ids)
    return _session(rows[0])


def _window(conn, since, until, project, harness):
    """The window's sessions, and those with several current rows as `ambiguous`."""
    sql, params = _sessions_sql(conn), []
    for clause, value in (("s.start_ms >= ?", since), ("s.start_ms < ?", until),
                          ("s.project = ?", project), ("s.harness = ?", harness)):
        if value is not None:
            sql += f" AND {clause}"
            params.append(value)
    copies = defaultdict(list)
    for row in conn.execute(sql + " ORDER BY s.harness, s.session_id, s.file_id", params):
        copies[(row[0], row[1])].append(row)
    sessions, ambiguous = [], []
    for (harness_name, session_id), rows in copies.items():
        if len(rows) == 1:
            sessions.append(_session(rows[0]))
        else:
            ambiguous.append({"session": f"{harness_name}:{session_id}", "file_ids": [r[2] for r in rows]})
    return sessions, ambiguous


def _homes(env):
    home = env["HOME"].rstrip("/") or "/"
    return sorted({home, os.path.realpath(home)}, key=len, reverse=True)


def _home_relative(path, homes):
    for home in homes:
        if path == home:
            return "~"
        if path.startswith(home + "/"):
            return "~/" + path[len(home) + 1:]
    return path


# -- harness -----------------------------------------------------------------------------

def _harness(conn, sess):
    at = sess["start_ms"]
    version = conn.execute("SELECT harness_version FROM sessions WHERE file_id = ? AND session_id = ?",
                           (sess["file_id"], sess["session_id"])).fetchone()[0]
    models = conn.execute(
        "SELECT model, effort, COUNT(*), MIN(at_ms) FROM turns_unique WHERE file_id = ? AND session_id = ? "
        "GROUP BY model, effort ORDER BY MIN(seq)", (sess["file_id"], sess["session_id"])).fetchall()
    return {
        "harness": _leaf(sess["harness"], "observed", "first_observed", at),
        "harness_version": (_leaf(version, "observed", "first_observed", at) if version is not None
                            else _unknown("unknown", "first_observed", "not_recorded", at)),
        "models": (_leaf([{"model": m, "effort": e, "responses": n} for m, e, n, _ in models], "observed",
                         "turns", min(row[3] for row in models))
                   if models else _unknown("unknown", "turns", "no_response")),
    }


def _distinct(conn, sess, column):
    values = [row[0] for row in conn.execute(
        f"SELECT DISTINCT {column} FROM turns_unique WHERE file_id = ? AND session_id = ?",
        (sess["file_id"], sess["session_id"]))]
    if not values:
        return _unknown("unknown", "turns", "no_response")
    return _leaf(sorted(values, key=lambda v: (v is None, v or "")), "observed", "turns")


# -- instructions ------------------------------------------------------------------------

def _boundary_problem(turns, pieces):
    """Why the session's first response cannot be determined, or None."""
    if any(seq is None for _, seq, _ in turns):
        return "missing_seq"
    if turns:
        first = min(seq for _, seq, _ in turns)
        if sum(seq == first for _, seq, _ in turns) > 1:
            return "duplicate_first_seq"
    responses = {response for response, _, _ in turns}
    if any(p["response_id"] is not None and p["response_id"] not in responses for p in pieces):
        return "response_not_in_session"
    return None


def _hashes(piece):
    return None if piece["text_parts"] is None else [part["sha256"] for part in json.loads(piece["text_parts"])]


def _deliveries(pieces, basis, null_reason):
    hashes = [_hashes(p) for p in pieces]
    if any(h is None for h in hashes):
        return _unknown("unknown", basis, null_reason, pieces[0]["at_ms"])
    return _leaf(hashes, "observed", basis, pieces[0]["at_ms"])


def _instructions(ctx, sess):
    """The session's allowlisted pieces: `values` holds each key's initial deliveries (the
    ordered list of their part sha256 lists), `changes` every later delivery. An index
    written before `injections.text_parts` existed reads as NULL parts, `not_backfilled`."""
    conn = ctx.conn
    kinds = ALLOWLIST.get(sess["harness"])
    empty = {"anchor": None, "no_response": None, "values": None, "not_observed": None, "changes": None}
    if kinds is None:
        return {"basis": None, "reason": "harness_not_allowlisted", "detail": None, **empty}
    basis = f"first_response_anchor:{ANCHORS[sess['harness']]}"
    where = (sess["file_id"], sess["session_id"])
    parts = "text_parts" if ctx.has_text_parts else "NULL AS text_parts"
    cursor = conn.execute(
        f"SELECT record_offset, piece_index, response_id, at_ms, kind, source, {parts} FROM injections "
        f"WHERE file_id = ? AND session_id = ? AND kind IN ({', '.join('?' for _ in kinds)}) "
        "ORDER BY record_offset, piece_index", (*where, *kinds))
    names = [column[0] for column in cursor.description]
    pieces = [dict(zip(names, row)) for row in cursor]
    turns = conn.execute("SELECT response_id, seq, at_ms FROM turns WHERE file_id = ? AND session_id = ?",
                         where).fetchall()
    problem = _boundary_problem(turns, pieces)
    if problem is not None:
        return {"basis": basis, "reason": "boundary_unknown", "detail": problem, **empty}
    anchor = min(turns, key=lambda turn: turn[1]) if turns else None
    extractors = conn.execute("SELECT extractors FROM files WHERE file_id = ?", (sess["file_id"],)).fetchone()[0]
    null_reason = "non_text" if ctx.has_text_parts and DECODER in extractors.split(",") else "not_backfilled"
    ordinals, initial, changes = defaultdict(int), {}, []
    for p in pieces:
        if p["source"] is None:
            ordinals[p["kind"]] += 1
            key = f"{p['kind']}:#{ordinals[p['kind']]}"
        else:
            key = f"{p['kind']}:{_home_relative(p['source'], ctx.homes)}"
        if anchor is None or p["response_id"] == anchor[0]:
            initial.setdefault(key, []).append(p)
        else:
            hashes = _hashes(p)
            changes.append({"key": key, "record_offset": p["record_offset"], "piece_index": p["piece_index"],
                            "response_id": p["response_id"], "at_ms": p["at_ms"],
                            "value": (_unknown("unknown", "later_delivery", null_reason, p["at_ms"]) if hashes is None
                                      else _leaf(hashes, "observed", "later_delivery", p["at_ms"]))})
    seen = {p["kind"] for p in pieces}
    initial_kinds = {ps[0]["kind"] for ps in initial.values()}
    return {"basis": basis, "reason": None, "detail": None,
            "anchor": None if anchor is None else {"response_id": anchor[0], "seq": anchor[1], "at_ms": anchor[2]},
            "no_response": anchor is None,
            "values": {key: _deliveries(ps, basis, null_reason) for key, ps in initial.items()},
            "not_observed": {kind: _unknown("not_observed", basis, "no_initial_piece" if kind in seen else "kind_absent")
                             for kind in kinds if kind not in initial_kinds},
            "changes": changes}


# -- tools -------------------------------------------------------------------------------

class _Context:
    """One query's reads, shared across the sessions it evaluates."""

    def __init__(self, conn, env, *, session_keys=None):
        self.conn, self.env = conn, env
        self.session_keys = session_keys
        self.homes = _homes(env)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        # An index last written by an older build, opened read-only, may lack the
        # environment tables and the injections' text parts; neither is created here.
        self.env_loaded = set(sample.TABLES) <= tables
        self.has_text_parts = any(row[1] == "text_parts" for row in conn.execute("PRAGMA table_info(injections)"))
        self._entries, self._stamps, self._snapshot = {}, {}, None
        self.fragments = defaultdict(list)

    def stamps(self, session_key):
        if session_key not in self._stamps:
            self._stamps[session_key] = self.conn.execute(
                "SELECT offset, host, observed_at_ms FROM env_records WHERE kind = 'session_stamp' "
                "AND session_key = ? ORDER BY observed_at_ms, offset", (session_key,)).fetchall()
        return self._stamps[session_key]

    def samples(self, start, end):
        """Host samples with start <= observed_at_ms < end (either bound may be None)."""
        sql = "SELECT offset, host, observed_at_ms FROM env_records WHERE kind = 'host_sample'"
        params = []
        for clause, bound in (("observed_at_ms >= ?", start), ("observed_at_ms < ?", end)):
            if bound is not None:
                sql += f" AND {clause}"
                params.append(bound)
        return self.conn.execute(sql + " ORDER BY observed_at_ms, offset", params).fetchall()

    def observations(self, name, spans, *, session_key=None):
        """Declared entries for one name in sorted, disjoint observation spans."""
        sql = ("SELECT r.offset, r.host, r.observed_at_ms, e.status, e.identity_key, e.identity "
               "FROM env_records r CROSS JOIN env_entries e ON e.offset = r.offset "
               "WHERE e.namespace = 'declared' AND e.name = ? "
               "AND r.observed_at_ms >= ? AND r.observed_at_ms < ? ")
        source = "AND r.kind = 'host_sample'" if session_key is None else (
            "AND r.kind = 'session_stamp' AND r.session_key = ?")
        extra = () if session_key is None else (session_key,)
        for start, end in spans:
            yield from self.conn.execute(sql + source + " ORDER BY r.observed_at_ms, r.offset",
                                         (name, start, end, *extra))

    def around(self, at):
        before = self.conn.execute(
            "SELECT offset, host, observed_at_ms FROM env_records WHERE kind = 'host_sample' "
            "AND observed_at_ms <= ? ORDER BY observed_at_ms DESC, offset DESC LIMIT 1", (at,)).fetchone()
        after = self.conn.execute(
            "SELECT offset, host, observed_at_ms FROM env_records WHERE kind = 'host_sample' "
            "AND observed_at_ms > ? ORDER BY observed_at_ms, offset LIMIT 1", (at,)).fetchone()
        return before, after

    def entries(self, offset, namespace):
        if (offset, namespace) not in self._entries:
            self._entries[(offset, namespace)] = {
                name: (status, key, identity) for name, status, key, identity in self.conn.execute(
                    "SELECT name, status, identity_key, identity FROM env_entries WHERE offset = ? "
                    "AND namespace = ? ORDER BY name", (offset, namespace))}
        return self._entries[(offset, namespace)]

    def snapshot(self):
        """The activity snapshot with resolved call targets, or (None, reason, detail)."""
        if self._snapshot is None:
            try:
                apply.apply_views(self.conn)
                snapshot = activity.load(self.conn, session_keys=self.session_keys)
            except (ValueError, sqlite3.Error) as error:
                self._snapshot = (None, "activity_snapshot_unavailable", str(error))
            else:
                try:
                    activity.resolve_calls(snapshot, self.conn, self.env)
                except ValueError as error:
                    self._snapshot = (None, "call_targets_unresolved", str(error))
                else:
                    for fragment in activity.attribute(snapshot)["fragments"]:
                        self.fragments[_key(fragment)].append(fragment)
                    self._snapshot = (snapshot, None, None)
        return self._snapshot


def _observe(entry, basis, at_ms):
    """(leaf, comparison key) of one resolver entry. The key is the identity `show` displays
    (identity_key), `not_found`, or None when the identity is unknown."""
    status, key, identity = entry
    if status == "not_found":
        return _leaf("not_found", "observed", basis, at_ms), "not_found"
    identity = json.loads(identity)
    if identity["kind"] == "unknown":
        return _unknown("unknown", basis, identity["reason"], at_ms), None
    runtime = identity.get("runtime")
    if runtime is not None and runtime["kind"] == "unknown":
        reason = runtime["reason"]
        if reason != "wrapper_runtime_not_configured":
            reason = f"runtime_{reason}"
        return _unknown("unknown", basis, reason, at_ms), None
    return _leaf(identity, "observed", basis, at_ms), key


def _keyed(entry, basis, at_ms):
    """The comparison form of an entry: its leaf with the compared identity as the value."""
    leaf, key = _observe(entry, basis, at_ms)
    if key is not None and key != "not_found":
        leaf = {**leaf, "value": json.loads(key)}
    return leaf, key


def _record_view(ctx, record, basis):
    offset, host, at = record
    return {"offset": offset, "host": host, "at_ms": at, "reason": None,
            **{field: {name: _observe(entry, basis, at)[0] for name, entry in ctx.entries(offset, namespace).items()}
               for field, namespace in (("tools", "tool"), ("declared", "declared"))}}


def _baseline_reason(sess):
    """Why the host baseline does not apply to this session, or None."""
    binding = sess["host_binding"]
    if binding["value"] != "default_store":
        return binding["reason"]
    if sess["index_host"] is None:
        return "index_host_unrecorded"
    if sess["start_ms"] is None:
        return "start_unknown"
    return None


def _host_baseline(ctx, sess):
    """S₋ and S₊ around the session's start, admitted only for a default-store session and
    this host's samples."""
    result = {"reason": None, "before": None, "after": None, "endpoints_equal": None, "limit": BASELINE_LIMIT}
    reason = _baseline_reason(sess)
    before, after = (None, None) if reason else ctx.around(sess["start_ms"])
    if reason is None and before is None:
        reason = "no_sample_before_start"
    if reason is None and before[1] != sess["index_host"]:
        reason = "other_host"
    if reason is not None:
        return {**result, "reason": reason}
    result["before"] = _record_view(ctx, before, "host_baseline")
    if after is not None:
        if after[1] == sess["index_host"]:
            result["after"] = _record_view(ctx, after, "host_baseline")
            if all(leaf["class"] != "unknown" for endpoint in ("before", "after")
                   for field in ("tools", "declared") for leaf in result[endpoint][field].values()):
                result["endpoints_equal"] = all(
                    {n: e[1] for n, e in ctx.entries(before[0], ns).items()}
                    == {n: e[1] for n, e in ctx.entries(after[0], ns).items()} for ns in ("tool", "declared"))
        else:
            result["after"] = {"offset": after[0], "host": after[1], "at_ms": after[2], "reason": "other_host",
                               "tools": None, "declared": None}
    return result


def _events(ctx, sess):
    """This host's samples and retained reflog events between the session's start and end."""
    reason = _baseline_reason(sess) or (None if sess["end_ms"] is not None else "end_unknown")
    if reason is not None:
        return {"reason": reason, "items": None}
    start, end = sess["start_ms"], sess["end_ms"]
    items = [{"kind": "host_sample", "offset": offset, "host": host, "at_ms": at, "class": "observed",
              "basis": "host_sample"}
             for offset, host, at in ctx.samples(start, end + 1) if host == sess["index_host"]]
    items += [{"kind": "reflog", "offset": offset, "checkout": checkout, "new": new, "at_ms": at_s * 1000,
               "message": message, "class": "observed", "basis": "retained_reflog"}
              for offset, checkout, new, at_s, message in ctx.conn.execute(
                  "SELECT r.offset, r.checkout, r.new, r.at_s, r.message FROM env_reflog r "
                  "JOIN env_records e ON e.offset = r.offset WHERE e.host = ? AND r.at_s * 1000 BETWEEN ? AND ? "
                  "ORDER BY r.at_s, r.offset", (sess["index_host"], start, end))]
    items.sort(key=lambda item: (item["at_ms"], item["kind"] != "reflog", item["offset"]))
    return {"reason": None, "items": items}


def _skills(ctx, records):
    return [{"offset": offset, "at_ms": at, "basis": basis,
             "skills": {name: _observe(entry, basis, at)[0] for name, entry in ctx.entries(offset, "skill").items()}}
            for (offset, _, at), basis in records]


def _tools(ctx, sess):
    if not ctx.env_loaded:
        return {"reason": "not_loaded", "stamps": None, "host_baseline": None, "skills": None, "events": None}
    stamps = ctx.stamps(_key(sess))
    start = sess["start_ms"]
    views = [{**_record_view(ctx, stamp, "session_stamp"),
              "distance_ms": None if start is None else stamp[2] - start} for stamp in stamps]
    baseline = _host_baseline(ctx, sess)
    records = [(stamp, "session_stamp") for stamp in stamps]
    for endpoint in ("before", "after"):
        view = baseline[endpoint]
        if view is not None and view["reason"] is None:
            records.append(((view["offset"], view["host"], view["at_ms"]), "host_baseline"))
    return {"reason": None, "stamps": views, "host_baseline": baseline, "skills": _skills(ctx, records),
            "events": _events(ctx, sess)}


# -- declared ----------------------------------------------------------------------------

DECLARED_BASIS = "tools_note+activity_attribution"


def _association(ctx, sess):
    """for_session's result, or (None, reason) when the snapshot is unavailable."""
    snapshot, reason, detail = ctx.snapshot()
    if snapshot is None:
        return None, reason, detail
    key = _key(sess)
    return declarations.for_session(snapshot, ctx.conn, key, fragments=ctx.fragments[key]), None, None


def _outcome_reason(result):
    if result["outcome"] == "association_unknown":
        return result["diagnostics"][0]["kind"]
    if result["outcome"] == "association_ambiguous":
        return "several_candidate_tasks"
    return None


def _observations(ctx, sess, name, slices):
    """The session's stamped observations of `name` inside its slices, and this host's
    baseline observations there: (stamped, {"reason", "items"})."""
    spans = union((s["start_ms"], s["end_ms"]) for s in slices)
    stamped = [(offset, *_keyed(entry, "session_stamp", at), _observe(entry, "session_stamp", at)[0])
               for offset, _, at, *entry in ctx.observations(name, spans, session_key=_key(sess))]
    reason = _baseline_reason(sess)
    if reason is not None:
        return stamped, {"reason": reason, "items": None}
    items, other = [], 0
    for offset, host, at, *entry in ctx.observations(name, spans):
        if host != sess["index_host"]:
            other += 1
            continue
        items.append((offset, *_keyed(entry, "host_baseline", at), _observe(entry, "host_baseline", at)[0]))
    return stamped, {"reason": "other_host" if other and not items else None, "items": items}


def _declared(ctx, sess):
    base = {"class": "claimed", "basis": DECLARED_BASIS}
    result, reason, detail = _association(ctx, sess)
    if result is None:
        return {**base, "outcome": "association_unknown", "reason": reason, "detail": detail,
                "diagnostics": [], "names": None}
    if result["outcome"] != "declared":
        return {**base, "outcome": result["outcome"], "reason": _outcome_reason(result), "detail": None,
                "diagnostics": result["diagnostics"],
                "names": {} if result["outcome"] == "no_association" else None}
    by_name = defaultdict(list)
    for piece in result["slices"]:
        for name in piece["names"]:
            by_name[name].append(piece)
    names = {}
    for name, slices in sorted(by_name.items()):
        spans = [{key: s[key] for key in ("task_id", "start_ms", "end_ms", "note_at_ms")} for s in slices]
        if not ctx.env_loaded:
            names[name] = {"slices": spans, "stamped": None, "host_baseline": {"reason": "not_loaded", "items": None},
                           "status": "unknown", "reason": "not_loaded"}
            continue
        stamped, baseline = _observations(ctx, sess, name, slices)
        shown = {"reason": baseline["reason"],
                 "items": None if baseline["items"] is None else [{"offset": o, **leaf} for o, _, _, leaf in baseline["items"]]}
        observed = bool(stamped) or bool(baseline["items"])
        names[name] = {"slices": spans, "stamped": [{"offset": o, **leaf} for o, _, _, leaf in stamped],
                       "host_baseline": shown, "status": "observed" if observed else "declared_unobserved",
                       "reason": None if observed else (baseline["reason"] or "no_observation_in_slice")}
    return {**base, "outcome": "declared", "reason": None, "detail": None,
            "diagnostics": result["diagnostics"], "names": names}


def show(conn, session_key, *, env) -> dict:
    """One session's environment in four sections: `harness`, `instructions`, `tools` and
    `declared`. `env` supplies HOME (instruction keys under it are written `~/…`) and the
    environment call targets are resolved in; the caller holds one read snapshot."""
    sess = session(conn, session_key)
    ctx = _Context(conn, env, session_keys={session_key})
    return {"session": sess, "harness": _harness(conn, sess), "instructions": _instructions(ctx, sess),
            "tools": _tools(ctx, sess), "declared": _declared(ctx, sess)}


# -- diff --------------------------------------------------------------------------------

def _component(component):
    if component in SIMPLE:
        return component, None
    kind, separator, name = component.partition(":")
    if separator and name and kind in ("tool", "declared"):
        return kind, name
    if separator and kind == "instruction":
        for kinds in ALLOWLIST.values():
            for piece_kind in kinds:
                if name.startswith(piece_kind + ":") and len(name) > len(piece_kind) + 1:
                    return kind, name
    raise ValueError(f"unknown component {component!r}: expected harness, harness_version, model, effort, "
                     "instruction:<kind>:<key>, tool:<name> or declared:<name>")


def _plain(leaf):
    """(section, comparison key or None, why not comparable)."""
    if leaf["class"] == "unknown":
        return "groups", None, leaf["reason"] or leaf["value"]
    return "groups", json.dumps(leaf["value"], sort_keys=True), None


def _simple(ctx, sess, component, _name):
    if component == "harness":
        leaf = _leaf(sess["harness"], "observed", "first_observed", sess["start_ms"])
    elif component == "harness_version":
        leaf = _harness(ctx.conn, sess)["harness_version"]
    else:
        leaf = _distinct(ctx.conn, sess, component)
    return {"leaf": leaf, **dict(zip(("section", "compare", "why"), _plain(leaf)))}


def _instruction(ctx, sess, _component_kind, name):
    kinds = [k for k in ALLOWLIST.get(sess["harness"], ()) if name.startswith(k + ":")]
    if not kinds:
        leaf = _unknown("not_observed", "first_response_anchor", "other_harness")
    else:
        kind = kinds[0]
        section = _instructions(ctx, sess)
        if section["reason"] is not None:
            leaf = _unknown("unknown", section["basis"], section["reason"])
        elif name in section["values"]:
            leaf = section["values"][name]
        elif kind in section["not_observed"]:
            leaf = section["not_observed"][kind]
        else:
            leaf = _unknown("not_observed", section["basis"], "key_absent")
    return {"leaf": leaf, **dict(zip(("section", "compare", "why"), _plain(leaf)))}


def _tool(ctx, sess, _component_kind, name):
    if not ctx.env_loaded:
        leaf = _unknown("unknown", "session_stamp", "not_loaded")
        return {"leaf": leaf, "section": "groups", "compare": None, "why": "not_loaded", "later": []}
    stamps = ctx.stamps(_key(sess))
    if not stamps:
        leaf = _unknown("unstamped", "session_stamp", "no_stamp")
        return {"leaf": leaf, "section": "unstamped", "compare": None, "why": "unstamped", "later": []}
    first = stamps[0]
    entry = ctx.entries(first[0], "tool").get(name)
    if entry is None:
        leaf = _unknown("unknown", "session_stamp", "name_not_stamped", first[2])
        return {"leaf": leaf, "section": "groups", "compare": None, "why": "name_not_stamped", "later": []}
    leaf, key = _keyed(entry, "session_stamp", first[2])
    later = []
    for offset, _, at in stamps[1:]:
        other = ctx.entries(offset, "tool").get(name)
        if other is None:
            continue
        other_leaf, other_key = _keyed(other, "session_stamp", at)
        if other_key != key or other_key is None:
            later.append({"at_ms": at, "offset": offset, "value": other_leaf["value"], "reason": other_leaf["reason"]})
    untracked = entry[0] == "found" and bool(json.loads(entry[2]).get("untracked_only"))
    return {"leaf": leaf, "section": "groups", "compare": key, "why": None if key else leaf["reason"],
            "later": later, "untracked": untracked}


def _tool_baseline(ctx, sess, name):
    reason = _baseline_reason(sess)
    if reason is None:
        before, _ = ctx.around(sess["start_ms"])
        if before is None:
            reason = "no_sample_before_start"
        elif before[1] != sess["index_host"]:
            reason = "other_host"
        elif name not in ctx.entries(before[0], "tool"):
            return _unknown("unknown", "host_baseline", "name_not_sampled", before[2])
        else:
            return _keyed(ctx.entries(before[0], "tool")[name], "host_baseline", before[2])[0]
    return _unknown("unknown", "host_baseline", reason)


def _observation_set(items, basis):
    """The comparable identity set, or the first unknown observation that prevents one."""
    for _, leaf, key, _ in items:
        if key is None:
            return leaf
    return _leaf(sorted({key for _, _, key, _ in items}), "observed", basis)


def _declared_value(ctx, sess, _component_kind, name):
    result, reason, _ = _association(ctx, sess)
    if result is None:
        leaf = _unknown("association_unknown", "activity_attribution", reason)
    elif result["outcome"] == "no_association":
        leaf = _leaf("no_association", "inferred", "activity_attribution")
    elif result["outcome"] != "declared":
        leaf = _unknown(result["outcome"], "activity_attribution", _outcome_reason(result))
    else:
        slices = [s for s in result["slices"] if name in s["names"]]
        if not slices:
            leaf = _leaf("not_declared", "claimed", "tools_note")
        elif not ctx.env_loaded:
            leaf = _unknown("unknown", "session_stamp", "not_loaded")
        else:
            stamped, baseline = _observations(ctx, sess, name, slices)
            base = (_observation_set(baseline["items"], "host_baseline") if baseline["items"] else
                    _unknown("unknown", "host_baseline", baseline["reason"] or "no_observation_in_slice"))
            baseline_keys = base["value"] if base["class"] == "observed" else None
            if stamped:
                stamp = _observation_set(stamped, "session_stamp")
                if stamp["class"] == "unknown":
                    return {"leaf": stamp, "section": "groups", "compare": None,
                            "why": stamp["reason"], "baseline": None}
                stamped_keys = stamp["value"]
                value = {"stamped": stamped_keys, "baseline": baseline_keys}
                return {"leaf": _leaf(value, "observed", "session_stamp"), "section": "groups",
                        "compare": json.dumps(stamped_keys), "why": None, "baseline": base}
            if baseline["items"]:
                leaf = (_leaf({"stamped": [], "baseline": baseline_keys}, "observed", "host_baseline")
                        if baseline_keys is not None else base)
                return {"leaf": leaf, "section": "declared_unstamped",
                        "compare": None, "why": "baseline_only", "baseline": base}
            leaf = _unknown("declared_unobserved", "session_stamp", base["reason"])
            return {"leaf": leaf, "section": "groups", "compare": None, "why": "declared_unobserved",
                    "baseline": base}
    why = (leaf["reason"] or leaf["value"]) if leaf["class"] == "unknown" else "not_stamped"
    return {"leaf": leaf, "section": "groups", "compare": None, "why": why, "baseline": None}


EVALUATE = {"harness": _simple, "harness_version": _simple, "model": _simple, "effort": _simple,
            "instruction": _instruction, "tool": _tool, "declared": _declared_value}


def _groups(entries):
    """Sessions grouped by their leaf's value; unknown values form their own groups."""
    groups = {}
    for session_key, leaf in entries:
        if leaf["class"] == "unknown":
            identity = json.dumps(["unknown", leaf["value"], leaf["reason"], leaf["basis"]])
        else:
            identity = json.dumps(["known", leaf["value"], leaf["class"], leaf["basis"]], sort_keys=True)
        group = groups.setdefault(identity, {"value": leaf["value"], "class": leaf["class"], "basis": leaf["basis"],
                                             "reason": leaf["reason"], "sessions": []})
        group["sessions"].append(session_key)
    return sorted(groups.values(), key=lambda g: (g["class"] == "unknown", -len(g["sessions"]),
                                                  json.dumps(g["value"], sort_keys=True), g["reason"] or ""))


def diff(conn, component, *, env, ref=None, since=None, until=None, project=None, harness=None,
         baseline=False) -> dict:
    """Group the window's sessions (start_ms in [since, until), as milliseconds) by the
    component's value, or with `ref` list those whose value differs from that session's.
    For `tool:` and `declared:` only stamped values group or differ; `baseline` adds a
    separate `baseline` section for the unstamped sessions, never merged with the groups."""
    kind, name = _component(component)
    if baseline and kind not in ("tool", "declared"):
        raise ValueError("--baseline applies only to tool: and declared: components")
    evaluate = EVALUATE[kind]
    sessions, ambiguous = _window(conn, since, until, project, harness)
    session_keys = {_key(sess) for sess in sessions}
    if ref is not None:
        session_keys.add(ref)
    ctx = _Context(conn, env, session_keys=session_keys)
    window = {"since_ms": since, "until_ms": until, "project": project, "harness": harness}
    if ref is not None:
        reference = session(conn, ref)
        expected = evaluate(ctx, reference, kind, name)
        differs, same, not_comparable = [], [], []
        for sess in sessions:
            if _key(sess) == ref:
                continue
            found = evaluate(ctx, sess, kind, name)
            if expected["compare"] is None:
                not_comparable.append({"session": _key(sess), "value": found["leaf"]["value"],
                                       "reason": f"reference_{expected['why']}"})
            elif found["compare"] is None:
                not_comparable.append({"session": _key(sess), "value": found["leaf"]["value"], "reason": found["why"]})
            elif found["compare"] == expected["compare"]:
                same.append(_key(sess))
            else:
                differs.append({"session": _key(sess), "value": found["leaf"]["value"]})
        return {"component": component, "window": window, "ref": {"session": ref, **expected["leaf"]},
                "differs": differs, "same": same, "not_comparable": not_comparable, "ambiguous": ambiguous}
    found = {_key(sess): (sess, evaluate(ctx, sess, kind, name)) for sess in sessions}
    result = {"component": component, "window": window,
              "groups": _groups([(key, value["leaf"]) for key, (_, value) in found.items()
                                 if value["section"] == "groups"])}
    if kind == "tool":
        for group in result["groups"]:
            members = [found[key][1] for key in group["sessions"]]
            later = {key: found[key][1]["later"] for key in group["sessions"] if found[key][1]["later"]}
            if later:
                group["later_differing"] = later
            if any(member.get("untracked") for member in members):
                group["untracked_unfingerprinted"] = True
        result["unstamped"] = [key for key, (_, value) in found.items() if value["section"] == "unstamped"]
        if baseline:
            result["baseline"] = _groups([(key, _tool_baseline(ctx, sess, name)) for key, (sess, value)
                                          in found.items() if value["section"] == "unstamped"])
    if kind == "declared":
        result["declared_unstamped"] = [key for key, (_, value) in found.items()
                                        if value["section"] == "declared_unstamped"]
        if baseline:
            result["baseline"] = _groups([(key, value["baseline"]) for key, (_, value) in found.items()
                                          if value["baseline"] is not None and not value["compare"]])
    result["ambiguous"] = ambiguous
    return result


def components(conn, since, until, *, env) -> list[str]:
    """The components present in the window (sessions with start_ms in [since, until)):
    the harness facts when any session is there, the initial instruction keys, the tool
    names stamped by its sessions or sampled in it, and the declared names (claimed by
    task notes before its end, or resolved in it). Skills are never components."""
    ctx = _Context(conn, env)
    sessions, ambiguous = _window(conn, since, until, None, None)
    found = set(SIMPLE) if sessions or ambiguous else set()
    for sess in sessions:
        section = _instructions(ctx, sess)
        found.update(f"instruction:{key}" for key in section["values"] or ())
    if ctx.env_loaded:
        keys = {_key(sess) for sess in sessions}
        offsets = [offset for key in keys for offset, _, _ in ctx.stamps(key)]
        offsets += [offset for offset, _, _ in ctx.samples(since, until)]
        for offset in offsets:
            for kind, namespace in (("tool", "tool"), ("declared", "declared")):
                found.update(f"{kind}:{name}" for name in ctx.entries(offset, namespace))
    for (detail,) in conn.execute("SELECT detail FROM task_events WHERE kind = 'tools' AND state = 'declared' "
                                  "AND (? IS NULL OR at_ms < ?)", (until, until)):
        found.update(f"declared:{name}" for name in json.loads(detail))
    return sorted(found)


# -- pretty ------------------------------------------------------------------------------

def _brief(value):
    if isinstance(value, dict) and value.get("kind") == "checkout":
        state = "clean" if not value["dirty"] else (
            "dirty untracked_unfingerprinted" if value.get("untracked_only") or value["diff_sha256"] is None
            else f"dirty diff={value['diff_sha256'][:12]}")
        return f"checkout {value['project']} {value['location']} {value['head'][:12]} {state}"
    if isinstance(value, dict) and value.get("kind") == "file":
        return f"file {value['realpath']} sha256={value['sha256'][:12]} size={value['size']}"
    if isinstance(value, dict) and value.get("kind") == "dir":
        return f"dir {value['realpath']} {value['content']}"
    if isinstance(value, list) and value and all(isinstance(v, list) for v in value):
        return " | ".join(",".join(h[:12] for h in delivery) or "(no parts)" for delivery in value)
    if isinstance(value, list) and all(isinstance(v, str) and len(v) == 64 for v in value):
        return ",".join(h[:12] for h in value) or "(no parts)"
    return value if isinstance(value, str) else json.dumps(value, sort_keys=True)


def _say(leaf):
    if leaf["class"] == "unknown":
        return f"{leaf['value']} ({leaf['reason']}) [{leaf['basis']}]"
    at = f" @{leaf['at_ms']}" if leaf["at_ms"] is not None else ""
    return f"{_brief(leaf['value'])} [{leaf['class']} {leaf['basis']}{at}]"


def render_show(result) -> str:
    sess = result["session"]
    lines = [f"session {_key(sess)} file={sess['file_id']} start={sess['start_ms']} end={sess['end_ms']} "
             f"subagent={sess['subagent']} replayed={sess['replayed']} index_host={sess['index_host']} "
             f"host_binding={_say(sess['host_binding'])}",
             "harness"]
    lines += [f"  {name}: {_say(leaf)}" for name, leaf in result["harness"].items()]
    section = result["instructions"]
    if section["reason"] is not None:
        lines.append(f"instructions: unknown ({section['reason']}: {section['detail']}) [{section['basis']}]")
    else:
        anchor = "no response: every piece initial" if section["no_response"] else \
            f"first response {section['anchor']['response_id']} seq={section['anchor']['seq']}"
        lines.append(f"instructions [{section['basis']}] {anchor}")
        lines += [f"  {key}: {_say(leaf)}" for key, leaf in section["values"].items()]
        lines += [f"  {kind}: {_say(leaf)}" for kind, leaf in section["not_observed"].items()]
        lines += [f"  change {c['key']} @{c['at_ms']}: {_say(c['value'])}" for c in section["changes"]]
    tools = result["tools"]
    if tools["reason"] is not None:
        lines.append(f"tools: unknown ({tools['reason']})")
    else:
        lines.append("tools")
        for stamp in tools["stamps"]:
            lines.append(f"  stamp offset={stamp['offset']} @{stamp['at_ms']} distance_ms={stamp['distance_ms']} "
                         f"host={stamp['host']}")
            lines += [f"    {name}: {_say(leaf)}" for name, leaf in stamp["tools"].items()]
        if not tools["stamps"]:
            lines.append("  stamps: none (unstamped)")
        baseline = tools["host_baseline"]
        lines.append(f"  limit: {baseline['limit']}")
        if baseline["reason"] is not None:
            lines.append(f"  host_baseline: unknown ({baseline['reason']})")
        for endpoint in ("before", "after"):
            view = baseline[endpoint]
            if view is None:
                continue
            lines.append(f"  host_baseline {endpoint} offset={view['offset']} @{view['at_ms']} host={view['host']}"
                         + (f" unknown ({view['reason']})" if view["reason"] else ""))
            lines += [f"    {name}: {_say(leaf)}" for name, leaf in (view["tools"] or {}).items()]
        if baseline["endpoints_equal"] is not None:
            lines.append(f"  endpoints_equal={baseline['endpoints_equal']}")
        for record in tools["skills"]:
            lines.append(f"  skills [{record['basis']} @{record['at_ms']}]: {', '.join(record['skills']) or 'none'}")
        events = tools["events"]
        if events["reason"] is not None:
            lines.append(f"  events: unknown ({events['reason']})")
        for event in events["items"] or ():
            detail = (f"{event['checkout']} {event['new'][:12]} {event['message']}" if event["kind"] == "reflog"
                      else f"host={event['host']}")
            lines.append(f"  event {event['kind']} @{event['at_ms']} {detail}")
    declared = result["declared"]
    lines.append(f"declared outcome={declared['outcome']}" +
                 (f" reason={declared['reason']}" if declared["reason"] else "") + f" [{declared['basis']}]")
    for name, entry in (declared["names"] or {}).items():
        lines.append(f"  {name}: {entry['status']}" + (f" ({entry['reason']})" if entry["reason"] else ""))
        lines += [f"    {_say(leaf)}" for leaf in entry["stamped"] or ()]
        items = entry["host_baseline"]["items"]
        lines += [f"    {_say(leaf)}" for leaf in items or ()]
        if entry["host_baseline"]["reason"]:
            lines.append(f"    host_baseline: unknown ({entry['host_baseline']['reason']})")
    return "\n".join(lines)


def _group_lines(groups, indent="  "):
    lines = []
    for group in groups:
        reason = f" ({group['reason']})" if group["reason"] else ""
        lines.append(f"{indent}{len(group['sessions'])} {_brief(group['value'])}{reason} "
                     f"[{group['class']} {group['basis']}]")
        lines += [f"{indent}  {key}" for key in group["sessions"]]
        for key, later in group.get("later_differing", {}).items():
            lines += [f"{indent}  {key} later @{item['at_ms']}: {_brief(item['value'])}" for item in later]
    return lines


def render_diff(result) -> str:
    lines = [f"component {result['component']}"]
    if "ref" in result:
        lines.append(f"reference {result['ref']['session']}: {_say(result['ref'])}")
        lines += [f"  differs {d['session']}: {_brief(d['value'])}" for d in result["differs"]]
        lines += [f"  same {key}" for key in result["same"]]
        lines += [f"  not_comparable {n['session']} ({n['reason']})" for n in result["not_comparable"]]
    else:
        lines += _group_lines(result["groups"])
        for section in ("unstamped", "declared_unstamped"):
            if section in result:
                lines.append(f"{section}: {', '.join(result[section]) or 'none'}")
        if "baseline" in result:
            lines.append(f"baseline (host_baseline; {BASELINE_LIMIT})")
            lines += _group_lines(result["baseline"])
    lines += [f"ambiguous {a['session']} files={a['file_ids']}" for a in result["ambiguous"]]
    return "\n".join(lines)


def render_components(found) -> str:
    return "\n".join(found)
