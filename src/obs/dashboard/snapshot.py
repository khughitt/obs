"""The dashboard snapshot (docs/dashboard.md): fact rows read
from the index outside any hook, one owner per response and per call, aggregated only by
the page."""

import collections
import contextlib
import datetime as dt
import json
import os
from pathlib import Path
import sqlite3
import subprocess

from obs.dashboard import _changes, _health, health_view
from obs.harness import usage
from obs.harness.stores import HARNESSES, LABELS
from obs.index import db, lock
from obs.reports import lore_context, usage_trend
from obs.outcomes import report
from obs.outcomes import derive
from obs.observer import reconcile
from obs import quiet_hours
from obs.state import state_directory
from obs.views import apply, calendar, holders, reuse, style
from obs.views.apply import freeze_turn_owners

SQL = Path(__file__).parent / "sql"


NEEDS_TURN_OWNERS = ("task_usage", "task_diagnostics", "tasks", "task_stages")


def thaw_turn_owners(conn, now_ms, *, declarations=None):
    """Recreate the ordinary views and drop the frozen turn_owners, whatever state the build
    ended in. Pass `declarations` if none were previously registered on `conn`."""
    try:
        apply.apply_views(conn, now_ms=now_ms, declarations=declarations)
    except BaseException as error:
        try:
            apply.thaw_turn_owners(conn)
        except Exception as thaw_error:
            error.add_note(f"thaw_turn_owners also failed: {thaw_error!r}")
            for note in getattr(thaw_error, "__notes__", ()):
                error.add_note(note)
        raise
    apply.thaw_turn_owners(conn)


def cost_rows(conn, now_ms, *, declarations=None):
    """(columns, rows) of the cost view for every task, whatever its status: the snapshot's
    single evaluation. Requires harness `declarations` (passed here or previously registered
    on `conn`). The default views are restored after."""
    apply.apply_views(conn, now_ms=now_ms, any_status=True, declarations=declarations)
    try:
        cursor = conn.execute("SELECT * FROM cost")
        return [column[0] for column in cursor.description], [list(row) for row in cursor]
    finally:
        apply.apply_views(conn, now_ms=now_ms, declarations=declarations)


def own_costs_from(columns, rows):
    """Whole-task output tokens per task (what the outcome report's `_costs` reads)."""
    task, scope, stage, output = (columns.index(c) for c in ("task_id", "scope", "stage", "output_tokens"))
    return {row[task]: row[output] for row in rows if row[scope] == "own" and row[stage] == "*"}


def closed_roots(conn, since_ms):
    """The roots `since_ms` selects in views/sql/cost.sql (`selected`): status done or dropped, closed_ms >= since_ms."""
    return {row[0] for row in conn.execute(
        "SELECT task_id FROM task_closes WHERE status IN ('done', 'dropped') AND closed_ms >= ?",
        (since_ms,))}


TOKENS = ("context_tokens", "cached_tokens", "cache_write_tokens", "uncached_tokens",
          "output_tokens")
SESSION_MEASURES = ("active_seconds", "human_turns", "interruptions", "compactions",
                    "questions", "questions_with_rec", "rec_accepted", "stalls",
                    "turn_one_context")


def _measure(harness, name, available=True, waiting_on=(), reason=None):
    return {"harness": harness, "measure": name, "available": available,
            "waiting_on": list(waiting_on), "reason": reason}


# Measures counted from decoded tool calls: a harness whose declaration names no tool
# kinds has none indexed, so a zero would not be an observation.
TOOL_MEASURES = ("tool_calls", "skill_calls", "questions", "tool_errors", "failed_calls",
                 "truncated_outputs", "questions_with_rec", "rec_accepted", "failure_labels")


def _declared(harness, name, declarations):
    """Availability and reason for one measure from the harness's declaration."""
    declaration, label = declarations[harness], LABELS[harness]
    if name in TOOL_MEASURES and not declaration["tool_kinds"]:
        return False, f"{label} tool calls are not decoded"
    if name == "cache_write_tokens" and (harness, name) in usage.absent(declarations):
        return False, f"{label} does not record cache-write tokens"
    if name in ("questions_with_rec", "rec_accepted") and not declaration["features"]["question_option_labels"]:
        return False, f"{label} questions carry no recommendation labels"
    if name == "hook_runs" and "turn_end" not in declaration["applied"]:
        return False, f"{label} hook runs are not indexed"
    if name == "failure_labels" and "results[].diagnostic" in declaration["absent"]:
        return False, f"{label} failure modes are not classified"
    return True, None


def _declared_measure(harness, name, declarations):
    available, reason = _declared(harness, name, declarations)
    return _measure(harness, name, available, (), reason)


def measures(declarations):
    """OBS publication choices plus native availability from this command's declarations."""
    return [
        *(_declared_measure(h, m, declarations) for h in HARNESSES
          for m in ("turns", "tokens", "tool_calls", "skill_calls", "active_seconds",
                    "human_turns", "interruptions", "compactions", "questions", "stalls",
                    "turn_one_context", "tool_errors", "failed_calls", "truncated_outputs")),
        *(_declared_measure(h, "cache_write_tokens", declarations) for h in HARNESSES),
        *(_declared_measure(h, m, declarations)
          for h in HARNESSES for m in ("questions_with_rec", "rec_accepted")),
        *(_declared_measure(h, "hook_runs", declarations) for h in HARNESSES),
        *(_declared_measure(h, "failure_labels", declarations) for h in HARNESSES),
        *(_measure(h, "loops", False, (), "loop episodes are not detected yet")
          for h in HARNESSES),
        *(_measure(h, "tests", False, (), "Test timings are not shown in the dashboard yet")
          for h in HARNESSES),
        *(_measure(h, "ci", False, (), "CI runs are not collected")
          for h in HARNESSES),
    ]


# The measure behind each column the page reads.
TOKEN_MEASURES = {**{column: "tokens" for column in TOKENS},
                  "cache_write_tokens": "cache_write_tokens"}
