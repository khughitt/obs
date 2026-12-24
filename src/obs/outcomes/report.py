"""Measures M1–M7, per-factor comparisons and their coverage.
Reads the derived outcome tables; writes nothing. Comparisons use claim attribution, an
inferred proxy: a review round's, a series', or for task-level measures the task
authorship's; the retained/total tables of both attributions and the per-factor
cross-check are reported beside them. A comparison is suppressed when any compared value
keeps less than half of its units attributed for the factor, or when its measure failed
validation (UNVALIDATED); cells under 5 carry no
rate, while every cell carries the exact sum of its measured units. Whole-task output
tokens from the cost view sit beside the task-level quality."""

import collections
import json
import time

from obs.evidence import authorship
from obs.outcomes import derive
from obs.outcomes import _reopens
from obs.views import apply
from obs.evidence import review_text

STRATA = ("project", "size", "complexity", "process", "artifact")
LIMITATIONS = {"m4": "no exposure: how much the work was touched after close needs the task-to-commit "
                     "join; defects are counted per task without it; the precision and recall of recorded "
                     "concerns are unmeasured"}
DAY_MS = 86_400_000
FOLLOW_UP_DAYS = derive.WINDOW_MS // DAY_MS
FOLLOW_UP_RULE = (f"m4-m6 count a task only once {FOLLOW_UP_DAYS} days have passed since its first "
                  "eligible close")
METHODS = ("claims", "writes")
CROSS = ("agree", "write_unavailable", "contradicted", "claim_unavailable")
MIN_CELL = 5
MIN_RETAINED = 0.5
# Series below their validation target stay off; see docs/outcomes.md for current limits.
# Relayed review detection (E1) missed its precision and recall targets in the 2026-09-29
# validation, so M1–M3 and their comparisons are unvalidated. The map below names the failed
# evidence class for each measure.
# M4 rests on defect links (E2). The validation named below hand-checked followup-rubric-v4
# defect links: 23 of 25 predictions held (several reports of one fault of one task are one
# prediction), a Wilson 95% lower bound of 0.750 against the 0.7 target, so m4 and
# m4_defective show on an index whose links were derived under that rubric (`_held`). Any
# other label holds both back until its defect links are hand-checked to that target.
# Recorded `concerns:` notes were not part of the check: their precision and recall are
# unmeasured.
VALIDATION = "validation-2026-12-11"
UNVALIDATED = {"m1": "E1", "m2": "E1", "m3": "E1", "m1_revisions": "E1", "m2_rank1": "E1"}
# The rubric label whose defect links that validation hand-checked, and the measures it clears.
E2_RUBRIC = "followup-rubric-v4"
E2_MEASURES = ("m4", "m4_defective")


def m1(verdicts):
    revisions = 0
    for verdict in verdicts:
        if verdict == "accept":
            return revisions
        if verdict != "revise":
            return None
        revisions += 1
    return None


def _ranks(findings, rubric):
    counts = {"rank1": 0, "rank2": 0, "rank3": 0, "unknown": 0}
    for label, count in findings.items():
        rank = review_text.rank(label, rubric)
        counts[f"rank{rank}" if rank else "unknown"] += count
    return counts


def _units(conn, since_ms, until_ms, project):
    tasks = {row[0]: dict(zip(("project", "size", "complexity", "process"), row[1:]))
             for row in conn.execute("SELECT task_id, project, size, complexity, process FROM task_records")}
    # A series is selected by its first round's time. Findings and authorship are most of the
    # table's bytes, so they are read for the selected series only.
    first = {}
    for task, artifact, at in conn.execute(
            "SELECT task_id, artifact, at_ms FROM outcome_rounds ORDER BY task_id, artifact, seq"):
        first.setdefault((task, artifact), at)
    units = []
    for task, artifact, source, complete, reason in conn.execute(
            "SELECT task_id, artifact, source, complete, reason FROM outcome_series").fetchall():
        info = tasks.get(task) or {}
        at = first.get((task, artifact))
        if project is not None and info.get("project") != project:
            continue
        if since_ms is not None and (at is None or at < since_ms):
            continue
        if until_ms is not None and (at is None or at >= until_ms):
            continue
        items = [{"n": n, "at_ms": at_ms, "verdict": verdict, "rubric": rubric, "findings": json.loads(findings),
                  "evidence": evidence, "locator": locator, "credit": json.loads(credit)}
                 for n, at_ms, verdict, rubric, findings, evidence, locator, credit in conn.execute(
                     "SELECT n, at_ms, verdict, rubric, findings, evidence, locator, authorship "
                     "FROM outcome_rounds WHERE task_id = ? AND artifact = ? ORDER BY seq", (task, artifact))]
        units.append({"task": task, "artifact": artifact, "source": source, "complete": bool(complete),
                      "reason": reason, "rounds": items,
                      "stratum": {**{k: info.get(k) for k in STRATA[:-1]}, "artifact": artifact}})
    return units


