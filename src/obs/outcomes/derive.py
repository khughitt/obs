"""Derive the outcome tables from the index: canonical sessions, claim
windows, reconciled review series, per-factor write and claim attribution, and each
closed task's reopens, dispositions, task authorship and follow-up links with
their defects, changes and extensions after close. Recomputed in
full, in one transaction, at the end of every `obs index` run; nothing here reads a
harness store."""

import bisect
import collections
import json
import os
import posixpath

from obs.evidence import authorship
from obs.evidence import calls
from obs.work import claims
from obs.evidence import followups
from obs.index import db
from obs.outcomes import _reopens
from obs.evidence import review_text
from obs.outcomes import _rounds
from obs.evidence import shell_clear

RECIPIENT_BEFORE_MS = 600_000
RECIPIENT_AFTER_MS = 60_000
TABLES = ("outcome_series", "outcome_rounds", "outcome_unplaced", "outcome_disagreements", "outcome_tasks",
          "outcome_links")
WINDOW_MS = 30 * 86_400_000   # a task's observation window from its first eligible close
# The outcome_tasks layout, recorded in each derivation's versions: 2 adds first_start_ms.
# A report refuses rows derived under an earlier one (obs.outcomes.report.check_derivation).
TASKS_VERSION = 2
LATEST = "file_id DESC"
# A resumed copy cut before a call's outcome arrived holds a stale `unknown` row; the
# settled row wins whichever file sorts first.
SETTLED_FIRST = "status = 'unknown', file_id DESC"


def _key(harness, session_id):
    return f"{harness}:{session_id}"


class _ByTime:
    """Rows sorted by at_ms, sliced by an inclusive interval without scanning everything."""

    def __init__(self, rows):
        self.rows = sorted(rows, key=lambda row: row["at_ms"])
        self.times = [row["at_ms"] for row in self.rows]

    def between(self, start, end):
        return self.rows[bisect.bisect_left(self.times, start):bisect.bisect_right(self.times, end)]


