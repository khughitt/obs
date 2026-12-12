"""A small index for the reuse store (spec §5.1): a Claude Code controller and the subagent
it dispatched, each in its own file, and a Codex session in a third; a task and its step
with windows and gates, and an unrelated task open beside them.

SEQUENCES holds named change sequences (build, change the index, build warm) and `run` replays
one, comparing every build with a from-scratch freeze of the same index (spec §6 items 2 and
7); Task 7 replays the same sequences through the snapshot."""

import copy
import dataclasses
import json
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

from obs.index import db
from obs.views import apply, reuse
from support.dashboard_fixtures import add_call, add_event, add_file, add_session, add_task, add_turn, ms
from support.harness_metadata import DECLARATIONS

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


# ---- Change sequences (spec §6 item 7) ----

X, D = "demo-x00001", "demo-d00001"     # task records the sequences add
CTL_KEY = f"{CC}:{CTL}"


@dataclasses.dataclass(frozen=True)
class Step:
    """One change to the index, then a build. `mode` and `reason` are what the build must
    report. `only` = (session_id, window_session_key): every owner row the change alters (in
    a from-scratch resolution before and after it) has that session and window key, and there
    is at least one. `declarations` replaces the harness declarations from this build on."""
    label: str
    change: Callable = lambda conn: None
    mode: str = "warm"
    reason: str | None = None
    only: tuple | None = None
    declarations: dict | None = None


@dataclasses.dataclass(frozen=True)
class Sequence:
    """`rule`: the entry of reuse.RULES whose removal must fail the comparison (None: no rule
    is claimed). `prepare` runs on the fixture before the first build, which establishes the
    store."""
    rule: str | None
    steps: tuple
    prepare: Callable = lambda conn: None


def restamp(conn, file_id):
    """The file read again: a new indexed_at_ms."""
    conn.execute("UPDATE files SET indexed_at_ms = indexed_at_ms + 1000 WHERE file_id = ?", (file_id,))


def event(conn, task_id, minute, kind, key=None, state=None):
    """A task event after the task's last note."""
    note = conn.execute("SELECT COALESCE(MAX(note_index), -1) + 1 FROM task_events WHERE task_id = ?",
                        (task_id,)).fetchone()[0]
    add_event(conn, task_id, note, at(minute), kind, key=key, state=state)


def name_in_prompt(conn, *task_ids):
    conn.execute("UPDATE dispatch_prompts SET task_ids = ?", (json.dumps(list(task_ids)),))


def turn(conn, file_id, sid, response, minute, *, harness=CC, output=100):
    seq = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM turns WHERE file_id = ?", (file_id,)).fetchone()[0]
    add_turn(conn, file_id, harness, sid, response, seq, at(minute) + 30_000, output=output)


def _turns_appended(conn):
    turn(conn, 2, AGENT, "a3", 27)
    restamp(conn, 2)


def _rows_replaced(conn):
    conn.execute("DELETE FROM turns WHERE file_id = 2")
    turn(conn, 2, AGENT, "a1", 15, output=250)
    turn(conn, 2, AGENT, "a2", 26, output=250)
    restamp(conn, 2)


def _response_removed(conn):
    conn.execute("DELETE FROM turns WHERE file_id = 2 AND response_id = 'a2'")
    restamp(conn, 2)


def _two_copies_of_a5(conn):
    """a5's lowest copy is in file 4, which holds no session row for it, so a5 has no owner
    row; file 5 holds the subagent's session and another copy of a5."""
    add_file(conn, 4, CC)
    turn(conn, 4, AGENT, "a5", 16)
    add_copy(conn, 5, CC, AGENT, parent=CTL, subagent=1)
    turn(conn, 5, AGENT, "a5", 16)


def _file_gone(conn):
    conn.execute("DELETE FROM turns WHERE file_id = 4")
    conn.execute("DELETE FROM files WHERE file_id = 4")


def _copy_without_a_session_row(conn):
    """File 1 holds no session row for the subagent: its copy of a2 becomes the lowest one."""
    turn(conn, 1, AGENT, "a2", 26)
    restamp(conn, 1)


def _without_the_parent_session(conn):
    conn.execute("DELETE FROM sessions WHERE file_id = 1 AND session_id = ?", (CTL,))


def _parent_arrives(conn):
    add_session(conn, 1, CC, CTL, "demo", at(0), at(120))
    restamp(conn, 1)


def _not_a_subagent(conn):
    conn.execute("UPDATE sessions SET subagent = 0 WHERE session_id = ?", (AGENT,))


def _a_subagent(conn):
    # Post-processing rewrites the linkage without reading the file again
    conn.execute("UPDATE sessions SET subagent = 1 WHERE session_id = ?", (AGENT,))


def _parent_without_turns(conn):
    _without_the_parent_session(conn)
    conn.execute("DELETE FROM turns WHERE file_id = 1")


