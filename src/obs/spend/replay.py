"""The chronological replay: the shipped detector run day by day over the index, the acceptance gate.

Each UTC day gets the baseline the daily job would have built at its start (turns before the
day, episode history so far), then every tree of a harness with a threshold is evaluated at
every time its trailing-window sum or the threshold can change: each response, each response
leaving the window, and the day's start. The sum at `t` counts responses with
`t - window < at_ms <= t`.

A harness is insufficient on a day with fewer than `min_trees` trees, or when its first indexed
turn is after the start of the day's `history_days` window (less history than that).

Polling model: production evaluations start at most `poll_max_ms` apart and publish within
`cycle_seconds`. A crossing at `c` that stays above its threshold through `[c, c + poll_max_ms]`
is persistent and published by `detect_by`; one that falls back sooner is transient, which
production may never see. Episodes open at a persistent crossing and close at the first
evaluation below `close_ratio` times the threshold then in force.

A crossing in a day's last `poll_max_ms` is judged for persistence against that day's threshold;
production changes its baseline at the daily job's time, not at UTC midnight, so this boundary is
an approximation of the same size."""

import bisect
import collections
from datetime import date, datetime, timedelta, timezone

from obs.spend import baseline
from obs.spend.config import harness_k

CLAUDE_CODE = "claude-code"


def _day_ms(day: date) -> int:
    return int(datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc).timestamp() * 1000)


class _Tree:
    """One tree's responses and, once evaluated, its step function: `events[i]` is a time the
    trailing sum changes and `sums[i]` its value from then until the next event."""

    __slots__ = ("harness", "key", "points", "times", "first", "last", "full_peaks",
                 "events", "sums", "cursor", "episode")

    def __init__(self, harness: str, root: str, points: list[tuple[int, int]]):
        self.harness, self.key, self.points = harness, f"{harness}:{root}", points
        self.times = [at_ms for at_ms, _ in points]
        self.first, self.last = self.times[0], self.times[-1]
        self.full_peaks = None
        self.events = None
        self.cursor = 0
        self.episode = None

    def peaks(self, since_ms: int, until_ms: int, window_ms: int, info_ms: int):
        """`(peak, info peak)` over the responses in `[since_ms, until_ms)`, or None without any."""
        start = bisect.bisect_left(self.times, since_ms)
        stop = bisect.bisect_left(self.times, until_ms)
        if start == stop:
            return None
        if start == 0 and stop == len(self.times):
            if self.full_peaks is None:
                self.full_peaks = (baseline.peak(self.points, window_ms), baseline.peak(self.points, info_ms))
            return self.full_peaks
        part = self.points[start:stop]
        return baseline.peak(part, window_ms), baseline.peak(part, info_ms)

    def step(self, window_ms: int):
        if self.events is None:
            events = sorted(set(self.times).union(at_ms + window_ms for at_ms in self.times))
            sums, total, added, dropped, count = [], 0, 0, 0, len(self.points)
            for at in events:
                while added < count and self.times[added] <= at:
                    total += self.points[added][1]
                    added += 1
                while dropped < count and self.times[dropped] <= at - window_ms:
                    total -= self.points[dropped][1]
                    dropped += 1
                sums.append(total)
            self.events, self.sums = events, sums
        return self.events, self.sums


