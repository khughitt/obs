"""`obs report hooks`: per hook command, the turn ends that ran it, how often it blocked
the stop, what the blocked turn did next, and what the reply-only rounds cost.

Main thread only: a turn end counts when its session row is not a subagent's. A block's
round runs from the blocked turn end to the session's next main-thread turn end; a human
turn before that ends the round open (no seconds). A round is `reply_only` with no tool
call, `park` or `done` when its only calls are `tasks park` or `tasks done`/`drop`,
`tools_then_park_or_done` when such a call comes with other calls, and `other_tools`
otherwise; a lifecycle call that failed is an other call. A round left open (a human turn
first, or no later turn end) is still classified and costed but adds no seconds. A reply-only round is followed by a child's completion notice when the first
notice after its closing turn end comes before the next human turn.
"""

import json

from obs.index import db
from obs.reports import interruptions

NOTICE = "user_injection:<task-notification>"
RESPONSES = ("reply_only", "park", "done", "other_tools", "tools_then_park_or_done")
OPEN = 1 << 62

TURN_ENDS = """
SELECT t.harness, t.session_id, t.turn_end_id, t.at_ms, t.blocked
FROM turn_ends_unique t JOIN sessions s
  ON s.file_id = t.file_id AND s.harness = t.harness AND s.session_id = t.session_id
WHERE s.subagent = 0 AND (:project IS NULL OR s.project = :project)
  AND (:harness IS NULL OR t.harness = :harness)
ORDER BY t.harness, t.session_id, t.at_ms, t.turn_end_id
"""
HOOK_RUNS = """
SELECT h.harness, h.turn_end_id, h.command, h.duration_ms, h.blocked
FROM hook_runs_unique h JOIN temp.hook_turn_ends t
  ON t.harness = h.harness AND t.turn_end_id = h.turn_end_id
ORDER BY h.harness, h.turn_end_id, h.seq
"""
ROUND_TURNS = """
SELECT b.harness, b.turn_end_id, COUNT(*), SUM(u.context_tokens), SUM(u.output_tokens)
FROM temp.hook_blocks b JOIN turns_unique u
  ON u.harness = b.harness AND u.session_id = b.session_id
 AND u.at_ms > b.start_ms AND u.at_ms <= b.end_ms
GROUP BY b.harness, b.turn_end_id
"""
# tool_calls has no session index: scan it once (CROSS JOIN fixes the order) against the
# indexed blocks. The base table, not tool_calls_unique: a call copied into a resumed file
# keeps its call_id, which DISTINCT collapses.
ROUND_CALLS = """
SELECT DISTINCT b.harness, b.turn_end_id, c.call_id
FROM tool_calls c CROSS JOIN temp.hook_blocks b
  ON b.harness = c.harness AND b.session_id = c.session_id
 AND c.at_ms > b.start_ms AND c.at_ms <= b.end_ms
"""
ROUND_LIFECYCLE = """
SELECT DISTINCT b.harness, b.turn_end_id, k.call_id, k.verb
FROM temp.hook_blocks b JOIN task_commands k
  ON k.harness = b.harness AND k.session_id = b.session_id
 AND k.at_ms > b.start_ms AND k.at_ms <= b.end_ms
WHERE k.verb IN ('park', 'done', 'drop') AND k.status != 'failed'
"""
SESSION_TOTALS = """
SELECT u.harness, u.session_id, COUNT(*), SUM(u.context_tokens), SUM(u.output_tokens)
FROM turns_unique u JOIN temp.hook_sessions s
  ON s.harness = u.harness AND s.session_id = u.session_id
WHERE (:since_ms IS NULL OR u.at_ms >= :since_ms) AND (:until_ms IS NULL OR u.at_ms < :until_ms)
GROUP BY u.harness, u.session_id
"""
NOTICES = """
SELECT DISTINCT i.harness, i.session_id, i.at_ms FROM injections i JOIN temp.hook_sessions s
  ON s.harness = i.harness AND s.session_id = i.session_id
WHERE i.kind = ?
"""
HUMAN_TURNS = """
SELECT x.harness, x.session_id, x.waits FROM sessions x JOIN temp.hook_sessions s
  ON s.harness = x.harness AND s.session_id = x.session_id
"""