def _task_units(conn, since_ms, until_ms, project, cohort, readable=True):
    """Tasks with an eligible close, anchored by their first one, in
    `[since_ms, until_ms)`: the report window selects them as it selects series by their
    first round. Under `cohort`, a task enters only when its first known start is in the
    window too; a task with no known start is left out and counted.
    A task unit carries its task authorship as its one attributed item, under the
    artifact kind `task`. Returns the units and the count left out for an unknown start;
    nothing when `readable` is False (`check_derivation`)."""
    out, unknown_start = [], 0
    if not readable:
        return out, unknown_start
    for task, start, close, complete, reopened, excluded, dispositions, credit, defects, changes, extensions, \
            proj, size, complexity, process in conn.execute(
                "SELECT o.task_id, o.first_start_ms, o.first_close_ms, o.window_complete, o.reopens, "
                "o.reopens_excluded, o.dispositions, o.authorship, o.defects, o.changes, o.extensions, "
                "t.project, t.size, t.complexity, t.process "
                "FROM outcome_tasks o JOIN task_records t ON t.task_id = o.task_id ORDER BY o.task_id"):
        if project is not None and proj != project:
            continue
        if not _within(close, since_ms, until_ms):
            continue
        if cohort and start is None:
            unknown_start += 1
            continue
        if cohort and not _within(start, since_ms, until_ms):
            continue
        item = {"n": None, "locator": task, "credit": json.loads(credit)}
        out.append({"task": task, "artifact": "task", "start_ms": start, "close_ms": close,
                    "complete": bool(complete), "reopens": reopened, "excluded": excluded, "defects": defects,
                    "changes": changes, "extensions": extensions,
                    "dispositions": json.loads(dispositions) if dispositions else None,
                    "credit": item["credit"], "rounds": [item],
                    "stratum": {"project": proj, "size": size, "complexity": complexity,
                                "process": process, "artifact": "task"}})
    return out, unknown_start


def _within(at_ms, since_ms, until_ms):
    return (since_ms is None or at_ms >= since_ms) and (until_ms is None or at_ms < until_ms)


def check_derivation(conn):
    """Refuse stale layouts or attribution until rederivation; return task-row readability.
    A never-derived, empty index can still lack `first_start_ms` when opened read-only
    before migration, so it returns False and no task unit is selected."""
    has_start = "first_start_ms" in {row[1] for row in conn.execute("PRAGMA table_info(outcome_tasks)")}
    row = conn.execute("SELECT versions FROM outcome_derivations "
                       "ORDER BY derived_at_ms DESC LIMIT 1").fetchone()
    versions = json.loads(row[0]) if row is not None else {}
    found = versions.get("tasks", 1) if row is not None else None
    stale = found is not None and found < derive.TASKS_VERSION
    if stale or (not has_start and conn.execute("SELECT 1 FROM outcome_tasks LIMIT 1").fetchone()):
        raise ValueError(f"outcome tables predate first_start_ms (tasks version {found or 1}); run obs index")
    if row is None:
        if any(conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() for table in derive.TABLES):
            raise ValueError("outcome rows have no derivation provenance; run obs index")
    else:
        for name, expected in (("authorship", authorship.VERSION), ("claims", authorship.CLAIMS_VERSION)):
            if versions.get(name) != expected:
                raise ValueError(f"outcome {name} version {versions.get(name)!r} does not match "
                                 f"{expected!r}; run obs index")
    return has_start


def _costs(conn, now_ms, declarations):
    """Whole-task output tokens from the cost view at `now_ms`: the cost beside each quality
    measure. Every task is selected, whatever its current status, so a task reopened after
    its eligible close and still in progress keeps its cost; the views are then reset to the
    defaults the cost report and the dashboard read."""
    apply.apply_views(conn, now_ms=now_ms, any_status=True, declarations=declarations)
    try:
        with apply.frozen_turn_owners(conn, declarations=declarations):
            return {task: output for task, output in conn.execute(
                "SELECT task_id, output_tokens FROM cost WHERE scope = 'own' AND stage = '*'")}
    finally:
        apply.apply_views(conn, now_ms=now_ms, declarations=declarations)