NULLABLE = {
    "usage": {"turns": "turns", **TOKEN_MEASURES},
    "task_usage": {"turns": "turns", **TOKEN_MEASURES},
    "tools": {"calls": "tool_calls", "errors": "tool_errors", "cut": "truncated_outputs",
              "cut_known": "truncated_outputs"},
    "skills": {"calls": "skill_calls"},
    "sessions": {column: column for column in SESSION_MEASURES},
}


def measure(harness, name, *, declarations):
    entry = next((m for m in measures(declarations)
                  if (m["harness"], m["measure"]) == (harness, name)), None)
    if entry is None:
        raise KeyError(f"no measures entry for {harness}/{name}")
    return entry


def query(conn, name):
    """Run SQL / "<name>.sql"; a table is column names plus row lists."""
    cursor = conn.execute((SQL / f"{name}.sql").read_text())
    columns = [column[0] for column in cursor.description]
    return {"columns": columns, "rows": [list(row) for row in cursor]}


def _measure_availability(declarations):
    return {(m["harness"], m["measure"]): m["available"] for m in measures(declarations)}


def apply_measures(name, table, *, declarations):
    """Null every cell whose measure the row's harness does not record."""
    nullable = NULLABLE.get(name)
    if not nullable or not table["rows"]:
        return table
    available = _measure_availability(declarations)
    harness = table["columns"].index("harness")
    for column, measure_name in nullable.items():
        position = table["columns"].index(column)
        for row in table["rows"]:
            key = (row[harness], measure_name)
            if key not in available:
                raise KeyError(f"no measures entry for {row[harness]}/{measure_name}")
            if not available[key]:
                row[position] = None
    return table


def facts(conn, name, *, declarations):
    return apply_measures(name, query(conn, name), declarations=declarations)


def failed_calls(conn, *, declarations):
    """Failed calls, for harnesses whose failures are recorded at all."""
    table = query(conn, "failed_calls")
    if not table["rows"]:
        return table
    available = _measure_availability(declarations)
    harness = table["columns"].index("harness")
    kept = []
    for row in table["rows"]:
        key = (row[harness], "failed_calls")
        if key not in available:
            raise KeyError(f"no measures entry for {row[harness]}/failed_calls")
        if available[key]:
            kept.append(row)
    table["rows"] = kept
    return table


def sessions(conn, env, *, declarations):
    """The session dimension. Waits become stalls, masked by quiet hours exactly as
    `report sessions_summary` does; each session lists the tasks whose windows name it."""
    table = query(conn, "sessions")
    quiet = quiet_hours.quiet_config(env)
    named = {}
    for key, task in conn.execute("SELECT DISTINCT session_key, task_id FROM task_windows"):
        named.setdefault(key, []).append(task)
    columns = table["columns"]
    waits, key = columns.index("waits"), columns.index("session")
    for row in table["rows"]:
        masked = [quiet_hours.awake(a / 1000, b / 1000, quiet) for a, b in json.loads(row[waits])]
        row[waits] = sum(wait > 600 for wait in masked)
        row.append(sorted(named.get(row[key], [])))
    columns[waits] = "stalls"
    columns.append("tasks")
    return apply_measures("sessions", table, declarations=declarations)


COVERAGE = ("sessions", "effort_known", "effort_unknown", "missing_files",
            "unowned_responses", "unowned_calls", "unowned_skill_calls")


def coverage(conn):
    """Coverage per harness × project (null project: unresolved)."""
    cells = {}
    for harness, project, metric, value in conn.execute((SQL / "coverage.sql").read_text()):
        cells.setdefault((harness, project), dict.fromkeys(COVERAGE, 0))[metric] = value
    ordered = sorted(cells.items(), key=lambda item: (item[0][0], item[0][1] or ""))
    return {"columns": ["harness", "project", *COVERAGE],
            "rows": [[harness, project, *(values[m] for m in COVERAGE)]
                     for (harness, project), values in ordered]}


def task_diagnostics(conn):
    table = query(conn, "diagnostics")
    tasks_column = table["columns"].index("tasks")
    for row in table["rows"]:
        row[tasks_column] = sorted(row[tasks_column].split(",")) if row[tasks_column] else []
    return table


def recurrences(conn):
    """Recurrences missed as of the build (`report recurrences`), not limited to the window,
    with the count of task records indexed before their evidence."""
    cursor = conn.execute("SELECT * FROM recurrences")
    return {"columns": [column[0] for column in cursor.description],
            "rows": [list(row) for row in cursor],
            "stale_records": apply.stale_records(conn, "recurrences")}


def revisits(conn):
    """Elapsed deferrals as of the build, with coverage of the indexed task records."""
    cursor = conn.execute("SELECT * FROM revisits")
    return {"columns": [column[0] for column in cursor.description],
            "rows": [list(row) for row in cursor],
            "stale_records": apply.stale_records(conn, "revisits")}


def doc_findings(conn):
    """Documentation-review findings open views.apply.DOC_FINDINGS_DAYS or more as of the build
    (`report doc_findings`), with that threshold and the count of task records indexed
    before their evidence."""
    cursor = conn.execute("SELECT * FROM doc_findings")
    return {"columns": [column[0] for column in cursor.description],
            "rows": [list(row) for row in cursor],
            "min_days": apply.DOC_FINDINGS_DAYS,
            "stale_records": apply.stale_records(conn, "doc_findings")}


def long_doing(conn):
    """Tasks long in doing, and tasks done on a branch while still open on main, as of the build
    (`report long_doing`), in the view's order. Its columns name their evidence class."""
    cursor = conn.execute("SELECT * FROM long_doing")
    return {"columns": [column[0] for column in cursor.description],
            "rows": [list(row) for row in cursor]}