def _parent_copy_arrives(conn):
    add_copy(conn, 4, CC, CTL)


def _turn_after_parks(conn):
    turn(conn, 1, CTL, "r3", 52)


def _without_r2(conn):
    conn.execute("DELETE FROM turns WHERE file_id = 1 AND response_id = 'r2'")


def _record_x(conn):
    add_task(conn, X, "demo")
    conn.execute("UPDATE task_records SET parent = ? WHERE task_id = ?", (U, X))


def _record_d(conn):
    add_task(conn, D, "demo")
    name_in_prompt(conn, D)


def _prompts_unavailable():
    declarations = copy.deepcopy(DECLARATIONS)
    declarations[CC]["fields"]["calls[].prompt"]["provenance"] = []
    return declarations


SEQUENCES = {
    # File
    "file: turns appended": Sequence("file", (Step("a3 appended to the subagent's file", _turns_appended),)),
    "file: a file re-read with its rows replaced": Sequence("file", (
        Step("the subagent's turns replaced", _rows_replaced),)),
    "file: a response removed from a rewritten file": Sequence("file", (
        Step("a2 removed", _response_removed),)),
    "file: a file gone": Sequence("file", (Step("file 4 gone", _file_gone),), prepare=_two_copies_of_a5),
    "file: a row whose session id has no session row": Sequence("file", (
        Step("a2 copied into the controller's file", _copy_without_a_session_row),)),
    # Linkage
    "linkage: a subagent's parent arriving after the subagent": Sequence("linkage", (
        Step("the controller's session row arrives", _parent_arrives),), prepare=_without_the_parent_session),
    "linkage: a subagent flag changed": Sequence("linkage", (
        Step("agent-a becomes a subagent", _a_subagent),), prepare=_not_a_subagent),
    "linkage: a parent's copy changes, the child's does not": Sequence("linkage", (
        Step("a copy of the controller without turns arrives", _parent_copy_arrives, only=(AGENT, CTL_KEY)),),
        prepare=_parent_without_turns),
    # Windows
    "windows: a window opened": Sequence("windows", (
        Step("U resumes on the controller at 6", lambda c: event(c, U, 6, "resume", CTL_KEY)),)),
    "windows: a window closed": Sequence("windows", (
        Step("T parks at 24", lambda c: event(c, T, 24, "park", CTL_KEY)),)),
    "windows: a window continued": Sequence("windows", (
        Step("a note on U after its park", lambda c: event(c, U, 55, "note")),), prepare=_turn_after_parks),
    "windows: a window on the parent over the subagent's turns only": Sequence("windows", (
        Step("U resumes on the controller at 14", lambda c: event(c, U, 14, "resume", CTL_KEY),
             only=(AGENT, CTL_KEY)),)),
    # Ancestry
    "ancestry: a task reparented": Sequence("ancestry", (
        Step("T moves under U", lambda c: c.execute("UPDATE task_records SET parent = ? WHERE task_id = ?",
                                                    (U, T))),)),
    "ancestry: a task record added and removed": Sequence("ancestry", (
        Step("the named task's record arrives under U", _record_x),
        Step("the named task's record is removed",
             lambda c: c.execute("DELETE FROM task_records WHERE task_id = ?", (X,)))),
        prepare=lambda c: name_in_prompt(c, X)),
    "ancestry: a dispatch prompt naming a task whose ancestors changed": Sequence("ancestry", (
        Step("the named task moves under T", lambda c: c.execute(
            "UPDATE task_records SET parent = ? WHERE task_id = ?", (T, D))),), prepare=_record_d),
    # Stage intervals
    "stage_intervals: a stage gate added": Sequence("stage_intervals", (
        Step("a planned gate on T at 9", lambda c: event(c, T, 9, "gate", state="planned")),)),
    "stage_intervals: a gate on the task that owns inherited rows": Sequence("stage_intervals", (
        Step("a verified gate on T at 15", lambda c: event(c, T, 15, "gate", state="verified"),
             only=(AGENT, CTL_KEY)),), prepare=_without_r2),
    # Dispatch
    "dispatch: a dispatch row rewritten": Sequence("dispatch", (
        Step("the prompt names U", lambda c: name_in_prompt(c, U)),)),
    # Key
    "key: a changed key resolves everything": Sequence("key", (
        Step("dispatch prompts become unavailable", mode="from_scratch", reason="key_changed",
             declarations=_prompts_unavailable()),
        Step("nothing changes under the new key"))),
    "nothing changed": Sequence(None, (Step("nothing changes"),)),
}


# ---- Builds and their comparison ----

_TEMPLATE = {}


