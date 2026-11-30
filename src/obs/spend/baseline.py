"""The daily per-harness spend baseline from the read-only index: tree peaks, p99, thresholds."""

import collections
import hashlib
import json
import math
import os
import subprocess
from pathlib import Path

from obs.spend import signals
from obs.spend.config import harness_k
from obs.spend._trees import parent_map, resolve_root
from obs.state import write_private

# Spend qualification is separate from index coverage: agy has no established K.
SPEND_HARNESSES = ("claude-code", "codex")

HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS


def tree_series(conn, since_ms: int, until_ms: int) -> dict[tuple[str, str], list[tuple[int, int]]]:
    """`(harness, root) -> [(at_ms, context + output tokens)]` sorted by time, over `turns_unique`."""
    parents = parent_map(conn)
    roots: dict[tuple[str, str], str] = {}
    series = collections.defaultdict(list)
    for harness, session, at_ms, tokens in conn.execute(
            "SELECT harness, session_id, at_ms, context_tokens + output_tokens FROM turns_unique "
            "WHERE at_ms >= ? AND at_ms < ?", (since_ms, until_ms)):
        key = (harness, session)
        if key not in roots:
            roots[key] = resolve_root(parents, harness, session)[0]
        series[(harness, roots[key])].append((at_ms, tokens))
    return {key: sorted(points) for key, points in series.items()}


def peak(series: list[tuple[int, int]], window_ms: int) -> int:
    """The maximum trailing-window sum over `t - window_ms < at_ms <= t`, attained at a response."""
    best = total = left = 0
    for right, (at_ms, tokens) in enumerate(series):
        total += tokens
        while series[left][0] <= at_ms - window_ms:
            total -= series[left][1]
            left += 1
        best = max(best, total)
    return best


def p99(values: list[int]) -> int:
    """Nearest-rank 99th percentile."""
    ordered = sorted(values)
    return ordered[math.ceil(0.99 * len(ordered)) - 1]


def excluded(history: list[dict], since_ms: int, until_ms: int) -> set[str]:
    """Roots with an episode interval `[opened_at, closed_at or +inf)` overlapping the window."""
    out = set()
    for episode in history:
        closed = episode.get("closed_at")
        if episode["opened_at"] < until_ms and (closed is None or closed > since_ms):
            out.add(episode["root"])
    return out


def _revision():
    try:
        root = Path(__file__).resolve().parent
        done = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True,
                              text=True, check=True, timeout=10, env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")})
        return done.stdout.strip(), None
    except (OSError, subprocess.SubprocessError) as error:
        return None, f"git rev-parse HEAD failed: {error}"


def compute(conn, now_ms: int, cfg: dict, history: list[dict], excluded_source: str = "state") -> dict:
    if excluded_source not in ("state", "none"):
        raise ValueError(f"excluded_source {excluded_source!r} is not 'state' or 'none'")
    since = now_ms - cfg["history_days"] * DAY_MS
    skip = excluded(history, since, now_ms)
    window_ms = cfg["window_hours"] * HOUR_MS
    info_ms = cfg["info_window_hours"] * HOUR_MS
    peaks = collections.defaultdict(lambda: ([], []))
    for (harness, root), points in tree_series(conn, since, now_ms).items():
        if harness not in SPEND_HARNESSES:
            continue
        if f"{harness}:{root}" in skip:
            continue
        long, short = peaks[harness]
        long.append(peak(points, window_ms))
        short.append(peak(points, info_ms))
    baseline_id, body = summary(peaks, since, now_ms, cfg, skip, excluded_source)
    revision, problem = _revision()
    result = {"id": baseline_id, "computed_at": now_ms, "obs_revision": revision, **body}
    if problem:
        result["diagnostics"] = [{"kind": "obs_revision_unavailable", "detail": problem}]
    return result


def summary(peaks: dict[str, tuple[list[int], list[int]]], since_ms: int, now_ms: int, cfg: dict,
            skip: set[str], excluded_source: str, short_history: frozenset[str] = frozenset()
            ) -> tuple[str, dict]:
    """The baseline id and body from each harness's `(trip-window peaks, context-window peaks)` of included trees.
    A harness in `short_history` is insufficient whatever its tree count (`reason: history`).
    The threshold is the harness's K times the p99 of the trip-window peaks; `p99_info` is the
    p99 of the context-window peaks."""
    harnesses = {}
    for harness in sorted(SPEND_HARNESSES):
        long, short = peaks[harness] if harness in peaks else ([], [])
        k = harness_k(cfg, harness)
        if harness in short_history:
            harnesses[harness] = {"state": "insufficient", "threshold": None, "p99": None, "k": k,
                                  "trees": len(long), "p99_info": None, "reason": "history"}
        elif len(long) < cfg["min_trees"]:
            harnesses[harness] = {"state": "insufficient", "threshold": None, "p99": None, "k": k,
                                  "trees": len(long), "p99_info": None}
        else:
            top = p99(long)
            harnesses[harness] = {"state": "ok", "threshold": k * top, "p99": top, "k": k,
                                  "trees": len(long), "p99_info": p99(short)}
    body = {"history": {"since": since_ms, "until": now_ms},
            "k": {harness: harness_k(cfg, harness) for harness in SPEND_HARNESSES},
            "window_hours": cfg["window_hours"], "info_window_hours": cfg["info_window_hours"],
            "excluded": sorted(skip),
            "excluded_source": excluded_source, "harnesses": harnesses}
    digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:12]
    return f"{now_ms}-{digest}", body


def load_history(state_dir: Path) -> tuple[list[dict], str]:
    """The `history` list of `spend-state.json` and `"state"`, or `([], "none")` when absent; a
    history record without the episode fields raises ValueError."""
    path = state_dir / signals.STATE
    if not path.is_file():
        return [], "none"
    try:
        data = json.loads(path.read_bytes())
        history = data["history"]
        if not isinstance(history, list):
            raise TypeError("history is not a list")
    except (ValueError, KeyError, TypeError, OSError) as error:
        raise ValueError(f"unreadable {signals.STATE}: {error}") from error
    signals.check_records("history", enumerate(history), signals.HISTORY_FIELDS)
    return history, "state"


def publish(state_dir: Path, result: dict) -> None:
    write_private(state_dir, signals.BASELINE, result)