def tasks(conn, tables):
    """Tasks active in the window: a lifecycle event or close, attributed turns, or a
    diagnostic naming them. `flags` lists the diagnostic kinds that name each task."""
    ids = {row[0] for row in conn.execute((SQL / "activity.sql").read_text())}
    usage = tables["task_usage"]
    task = usage["columns"].index("task")
    ids |= {row[task] for row in usage["rows"]}
    flags = {}
    diagnostics = tables["task_diagnostics"]
    kind, one, many = (diagnostics["columns"].index(c) for c in ("kind", "task", "tasks"))
    for row in diagnostics["rows"]:
        for task_id in ([row[one]] if row[one] else row[many]):
            ids.add(task_id)
            flags.setdefault(task_id, set()).add(row[kind])
    conn.execute("DROP TABLE IF EXISTS temp.dash_tasks")
    conn.execute("CREATE TEMP TABLE dash_tasks(task_id TEXT PRIMARY KEY)")
    conn.executemany("INSERT INTO dash_tasks VALUES (?)", [(task_id,) for task_id in sorted(ids)])
    table = query(conn, "tasks")
    key = table["columns"].index("task")
    for row in table["rows"]:
        row.append(sorted(flags.get(row[key], ())))
    table["columns"].append("flags")
    return table


def task_stages(conn, win, tables, cost):
    """The cost report's whole-task stage rows for tasks closed in the window, taken from the
    snapshot's single cost evaluation."""
    columns, all_rows = cost
    roots = closed_roots(conn, win["start_ms"])
    rows = [row for row in all_rows if row[columns.index("task_id")] in roots]
    columns = list(columns)
    task_columns = tables["tasks"]["columns"]
    closed_day = {row[task_columns.index("task")]: row[task_columns.index("closed_day")]
                  for row in tables["tasks"]["rows"]}
    task = columns.index("task_id")
    columns[task] = "task"
    return {"columns": [*columns, "closed_day"],
            "rows": [[*row, closed_day[row[task]]] for row in rows]}


OUTCOME_TABLES = ("outcomes", "outcomes_retained", "outcomes_cross", "outcomes_measures",
                  "outcomes_coverage", "outcomes_windows")
RETAINED = ("method", "factor", "value", "artifact", "total", "attributed", "several", "unknown",
            "mixed", "incomplete_unresolved", "incomplete_uncleared")
CROSS = ("factor", "value", "artifact", "total", *report.CROSS)


def _flat(mapping, prefix=""):
    """(dotted name, value) for every leaf of a nested dict."""
    for key, value in mapping.items():
        name = f"{prefix}{key}"
        if isinstance(value, dict):
            yield from _flat(value, name + ".")
        else:
            yield name, value


# The window each measure's units are selected by: review series by their first round
# (rounds), tasks with a complete follow-up by their first eligible close (tasks), and
# dispositions, known at close, by the same close whether or not the follow-up is over.
SCOPES = {"m1": "rounds", "m2": "rounds", "m3": "rounds", "m4": "tasks", "m5": "tasks", "m6": "tasks",
          "m7": "dispositions", "m1_revisions": "rounds", "m2_rank1": "rounds", "m4_defective": "tasks",
          "m6_reopened": "tasks", "cost_output_tokens": "tasks"}


def _headline(measures, limitations, unvalidated):
    """M1–M7 as (measure, name, value, scope, unvalidated) rows, the last naming the evidence
    a measure failed its validation on (None when it passed or was not validated). M1's revision list becomes its count and
    mean; under MIN_CELL accepted series the mean is left out, as a comparison cell's would be."""
    m1 = measures["m1"]
    accepted = len(m1["revisions"])
    rows = [["m1", "series", m1["series"]], ["m1", "censored", m1["censored"]], ["m1", "accepted", accepted],
            ["m1", "mean_revisions", round(sum(m1["revisions"]) / accepted, 3)
             if accepted >= report.MIN_CELL else None]]
    for name in ("m2", "m3", "m4", "m5", "m6", "m7"):
        rows += [[name, key, value]
                 for key, value in _flat({f"round{n}": v for n, v in measures[name].items()}
                                         if name == "m3" else measures[name])]
    rows += [[name, "limitation", text] for name, text in sorted(limitations.items())]
    return [[*row, SCOPES[row[0]], unvalidated.get(row[0])] for row in rows]


def task_window(win, now_ms, tz):
    """Task units get their own window: a task's reopens and
    follow-ups are counted over the 30 days after its first eligible close, so a dashboard
    window no longer than that would hold no task whose follow-up is complete. It starts the
    follow-up length before the dashboard window; M4–M6 count the tasks closed at least the
    follow-up length before the build, M7 every task closed since its start."""
    follow = dt.timedelta(milliseconds=derive.WINDOW_MS)
    first = dt.date.fromisoformat(win["first_day"]) - follow
    complete = dt.datetime.fromtimestamp(now_ms / 1000, tz) - follow
    since_ms = int(dt.datetime.combine(first, dt.time.min, tzinfo=tz).timestamp() * 1000)
    return {"since_ms": since_ms, "first_day": first.isoformat(), "complete_day": complete.date().isoformat(),
            "follow_days": follow.days}