UNKNOWN = {"state": "unknown", "values": []}
UNASSIGNED = ("unknown", "several")   # several: more than one participant


def _series_factor(items, factor):
    """M1's owner: the series, from every round's claim attribution."""
    found = [item["credit"]["claims"]["factors"].get(factor, UNKNOWN) for item in items]
    values = sorted({value for entry in found for value in entry["values"]}, key=repr)
    if any(entry["state"] == "several" for entry in found):
        return {"state": "several", "values": values}
    if not found or any(entry["state"] == "unknown" for entry in found):
        return UNKNOWN
    if all(entry["state"] == "attributed" for entry in found) and len(values) == 1:
        return {"state": "attributed", "values": values}
    if len(values) > 1:
        return {"state": "mixed", "values": values}
    return {"state": "incomplete", "values": values}


def _strata(units):
    """The units grouped by stratum, in the order comparisons list them."""
    groups = collections.defaultdict(list)
    for unit in units:
        groups[tuple(sorted(unit["stratum"].items()))].append(unit)
    return sorted(groups.items(), key=lambda item: repr(item[0]))


def _held(conn):
    """The measures this index holds back, each with its failed evidence class: the standing
    map, and M4 unless the latest derivation made its links under the hand-checked rubric."""
    row = conn.execute("SELECT versions FROM outcome_derivations "
                       "ORDER BY derived_at_ms DESC LIMIT 1").fetchone()
    if row is not None and json.loads(row[0]).get("followup") == E2_RUBRIC:
        return UNVALIDATED
    return {**UNVALIDATED, **dict.fromkeys(E2_MEASURES, "E2")}


def _compare(strata, factor, name, value_of, credit_of, held):
    """One comparison per stratum of `strata` (`_strata`), which every factor and measure share;
    `held` names the measures validation holds back (`_held`)."""
    out = []
    for stratum, members in strata:
        cells = collections.defaultdict(lambda: {"total": 0, "attributed": 0, "values": []})
        unassigned = 0
        for unit in members:
            credit = credit_of(unit, factor)
            values = [value for value in credit["values"] if value is not None]
            if credit["state"] in UNASSIGNED or not values:
                unassigned += 1
                continue
            for value in values:
                cells[value]["total"] += 1
                if credit["state"] == "attributed":
                    cells[value]["attributed"] += 1
                    measured = value_of(unit)
                    if measured is not None:
                        cells[value]["values"].append(measured)
        unvalidated = held.get(name)
        rows = [{"value": value, "total": cell["total"], "attributed": cell["attributed"],
                 "n": len(cell["values"]), "sum": sum(cell["values"]),
                 "mean": round(sum(cell["values"]) / len(cell["values"]), 3)
                 if len(cell["values"]) >= MIN_CELL and unvalidated is None else None}
                for value, cell in sorted(cells.items(), key=lambda item: repr(item[0]))]
        reason = "unassigned" if unassigned > MIN_RETAINED * len(members) \
            else "low_retention" if any(row["attributed"] < MIN_RETAINED * row["total"] for row in rows) \
            else f"unvalidated:{unvalidated}" if unvalidated is not None else None
        out.append({"factor": factor, "measure": name, "stratum": dict(stratum),
                    "units": len(members), "unassigned": unassigned,
                    "suppressed": reason is not None, "suppressed_reason": reason, "cells": rows})
    return out


def _assigned(entry):
    """The values a round counts under: `unknown` can still carry a known value beside an
    unrecorded one, and `several` lists its participants' values; gate on the
    state first so either lands in the unassigned row."""
    if entry["state"] in UNASSIGNED:
        return [None]
    return [value for value in entry["values"] if value is not None] or [None]


