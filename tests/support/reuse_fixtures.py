"""A small index for the reuse store (spec §5.1): a Claude Code controller and the subagent
it dispatched, each in its own file, and a Codex session in a third; a task and its step
with windows and gates, and an unrelated task open beside them."""

import json

from support.dashboard_fixtures import add_call, add_event, add_file, add_session, add_task, add_turn, ms

BASE = ms(2026, 12, 1, 9)
NOW = ms(2026, 12, 1, 18)
CC, CX = "claude-code", "codex"
CTL, AGENT, X1 = "ctl", "agent-a", "x1"
P, T, U = "demo-a00001", "demo-a00002", "demo-b00001"     # T is P's step; U is unrelated
FILES = ((1, CC, CTL), (2, CC, AGENT), (3, CX, X1))         # file_id, harness, session
EVENTS = (  # task, minute, kind, session key, gate state
    (T, 5, "start", f"{CC}:{CTL}", None), (T, 6, "gate", None, "designed"),
    (T, 8, "gate", None, "implementing"), (U, 20, "start", f"{CC}:{CTL}", None),
    (T, 30, "park", f"{CC}:{CTL}", None), (U, 50, "park", f"{CC}:{CTL}", None),
    (U, 60, "resume", f"{CX}:{X1}", None), (U, 90, "park", f"{CX}:{X1}", None),
)
TURNS = (  # file_id, response, minute: r2 and a2 fall where T and U are both open
    (1, "r1", 7), (1, "r2", 25), (2, "a1", 15), (2, "a2", 26), (3, "x-r1", 70),
)
CALLS = (  # file_id, response, call id
    (1, "r1", "call-a"), (1, "r2", "k1"), (2, "a1", "k2"), (3, "x-r1", "xk1"),
)


def at(minute):
    return BASE + minute * 60_000


def session_of(file_id):
    return next((harness, sid) for fid, harness, sid in FILES if fid == file_id)


def build(conn):
    """The fixture's rows. Each file carries its own indexed_at_ms."""
    for file_id, harness, _sid in FILES:
        add_file(conn, file_id, harness)
        conn.execute("UPDATE files SET indexed_at_ms = ? WHERE file_id = ?", (at(100 + file_id), file_id))
    add_session(conn, 1, CC, CTL, "demo", at(0), at(120))
    add_session(conn, 2, CC, AGENT, "demo", at(10), at(40), parent=CTL, subagent=1)
    add_session(conn, 3, CX, X1, "demo", at(55), at(95))
    add_task(conn, P, "demo", process="planned")
    add_task(conn, T, "demo")
    add_task(conn, U, "demo")
    conn.execute("UPDATE task_records SET parent = ? WHERE task_id = ?", (P, T))
    conn.execute("UPDATE task_records SET child_count = 1 WHERE task_id = ?", (P,))
    notes = {}
    for task_id, minute, kind, key, state in EVENTS:
        notes[task_id] = notes.get(task_id, -1) + 1
        add_event(conn, task_id, notes[task_id], at(minute), kind, key=key, state=state)
    conn.execute("INSERT INTO dispatch_prompts VALUES (1, ?, ?, 'call-a', ?, ?, ?)",
                 (CC, CTL, AGENT, at(10), json.dumps([T])))
    for seq, (file_id, response, minute) in enumerate(TURNS, 1):
        harness, sid = session_of(file_id)
        add_turn(conn, file_id, harness, sid, response, seq, at(minute) + 30_000)
    for file_id, response, call in CALLS:
        harness, sid = session_of(file_id)
        add_call(conn, file_id, harness, sid, response, call, at(0) + 60_000)


def add_copy(conn, file_id, harness, sid, *, parent=None, subagent=0):
    """Another file holding session `sid`, with no rows of its own yet."""
    add_file(conn, file_id, harness)
    add_session(conn, file_id, harness, sid, "demo", at(0), at(120), parent=parent, subagent=subagent)
