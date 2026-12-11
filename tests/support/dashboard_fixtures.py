"""Named-column fixture rows for the dashboard tests: a schema addition elsewhere never
shifts them. Times are in TZ; NOW is 2026-09-26 18:00 there."""

import datetime
import json
import subprocess
import zoneinfo

from obs.index import db
from obs.evidence import authorship, followups
from obs.outcomes import derive
from support.outcome_credit import credit

TZ = zoneinfo.ZoneInfo("America/New_York")


def ms(year, month, day, hour=12, minute=0):
    return int(datetime.datetime(year, month, day, hour, minute, tzinfo=TZ).timestamp() * 1000)


NOW = ms(2026, 9, 26, 18)


def open_fixture(state_dir):
    return db.open_index(state_dir)


def _insert(conn, table, **columns):
    names = ", ".join(columns)
    marks = ", ".join("?" for _ in columns)
    conn.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", list(columns.values()))


def add_file(conn, file_id, harness, path=None, missing_since=None):
    _insert(conn, "files", file_id=file_id, harness=harness, path=path or f"/t/{file_id}.jsonl",
            inode=file_id, size=0, mtime_ms=0, byte_offset=0, indexed_at_ms=0,
            missing_since_ms=missing_since)


def add_session(conn, file_id, harness, sid, project, start, end, *, parent=None, subagent=0,
                superseded_by=None, interactive=None, model="m1", entrypoint="cli", waits="[]", cwd="/c",
                worktree=None, tasks_cmds="{}", **measures):
    _insert(conn, "sessions", file_id=file_id, harness=harness, session_id=sid, project=project,
            worktree=worktree, cwd=cwd, entrypoint=entrypoint, model_first=model,
            parent_session=parent, superseded_by=superseded_by, subagent=subagent,
            interactive=(0 if subagent else 1) if interactive is None else interactive,
            start_ms=start, end_ms=end,
            human_turns=measures.get("human_turns", 1), assistant_msgs=1, tool_calls=0,
            compactions=measures.get("compactions", 0),
            interruptions=measures.get("interruptions", 0),
            active_seconds=measures.get("active_seconds", 60.0),
            questions=measures.get("questions", 0),
            questions_with_rec=measures.get("questions_with_rec", 0),
            rec_accepted=measures.get("rec_accepted", 0), rec_free_text=0,
            tasks_cmds=tasks_cmds, commits=0, test_runs=0, waits=waits)


def add_turn(conn, file_id, harness, sid, response, seq, at, *, model="m1", context=1000,
             cached=0, write=0, output=100, effort=None):
    _insert(conn, "turns", file_id=file_id, harness=harness, session_id=sid,
            response_id=response, seq=seq, at_ms=at, model=model, context_tokens=context,
            cached_tokens=cached, cache_write_tokens=write, uncached_tokens=context - cached,
            output_tokens=output, thinking_tokens=0, after_compaction=0, output_text_bytes=0,
            prompt_bytes=0, native="{}", effort=effort)


def add_call(conn, file_id, harness, sid, response, call, at, tool="Bash", *, error=0,
             truncation="none"):
    _insert(conn, "tool_calls", file_id=file_id, harness=harness, session_id=sid,
            response_id=response, call_id=call, at_ms=at, tool=tool, input_bytes=10,
            result_bytes=10, is_error=error, interrupted=0, truncation=truncation)


def add_skill(conn, file_id, harness, sid, response, call, at, skill, kind="native"):
    _insert(conn, "skill_calls", file_id=file_id, harness=harness, session_id=sid,
            response_id=response, call_id=call, at_ms=at, skill=skill, kind=kind, source="tool")


def add_task(conn, task_id, project, status="doing", completed=None, title=None,
             process="direct"):
    _insert(conn, "task_records", project=project, task_id=task_id, status=status,
            title=title or task_id, process=process, completed_ms=completed, child_count=0,
            indexed_at_ms=0)


def add_event(conn, task_id, note, at, kind, key=None, state=None, detail=None):
    _insert(conn, "task_events", task_id=task_id, note_index=note, at_ms=at, kind=kind,
            session_key=key, state=state, detail=detail,
            evidence_class="observed" if kind in ("start", "resume", "park", "close") else "claimed")