def _retained(units, factor, method):
    table = collections.defaultdict(lambda: dict.fromkeys(
        ("total", "attributed", "incomplete_unresolved", "incomplete_uncleared", "mixed", "several", "unknown"), 0))
    for unit in units:
        for item in unit["rounds"]:
            credit = item["credit"][method]
            entry = credit["factors"].get(factor, UNKNOWN)
            state = entry["state"]
            for value in _assigned(entry):
                row = table[(value, unit["artifact"])]
                row["total"] += 1
                row_state = "incomplete_unresolved" if state == "incomplete" and credit["unresolved"] \
                    else "incomplete_uncleared" if state == "incomplete" else state
                row[row_state] += 1
    return [{"factor": factor, "method": method, "value": value, "artifact": artifact, **row}
            for (value, artifact), row in sorted(table.items(), key=lambda item: repr(item[0]))]


def _cross_check(units, factor):
    """How claim attribution relates to write attribution, per
    factor and artifact kind, each round counted once: under its claim value when claim
    attribution is `attributed`, else in the unassigned row."""
    table = collections.defaultdict(lambda: dict.fromkeys(("total", *CROSS), 0))
    for unit in units:
        for item in unit["rounds"]:
            claims = item["credit"]["claims"]
            entry = claims["factors"][factor]
            value = entry["values"][0] if entry["state"] == "attributed" else None
            row = table[(value, unit["artifact"])]
            row["total"] += 1
            row[claims["cross"][factor]] += 1
    return [{"factor": factor, "value": value, "artifact": artifact, **row}
            for (value, artifact), row in sorted(table.items(), key=lambda item: repr(item[0]))]


def _contradicted(units, factors):
    """Rounds where an observed writer that holds no claim contradicts claim attribution,
    listed for inspection."""
    out = []
    for unit in units:
        for item in unit["rounds"]:
            cross = item["credit"]["claims"]["cross"]
            found = [factor for factor in factors if cross.get(factor) == "contradicted"]
            if found:
                out.append({"task": unit["task"], "artifact": unit["artifact"], "n": item["n"],
                            "locator": item["locator"], "factors": found})
    return out


def _window_links(conn, windowed):
    """The links behind M4 and M5 on the windowed task units: each one's follow-up created
    within the window after its concerned task's first eligible close, as
    `(concerned, followup, kind, evidence, conflict)`, in follow-up order."""
    closes = {unit["task"]: unit["close_ms"] for unit in windowed}
    for concerned, followup, kind, found, conflict, created in conn.execute(
            "SELECT l.concerned, l.followup, l.kind, l.evidence, l.conflict, f.created_ms FROM outcome_links l "
            "LEFT JOIN task_records f ON f.task_id = l.followup ORDER BY l.followup, l.concerned"):
        close = closes.get(concerned)
        if close is not None and created is not None and 0 < created - close <= derive.WINDOW_MS:
            yield concerned, followup, kind, found, conflict


def _link_coverage(links):
    """The links behind M4 and M5 by kind, each kind's evidence class mix and its
    conflicts."""
    evidence, conflicts = collections.defaultdict(collections.Counter), collections.Counter()
    for _, _, kind, found, conflict in links:
        evidence[kind][found] += 1
        if conflict:
            conflicts[kind] += 1
    return {kind: dict(mix) for kind, mix in evidence.items()}, dict(conflicts)


# A link's evidence as task rows name it: a `concerns:` note is stored as `claimed`.
LINK_EVIDENCE = {"claimed": "recorded", "inferred": "inferred"}


def _unit_rows(windowed, factors, links, costs):
    """`--units`: one row per windowed task unit, in task order, with the
    claim attribution the comparisons use for every compared factor."""
    by_task = collections.defaultdict(list)
    for concerned, followup, kind, found, _ in links:
        by_task[concerned].append({"followup": followup, "kind": kind, "evidence": LINK_EVIDENCE[found]})
    return [{"task": unit["task"], "first_start_ms": unit["start_ms"], "first_close_ms": unit["close_ms"],
             "stratum": unit["stratum"], "factors": {factor: _claims_of(unit, factor) for factor in factors},
             "defects": unit["defects"], "changes": unit["changes"], "extensions": unit["extensions"],
             "reopens": unit["reopens"], "links": by_task[unit["task"]], "output_tokens": costs.get(unit["task"])}
            for unit in sorted(windowed, key=lambda unit: unit["task"])]