def outcome_tables(conn, win, now_ms, tz, costs, declarations):
    """The outcomes section's tables over the window: one row per
    cell of each comparison between two or more values, with no mean where the comparison
    is suppressed; both attributions'
    retained/total rows and the cross-check beside them; M1–M7 and their coverage, each
    measure labelled with the window its units are selected by."""
    tasks_win = task_window(win, now_ms, tz)
    found = report.report(conn, since_ms=win["start_ms"], task_since_ms=tasks_win["since_ms"],
                                  now_ms=now_ms, costs=costs, declarations=declarations)
    if found["evidence"] != SECTIONS["outcomes"]["evidence"]["comparisons"]:
        raise ValueError(f"outcome report evidence is {found['evidence']!r}, the section says inferred")
    # A comparison with fewer than two values compares nothing: it stays in `obs outcomes
    # report` and is counted per factor here, so the omission shows.
    kept = [c for c in found["comparisons"] if len(c["cells"]) >= 2]
    omitted = collections.Counter(c["factor"] for c in found["comparisons"] if len(c["cells"]) < 2)
    cells = [[c["factor"], c["measure"], json.dumps(c["stratum"], sort_keys=True), cell["value"], cell["total"],
              cell["attributed"], cell["n"], None if c["suppressed"] else cell["mean"], c["suppressed"],
              c["suppressed_reason"], SCOPES[c["measure"]]]
             for c in kept for cell in c["cells"]]
    coverage = {**found["coverage"], "contradicted": {"rounds": len(found["contradicted"])}}
    if omitted:
        coverage["comparisons_under_two_values"] = dict(omitted)
    return {
        "outcomes": {"columns": ["factor", "measure", "stratum", "value", "total", "attributed", "n", "mean",
                                 "suppressed", "suppressed_reason", "scope"], "rows": cells},
        "outcomes_retained": {"columns": list(RETAINED),
                              "rows": [[row[c] for c in RETAINED] for row in found["retained"]]},
        "outcomes_cross": {"columns": list(CROSS),
                           "rows": [[row[c] for c in CROSS] for row in found["cross_check"]]},
        "outcomes_measures": {"columns": ["measure", "name", "value", "scope", "unvalidated"],
                              "rows": _headline(found["measures"], found["limitations"],
                                                found["unvalidated"]["measures"])},
        "outcomes_coverage": {"columns": ["part", "name", "value"],
                              "rows": [[part, *leaf] if isinstance(value, dict) else [part, "", value]
                                       for part, value in coverage.items()
                                       for leaf in (_flat(value) if isinstance(value, dict) else [None])]},
        "outcomes_windows": {"columns": ["scope", "measures", "first_day", "last_day", "label"], "rows": [
            ["rounds", "M1–M3", win["first_day"], win["today"],
             f"review series whose first round falls {win['first_day']} – {win['today']}"],
            ["tasks", "M4–M6", tasks_win["first_day"], tasks_win["complete_day"],
             f"tasks closed {tasks_win['first_day']} – {tasks_win['complete_day']}, "
             f"{tasks_win['follow_days']}-day follow-up complete"],
            ["dispositions", "M7", tasks_win["first_day"], win["today"],
             f"tasks closed {tasks_win['first_day']} – {win['today']}, dispositions at close"]]},
    }


HEALTH_DAYS = 62
HEALTH_TABLES = health_view.TABLES

USAGE_TREND_FIELDS = {"rows": "usage_trends", "composition": "usage_trend_composition",
                      "skills": "usage_trend_skills", "skill_summary": "usage_trend_skill_summary",
                      "versions": "usage_trend_versions",
                      "diagnostics": "usage_trend_diagnostics"}
USAGE_TREND_TABLES = tuple(USAGE_TREND_FIELDS.values())


def usage_trend_tables(conn, win, now_ms, tz, declarations, *, shared_owners=False):
    """Collect once, then normalize each supported static selection in Python."""
    facts = usage_trend.collect(conn, start_ms=win["start_ms"], now_ms=now_ms, declarations=declarations,
                                shared_owners=shared_owners)
    records = {name: [] for name in USAGE_TREND_TABLES}
    for days in sorted({min(n, win["days"]) for n in (1, 7, 30)}):
        start = calendar.window(now_ms, days, tz)["start_ms"]
        sessions = [s for s in facts["sessions"] if s["start_ms"] >= start]
        scopes = [("all", None)] + [("project", p) for p in sorted(
            {s["project"] for s in sessions if s["project"] is not None})]
        if any(s["project"] is None for s in sessions):
            scopes.append(("unknown", None))
        for scope, project in scopes:
            result = usage_trend.summarize(facts, start_ms=start, now_ms=now_ms, tz=tz,
                                          project=project, unresolved_project=scope == "unknown")
            selection = {"selection_days": days, "selection_scope": scope,
                         "selection_project": project}
            for field, name in USAGE_TREND_FIELDS.items():
                records[name].extend({**selection, **r, **({"selection_harness": None} if field == "composition" else {})}
                                     for r in result[field])
            # Context's calibration population changes under the harness filter, even
            # though usage normalization already has independent harness baselines.
            for harness in HARNESSES:
                filtered = usage_trend.summarize(facts, start_ms=start, now_ms=now_ms, tz=tz,
                    project=project, harness=harness, unresolved_project=scope == "unknown")
                records["usage_trend_composition"].extend(
                    {**selection, **r, "selection_harness": harness} for r in filtered["composition"])
    tables = {}
    for name, rows in records.items():
        columns = list(dict.fromkeys(k for r in rows for k in r))
        tables[name] = {"columns": columns, "rows": [[r.get(k) for k in columns] for r in rows]}
    return tables


SCHEMA = 2
EVIDENCE = {"observed", "claimed", "inferred", "per entry"}

# Page sections: the tables each reads and the evidence behind its figures.
SECTIONS = {
    "usage_trend": {"tables": USAGE_TREND_TABLES,
                    "evidence": {"usage": "observed", "adjustment": "inferred", "ratings": "claimed"}},
    "health": {"tables": HEALTH_TABLES,
               "evidence": {"sessions": "observed", "hooks": "observed", "changes": "observed"}},
    "attention": {"tables": ("attention", "recurrences", "revisits", "doc_findings", "long_doing"),
                  "evidence": {"live": "per entry", "drift": "inferred", "spikes": "inferred",
                               "recurrences": "claimed", "revisits": "per entry", "doc_findings": "claimed",
                               "long_doing": "per entry"}},
    "spend": {"tables": ("usage", "task_usage"),
              "evidence": {"tokens": "observed", "attributed_share": "inferred"}},
    "cost_per_task": {"tables": ("task_usage", "tasks", "task_stages", "task_diagnostics"),
                      "evidence": {"tokens": "observed", "attribution": "inferred", "stages": "claimed"}},
    "tool_failures": {"tables": ("tools", "failed_calls"), "waiting_on": (),
                      "evidence": {"errors": "observed", "labels": "inferred"}},
    "friction": {"tables": ("sessions",), "evidence": {"counts": "observed", "stalls": "inferred"}},
    "loops": {"pending": (), "evidence": {"episodes": "inferred"}},
    "tests": {"pending": (), "evidence": {"runs": "observed"}},
    "ci": {"pending": (), "evidence": {"runs": "observed"}},
    "sessions": {"tables": ("sessions", "usage", "tools", "failed_calls"),
                 "evidence": {"counts": "observed"}},
    "tasks": {"tables": ("tasks", "task_usage", "task_stages", "task_diagnostics"),
              "evidence": {"tokens": "observed", "attribution": "inferred", "stages": "claimed"}},
    "context": {"tables": ("sessions", "usage"),
                "evidence": {"turn_one_context": "observed", "cached_share": "observed"}},
    "skills": {"tables": ("skills",)},
    "coverage": {"tables": ("coverage",), "evidence": {"counts": "observed"}},
    "lore_context": {"tables": (), "evidence": {"bytes": "observed", "verdict": "inferred"}},
    "outcomes": {"tables": OUTCOME_TABLES,
                 "evidence": {"comparisons": "inferred", "authorship": "inferred", "rounds": "per entry"}},
}


