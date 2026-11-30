"""The live spend producer's cycle: measure, keep episodes with hysteresis, compute home credits,
publish `spend-signals.json`, then send the alerts that fit in what is left of the budget.

One `Deadline` covers the whole cycle. Measurement stops with `publish_reserve_seconds` left,
publication always comes before any alert, and an alert that was not sent or failed stays
pending in `spend-state.json` for later cycles. The producer never signals a session."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path

from obs.index import db
from obs.observer.reconcile import Deadline
from obs.spend import _alert, credits, signals
from obs.spend._measure import FILE_FIELDS, discovered_rows, cycle_measure
from obs.spend.baseline import SPEND_HARNESSES
from obs.state import state_directory, write_private

HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS
HISTORY_DAYS = 60
ALERTING = ("missing", "stale", "insufficient")
ALERT_TIMEOUT_S = 5.0
CREDIT_WINDOW_MS = 24 * HOUR_MS
ALERT_MARGIN_S = 0.5
ALERT_MIN_S = 1.0
EPISODE_TITLE = "obs: agent spend far outside normal"
STARVED_TITLE = "obs: spend producer cannot read a file in budget"
MALFORMED_TITLE = "obs: spend producer skipped malformed Codex rate limits"
UNPARSED_TITLE = "obs: spend producer cannot parse a Codex file"
CODEX_HINT = (". Nothing stops this Codex agent before its next tool call, and nothing in obs "
              "stops it at all; interrupt it in its terminal now if it is polling.")
UNRESOLVED_HINT = " (controller not resolved; turn-pause cannot match it)"
# The alert label of Codex files in a store outside `.codex`/`.codex-work` (`codex_home` null).
UNNAMED_CODEX_HOME = "<unnamed Codex store>"
STATE_KINDS = {"history": list, "open": dict, "alerted": dict, "notify_error": dict,
               "pending_alerts": dict, "files": dict, "roots": dict, "first_seen": dict,
               "samples": dict}


class Busy(RuntimeError):
    """Another spend cycle holds the lock."""


def _entry(tree: dict, episode: str, first_crossed_at: int, threshold: float) -> dict:
    return signals.tree_entry(
        root=tree["root"], harness=tree["harness"], root_session=tree["root_session"],
        root_resolved=tree["root_resolved"], episode=episode, value=tree["value"],
        threshold=threshold, value_info=tree["value_info"], first_crossed_at=first_crossed_at,
        measured_at=tree["measured_at"], observed_at=tree["observed_at"], complete=tree["complete"],
        children=tree["children"], last_context_tokens=tree["last_context_tokens"],
        responses_last_hour=tree["responses_last_hour"], window_hours=tree["window_hours"],
        info_window_hours=tree["info_window_hours"], codex_home=tree["codex_home"])


def episodes(open_: dict, sums: dict, thresholds: dict, now_ms: int, close_ratio: float, *,
             window_ms: int, held: set) -> tuple[dict, list, list]:
    """`(open_episodes, opened, closed)` after this cycle's measured trees `sums` (every tree,
    whatever its harness's baseline state).

    Only a harness in `thresholds` is evaluated. A tree in `sums` above its harness's threshold opens an episode `<root>@<now_ms>` even when
    only partly read (its value is a lower bound). An open root absent from `sums` keeps its
    last entry, `measured_at` included, so it ages to stale for consumers, until that entry is
    `window_ms` old: then the episode closes, because any file with a response inside the
    window has an mtime inside discovery's window and would have been measured, so the
    tree's sum is 0, unless its harness is in `held` (a file of that harness that has named no
    session is unfinished and may hold the tree's responses). Otherwise an open episode closes
    only on a complete measurement below
    `close_ratio` x the threshold. A measured tree of a harness without a threshold is not
    evaluated and never dormant: its open episode keeps its last entry unchanged, so it ages
    to stale for consumers while the baseline is not ok."""
    out, opened, closed = {}, [], []
    for root in sorted(set(open_) | set(sums)):
        current, tree = open_.get(root), sums.get(root)
        if tree is None:
            if now_ms - current["measured_at"] >= window_ms and current["harness"] not in held:
                closed.append(current)
            else:
                out[root] = current
            continue
        if tree["harness"] not in thresholds:
            if current is not None:
                out[root] = current
            continue
        threshold = thresholds[tree["harness"]]
        if current is None:
            if tree["value"] > threshold:
                out[root] = _entry(tree, f"{root}@{now_ms}", now_ms, threshold)
                opened.append(out[root])
            continue
        entry = _entry(tree, current["episode"], current["first_crossed_at"], threshold)
        if tree["complete"] and tree["value"] < close_ratio * threshold:
            closed.append(entry)
        else:
            out[root] = entry
    return out, opened, closed


def reconcile_seeded(history: list, open_: dict, sums: dict, thresholds: dict, now_ms: int,
                     window_ms: int, held: set) -> tuple[list, dict, list]:
    """`(history, open_, closed_ids)` after reconciling each history episode that is open but not
    in `open_` (a seed-history import). Its root in `sums` and its harness with a threshold:
    adopted into `open_` under its own episode id, so `episodes` applies the normal rules and no
    second episode opens. Its root absent from `sums` with `opened_at` a window old: closed at
    `now_ms`, as a dormant open episode is, unless its harness (the root's prefix) is in `held`.
    A seeded episode whose root is open under another id is a duplicate: closed at `now_ms`.
    Otherwise unchanged."""
    open_ = dict(open_)
    tracked = {entry["episode"] for entry in open_.values()}
    out, closed_ids = [], []
    for item in history:
        if item["closed_at"] is None and item["episode"] not in tracked and item["root"] in open_:
            item = {**item, "closed_at": now_ms}
            closed_ids.append(item["episode"])
        elif item["closed_at"] is None and item["episode"] not in tracked:
            tree = sums.get(item["root"])
            if tree is not None:
                if tree["harness"] in thresholds:
                    open_[item["root"]] = _entry(tree, item["episode"], item["opened_at"],
                                                 thresholds[tree["harness"]])
            elif (now_ms - item["opened_at"] >= window_ms
                  and item["root"].split(":", 1)[0] not in held):
                item = {**item, "closed_at": now_ms}
                closed_ids.append(item["episode"])
        out.append(item)
    return out, open_, closed_ids


def rekey(open_: dict, history: list, sums: dict, roots: dict, now_ms: int) -> tuple[dict, list, list]:
    """`(open_, history, closed_ids)` after re-keying each open episode whose root U was not
    resolved, is absent from `sums`, and whose root session now resolves (in `roots`, the
    cycle's root map) to a different root R that is in `sums`. With R not open, the moving
    episode with the earliest `first_crossed_at` (then the smallest id) moves to `open[R]`
    under its own id, first crossing and last measurement, taking `root`, `root_session` and
    `root_resolved` from R's tree; any others moving to R close at `now_ms` as merged
    duplicates. With R open, every moving episode closes and R's stands. Each moved or closed
    episode's open history record takes root R, so the baseline's exclusion sees R; an episode
    without one raises ValueError. No alert follows: alert marks key on the id."""
    moving: dict[str, list[tuple[str, dict]]] = {}
    for key, entry in open_.items():
        if entry["root_resolved"] or key in sums:
            continue
        harness = entry["harness"]
        resolved_to, _ = roots[f"{harness}:{entry['root_session']}"]
        root = f"{harness}:{resolved_to}"
        if root != key and root in sums:
            moving.setdefault(root, []).append((key, entry))
    out = dict(open_)
    new_root: dict[str, str] = {}
    closed_ids: list[str] = []
    for root, movers in sorted(moving.items()):
        movers.sort(key=lambda item: (item[1]["first_crossed_at"], item[1]["episode"]))
        for key, entry in movers:
            del out[key]
            new_root[entry["episode"]] = root
        if root not in open_:
            entry, tree = movers[0][1], sums[root]
            out[root] = {**entry, "root": root, "root_session": tree["root_session"],
                         "root_resolved": tree["root_resolved"]}
            movers = movers[1:]
        closed_ids.extend(entry["episode"] for _, entry in movers)
    closing = set(closed_ids)
    unmatched = set(new_root)
    rewritten = []
    for item in history:
        if item["closed_at"] is None and item["episode"] in new_root:
            unmatched.discard(item["episode"])
            item = {**item, "root": new_root[item["episode"]]}
            if item["episode"] in closing:
                item["closed_at"] = now_ms
        rewritten.append(item)
    if unmatched:
        missing = ", ".join(sorted(unmatched))
        raise ValueError(f"open episode without an open history record: {missing}")
    return out, rewritten, closed_ids


def _load_state(state_dir: Path) -> dict:
    """`spend-state.json`, or a fresh state when it does not exist. Unreadable raises, and so
    does a section record without a field the cycle reads."""
    try:
        data = json.loads((state_dir / signals.STATE).read_bytes())
    except FileNotFoundError:
        return {}
    except (ValueError, OSError) as error:
        raise ValueError(f"unreadable {signals.STATE}: {error}") from error
    if not isinstance(data, dict):
        raise ValueError(f"unreadable {signals.STATE}: not an object")
    for key, kind in STATE_KINDS.items():
        if key in data and not isinstance(data[key], kind):
            raise ValueError(f"unreadable {signals.STATE}: {key} is not a {kind.__name__}")
    signals.check_records("history", enumerate(data.get("history", [])), signals.HISTORY_FIELDS)
    signals.check_records("open", data.get("open", {}).items(), signals.TREE_FIELDS)
    signals.check_records("files", data.get("files", {}).items(), FILE_FIELDS)
    signals.check_records("pending_alerts", data.get("pending_alerts", {}).items(), ("title", "body"))
    for home, samples in data.get("samples", {}).items():
        if not isinstance(samples, list):
            raise ValueError(f"unreadable {signals.STATE}: samples[{home!r}] is not a list")
        signals.check_records(f"samples[{home!r}]", enumerate(samples),
                              ("at_ms", "balance", "weekly_used_percent"))
    return data


def _baseline(state_dir: Path, now_ms: int, cfg: dict) -> tuple[dict, dict]:
    """The published baseline block, and the file's insufficiency reasons by harness. Each
    harness's state: `missing` without a baseline or
    an entry for it, `stale` past `baseline_max_age_days`, else the file's `insufficient`/`ok`.
    An unreadable baseline raises."""
    try:
        data = json.loads((state_dir / signals.BASELINE).read_bytes())
    except FileNotFoundError:
        return {"id": None, "computed_at": None,
                "harnesses": {h: {"state": "missing", "threshold": None, "trees": None} for h in SPEND_HARNESSES}}, {}
    except (ValueError, OSError) as error:
        raise ValueError(f"unreadable {signals.BASELINE}: {error}") from error
    if (not isinstance(data, dict) or type(data.get("computed_at")) is not int
            or not isinstance(data.get("harnesses"), dict)):
        raise ValueError(f"unreadable {signals.BASELINE}: no computed_at or harnesses")
    stale = now_ms - data["computed_at"] > cfg["baseline_max_age_days"] * DAY_MS
    harnesses, reasons = {}, {}
    for harness in sorted(SPEND_HARNESSES):
        given = data["harnesses"].get(harness)
        if given is None:
            harnesses[harness] = {"state": "missing", "threshold": None, "trees": None}
            continue
        if not isinstance(given, dict):
            raise ValueError(f"unreadable {signals.BASELINE}: {harness} entry is not an object")
        if given.get("state") not in ("ok", "insufficient"):
            raise ValueError(f"unreadable {signals.BASELINE}: {harness} state {given.get('state')!r}")
        threshold = given.get("threshold")
        if given["state"] == "ok" and (isinstance(threshold, bool) or not isinstance(threshold, (int, float))
                                      or not threshold > 0):
            raise ValueError(f"unreadable {signals.BASELINE}: {harness} threshold {threshold!r}")
        harnesses[harness] = {"state": "stale" if stale else given["state"], "threshold": threshold,
                              "trees": given.get("trees")}
        if given.get("reason") is not None:
            reasons[harness] = given["reason"]
    return {"id": data.get("id"), "computed_at": data["computed_at"], "harnesses": harnesses}, reasons


def _history(history: list, opened: list, closed: list, now_ms: int) -> list:
    """Episode records `{"root", "episode", "opened_at", "closed_at"}` with closes applied,
    opens appended, and episodes closed more than 60 days ago dropped. A record's `root` is kept
    as it is (`rekey` may have rewritten it); a closed episode with no record gets one under the
    entry's root."""
    closing = {entry["episode"]: entry for entry in closed}
    keep_from = now_ms - HISTORY_DAYS * DAY_MS
    out = []
    for item in history:
        if item["closed_at"] is None and item["episode"] in closing:
            item = {**item, "closed_at": now_ms}
            del closing[item["episode"]]
        if item["closed_at"] is None or item["closed_at"] >= keep_from:
            out.append(item)
    out += [{"root": entry["root"], "episode": entry["episode"], "opened_at": entry["first_crossed_at"],
             "closed_at": now_ms} for entry in closing.values()]
    out += [{"root": entry["root"], "episode": entry["episode"], "opened_at": now_ms, "closed_at": None}
            for entry in opened]
    return out


def _credits(state: dict, now_ms: int, cfg: dict) -> dict:
    """Per Codex home, from its samples of every file (the state's plus this cycle's), kept
    for 24 h plus one hour: the latest balance and weekly percent, the credits drawn over 24 h
    and the weekly percent's change over 24 h, whatever the trip window (the field names say 24 h)."""
    window_ms = CREDIT_WINDOW_MS
    keep_from = now_ms - window_ms - HOUR_MS
    samples = state.setdefault("samples", {})
    out = {}
    for home in sorted(samples):
        kept = [sample for sample in samples[home] if sample["at_ms"] >= keep_from]
        if not kept:
            del samples[home]
            continue
        samples[home] = kept
        balances = credits.merge(kept)
        weekly = credits.merge(kept, "weekly_used_percent")
        drawn = credits.drawn(balances, now_ms - window_ms, now_ms + 1)
        change = credits.weekly_change(weekly, now_ms - window_ms)
        out[home] = {"balance": balances[-1]["lo"] if balances else None,
                     "drawn_24h": drawn["value"],
                     "weekly_used_percent": weekly[-1]["hi"] if weekly else None,
                     "weekly_used_change_24h": change["value"],
                     "sampled_at": max(sample["at_ms"] for sample in kept),
                     "coverage": "unknown" if drawn["value"] is None else "ok",
                     "ambiguous": drawn["ambiguous"] or change["ambiguous"]}
    return out


def _place(state_dir: Path, harness: str, session: str) -> str | None:
    """The root session's cwd, else its project, from the read-only index; None when the index
    does not know the session (or does not exist yet: the alert then omits the place)."""
    if not (state_dir / "index.sqlite").is_file():
        return None
    conn = db.open_index_readonly(state_dir)
    try:
        row = conn.execute("SELECT cwd, project FROM sessions WHERE harness = ? AND session_id = ? "
                           "AND COALESCE(cwd, project) IS NOT NULL LIMIT 1", (harness, session)).fetchone()
    finally:
        conn.close()
    return None if row is None else row[0] or row[1]


def _number(value: float) -> str:
    return f"{value:g}"


def _episode_alert(entry: dict, place: str | None, home_credits: dict | None) -> tuple[str, str]:
    body = f"{entry['harness']} tree {entry['root_session'][:8]}"
    if place:
        body += f" ({place})"
    body += (f": {entry['value'] / 1e6:.0f}M tokens in {entry['window_hours']} h vs threshold {entry['threshold'] / 1e6:.0f}M "
             f"({entry['ratio']:.1f}x)")
    if home_credits is not None and home_credits["drawn_24h"] is not None:
        body += f"; credits drawn 24 h on {entry['codex_home']}: {_number(home_credits['drawn_24h'])}"
    if entry["harness"] == "codex":
        body += CODEX_HINT
    if not entry["root_resolved"]:
        body += UNRESOLVED_HINT
    return EPISODE_TITLE, body


def _baseline_alert(harness: str, given: dict, reason_code: str | None, baseline: dict, now_ms: int,
                    cfg: dict) -> tuple[str, str]:
    state = given["state"]
    if state == "missing":
        reason = "there is no spend baseline for it"
    elif state == "stale":
        days = (now_ms - baseline["computed_at"]) / DAY_MS
        reason = (f"spend baseline {baseline['id']} is {days:.1f} days old "
                  f"(limit {cfg['baseline_max_age_days']})")
    elif reason_code == "history":
        reason = f"spend baseline {baseline['id']} has under {cfg['history_days']} days of history"
    else:
        reason = (f"spend baseline {baseline['id']} has {given['trees']} trees "
                  f"(needs {cfg['min_trees']})")
    return (f"obs: spend baseline {state} for {harness}",
            f"{harness} spend is not evaluated: {reason}. Run `obs spend baseline`.")


def _starved_alert(item: dict) -> tuple[str, str]:
    return STARVED_TITLE, (f"{item['path']} in tree {item['root'] or 'unknown'} ({item['reason']}); "
                           "that tree's value stays a lower bound until the file is read.")


def _malformed_alert(home: str, items: list[dict]) -> tuple[str, str]:
    """One alert per Codex home: a Codex format change marks every active rollout at once."""
    lines = sum(item["lines"] for item in items)
    return MALFORMED_TITLE, (f"{home}: {len(items)} file(s), {lines} rate_limits line(s) of an "
                             f"unknown shape skipped (first {items[0]['path']}); credits for {home} "
                             "may miss those samples.")


def _unparsed_alert(home: str, items: list[dict]) -> tuple[str, str]:
    """One alert per Codex home: a Codex format change the parser rejects breaks every active
    rollout at once."""
    first = items[0]
    return UNPARSED_TITLE, (f"{home}: {len(items)} file(s) the parser cannot read (first "
                            f"{first['path']}: {first['error']}); their trees stay incomplete "
                            "and their values lower bounds until each file parses.")


def _by_home(items: list[dict]) -> list[tuple[str, list[dict]]]:
    """Coverage items grouped by `codex_home`, a null home under `UNNAMED_CODEX_HOME`."""
    grouped: dict[str, list[dict]] = {}
    for item in items:
        grouped.setdefault(item["codex_home"] or UNNAMED_CODEX_HOME, []).append(item)
    return sorted(grouped.items())


def _queue_alerts(state: dict, state_dir: Path, open_: dict, baseline: dict, reasons: dict,
                  coverage: dict, homes: dict, now_ms: int, cfg: dict) -> list[str]:
    """Queue each alert that is due and neither sent nor pending: an open episode above its
    threshold once while the episode is known (an adopted seeded episode below it stays quiet
    until it crosses; an unsent episode alert goes when its episode closes, and a sent mark
    when its history record does); a baseline state or a starved file once while that condition
    holds (a condition that ended is forgotten, so its return alerts again); a Codex home with
    files of skipped malformed rate lines, or with files the parser stopped on, likewise, files
    outside both homes under `UNNAMED_CODEX_HOME`."""
    alerted = state.setdefault("alerted", {})
    pending = state.setdefault("pending_alerts", {})
    errors = state.setdefault("notify_error", {})
    conditions = {}
    for harness, given in baseline["harnesses"].items():
        if given["state"] in ALERTING:
            conditions[f"baseline:{harness}:{given['state']}"] = _baseline_alert(
                harness, given, reasons.get(harness), baseline, now_ms, cfg)
    for item in coverage["files_starved"]:
        conditions[f"starved:{item['path']}"] = _starved_alert(item)
    for home, items in _by_home(coverage["files_malformed"]):
        conditions[f"malformed:{home}"] = _malformed_alert(home, items)
    for home, items in _by_home(coverage["files_unparsed"]):
        conditions[f"unparsed:{home}"] = _unparsed_alert(home, items)
    for key in [key for key in {**alerted, **pending} if not key.startswith("episode:")
                and key not in conditions]:
        alerted.pop(key, None)
        pending.pop(key, None)
    live = {f"episode:{entry['episode']}" for entry in open_.values()}
    dropped = sorted(key for key in pending if key.startswith("episode:") and key not in live)
    for key in dropped:
        del pending[key]
    for root in sorted(open_):
        entry = open_[root]
        key = f"episode:{entry['episode']}"
        # Every opened episode is above its threshold; an adopted seeded one alerts only when it is.
        if key not in alerted and key not in pending and entry["value"] > entry["threshold"]:
            place = _place(state_dir, entry["harness"], entry["root_session"])
            title, body = _episode_alert(entry, place, homes.get(entry["codex_home"]))
            pending[key] = {"title": title, "body": body}
    for key, (title, body) in conditions.items():
        if key not in alerted and key not in pending:
            pending[key] = {"title": title, "body": body}
    known = {f"episode:{item['episode']}" for item in state["history"]}
    known |= {f"episode:{entry['episode']}" for entry in open_.values()}
    # An episode's sent mark goes with its history record; unsent episode alerts went above.
    for key in [key for key in alerted if key.startswith("episode:") and key not in known]:
        del alerted[key]
    for key in [key for key in errors if key not in pending]:
        del errors[key]
    return dropped


def _send_alerts(state: dict, send, deadline: Deadline, now_ms: int) -> bool:
    """Send pending alerts, episodes first, each with `min(5, remaining - 0.5)` seconds while
    that is at least 1 s; record `alerted[key]` or `notify_error[key]`. True when that changed
    the state: a send succeeded, or one failed with an error other than the one recorded."""
    pending, alerted, errors = state["pending_alerts"], state["alerted"], state["notify_error"]
    order = sorted(enumerate(pending), key=lambda item: (not item[1].startswith("episode:"), item[0]))
    changed = False
    for _, key in order:
        timeout_s = min(ALERT_TIMEOUT_S, deadline.remaining() - ALERT_MARGIN_S)
        if timeout_s < ALERT_MIN_S:
            break
        error = send(pending[key]["title"], pending[key]["body"], timeout_s=timeout_s)
        if error is None:
            alerted[key] = now_ms
            del pending[key]
            errors.pop(key, None)
            changed = True
        elif errors.get(key) != error:
            errors[key] = error
            changed = True
    return changed


def _cycle(state_dir: Path, env, now_ms: int, cfg: dict, readers, send, deadline: Deadline,
           discovered: list[dict]) -> dict:
    state = _load_state(state_dir)
    for entry in state.get("files", {}).values():
        entry.setdefault("parse_error", None)
    state.setdefault("history", [])
    baseline, reasons = _baseline(state_dir, now_ms, cfg)
    thresholds = {harness: given["threshold"] for harness, given in baseline["harnesses"].items()
                  if given["state"] == "ok"}
    est_rates = {"codex": cfg["codex_s_per_mb"], "claude-code": cfg["claude_s_per_mb"]}
    unresolved = sorted({(entry["harness"], entry["root_session"])
                         for entry in state.get("open", {}).values() if not entry["root_resolved"]})
    sums, coverage, held, roots = cycle_measure(env, state, now_ms, cfg, deadline, readers, est_rates,
                                                index_dir=state_dir, discovered=discovered,
                                                unresolved=unresolved)
    window_ms = cfg["window_hours"] * HOUR_MS
    state["history"], adopted, seeded_closed = reconcile_seeded(
        state["history"], state.get("open", {}), sums, thresholds, now_ms, window_ms, held)
    adopted, state["history"], merged_closed = rekey(adopted, state["history"], sums, roots, now_ms)
    open_, opened, closed = episodes(adopted, sums, thresholds, now_ms, cfg["close_ratio"],
                                     window_ms=window_ms, held=held)
    state["open"] = open_
    state["history"] = _history(state["history"], opened, closed, now_ms)
    homes = _credits(state, now_ms, cfg)
    for entry in open_.values():
        if entry["measured_at"] == now_ms and entry["codex_home"] in homes:
            entry["credits_drawn_24h"] = homes[entry["codex_home"]]["drawn_24h"]
    dropped = _queue_alerts(state, state_dir, open_, baseline, reasons, coverage, homes, now_ms, cfg)
    unfinished = (coverage["files_unfinished"] or coverage["files_starved"]
                  or coverage["files_unparsed"] or coverage["trees_unfinished"])
    status = "partial" if unfinished else "ok"
    write_private(state_dir, signals.SIGNALS, signals.view(
        generated_at=now_ms, status=status, baseline=baseline, credits=homes, coverage=coverage,
        trees=[open_[root] for root in sorted(open_)], stale_after_ms=cfg["stale_ms"]))
    write_private(state_dir, signals.STATE, state)
    # The state is large (megabytes, every cycle): write it again only when alerts changed it.
    if _send_alerts(state, send, deadline, now_ms):
        write_private(state_dir, signals.STATE, state)
    return {"generated_at": now_ms, "status": status, "open": sorted(open_),
            "opened": [entry["episode"] for entry in opened],
            "closed": seeded_closed + merged_closed + [entry["episode"] for entry in closed],
            "coverage": coverage,
            "alerts_pending": sorted(state["pending_alerts"]), "alerts_dropped": dropped}


def run_cycle(state_dir: Path, env, now_ms: int, cfg: dict, *, readers, send=_alert.send,
              deadline: Deadline, discovered: list[dict]) -> dict:
    """One producer cycle under an exclusive non-blocking lock on `spend.lock`; raises Busy
    when another cycle holds it. An unreadable state or baseline raises ValueError before
    anything is written, so the published file visibly ages. `discovered` is the caller's one
    time-filtered store discovery, required."""
    if type(now_ms) is not int:
        raise ValueError("now_ms must be an integer")
    with _lock(state_dir):
        return _cycle(state_dir, env, now_ms, cfg, readers, send, deadline, discovered)


def reset_codex_files(state_dir: Path) -> int:
    """Under the producer lock, discard only the Codex files' incremental state."""
    with _lock(state_dir):
        state = _load_state(state_dir)
        files = state.get("files", {})
        remove = [path for path, entry in files.items() if entry.get("harness") == "codex"]
        for path in remove:
            del files[path]
        if remove:
            write_private(state_dir, signals.STATE, state)
        return len(remove)


@contextmanager
def _lock(state_dir):
    directory = state_directory(state_dir)
    try:
        lock = os.open(signals.LOCK, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise Busy("a spend cycle is already running") from error
        yield
    finally:
        os.close(lock)
