"""The skeleton view of `show`: one step per human or dispatch input, assistant text and
tool call, injected context left out unless asked for. Each call carries its wall time
(its result's record time less its own) and its exit; each turn carries its span and the
token totals the index records for the responses inside that span.

What each value rests on is named beside it: `record_times` and `record` come from the
file as read; `index` comes from obs's index, which may lag the file (`partial`) or not
hold it at all (`not_indexed`). Read-only: it never writes to a store, to obs's state
directory or to a task record."""
from dataclasses import dataclass
from pathlib import Path
import sqlite3

from obs.index import db
from obs.session_logs._read import at_ms, cut_text

# Records that become steps; an assistant record only when it holds text that is not
# reasoning (the turn view shows reasoning).
INPUT_ROLES = frozenset({"human", "dispatch"})
REASONING = frozenset({"thinking", "redacted_thinking", "reasoning"})
TOKEN_COLUMNS = (("uncached", "uncached_tokens"), ("cached", "cached_tokens"),
                 ("cache_write", "cache_write_tokens"), ("output", "output_tokens"),
                 ("thinking", "thinking_tokens"))
UNUSABLE_INDEX = frozenset({"absent", "unsupported_schema", "unreadable"})


@dataclass
class FileFacts:
    """What the index records about one file: each call's error and interrupt flags, each
    call's commands' exit codes in command order, each response's time and usage, and
    whether the index has read the file up to the size shown."""
    calls: dict[str, dict]
    codes: dict[str, list]
    responses: list[dict]
    complete: bool


def read_facts(obs_state: Path, file_id: int, size: int) -> FileFacts:
    """One file's index facts, read in one snapshot. Raises ValueError or sqlite3.Error
    when the index cannot be read."""
    conn = db.open_index_readonly(Path(obs_state))
    try:
        conn.row_factory = sqlite3.Row
        with db.read_snapshot(conn):
            row = conn.execute("SELECT byte_offset FROM files WHERE file_id = ?",
                               (file_id,)).fetchone()
            calls = {r["call_id"]: {"is_error": bool(r["is_error"]),
                                    "interrupted": bool(r["interrupted"])}
                     for r in conn.execute("SELECT call_id, is_error, interrupted FROM tool_calls "
                                           "WHERE file_id = ?", (file_id,))}
            codes: dict[str, list] = {}
            for r in conn.execute(
                    "SELECT call_id, exit_code FROM tool_commands WHERE file_id = ? "
                    "AND call_id IS NOT NULL ORDER BY end_ms, command_id", (file_id,)):
                codes.setdefault(r["call_id"], []).append(r["exit_code"])
            responses = [dict(r) for r in conn.execute(
                "SELECT at_ms, context_tokens, cached_tokens, cache_write_tokens, "
                "uncached_tokens, output_tokens, thinking_tokens FROM turns WHERE file_id = ? "
                "ORDER BY at_ms, seq", (file_id,))]
    finally:
        conn.close()
    complete = row is not None and row["byte_offset"] >= size
    return FileFacts(calls, codes, responses, complete)


def is_step(record: dict, injected: bool) -> bool:
    role = record["role"]
    if role in INPUT_ROLES or role == "tool_call" or (injected and role == "injected"):
        return True
    text = record.get("text")
    return role == "assistant" and record.get("block_type") not in REASONING \
        and isinstance(text, str) and bool(text.strip())


def _exit(result: dict | None, call_id, facts: FileFacts | None) -> dict:
    """A call's exit: `no_result` when the file holds no result for it; otherwise `error`
    when any source says so, `interrupted` when the index says so, `ok` when a source says
    it succeeded, else `unknown`. `basis` lists the sources used; `codes` are the index's
    exit codes of the call's commands."""
    if result is None:
        return {"status": "no_result", "basis": []}
    status, basis, out = "unknown", [], {}
    flag = (result.get("call") or {}).get("is_error")
    if flag is not None:
        status = "error" if flag else "ok"
        basis.append("record")
    indexed = facts.calls.get(call_id) if facts is not None and call_id else None
    if indexed is not None:
        basis.append("index_call")
        if indexed["interrupted"]:
            status = "interrupted"
        elif indexed["is_error"]:
            status = "error"
        elif status == "unknown":
            status = "ok"
    codes = facts.codes.get(call_id) if facts is not None and call_id else None
    if codes:
        basis.append("index_commands")
        out["codes"] = codes
        if any(code not in (0, None) for code in codes) and status in ("ok", "unknown"):
            status = "error"
        elif status == "unknown" and all(code == 0 for code in codes):
            status = "ok"
    return {"status": status, "basis": basis, **out}


def step(record: dict, by_ref: dict[str, dict], facts: FileFacts | None,
         text_bytes: int) -> dict:
    """A record as a step: its ref, time, role and text cut to `text_bytes`; a call adds its
    tool, its result's ref, its wall time and its exit. A call's text is its command when the
    record names one, else the call as recorded."""
    out = {"type": "step", "ref": record["ref"], "at": record.get("at"), "role": record["role"]}
    if record.get("copy"):
        out["copy"] = record["copy"]
    call = record.get("call") or {}
    command = call.get("command") if record["role"] == "tool_call" else None
    out["text"] = command if isinstance(command, str) else record.get("text")
    cut_text(out, text_bytes)
    if record["role"] != "tool_call":
        return out
    peer = call.get("peer")
    result = by_ref.get(peer) if isinstance(peer, str) else None
    out["tool"] = call.get("tool")
    out["result"] = result["ref"] if result is not None else None
    start = at_ms(record.get("at"))
    end = at_ms(result.get("at")) if result is not None else None
    out["duration_ms"] = end - start if start is not None and end is not None else None
    out["duration_basis"] = "record_times" if out["duration_ms"] is not None else None
    out["exit"] = _exit(result, call.get("id"), facts)
    return out


def summary(records: list[dict], steps: list[dict], facts: FileFacts | None,
            unindexed: str) -> dict:
    """A turn's span (its first and last record times, copies left out), its calls by exit,
    and the token totals of the index's responses timed inside the span. Without facts the
    tokens are `{"state": unindexed}`."""
    times = sorted(t for t in (at_ms(r.get("at")) for r in records if not r.get("copy"))
                   if t is not None)
    first = next((r.get("at") for r in records if not r.get("copy")
                  and at_ms(r.get("at")) == times[0]), None) if times else None
    last = next((r.get("at") for r in reversed(records) if not r.get("copy")
                 and at_ms(r.get("at")) == times[-1]), None) if times else None
    span = {"start": first, "end": last, "wall_ms": times[-1] - times[0] if times else None}
    calls = [s for s in steps if s["role"] == "tool_call"]
    counts = {"count": len(calls)}
    for status in ("error", "interrupted", "no_result", "unknown"):
        counts[status] = sum(1 for s in calls if s["exit"]["status"] == status)
    if facts is None:
        tokens: dict = {"state": unindexed}
    else:
        inside = [r for r in facts.responses if times and times[0] <= r["at_ms"] <= times[-1]]
        tokens = {"state": "indexed" if facts.complete else "partial",
                  "basis": "index_responses_in_span", "responses": len(inside)}
        for name, column in TOKEN_COLUMNS:
            tokens[name] = sum(r[column] for r in inside)
        tokens["context_peak"] = max((r["context_tokens"] for r in inside), default=None)
    return {"span": span, "calls": counts, "tokens": tokens}