def _follow_up(task_units, now_ms):
    """Who M4-M6 can count: the rule, how many selected task units it admits, and each one
    still pending with when its follow-up ends, the first to mature first. The derivation
    decides eligibility, so a task that matured after it stays pending until the next
    `obs index`; `awaiting_index` counts those at `now_ms`."""
    pending = sorted(({"task": unit["task"], "first_close_ms": unit["close_ms"],
                       "matures_ms": unit["close_ms"] + derive.WINDOW_MS}
                      for unit in task_units if not unit["complete"]),
                     key=lambda row: (row["matures_ms"], row["task"]))
    return {"rule": FOLLOW_UP_RULE, "days": FOLLOW_UP_DAYS, "eligible": len(task_units) - len(pending),
            "awaiting_index": sum(row["matures_ms"] <= now_ms for row in pending), "pending": pending}


DONE_WITHOUT_CLOSE = ("no_done_marker", "stale_record", "recurring", "not_derived")


def _done_without_close(conn, project):
    """Task records with status `done` and no eligible close (no `outcome_tasks` row), by
    cause: a record the tasks CLI no longer lists (`stale_record`, the
    index's missing marker), a recurring completion (`recurring`), a done close the last
    derivation has not seen (`not_derived`: run `obs index`), else notes without a `done`
    lifecycle marker, from before markers (`no_done_marker`). Not windowed: the eligible
    close is the anchor these tasks lack, and the record's completed field never stands in."""
    closes = collections.defaultdict(set)
    for task, state in conn.execute("SELECT task_id, state FROM task_events WHERE kind = 'close'"):
        closes[task].add(state)
    counts = dict.fromkeys(DONE_WITHOUT_CLOSE, 0)
    for task, proj, missing in conn.execute(
            "SELECT r.task_id, r.project, r.missing_since_ms FROM task_records r "
            "LEFT JOIN outcome_tasks o ON o.task_id = r.task_id WHERE r.status = 'done' AND o.task_id IS NULL"):
        if project is not None and proj != project:
            continue
        counts["stale_record" if missing is not None else "not_derived" if "done" in closes[task]
               else "recurring" if "recurring" in closes[task] else "no_done_marker"] += 1
    return counts


def _claims_of(unit, factor):
    return unit["credit"]["claims"]["factors"].get(factor, UNKNOWN)