class _Sweep:
    """The evaluation of one day's events against that day's thresholds."""

    def __init__(self, cfg: dict, result: dict, history: list[dict]):
        self.window_ms = cfg["window_hours"] * baseline.HOUR_MS
        self.poll_max_ms = (cfg["timer_interval_s"] + cfg["timer_accuracy_s"]) * 1000
        self.detect_ms = self.poll_max_ms + round(cfg["cycle_seconds"] * 1000)
        self.close_ratio = cfg["close_ratio"]
        self.result, self.history = result, history

    def day(self, tree: _Tree, day_ms: int, end_ms: int, threshold: float, baseline_id: str, warmup: bool):
        events, sums = tree.step(self.window_ms)
        index = tree.cursor = bisect.bisect_left(events, day_ms, tree.cursor)
        if index == len(events) or events[index] != day_ms:
            # The threshold changes at the day's start; the sum holds its last value.
            value = sums[index - 1] if index else 0
            if value or tree.episode is not None:
                index = self._evaluate(tree, index, day_ms, value, end_ms, threshold, baseline_id, warmup)
        while index < len(events) and events[index] < end_ms:
            index = self._evaluate(tree, index + 1, events[index], sums[index], end_ms, threshold,
                                   baseline_id, warmup)
        tree.cursor = index

    def _evaluate(self, tree, following, at, value, end_ms, threshold, baseline_id, warmup) -> int:
        """Evaluate the sum `value` at `at`; `following` indexes the first later event. Returns the
        index of the next event to evaluate."""
        if tree.episode is not None:
            if value < self.close_ratio * threshold:
                tree.episode["closed_at"] = at
                tree.episode = None
            return following
        if value <= threshold:
            return following
        events, sums = tree.events, tree.sums
        probe = following
        while probe < len(events) and events[probe] <= at + self.poll_max_ms:
            if sums[probe] <= threshold:
                self.result["transient"].append({
                    "root": tree.key, "harness": tree.harness, "crossed_at": at, "fell_at": events[probe],
                    "baseline_id": baseline_id, "warmup": warmup})
                # A fall after the day's end is re-evaluated against the next day's threshold.
                return probe + 1 if events[probe] < end_ms else bisect.bisect_left(events, end_ms, following)
            probe += 1
        self.result["crossings"].append({
            "root": tree.key, "harness": tree.harness, "crossed_at": at, "detect_by": at + self.detect_ms,
            "baseline_id": baseline_id, "value": value, "threshold": threshold, "warmup": warmup})
        tree.episode = {"root": tree.key, "harness": tree.harness, "episode": f"{tree.key}@{at}",
                        "opened_at": at, "closed_at": None}
        self.history.append(tree.episode)
        return following


def run(conn, start_day: date, end_day: date, cfg: dict) -> dict:
    """Replay `[start_day, end_day]` (UTC, inclusive) after `history_days` of warm-up days that
    are reported but not counted. See the module docstring for the model."""
    if end_day < start_day:
        raise ValueError(f"replay end {end_day} is before its start {start_day}")
    history_ms = cfg["history_days"] * baseline.DAY_MS
    info_ms = cfg["info_window_hours"] * baseline.HOUR_MS
    warmup_day = start_day - timedelta(days=cfg["history_days"])
    history: list[dict] = []
    result = {"warmup_from": warmup_day.isoformat(),
              "range": {"from": start_day.isoformat(), "to": end_day.isoformat()},
              "params": {}, "days": [], "crossings": [], "transient": [], "episodes": history,
              "insufficient_days": {}}
    sweep = _Sweep(cfg, result, history)
    result["params"] = {"poll_max_ms": sweep.poll_max_ms, "cycle_seconds": cfg["cycle_seconds"],
                        "window_hours": cfg["window_hours"], "info_window_hours": cfg["info_window_hours"],
                        "k": {harness: harness_k(cfg, harness) for harness in baseline.SPEND_HARNESSES}}
    # One read for the whole replay: the first baseline's history through the last lookahead.
    load_from = _day_ms(warmup_day) - history_ms
    load_until = _day_ms(end_day) + baseline.DAY_MS + sweep.poll_max_ms + 1
    trees = [_Tree(harness, root, points)
             for (harness, root), points in sorted(baseline.tree_series(conn, load_from, load_until).items())]
    # A harness whose first indexed turn is after a day's history window starts has less than
    # `history_days` of history that day: insufficient, as the spec's replay requires.
    first_turn = dict(conn.execute("SELECT harness, MIN(at_ms) FROM turns GROUP BY harness"))
    insufficient = collections.defaultdict(list)
    day = warmup_day
    while day <= end_day:
        day_ms = _day_ms(day)
        since_ms = day_ms - history_ms
        skip = baseline.excluded(history, since_ms, day_ms)
        peaks = collections.defaultdict(lambda: ([], []))
        for tree in trees:
            if tree.last < since_ms or tree.first >= day_ms or tree.key in skip:
                continue
            found = tree.peaks(since_ms, day_ms, sweep.window_ms, info_ms)
            if found is not None:
                peaks[tree.harness][0].append(found[0])
                peaks[tree.harness][1].append(found[1])
        short_history = frozenset(harness for harness, first in first_turn.items() if since_ms < first)
        baseline_id, body = baseline.summary(peaks, since_ms, day_ms, cfg, skip, "replay", short_history)
        warmup = day < start_day
        result["days"].append({"day": day.isoformat(), "warmup": warmup, "baseline_id": baseline_id,
                               "excluded": body["excluded"], "harnesses": body["harnesses"]})
        end_ms = day_ms + baseline.DAY_MS
        for harness, entry in body["harnesses"].items():
            if entry["threshold"] is None:
                insufficient[harness].append(day.isoformat())
        for tree in trees:
            # A harness without a threshold today, or without trees in the window, is not evaluated.
            threshold = (body["harnesses"].get(tree.harness) or {}).get("threshold")
            if threshold is None or tree.first >= end_ms:
                continue
            if tree.episode is None and tree.last + sweep.window_ms <= day_ms:
                continue  # its sum is zero all day
            sweep.day(tree, day_ms, end_ms, threshold, baseline_id, warmup)
        day += timedelta(days=1)
    result["insufficient_days"] = dict(sorted(insufficient.items()))
    return result