def mixed(conn):
    """A Claude main session that began before the window, two subagents, a superseded copy
    holding one response and one call nobody else has, and a Codex session."""
    c = conn
    for file_id, harness in ((1, "claude-code"), (2, "claude-code"), (3, "claude-code"),
                             (4, "claude-code"), (5, "codex")):
        add_file(c, file_id, harness, missing_since=ms(2026, 9, 22) if file_id == 3 else None)
    waits = json.dumps([[ms(2026, 9, 20, 12), ms(2026, 9, 20, 12) + 700_000]])
    add_session(c, 1, "claude-code", "s1", "a", ms(2026, 8, 1), ms(2026, 9, 21, 1), waits=waits)
    add_session(c, 2, "claude-code", "s2", "a", ms(2026, 9, 20, 10), ms(2026, 9, 20, 11),
                parent="s1", subagent=1)
    add_session(c, 3, "claude-code", "s3", "a", ms(2026, 9, 20, 10), ms(2026, 9, 20, 11),
                parent="s1", subagent=1)
    add_session(c, 4, "claude-code", "s1c", "a", ms(2026, 9, 20, 9), ms(2026, 9, 20, 9, 30),
                superseded_by="s1")
    add_session(c, 5, "codex", "x1", "b", ms(2026, 9, 21, 9), ms(2026, 9, 21, 10), model="gpt")
    add_turn(c, 1, "claude-code", "s1", "r0", 1, ms(2026, 8, 1, 12))          # before the window
    add_turn(c, 1, "claude-code", "s1", "r1", 2, ms(2026, 9, 20, 9))
    add_turn(c, 4, "claude-code", "s1c", "r1", 1, ms(2026, 9, 20, 9))
    add_turn(c, 4, "claude-code", "s1c", "r9", 2, ms(2026, 9, 20, 9, 10))    # only the copy
    add_turn(c, 1, "claude-code", "s1", "r2", 3, ms(2026, 9, 20, 23, 30), model="m2")
    add_turn(c, 1, "claude-code", "s1", "r3", 4, ms(2026, 9, 21, 0, 30), model="m2")
    add_turn(c, 2, "claude-code", "s2", "r4", 1, ms(2026, 9, 20, 10, 5))
    add_turn(c, 3, "claude-code", "s3", "r5", 1, ms(2026, 9, 20, 10, 6))
    add_turn(c, 5, "codex", "x1", "x-r1", 1, ms(2026, 9, 21, 9, 5), model="gpt")
    add_call(c, 1, "claude-code", "s1", "r1", "k1", ms(2026, 9, 20, 9))
    add_call(c, 1, "claude-code", "s1", "r2", "k2", ms(2026, 9, 20, 23, 30), "Read", error=1,
             truncation=None)
    add_call(c, 2, "claude-code", "s2", "r4", "k3", ms(2026, 9, 20, 10, 5), truncation="persisted")
    add_call(c, 4, "claude-code", "s1c", "r9", "k9", ms(2026, 9, 20, 9, 10))
    add_call(c, 5, "codex", "x1", "x-r1", "xk1", ms(2026, 9, 21, 9, 5), "exec", error=1,
             truncation="dropped")
    add_skill(c, 2, "claude-code", "s2", "r4", "k3", ms(2026, 9, 20, 10, 5), "tasks")


def tasks_fixture(c):
    add_file(c, 1, "claude-code"); add_file(c, 2, "claude-code"); add_file(c, 3, "codex")
    add_session(c, 1, "claude-code", "s1", "a", ms(2026, 9, 20, 9), ms(2026, 9, 20, 11))
    add_session(c, 2, "claude-code", "s2", "a", ms(2026, 9, 20, 11), ms(2026, 9, 20, 12))
    add_session(c, 3, "codex", "x1", "b", ms(2026, 9, 21, 9), ms(2026, 9, 21, 10))
    add_turn(c, 1, "claude-code", "s1", "r1", 1, ms(2026, 9, 20, 9), context=1000)
    add_turn(c, 1, "claude-code", "s1", "r2", 2, ms(2026, 9, 20, 9, 5), context=1500)
    add_turn(c, 1, "claude-code", "s1", "r3", 3, ms(2026, 9, 20, 10, 10))
    add_turn(c, 2, "claude-code", "s2", "r4", 1, ms(2026, 9, 20, 11, 10))
    add_turn(c, 3, "codex", "x1", "x-r1", 1, ms(2026, 9, 21, 9, 5))
    for task_id in ("a-000001", "a-000002"):
        add_task(c, task_id, "a")
        add_event(c, task_id, 0, ms(2026, 9, 20, 10), "start", key="claude-code:s1")
    add_task(c, "a-000003", "a", status="done", completed=ms(2026, 9, 20, 12))
    add_event(c, "a-000003", 0, ms(2026, 9, 20, 11), "start", key="claude-code:s2")
    add_event(c, "a-000003", 1, ms(2026, 9, 20, 12), "close", key="claude-code:s2")
    add_task(c, "a-000004", "a")
    add_event(c, "a-000004", 0, ms(2026, 9, 22, 13), "start", key="claude-code:ghost")
    add_task(c, "a-000005", "a")
    add_event(c, "a-000005", 0, ms(2026, 9, 22, 14), "start")
    add_task(c, "a-000009", "a", status="done", completed=ms(2026, 7, 1))


