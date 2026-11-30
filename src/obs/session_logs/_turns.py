"""Turns, final messages and statuses for the session-logs reader.
Read-only: `turns` sets each record's `turn` in memory and never touches a file.

Boundaries are read from each record's role and its private `flags`, never from text. A
line is one native record: Claude Code writes one record per content block, and a record
with several blocks yields one object per block, all sharing the line and its flags.

- Claude Code files that hold any `turn_duration` use the marker rule; other Claude files
  (and SDK captures) use the derived rule.
- Codex turns run from `task_started` to `task_complete` or `turn_aborted`.
- Known copies (every copy kind but `ambiguous`) are skipped by turn detection: they never
  open, end or answer a turn, though a copy inside a turn's span carries the turn's ref.
  An `ambiguous` record takes part, and a turn holding one is `copy: ambiguous`
  with its final suppressed before the status is decided (R7).
"""
from dataclasses import dataclass, field

from obs.session_logs._lines import FileRead, ref

# `status_basis`: the turn rule that applied, then how the turn ended.
MARKER_TURN_DURATION = "marker:turn_duration"
MARKER_INTERRUPT = "marker:interrupt_marker"
MARKER_NO_END_MARKER = "marker:no_end_marker"
MARKER_EOF = "marker:no_end_marker_eof"
DERIVED_NEXT_INPUT = "derived:next_input"
DERIVED_INTERRUPT = "derived:interrupt_marker"
DERIVED_EOF = "derived:eof"
CODEX_TASK_COMPLETE = "codex:task_complete"
CODEX_TURN_ABORTED = "codex:turn_aborted"
CODEX_NEXT_TASK_STARTED = "codex:next_task_started"
CODEX_EOF = "codex:eof"
STATUS_BASES = frozenset({
    MARKER_TURN_DURATION, MARKER_INTERRUPT, MARKER_NO_END_MARKER, MARKER_EOF,
    DERIVED_NEXT_INPUT, DERIVED_INTERRUPT, DERIVED_EOF,
    CODEX_TASK_COMPLETE, CODEX_TURN_ABORTED, CODEX_NEXT_TASK_STARTED, CODEX_EOF,
})

# How a span ended, by rule.
_TURN_DURATION, _INTERRUPT, _NEXT_INPUT, _EOF = "turn_duration", "interrupt", "next_input", "eof"
_TASK_COMPLETE, _TURN_ABORTED, _NEXT_START = "task_complete", "turn_aborted", "next_task_started"
_BASES = {
    "marker": {_TURN_DURATION: MARKER_TURN_DURATION, _INTERRUPT: MARKER_INTERRUPT,
               _NEXT_INPUT: MARKER_NO_END_MARKER, _EOF: MARKER_EOF},
    "derived": {_INTERRUPT: DERIVED_INTERRUPT, _NEXT_INPUT: DERIVED_NEXT_INPUT, _EOF: DERIVED_EOF},
    "codex": {_TASK_COMPLETE: CODEX_TASK_COMPLETE, _TURN_ABORTED: CODEX_TURN_ABORTED,
              _NEXT_START: CODEX_NEXT_TASK_STARTED, _EOF: CODEX_EOF},
}

_RESPONSE_ROLES = frozenset({"assistant", "tool_call", "tool_output"})
_PROMPT_ROLES = frozenset({"human", "injected", "dispatch"})
_LOCAL = frozenset({"local_input", "local_output"})
# Claude line kinds.
_COPY, _INPUT, _META_INPUT, _INTERRUPT_LINE, _RESPONSE, _END_MARKER, _OTHER = (
    "copy", "input", "meta_input", "interrupt", "response", "end_marker", "other")


@dataclass
class _Line:
    number: int
    records: list[dict]  # every object of the line, copies included
    own: list[dict]      # the objects that are not known copies
    flags: frozenset     # the union of the own objects' flags

    def prompt(self) -> dict | None:
        """The object carrying the line's prompt role, if any."""
        return next((r for r in self.own if r["role"] in _PROMPT_ROLES), None)

    def responds(self) -> bool:
        return any(r["role"] in _RESPONSE_ROLES for r in self.own)


@dataclass
class _Span:
    lines: list[_Line] = field(default_factory=list)
    inputs: list[_Line] = field(default_factory=list)  # the opening inputs
    queued: list[_Line] = field(default_factory=list)  # in-turn queued human messages
    responded: bool = False
    end: str | None = None
    turn_id: str | None = None
    closing: dict | None = None  # Codex: the task_complete or turn_aborted record


