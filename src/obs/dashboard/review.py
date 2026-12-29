"""The quick review's numbers since a date (docs/dashboard.md, Quick review), from what obs
already published, the user manager's record of its units, and the approval requests in the
task records and transcripts. A number that cannot be read is None, never zero."""

import datetime as dt
import json
import re
import socket
import subprocess

from obs.dashboard import health_view, snapshot
from obs.drift import evaluate
from obs.reports import approvals
from obs.spend import signals

TIMERS = ("obs-index", "obs-spend", "obs-spend-baseline")
MARKER_INPUTS = ("health_markers", "health_commits")
DENSITY_DAYS = 30
MANAGER = re.compile(r" systemd\[\d+\]: (.*)")


def _index(out_dir, now_ms):
    """The snapshot and the ages of its build and of the index it read, both up to `now_ms`."""
    index = {"status": "ok", "index_age_ms": None, "build_age_ms": None}
    try:
        snap = snapshot.read_snapshot(out_dir)
        built, indexed = snap["built_at_ms"], snap["index"]["last_complete_run_ms"]
    except FileNotFoundError:
        return None, {**index, "status": "missing"}
    except (OSError, ValueError, KeyError):
        return None, {**index, "status": "unreadable"}
    return snap, {**index, "build_age_ms": now_ms - built,
                  "index_age_ms": None if indexed is None else now_ms - indexed}


def _near(day, other):
    return abs((dt.date.fromisoformat(day) - dt.date.fromisoformat(other)).days) <= 1


def _markers(snap):
    """Harness version and model markers over the 30 days the snapshot holds, and the marker
    inputs it could not read. Instruction commits land most days, so they date nothing."""
    if snap is None:
        return None, list(MARKER_INPUTS)
    health = health_view.health(snap, "30d")
    missing = [name for name in health["missing"] if name in MARKER_INPUTS]
    if health["markers"] is None:
        return None, missing
    return [m for m in health["markers"] if m["kind"] != "instruction_commit"], missing


def _marker_days(markers, today):
    """Per harness, how many of the last 30 days lie within a day of one of its markers: the
    share of days on which a nearby marker says nothing."""
    days = [(today - dt.timedelta(days=back)).isoformat() for back in range(DENSITY_DAYS)]
    return {harness: sum(any(m["harness"] == harness and _near(m["day"], day) for m in markers)
                         for day in days)
            for harness in sorted({m["harness"] for m in markers})}


def _groups(findings, markers):
    groups = {}
    for found in findings:
        series, observed, baseline = found["series"], found["observed"], found["baseline"]
        kind = "loss" if found["cause"].endswith(("_lost", "_loss")) else "shift"
        groups.setdefault((kind, series["harness"], found["first_day"]), []).append({
            "series": series["name"], "category": series["category"], "model": series["model"],
            "detector": found["detector"], "direction": found["direction"], "cause": found["cause"],
            "value": observed.get("value"), "numerator": observed.get("numerator"),
            "denominator": observed.get("denominator"),
            "baseline_min": baseline.get("min"), "baseline_max": baseline.get("max")})
    return [{"kind": kind, "harness": harness, "first_day": day, "findings": entries,
             "markers": None if markers is None else
                        [m["text"] for m in markers if m["harness"] == harness and _near(m["day"], day)]}
            for (kind, harness, day), entries in sorted(groups.items())]


def _drift(state_dir, now_ms, since_ms, markers):
    view = snapshot.attention_view(state_dir, now_ms)["drift"]
    drift = {**{key: view[key] for key in ("status", "complete", "stale", "age_ms", "diagnostics")},
             "open": None, "new": None, "resolved": None, "history_from_ms": None, "groups": None}
    if view["status"] != "ok" or not view["complete"]:
        return drift
    drift["open"] = len(view["entries"])
    try:
        history = evaluate.published_since(state_dir, since_ms)
    except (OSError, ValueError, KeyError):
        return drift
    if history is not None:
        drift.update(new=history["new"], resolved=history["resolved"],
                     history_from_ms=history["history_from_ms"],
                     groups=_groups(history["findings"], markers))
    return drift