def report(conn, since_ms=None, project=None, factors=None, *, task_since_ms=None, until_ms=None,
           cohort=False, unit_rows=False, now_ms=None, costs=None, declarations):
    """`since_ms` selects review series by their first round; `task_since_ms` selects task
    units by their first eligible close and defaults to `since_ms`. A caller whose window is
    no longer than the follow-up passes an earlier `task_since_ms`, or no task's follow-up
    is complete inside it. `until_ms`, exclusive, bounds both. `cohort` keeps only task
    units whose first known start is in the window too (the start bound is `task_since_ms`,
    which defaults to `since_ms`), and needs both bounds.
    `unit_rows` adds the windowed task units' rows as `units`. `now_ms` (default: the wall
    clock) is when the cost view is read. `costs`: a precomputed task-to-output-tokens map used
    as given, even when empty; None reads the cost view."""
    if task_since_ms is None:
        task_since_ms = since_ms
    if cohort and (task_since_ms is None or until_ms is None):
        raise ValueError("a cohort needs both window bounds")
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    readable = check_derivation(conn)
    held = _held(conn)
    units = _units(conn, since_ms, until_ms, project)
    task_units, unknown_start = _task_units(conn, task_since_ms, until_ms, project, cohort, readable)
    if factors is None:
        factors = (*authorship.FACTORS, *sorted({name for unit in (*units, *task_units) for item in unit["rounds"]
                                                 for method in METHODS
                                                 for name in item["credit"][method]["factors"]
                                                 if name.startswith("skill:")}))
    complete = [unit for unit in units if unit["complete"]]
    task_ids = {unit["task"] for unit in units}
    # outcome_unplaced rows carry no task_id, so a project filter cannot reach them;
    # only the window narrows them, by their own at_ms.
    unplaced = collections.Counter(
        reason for at_ms, reason in conn.execute("SELECT at_ms, reason FROM outcome_unplaced")
        if _within(at_ms, since_ms, until_ms))
    # A disagreement carries only a task_id, so it is windowed and project-filtered through
    # the same task set `_units` already anchored on each series' first round.
    disagreements = collections.Counter(
        field for task, field in conn.execute("SELECT task_id, field FROM outcome_disagreements")
        if task in task_ids)
    coverage = {"series": {}, "unplaced": dict(unplaced),
                "rounds": collections.Counter(item["evidence"] for unit in units for item in unit["rounds"]),
                "verdict_unknown": sum(item["verdict"] == "unknown" for unit in units for item in unit["rounds"]),
                "disagreements": dict(disagreements)}
    for unit in units:
        entry = coverage["series"].setdefault(unit["source"], {"complete": 0, "truncated": {}})
        if unit["complete"]:
            entry["complete"] += 1
        else:
            entry["truncated"][unit["reason"]] = entry["truncated"].get(unit["reason"], 0) + 1
    coverage["rounds"] = dict(coverage["rounds"])
    if cohort:
        coverage["cohort_unknown_start"] = unknown_start
    for unit in complete:
        unit["m1"] = m1([item["verdict"] for item in unit["rounds"]])
    revisions = [unit["m1"] for unit in complete]
    m2, m3 = collections.Counter(), collections.defaultdict(collections.Counter)
    for unit in complete:
        for item in unit["rounds"]:
            ranks = _ranks(item["findings"], item["rubric"])
            m3[item["n"]].update(ranks)
            if item["n"] == 1:
                m2.update(ranks)
    measures = {"m1": {"series": len(complete), "censored": revisions.count(None),
                       "revisions": [r for r in revisions if r is not None]},
                "m2": {key: m2.get(key, 0) for key in ("rank1", "rank2", "rank3", "unknown")},
                "m3": {n: dict(counter) for n, counter in sorted(m3.items())}}
    comparisons, retained, cross_check = [], [], []
    strata = _strata(complete)
    rank1 = {}

    def first_rank1(unit):
        if id(unit) not in rank1:
            rank1[id(unit)] = _ranks(unit["rounds"][0]["findings"], unit["rounds"][0]["rubric"])["rank1"]
        return rank1[id(unit)]

    for factor in factors:
        comparisons += _compare(strata, factor, "m1_revisions",
                                lambda unit: unit["m1"],
                                lambda unit, f: _series_factor(unit["rounds"], f), held)
        comparisons += _compare(strata, factor, "m2_rank1",
                                first_rank1,
                                lambda unit, f: unit["rounds"][0]["credit"]["claims"]["factors"].get(f, UNKNOWN),
                                held)
        for method in METHODS:
            retained += _retained(units, factor, method)
        cross_check += _cross_check(units, factor)
    # Task-level measures: owned by the task authorship. Reopens
    # count only over a complete 30-day window, and the comparisons and the task tables
    # beside them describe those units; dispositions are known at close, so M7 has every
    # task closed since `task_since_ms`, complete or not, as its own denominator (`tasks`).
    windowed = [unit for unit in task_units if unit["complete"]]
    measures["m6"] = {"tasks": len(windowed), "reopened": sum(unit["reopens"] > 0 for unit in windowed),
                      "excluded": sum(unit["excluded"] for unit in windowed)}
    m7 = collections.Counter()
    unmeasured = dict.fromkeys((_reopens.NO_VERDICT, _reopens.UNPARSED, _reopens.REVIEW_DEFERRED,
                                _reopens.REVIEW_COVERED), 0)
    for unit in task_units:
        if isinstance(unit["dispositions"], str):   # one of `unmeasured`; another string is a KeyError
            unmeasured[unit["dispositions"]] += 1
        else:
            m7.update(unit["dispositions"] or {})
    flow = sum(unit["dispositions"] is not None for unit in task_units)
    measures["m7"] = {"tasks": len(task_units), "flow_tasks": flow,
                      "with_dispositions": flow - sum(unmeasured.values()), **unmeasured, **dict(m7)}
    # M4 and M5 count over the same windowed units as M6, beside it and never
    # summed with it; M5 is shown, not compared.
    measures["m4"] = {"tasks": len(windowed), "with_defects": sum(unit["defects"] > 0 for unit in windowed),
                      "defects": sum(unit["defects"] for unit in windowed)}
    measures["m5"] = {"changes": sum(unit["changes"] for unit in windowed),
                      "extensions": sum(unit["extensions"] for unit in windowed)}
    links = list(_window_links(conn, windowed))
    coverage["links"], coverage["link_conflicts"] = _link_coverage(links)
    coverage["done_without_close"] = _done_without_close(conn, project)
    if costs is None:
        costs = _costs(conn, now_ms, declarations)
    strata = _strata(windowed)
    for factor in factors:
        comparisons += _compare(strata, factor, "m4_defective", lambda unit: int(unit["defects"] > 0),
                                _claims_of, held)
        comparisons += _compare(strata, factor, "m6_reopened", lambda unit: int(unit["reopens"] > 0),
                                _claims_of, held)
        comparisons += _compare(strata, factor, "cost_output_tokens", lambda unit: costs.get(unit["task"]),
                                _claims_of, held)
        for method in METHODS:
            retained += _retained(windowed, factor, method)
        cross_check += _cross_check(windowed, factor)
    found = {"evidence": "inferred", "coverage": coverage, "measures": measures,
            "follow_up": _follow_up(task_units, now_ms), "limitations": LIMITATIONS,
            "unvalidated": {"version": VALIDATION,
                            "measures": {k: v for k, v in held.items() if k in measures}},
            "comparisons": comparisons,
            "retained": retained, "cross_check": cross_check,
            "contradicted": _contradicted([*units, *windowed], factors)}
    if unit_rows:
        found["units"] = _unit_rows(windowed, factors, links, costs)
    return found


