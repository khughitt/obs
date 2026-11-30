"""A populated outcomes index for the cohort report: two arms of
`skill:flow` in one stratum with complete 30-day windows, defective and clean, plus a
task started before the window and one with no known start. Used by the CLI test and,
in verification, as the report fed to tack's flow-outcome-verdict. Also the consumer's
recount, shared with the report tests."""
import json

from obs.index import db
from support.dashboard_fixtures import _insert, add_current_derivation

DAY = 86_400_000
SINCE, UNTIL = "2026-08-01", "2026-08-31"
D0 = 1_785_542_400_000   # 2026-08-01T00:00:00Z
UNKNOWN = {"state": "unknown", "values": []}


def authorship(flow):
    factors = {"harness": {"state": "attributed", "values": ["claude-code"]}, "model": UNKNOWN,
               "effort": UNKNOWN, "skill:flow": {"state": "attributed", "values": [flow]}}
    return json.dumps({
        "claims": {"factors": factors, "participants": [], "cross": dict.fromkeys(factors, "agree"),
                   "version": "claims-v4"},
        "writes": {"factors": factors, "authors": ["x"], "unresolved": 0, "uncleared": [], "reason": None,
                   "version": "authorship-v4"}})


# task, flow, first start (None: unknown), first close, defect link evidence (None: clean)
TASKS = [*((f"a-00010{i}", True, D0 + i * DAY, D0 + (i + 1) * DAY,
            "claimed" if i == 1 else "inferred" if i == 2 else None) for i in range(1, 7)),
         *((f"a-00020{i}", False, D0 + i * DAY, D0 + (i + 1) * DAY, "claimed" if i == 1 else None)
           for i in range(1, 7)),
         ("a-000301", True, D0 - DAY, D0 + 2 * DAY, "claimed"),    # started the day before --since
         ("a-000302", False, None, D0 + 3 * DAY, None)]            # no known start


def build(state_dir):
    conn = db.open_index(state_dir)
    try:
        for n, (task, flow, start, close, evidence) in enumerate(TASKS):
            _insert(conn, "task_records", project="a", task_id=task, status="done", title="t", size="m",
                    complexity="mid", process="planned", child_count=0, indexed_at_ms=0)
            _insert(conn, "outcome_tasks", task_id=task, first_start_ms=start, first_close_ms=close,
                    window_complete=1, reopens=0, reopens_excluded=0, dispositions=None,
                    authorship=authorship(flow), defects=int(evidence is not None), changes=0, extensions=0)
            if evidence is not None:
                followup = f"a-0009{n:02d}"
                _insert(conn, "task_records", project="a", task_id=followup, status="todo", title="fix",
                        created_ms=close + DAY, child_count=0, indexed_at_ms=0)
                _insert(conn, "outcome_links", followup=followup, concerned=task, kind="defect",
                        evidence=evidence, conflict=0)
        add_current_derivation(conn, at=1)
        conn.commit()
    finally:
        conn.close()


def recount(units, factor, measure):
    """The consumer's recount (tack flow-outcome-verdict): per stratum, unassigned states
    and empty values to `unassigned`, attributed units to `n` and `sum`."""
    found = {}
    for unit in units:
        key = json.dumps(unit["stratum"], sort_keys=True)
        entry = found.setdefault(key, {"units": 0, "unassigned": 0, "cells": {}})
        entry["units"] += 1
        credit = unit["factors"][factor]
        values = [value for value in credit["values"] if value is not None]
        if credit["state"] in ("unknown", "several") or not values:
            entry["unassigned"] += 1
            continue
        if credit["state"] != "attributed":
            continue
        cell = entry["cells"].setdefault(values[0], {"n": 0, "sum": 0})
        cell["n"] += 1
        cell["sum"] += measure(unit)
    return found


def shown(comparisons, factor, measure):
    """The comparison rows for `factor` x `measure`, keyed and shaped as `recount`."""
    return {json.dumps(row["stratum"], sort_keys=True):
            {"units": row["units"], "unassigned": row["unassigned"],
             "cells": {cell["value"]: {"n": cell["n"], "sum": cell["sum"]} for cell in row["cells"] if cell["n"]}}
            for row in comparisons if row["factor"] == factor and row["measure"] == measure}
