"""The quiet report: each quiet park beside the runs that followed it.

Reads the temp views quiet_parks, quiet_runs, quiet_claims and quiet_shared, which
views.apply.apply_views creates for the connection. Expected, observed and claimed values stay
in separate columns; any bounded time makes a row's observed class `inferred`.
"""

import datetime
import json

from obs import intervals

MIN_RUN_MS = 60_000  # a run whose longest possible duration is shorter is a routine command
WIDE_MS = 60_000     # a duration range wider than this adds a wide_bound warning
# Declared run diagnostics, never the decoder resume payload.
COUNTERS = ("unattributed_scripts", "unmatched_poll", "session_reused", "unmatched_wait")


def _rows(conn, sql):
    cursor = conn.execute(sql)
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor]


def _grouped(conn, sql):
    groups = {}
    for row in _rows(conn, sql):
        groups.setdefault((row["task_id"], row["park_note"]), []).append(row)
    return groups


def _minutes(ms):
    return None if ms is None else round(ms / 60_000, 1)


def _at(ms):
    if ms is None:
        return None
    return datetime.datetime.fromtimestamp(ms / 1000, datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def duration_range(run):
    """The shortest and longest duration the run's bounds allow, in ms."""
    return max(0, run["end_lo_ms"] - run["start_hi_ms"]), run["end_ms"] - run["start_ms"]


def _exact(run):
    return run["start_hi_ms"] == run["start_ms"] and run["end_lo_ms"] == run["end_ms"]


def _row(park, runs, claims, shared):
    closed = [run for run in runs if run["end_ms"] is not None]
    counted = [run for run in closed if duration_range(run)[1] >= MIN_RUN_MS]
    ranges = [duration_range(run) for run in counted]
    sources = [f"{run['path']}#{run['call_id']}" for run in counted]
    details = [json.loads(claim["detail"]) for claim in claims]
    window = (park["close_ms"] - park["open_ms"]
              if park["open_ms"] is not None and park["close_ms"] is not None else None)
    return {
        "task_id": park["task_id"], "park_note": park["park_note"],
        "parked_at": _at(park["parked_ms"]), "checkout": park["checkout"],
        "needs": park["needs"], "est_min": park["est_min"],
        "resume_at": _at(park["open_ms"]), "session_key": park["session_key"],
        "window_min": _minutes(window), "window_end": park["window_end"],
        "runs": len(counted),
        "longest_lo_min": _minutes(max((lo for lo, _ in ranges), default=None)),
        "longest_hi_min": _minutes(max((hi for _, hi in ranges), default=None)),
        "union_lo_min": (_minutes(intervals.union_ms((run["start_hi_ms"], run["end_lo_ms"]) for run in counted))
                         if counted else None),
        "union_hi_min": (_minutes(intervals.union_ms((run["start_ms"], run["end_ms"]) for run in counted))
                         if counted else None),
        "open_runs": len(runs) - len(closed),
        "observed_class": ("none" if not counted
                           else "observed" if all(map(_exact, counted)) else "inferred"),
        "attempts": len(claims),
        "claimed_min": round(sum(detail["actual_min"] for detail in details), 1) if details else None,
        "outcomes": ",".join(claim["outcome"] for claim in claims) or None,
        "causes": "; ".join(detail["cause"] for detail in details if detail["cause"]) or None,
        "shared_with": ",".join(sorted(row["other"] for row in shared)) or None,
        "warnings": [f"wide_bound {source}" for (lo, hi), source in zip(ranges, sources)
                     if hi - lo > WIDE_MS],
        "run_list": [{"offset_min": _minutes(run["start_ms"] - park["open_ms"]),
                      "lo_min": _minutes(lo), "hi_min": _minutes(hi), "mode": run["mode"],
                      "end_basis": run["end_basis"], "status": run["status"],
                      "exit_code": run["exit_code"],
                      "session": f"{run['harness']}:{run['session_id']}", "source": source}
                     for run, (lo, hi), source in zip(counted, ranges, sources)],
    }


SELECTED_TASKS = """
    FROM task_records t CROSS JOIN report_params p
    WHERE (p.project IS NULL OR t.project = p.project)
      AND (p.task_id IS NULL OR t.task_id = p.task_id)"""
SELECTED_EVENTS = """
    FROM task_events e JOIN task_records t USING (task_id) CROSS JOIN report_params p
    WHERE (p.project IS NULL OR t.project = p.project)
      AND (p.task_id IS NULL OR t.task_id = p.task_id)
      AND (p.since_ms IS NULL OR e.at_ms >= p.since_ms)"""


def _count(conn, sql):
    return conn.execute(sql).fetchone()[0]


def _diagnostics(conn, parks, rows):
    """Task diagnostics follow the report's selection; adapter counters are per transcript
    file, not per task, so they are reported whole under `index_wide`."""
    counters = dict.fromkeys(COUNTERS, 0)
    for (text,) in conn.execute("SELECT parser_state FROM files"):
        for name, value in (json.loads(text).get("run_diagnostics") or {}).items():
            counters[name] = counters.get(name, 0) + value
    known = {key for (key,) in conn.execute(
        "SELECT DISTINCT harness || ':' || session_id FROM sessions")}
    return {
        "unrecognized_recipe": _count(conn, "SELECT COUNT(*)" + SELECTED_EVENTS +
                                      " AND e.kind = 'park' AND CASE WHEN e.kind = 'park' THEN "
                                      "json_extract(e.detail, '$.unrecognized_recipe') END = 1"),
        "unrecognized_run": _count(conn, "SELECT COUNT(*)" + SELECTED_EVENTS +
                                   " AND e.state = 'unrecognized_run'"),
        "divergent_copies": _count(conn, "SELECT COUNT(*)" + SELECTED_TASKS +
                                   " AND t.divergent IS NOT NULL"),
        "unstamped_resumes": sorted(
            f"task:{park['task_id']}:note:{park['park_note']}" for park in parks
            if park["next_kind"] in ("start", "resume") and park["next_session"] is None),
        "sessions_not_indexed": sorted({park["session_key"] for park in parks
                                        if park["session_key"] and park["session_key"] not in known}),
        "open_runs": sum(row["open_runs"] for row in rows),
        "wide_bound": sum(len(row["warnings"]) for row in rows),
        "index_wide": counters,
    }


def assemble(conn):
    parks = _rows(conn, "SELECT * FROM quiet_parks ORDER BY parked_ms, task_id, park_note")
    runs = _grouped(conn, "SELECT * FROM quiet_runs ORDER BY start_ms, run_id")
    claims = _grouped(conn, "SELECT * FROM quiet_claims ORDER BY note_index")
    shared = _grouped(conn, "SELECT * FROM quiet_shared")
    rows = []
    for park in parks:
        key = (park["task_id"], park["park_note"])
        rows.append(_row(park, runs.get(key, []), claims.get(key, []), shared.get(key, [])))
    return {"rows": rows, "diagnostics": _diagnostics(conn, parks, rows)}