def _known_copy(record: dict) -> bool:
    return "copy" in record and record["copy"] != "ambiguous"


def _lines(read: FileRead) -> list[_Line]:
    grouped: dict[int, list[dict]] = {}
    for record in read.records:
        grouped.setdefault(record["line"], []).append(record)
    out = []
    for number, records in grouped.items():
        own = [r for r in records if not _known_copy(r)]
        out.append(_Line(number, records, own, frozenset().union(*(r["flags"] for r in own))))
    return out


# ---------------------------------------------------------------------------------------
# Claude Code boundaries
# ---------------------------------------------------------------------------------------

def _claude_kind(line: _Line, marker: bool) -> str:
    """Turn input sort order. Input records: prompts that are neither only tool results nor a compact
    summary, and local commands. An `meta` prompt is an input only at a turn's opening
    under the marker rule, and never one under the derived rule."""
    if not line.own:
        return _COPY
    flags = line.flags
    if "interrupt_marker" in flags:
        return _INTERRUPT_LINE
    if ("prompt" in flags and "compaction_summary" not in flags) or flags & _LOCAL:
        if "meta" in flags:
            return _META_INPUT if marker else _OTHER
        return _INPUT
    if line.responds():
        return _RESPONSE
    if "turn_duration" in flags:
        return _END_MARKER
    return _OTHER


def _claude_spans(lines: list[_Line], marker: bool) -> list[_Span]:
    """Candidate turns in file order. Under the marker rule a span begins right after the
    previous end (or at the file's start); under the derived rule, at an input. After an
    interrupt marker, under both, the next span begins at an input. A response with no span
    open (no input recorded before it) opens one. Copies never begin a span."""
    spans: list[_Span] = []
    cur: _Span | None = None
    await_input = not marker

    def close(end: str) -> None:
        nonlocal cur
        cur.end = end
        spans.append(cur)
        cur = None

    for line in lines:
        kind = _claude_kind(line, marker)
        if cur is None:
            if kind == _INTERRUPT_LINE:  # a marker with nothing open ends nothing
                await_input = True
                continue
            opens = kind in (_INPUT, _META_INPUT, _RESPONSE) if await_input else kind != _COPY
            if not opens:
                continue
            cur, await_input = _Span(), not marker
        if kind == _INPUT and cur.responded:
            close(_NEXT_INPUT)
            cur = _Span()
        cur.lines.append(line)
        if kind == _INTERRUPT_LINE:
            close(_INTERRUPT)
            await_input = True
        elif kind in (_INPUT, _META_INPUT):
            if not cur.responded:
                cur.inputs.append(line)
        elif kind == _RESPONSE:
            cur.responded = True
        elif kind == _END_MARKER and marker:
            # Only the marker rule ends a span at a turn_duration (R33); one with no turn
            # open ends nothing.
            if cur.responded:
                close(_TURN_DURATION)
        elif kind == _OTHER and "queued" in line.flags \
                and any(r["role"] == "human" for r in line.own):
            cur.queued.append(line)
    if cur is not None:
        close(_EOF)
    return spans


# ---------------------------------------------------------------------------------------
# Codex boundaries
# ---------------------------------------------------------------------------------------

def _codex_spans(lines: list[_Line]) -> list[_Span]:
    """task_started to task_complete or turn_aborted of the same turn id (an end naming
    another turn ends nothing); a turn with no end ends where the next task_started begins,
    or at end of file. Inputs are the prompts before the turn's first assistant or tool
    record. Records outside every span belong to no turn."""
    spans: list[_Span] = []
    cur: _Span | None = None

    def close(end: str) -> None:
        nonlocal cur
        cur.end = end
        spans.append(cur)
        cur = None

    for line in lines:
        flags = line.flags
        if line.own and "task_started" in flags:
            if cur is not None:
                close(_NEXT_START)
            cur = _Span(turn_id=line.own[0].get("turn_id"))
            cur.lines.append(line)
            continue
        if cur is None:
            continue
        cur.lines.append(line)
        if not line.own:
            continue
        ending = flags & {"task_complete", "turn_aborted"}
        if ending:
            event = line.own[0]
            turn_id = event.get("turn_id")
            if cur.turn_id is None or turn_id is None or turn_id == cur.turn_id:
                cur.closing = event
                close(_TASK_COMPLETE if "task_complete" in ending else _TURN_ABORTED)
            continue
        if "prompt" in flags and line.prompt() is not None and not cur.responded:
            cur.inputs.append(line)
        elif line.responds():
            cur.responded = True
    if cur is not None:
        close(_EOF)
    return spans