def _read_json(path):
    try:
        return json.loads(path.read_bytes()), "ok"
    except FileNotFoundError:
        return None, "missing"
    except (OSError, ValueError, UnicodeDecodeError):
        return None, "unreadable"


def _project(task_id):
    return task_id.rsplit("-", 1)[0] if task_id else None


def _harness(session_key):
    return session_key.split(":", 1)[0] if session_key else None


def _kinds(diagnostics):
    counts = {}
    for item in diagnostics:
        counts[item["kind"]] = counts.get(item["kind"], 0) + 1
    return counts


def attention(state_dir):
    """Live findings and drift episodes as published, with the times the page needs to
    judge their freshness when it is viewed and each source's own completeness: an
    incomplete source with no entries is not a clean bill. Drift comes from drift.json."""
    live, status = _read_json(state_dir / "findings.json")
    block = {"live": {"status": status, "published_at_ms": None, "complete": None,
                      "diagnostics": {}, "stale_after_ms": reconcile.STALE_MS, "entries": []}}
    if live is not None:
        block["live"]["published_at_ms"] = live["generated_at"]
        block["live"]["complete"] = live["complete"]
        block["live"]["diagnostics"] = _kinds(live["diagnostics"])
        block["live"]["entries"] = [
            {"kind": f["kind"], "task": f.get("task_id"), "project": _project(f.get("task_id")),
             "session": f.get("session_key"), "harness": _harness(f.get("session_key")),
             "owner": f.get("owner"), "next_action": f.get("next_action"),
             "first_seen_ms": f.get("first_seen"), "last_seen_ms": f.get("last_seen"),
             "evidence": f.get("evidence_class")}
            for f in live["findings"] if f["kind"] != "drift"]
    drift_view, status = _read_json(state_dir / "drift.json")
    block["drift"] = {"status": status, "published_at_ms": None, "complete": None,
                      "diagnostics": {}, "stale_after_ms": reconcile.DRIFT_STALE_MS, "entries": []}
    if drift_view is not None:
        block["drift"]["published_at_ms"] = drift_view["evaluated_at"]
        block["drift"]["complete"] = drift_view["complete"]
        block["drift"]["diagnostics"] = _kinds(drift_view["diagnostics"])
        block["drift"]["entries"] = [
            {"kind": "drift", "series": e["series"]["name"], "category": e["series"].get("category"),
             "harness": e["series"].get("harness"), "model": e["series"].get("model"),
             "project": None, "detector": e.get("detector"), "direction": e.get("direction"),
             "cause": e.get("cause"), "first_day": e.get("first_day"),
             "detected_day": e.get("detected_day"), "first_seen_ms": e.get("first_seen"),
             "last_seen_ms": e.get("last_seen"), "evidence": e.get("evidence_class")}
            for e in drift_view["episodes"]]
    return block


def section_status(spec, failed):
    if "pending" in spec:
        return {"status": "pending", "waiting_on": list(spec["pending"]), "evidence": spec["evidence"]}
    status = {"status": "ok", "waiting_on": list(spec.get("waiting_on", ())), "evidence": spec["evidence"]}
    broken = {table: failed[table] for table in spec["tables"] if table in failed}
    if broken:
        status.update(status="error", error=broken)
    return status


def health_tables(conn, now_ms, tz, env, *, settled_only=False,
                  run=subprocess.run, run_names=subprocess.run, declarations, shared_owners=False):
    """The five health tables and per-table failures on a read-only index connection.

    Registers obs_day and replaces TEMP owner tables over 62 calendar days; it needs
    no cost/outcome preparation. The main index is unchanged. Failed tables are absent
    and named in the returned error mapping, exactly as in the full snapshot. With
    `shared_owners` the owner tables are read from the caller's resolution (`holders.prepare`).
    """
    tables, failed = {}, {}
    calendar.register_day(conn,tz)
    try:
        health_win = calendar.window(now_ms, HEALTH_DAYS, tz)
        holders.prepare(conn, health_win, shared=shared_owners)
        errors_recorded = frozenset(m["harness"] for m in measures(declarations)
                                    if m["measure"] == "tool_errors" and m["available"])
        daily_win = calendar.window(now_ms, 30, tz)
        first, last = (dt.date.fromisoformat(daily_win[k]) for k in ("first_day", "today"))
        health_steps = (
            ("health_sessions", lambda: _health.health_sessions(
                conn, health_win["start_ms"], now_ms, errors_recorded, settled_only=settled_only)),
            ("health_hooks", lambda: _health.health_hooks(conn, health_win["start_ms"], now_ms)),
            ("health_daily", lambda: _health.health_daily(
                conn, daily_win["first_day"], errors_recorded)),
            ("health_markers", lambda: _changes.health_markers(
                conn, env, tz, first, last, run, run_names)),
            ("health_commits", lambda: _changes.health_commits(
                env, tz, first, now_ms, run, run_names)),
        )
        for name, step in health_steps:
            try:
                tables[name] = step()
            except (sqlite3.Error, ValueError, KeyError, OSError) as error:
                failed[name] = type(error).__name__
    except (sqlite3.Error, ValueError, KeyError, OSError) as error:
        failed.update(dict.fromkeys(HEALTH_TABLES, type(error).__name__))
    return tables, failed


