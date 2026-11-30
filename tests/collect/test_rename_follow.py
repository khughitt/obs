"""Rename following, end to end: the real tasks binary renames and moves a
scratch project between two obs index runs; nothing in the index may split it."""
from support.hq_homes import hq_path
from support.harness_metadata import DECLARATIONS
import contextlib
import datetime
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from obs.drift import context_events
from obs.evidence import followups
from obs.index import db
from obs.collect import pipeline
from obs.harness import stores
from harness.test_claude import USAGE, agent_call, assistant, bash, rec, result


def sh(env, cwd, *argv):
    return subprocess.run(argv, cwd=cwd, env=env, check=True, text=True, capture_output=True).stdout


def write_session(store, sid, cwd, records):
    path = store / f"-{sid}" / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    # result() stores extra fields in toolUseResult; every transcript row needs its own identity.
    path.write_text("".join(json.dumps({**json.loads(line), "sessionId": sid, "cwd": cwd}) + "\n"
                            for line in records))
    return path


def iso(at, plus_seconds=0):
    """A note's `at` (ISO 8601) shifted, in the transcript's timestamp form."""
    moment = datetime.datetime.fromisoformat(at.replace("Z", "+00:00")) + datetime.timedelta(seconds=plus_seconds)
    return moment.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def note_at(env, cwd, task_id, text):
    notes = json.loads(sh(env, cwd, "tasks", "show", task_id))["task"]["notes"]
    return next(note["at"] for note in notes if note["text"].startswith(text))


def write_call(call_id, path, ts, sid, cwd):
    return assistant(f"req_{call_id}", [{"type": "tool_use", "id": call_id, "name": "Write",
                                         "input": {"file_path": path, "content": "x"}}],
                     USAGE, ts, sessionId=sid, cwd=cwd)


