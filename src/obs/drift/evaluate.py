"""obs drift: evaluate metric drift over the whole observation window and publish
drift.json (docs/drift.md). Reads the index read-only; never
runs `index`; never runs from a harness hook."""

from collections import Counter
import fcntl
import os
from pathlib import Path
import subprocess

from obs.drift import _catalog as metric_catalog
from obs.drift import _causes
from obs.drift import context_events
from obs.drift import _detect
from obs.index import db
from obs.drift import _publish
from obs.state import state_directory, write_private
from obs.drift import _series

SCHEMA = 1
VIEW = "drift.json"
STALE_MS = 10_800_000  # three hours: an hourly timer, a 45-minute run limit and margin


class Busy(Exception):
    pass


def overlapping(findings, since):
    """Episodes whose span (open ones run to the present) meets [since, ...]."""
    if since is None:
        return list(findings)
    cutoff = since.isoformat()
    return [item for item in findings
            if item["resolved_day"] is None or item["resolved_day"] >= cutoff]


def evaluate(conn, loaded, roots, env, run=subprocess.run, context_diagnostics=(), *, declarations):
    first, last = loaded.evaluate_from, db.latest_eligible_day(conn)
    history = sum(db.coverage_history(conn, harness) for harness in declarations)
    if last is None or last < first:
        return {"complete": False, "window": {"from": first.isoformat(), "to": None},
                "findings": [], "diagnostics": [*context_diagnostics, {"kind": "no_eligible_day"}],
                "coverage": {"series": 0, "evaluable_cells": 0, "insufficient_cells": 0,
                             "history_without_coverage": history}}
    cells = _series.compute(conn, loaded, first, last)
    episodes = _detect.derive(cells, loaded, first, last)
    findings = _causes.annotate(episodes, cells, loaded, declarations=declarations)
    events, collected = context_events.collect(conn, roots, first, last, env, run=run)
    diagnostics = [*context_diagnostics, *collected]
    for finding in findings:
        context_events.attach(finding, events, diagnostics)
    total = sum(len(by_day) for by_day in cells.values())
    evaluable = sum(1 for by_day in cells.values() for cell in by_day.values() if cell.evaluable)
    return {"complete": True, "window": {"from": first.isoformat(), "to": last.isoformat()},
            "findings": findings, "diagnostics": diagnostics,
            "coverage": {"series": len(cells), "evaluable_cells": evaluable,
                         "insufficient_cells": total - evaluable,
                         "history_without_coverage": history}}


def _evaluate_index(state_dir, env, catalog_path, overrides, run_git, declarations):
    roots, root_diagnostics = context_events.instruction_roots(env)
    conn = db.open_index_readonly(Path(state_dir))
    try:
        with db.read_snapshot(conn):
            loaded = metric_catalog.load(conn, catalog_path, overrides, declarations=declarations)
            return loaded, evaluate(conn, loaded, roots, env, run=run_git,
                                    context_diagnostics=root_diagnostics, declarations=declarations)
    finally:
        conn.close()


def _lock(state_dir):
    directory = state_directory(Path(state_dir))
    try:
        lock = os.open("drift.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600,
                       dir_fd=directory)
    finally:
        os.close(directory)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as error:
        os.close(lock)
        raise Busy("drift is already running") from error
    return lock


def run(state_dir, env, now, catalog_path=metric_catalog.METRICS, overrides=None,
        run_git=subprocess.run, *, declarations):
    state_dir = Path(state_dir)
    lock = _lock(state_dir)
    try:
        loaded, result = _evaluate_index(state_dir, env, catalog_path, overrides, run_git, declarations)
        state, cold = _publish.load_state(state_dir)
        episodes, resolved = [], []
        if result["complete"]:
            episodes, resolved = _publish.publish(state, result["findings"], now, loaded.evaluate_from)
            write_private(state_dir, _publish.STATE, state)
        view = {"schema": SCHEMA, "evaluated_at": now, "complete": result["complete"],
                "window": result["window"], "episodes": episodes, "resolved": resolved,
                "diagnostics": result["diagnostics"],
                "coverage": {**result["coverage"], "cold_start": cold}}
        write_private(state_dir, VIEW, view)
        return view
    finally:
        os.close(lock)


def published_since(state_dir, since_ms):
    """Counts of the findings first published and of those resolved at or after `since_ms`,
    with the new ones still open, from the publication state; None when there is none yet.
    drift.json lists a resolution for 24 hours only. A finding resolved and then reopened in
    the window counts as new; its earlier resolution is not kept. `history_from_ms` is the
    earliest publication the state holds: the counts say nothing about time before it."""
    state, absent = _publish.load_state(state_dir)
    if absent:
        return None
    records = state["records"].values()
    new = [record for record in records if record["first_published_ms"] >= since_ms]
    return {"new": len(new),
            "history_from_ms": min((record["first_published_ms"] for record in records), default=None),
            "resolved": sum(record["resolved_at"] is not None and record["resolved_at"] >= since_ms
                            for record in records),
            "findings": [record["finding"] for record in new if record["status"] == "open"]}


def replay(state_dir, env, since, catalog_path=metric_catalog.METRICS, overrides=None,
           run_git=subprocess.run, *, declarations):
    """The same derivation as `run`, reading and writing no publication state."""
    _, result = _evaluate_index(state_dir, env, catalog_path, overrides, run_git, declarations)
    episodes = overlapping(result["findings"], since)
    counts = Counter((item["detector"], item["series"]["harness"], item["cause"],
                      item["resolution"] or "open") for item in episodes)
    families = Counter(item["series"]["name"] for item in episodes)
    return {"window": result["window"], "complete": result["complete"], "episodes": episodes,
            "counts": [{"detector": d, "harness": h, "cause": c, "resolution": r, "episodes": n}
                       for (d, h, c, r), n in sorted(counts.items())],
            "families": dict(sorted(families.items())),
            "diagnostics": result["diagnostics"], "coverage": result["coverage"]}


def catalog_rows(state_dir, catalog_path=metric_catalog.METRICS, *, declarations):
    conn = db.open_index_readonly(Path(state_dir))
    try:
        loaded = metric_catalog.load(conn, catalog_path, declarations=declarations)
    finally:
        conn.close()
    return [{"name": f.name, "table": f.table, "column": f.column, "rule": f.rule,
             "unit": f.unit, "categorical": f.categorical, "model_cell": f.model_cell,
             "inputs": {harness: list(names) for harness, names in f.inputs}}
            for f in loaded.families]


def render_replay(payload):
    lines = [f"window={payload['window']['from']}..{payload['window']['to']} "
             f"complete={payload['complete']} episodes={len(payload['episodes'])}"]
    for item in payload["episodes"]:
        series = item["series"]
        lines.append(f"{item['first_day']} {item['detector']:13} {item['cause']:18} "
                     f"{item['resolution'] or 'open':12} {series['harness']:11} "
                     f"{metric_catalog.series_id(series['name'], series['category'])}"
                     f"{'' if series['model'] is None else ' model=' + series['model']}")
    for row in payload["counts"]:
        lines.append(f"count {row['detector']} {row['harness']} {row['cause']} "
                     f"{row['resolution']} {row['episodes']}")
    return "\n".join(lines)


def render_catalog(rows):
    return "\n".join(f"{row['rule']:10} {row['unit']:18} {row['name']}" for row in rows)
