"""A controller holding unrelated task windows at once and the subagents it dispatched
(docs/reports.md). Each phase opens its
windows on the controller key `claude-code:ctl` unless it names another key."""

import json
import re

from support.dashboard_fixtures import add_call, add_file, ms


def cte_names(sql):
    """CTE names declared in `sql`, whether plain, `MATERIALIZED` or `NOT MATERIALIZED`."""
    return re.findall(r"(\w+)(?:\([\w\s,]*\))?\s+AS\s+(?:(?:NOT\s+)?MATERIALIZED\s+)?\(", sql)


BASE = ms(2026, 9, 25, 9)
A, B, Z, C = "demo-aaaaaa", "demo-bbbbbb", "demo-999999", "demo-cccccc"
G, G1, G2 = "demo-111111", "demo-111112", "demo-111113"     # G1 and G2 are G's steps
CA, CB = "demo-ca0001", "demo-cb0001"
CTL = "claude-code:ctl"

SESSIONS = (  # file_id, harness, session, parent, subagent
    (20, "claude-code", "ctl", None, 0),
    (21, "claude-code", "agent-sa", "ctl", 1),     # prompt names A
    (22, "claude-code", "agent-sg1", "ctl", 1),    # prompt names G1
    (23, "claude-code", "agent-sab", "ctl", 1),    # prompt names A and B
    (24, "claude-code", "agent-sz", "ctl", 1),     # prompt names Z, which holds no window
    (25, "claude-code", "agent-se", "ctl", 1),     # prompt names no task
    (26, "claude-code", "agent-sn", "ctl", 1),     # no dispatch row
    (27, "claude-code", "agent-own", "ctl", 1),    # holds its own window on C
    (28, "claude-code", "agent-sd", "ctl", 1),     # holds its own windows on A and C; prompt names C
    (30, "codex", "cxr", None, 0),
    (31, "codex", "cxs", "cxr", 1),
)
DISPATCHES = (  # call, child, ids; all from the controller's file
    ("call-sa", "agent-sa", [A]), ("call-sg1", "agent-sg1", [G1]),
    ("call-sab", "agent-sab", [A, B]), ("call-sz", "agent-sz", [Z]),
    ("call-se", "agent-se", ["sha-abcdef"]),       # id-shaped, but not a task
    ("call-sd", "agent-sd", [C]),
)
EVENTS = (  # task, minute, kind, key
    # phase 1: A and B unrelated
    (A, 0, "start", CTL), (B, 1, "start", CTL), (A, 10, "park", CTL), (B, 10, "park", CTL),
    # phase 2: G then A
    (G, 20, "start", CTL), (A, 21, "resume", CTL), (G, 30, "park", CTL), (A, 30, "park", CTL),
    # phase 3: G1 then G resumed last
    (G1, 40, "start", CTL), (G, 41, "resume", CTL), (G1, 50, "park", CTL), (G, 50, "park", CTL),
    # phase 4: G then G1
    (G, 60, "resume", CTL), (G1, 61, "resume", CTL), (G, 70, "park", CTL), (G1, 70, "park", CTL),
    # phase 5: G1 and G2 together
    (G1, 80, "resume", CTL), (G2, 80, "start", CTL), (G1, 90, "park", CTL), (G2, 90, "park", CTL),
    # phase 6: A and B on the controller, C on the subagent's own key
    (A, 100, "resume", CTL), (B, 100, "resume", CTL), (C, 100, "start", "claude-code:agent-own"),
    (A, 110, "park", CTL), (B, 110, "park", CTL), (C, 110, "park", "claude-code:agent-own"),
    # phase 7: a Codex controller with CA and CB
    (CA, 120, "start", "codex:cxr"), (CB, 121, "start", "codex:cxr"),
    (CA, 130, "park", "codex:cxr"), (CB, 130, "park", "codex:cxr"),
    # phase 8: a subagent's own direct windows on A and C; its prompt must not narrow them
    (A, 140, "resume", "claude-code:agent-sd"), (C, 140, "resume", "claude-code:agent-sd"),
    (A, 150, "park", "claude-code:agent-sd"), (C, 150, "park", "claude-code:agent-sd"),
)
TURNS = (  # response, file_id, minute (+30 s); every turn bills 80 uncached + 10 output
    ("ctl-solo", 20, 0), ("sa-1", 21, 5), ("sab-1", 23, 5), ("sz-1", 24, 5), ("se-1", 25, 5),
    ("sn-1", 26, 5), ("ctl-1", 20, 5), ("sg1-2", 22, 25), ("sg1-3", 22, 45), ("ctl-4", 20, 65),
    ("ctl-5", 20, 85), ("own-6", 27, 105), ("cxs-7", 31, 125), ("sd-8", 28, 145),
)


