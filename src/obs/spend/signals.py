"""The `spend-signals.json` contract: building the view and reading it back with staleness marks.
The producer writes it with `obs.state.write_private`; `docs/spend.md` is the consumer contract."""

import json
from pathlib import Path

SCHEMA = 1
SIGNALS = "spend-signals.json"
BASELINE = "spend-baseline.json"
STATE = "spend-state.json"
LOCK = "spend.lock"
STALE_AFTER_MS = 600_000
# The fields of a `trees` entry (`tree_entry`), which `spend-state.json` keeps under `open`.
TREE_FIELDS = ("root", "harness", "root_session", "root_resolved", "episode", "metric", "window_hours",
               "info_window_hours", "value", "threshold", "ratio", "value_info", "first_crossed_at",
               "measured_at", "observed_at", "complete", "children", "last_context_tokens",
               "responses_last_hour", "codex_home", "credits_drawn_24h")
# The fields of an episode record in the `history` of `spend-state.json`.
HISTORY_FIELDS = ("root", "episode", "opened_at", "closed_at")


def check_records(name: str, records, fields) -> None:
    """Refuse `(key, record)` pairs of `spend-state.json` section `name` that are not objects
    holding every one of `fields`: a state an older producer wrote is unreadable, never a
    KeyError mid-cycle."""
    for key, record in records:
        if not isinstance(record, dict):
            raise ValueError(f"unreadable {STATE}: {name}[{key!r}] is not an object")
        missing = [field for field in fields if field not in record]
        if missing:
            raise ValueError(f"unreadable {STATE}: {name}[{key!r}] lacks {', '.join(missing)}")


def tree_entry(*, root, harness, root_session, root_resolved, episode, value, threshold, value_info,
               first_crossed_at, measured_at, observed_at, complete, children, last_context_tokens,
               responses_last_hour, window_hours, info_window_hours, codex_home=None, credits_drawn_24h=None,
               metric="tokens") -> dict:
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not threshold > 0:
        raise ValueError(f"tree {root}: threshold must be a positive number, not {threshold!r}")
    return {"root": root, "harness": harness, "root_session": root_session,
            "root_resolved": root_resolved, "episode": episode, "metric": metric,
            "window_hours": window_hours, "info_window_hours": info_window_hours, "value": value, "threshold": threshold,
            "ratio": value / threshold, "value_info": value_info, "first_crossed_at": first_crossed_at,
            "measured_at": measured_at, "observed_at": observed_at, "complete": complete,
            "children": children, "last_context_tokens": last_context_tokens,
            "responses_last_hour": responses_last_hour, "codex_home": codex_home,
            "credits_drawn_24h": credits_drawn_24h}


def view(*, generated_at, status, baseline, credits, coverage, trees, stale_after_ms=STALE_AFTER_MS) -> dict:
    if status not in ("ok", "partial", "error"):
        raise ValueError(f"unknown producer status {status!r}")
    return {"schema": SCHEMA, "generated_at": generated_at, "status": status,
            "stale_after_ms": stale_after_ms, "baseline": baseline, "credits": credits,
            "coverage": coverage, "trees": trees}


def _absent(kind):
    return {"schema": SCHEMA, "generated_at": None, "status": "error", "stale_after_ms": STALE_AFTER_MS,
            "baseline": None, "credits": {}, "coverage": None, "trees": [],
            "diagnostics": [{"kind": kind}], "stale": True}


def read_view(state_dir: Path, now_ms: int, stale_ms: int) -> dict:
    """The published view with `stale` on the file and on each entry older than `stale_ms`."""
    try:
        data = json.loads((state_dir / SIGNALS).read_bytes())
    except FileNotFoundError:
        return _absent("no_view")
    except (ValueError, UnicodeDecodeError, OSError):
        return _absent("unreadable_view")
    if (not isinstance(data, dict) or data.get("schema") != SCHEMA
            or type(data.get("generated_at")) is not int or not isinstance(data.get("trees"), list)
            or any(not isinstance(t, dict) or type(t.get("measured_at")) is not int for t in data["trees"])):
        return _absent("unreadable_view")
    data["stale"] = now_ms - data["generated_at"] > stale_ms
    for tree in data["trees"]:
        tree["stale"] = now_ms - tree["measured_at"] > stale_ms
    return data
