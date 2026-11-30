"""Codex credit observations for one home: merged points, the debit drawn, the first decrease.

A home's rollouts are sampled independently, so two files can report different balances at
one timestamp. Such a point keeps both ends (`lo`, `hi`) and is marked `conflict`; nothing here
invents an order inside it. A possible but unestablished debit makes
the first decrease `"unknown"` rather than later than it was."""

import collections
from collections.abc import Iterable
from pathlib import Path

CODEX_HOMES = (".codex", ".codex-work")


def codex_home(path: Path) -> str | None:
    """The `.codex`/`.codex-work` component of a rollout or store path; None outside both homes."""
    homes = [part for part in path.parts if part in CODEX_HOMES]
    return homes[-1] if homes else None


def merge(samples: Iterable[dict], field: str = "balance") -> list[dict]:
    """Observation points `{"at_ms", "lo", "hi", "conflict"}` sorted by time from samples of any
    number of files; equal samples collapse, null values are dropped."""
    values = collections.defaultdict(set)
    for sample in samples:
        value = sample[field]
        if value is not None:
            values[sample["at_ms"]].add(value)
    return [{"at_ms": at_ms, "lo": min(seen), "hi": max(seen), "conflict": len(seen) > 1}
            for at_ms, seen in sorted(values.items())]


def drawn(points: list[dict], since_ms: int, until_ms: int) -> dict:
    """The fall of the lowest observed balance (running minimum, lower envelope) across
    `[since_ms, until_ms)`: with `E(t)` the smallest `lo` among points before `t`,
    `max(0, E(since_ms) - E(until_ms))`. It can overstate by a draw inside a snapshot lag
    (minutes) and understate by a top-up inside the window. Rises are not counted, and a drop
    that a lagging snapshot from another rollout shows twice counts once. `value` is None
    without a point before `since_ms`; `ambiguous` when any point before `since_ms` or any
    point in the window is a conflict."""
    prior = [point for point in points if point["at_ms"] < since_ms]
    window = [point for point in points if since_ms <= point["at_ms"] < until_ms]
    ambiguous = any(point["conflict"] for point in prior + window)
    if not prior:
        return {"value": None, "ambiguous": ambiguous}
    floor = min(point["lo"] for point in prior)
    end = min([floor] + [point["lo"] for point in window])
    return {"value": max(0.0, floor - end), "ambiguous": ambiguous}


def weekly_change(points: list[dict], since_ms: int) -> dict:
    """The latest weekly point's `hi` minus the `hi` of the last point before `since_ms`, as is
    (negative when the weekly allowance reset inside the window, never clamped). `value` is None
    without a prior point; `ambiguous` when a point the value uses (the latest, the last prior) is
    a conflict, or, without a prior point, when the latest point is."""
    prior = [point for point in points if point["at_ms"] < since_ms]
    if not prior:
        return {"value": None, "ambiguous": bool(points) and points[-1]["conflict"]}
    return {"value": points[-1]["hi"] - prior[-1]["hi"],
            "ambiguous": points[-1]["conflict"] or prior[-1]["conflict"]}


def first_decrease(points: list[dict], since_ms: int) -> int | str | None:
    """The time of the first established decrease after `since_ms`; `"unknown"` without a point
    at or before `since_ms` or when a point that could hide a debit comes first; None when no
    decrease is established and none could be hidden."""
    prior = [point for point in points if point["at_ms"] <= since_ms]
    if not prior:
        return "unknown"
    before = prior[-1]
    for after in points[len(prior):]:
        if before["lo"] - after["hi"] > 0:
            return after["at_ms"]
        if (after["conflict"] and after["lo"] < after["hi"]) or before["hi"] - after["lo"] > 0:
            return "unknown"
        before = after
    return None


def first_at_or_above(samples: Iterable[dict], field: str, value: float) -> int | None:
    """The first time a sample of `field` reads at least `value` (merged as balances are; a
    conflicting point counts when any of its readings does)."""
    for point in merge(samples, field):
        if point["hi"] >= value:
            return point["at_ms"]
    return None