def _spend(state_dir, now_ms):
    view = signals.read_view(state_dir, now_ms, signals.STALE_AFTER_MS)
    spend = {"status": view["status"], "stale": view["stale"],
             "diagnostics": [item["kind"] for item in view.get("diagnostics", ())],
             "trees": None, "credits": None}
    if view["status"] == "error":
        return spend
    spend["trees"] = [{key: tree[key] for key in ("root", "harness", "value", "threshold", "stale")}
                      for tree in view["trees"]]
    accounts = [(name, credit) for name, credit in view["credits"].items()
                if credit["weekly_used_percent"] is not None]
    if accounts:
        name, credit = max(accounts, key=lambda item: item[1]["weekly_used_percent"])
        spend["credits"] = {"account": name, "weekly_used_percent": credit["weekly_used_percent"],
                            "weekly_used_change_24h": credit["weekly_used_change_24h"]}
    return spend


def _ask(command, env, run):
    """`(stdout, None)`, or `(None, why)` when the command did not answer."""
    try:
        result = run(command, text=True, capture_output=True, timeout=30, env={**env, "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError) as error:
        return None, f"{command[0]}: {type(error).__name__}"
    if result.returncode:
        return None, f"{command[0]} exited {result.returncode}"
    return result.stdout, None


def _timers(env, run):
    """Each expected timer: whether the user manager lists it, and its last trigger (None when
    it has not run). None when the manager did not answer with a timer list."""
    answer, _ = _ask(["systemctl", "--user", "list-timers", "obs-*", "--output=json"], env, run)
    if answer is None:
        return None
    try:
        last = {row["unit"]: row["last"] for row in json.loads(answer)}
    except (ValueError, KeyError):
        return None
    return [{"unit": unit, "listed": f"{unit}.timer" in last,
             "last_ms": (last.get(f"{unit}.timer") or 0) // 1000 or None} for unit in TIMERS]


def _runs(since, since_ms, timers, env, run):
    """Failed index runs since the date and the longest run of failures with no finished run
    between them. No unit message at all means zero only when the timer last ran before the
    date; otherwise the journal does not show runs that happened."""
    unknown = {"failed": None, "longest_streak": None}
    answer, why = _ask(["journalctl", "--user", "-u", "obs-index.service", "--since", since.isoformat(),
                        "-o", "short-iso", "--no-pager"], env, run)
    if answer is None:
        return {**unknown, "unknown": why}
    messages = [match[1] for match in map(MANAGER.search, answer.splitlines()) if match]
    if not messages:
        last = next((t["last_ms"] for t in timers or () if t["unit"] == "obs-index"), None)
        if last is None or last >= since_ms:
            return {**unknown, "unknown": "the journal shows no obs-index run"}
    failed = streak = longest = 0
    for message in messages:
        if "Failed with result" in message:
            failed, streak = failed + 1, streak + 1
            longest = max(longest, streak)
        elif message.startswith("Finished "):
            streak = 0
    return {"failed": failed, "longest_streak": longest, "unknown": None}


def review(state_dir, out_dir, now_ms, since, env, *, run=subprocess.run, tz=None):
    """The review payload since local midnight of `since`; `tz` None is the host's zone.
    Markers are listed from yesterday at the latest, since a dashboard mark describes today."""
    today = dt.datetime.fromtimestamp(now_ms / 1000, tz).date()
    markers_from = min(since, today - dt.timedelta(days=1)).isoformat()
    since_ms = int(dt.datetime.combine(since, dt.time.min, tzinfo=tz).timestamp() * 1000)
    snap, index = _index(out_dir, now_ms)
    markers, missing = _markers(snap)
    timers = _timers(env, run)
    return {"host": socket.gethostname(), "since": since.isoformat(), "since_ms": since_ms, "generated_at_ms": now_ms,
            "index": index, "timers": timers, "runs": _runs(since, since_ms, timers, env, run),
            "drift": _drift(state_dir, now_ms, since_ms, markers),
            "changes": {"missing": missing, "markers": None if markers is None else
                        [m for m in markers if m["day"] >= markers_from],
                        "marker_days": None if markers is None else
                        _marker_days(markers, today)},
            "spend": _spend(state_dir, now_ms),
            "approvals": approvals.collect(state_dir, env, since_ms, now_ms, tz)}