def at(minute):
    return BASE + minute * 60_000


def build(conn):
    sessions = {file_id: (harness, sid) for file_id, harness, sid, _, _ in SESSIONS}
    for file_id, harness, sid, parent, subagent in SESSIONS:
        conn.execute("INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, byte_offset, "
                     "indexed_at_ms, missing_since_ms, usage_source, parser_state, partial_tail, "
                     "malformed_lines, indexed_schema, extractors) VALUES (?, ?, ?, ?, 1, 1, 1, 1, NULL, 'none', '{}', "
                     "0, 0, 13, '')", (file_id, harness, f"/concurrency-{file_id}", file_id))
        conn.execute("INSERT INTO sessions VALUES (?, ?, ?, 'demo', 'main', '/c', 'cli', 'm', "
                     "?, NULL, ?, 1, ?, ?, 1, 1, 0, 0, 0, 1.0, 0, 0, 0, 0, '{}', 0, 0, '[]', "
                     "NULL, NULL, NULL)", (file_id, harness, sid, parent, subagent, at(0), at(160)))
    for task_id in (A, B, G, G1, G2, Z, C, CA, CB):
        conn.execute("INSERT INTO task_records (project, task_id, status, title, child_count, "
                     "indexed_at_ms) VALUES ('demo', ?, 'done', ?, 0, 1)", (task_id, task_id))
    conn.execute("UPDATE task_records SET parent = ? WHERE task_id IN (?, ?)", (G, G1, G2))
    conn.execute("UPDATE task_records SET child_count = 2 WHERE task_id = ?", (G,))
    for call, child, ids in DISPATCHES:
        conn.execute("INSERT INTO dispatch_prompts VALUES (20, 'claude-code', 'ctl', ?, ?, ?, ?)",
                     (call, child, at(0), json.dumps(sorted(ids))))
    notes = {}
    for task_id, minute, kind, key in EVENTS:
        note = notes[task_id] = notes.get(task_id, -1) + 1
        conn.execute("INSERT INTO task_events VALUES (?, ?, ?, ?, ?, NULL, NULL, 'observed')",
                     (task_id, note, at(minute), kind, key))
    for response, file_id, minute in TURNS:
        harness, sid = sessions[file_id]
        conn.execute("INSERT INTO turns VALUES (?, ?, ?, ?, 1, ?, 'm', 100, 20, 5, 80, 10, 0, "
                     "NULL, 0, 10, 5, '{}', NULL)",
                     (file_id, harness, sid, response, at(minute) + 30_000))


def add_calls(conn):
    """Calls the cost view must count by response, not by time or copy: each turn has one
    call long before the windows and one after the reports' clock, beside calls that a
    duplicate copy, another harness, a null or unselected response must keep out of
    every task (obs-6a38e5's adversarial probe)."""
    for file_id, harness, sid, response in conn.execute(
            "SELECT file_id, harness, session_id, response_id FROM turns").fetchall():
        for suffix, minute in (("early", -90 * 24 * 60), ("late", 300)):
            add_call(conn, file_id, harness, sid, response, f"{response}-{suffix}", at(minute))
    add_file(conn, 99, "claude-code")
    add_call(conn, 99, "claude-code", "copy", "sa-1", "sa-1-early", at(5))    # a later copy
    add_call(conn, 30, "codex", "cxr", "sa-1", "sa-1-early", at(5))           # another harness
    add_call(conn, 20, "claude-code", "ctl", None, "null-call", at(5))
    add_call(conn, 20, "claude-code", "ctl", "unselected", "other-call", at(5))
    # the canonical (first-file) copy names an unselected response, a later copy sa-1
    add_call(conn, 20, "claude-code", "ctl", "unselected", "changed-response", at(5))
    add_call(conn, 99, "claude-code", "copy", "sa-1", "changed-response", at(5))