# ---------------------------------------------------------------------------------------
# Triggers, finals and statuses
# ---------------------------------------------------------------------------------------

def _trigger(inputs: list[_Line]) -> tuple[_Line | None, int | None]:
    """The last human or dispatch input that is not a local command; else the last
    injected input that is not a local command's output; else the last local command
    record. Returns the line and the rule (1-3) that chose it."""
    def last(test) -> _Line | None:
        return next((line for line in reversed(inputs) if test(line, line.prompt())), None)
    rules = (
        lambda line, r: r is not None and r["role"] in ("human", "dispatch") and not line.flags & _LOCAL,
        lambda line, r: r is not None and r["role"] == "injected" and "local_output" not in line.flags,
        lambda line, r: bool(line.flags & _LOCAL),
    )
    for rank, test in enumerate(rules, start=1):
        found = last(test)
        if found is not None:
            return found, rank
    return None, None


def _is_turn(span: _Span, rank: int | None) -> bool:
    """A span without a response is a turn only
    when an interrupt marker ends it after an input, or when it ends the file and a person,
    a dispatch or an injection triggers it."""
    if span.responded:
        return True
    if not span.inputs:
        return False
    return span.end == _INTERRUPT or (span.end == _EOF and rank in (1, 2))


def _is_text(record: dict) -> bool:
    return record["role"] == "assistant" and not record.get("synthetic") \
        and record.get("readable_text") and isinstance(record.get("text"), str) \
        and record["text"] != "" and not record.get("encrypted")


@dataclass
class _Message:
    records: list[dict]
    stop_class: str | None
    synthetic: bool

    def texts(self) -> list[dict]:
        return [r for r in self.records if _is_text(r)]


def _claude_messages(own: list[dict]) -> list[_Message]:
    """Assistant records grouped by `message.id` (a record without one is its own message),
    in order of first appearance; a message's stop reason is its first recorded one."""
    groups: dict[object, list[dict]] = {}
    for r in own:
        if r["role"] in ("assistant", "tool_call"):
            key = r.get("message_id") or ("line", r["line"])
            groups.setdefault(key, []).append(r)
    return [_Message(records, next((r["stop_class"] for r in records if r.get("stop_class")), None),
                     any(r.get("synthetic") for r in records))
            for records in groups.values()]


def _final(records: list[dict], basis: str) -> dict:
    """A final message: its first text block's ref, its text blocks joined, its basis; and,
    privately, every text block it holds, which are therefore not commentary."""
    return {"ref": records[0]["ref"], "text": "\n".join(r["text"] for r in records), "basis": basis,
            "_refs": frozenset(r["ref"] for r in records)}


def _claude_outcome(span: _Span, own: list[dict], ambiguous: bool) -> tuple[str, dict | None]:
    """Check the Claude rows, first that applies, and the final when `completed`."""
    messages = [m for m in _claude_messages(own) if not m.synthetic]
    last = messages[-1] if messages else None
    final = None
    if last is not None and not ambiguous:
        if any(r.get("stop_class") for r in own if r["role"] in ("assistant", "tool_call")):
            if last.stop_class == "closing" and last.texts():
                final = _final(last.texts(), "stop_reason")
        elif last.texts() and not any(r["role"] == "tool_call" for r in last.records):
            final = _final(last.texts(), "position")
    if span.end == _INTERRUPT:
        return "interrupted", None
    if last is not None and any(r["role"] == "tool_call" and r.get("waits_for_user")
                                and r["call"].get("status") == "pending" for r in last.records):
        return "waiting", None
    if final is not None:
        return "completed", final
    if span.end != _EOF:
        return "no_final", None
    if last is not None and last.stop_class == "closing":  # its closing message ended it
        return "no_final", None
    return "incomplete", None