def scenario(old, new, scratch, outage=None):
    home, xdg_config, xdg_state = scratch / "home", scratch / "cfg", scratch / "xstate"
    for d in (home, xdg_config, xdg_state):
        d.mkdir(parents=True)
    env = {"PATH": hq_path(os.environ["PATH"]), "HOME": str(home), "XDG_CONFIG_HOME": str(xdg_config),
           "XDG_STATE_HOME": str(xdg_state), "OBS_CLAUDE_PROJECTS": str(scratch / "claude"),
           "OBS_CODEX_SESSIONS": str(scratch / "codex"), "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           # A scratch home has no USER and no commit yet; tasks needs an owner to start a task
           # (review: plan round 2, finding 1).
           "TASKS_OWNER": "fixture",
           "PYTHONPYCACHEPREFIX": os.environ.get("PYTHONPYCACHEPREFIX", str(scratch / "pycache")),
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    # Probe inside both scratch XDG homes; absence of the resolver is a hard failure.
    sh(env, scratch, "tasks", "resolve", "x")
    (scratch / "codex").mkdir()
    checkout, storage = scratch / "dropbox" / old, scratch / "work" / old / ".worktrees"
    checkout.mkdir(parents=True)
    storage.mkdir(parents=True)
    sh(env, checkout, "git", "init", "-q")
    (checkout / ".worktrees").symlink_to(storage)
    sh(env, checkout, "tasks", "init", "--prefix", old)
    closed = json.loads(sh(env, checkout, "tasks", "add", "closed one", "-p", "2"))["id"]
    # The closed task is worked by session s-main: tasks stamps its start and done notes
    # with that session, and the transcript's write falls between them, so the outcome
    # row credits s-main's write (review: plan round 1, finding 4).
    worker = {**env, "CLAUDE_CODE_SESSION_ID": "s-main"}
    sh(worker, checkout, "tasks", "start", closed)
    time.sleep(2)              # note times have one-second resolution; the write sits between
    sh(worker, checkout, "tasks", "done", closed, "landed")
    started, finished = note_at(env, checkout, closed, "started"), note_at(env, checkout, closed, "done")
    # A follow-up counts only when created strictly after the recorded close (outcomes
    # _apply_links: 0 < created - close). Wait until wall time passes the close's second
    # (review: plan round 2, finding 2).
    closed_at = datetime.datetime.fromisoformat(finished.replace("Z", "+00:00")).timestamp()
    while time.time() < closed_at + 1.0:
        time.sleep(0.1)
    follow = json.loads(sh(env, checkout, "tasks", "add", "follow-up", "-p", "2"))["id"]
    sh(env, checkout, "tasks", "note", follow, f"concerns: {closed} defect — it broke")
    opened = json.loads(sh(env, checkout, "tasks", "add", "open one", "-p", "2", "-b", f"Investigate {closed}"))["id"]
    (checkout / "AGENTS.md").write_text("instruction proof\n")
    sh(env, checkout, "git", "add", "-A")
    sh(env, checkout, "git", "commit", "-qm", "instruction proof")
    claude = scratch / "claude"
    main_cwd, wt_cwd = str(checkout), str(storage / "w1")
    write_session(claude, "s-main", main_cwd, [
        rec("user", iso(started, -5), sessionId="s-main", cwd=main_cwd, uuid="u1",
            message={"role": "user", "content": [{"type": "text", "text": "go"}]}),
        bash("c1", f"tasks start {closed}", iso(started), sessionId="s-main", cwd=main_cwd),
        result("c1", iso(started), sessionId="s-main", cwd=main_cwd),
        write_call("c3", f"{main_cwd}/src/a.py", iso(started, 1), "s-main", main_cwd),
        result("c3", iso(started, 1), sessionId="s-main", cwd=main_cwd),
        bash("c4", f"tasks done {closed} landed", iso(finished), sessionId="s-main", cwd=main_cwd),
        result("c4", iso(finished), sessionId="s-main", cwd=main_cwd),
        agent_call("c2", f"work on {opened}", iso(finished, 1), sessionId="s-main", cwd=main_cwd),
        result("c2", iso(finished, 2), agentId="a1b2c3"),
    ])
    write_session(claude, "s-wt", wt_cwd, [
        rec("user", "2026-10-07T09:10:00.000Z", sessionId="s-wt", cwd=wt_cwd, uuid="u2",
            message={"role": "user", "content": [{"type": "text", "text": "go"}]}),
        write_call("c5", f"{wt_cwd}/b.py", "2026-10-07T09:10:01.000Z", "s-wt", wt_cwd),
        result("c5", "2026-10-07T09:10:02.000Z", sessionId="s-wt", cwd=wt_cwd),
    ])
    state = scratch / "obs"
    state.mkdir(mode=0o700)
    followups.append_judgments(state, [{"followup": opened, "concerned": closed, "kind": "none",
                                        "rubric": followups.RUBRIC, "judge": "test"}])
    ledger = (state / followups.FILE).read_bytes()
    conn = db.open_index(state)
    conn.execute("INSERT INTO context_files (harness, project, scope, path, bytes, swept_at_ms, source) "
                 "VALUES ('codex', ?, 'project', ?, 18, 1, '')",
                 (old, str(checkout / "AGENTS.md")))
    conn.close()
    check = unittest.TestCase()
    def instruction_events():
        with patch.object(context_events, "INSTRUCTION_PROJECTS", (old,)):
            roots, diagnostics = context_events.instruction_roots(env, projects=(old,))
            conn = db.open_index_readonly(state)
            try:
                events, collected = context_events.collect(
                    conn, roots, datetime.date(2026, 1, 1), datetime.date(2027, 1, 1), env)
            finally:
                conn.close()
        check.assertEqual(diagnostics + collected, [])
        commits = [event for event in events if event["kind"] == "instruction_commit"]
        check.assertEqual(len(commits), 1)
        check.assertTrue(commits[0]["text"].endswith("instruction proof"))
        return commits
    before_commits = instruction_events()
    first_run = int(time.time() * 1000)
    before = observe(state, env, first_run)
    sh(env, checkout, "tasks", "rename", old, new)
    moved_checkout, moved_storage = scratch / "dropbox" / new, scratch / "work" / new / ".worktrees"
    shutil.move(str(checkout), str(moved_checkout))
    moved_storage.parent.mkdir(parents=True)
    shutil.move(str(storage), str(moved_storage))
    (moved_checkout / ".worktrees").unlink()
    (moved_checkout / ".worktrees").symlink_to(moved_storage)
    sh(env, moved_checkout, "tasks", "init", "--prefix", new, "--force")
    late_cwd = str(checkout)    # the old path, first indexed after the rename
    write_session(claude, "s-late", late_cwd, [
        rec("user", "2026-10-07T10:00:00.000Z", sessionId="s-late", cwd=late_cwd, uuid="u3",
            message={"role": "user", "content": [{"type": "text", "text": "go"}]}),
        write_call("c6", f"{late_cwd}/c.py", "2026-10-07T10:00:01.000Z", "s-late", late_cwd),
        result("c6", "2026-10-07T10:00:02.000Z", sessionId="s-late", cwd=late_cwd),
    ])
    failed = None
    if outage:
        real_tasks = shutil.which("tasks", path=env["PATH"])
        bin_dir = scratch / "bin"
        bin_dir.mkdir()
        wrapper = bin_dir / "tasks"
        wrapper.write_text("#!/usr/bin/python3\nimport os, sys\n"
                           "if os.environ.get('TASKS_OUTAGE') in sys.argv[1:]:\n"
                           "    print('controlled transient source outage', file=sys.stderr); sys.exit(1)\n"
                           f"os.execv({real_tasks!r}, [{real_tasks!r}, *sys.argv[1:]])\n")
        wrapper.chmod(0o755)
        broken_env = {**env, "PATH": str(bin_dir) + os.pathsep + env["PATH"], "TASKS_OUTAGE": outage}
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            failed = observe(state, broken_env, max(int(time.time() * 1000), first_run + 1), export=False)
        check.assertIn("tasks index failed", errors.getvalue())
        check.assertIn("controlled transient source outage", errors.getvalue())
        check.assertEqual(failed["outcomes"], before["outcomes"], "source outage must preserve outcome identity/counts/authorship")
        check.assertEqual(failed["tasks"], before["tasks"])
        check.assertEqual(failed["availability"], before["availability"])
        check.assertEqual(failed["stale"], before["stale"])
        check.assertEqual(failed["sessions"], {**before["sessions"], "s-late": (None, None)})
        check.assertGreater(failed["report"]["tasks"]["failed"], 0)
        check.assertEqual(failed["report"]["names"]["source"], "tasks")
        check.assertEqual(failed["report"]["outcomes"], {"skipped": "tasks unavailable"})
        check.assertEqual(failed["complete"], 0)
        cli = subprocess.run(["python3", str(Path(pipeline.__file__).resolve().parents[3] / "bin/obs"),
                              "--state-dir", str(state), "index", "--json"], env=broken_env,
                             text=True, capture_output=True)
        check.assertEqual(cli.returncode, 1, cli.stderr)
        check.assertEqual(json.loads(cli.stdout)["names"]["source"], "tasks")
        pretty = subprocess.run(["python3", str(Path(pipeline.__file__).resolve().parents[3] / "bin/obs"),
                                 "--state-dir", str(state), "index", "--pretty"], env=broken_env,
                                text=True, capture_output=True)
        check.assertEqual(pretty.returncode, 1)
        check.assertEqual(pretty.stdout, "")
        check.assertIn("tasks unavailable", pretty.stderr)
        check.assertNotIn("Traceback", pretty.stderr)
    # Drift must follow the recorded old instruction path before any new index/sweep.
    moved_commits = [instruction_events() for _ in range(2)]
    for commits in moved_commits:
        check.assertTrue(commits[0]["text"].startswith(old + " "))
        check.assertEqual(commits[0]["text"].split(" ", 1)[1], before_commits[0]["text"].split(" ", 1)[1])
    # index_runs keys on the run's start: the second run must start later (review: plan round 1, finding 4).
    after = observe(state, env, max(int(time.time() * 1000), first_run + 1))
    ids = {"closed": closed, "follow": follow, "open": opened}
    swap = lambda value: (value.replace(f"{old}-", f"{new}-").replace(f'"{old}"', f'"{new}"')
                          if isinstance(value, str) else value)
    check.assertEqual(before["sessions"], {"s-main": (old, "main"), "s-wt": (old, "w1")})
    check.assertEqual(after["sessions"], {"s-main": (new, "main"), "s-wt": (new, "w1"),
                                         "s-late": (new, "main")})
    check.assertTrue(all(missing is None for _, missing in before["availability"]), "pre-rename rows must really be live")
    check.assertEqual(before["tasks"], sorted((task_id, old) for task_id in ids.values()))
    check.assertEqual(after["tasks"], sorted((swap(task_id), new) for task_id in ids.values()))
    closed_before = next(row for row in before["outcomes"] if row[0] == closed)
    closed_after = next(row for row in after["outcomes"] if row[0] == swap(closed))
    check.assertEqual(closed_before[1], 1, "explicit concerns must be strictly after the close")
    check.assertEqual(closed_after[1], 1)
    check.assertEqual(json.loads(closed_before[4])["writes"]["authors"], ["claude-code:s-main"])
    check.assertEqual(after["outcomes"], [tuple(swap(v) for v in row) for row in before["outcomes"]])
    check.assertEqual(before["dispatch"], [(opened,)])
    check.assertEqual(after["dispatch"], [(swap(opened),)])
    check.assertTrue(before["stale"], "fixture must record old ids before their rewrite")
    check.assertFalse([v for row in after["stale"] for v in row
                       if isinstance(v, str) and v.startswith(f"{old}-")])
    for observation, f, c in ((before, opened, closed), (after, swap(opened), swap(closed))):
        check.assertEqual(observation["report"]["names"]["status"], "ok")
        # The explicit concerns pair is already excluded; the third task is genuinely inferred.
        check.assertEqual(observation["unjudged"], [{"followup": f, "concerned": c}])
        check.assertEqual(observation["candidates"]["candidates"], 0)
        check.assertEqual(observation["export"], b"")
    check.assertEqual((state / followups.FILE).read_bytes(), ledger, "judgment ledger is immutable")
    check.assertEqual(set(json.loads(ledger)), set(followups.FIELDS))
    joined = json.loads(sh(env, moved_checkout, "python3", str(Path(pipeline.__file__).resolve().parents[3] / "bin/obs"),
                           "--state-dir", str(state), "join", closed, "--worktree", str(moved_checkout)))
    check.assertEqual(joined["id"], swap(closed))
    with patch.object(context_events, "INSTRUCTION_PROJECTS", (old,)):
        drift_roots = [context_events.instruction_roots(env, projects=(old,)) for _ in range(2)]
    check.assertEqual(drift_roots, [({old: moved_checkout}, []), ({old: moved_checkout}, [])])
    check.assertEqual(instruction_events(), moved_commits[0])
    return {"before": before, "after": after, "ids": ids, "env": env, "state": state,
            "join": joined, "drift_roots": drift_roots, "ledger": ledger, "failed": failed,
            "instruction_before": before_commits, "instruction_moved": moved_commits}


def observe(state, env, now_ms, export=True):
    report = pipeline.run(state, env, list(stores.HARNESSES), None, False, now_ms, declarations=DECLARATIONS)
    conn = db.open_index_readonly(state)
    try:
        q = lambda sql: [tuple(r) for r in conn.execute(sql)]
        observed = {"report": report,
                "unjudged": followups.candidates(conn, []),
                "dispatch": q("SELECT j.value FROM dispatch_prompts, json_each(dispatch_prompts.task_ids) j"),
                "sessions": dict((r[0], r[1:]) for r in q("SELECT session_id, project, worktree FROM sessions")),
                "complete": q("SELECT complete FROM index_runs ORDER BY started_ms DESC LIMIT 1")[0][0],
                "availability": q("SELECT task_id, missing_since_ms FROM task_records ORDER BY task_id"),
                "tasks": sorted(q("SELECT task_id, project FROM task_records")),
                "outcomes": sorted(q("SELECT task_id, defects, changes, extensions, authorship FROM outcome_tasks")),
                "stale": q("SELECT task_id FROM task_commands UNION ALL SELECT mentioned FROM task_mentions "
                           "UNION ALL SELECT j.value FROM dispatch_prompts, json_each(dispatch_prompts.task_ids) j "
                           "UNION ALL SELECT json_extract(detail, '$.concerns') FROM task_events WHERE kind = 'concerns'")}
    finally:
        conn.close()
    if not export:
        return observed
    exported = state / f"candidates-{now_ms}.jsonl"
    observed["candidates"] = json.loads(sh(env, state, "python3", str(Path(pipeline.__file__).resolve().parents[3] / "bin/obs"),
                                           "--state-dir", str(state), "outcomes", "candidates", "--out", str(exported)))
    observed["export"] = exported.read_bytes()
    return observed


class RenameFollowTests(unittest.TestCase):
    def test_nothing_splits_across_a_rename(self):
        with tempfile.TemporaryDirectory() as tmp:
            scenario("old", "new", Path(tmp))

    def test_first_post_rename_listing_outage_preserves_the_valid_snapshot_then_recovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            scenario("prior", "current", Path(tmp), outage="list")

    def test_first_post_rename_show_outage_preserves_the_valid_snapshot_then_recovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            scenario("prior", "current", Path(tmp), outage="show")