def add_current_derivation(conn, *, at=0):
    versions = {"tasks": derive.TASKS_VERSION, "authorship": authorship.VERSION,
                "claims": authorship.CLAIMS_VERSION, "followup": followups.RUBRIC}
    conn.execute("INSERT OR IGNORE INTO outcome_derivations VALUES (?, ?, ?)",
                 (at, json.dumps(versions), "{}"))


def add_outcome_series(conn, task, authorship, verdicts, *, at=None):
    add_current_derivation(conn)
    _insert(conn, "task_records", project="demo", task_id=task, status="done", title=task,
            size="m", complexity="mid", process="planned", child_count=0, indexed_at_ms=0)
    _insert(conn, "outcome_series", task_id=task, artifact="spec", source="inferred",
            complete=1, reason=None, rounds=len(verdicts))
    start = at or ms(2026, 9, 20, 9)
    for seq, verdict in enumerate(verdicts):
        _insert(conn, "outcome_rounds", task_id=task, artifact="spec", seq=seq, n=seq + 1,
                at_ms=start + seq, verdict=verdict, rubric="p-scale",
                findings=json.dumps({"P1": 1} if verdict == "revise" else {}), evidence="inferred",
                recipient="k", locator=f"{task}#{seq}", authorship=authorship)


def add_outcome_task(conn, task, authorship, close, *, complete=1, reopens=0, dispositions=None):
    add_current_derivation(conn)
    _insert(conn, "task_records", project="demo", task_id=task, status="done", title=task, size="s",
            complexity="low", process="direct", child_count=0, indexed_at_ms=0)
    _insert(conn, "outcome_tasks", task_id=task, first_close_ms=close, window_complete=complete,
            reopens=reopens, reopens_excluded=0,
            dispositions=json.dumps(dispositions) if dispositions is not None else None,
            authorship=authorship, defects=0, changes=0, extensions=0)


def costed_fixture(conn):
    """Task claims, a gate, nonzero costs and outcome rows, so the cost-driven tables are not empty.
    Both outcome task units share project, size, complexity and process: the dashboard omits a
    comparison with fewer than two cells, and a stratum is project, size, complexity."""
    add_current_derivation(conn)
    tasks_fixture(conn)
    add_event(conn, "a-000003", 2, ms(2026, 9, 20, 11, 5), "gate", state="implementing")
    conn.execute("UPDATE task_records SET project = 'demo', size = 's', complexity = 'low', "
                 "process = 'direct' WHERE task_id = 'a-000003'")
    _insert(conn, "outcome_tasks", task_id="a-000003", first_close_ms=ms(2026, 9, 20, 12),
            window_complete=1, reopens=0, reopens_excluded=0, dispositions=None,
            authorship=credit("attributed", "claude-code"), defects=0, changes=0, extensions=0)
    add_outcome_task(conn, "demo-0000g2", credit("attributed", "codex"), ms(2026, 9, 20, 12))


def empty_resolve(argv, **kwargs):
    """An empty registry at the subprocess boundary; never inspect the live registry."""
    assert argv == ["tasks", "resolve", "--stdin"]
    results = [{"input":name, "kind":"prefix", "status":"unregistered", "prefix":name}
               for name in sorted(set(kwargs["input"].splitlines()))]
    return subprocess.CompletedProcess(argv,0,json.dumps({"results":results,"warnings":[]}),"")