TOP_SKILLS = 5


def _kv(mapping):
    return " ".join(f"{key}={value}" for key, value in mapping.items()) or "-"


def _pending_line(follow_up):
    """The closures M4-M6 leave out, counted by the UTC day they mature."""
    pending = follow_up["pending"]
    line = f"pending follow-up: tasks={len(pending)}"
    if not pending:
        return line
    days = collections.Counter(time.strftime("%Y-%m-%d", time.gmtime(row["matures_ms"] // 1000)) for row in pending)
    line += f" (left out of m4-m6; listed in JSON) maturing (UTC) {_kv(dict(sorted(days.items())))}"
    if follow_up["awaiting_index"]:
        line += f"; already matured={follow_up['awaiting_index']}, run obs index"
    return line


def render(found):
    """A person's summary of `report`: the headline of each measure, coverage, how many
    comparisons each factor shows or suppresses, and the limitations. JSON has the rest."""
    measures, coverage = found["measures"], found["coverage"]
    m1, m7 = measures["m1"], measures["m7"]
    mean = f"{sum(m1['revisions']) / len(m1['revisions']):.2f}" if m1["revisions"] else "-"
    shown = collections.defaultdict(lambda: [0, 0])
    reasons = collections.Counter()
    for row in found["comparisons"]:
        shown[row["factor"]][row["suppressed"]] += 1
        if row["suppressed"]:
            reasons[row["suppressed_reason"]] += 1
    core = sorted(((factor, counts) for factor, counts in shown.items() if not factor.startswith("skill:")),
                  key=lambda item: (authorship.FACTORS.index(item[0])
                                    if item[0] in authorship.FACTORS else len(authorship.FACTORS), item[0]))
    skills = {factor: counts for factor, counts in shown.items() if factor.startswith("skill:")}
    top_skills = sorted(((factor, counts) for factor, counts in skills.items() if counts[0] > 0),
                        key=lambda item: (-item[1][0], item[0]))[:TOP_SKILLS]
    skill_summary = f"factors={len(skills)} with_shown={sum(c[0] > 0 for c in skills.values())}"
    if top_skills:
        skill_summary += "; " + "; ".join(f"{factor} shown={counts[0]} suppressed={counts[1]}"
                                          for factor, counts in top_skills)
    unvalidated = found["unvalidated"]["measures"]

    def mark(name):
        return f" [unvalidated: {unvalidated[name]}]" if name in unvalidated else ""

    series = "; ".join(f"{source} complete={entry['complete']} truncated={sum(entry['truncated'].values())}"
                       for source, entry in sorted(coverage["series"].items()))
    lines = [f"outcomes evidence={found['evidence']}",
             f"m1 rounds to acceptance: series={m1['series']} censored={m1['censored']} "
             f"accepted={len(m1['revisions'])} mean_revisions={mean}{mark('m1')}",
             f"m2 first-round findings: {_kv(measures['m2'])}{mark('m2')}",
             "m3 findings per round: " + ("; ".join(f"round{n} {_kv(ranks)}" for n, ranks in measures["m3"].items())
                                         or "-") + mark("m3"),
             f"follow-up rule: {found['follow_up']['rule']}; eligible={found['follow_up']['eligible']}",
             _pending_line(found["follow_up"]),
             f"m4 defects after close: {_kv(measures['m4'])}{mark('m4')}",
             f"m5 changes after close: {_kv(measures['m5'])}",
             f"m6 reopens: {_kv(measures['m6'])}",
             f"m7 dispositions at close: dispositions for {m7['with_dispositions']} of {m7['flow_tasks']} "
             f"flow tasks (no_verdict={m7['no_verdict']} unparsed={m7['unparsed']} "
             f"review_deferred={m7['review_deferred']} review_covered={m7['review_covered']}) "
             + _kv({k: v for k, v in m7.items()
                    if k not in ("with_dispositions", "flow_tasks", "no_verdict", "unparsed", "review_deferred",
                                 "review_covered")}),
             f"coverage series: {series or '-'}",
             f"coverage rounds: {_kv(coverage['rounds'])} verdict_unknown={coverage['verdict_unknown']}",
             "coverage links: " + _kv({kind: sum(mix.values()) for kind, mix in sorted(coverage["links"].items())}),
             f"coverage done without an eligible close: {_kv(coverage['done_without_close'])}",
             "comparisons: " + ("; ".join(f"{factor} shown={counts[0]} suppressed={counts[1]}"
                                          for factor, counts in core) or "-"),
             f"skill comparisons: {skill_summary}",
             f"suppressed by reason: {_kv(dict(sorted(reasons.items())))}"]
    lines += [f"limitation {name}: {text}" for name, text in sorted(found["limitations"].items())]
    return "\n".join(lines)


def _readings(conn, task_id):
    """One reading per claimed round address. Inferred arrivals cannot supply a revision."""
    rows = conn.execute("""
        SELECT r.artifact, r.n, e.detail, t.missing_since_ms
        FROM outcome_rounds r
        JOIN task_records t ON t.task_id = r.task_id
        LEFT JOIN task_events e ON e.task_id = r.task_id AND e.kind = 'review'
            AND r.locator = 'tasks:note' || e.note_index
        WHERE r.task_id = ? AND r.evidence = 'claimed'
        ORDER BY e.note_index
    """, (task_id,))
    readings = {}
    for artifact, n, raw, missing in rows:
        detail = json.loads(raw) if raw else {}
        key = artifact, n
        if missing is not None:
            readings[key] = {}
        elif key in readings:
            readings[key] = {k: {"status": "conflict"} for k in ("revision", "review_evidence")}
        elif (detail.get("artifact"), detail.get("round")) == key:
            readings[key] = detail
        else:
            readings[key] = {}
    return readings


def review_evidence(conn, task_id):
    """Read the two independent measures and dispositions for each claimed address."""
    rows = [{"artifact": artifact, "round": n, "revision": detail.get("revision", {"status": "unknown"}),
             "review_evidence": _current_evidence(detail)}
            for (artifact, n), detail in _readings(conn, task_id).items()]
    return {"task": task_id, "rounds": rows}


def review_revisions(conn, task_id):
    """The original revision-only projection."""
    counts = {"bound": 0, "unknown": 0, "conflict": 0}
    rounds = []
    for (artifact, n), detail in _readings(conn, task_id).items():
        revision = detail.get("revision", {"status": "unknown"})
        counts[revision["status"]] += 1
        rounds.append({"artifact": artifact, "round": n, "revision": revision})
    return {"task": task_id, "counts": counts, "rounds": rounds}


def _current_evidence(detail):
    result = detail.get("review_evidence", {"status": "unknown"})
    if result["status"] == "bound" and detail.get("attribution_version") != authorship.REVIEW_VERSION:
        pending = {"status": "unknown", "reason": "incomplete"}
        return dict(result, author=pending, model_estimate=pending)
    return result


def review_coverage(rounds):
    """Count each address once in each independent measure, with their intersection."""
    total = observed = inferred = overlap = unlinked = 0
    for row in rounds:
        total += 1
        evidence = row["review_evidence"]
        author = evidence.get("author", {})
        estimate = evidence.get("model_estimate", {})
        exact = author.get("status") == "observed"
        known = estimate.get("status") == "inferred"
        observed += exact
        inferred += known
        overlap += exact and known
        unlinked += known and estimate["includes_unlinked_changes"]
    return {"addresses": total, "overlap": overlap,
            "Exact author": {"known": observed, "unknown": total-observed},
            "Model estimate": {"known": inferred, "unknown": total-inferred, "includes_unlinked_changes": unlinked}}
