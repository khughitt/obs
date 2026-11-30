"""The pre-flow status-question proxy over prepared episodes.

An episode is one task start inside one turn, prepared by ai's `session-episodes`
tool with its join, window and label already decided; this module only counts. The
proxy: the turn ended, nothing parked or closed the task within N minutes of that
end, and the next human turn asked about status. The denominator is every episode
with a known session join, a complete N-minute observation window and an observed
next human turn; the label and the park/close evidence decide incident or not
inside that denominator, so a handled episode is a counted non-incident.
"""

import collections
import hashlib
import json
from pathlib import Path
import sqlite3

from obs.harness.stores import HARNESSES
from obs.state import write_private

SCHEMA = 1
EXCLUSIONS = ("join_unknown", "window_incomplete", "no_next_human_turn", "label_missing")
_REQUIRED = {"task_id": str, "started_at": int, "ended_at": int, "window_complete": bool,
             "join_class": str, "source_refs": list}
_OPTIONAL_TIMES = ("parked_at", "closed_at", "next_human_at")
_OPTIONAL_STRINGS = ("session_key", "anchor_source", "label_source", "closure_source")


def _check(row: dict) -> None:
    """Reject a shape session-episodes would never write; a bad line is a bad file."""
    if not isinstance(row, dict):
        raise ValueError("an episode must be a JSON object")
    ident = row.get("id")
    if ident is not None and not isinstance(ident, str):
        raise ValueError("an episode id must be a string")
    for key, kind in _REQUIRED.items():
        value = row.get(key)
        if not isinstance(value, kind) or (isinstance(value, bool) and kind is int):
            raise ValueError(f"episode {ident!r}: {key} must be {kind.__name__}")
    for key in _OPTIONAL_TIMES:
        value = row.get(key)
        if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 0):
            raise ValueError(f"episode {ident!r}: {key} must be a non-negative integer or null")
    for key in _OPTIONAL_STRINGS:
        value = row.get(key)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"episode {ident!r}: {key} must be a string or null")
    if row["started_at"] < 0 or row["ended_at"] < row["started_at"]:
        raise ValueError(f"episode {ident!r}: ended_at precedes started_at")
    if row.get("next_human_at") is not None and row["next_human_at"] < row["ended_at"]:
        raise ValueError(f"episode {ident!r}: next_human_at precedes ended_at")
    if type(row.get("status_question")) not in (bool, type(None)):
        raise ValueError(f"episode {ident!r}: status_question must be true, false or null")
    if row.get("session_key") is None and row["join_class"] != "unknown":
        raise ValueError(f"episode {ident!r}: a null session_key is join_class unknown")
    if not row["source_refs"] or not all(isinstance(ref, str) for ref in row["source_refs"]):
        raise ValueError(f"episode {ident!r}: source_refs must name at least one reference")


def _harness(row: dict) -> str:
    key = row.get("session_key")
    return key.split(":", 1)[0] if key else "unknown"


def _exclusion(row: dict) -> str | None:
    """The first reason an episode leaves the denominator, in the order the report lists them."""
    if row.get("session_key") is None or row["join_class"] == "unknown":
        return "join_unknown"
    if not row["window_complete"]:
        return "window_incomplete"
    if row.get("next_human_at") is None:
        return "no_next_human_turn"
    if row.get("status_question") is None:
        return "label_missing"
    return None


def _handled(row: dict, window_ms: int) -> bool:
    cutoff = row["ended_at"] + window_ms
    return any(row.get(key) is not None and row[key] <= cutoff for key in ("parked_at", "closed_at"))


def _ref(row: dict) -> dict:
    return {"id": row.get("id"), "task_id": row["task_id"], "session_key": row["session_key"],
            "ended_at": row["ended_at"], "next_human_at": row["next_human_at"],
            "label_source": row.get("label_source"), "source_refs": list(row["source_refs"])}


def _rate(incidents: int, eligible: int) -> float | None:
    return incidents / eligible if eligible else None


