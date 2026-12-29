"""Repeat approval requests per week and harness, for the weekly review.

Typed decisions in the task records are the main source. A repeat is a candidate: the records
show that an accepted approval for the same work stood, not whether asking again was needed.
Transcript approvals that no typed decision matches are listed beside them, since a request
that was never recorded cannot be counted as a repeat.
"""

from collections import defaultdict
from concurrent.futures import BrokenExecutor
import datetime as dt
import sqlite3
import statistics

from obs.index import db
from obs.reports import _approval_replies
from obs.work import decisions, task_records

__all__ = ["collect"]

MATCH_MS = 30 * 60_000  # a typed decision this near a transcript approval records it
# When the instructions about repeat approvals changed on the host this was built for.
CHANGES = (("2026-12-27T22:07:15Z", "approval rules revised"),
           ("2026-12-29T11:57:48Z", "one approval covers a goal; tracker refuses a repeat that names no new boundary"))
TYPED_ONLY = ("agy", "pi")


def _ms(text):
    return int(dt.datetime.fromisoformat(text).timestamp() * 1000)


def _week(at_ms, tz):
    day = dt.datetime.fromtimestamp(at_ms / 1000, tz).date()
    return (day - dt.timedelta(days=day.weekday())).isoformat()


def _minutes(ms):
    return round(ms / 60_000, 1)


def _row(week, harness, requests, replies, sessions):
    """One harness over one week, the whole window or the baseline. `sessions` counts the
    interactive ones read; it and `replies` are None where transcripts are not read."""
    runs = [r for r in requests if not r.design and r.outcome != "withdraw"]
    repeats = [r for r in runs if r.repeats]
    chains = defaultdict(int)
    for request in repeats:
        chains[request.asked_by] += 1
    waits = [r.answered_ms - r.asked_ms for r in repeats if r.answered_ms is not None]
    return {
        "week": week, "harness": harness,
        "sessions": sessions,
        "requests": len(runs), "repeats": len(repeats),
        "boundary_named": sum(r.boundary is not None for r in repeats),
        "repeat_sessions": len(chains), "most_in_session": max(chains.values(), default=0),
        "elapsed_median_min": _minutes(statistics.median(waits)) if waits else None,
        "elapsed_total_min": _minutes(sum(waits)) if waits else None,
        "design_reviews": sum(r.design and r.outcome != "withdraw" for r in requests),
        "withdrawn": sum(r.outcome == "withdraw" for r in requests),
        "replies": None if replies is None else len(replies),
        "unrecorded": None if replies is None else sum(where is None for _, where in replies)}


def _recorded(reply, near):
    """How a transcript approval was recorded: `approval`, another decision kind, or None."""
    kinds = {kind for at_ms, kind in near.get(reply.session, ()) if abs(at_ms - reply.at_ms) <= MATCH_MS}
    return "approval" if "approval" in kinds else min(kinds, default=None)


def _rows(requests, replies, sessions, tz):
    weeks, live = defaultdict(lambda: ([], [])), defaultdict(int)
    for request in requests:
        for week in (_week(request.asked_ms, tz), "all"):
            weeks[week, request.harness][0].append(request)
    for reply, where in replies:
        for week in (_week(reply.at_ms, tz), "all"):
            weeks[week, reply.harness][1].append((reply, where))
    for session in sessions:
        # A session belongs to the week it started in, so weeks add up to the window.
        for week in (_week(session["start_ms"], tz), "all"):
            live[week, session["harness"]] += 1
    rows = []
    for week, harness in sorted({*weeks, *live}):
        asked, found = weeks[week, harness]
        read = harness in _approval_replies.HARNESSES
        rows.append(_row(week, harness, asked, found if read else None, live[week, harness] if read else None))
    return rows


def _baseline(requests):
    """Every typed request before the rules first changed, whatever the window. Transcripts that
    far back are not read."""
    until, harnesses = _ms(CHANGES[0][0]), defaultdict(list)
    for request in requests:
        if request.kind == "approval" and request.asked_ms < until:
            harnesses[request.harness].append(request)
    return [_row(f"before {CHANGES[0][0][5:10]}", harness, asked, None, None)
            for harness, asked in sorted(harnesses.items())]


def report(requests, replies, sessions, since_ms, now_ms, tz):
    """The payload from requests already marked by `decisions.mark_repeats`."""
    near = defaultdict(list)
    for request in requests:
        near[request.asked_by].append((request.asked_ms, request.kind))
        if request.answered_ms is not None:
            near[request.answered_by].append((request.answered_ms, request.kind))
    asked = [r for r in requests if r.kind == "approval" and since_ms <= r.asked_ms < now_ms]
    matched = [(reply, _recorded(reply, near)) for reply in replies]
    task_of = {r.id: r.task for r in requests}
    return {
        "baseline": _baseline(requests),
        "weeks": _rows(asked, matched, [s for s in sessions if s["start_ms"] >= since_ms], tz),
        "repeats": [{"asked_ms": r.asked_ms, "session": r.asked_by, "task": r.task, "decision": r.id,
                     "follows": r.repeats, "follows_task": task_of.get(r.repeats), "boundary": r.boundary, "outcome": r.outcome,
                     "elapsed_min": None if r.answered_ms is None else _minutes(r.answered_ms - r.asked_ms)}
                    for r in asked if r.repeats],
        "unrecorded": [{"at_ms": reply.at_ms, "session": reply.session, "form": reply.form,
                        "ref": f"file:{reply.path}#L{reply.line}"} for reply, where in matched if where is None],
        "changes": [{"at_ms": _ms(at), "text": text} for at, text in CHANGES if _ms(at) < now_ms]}


def collect(state_dir, env, since_ms, now_ms, tz):
    """The window's payload, or its status and reason when the records or index cannot be read."""
    try:
        requests, tasks, records = decisions.read(env)
        if not records["projects"]:
            return {"status": "unreadable", "reason": f"no task records: {', '.join(records['unreadable']) or 'no projects'}"}
        decisions.mark_repeats(requests, tasks)
        conn = db.open_index_readonly(state_dir)
        try:
            replies, sessions, missing = _approval_replies.scan(conn, since_ms, now_ms)
        finally:
            conn.close()
    except (*task_records.LISTING_ERRORS, sqlite3.Error, BrokenExecutor) as error:
        return {"status": "unreadable", "reason": f"{type(error).__name__}: {error}"}
    return {"status": "ok", **report(requests, replies, sessions, since_ms, now_ms, tz),
            "coverage": {**records, "transcripts_unreadable": missing, "typed_only": list(TYPED_ONLY),
                         "typed_from_ms": min((r.asked_ms for r in requests), default=None)}}