def _quantile(values, q):
    """The value at rank floor(n*q) of the sorted values (the ops-552425 scripts' rule)."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * q))]


def _share(part, whole):
    return None if not whole else round(part / whole, 4)


def _first_after(times, after):
    return next((at for at in times if at > after), None)


def _temp(conn, name, columns, rows):
    conn.execute(f"DROP TABLE IF EXISTS temp.{name}")
    conn.execute(f"CREATE TEMP TABLE {name}({', '.join(columns)})")
    conn.executemany(f"INSERT INTO temp.{name} VALUES ({', '.join('?' * len(columns))})", rows)


def report(conn, project=None, harness=None, since_ms=None, until_ms=None, *, handoff=None):
    """The hooks report as a dict: one row per (harness, hook command), and the index's
    coverage of turn ends and child notices."""
    params = {"project": project, "harness": harness, "since_ms": since_ms, "until_ms": until_ms}
    turn_pause = interruptions.report(conn, project=project, harness=harness,
                                           since_ms=since_ms, until_ms=until_ms, handoff=handoff)
    if conn is None:
        return {"window": params, "turn_ends": 0, "hooks": [], "turn_pause": turn_pause,
                "coverage": {name: {"turn_ends_total": 0, "history_without_turn_ends": 0,
                                    "history_without_notices": 0}
                             for name in interruptions.HARNESS if harness is None or name == harness}}
    ends = conn.execute(TURN_ENDS, params).fetchall()
    in_window = [end for end in ends
                 if (since_ms is None or end[3] >= since_ms) and (until_ms is None or end[3] < until_ms)]
    _temp(conn, "hook_turn_ends", ("harness", "turn_end_id"), [(end[0], end[2]) for end in in_window])
    _temp(conn, "hook_sessions", ("harness", "session_id"),
          sorted({(end[0], end[1]) for end in in_window}))

    humans = {}
    for key_harness, session_id, waits in conn.execute(HUMAN_TURNS):
        humans.setdefault((key_harness, session_id), []).extend(at for _, at in json.loads(waits))
    for times in humans.values():
        times.sort()
    notices = {}
    for key_harness, session_id, at_ms in conn.execute(NOTICES, (NOTICE,)):
        notices.setdefault((key_harness, session_id), []).append(at_ms)
    for times in notices.values():
        times.sort()

    runs = conn.execute(HOOK_RUNS).fetchall()
    # A turn end is blocked when its summary lists errors or a hook run names the block.
    hook_blocked = {(run[0], run[1]) for run in runs if run[4]}

    # Each blocked turn end's round: to the next main-thread turn end, cut open by a human turn.
    rounds = {}
    for position, (key_harness, session_id, turn_end_id, at_ms, blocked) in enumerate(ends):
        if not (blocked or (key_harness, turn_end_id) in hook_blocked) \
                or (since_ms is not None and at_ms < since_ms) \
                or (until_ms is not None and at_ms >= until_ms):
            continue
        following = ends[position + 1] if position + 1 < len(ends) else None
        close = following[3] if following and following[:2] == (key_harness, session_id) else None
        human = _first_after(humans.get((key_harness, session_id), []), at_ms)
        if human is not None and (close is None or human < close):
            close = None
        end_ms = close if close is not None else human if human is not None else OPEN
        rounds[(key_harness, turn_end_id)] = {
            "session": (key_harness, session_id), "start_ms": at_ms, "end_ms": end_ms,
            "close_ms": close, "requests": 0, "input_tokens": 0, "output_tokens": 0,
            "calls": set(), "lifecycle": {}}
    _temp(conn, "hook_blocks", ("harness", "session_id", "turn_end_id", "start_ms", "end_ms"),
          [(key[0], value["session"][1], key[1], value["start_ms"], value["end_ms"])
           for key, value in rounds.items()])
    conn.execute("CREATE INDEX temp.hook_blocks_by_session ON hook_blocks(harness, session_id)")
    for key_harness, turn_end_id, requests, input_tokens, output_tokens in conn.execute(ROUND_TURNS):
        found = rounds[(key_harness, turn_end_id)]
        found.update(requests=requests, input_tokens=input_tokens, output_tokens=output_tokens)
    for key_harness, turn_end_id, call_id in conn.execute(ROUND_CALLS):
        rounds[(key_harness, turn_end_id)]["calls"].add(call_id)
    for key_harness, turn_end_id, call_id, verb in conn.execute(ROUND_LIFECYCLE):
        rounds[(key_harness, turn_end_id)]["lifecycle"].setdefault(call_id, set()).add(verb)
    for found in rounds.values():
        found["response"] = _response(found["calls"], found["lifecycle"])

    totals = {(key_harness, session_id): (requests, input_tokens, output_tokens)
              for key_harness, session_id, requests, input_tokens, output_tokens
              in conn.execute(SESSION_TOTALS, params)}

    hooks = {}
    for key_harness, turn_end_id, command, duration_ms, blocked in runs:
        hook = hooks.setdefault((key_harness, command), {
            "turn_ends": set(), "blocks": set(), "durations": [], "sessions": set()})
        hook["turn_ends"].add(turn_end_id)
        if blocked:
            hook["blocks"].add(turn_end_id)
        if duration_ms is not None:
            hook["durations"].append(duration_ms)
    session_of = {(end[0], end[2]): (end[0], end[1]) for end in in_window}
    for (key_harness, _), hook in hooks.items():
        hook["sessions"] = {session_of[(key_harness, turn_end_id)] for turn_end_id in hook["turn_ends"]}

    rows = [_row(key_harness, command, hook,
                 [rounds[(key_harness, turn_end_id)] for turn_end_id in sorted(hook["blocks"])],
                 totals, notices, humans)
            for (key_harness, command), hook in hooks.items()]
    rows.sort(key=lambda row: (-row["blocks"], -row["turn_ends"], row["harness"], row["command"] or ""))
    coverage = {}
    for key_harness in ([harness] if harness else ["claude-code", "codex"]):
        found = db.turn_end_coverage(conn, key_harness)
        found["history_without_notices"] = conn.execute(
            "SELECT COUNT(*) FROM files WHERE harness = ? AND indexed_schema < ? "
            "AND missing_since_ms IS NOT NULL", (key_harness, db.NOTICE_SCHEMA)).fetchone()[0]
        coverage[key_harness] = found
    return {"window": {"project": project, "harness": harness, "since_ms": since_ms,
                       "until_ms": until_ms},
            "turn_ends": len(in_window), "hooks": rows, "coverage": coverage, "turn_pause": turn_pause}


def _response(calls, lifecycle):
    if not calls:
        return "reply_only"
    others = calls - set(lifecycle)
    if not lifecycle:
        return "other_tools"
    if others:
        return "tools_then_park_or_done"
    verbs = set().union(*lifecycle.values())
    return "park" if "park" in verbs else "done"


def _row(harness, command, hook, blocks, totals, notices, humans):
    responses = {name: 0 for name in RESPONSES}
    for block in blocks:
        responses[block["response"]] += 1
    reply_only = [block for block in blocks if block["response"] == "reply_only"]
    seconds = [(block["close_ms"] - block["start_ms"]) / 1000
               for block in reply_only if block["close_ms"] is not None]
    waits = []
    for block in reply_only:
        if block["close_ms"] is None:
            continue
        notice = _first_after(notices.get(block["session"], []), block["close_ms"])
        human = _first_after(humans.get(block["session"], []), block["close_ms"])
        if notice is not None and (human is None or notice < human):
            waits.append((notice - block["close_ms"]) / 1000)
    session_totals = [totals.get(session, (0, 0, 0)) for session in hook["sessions"]]
    main = {name: sum(total[i] or 0 for total in session_totals)
            for i, name in enumerate(("requests", "input_tokens", "output_tokens"))}
    cost = {name: sum(block[name] for block in reply_only)
            for name in ("requests", "input_tokens", "output_tokens")}
    turn_ends, blocked = len(hook["turn_ends"]), len(hook["blocks"])
    return {
        "harness": harness, "command": command, "turn_ends": turn_ends, "blocks": blocked,
        "block_rate": _share(blocked, turn_ends),
        "duration_ms_median": _quantile(hook["durations"], 0.5),
        "duration_ms_p90": _quantile(hook["durations"], 0.9),
        "responses": responses,
        "reply_only_cost": {**cost, "seconds": round(sum(seconds), 1),
                            "seconds_median": _quantile(seconds, 0.5), "closed": len(seconds)},
        "main_thread": {"sessions": len(hook["sessions"]), **main},
        "reply_only_share": {name: _share(cost[name], main[name]) for name in cost},
        "reply_only_then_notice": len(waits),
        "notice_wait_seconds_median": _quantile(waits, 0.5),
    }


def _percent(value):
    return "-" if value is None else f"{value * 100:.1f}%"


def _tokens(value):
    for size, suffix in ((1_000_000, "M"), (1_000, "K")):
        if value >= size:
            return f"{value / size:.1f}{suffix}"
    return str(value)


def render(found):
    """A block of lines per hook command; JSON has every field."""
    lines = [f"hooks turn_ends={found['turn_ends']} " + " ".join(
        f"{harness}:history_without_turn_ends={counts['history_without_turn_ends']}"
        f"/history_without_notices={counts['history_without_notices']}"
        for harness, counts in found["coverage"].items())]
    for row in found["hooks"]:
        cost, share, main = row["reply_only_cost"], row["reply_only_share"], row["main_thread"]
        median, p90 = row["duration_ms_median"], row["duration_ms_p90"]
        lines += [
            f"{row['harness']} {row['command']}",
            f"  turn ends {row['turn_ends']}  blocks {row['blocks']} ({_percent(row['block_rate'])})"
            f"  duration median {'-' if median is None else median} ms"
            f"  p90 {'-' if p90 is None else p90} ms",
        ]
        if not row["blocks"]:
            continue
        responses = row["responses"]
        lines += [
            "  after a block: " + ", ".join(f"{name.replace('_', ' ')} {responses[name]}"
                                            for name in RESPONSES),
            f"  reply-only rounds: {cost['requests']} requests, {_tokens(cost['input_tokens'])} input"
            f" and {_tokens(cost['output_tokens'])} output tokens, {cost['seconds']} s to the next"
            f" turn end over {cost['closed']} closed rounds (median"
            f" {'-' if cost['seconds_median'] is None else cost['seconds_median']} s)",
            f"  share of main-thread totals in {main['sessions']} sessions: requests"
            f" {_percent(share['requests'])}, input {_percent(share['input_tokens'])},"
            f" output {_percent(share['output_tokens'])}",
            f"  reply-only rounds then a child's completion notice: {row['reply_only_then_notice']}"
            f" of {responses['reply_only']} (median wait"
            f" {'-' if row['notice_wait_seconds_median'] is None else row['notice_wait_seconds_median']} s)",
        ]
    if 'turn_pause' in found:
        lines.append(interruptions.render(found['turn_pause']))
    return "\n".join(lines)