def proxy_report(episodes, window_ms: int) -> dict:
    """Proxy counts, denominator and exclusions over prepared episodes; no source is opened."""
    if not isinstance(window_ms, int) or isinstance(window_ms, bool) or window_ms <= 0:
        raise ValueError("the window must be a positive number of milliseconds")
    rows = list(episodes)
    seen = set()
    for row in rows:
        _check(row)
        if row.get("id") is not None:
            if row["id"] in seen:
                raise ValueError(f"episode {row['id']!r} appears twice")
            seen.add(row["id"])

    exclusions = collections.Counter()
    excluded, incident_refs, handled_refs = [], [], []
    eligible = incidents = handled = 0
    per = collections.defaultdict(lambda: {
        "supplied": 0, "eligible": 0, "incidents": 0, "handled": 0, "exclusions": collections.Counter(),
        "anchor_source": collections.Counter(), "join_class": collections.Counter(),
        "label_source": collections.Counter()})
    for row in rows:
        bucket = per[_harness(row)]
        bucket["supplied"] += 1
        bucket["anchor_source"][row.get("anchor_source") or "unknown"] += 1
        bucket["join_class"][row["join_class"]] += 1
        if row.get("label_source") is not None:
            bucket["label_source"][row["label_source"]] += 1
        reason = _exclusion(row)
        if reason is not None:
            exclusions[reason] += 1
            bucket["exclusions"][reason] += 1
            excluded.append({"id": row.get("id"), "reason": reason})
            continue
        eligible += 1
        bucket["eligible"] += 1
        if _handled(row, window_ms):
            handled += 1
            bucket["handled"] += 1
            handled_refs.append(_ref(row))
        elif row["status_question"]:
            incidents += 1
            bucket["incidents"] += 1
            incident_refs.append(_ref(row))

    by_harness = {}
    for harness in sorted(per, key=lambda name: (name not in HARNESSES, name)):
        bucket = per[harness]
        by_harness[harness] = {
            "supplied": bucket["supplied"], "eligible": bucket["eligible"], "incidents": bucket["incidents"],
            "handled": bucket["handled"], "rate": _rate(bucket["incidents"], bucket["eligible"]),
            "exclusions": dict(bucket["exclusions"]), "anchor_source": dict(bucket["anchor_source"]),
            "join_class": dict(bucket["join_class"]), "label_source": dict(bucket["label_source"])}
    return {"window_ms": window_ms, "supplied": len(rows), "eligible": eligible, "incidents": incidents,
            "handled": handled, "rate": _rate(incidents, eligible),
            "exclusions": {reason: exclusions[reason] for reason in EXCLUSIONS if exclusions[reason]},
            "excluded": excluded, "by_harness": by_harness,
            "incident_refs": incident_refs, "handled_refs": handled_refs}


def read_episodes(path: Path, data: bytes | None = None) -> list:
    """Every line of a prepared episodes.jsonl, in order; one bad line fails the read.
    `data` is the file's bytes when the caller already holds them (so a digest and the
    rows come from one read); otherwise the file is read here."""
    rows = []
    if data is None:
        with open(path, "rb") as handle:
            data = handle.read()
    lines = data.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    if lines and lines[-1] == b"":
        lines.pop()
    for number, line in enumerate(lines, 1):
        try:
            row = json.loads(line)
        except ValueError as error:
            raise ValueError(f"{path}:{number}: not JSON ({error})") from None
        if not isinstance(row, dict):
            raise ValueError(f"{path}:{number}: not a JSON object")
        rows.append(row)
    return rows


def _read_summary(path: Path) -> dict:
    with open(path, "rb") as handle:
        summary = json.load(handle)
    if not isinstance(summary, dict):
        raise ValueError(f"{path}: the extract summary must be a JSON object")
    return summary


def indexed_population(conn: sqlite3.Connection) -> dict | None:
    """Sessions the explicit index has seen, per harness; None when there is no sessions table."""
    try:
        rows = conn.execute(
            "SELECT harness, COUNT(DISTINCT session_id), "
            "COUNT(DISTINCT CASE WHEN subagent = 0 AND interactive = 1 AND superseded_by IS NULL "
            "THEN session_id END) FROM sessions GROUP BY harness").fetchall()
    except sqlite3.OperationalError:
        return None
    return {harness: {"sessions": total, "interactive": interactive} for harness, total, interactive in rows}


def baseline_run(state_dir: Path, input_path: Path, window_ms: int, now: int,
                 population: dict | None, summary: Path | None = None) -> dict:
    """Read prepared episodes, count the proxy and publish baseline.json; the input is never written."""
    input_path = Path(input_path).resolve()
    data = input_path.read_bytes()
    if summary is None:
        beside = input_path.parent / "summary.json"
        summary_payload = _read_summary(beside) if beside.is_file() else None
    else:
        summary_payload = _read_summary(Path(summary))
    report = proxy_report(read_episodes(input_path, data), window_ms)
    report = {"schema": SCHEMA, "generated_at": now,
              "input": {"path": str(input_path), "sha256": hashlib.sha256(data).hexdigest(),
                        "summary": summary_payload},
              "population": population, **report}
    write_private(state_dir, "baseline.json", report)
    return report


def render(report: dict) -> str:
    """One screen for a person: totals, the per-harness table, exclusions and incident ids."""
    rate = "-" if report["rate"] is None else f"{report['rate']:.3f}"
    minutes = report["window_ms"] // 60_000
    lines = [f"window={minutes}m supplied={report['supplied']} eligible={report['eligible']} "
             f"incidents={report['incidents']} handled={report['handled']} rate={rate}"]
    population = report.get("population")
    if population is None:
        lines.append("indexed sessions: unavailable")
    elif not population:
        lines.append("indexed sessions: none")
    else:
        lines.append("indexed sessions: " + " ".join(
            f"{harness}={counts['interactive']}/{counts['sessions']}" for harness, counts in population.items()))
    lines.append("harness       supplied  eligible  incidents  handled  rate   excluded")
    for harness, counts in report["by_harness"].items():
        harness_rate = "-" if counts["rate"] is None else f"{counts['rate']:.3f}"
        excluded = " ".join(f"{reason}={count}" for reason, count in counts["exclusions"].items()) or "-"
        lines.append(f"{harness:13} {counts['supplied']:8} {counts['eligible']:9} {counts['incidents']:10} "
                     f"{counts['handled']:8}  {harness_rate:5}  {excluded}")
    if report["incident_refs"]:
        lines.append("incidents: " + " ".join(f"{ref['id']}({ref['task_id']})" for ref in report["incident_refs"]))
    return "\n".join(lines)