def _freeze_with_store(conn, state_dir, now_ms, declarations, store):
    """reuse.freeze with the store at `store`, its report returned. A file-system refusal of
    the store file at attach (its mode, a symlink, a second link) is a Defect too: the store
    cannot be read (spec §5.7). The state directory itself is checked by the build lock before
    this, so a directory that is not private fails the build instead."""
    try:
        return reuse.freeze(conn, state_dir, now_ms, declarations=declarations, store=store)
    except OSError as error:
        raise reuse.Defect(f"the reuse store cannot be opened: {error}") from error


def snapshot(conn, state_dir, now_ms, days, tz, env, host, *, settled_only=False,
             run=subprocess.run, run_names=subprocess.run, declarations, store=None, reuse_report=None):
    """Build the dashboard snapshot. A table whose query fails is left out and marks the
    sections that read it; everything else still builds.

    Without `store` the snapshot is stateless and from scratch, and nothing in the state dir is
    touched. With the reuse store's path, owners are frozen through reuse.freeze, whose report
    is copied into `reuse_report` (never into the snapshot); a reuse.Defect is raised for the
    caller's recovery (spec §5.7)."""
    win = calendar.window(now_ms, days, tz)
    calendar.register_day(conn, tz)
    # Owners are resolved once over the wider of this window and the health window; each stage
    # reads its own window from that. The trend's cohort resolves again only when one of its
    # sessions has an event before both.
    health_start = calendar.window(now_ms, HEALTH_DAYS, tz)["start_ms"]
    holders.resolve(conn, {"start_ms": min(win["start_ms"], health_start), "end_ms": win["end_ms"]})
    holders.prepare(conn, win, shared=True)
    apply.apply_views(conn, now_ms=now_ms, declarations=declarations)
    tables, failed = {}, {}
    try:
        try:
            if store is None:
                freeze_turn_owners(conn, declarations=declarations)
            else:
                report = _freeze_with_store(conn, state_dir, now_ms, declarations, store)
                if reuse_report is not None:
                    reuse_report.update(report)
            frozen = None
        except sqlite3.Error as error:
            frozen = type(error).__name__
        try:
            if frozen:
                raise sqlite3.Error(frozen)
            cost = cost_rows(conn, now_ms, declarations=declarations)
            cost_failed = None
        except (sqlite3.Error, ValueError, KeyError, OSError) as error:
            cost, cost_failed = None, frozen or type(error).__name__
        steps = (
            ("usage", lambda: facts(conn, "usage", declarations=declarations)),
            ("tools", lambda: facts(conn, "tools", declarations=declarations)),
            ("skills", lambda: facts(conn, "skills", declarations=declarations)),
            ("failed_calls", lambda: failed_calls(conn, declarations=declarations)),
            ("sessions", lambda: sessions(conn, env, declarations=declarations)),
            ("coverage", lambda: coverage(conn)),
            ("task_usage", lambda: facts(conn, "task_usage", declarations=declarations)),
            ("task_diagnostics", lambda: task_diagnostics(conn)),
            ("tasks", lambda: tasks(conn, tables)),
            ("task_stages", lambda: task_stages(conn, win, tables, cost)),
            ("recurrences", lambda: recurrences(conn)),
            ("revisits", lambda: revisits(conn)),
            ("doc_findings", lambda: doc_findings(conn)),
            ("long_doing", lambda: long_doing(conn)),
        )
        for name, step in steps:
            if frozen and name in NEEDS_TURN_OWNERS:
                failed[name] = frozen
                continue
            if cost_failed and name == "task_stages":
                failed[name] = cost_failed
                continue
            try:
                tables[name] = step()
            except (sqlite3.Error, ValueError, KeyError, OSError) as error:
                failed[name] = type(error).__name__
        # Last: the outcome report re-applies the report views with its own parameters. Its
        # stored JSON shapes can also fail as AttributeError or TypeError; the section says so.
        try:
            if cost_failed:
                raise sqlite3.Error(cost_failed)
            tables.update(outcome_tables(conn, win, now_ms, tz, own_costs_from(*cost), declarations))
        except (sqlite3.Error, ValueError, KeyError, OSError, AttributeError, TypeError) as error:
            failed.update(dict.fromkeys(OUTCOME_TABLES, cost_failed or type(error).__name__))
        health, health_failed = health_tables(conn,now_ms,tz,env,settled_only=settled_only,
                                                run=run,run_names=run_names, declarations=declarations,
                                                shared_owners=True)
        tables.update(health)
        failed.update(health_failed)
        try:
            attention_block = attention(state_dir)
        except (KeyError, TypeError, AttributeError) as error:
            failed["attention"] = type(error).__name__
            attention_block = None
        # Last table stage: trend collection replaces holder parameters and report views.
        try:
            tables.update(usage_trend_tables(conn, win, now_ms, tz, declarations, shared_owners=True))
        except (sqlite3.Error, ValueError, KeyError, OSError, TypeError) as error:
            failed.update(dict.fromkeys(USAGE_TREND_TABLES, type(error).__name__))
        last_run = conn.execute(
            "SELECT MAX(finished_ms) FROM index_runs WHERE complete = 1").fetchone()[0]
    except BaseException as error:
        try:
            thaw_turn_owners(conn, now_ms, declarations=declarations)
        except Exception as thaw_error:
            error.add_note(f"thaw_turn_owners also failed: {thaw_error!r}")
            for note in getattr(thaw_error, "__notes__", ()):
                error.add_note(note)
        raise
    thaw_turn_owners(conn, now_ms, declarations=declarations)
    return {"schema": SCHEMA, "host": host, "built_at_ms": now_ms, "tz": str(tz), "window": win,
            "index": {"last_complete_run_ms": last_run, "schema": db.CURRENT_SCHEMA},
            "measures": measures(declarations), "attention": attention_block, "tables": tables,
            "harness_colors": style.harness_rgbs(),
            "sections": {name: section_status({**spec, "evidence": {
                h: "observed" if declarations[h]["features"]["native_skill_events"] else "inferred"
                for h in HARNESSES}} if name == "skills" else spec, failed)
                         for name, spec in SECTIONS.items()}}