class _Spans:
    """Keys by their inclusive [start_ms, end_ms] span, found by overlap with an inclusive
    interval without scanning every span: each key is filed under every bucket of WIDTH
    milliseconds its span touches."""

    WIDTH = 86_400_000

    def __init__(self, spans):
        self.spans = spans
        self.buckets = collections.defaultdict(list)
        for key, (start, end) in spans.items():
            for bucket in range(start // self.WIDTH, end // self.WIDTH + 1):
                self.buckets[bucket].append(key)

    def overlapping(self, start, end):
        found = set()
        for bucket in range(start // self.WIDTH, end // self.WIDTH + 1):
            for key in self.buckets.get(bucket, ()):
                if key not in found:
                    first, last = self.spans[key]
                    if first <= end and last >= start:
                        found.add(key)
        return found


class _LazyShells:
    """Materializes a sorted `_ByTime` view of all unique shell rows only on demand.
    `derive` reads `shells_by_session` directly, so full runs never allocate or sort
    global shell dicts."""

    def __init__(self, shells, parsed_dests, checkouts_by_raw):
        self._shells = shells
        self._parsed_dests = parsed_dests
        self._checkouts_by_raw = checkouts_by_raw
        self._built = None

    def _materialize(self):
        if self._built is None:
            parsed_dests = self._parsed_dests
            checkouts_by_raw = self._checkouts_by_raw
            self._built = _ByTime(
                {"session": session, "at_ms": at_ms, "cleared": bool(cleared),
                 "destinations": parsed_dests[dest_raw], "checkouts": checkouts_by_raw[places_raw]}
                for session, _, _, at_ms, cleared, dest_raw, places_raw in self._shells)
        return self._built

    @property
    def rows(self):
        return self._materialize().rows

    def between(self, start, end):
        return self._materialize().between(start, end)


def canonical_sessions(conn):
    """Every session key, superseded copies included, -> its canonical session key. Public:
    the trace report groups copied session evidence by the same mapping."""
    successor, live = {}, set()
    for h, s, by in conn.execute(
            "SELECT harness, session_id, superseded_by FROM sessions ORDER BY file_id"):
        key = _key(h, s)
        successor.setdefault(key, None)
        if by is None:
            live.add(key)
        elif by != s:
            successor[key] = _key(h, by)
    for key in live:
        successor[key] = None
    canon = {}
    for key in successor:
        current, seen = key, set()
        while successor.get(current) in successor and current not in seen:
            seen.add(current)
            current = successor[current]
        canon[key] = current
    return canon


def _unique(conn, canon, table, columns, identity, order=LATEST):
    """One row per identity, as dicts. Each row's session is mapped to its canonical
    session before deduplication, never after; the first row in `order` wins."""
    out, seen = [], set()
    for harness, session_id, file_id, *values in conn.execute(
            f"SELECT harness, session_id, file_id, {', '.join(columns)} FROM {table} ORDER BY {order}"):
        key = _key(harness, session_id)
        row = {"harness": harness, "session": canon.get(key, key), "file_id": file_id,
               **dict(zip(columns, values))}
        mark = tuple(row[name] for name in identity)
        if mark not in seen:
            seen.add(mark)
            out.append(row)
    return out


def _sessions(conn, canon, activity):
    """Canonical sessions whose bounds cover every row mapped to them: a session still
    running ends at its last recorded time. A session only a stamped claim names (one this
    index never read) is known by that activity alone, with no checkout. A session with no
    time at all was never active in any interval and is left out."""
    sessions, parent_of, human_turns = {}, {}, collections.defaultdict(list)

    def widen(key, times, checkout=None):
        entry = sessions.setdefault(key, {"checkout": checkout, "start_ms": None, "end_ms": None})
        known = [at for at in (*times, entry["start_ms"], entry["end_ms"]) if at is not None]
        if known:
            entry["start_ms"], entry["end_ms"] = min(known), max(known)

    for harness, sid, project, worktree, parent, start, end, waits in conn.execute(
            "SELECT harness, session_id, project, worktree, parent_session, start_ms, end_ms, waits "
            "FROM sessions WHERE superseded_by IS NULL ORDER BY file_id"):
        key = _key(harness, sid)
        widen(key, (start, end), (project, worktree) if project else None)
        if parent:
            parent_of[key] = canon.get(_key(harness, parent), _key(harness, parent))
        human_turns[key] += [pair[1] for pair in json.loads(waits)]
    for key, times in activity.items():
        widen(key, times)
    sessions = {key: entry for key, entry in sessions.items() if entry["start_ms"] is not None}
    parent_of = {child: parent for child, parent in parent_of.items() if child in sessions}
    return sessions, parent_of, {key: sorted(times) for key, times in human_turns.items()}


def _note_activity(activity, key, at_ms):
    bounds = activity.get(key)
    if bounds is None:
        activity[key] = [at_ms, at_ms]
    else:
        if at_ms < bounds[0]:
            bounds[0] = at_ms
        if at_ms > bounds[1]:
            bounds[1] = at_ms


def _load_turns(conn, canon):
    """Unique `(at_ms, model, effort)` tuples per canonical session, latest file_id wins."""
    by_session = collections.defaultdict(list)
    seen = set()
    canon_key = {}
    for harness, session_id, response_id, at_ms, model, effort in conn.execute(
            f"SELECT harness, session_id, response_id, at_ms, model, effort FROM turns ORDER BY {LATEST}"):
        mark = (harness, response_id)
        if mark in seen:
            continue
        seen.add(mark)
        pair = (harness, session_id)
        session = canon_key.get(pair)
        if session is None:
            raw = _key(harness, session_id)
            session = canon.get(raw, raw)
            canon_key[pair] = session
        by_session[session].append((at_ms, model, effort))
    return by_session


def _load_shells(conn, canon, activity):
    """Unique shell calls as compact tuples, plus distinct raw `places` and `destinations`
    JSON strings so each distinct string is parsed once instead of per row."""
    shells = []
    places_raw = set()
    dests_raw = set()
    seen = set()
    canon_key = {}
    for harness, session_id, call_id, seq, at_ms, cleared, destinations, places in conn.execute(
            f"SELECT harness, session_id, call_id, seq, at_ms, cleared, destinations, places "
            f"FROM shell_calls ORDER BY {LATEST}"):
        mark = (harness, call_id, seq)
        if mark in seen:
            continue
        seen.add(mark)
        pair = (harness, session_id)
        session = canon_key.get(pair)
        if session is None:
            raw = _key(harness, session_id)
            session = canon.get(raw, raw)
            canon_key[pair] = session
        _note_activity(activity, session, at_ms)
        places_raw.add(places)
        dests_raw.add(destinations)
        shells.append((session, call_id, seq, at_ms, cleared, destinations, places))
    return shells, places_raw, dests_raw


def _factors_of(turns_by_session, skills):
    """factors_of(key, interval): the session's configuration inside the interval:
    model and effort from its turns inside it, skills invoked at or before its end."""
    compiled = {}
    for key, rows in turns_by_session.items():
        if not rows:
            continue
        rows.sort(key=lambda row: row[0])
        times = [row[0] for row in rows]
        first_model, first_effort = rows[0][1], rows[0][2]
        if all(row[1] == first_model and row[2] == first_effort for row in rows):
            compiled[key] = (times, first_model, first_effort, None)
        else:
            compiled[key] = (times, None, None, ([row[1] for row in rows], [row[2] for row in rows]))
    used = collections.defaultdict(list)
    for row in skills:
        used[row["session"]].append(row)

    def one(values):
        return values.pop() if len(values) == 1 and None not in values else None

    def factors_of(key, interval):
        entry = compiled.get(key)
        if entry is None:
            model = effort = None
        elif entry[3] is None:
            times, m, e, _ = entry
            lo = bisect.bisect_left(times, interval[0])
            if lo < len(times) and times[lo] <= interval[1]:
                model, effort = m, e
            else:
                model = effort = None
        else:
            times, _, _, (models, efforts) = entry
            lo = bisect.bisect_left(times, interval[0])
            hi = bisect.bisect_right(times, interval[1])
            model = one(set(models[lo:hi]))
            effort = one(set(efforts[lo:hi]))
        return {"harness": key.split(":", 1)[0],
                "model": model,
                "effort": effort,
                **{f"skill:{row['skill']}": True for row in used.get(key, ()) if row["at_ms"] <= interval[1]}}
    return factors_of


def _placed_writes(rows, locate):
    """Writes placed in a checkout with a repository-relative path. The adapter bases a
    relative (Codex patch) path on the directory current at the write, so a path still
    relative had no known base: it is an unresolved write, placed through its session, as is
    a write with no path. A path no checkout holds is not a write to any artifact and is
    left out."""
    out = []
    for row in rows:
        if row["status"] in ("failed", "resolved"):
            continue
        path = row["path"]
        if path is None or not os.path.isabs(path):
            out.append({"session": row["session"], "at_ms": row["at_ms"], "checkout": None, "rel": None,
                        "status": "unknown"})
            continue
        found = locate(path)
        if found is not None:
            out.append({"session": row["session"], "at_ms": row["at_ms"], "checkout": found[:2],
                        "rel": found[2], "status": row["status"]})
    return out


def _resolve_places(parsed_places, resolve):
    """Resolve each distinct shell `places` list once to `(dirs_tuple, checkouts_or_none)`."""
    dirs_by_raw = {}
    checkouts_by_raw = {}
    for raw, dirs in parsed_places.items():
        resolved = []
        for directory in dirs:
            if not os.path.isabs(directory) or posixpath.basename(posixpath.normpath(directory)) == ".worktrees":
                continue
            project, worktree = resolve(directory)
            if project is not None:
                resolved.append((project, worktree))
        dirs_tuple = tuple(resolved)
        dirs_by_raw[raw] = dirs_tuple
        checkouts_by_raw[raw] = frozenset(dirs_tuple) if dirs else None
    return dirs_by_raw, checkouts_by_raw


def _places(sessions, shells, writes, dirs_by_raw):
    """Each session's placements: its starting checkout at its
    start, every directory of its shell calls, every located write; in time order, and
    within one call in the order its directories were entered."""
    found = collections.defaultdict(list)
    for key, entry in sessions.items():
        if entry["checkout"] is not None:
            found[key].append((entry["start_ms"], entry["checkout"]))
    shell_by_session = collections.defaultdict(list)
    for session, call_id, seq, at_ms, _, _, places_raw in shells:
        if dirs_by_raw[places_raw]:
            shell_by_session[session].append((at_ms, call_id, seq, places_raw))
    for session, items in shell_by_session.items():
        items.sort()
        dest = found[session]
        for at_ms, _, _, places_raw in items:
            for checkout in dirs_by_raw[places_raw]:
                dest.append((at_ms, checkout))
    for row in writes:
        if row["checkout"] is not None:
            found[row["session"]].append((row["at_ms"], row["checkout"]))
    return {key: sorted(items, key=lambda item: item[0]) for key, items in found.items()}


def placed(bundle, session, interval):
    """The checkouts a session was placed in for an interval: those of its placements
    inside it, plus that of its last placement before it. A later placement never counts."""
    items = bundle["places"].get(session, [])
    start = bisect.bisect_left(items, interval[0], key=lambda item: item[0])
    end = bisect.bisect_right(items, interval[1], key=lambda item: item[0])
    return frozenset(checkout for _, checkout in items[max(start - 1, 0):end])


def _declared(parsed_places, writes, tasks, candidates):
    """Every absolute path `load` and `derive` place: shell directories, write paths, task
    links and review artifact paths. Relative paths are never placed."""
    paths = set()
    for dirs in parsed_places.values():
        paths.update(path for path in dirs if os.path.isabs(path))
    paths.update(row["path"] for row in writes if row["path"] and os.path.isabs(row["path"]))
    for task in tasks.values():
        paths.update(task[kind] for kind in ("spec", "plan") if task[kind] and os.path.isabs(task[kind]))
    paths.update(row["artifact_path"] for row in candidates
                 if row["artifact_path"] and os.path.isabs(row["artifact_path"]))
    return paths


def _sessions_by_checkout(places, sessions):
    """Per-checkout span index: every session placed in `checkout`, from its first placement
    there to its end. Covers every session active in an interval and placed in `checkout`
    for that interval (including placements carried over from before the interval)."""
    by_checkout = collections.defaultdict(dict)
    for key, items in places.items():
        end_ms = sessions[key]["end_ms"]
        seen = set()
        for at_ms, checkout in items:
            if checkout not in seen:
                seen.add(checkout)
                by_checkout[checkout][key] = (at_ms, end_ms)
    return {checkout: _Spans(spans) for checkout, spans in by_checkout.items()}


def _index_writes(located):
    """Located writes indexed by checkout and unresolved writes indexed by session."""
    by_checkout = collections.defaultdict(list)
    unresolved = collections.defaultdict(list)
    for row in located:
        if row["checkout"] is not None:
            by_checkout[row["checkout"]].append(row)
        else:
            unresolved[row["session"]].append(row)
    return ({checkout: _ByTime(rows) for checkout, rows in by_checkout.items()},
            {session: _ByTime(rows) for session, rows in unresolved.items()})


def _index_shells(shells, parsed_dests, dest_has_mkdir, checkouts_by_raw):
    """Shell calls that can ever count as uncleared or mkdir, indexed by session."""
    by_session = collections.defaultdict(list)
    for session, _, _, at_ms, cleared, dest_raw, places_raw in shells:
        if not cleared or dest_has_mkdir[dest_raw]:
            by_session[session].append({"session": session, "at_ms": at_ms, "cleared": bool(cleared),
                                        "destinations": parsed_dests[dest_raw],
                                        "checkouts": checkouts_by_raw[places_raw]})
    return {session: _ByTime(rows) for session, rows in by_session.items()}


def load(conn, place, now_ms):
    """The evidence bundle every outcome derivation reads. It depends on
    the index alone: a session's end is its last recorded time, never `now_ms`, which the
    signature carries for derivations that measure against the clock. `place(paths) -> names.Places`
    places the declared files and directories in checkouts."""
    canon = canonical_sessions(conn)
    writes = _unique(conn, canon, "file_writes", ("call_id", "seq", "at_ms", "path", "status"),
                     ("harness", "call_id", "seq"), SETTLED_FIRST)
    activity = {}
    shells, places_raw, dests_raw = _load_shells(conn, canon, activity)
    commands = _unique(conn, canon, "task_commands", ("call_id", "seq", "at_ms", "verb", "task_id", "status"),
                       ("harness", "call_id", "seq"), SETTLED_FIRST)
    candidates = _unique(conn, canon, "review_candidates",
                         ("record_offset", "at_ms", "verdict", "artifact", "artifact_path", "labels"),
                         ("session", "at_ms"))
    events = [dict(zip(("task_id", "note_index", "at_ms", "kind", "state", "session_key", "detail"), row))
              for row in conn.execute("SELECT task_id, note_index, at_ms, kind, state, session_key, detail "
                                      "FROM task_events ORDER BY task_id, note_index")]
    for row in (*writes, *commands, *candidates):
        _note_activity(activity, row["session"], row["at_ms"])
    for event in events:
        if event["session_key"]:
            event["session_key"] = canon.get(event["session_key"], event["session_key"])
            _note_activity(activity, event["session_key"], event["at_ms"])
    sessions, parent_of, human_turns = _sessions(conn, canon, activity)
    ok = [{"session": c["session"], "at_ms": c["at_ms"], "verb": c["verb"], "task_id": c["task_id"]}
          for c in commands if c["status"] == "ok"]
    tasks = {row[0]: dict(zip(("task_id", "project", "started_ms", "spec", "plan", "created_ms", "missing_since_ms"), row))
             for row in conn.execute(
                 "SELECT task_id, project, started_ms, spec, plan, created_ms, missing_since_ms FROM task_records")}
    found = claims.windows(events, [c for c in ok if c["verb"] in claims.COMMAND_ACTIONS],
                           lambda key: sessions[key]["end_ms"])
    turns = _load_turns(conn, canon)
    skill_rows = _unique(conn, canon, "skill_calls", ("call_id", "at_ms", "skill"),
                         ("harness", "call_id", "skill"))
    parsed_places = {raw: json.loads(raw) for raw in places_raw}
    parsed_dests = {raw: tuple(json.loads(raw)) for raw in dests_raw}
    dest_has_mkdir = {raw: any(d.startswith("mkdir:") for d in dests) for raw, dests in parsed_dests.items()}
    located_places = place(_declared(parsed_places, writes, tasks, candidates))
    resolve, locate = located_places.resolve, located_places.locate
    dirs_by_raw, checkouts_by_raw = _resolve_places(parsed_places, resolve)
    located = _placed_writes(writes, locate)
    places = _places(sessions, shells, located, dirs_by_raw)
    writes_by_checkout, unresolved_writes_by_session = _index_writes(located)
    return {"sessions": sessions, "canon": canon,
            "active": _Spans({key: (entry["start_ms"], entry["end_ms"]) for key, entry in sessions.items()}),
            "sessions_by_checkout": _sessions_by_checkout(places, sessions),
            "parent_of": parent_of, "human_turns": human_turns,
            "skills": sorted({row["skill"] for row in skill_rows}),
            "writes": _ByTime(located),
            "writes_by_checkout": writes_by_checkout,
            "unresolved_writes_by_session": unresolved_writes_by_session,
            "places": places,
            "shells": _LazyShells(shells, parsed_dests, checkouts_by_raw),
            "shells_by_session": _index_shells(shells, parsed_dests, dest_has_mkdir, checkouts_by_raw),
            "commands": ok, "events": events, "tasks": tasks, "locate": locate,
            "windows": found, "holding": claims.Holding(found, parent_of),
            "factors_of": _factors_of(turns, skill_rows), "candidates": candidates}


def _placed(bundle):
    inferred, unplaced = collections.defaultdict(list), []
    for row in bundle["candidates"]:
        key, at = row["session"], row["at_ms"]
        locator = f"{key}#file{row['file_id']}:{row['record_offset']}"
        target = bundle["holding"].review_target(key, at)
        if len(target) != 1:
            unplaced.append((locator, at, "no_task" if not target else "several_tasks"))
            continue
        if row["artifact"] == "unknown":
            unplaced.append((locator, at, "artifact_unknown"))
        inferred[next(iter(target))].append(
            {"locator": locator, "session": key, "at_ms": at, "artifact": row["artifact"],
             "verdict": row["verdict"], "labels": json.loads(row["labels"]),
             "artifact_path": row["artifact_path"]})
    return inferred, unplaced


def _recorded(bundle):
    notes, reviews = collections.defaultdict(list), collections.defaultdict(list)
    for command in bundle["commands"]:
        if command["verb"] == "review":
            reviews[command["task_id"]].append(command)
    for event in bundle["events"]:
        if event["kind"] != "review":
            continue
        detail = json.loads(event["detail"])
        near = [c for c in reviews[event["task_id"]]
                if event["at_ms"] - RECIPIENT_BEFORE_MS <= c["at_ms"] <= event["at_ms"] + RECIPIENT_AFTER_MS]
        recipient = max(near, key=lambda c: c["at_ms"])["session"] if near else None
        notes[event["task_id"]].append({"note_index": event["note_index"], "at_ms": event["at_ms"],
                                        "artifact": detail["artifact"], "round": detail["round"],
                                        "verdict": detail["verdict"], "findings": detail["findings"],
                                        "reviewer": detail["reviewer"], "recipient": recipient})
    return notes


def _task_start(bundle, task_id, fallback):
    started = (bundle["tasks"].get(task_id) or {}).get("started_ms")
    return min([t for t in (started, bundle["holding"].first_start(task_id)) if t is not None],
               default=fallback)


def _checkouts(bundle, task_id, interval, recipient, claimants, claimant_places=None):
    """The task's project's checkouts its claimants in the interval, and the round's
    recipient, were placed in for the interval."""
    project = (bundle["tasks"].get(task_id) or {}).get("project")
    found = set()
    if claimant_places is not None:
        for p in claimant_places.values():
            found.update(p)
        if recipient and recipient not in claimant_places:
            found.update(placed(bundle, recipient, interval))
    else:
        keys = claimants | ({recipient} if recipient else set())
        for key in keys:
            found.update(placed(bundle, key, interval))
    return {checkout for checkout in found if checkout[0] == project}


def _repository_path(path, locate):
    """A task's link or a review's cited path as a repository-relative path; None when it
    names no place in a checkout (the round is then `no_path`)."""
    if path is None:
        return None
    if os.path.isabs(path):
        found = locate(path)
        return found[2] if found else None
    path = posixpath.normpath(path)
    return None if path in (".", "..") or path.startswith("../") else path


def _placed_sessions(bundle, interval, claimants, roots=None, claimant_places=None):
    """The sessions active in the interval and its claimants, each with the checkouts it
    was placed in for the interval in place of its starting checkout. When `roots` is given,
    only claimants and active sessions placed in `roots` for the interval are included."""
    if claimant_places is None:
        claimant_places = {key: placed(bundle, key, interval) for key in claimants}
    if roots is None:
        keys = claimants | bundle["active"].overlapping(*interval)
        return {key: {"start_ms": bundle["sessions"][key]["start_ms"],
                      "end_ms": bundle["sessions"][key]["end_ms"],
                      "checkouts": claimant_places[key] if key in claimant_places
                      else placed(bundle, key, interval)}
                for key in keys}
    out = {key: {"start_ms": bundle["sessions"][key]["start_ms"],
                 "end_ms": bundle["sessions"][key]["end_ms"],
                 "checkouts": p}
           for key, p in claimant_places.items()}
    if not roots:
        return out
    by_checkout = bundle["sessions_by_checkout"]
    candidates = set()
    for checkout in roots:
        spans = by_checkout.get(checkout)
        if spans is not None:
            candidates.update(spans.overlapping(*interval))
    for key in candidates - claimants:
        p = placed(bundle, key, interval)
        if not p.isdisjoint(roots):
            entry = bundle["sessions"][key]
            out[key] = {"start_ms": entry["start_ms"], "end_ms": entry["end_ms"], "checkouts": p}
    return out


def _scoped_writes(bundle, interval, roots, sessions):
    if not roots:
        return []
    writes = []
    by_checkout = bundle["writes_by_checkout"]
    for checkout in roots:
        bucket = by_checkout.get(checkout)
        if bucket is not None:
            writes.extend(bucket.between(*interval))
    unresolved = bundle["unresolved_writes_by_session"]
    for key in sessions:
        bucket = unresolved.get(key)
        if bucket is not None:
            writes.extend(bucket.between(*interval))
    return writes


def _scoped_shells(bundle, interval, roots, sessions):
    if not roots:
        return []
    shells = []
    by_session = bundle["shells_by_session"]
    for key in sessions:
        bucket = by_session.get(key)
        if bucket is not None:
            shells.extend(bucket.between(*interval))
    return shells


def _attribute(bundle, task_id, artifact, interval, path, recipient, own):
    """Both attributions of a round: write attribution and, beside it, claim
    attribution with its cross-check against it. `own` holds the task's own spec and plan
    paths, which are excluded from implementation attribution."""
    claimants = bundle["holding"].claimants(task_id, *interval)
    claimant_places = {key: placed(bundle, key, interval) for key in claimants}
    checkouts = _checkouts(bundle, task_id, interval, recipient, claimants, claimant_places)
    # Mirrors authorship._impl_scope so scoping never narrows past what attribute/claimed read.
    if artifact == "impl":
        c_placed = set().union(*claimant_places.values()) & checkouts if claimant_places else set()
        worktrees = {checkout for checkout in c_placed if checkout[1] != "main"}
        roots = worktrees or {checkout for checkout in checkouts if checkout[1] == "main"}
    else:
        roots = checkouts
    sessions = _placed_sessions(bundle, interval, claimants, roots=roots, claimant_places=claimant_places)
    args = (artifact, task_id, interval, path, checkouts, claimants, sessions,
            _scoped_writes(bundle, interval, roots, sessions),
            _scoped_shells(bundle, interval, roots, sessions),
            bundle["holding"].holding, bundle["factors_of"], bundle["skills"])
    written = authorship.attribute(*args, own=own)
    return {"writes": written, "claims": authorship.claimed(*args, written, own=own)}


def _own(task, locate):
    """The task's own recorded spec and plan as repository paths."""
    return frozenset(filter(None, (_repository_path(task[kind], locate)
                                   for kind in ("spec", "plan") if task.get(kind))))


def _rows(bundle):
    inferred, unplaced = _placed(bundle)
    recorded = _recorded(bundle)
    series_rows, round_rows, disagreements = [], [], []
    for task_id in sorted(set(inferred) | set(recorded)):
        task = bundle["tasks"].get(task_id) or {}
        own = _own(task, bundle["locate"])
        for found in _rounds.series(recorded.get(task_id, []), inferred.get(task_id, []),
                                   bundle["human_turns"]):
            artifact = found["artifact"]
            series_rows.append((task_id, artifact, found["source"], int(found["complete"]),
                                found["reason"], len(found["rounds"])))
            disagreements += [(task_id, d["note_index"], d["field"]) for d in found["disagreements"]]
            # Each round's production interval starts after the previous arrival:
            # attribution's interval is inclusive, so a boundary write counts once.
            first = found["rounds"][0]["at_ms"]
            start = min(_task_start(bundle, task_id, first), first)
            for seq, item in enumerate(found["rounds"]):
                path = None
                if artifact in ("spec", "plan"):
                    path = _repository_path(task.get(artifact) or item["artifact_path"], bundle["locate"])
                interval = (start, item["at_ms"])
                credit = _attribute(bundle, task_id, artifact, interval, path, item["recipient"], own)
                round_rows.append((task_id, artifact, seq, item["n"], item["at_ms"], item["verdict"],
                                   item["rubric"], json.dumps(item["findings"], sort_keys=True),
                                   item["evidence"], item["recipient"], item["locator"],
                                   json.dumps(credit, sort_keys=True)))
                start = item["at_ms"] + 1
    return series_rows, round_rows, unplaced, disagreements


def _task_rows(bundle, now_ms):
    """One row per task with an eligible close: its reopens in the window
    from its first eligible close, complete once `now_ms` is past it; its close-time
    dispositions; and its task authorship, the implementation rule applied over the whole
    task from its first start to that close, in both attributions."""
    by_task = collections.defaultdict(list)
    for event in bundle["events"]:
        by_task[event["task_id"]].append(event)
    rows = []
    for task_id, events in sorted(by_task.items()):
        if bundle["tasks"][task_id]["missing_since_ms"] is not None:
            continue   # a stale record, no longer listed by the tasks CLI (a renamed prefix)
        found = _reopens.task_outcome(events)
        close = found["first_close_ms"]
        if close is None:
            continue
        # First start: the record's, a claim window's, or an unstamped start note's. Stored
        # only when known (the cohort needs proof of it); attribution alone falls back to the close.
        known = [t for t in (_task_start(bundle, task_id, None),
                             *(e["at_ms"] for e in events if e["kind"] == "start")) if t is not None]
        start = min(known, default=None)
        own = _own(bundle["tasks"].get(task_id) or {}, bundle["locate"])
        begin = close if start is None else min(start, close)
        credit = _attribute(bundle, task_id, "impl", (begin, close), None, None, own)
        window = _reopens.in_window(found, WINDOW_MS)
        rows.append((task_id, close, int(now_ms - close >= WINDOW_MS),
                     int(window["reopened"]), window["excluded"],
                     json.dumps(found["dispositions"], sort_keys=True)
                     if found["dispositions"] is not None else None,
                     json.dumps(credit, sort_keys=True), 0, 0, 0, start))
    return rows


def _links(bundle, judgments):
    """One link per (follow-up, concerned) pair: a recorded `concerns:` note wins
    over a judgment under the current rubric, and a judgment of any other kind beside it,
    `none` included, is a conflict; a judgment alone is an inferred link unless it found
    none."""
    recorded = {}
    for event in bundle["events"]:
        if event["kind"] == "concerns":
            detail = json.loads(event["detail"])
            recorded[(event["task_id"], detail["concerns"])] = detail["kind"]
    judged = {(row["followup"], row["concerned"]): row["kind"]
              for row in judgments if row["rubric"] == followups.RUBRIC}
    rows = []
    for pair, kind in sorted(recorded.items()):
        rows.append((*pair, kind, "claimed", int(judged.get(pair, kind) != kind)))
    for pair, kind in sorted(judged.items()):
        if pair not in recorded and kind != "none":
            rows.append((*pair, kind, "inferred", 0))
    return rows


def _apply_links(task_rows, links, tasks):
    """Each closed task's defects, changes and extensions: links whose follow-up was
    created within the window after the task's first eligible close."""
    counts = collections.defaultdict(collections.Counter)
    closes = {row[0]: row[1] for row in task_rows}
    for followup, concerned, kind, _, _ in links:
        created = (tasks.get(followup) or {}).get("created_ms")
        close = closes.get(concerned)
        if close is not None and created is not None and 0 < created - close <= WINDOW_MS:
            counts[concerned][kind] += 1
    return [(*row[:7], counts[row[0]]["defect"], counts[row[0]]["change"], counts[row[0]]["extension"], row[10])
            for row in task_rows]


def derive(conn, place, now_ms, judgments=()):
    """Replace the outcome tables from the index, reading and writing in one transaction.
    `place(paths) -> names.Places` places the declared files and directories.
    `judgments` are the follow-up judgments read from the private judgments file."""
    with db.transaction(conn):
        bundle = load(conn, place, now_ms)
        series_rows, round_rows, unplaced, disagreements = _rows(bundle)
        links = _links(bundle, judgments)
        task_rows = _apply_links(_task_rows(bundle, now_ms), links, bundle["tasks"])
        counts = {"series": len(series_rows), "rounds": len(round_rows), "unplaced": len(unplaced),
                  "disagreements": len(disagreements), "tasks": len(task_rows), "links": len(links)}
        versions = {"review": review_text.VERSION, "clear": shell_clear.VERSION,
                    "place": calls.PLACE_VERSION, "authorship": authorship.VERSION,
                    "claims": authorship.CLAIMS_VERSION, "followup": followups.RUBRIC,
                    "tasks": TASKS_VERSION}
        for table in TABLES:
            conn.execute(f"DELETE FROM {table}")
        conn.executemany("INSERT INTO outcome_series VALUES (?, ?, ?, ?, ?, ?)", series_rows)
        conn.executemany("INSERT INTO outcome_rounds VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", round_rows)
        conn.executemany("INSERT OR REPLACE INTO outcome_unplaced VALUES (?, ?, ?)", unplaced)
        conn.executemany("INSERT OR IGNORE INTO outcome_disagreements VALUES (?, ?, ?)", disagreements)
        conn.executemany("INSERT INTO outcome_tasks (task_id, first_close_ms, window_complete, reopens, "
                         "reopens_excluded, dispositions, authorship, defects, changes, extensions, "
                         "first_start_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", task_rows)
        conn.executemany("INSERT INTO outcome_links VALUES (?, ?, ?, ?, ?)", links)
        conn.execute("INSERT OR REPLACE INTO outcome_derivations VALUES (?, ?, ?)",
                     (now_ms, json.dumps(versions, sort_keys=True), json.dumps(counts, sort_keys=True)))
    return counts