def fixture_index(state):
    """A writer on a new index at `state` holding build()'s rows: a copy of one index built per
    process, since creating the schema costs far more than copying its file."""
    if not _TEMPLATE:
        _TEMPLATE["dir"] = tempfile.TemporaryDirectory()
        template = Path(_TEMPLATE["dir"].name) / "obs"
        conn = db.open_index(template)
        try:
            build(conn)
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
        _TEMPLATE["index"] = (template / "index.sqlite").read_bytes()
    state.mkdir(mode=0o700, parents=True)
    with os.fdopen(os.open(state / "index.sqlite", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as index:
        index.write(_TEMPLATE["index"])
    return db.open_index(state)


def rows(conn, sql):
    """The rows of `sql` as a multiset: sorted, duplicates kept."""
    return sorted(conn.execute(sql).fetchall(), key=repr)


def columns(conn, table):
    return [d[0] for d in conn.execute(f"SELECT * FROM {table} LIMIT 0").description]


def reuse_build(state, declarations=DECLARATIONS):
    """A build as the dashboard reads it, with the store: its reuse report, turn_owners and
    the cost view of every task (any_status) at NOW."""
    conn = db.open_index_readonly(state)
    try:
        apply.apply_views(conn, now_ms=NOW, any_status=True, declarations=declarations)
        report = reuse.freeze(conn, state, NOW, declarations=declarations, store=state / reuse.STORE)
        return report, rows(conn, "SELECT * FROM turn_owners"), rows(conn, "SELECT * FROM cost")
    finally:
        conn.close()


def scratch_build(state, declarations=DECLARATIONS):
    """The same reads from a from-scratch freeze, without the store."""
    conn = db.open_index_readonly(state)
    try:
        apply.apply_views(conn, now_ms=NOW, any_status=True, declarations=declarations)
        apply.freeze_turn_owners(conn, declarations=declarations)
        return rows(conn, "SELECT * FROM turn_owners"), rows(conn, "SELECT * FROM cost"), (
            columns(conn, "turn_owners"), columns(conn, "cost"))
    finally:
        conn.close()


def differences(label, warm, scratch):
    """What a warm build's (owners, cost) holds that from scratch does not, and the reverse."""
    found = []
    for name, got, want in zip(("turn_owners", "cost"), warm, scratch):
        if got != want:
            extra = [row for row in got if row not in want]
            missing = [row for row in want if row not in got]
            found.append(f"{label}: {name} differs from scratch; extra {extra}, missing {missing}, "
                         f"{len(got)} rows against {len(want)}")
    return found


def assert_an_open_task_is_costed(test, cost, names):
    """The cost rows hold an open task with turns, so comparing them compares something."""
    status, turns = names.index("status"), names.index("turns")
    test.assertTrue([row for row in cost if row[status] not in ("done", "dropped") and row[turns] > 0],
                    f"no open task with turns among the cost rows: {cost}")


def assert_only(test, label, only, before, after, names):
    """Every owner row the step altered is of session only[0] on window key only[1]."""
    session, key = names.index("session_id"), names.index("window_session_key")
    changed = [row for row in before if row not in after] + [row for row in after if row not in before]
    test.assertTrue(changed, f"{label}: no owner row changed")
    test.assertEqual({(row[session], row[key]) for row in changed}, {only}, f"{label}: {changed}")


def run(test, sequence, *, without=None, after_build=None):
    """Replay `sequence` on a fresh index: the first build establishes the store, then each
    step changes the index and builds. Every build's report must name the mode (and reason)
    expected of it, asserted through `test`, so a fallback to from scratch cannot pass as a
    warm comparison. `without` leaves that rule out of reuse.RULES for the whole sequence: the
    key is unchanged, so the builds stay warm. `after_build(state, report)` runs after each
    build. Returns the differences between each build and a from-scratch freeze of the same
    index: [] when every build equals from scratch."""
    found = []
    with tempfile.TemporaryDirectory() as tmp, patch.dict(reuse.RULES):
        if without is not None:
            del reuse.RULES[without]
        state = Path(tmp) / "obs"
        writer = fixture_index(state)
        try:
            sequence.prepare(writer)
            declarations = DECLARATIONS
            steps = (Step("the first build", mode="from_scratch", reason="no_store"), *sequence.steps)
            before = None
            for step in steps:
                step.change(writer)
                if step.declarations is not None:
                    declarations = step.declarations
                report, *warm = reuse_build(state, declarations)
                owners, cost, (owner_names, cost_names) = scratch_build(state, declarations)
                test.assertEqual((report["mode"], report["reason"]), (step.mode, step.reason), step.label)
                assert_an_open_task_is_costed(test, cost, cost_names)
                if step.only is not None:
                    assert_only(test, step.label, step.only, before, owners, owner_names)
                found += differences(step.label, warm, (owners, cost))
                if after_build is not None:
                    after_build(state, report)
                before = owners
        finally:
            writer.close()
    return found