# The state dir's lock that admits one build at a time, held until the snapshot is published.
BUILD_LOCK = "dashboard-build.lock"
PREFIX = "window.OBS_SNAPSHOT = "
SUFFIX = ";\n"
MAX_BYTES = 16 * 1024 * 1024
STALE_MS = 3 * 3_600_000
PAGE = Path(__file__).parent / "page"
ASSETS = ("index.html", "aggregate.js", "app.js", "app.css", "aggregate.test.js", "test.html")


class TooLarge(ValueError):
    pass


def _column(cells):
    """One column for the file: its cells as they are, or its distinct cells (`values`) with
    one code per row (`codes`) or with run-length pairs of code and count (`runs`), whichever
    serializes shortest. Cells are told apart by their JSON text, so 0, 0.0 and false stay
    three values and an object keeps its own key order."""
    values, indexes, codes, runs = [], {}, [], []
    for cell in cells:
        key = json.dumps(cell, separators=(",", ":"))
        if key not in indexes:
            indexes[key] = len(values)
            values.append(cell)
        code = indexes[key]
        codes.append(code)
        if runs and runs[-2] == code:
            runs[-1] += 1
        else:
            runs += [code, 1]
    forms = (cells, {"values": values, "codes": codes}, {"values": values, "runs": runs})
    return min(forms, key=lambda form: len(json.dumps(form, separators=(",", ":"))))


def _packed(name, table):
    """The table for the file, lossless: `count` rows as one packed column per name in
    `columns`, beside its table-level fields."""
    width = len(table["columns"])
    for number, row in enumerate(table["rows"]):
        if len(row) != width:
            raise ValueError(f"{name} table: row {number} has {len(row)} cells for {width} columns")
    for field in ("count", "data"):
        if field in table:
            raise ValueError(f"{name} table: its field {field!r} is a name the packing writes")
    packed = {key: value for key, value in table.items() if key != "rows"}
    packed["count"] = len(table["rows"])
    packed["data"] = [_column([row[col] for row in table["rows"]]) for col in range(width)]
    return packed


def _whole(numbers, limit=None):
    """Whether `numbers` is a list of integers from 0, each below `limit` when one is given."""
    return isinstance(numbers, list) and all(type(number) is int for number in numbers) and (
        not numbers or (min(numbers) >= 0 and (limit is None or max(numbers) < limit)))


def _cells(column, count):
    """A packed column's cells, or None when it is not one of the three forms holding `count`
    cells. Runs are added up before any is expanded, so a wrong length costs nothing."""
    if isinstance(column, list):
        return column
    if not isinstance(column, dict) or not isinstance(column.get("values"), list):
        return None
    values = column["values"]
    if "codes" in column:
        codes = column["codes"]
        return [values[code] for code in codes] if _whole(codes, len(values)) else None
    runs = column.get("runs")
    if not isinstance(runs, list) or len(runs) % 2 or not _whole(runs[::2], len(values)) \
            or not _whole(runs[1::2]) or sum(runs[1::2]) != count:
        return None
    return [values[code] for code, length in zip(runs[::2], runs[1::2]) for _ in range(length)]


def _unpacked(name, table):
    """The table as the builder made it, from its packed columns."""
    count, data = table.get("count"), table.get("data")
    columns = [_cells(column, count) for column in data] \
        if type(count) is int and count >= 0 and isinstance(data, list) else None
    if columns is None or len(columns) != len(table["columns"]) \
            or any(cells is None or len(cells) != count for cells in columns):
        raise ValueError(f"{name} table: its packed columns do not hold {count} rows of "
                         f"{len(table['columns'])} columns")
    unpacked = {key: value for key, value in table.items() if key not in ("count", "data")}
    unpacked["rows"] = [list(row) for row in zip(*columns)] if columns else [[] for _ in range(count)]
    return unpacked


def encode(snap):
    wire = {**snap, "tables": {name: _packed(name, table) for name, table in snap["tables"].items()}}
    return PREFIX + json.dumps(wire, separators=(",", ":")) + SUFFIX


def _replace(path, data):
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_bytes(data)
    os.replace(temporary, path)


def lore_context_panel(receipt_path, seal_path=None):
    """The comparison panel's data: a replayed receipt's cells and verdicts, never its
    per-session rows, under its seal when one is given. Without a receipt the panel is
    unavailable; a supplied receipt or seal that fails validation fails the build."""
    if receipt_path is None:
        if seal_path is not None:
            raise ValueError("a lore-context seal needs its receipt")
        return {"status": "unavailable", "reason": "no_receipt"}
    receipt = lore_context.load(receipt_path)
    seal_value = None if seal_path is None else lore_context.load_seal(seal_path, receipt)
    return {"status": "ok", **lore_context.report(receipt, seal_value=seal_value)}


def _remove_store(state_dir):
    """Remove the reuse store and then its rollback journal from the state dir. unlink removes
    a symlink, never its target. Returns None, or the refusal as {type, message}; when the store
    stays, its journal is left with it."""
    try:
        directory = state_directory(Path(state_dir))
        try:
            for name in (reuse.STORE, f"{reuse.STORE}-journal"):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(name, dir_fd=directory)
        finally:
            os.close(directory)
    except OSError as error:
        return {"type": type(error).__name__, "message": str(error)}
    return None


def _snapshot_with_store(conn, state_dir, now_ms, *args, **kwargs):
    """The snapshot built with the reuse store, and the store's report; closes `conn`. On a
    reuse.Defect the one recovery of spec §5.7 runs: the connection is closed (which leaves the
    store as its last commit left it), the store and its journal are removed, and the snapshot
    is built from scratch on a fresh connection with the same clock reading. Its report is
    reuse.defect_report's, with `removal_error` saying whether the store could be removed."""
    report = {}
    try:
        try:
            snap = snapshot(conn, state_dir, now_ms, *args, store=Path(state_dir) / reuse.STORE,
                            reuse_report=report, **kwargs)
        finally:
            conn.close()
        return snap, report
    except reuse.Defect as error:
        report = {**reuse.defect_report(error), "removal_error": _remove_store(state_dir)}
        fresh = db.open_index_readonly(state_dir)
        try:
            return snapshot(fresh, state_dir, now_ms, *args, **kwargs), report
        except BaseException as rebuild:
            rebuild.add_note(f"after the reuse store failed: {report['error']['type']}: "
                             f"{report['error']['message']}")
            raise
        finally:
            fresh.close()