def _codex_outcome(span: _Span, own: list[dict], ambiguous: bool) -> tuple[str, dict | None, bool]:
    """Check the Codex rows, first that applies; `completed` and `no_final` need the turn's
    task_complete. Also whether the final message asks the user."""
    final, final_id = None, None
    if span.end == _TASK_COMPLETE and not ambiguous:
        messages: dict[int, list[dict]] = {}
        for r in own:
            if _is_text(r):
                messages.setdefault(r["line"], []).append(r)
        answers = [m for m in messages.values() if m[0].get("answer_phase") == "final"]
        expected = span.closing.get("turn_end_message")
        if answers:
            final, final_id = _final(answers[-1], "phase"), answers[-1][0].get("message_id")
        elif expected is not None:
            matching = [m for m in messages.values() if "\n".join(r["text"] for r in m) == expected]
            if matching:
                final = _final(matching[-1], "last_agent_message")
                final_id = matching[-1][0].get("message_id")
            else:
                final = {"ref": span.closing["ref"], "text": expected,
                         "basis": "last_agent_message_event", "_refs": frozenset()}
    asks = final_id is not None and any(
        "asks_user" in r["flags"] and r.get("message_id") == final_id
        for line in span.lines for r in line.records)
    calls = [r for r in own if r["role"] == "tool_call"]
    if span.end == _TURN_ABORTED:
        return "interrupted", None, False
    if calls and calls[-1].get("waits_for_user") \
            and calls[-1]["call"].get("status") == "pending":
        return "waiting", None, False
    if span.end == _TASK_COMPLETE:
        return ("completed", final, asks) if final is not None else ("no_final", None, False)
    return "incomplete", None, False


def _turn(read: FileRead, span: _Span, rule: str, trigger: _Line | None) -> dict:
    place = read.place
    if rule == "codex":
        first = span.lines[0]
    elif span.inputs:
        first = span.inputs[0]
    else:  # a trigger-less turn (R28): its first response line, never metadata (R33)
        first = next(line for line in span.lines if line.responds())
    own = [r for line in span.lines for r in line.own]
    ambiguous = any(r.get("copy") == "ambiguous" for r in own)
    out = {"type": "turn", "session": read.header.get("session"), "turn": ref(place, first.number)}
    if rule == "codex":
        out["turn_id"] = span.turn_id
    if ambiguous:
        out["copy"] = "ambiguous"
    inputs = sorted(span.inputs + span.queued, key=lambda line: line.number)
    out["inputs"] = [{"ref": ref(place, line.number), "role": line.prompt()["role"]} for line in inputs]
    if trigger is None:
        out["trigger"] = None
    else:
        chosen = trigger.prompt()
        out["trigger"] = {"ref": ref(place, trigger.number), "role": chosen["role"],
                          "origin_kind": chosen.get("origin_kind")}
    out["end"] = ref(place, span.lines[-1].number)
    if rule == "codex":
        status, final, asks = _codex_outcome(span, own, ambiguous)
    else:
        (status, final), asks = _claude_outcome(span, own, ambiguous), None
    out["status"] = status
    out["status_basis"] = _BASES[rule][span.end]
    if status == "interrupted" and span.closing is not None:
        out["abort_reason"] = span.closing.get("abort_reason")
    if rule == "codex":
        out["asks_user"] = asks
    texts = [r for r in own if _is_text(r)]
    if final is not None:
        out["final"] = {k: v for k, v in final.items() if k != "_refs"}
    else:
        out["last_assistant"] = texts[-1]["ref"] if texts else None
    # Final text, and a no-final turn's last assistant text, are never commentary.
    shown = final["_refs"] if final is not None else {out["last_assistant"]}
    out["commentary"] = [r["ref"] for r in texts if r["ref"] not in shown]
    models = []
    for r in own:
        model = r.get("model")
        if model and model.get("basis") == "runtime" and model["value"] not in models:
            models.append(model["value"])
    out["models"] = models
    out["calls"] = sum(1 for r in own if r["role"] == "tool_call")
    return out


def turns(read: FileRead) -> list[dict]:
    """The turn objects of one file, in file order. Sets each record's `turn` to its
    turn's ref and removes it from a record that falls in no turn."""
    harness = read.place.harness
    lines = _lines(read)
    if harness == "codex":
        rule, spans = "codex", _codex_spans(lines)
    elif harness == "claude-code":
        marker = read.header.get("markers") is True
        rule, spans = ("marker" if marker else "derived"), _claude_spans(lines, marker)
    else:
        raise ValueError(f"no turn rule for harness {harness!r}")
    for record in read.records:
        record.pop("turn", None)
    out = []
    for span in spans:
        trigger, rank = _trigger(span.inputs)
        if rule != "codex" and not _is_turn(span, rank):  # every Codex span is a turn
            continue
        turn = _turn(read, span, rule, trigger)
        for line in span.lines:
            for record in line.records:
                record["turn"] = turn["turn"]
        out.append(turn)
    return out