def _counted_roots(rows: list[dict]) -> set[str]:
    return {row["root"] for row in rows if not row["warmup"]}


def verdict(result: dict, expected_roots: set[str]) -> dict:
    """Missing expected roots, extra roots (persistent or transient), and Claude Code trips, over
    the counted days. Passes when every expected root crossed persistently and no Claude Code tree
    tripped; extra trips are listed for the user and refused by `accept`."""
    persistent = _counted_roots(result["crossings"])
    tripped = persistent | _counted_roots(result["transient"])
    harness = {row["root"]: row["harness"] for row in (*result["crossings"], *result["transient"])}
    missing = sorted(set(expected_roots) - persistent)
    claude_trips = sorted(root for root in tripped if harness[root] == CLAUDE_CODE)
    return {"pass": not missing and not claude_trips, "missing": missing,
            "extra": sorted(tripped - set(expected_roots)), "claude_trips": claude_trips}


def lead(crossing: dict, first_decrease) -> bool | str:
    """Whether a persistent crossing was published before the first credit decrease."""
    if "detect_by" not in crossing:
        raise ValueError(f"a transient crossing certifies no lead: {crossing.get('root')}")
    if first_decrease is None or first_decrease == "unknown":
        return "unknown"
    if isinstance(first_decrease, bool) or not isinstance(first_decrease, int):
        raise ValueError(f"first_decrease must be a time, 'unknown' or None: {first_decrease!r}")
    return crossing["detect_by"] < first_decrease


def _strings(value) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _rows(value) -> bool:
    return isinstance(value, list) and all(
        isinstance(row, dict) and isinstance(row.get("root"), str) and isinstance(row.get("harness"), str)
        and isinstance(row.get("warmup"), bool) for row in value)


def accept(result: dict) -> dict:
    """The acceptance predicate over a replay command's output: a recorded verdict equal to the
    one recomputed from its crossings, passing with no extra trip and no Claude Code trip, and a
    certified lead for every lead root."""
    try:
        contract = result["acceptance_contract"]
        expected, lead_roots = contract["expected"], contract["lead_roots"]
        outcome, leads = result["verdict"], result["lead"]
        crossings, transient = result["crossings"], result["transient"]
        passed, extra, claude_trips = outcome["pass"], outcome["extra"], outcome["claude_trips"]
    except (KeyError, TypeError) as error:
        raise ValueError(f"not a replay result with an acceptance contract: {error!r}") from error
    shapes = {"crossings": _rows(crossings), "transient": _rows(transient),
              "acceptance_contract.expected": _strings(expected),
              "acceptance_contract.lead_roots": _strings(lead_roots),
              "lead": isinstance(leads, dict) and all(isinstance(entry, dict) for entry in leads.values()),
              "verdict.extra": isinstance(extra, list), "verdict.claude_trips": isinstance(claude_trips, list)}
    wrong = [name for name, valid in shapes.items() if not valid]
    if wrong:
        raise ValueError(f"not a replay result with an acceptance contract: wrong type of {', '.join(wrong)}")
    reasons = []
    recomputed = verdict(result, set(expected))
    if outcome != recomputed:
        reasons.append(f"recorded verdict {outcome} is not the recomputed verdict {recomputed}")
    if passed is not True:
        reasons.append(f"verdict does not pass (missing: {outcome.get('missing')})")
    if extra:
        reasons.append(f"extra trips: {extra}")
    if claude_trips:
        reasons.append(f"Claude Code trips: {claude_trips}")
    if not lead_roots:
        reasons.append("no lead root")
    outside = sorted(set(lead_roots) - set(expected))
    if outside:
        reasons.append(f"lead roots not expected: {outside}")
    for root in lead_roots:
        precedes = (leads.get(root) or {}).get("precedes_credit", "absent")
        if precedes is not True:
            reasons.append(f"lead not certified for {root}: precedes_credit {precedes!r}")
    return {"accepted": not reasons, "reasons": reasons}