def build(state_dir, out_dir, now_ms, days, env, host, *, settled_only=False,
             run=subprocess.run, run_names=subprocess.run, declarations, lore_context_receipt=None,
             lore_context_seal=None):
    """Write snapshot.js and the page into out_dir, holding the state dir's build lock from
    before the reuse store is touched until the page is published; another build holding it
    raises lock.Busy and nothing is written. A failure before the write leaves the previous
    snapshot in place; a section error is written and returned. The result's `reuse` is the
    store's report (spec §5.8)."""
    panel = lore_context_panel(lore_context_receipt, lore_context_seal)
    tz = calendar.zone(env)
    # Opened first: a state dir without an index is refused before the lock creates anything in it
    conn = db.open_index_readonly(state_dir)
    try:
        with lock.hold(state_dir, name=BUILD_LOCK, what="a dashboard build"):
            snap, reuse_report = _snapshot_with_store(
                conn, state_dir, now_ms, days, tz, env, host, settled_only=settled_only, run=run,
                run_names=run_names, declarations=declarations)
            return _publish(snap, panel, out_dir, now_ms, days, reuse_report)
    finally:
        conn.close()


def _publish(snap, panel, out_dir, now_ms, days, reuse_report):
    """Write snapshot.js and the page; the build's result."""
    snap["lore_context"] = panel
    data = encode(snap).encode()
    if len(data) > MAX_BYTES:
        sizes = sorted(((len(json.dumps(_packed(name, table), separators=(",", ":"))), name)
                        for name, table in snap["tables"].items()), reverse=True)[:3]
        raise TooLarge(f"snapshot is {len(data)} bytes, over {MAX_BYTES}; largest tables as packed: "
                       + ", ".join(f"{name} {size}" for size, name in sizes) + "; build fewer --days")
    out_dir.mkdir(parents=True, exist_ok=True)
    _replace(out_dir / "snapshot.js", data)
    for name in ASSETS:
        _replace(out_dir / name, (PAGE / name).read_bytes())
    errors = {name: section["error"] for name, section in snap["sections"].items()
              if section["status"] == "error"}
    return {"built_at_ms": now_ms, "out": str(out_dir), "bytes": len(data), "days": days,
            "errors": errors, "reuse": reuse_report}


def read_snapshot(out_dir):
    text = (out_dir / "snapshot.js").read_text()
    if not (text.startswith(PREFIX) and text.endswith(SUFFIX)):
        raise ValueError(f"{out_dir / 'snapshot.js'} is not a dashboard snapshot")
    snap = json.loads(text[len(PREFIX):-len(SUFFIX)])
    if snap.get("schema") != SCHEMA:
        raise ValueError(f"{out_dir / 'snapshot.js'} has snapshot schema {snap.get('schema')}; this obs "
                         f"reads schema {SCHEMA}; run obs dashboard build")
    snap["tables"] = {name: _unpacked(name, table) for name, table in snap["tables"].items()}
    return snap


def _rows(table):
    return [dict(zip(table["columns"], row)) for row in table["rows"]]


def attention_view(state_dir, now_ms):
    live = attention(state_dir)
    for block in live.values():
        published = block["published_at_ms"]
        block["age_ms"] = None if published is None else now_ms-published
        block["stale"] = published is None or block["age_ms"] > block["stale_after_ms"]
    return live


def task_records(out_dir):
    try:
        snap = read_snapshot(out_dir)
    except FileNotFoundError:
        return dict.fromkeys(TASK_RECORD_FIELDS)
    return {name:_task_record_table(snap["tables"],name) for name in TASK_RECORD_FIELDS}


def summary(state_dir, out_dir, now_ms, window="24h"):
    live = attention_view(state_dir,now_ms)
    live_complete = live["live"]["status"]=="ok" and live["live"]["complete"] is not False
    drift_complete = live["drift"]["status"]=="ok" and live["drift"]["complete"] is not False
    live_status = "incomplete" if live["live"]["status"]=="ok" and not live_complete else live["live"]["status"]
    elsewhere = {**dict.fromkeys(TASK_RECORD_FIELDS), "doc_finding_count":None,
                 "drift_open":len(live["drift"]["entries"]) if drift_complete else None,
                 "live":{"status":live_status,"stale":live["live"]["stale"],
                         "open":len(live["live"]["entries"]) if live_complete else None}}
    try:
        snap = read_snapshot(out_dir)
    except FileNotFoundError:
        return {"snapshot":{"status":"missing"},"health":None,"elsewhere":elsewhere}
    age = now_ms-snap["built_at_ms"]
    indexed = snap["index"]["last_complete_run_ms"]
    for name in TASK_RECORD_FIELDS:
        table = _task_record_table(snap["tables"],name)
        if table is not None:
            elsewhere[name] = len(table["rows"])
            if name=="doc_findings":
                elsewhere["doc_finding_count"] = sum(row["findings"] for row in table["rows"])
    return {"snapshot":{"status":"ok","host":snap["host"],"built_at_ms":snap["built_at_ms"],
                         "age_ms":age,"stale":age>STALE_MS,"index_complete_ms":indexed,
                         "index_age_ms":None if indexed is None else snap["built_at_ms"]-indexed},
            "health":health_view.health(snap,window),"elsewhere":elsewhere}


TASK_RECORD_FIELDS = {"recurrences": ("stale_records",), "revisits": ("stale_records",),
                      "doc_findings": ("min_days", "stale_records"), "long_doing": ()}


def _task_record_table(tables, name):
    """A task-record table's rows and its table-level fields, or None when the build left it out.
    A snapshot built before those fields existed is refused, naming the rebuild."""
    if name not in tables:
        return None
    table = tables[name]
    missing = [field for field in TASK_RECORD_FIELDS[name] if field not in table]
    if missing:
        raise ValueError(f"the snapshot's {name} table has no {', '.join(missing)}: it predates this "
                         "obs; run obs dashboard build")
    return {**{key: value for key, value in table.items() if key not in ("columns", "rows")},
            "rows": _rows(table)}
