import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from obs.observer.reconcile import (Busy, Deadline, consume_events, current_tasks, empty_state, read_view,
                       reconcile, relay_listing, task_detail, transcript_tail)
from obs.index import db
from obs.work import names
from obs.work.join import normalize_task


GENERATION = "00000000-0000-4000-8000-000000000001"


def task(task_id="demo-000001", session_key="codex:s", **extra):
    item = {"id": task_id, "open": True, "started": True, "started_at": 1000, "park": None,
            "session_key": session_key, "host": "host-a", "worktree": "/checkout",
            "evidence": ["claim:fixture"]}
    item.update(extra)
    return item


def agent(state="working", session="codex:s", updated_at=2000):
    handle = {"platform": "linux", "host": "host-a", "bootId": "boot-a",
              "pid": 42, "start": "1000"}
    harness, _, session_id = session.partition(":")
    return {"id": session, "harness": harness, "sessionId": session_id,
            "scope": "session", "process": handle, "cwd": "/checkout",
            "repoRoot": "/checkout", "remote": None, "projectKey": "/checkout",
            "project": "demo", "state": state, "updatedAt": updated_at}


def listing(agents=(), liveness=None, revision=2, generation=GENERATION):
    rows = {row["id"]: row for row in agents}
    if liveness is None:
        liveness = {key: {"status": "alive", "reason": "qualified"} for key in rows}
    snapshot = None if not rows and generation is None else {
        "schema": 1, "generation": generation, "revision": revision, "agents": rows}
    return {"snapshot": snapshot, "liveness": liveness}


def envelope(kind, session="codex:s", revision=2, reaped=(), generation=GENERATION,
             kind_type="event"):
    harness, _, session_id = session.partition(":")
    event = None
    if kind_type == "event":
        event = {"schema": 1, "kind": kind, "harness": harness, "nativeEvent": kind,
                 "agentId": session, "sessionId": session_id, "cwd": "/checkout",
                 "tool": {"name": "Bash"} if kind == "before-tool" else None}
    return {"schema": 1, "type": kind_type, "subscriber": "obs", "event": event,
            "registry": {"generation": generation, "revision": revision},
            "changed": True, "reaped": list(reaped)}


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state_dir = Path(tmp.name) / "obs"
        self.state_dir.mkdir(mode=0o700)
        self.reads = []

    def append(self, envelopes, start=2000, raw=()):
        """Append records the way the recorder does: one private 0600 file, one line each."""
        path = self.state_dir / "events.jsonl"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as handle:
            for offset, item in enumerate(envelopes):
                record = {"schema": 1, "received_at": start + offset, "envelope": item}
                handle.write(json.dumps(record, separators=(",", ":")) + "\n")
            for line in raw:
                handle.write(line)

    def sources(self, tasks, listing_value, tail=None, detail=None):
        table = {item["id"]: item for item in tasks}
        return {
            "relay": lambda: listing_value,
            "tasks": lambda: dict(table),
            "task_detail": detail or (lambda item: table.get(item["id"], item)),
            "transcript_tail": tail or (lambda item: self.reads.append(item["id"]) or []),
        }

    def test_working_task_never_opens_transcript(self):
        reads = []
        task = {"id": "demo-000001", "open": True, "started": True,
                "park": None, "session_key": "codex:s",
                "host": "host-a", "worktree": "/checkout", "evidence": ["claim:fixture"]}
        handle = {"platform": "linux", "host": "host-a", "bootId": "boot-a",
                  "pid": 42, "start": "1000"}
        agent = {"id": "codex:s", "harness": "codex", "sessionId": "s",
                 "scope": "session", "process": handle, "cwd": "/checkout",
                 "repoRoot": "/checkout", "remote": None, "projectKey": "/checkout",
                 "project": "demo", "state": "working", "updatedAt": 2000}
        listing = {"snapshot": {"schema": 1,
                    "generation": "00000000-0000-4000-8000-000000000001", "revision": 2,
                    "agents": {"codex:s": agent}},
                   "liveness": {"codex:s": {"status": "alive", "reason": "qualified"}}}
        sources = {"relay": lambda: listing, "tasks": lambda: {task["id"]: task},
                   "task_detail": lambda task: task,
                   "transcript_tail": lambda task: reads.append(task["id"]) or []}
        view = reconcile(self.state_dir, now=3000, sources=sources)
        self.assertEqual(reads, [])
        self.assertEqual(view["findings"], [])

    def test_stopped_task_reads_only_its_candidate_file(self):
        self.append([envelope("turn-end", revision=2)])
        other = task("demo-000002", session_key="codex:t", worktree="/other")
        rows = listing([agent("done"), agent("working", "codex:t")])
        view = reconcile(self.state_dir, now=3000,
                         sources=self.sources([task(), other], rows))
        self.assertEqual(self.reads, ["demo-000001"])
        kinds = [(row["task_id"], row["kind"]) for row in view["findings"]]
        self.assertEqual(kinds, [("demo-000001", "stalled")])
        finding = view["findings"][0]
        self.assertEqual(finding["session_key"], "codex:s")
        self.assertEqual(finding["owner"], "agent")
        self.assertIn("events:", " ".join(finding["evidence"]))
        self.assertIsNone(finding["resolved_at"])

    def run_view(self, tasks, rows, now=3000, **kw):
        return reconcile(self.state_dir, now=now, sources=self.sources(tasks, rows, **kw))

    def state(self):
        return json.loads((self.state_dir / "state.json").read_text())

    def test_child_wait_evidence_boundaries(self):
        parent = "claude-code:controller"
        item = normalize_task({"task": {
            "id": "demo-000001", "status": "doing", "notes": [{
                "at": "2026-09-24T13:07:16Z", "text": "started", "by": "child",
                "harness_session": parent,
                "harness_session_source": "CLAUDE_CODE_SESSION_ID",
            }],
        }}, {}, "claims:fixture")
        self.assertEqual(item["session_key"], parent)
        stopped = listing([agent("done", session=parent)])
        self.assertEqual(self.run_view([], stopped)["findings"], [])
        cases = [
            ("active parent masks unobserved child", item,
             listing([agent(session=parent)]), []),
            ("absence without terminal evidence", item, listing(), ["unknown"]),
            ("unresolved identity", {**item, "session_key": None}, stopped, ["unknown"]),
            ("qualified stop with outstanding work", item, stopped, ["stalled"]),
            ("agent park is continuation", {**item, "park": {
                "waiting_on": "agent", "reason": "session", "at": 2500,
                "next_step": "Continue after the result",
            }}, stopped, []),
        ]
        for label, candidate, rows, expected in cases:
            with self.subTest(label=label):
                view = self.run_view([candidate], rows)
                self.assertEqual([f["kind"] for f in view["findings"]], expected)

        # The process is real; its independently joined relay row is a synthetic control.
        env = {"PATH": os.defpath, "HOME": str(self.state_dir)}
        with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                              env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as child:
            try:
                self.assertIsNone(child.poll())
                key = "claude-code:separate-child"
                rows = listing([agent(session=key)], liveness={key: {
                    "status": "alive" if child.poll() is None else "dead",
                    "reason": "fixture process poll",
                }})
                self.assertEqual(rows["liveness"][key]["status"], "alive")
                view = self.run_view([task(session_key=key)], rows)
                self.assertEqual(view["findings"], [])
            finally:
                child.terminate()
                child.wait(timeout=5)

    def test_session_end_without_row_is_stalled(self):
        self.append([envelope("prompt", revision=1), envelope("session-end", revision=2)])
        view = self.run_view([task()], listing(generation=None))
        finding = view["findings"][0]
        self.assertEqual(finding["kind"], "stalled")
        self.assertEqual(finding["origin"], "events:" + str(len(json.dumps(
            {"schema": 1, "received_at": 2000, "envelope": envelope("prompt", revision=1)},
            separators=(",", ":")) + "\n")))
        self.assertEqual(self.reads, ["demo-000001"])

    def test_reaped_session_is_dead_and_stalled(self):
        self.append([envelope(None, kind_type="reconcile", revision=3, reaped=["codex:s"])])
        view = self.run_view([task()], listing(generation=None))
        self.assertEqual([f["kind"] for f in view["findings"]], ["stalled"])
        self.assertEqual(view["findings"][0]["origin"], "events:0")

    def test_absence_without_terminal_evidence_is_unknown(self):
        view = self.run_view([task()], listing(generation=None))
        finding = view["findings"][0]
        self.assertEqual((finding["kind"], finding["owner"], finding["next_action"]),
                         ("unknown", None, None))
        self.assertEqual(self.reads, [])
        self.assertTrue(view["coverage"]["cold_start"])

    def test_transient_done_is_kept_as_resolved_history(self):
        self.append([envelope("turn-end", revision=2), envelope("prompt", revision=3)])
        view = self.run_view([task()], listing([agent("working", updated_at=2001)]))
        self.assertEqual(view["findings"], [])
        self.assertEqual([(r["kind"], r["first_seen"], r["resolved_at"]) for r in view["resolved"]],
                         [("stalled", 2000, 2001)])
        self.assertEqual(self.reads, [])

    def test_stop_under_an_agent_park_is_not_historical_violation(self):
        # park (1500) -> turn-end (2000) -> resume (2500) -> prompt (2600): the stop was declared.
        history = [{"task_id": "demo-000001", "session_key": "codex:s", "at": 1500,
                    "action": "park", "source": "task:demo-000001:note:0", "ambiguous": False,
                    "waiting_on": "agent", "reason": "session", "next_step": "later"},
                   {"task_id": "demo-000001", "session_key": "codex:s", "at": 2500,
                    "action": "resume", "source": "task:demo-000001:note:1", "ambiguous": False}]
        self.append([envelope("turn-end", revision=2)], start=2000)
        self.append([envelope("prompt", revision=3)], start=2600)
        view = self.run_view([task(associations=history)], listing([agent("working", updated_at=2600)]))
        self.assertEqual((view["findings"], view["resolved"]), ([], []))
        # Without the park the same stop is a resolved violation.
        self.append([envelope("turn-end", revision=4)], start=2700)
        self.append([envelope("prompt", revision=5)], start=2800)
        view = self.run_view([task(associations=history)], listing([agent("working", updated_at=2800)]),
                             now=4000)
        self.assertEqual([(r["first_seen"], r["resolved_at"]) for r in view["resolved"]], [(2700, 2800)])

    def test_resumed_and_closed_work_resolve_findings(self):
        self.append([envelope("turn-end", revision=2)])
        first = self.run_view([task()], listing([agent("done")]))
        episode = first["findings"][0]["id"]
        second = self.run_view([task()], listing([agent("working", updated_at=3500)]), now=4000)
        self.assertEqual(second["findings"], [])
        self.assertEqual([r["id"] for r in second["resolved"]], [episode])
        self.assertEqual(second["resolved"][0]["resolved_at"], 4000)
        # Closing the task after a stop clears the finding and drops the association.
        self.append([envelope("turn-end", revision=4)], start=4500)
        stalled = self.run_view([task()], listing([agent("done", updated_at=4500)]), now=5000)
        self.assertEqual([f["kind"] for f in stalled["findings"]], ["stalled"])
        closed = self.run_view([task(open=False, started=False)], listing([agent("done", updated_at=4500)]),
                               now=6000)
        self.assertEqual(closed["findings"], [])
        self.assertEqual(self.state()["associations"], {})

    def test_stop_then_immediate_park_publishes_the_park_not_a_stall(self):
        # The recheck sees the park the tasks CLI wrote moments after the turn ended.
        self.append([envelope("turn-end", revision=2)])
        parked = task(park={"waiting_on": "user", "reason": "review", "next_step": "inspect the diff",
                            "at": 2500},
                      evidence=["claims:store:parks.demo-000001"])
        calls = []

        def detail(item):
            calls.append(item["id"])
            return task() if len(calls) == 1 else parked
        view = self.run_view([task()], listing([agent("done")]), detail=detail)
        self.assertEqual(calls, ["demo-000001", "demo-000001"])
        finding = view["findings"][0]
        self.assertEqual((finding["kind"], finding["wait"], finding["owner"], finding["next_action"]),
                         ("user-wait", "declared", "user", "inspect the diff"))
        self.assertEqual(finding["origin"], "claims:store:parks.demo-000001:2500")
        self.assertEqual(self.reads, [])

    def test_declared_user_wait_publishes_immediately(self):
        parked = task(park={"waiting_on": "user", "reason": None, "next_step": "answer", "at": 2500})
        view = self.run_view([parked], listing([agent("working")]))
        finding = view["findings"][0]
        self.assertEqual((finding["kind"], finding["evidence_class"], finding["first_seen"]),
                         ("user-wait", "observed", 2500))

    def test_agent_park_and_long_healthy_tool_produce_nothing(self):
        self.append([envelope("before-tool", revision=2)])
        continuing = task("demo-000002", session_key="codex:t",
                          park={"waiting_on": "agent", "reason": "session", "next_step": "go on"})
        view = self.run_view([task(), continuing], listing([agent("working", updated_at=1000)]),
                             now=3_600_000)
        self.assertEqual(view["findings"], [])

    def test_harness_wait_persists_before_publication_and_ignores_heartbeats(self):
        self.append([envelope("needs-input", revision=2)])
        rows = listing([agent("needs-input", updated_at=2000)])
        early = self.run_view([task()], rows, now=30_000)
        self.assertEqual(early["findings"], [])
        # A repeated needs-input event bumps the row but not the episode's start.
        self.append([envelope("needs-input", revision=3)], start=50_000)
        late = self.run_view([task()], listing([agent("needs-input", updated_at=50_000)]), now=70_000)
        finding = late["findings"][0]
        self.assertEqual((finding["kind"], finding["wait"], finding["first_seen"]),
                         ("user-wait", "harness", 2000))
        self.assertEqual(finding["next_action"], "answer the harness needs-input")
        again = self.run_view([task()], listing([agent("needs-input", updated_at=50_000)]), now=80_000)
        self.assertEqual(again["findings"][0]["id"], finding["id"])
        self.assertEqual(again["findings"][0]["last_seen"], 80_000)

    def test_stalled_episode_identity_is_stable_across_runs(self):
        self.append([envelope("turn-end", revision=2)])
        first = self.run_view([task()], listing([agent("done")]))
        second = self.run_view([task()], listing([agent("done", updated_at=2000)]), now=9000)
        self.assertEqual(first["findings"][0]["id"], second["findings"][0]["id"])
        self.assertEqual((second["findings"][0]["first_seen"], second["findings"][0]["last_seen"]),
                         (2000, 9000))
        self.assertEqual(len(second["findings"]), 1)

    def test_generation_change_is_a_coverage_change(self):
        self.append([envelope("prompt", revision=1)])
        self.run_view([task()], listing([agent("working")]))
        fresh = "00000000-0000-4000-8000-000000000002"
        view = self.run_view([task()], listing([], generation=fresh, revision=1), now=4000)
        self.assertIn("generation_reset", [d["kind"] for d in view["diagnostics"]])
        self.assertEqual(view["coverage"]["generation_resets"], 1)
        self.assertEqual(view["coverage"]["coverage_lost_sessions"], 1)
        self.assertEqual(view["findings"][0]["kind"], "unknown")

    def test_stale_revision_does_not_regress_state(self):
        state = empty_state()
        records = [envelope("prompt", revision=3), envelope("turn-end", revision=2)]
        self.append(records)
        diagnostics = []
        consume_events(self.state_dir, state, diagnostics)
        self.assertEqual(state["sessions"]["codex:s"]["state"], "working")
        self.assertEqual(diagnostics, [])

    def test_malformed_and_partial_lines_are_reported_with_offsets(self):
        good = json.dumps({"schema": 1, "received_at": 2000, "envelope": envelope("prompt", revision=1)},
                          separators=(",", ":")) + "\n"
        self.append([], raw=[good, "{not json\n", good, '{"schema":1,"received_at":2'])
        view = self.run_view([task()], listing([agent("working")]))
        kinds = {d["kind"]: d for d in view["diagnostics"]}
        self.assertEqual(kinds["malformed_event"]["offset"], len(good))
        self.assertEqual(kinds["malformed_event"]["length"], len("{not json\n"))
        self.assertEqual(kinds["partial_event"]["offset"], 2 * len(good) + len("{not json\n"))
        self.assertFalse(view["complete"])
        self.assertEqual(self.state()["cursor"]["offset"], kinds["partial_event"]["offset"])
        # A later append finishes the partial line; the whole lost line is reported once.
        self.append([], raw=['000,"envelope":garbage}\n'])
        view = self.run_view([task()], listing([agent("working")]), now=4000)
        malformed = [d for d in view["diagnostics"] if d["kind"] == "malformed_event"]
        self.assertEqual(malformed[0]["offset"], kinds["partial_event"]["offset"])
        self.assertEqual(malformed[0]["length"], len('{"schema":1,"received_at":2000,"envelope":garbage}\n'))
        self.assertTrue(view["complete"])

    def test_event_budget_leaves_a_visible_backlog(self):
        big = [envelope("prompt", revision=index) for index in range(1, 4000)]
        self.append(big)
        view = self.run_view([task()], listing([agent("working")]))
        backlog = [d for d in view["diagnostics"] if d["kind"] == "event_backlog"]
        self.assertEqual(len(backlog), 1)
        self.assertGreater(backlog[0]["bytes"], 0)
        self.assertFalse(view["complete"])
        self.assertLessEqual(self.state()["cursor"]["offset"], 1024 * 1024)

    def test_deadline_stops_processing_and_marks_incomplete(self):
        # The budget starts at 0, the first candidate is checked at 0, the second at 20.
        ticks = iter([0.0, 0.0, 20.0])
        deadline = Deadline(seconds=10, clock=lambda: next(ticks, 20.0))
        rows = listing([agent("working"), agent("working", "codex:t")])
        other = task("demo-000002", session_key="codex:t")
        view = reconcile(self.state_dir, now=3000, sources=self.sources([task(), other], rows),
                         deadline=deadline)
        self.assertFalse(view["complete"])
        self.assertIn({"kind": "deadline_exceeded", "unprocessed": 1}, view["diagnostics"])
        self.assertEqual(view["coverage"]["candidates"], 1)

    def test_source_failure_keeps_the_previous_view(self):
        first = self.run_view([task()], listing([agent("working")]))
        broken = self.sources([task()], listing([agent("done")]))
        broken["relay"] = lambda: (_ for _ in ()).throw(OSError("relay down"))
        with self.assertRaises(OSError):
            reconcile(self.state_dir, now=4000, sources=broken)
        self.assertEqual(read_view(self.state_dir, now=4000)["generated_at"], first["generated_at"])
        self.assertEqual(sorted(p.name for p in self.state_dir.iterdir()),
                         ["findings.json", "reconcile.lock", "state.json"])

    def test_torn_replacement_never_shows_a_partial_view(self):
        self.run_view([task()], listing([agent("working")]))
        original = os.rename

        def torn(src, dst, **kw):
            if dst == "findings.json":
                raise OSError("simulated crash before publish")
            return original(src, dst, **kw)
        with patch("obs.observer.reconcile.os.rename", torn), self.assertRaises(OSError):
            self.run_view([task()], listing([agent("done")]), now=4000)
        view = read_view(self.state_dir, now=4000)
        self.assertEqual(view["generated_at"], 3000)
        self.assertEqual(sorted(p.name for p in self.state_dir.iterdir()),
                         ["findings.json", "reconcile.lock", "state.json"])

    def test_concurrent_reconcile_is_refused(self):
        started, release = threading.Event(), threading.Event()

        def slow_relay():
            started.set()
            release.wait(5)
            return listing([agent("working")])
        sources = self.sources([task()], listing([agent("working")]))
        sources["relay"] = slow_relay
        worker = threading.Thread(target=reconcile, args=(self.state_dir, 3000, sources))
        worker.start()
        self.assertTrue(started.wait(5))
        try:
            with self.assertRaises(Busy):
                self.run_view([task()], listing([agent("working")]))
        finally:
            release.set()
            worker.join(5)

    def test_association_survives_claim_release_until_close(self):
        self.append([envelope("turn-end", revision=2)])
        self.run_view([task()], listing([agent("done")]))
        # The claim is gone from the shared store; the retained association still resolves.
        calls = []

        def detail(item):
            calls.append(item)
            return task()
        view = reconcile(self.state_dir, now=4000,
                         sources=self.sources([], listing([agent("done", updated_at=2000)]), detail=detail))
        # One read: the stall episode is already open, so no recheck is spent on it.
        self.assertEqual([c["id"] for c in calls], ["demo-000001"])
        self.assertEqual(calls[0]["worktree"], "/checkout")
        self.assertEqual([f["kind"] for f in view["findings"]], ["stalled"])

    def test_codex_provenance_loss_visibly_worsens_coverage(self):
        rows = listing([agent("working"), agent("working", "codex:t")])
        stamped = [task(), task("demo-000002", session_key="codex:t")]
        before = self.run_view(stamped, rows)["coverage"]["provenance"]
        self.assertEqual([(r["harness"], r["unresolved"], r["population"]) for r in before],
                         [("codex", 0, 2), ("all", 0, 2)])
        lost = [task(session_key=None, evidence=["claims:store:claims.demo-000001"]),
                task("demo-000002", session_key=None, worktree="/elsewhere")]
        after = self.run_view(lost, rows, now=4000)
        rates = [(r["harness"], r["unresolved"], r["population"]) for r in after["coverage"]["provenance"]]
        self.assertEqual(rates, [("codex", 1, 1), ("unknown", 1, 1), ("all", 2, 2)])
        self.assertEqual(after["coverage"]["provenance"][-1]["window"], {"from": 3000, "to": 4000})
        self.assertEqual([f["kind"] for f in after["findings"]], ["unknown", "unknown"])
        self.assertEqual(self.reads, [])

    def test_contradicting_transcript_downgrades_a_stall_to_unknown(self):
        self.append([envelope("turn-end", revision=2)])
        tail = lambda item: [{"kind": "window", "complete": False, "source": "transcript:codex:s"},
                             {"kind": "assistant", "at": 2000, "source": "transcript:codex:s"},
                             {"kind": "user", "at": 30_000, "source": "transcript:codex:s"}]
        view = self.run_view([task()], listing([agent("done")]), now=40_000, tail=tail)
        finding = view["findings"][0]
        self.assertEqual(finding["kind"], "unknown")
        self.assertEqual(finding["corroboration"]["status"], "contradicted")
        self.assertFalse(finding["corroboration"]["complete"])

    def test_read_view_reports_stale_and_missing(self):
        missing = read_view(self.state_dir, now=3000)
        self.assertTrue(missing["stale"])
        self.assertEqual(missing["diagnostics"][0]["kind"], "no_view")
        self.run_view([task()], listing([agent("working")]))
        self.assertFalse(read_view(self.state_dir, now=100_000)["stale"])
        stale = read_view(self.state_dir, now=200_000)
        self.assertTrue(stale["stale"])
        self.assertEqual(stale["diagnostics"][-1], {"kind": "stale", "age_ms": 197_000})

    def test_no_run_touches_real_stores_or_sweeps(self):
        with patch("obs.observer.reconcile.registry.registry", side_effect=AssertionError("registry read")), \
                patch("obs.observer.reconcile.read_task", side_effect=AssertionError("tasks CLI")), \
                patch("obs.observer.reconcile.subprocess.run", side_effect=AssertionError("subprocess")):
            self.append([envelope("turn-end", revision=2)])
            view = self.run_view([task()], listing([agent("done")]))
        self.assertEqual([f["kind"] for f in view["findings"]], ["stalled"])
        self.assertTrue(str(self.state_dir).startswith(tempfile.gettempdir()))
        self.assertTrue(all(p.parent == self.state_dir for p in self.state_dir.iterdir()))

    def test_idle_reduces_against_the_prior_state(self):
        state = empty_state()
        self.append([envelope("prompt", revision=1), envelope("idle", revision=2),
                     envelope("turn-error", revision=3), envelope("idle", revision=4)])
        diagnostics = []
        consume_events(self.state_dir, state, diagnostics)
        self.assertEqual(diagnostics, [])
        session = state["sessions"]["codex:s"]
        self.assertEqual(session["state"], "error")
        self.assertEqual([(stop["state"], stop["at"]) for stop in session["stops"]], [("done", 2001)])

    def test_unreadable_detail_is_an_evidence_gap_not_a_stall(self):
        self.append([envelope("turn-end", revision=2)])
        failing = lambda item: (_ for _ in ()).throw(names.NamesError("tasks resolve failed"))
        seeds = [task(), task("demo-000002", session_key="codex:t", evidence=["claims:x:parks.demo-000002"])]
        view = self.run_view(seeds, listing([agent("done"), agent("done", "codex:t")]), detail=failing)
        self.assertEqual([(f["task_id"], f["kind"], f["owner"]) for f in view["findings"]],
                         [("demo-000001", "unknown", None), ("demo-000002", "unknown", None)])
        self.assertEqual([d["kind"] for d in view["diagnostics"] if "task_id" in d],
                         ["task_detail_failed", "task_detail_failed"])
        self.assertEqual(self.reads, [])

    def test_failed_recheck_downgrades_a_new_stall(self):
        self.append([envelope("turn-end", revision=2)])
        calls = []

        def detail(item):
            calls.append(item["id"])
            if len(calls) == 2:
                raise names.NamesError("tasks resolve failed")
            return task()
        view = self.run_view([task()], listing([agent("done")]), detail=detail)
        self.assertEqual(view["findings"][0]["kind"], "unknown")
        self.assertIn({"kind": "recheck_failed", "task_id": "demo-000001", "error": "NamesError"},
                      view["diagnostics"])

    def test_stop_overtaken_by_a_resume_never_anchors_a_new_stall(self):
        self.append([envelope("turn-end", revision=2), envelope("prompt", revision=3)])
        first = self.run_view([task()], listing([agent("working", updated_at=2001)]))
        self.assertEqual([r["first_seen"] for r in first["resolved"]], [2000])
        # The row is done again but the log has not captured the new stop yet.
        second = self.run_view([task()], listing([agent("done", updated_at=5000)]), now=6000)
        finding = second["findings"][0]
        self.assertEqual((finding["kind"], finding["first_seen"]), ("stalled", 5000))
        self.assertNotEqual(finding["id"], first["resolved"][0]["id"])
        self.assertEqual(len(self.state()["episodes"]), 2)

    def test_sequential_harness_waits_are_distinct_episodes(self):
        self.append([envelope("needs-input", revision=2)])
        first = self.run_view([task()], listing([agent("needs-input", updated_at=2000)]), now=70_000)
        self.append([envelope("prompt", revision=3)], start=80_000)
        self.run_view([task()], listing([agent("working", updated_at=80_000)]), now=90_000)
        self.append([envelope("needs-input", revision=4)], start=100_000)
        second = self.run_view([task()], listing([agent("needs-input", updated_at=100_000)]), now=170_000)
        self.assertNotEqual(first["findings"][0]["id"], second["findings"][0]["id"])
        self.assertEqual(second["findings"][0]["first_seen"], 100_000)
        self.assertEqual([r["id"] for r in second["resolved"]], [first["findings"][0]["id"]])

    def test_live_events_after_a_session_end_clear_the_terminal(self):
        state = empty_state()
        self.append([envelope("session-end", revision=2), envelope("prompt", revision=3)])
        consume_events(self.state_dir, state, [])
        self.assertIsNone(state["sessions"]["codex:s"]["terminal"])
        view = self.run_view([task()], listing(generation=None))
        self.assertEqual(view["findings"][0]["kind"], "unknown")

    def test_corrupt_state_and_relay_shapes_fail_loudly(self):
        (self.state_dir / "state.json").write_text("{nope")
        with self.assertRaises(ValueError):
            self.run_view([task()], listing([agent("working")]))
        (self.state_dir / "state.json").unlink()
        with self.assertRaises(ValueError):
            self.run_view([task()], {"snapshot": {"schema": 1}, "liveness": {}})
        self.assertFalse((self.state_dir / "findings.json").exists())

    def test_cli_exit_codes(self):
        script = Path(__file__).resolve().parents[2] / "bin/obs"
        env = {"PATH": os.environ["PATH"], "HOME": str(self.state_dir.parent),
               "XDG_CONFIG_HOME": str(self.state_dir.parent / "nowhere")}
        missing = subprocess.run([sys.executable, str(script), "--state-dir", str(self.state_dir),
                                  "findings", "--json"], capture_output=True, text=True, env=env)
        self.assertEqual(missing.returncode, 1)
        self.assertEqual(json.loads(missing.stdout)["diagnostics"], [{"kind": "no_view"}])
        failed = subprocess.run([sys.executable, str(script), "--state-dir", str(self.state_dir),
                                 "reconcile"], capture_output=True, text=True, env=env)
        self.assertEqual(failed.returncode, 1)
        self.assertEqual(json.loads(failed.stderr)["error"]["kind"], "reconcile_failed")
        self.assertFalse((self.state_dir / "findings.json").exists())

    def test_second_stop_after_a_resume_is_a_new_episode(self):
        # stop -> reconcile -> resume -> stop -> reconcile: two violations, two ids.
        self.append([envelope("turn-end", revision=2)])
        first = self.run_view([task()], listing([agent("done")]))
        self.append([envelope("prompt", revision=3), envelope("turn-end", revision=4)], start=4000)
        second = self.run_view([task()], listing([agent("done", updated_at=4001)]), now=5000)
        self.assertEqual(len(second["findings"]), 1)
        self.assertNotEqual(second["findings"][0]["id"], first["findings"][0]["id"])
        self.assertEqual(second["findings"][0]["first_seen"], 4001)
        self.assertEqual([(r["id"], r["resolved_at"]) for r in second["resolved"]],
                         [(first["findings"][0]["id"], 5000)])

    def test_declared_park_is_not_hidden_behind_an_open_harness_wait(self):
        self.append([envelope("needs-input", revision=2)])
        rows = listing([agent("needs-input", updated_at=2000)])
        self.run_view([task()], rows, now=10_000)
        parked = task(park={"waiting_on": "user", "reason": "review", "next_step": "look", "at": 11_000},
                      evidence=["claims:store:parks.demo-000001"])
        view = self.run_view([parked], rows, now=12_000)
        self.assertEqual([(f["kind"], f["wait"], f["first_seen"]) for f in view["findings"]],
                         [("user-wait", "declared", 11_000)])
        self.assertEqual(len(view["resolved"]), 1)

    def test_history_requires_ownership_at_the_stop(self):
        # stop 2000, resume 4000, task started 4500: the stop predates the work.
        self.append([envelope("turn-end", revision=2)], start=2000)
        self.append([envelope("prompt", revision=3)], start=4000)
        late = task(started_at=4500, associations=[])
        view = self.run_view([late], listing([agent("working", updated_at=4000)]), now=5000)
        self.assertEqual((view["findings"], view["resolved"]), ([], []))
        # A stamped start before the stop attributes it.
        owned = task(started_at=1000, associations=[
            {"task_id": "demo-000001", "session_key": "codex:s", "at": 1000, "action": "start",
             "source": "task:demo-000001:note:0", "ambiguous": False}])
        view = self.run_view([owned], listing([agent("working", updated_at=4000)]), now=6000)
        self.assertEqual([(r["first_seen"], r["resolved_at"]) for r in view["resolved"]], [(2000, 4000)])

    def test_deadline_spent_by_the_last_candidate_marks_the_view_incomplete(self):
        # The budget starts at 0, the only candidate is checked at 0, then its detail read expires it.
        ticks = iter([0.0, 0.0])
        deadline = Deadline(seconds=10, clock=lambda: next(ticks, 20.0))

        def detail(item):
            raise TimeoutError("tasks show exceeded the budget")
        view = reconcile(self.state_dir, now=3000, deadline=deadline,
                         sources=self.sources([task()], listing([agent("working")]), detail=detail))
        self.assertFalse(view["complete"])
        self.assertIn({"kind": "deadline_exceeded", "unprocessed": 0}, view["diagnostics"])

    def test_new_stop_is_rechecked_even_with_an_older_stall_open(self):
        self.append([envelope("turn-end", revision=2)])
        calls = []
        parked = task(park={"waiting_on": "user", "reason": "review", "next_step": "look", "at": 4500},
                      evidence=["claims:store:parks.demo-000001"])

        def detail(item):
            calls.append(item["id"])
            return parked if len(calls) >= 4 else task()
        first = self.run_view([task()], listing([agent("done")]), detail=detail)
        self.assertEqual([f["kind"] for f in first["findings"]], ["stalled"])
        self.append([envelope("prompt", revision=3), envelope("turn-end", revision=4)], start=4000)
        second = self.run_view([task()], listing([agent("done", updated_at=4001)]), now=5000, detail=detail)
        self.assertEqual(len(calls), 4)
        self.assertEqual([(f["kind"], f["wait"]) for f in second["findings"]], [("user-wait", "declared")])

    def test_snapshot_only_wait_survives_heartbeats(self):
        # No wait event in the log: the wait is known only from the listing.
        rows = lambda at: listing([agent("needs-input", updated_at=at)])
        self.run_view([task()], rows(2000), now=10_000)
        self.run_view([task()], rows(50_000), now=60_000)
        view = self.run_view([task()], rows(110_000), now=130_000)
        self.assertEqual([(f["kind"], f["first_seen"]) for f in view["findings"]],
                         [("user-wait", 2000)])
        self.assertEqual(len(self.state()["episodes"]), 1)

    def test_history_requires_the_same_session_to_own_the_work(self):
        # Session t stops at 2000 and resumes at 4000; the task belonged to session s then.
        self.append([envelope("turn-end", revision=2, session="codex:t")], start=2000)
        self.append([envelope("prompt", revision=3, session="codex:t")], start=4000)
        history = [{"task_id": "demo-000001", "session_key": "codex:s", "at": 1000, "action": "start",
                    "source": "task:demo-000001:note:0", "ambiguous": False},
                   {"task_id": "demo-000001", "session_key": "codex:t", "at": 4500, "action": "resume",
                    "source": "task:demo-000001:note:1", "ambiguous": False}]
        taken = task(session_key="codex:t", started_at=1000, associations=history)
        view = self.run_view([taken], listing([agent("working", "codex:t", updated_at=4000)]), now=5000)
        self.assertEqual((view["findings"], view["resolved"]), ([], []))
        # An unstamped start names no session, so it attributes nothing either.
        unstamped = task(session_key="codex:t", started_at=1000, associations=[
            {"task_id": "demo-000001", "session_key": None, "at": 1000, "action": "start",
             "source": "task:demo-000001:note:0", "ambiguous": False}])
        view = self.run_view([unstamped], listing([agent("working", "codex:t", updated_at=4000)]), now=6000)
        self.assertEqual(view["resolved"], [])

    def write_drift(self, evaluated_at, episodes=(), resolved=(), complete=True):
        path = self.state_dir / "drift.json"
        path.write_text(json.dumps({
            "schema": 1, "evaluated_at": evaluated_at, "complete": complete,
            "window": {"from": "2026-08-01", "to": "2026-09-21"},
            "episodes": list(episodes), "resolved": list(resolved), "diagnostics": [],
            "coverage": {"cold_start": False}}))
        path.chmod(0o600)

    def drift_finding(self, first_seen=1000):
        return {"id": "d1", "kind": "drift", "first_seen": first_seen, "last_seen": 2000,
                "series": {"name": "sessions.questions/human_turns", "category": None,
                           "harness": "codex", "model": None}, "cause": "observed"}

    def test_fresh_drift_is_merged_with_its_own_freshness(self):
        self.write_drift(2000, episodes=[self.drift_finding()])
        view = reconcile(self.state_dir, now=3000, sources=self.sources([], listing()))
        self.assertEqual([item["kind"] for item in view["findings"]], ["drift"])
        self.assertEqual(view["sources"]["drift"]["status"], "fresh")
        self.assertEqual(view["sources"]["drift"]["evaluated_at"], 2000)
        self.assertEqual(view["sources"]["drift"]["window"], {"from": "2026-08-01", "to": "2026-09-21"})
        self.assertEqual(view["sources"]["live"], {"evaluated_at": 3000, "stale_after_ms": 120_000})

    def test_drift_with_no_eligible_day_is_fresh_but_incomplete_and_keeps_live_findings(self):
        # A run with no eligible day has complete=false, an empty window and no items.
        # It merges as fresh but incomplete and preserves the live finding.
        path = self.state_dir / "drift.json"
        path.write_text(json.dumps({
            "schema": 1, "evaluated_at": 2000, "complete": False,
            "window": {"from": "2026-08-01", "to": None},
            "episodes": [], "resolved": [], "diagnostics": [{"kind": "no_eligible_day"}],
            "coverage": {"cold_start": False}}))
        path.chmod(0o600)
        parked = task(park={"waiting_on": "user", "reason": "review", "next_step": "look",
                            "at": 2500})
        view = reconcile(self.state_dir, now=3000,
                         sources=self.sources([parked], listing([agent("working")])))
        self.assertEqual([item["kind"] for item in view["findings"]], ["user-wait"])
        self.assertEqual(view["sources"]["drift"],
                         {"status": "fresh", "evaluated_at": 2000, "stale_after_ms": 10_800_000,
                          "window": {"from": "2026-08-01", "to": None}, "complete": False,
                          "cold_start": False})
        self.assertTrue(view["complete"])

    def test_stale_missing_or_unreadable_drift_publishes_no_drift_findings(self):
        view = reconcile(self.state_dir, now=3000, sources=self.sources([], listing()))
        self.assertEqual((view["sources"]["drift"]["status"], view["findings"]), ("missing", []))
        self.assertIn({"kind": "no_source", "source": "drift"}, view["diagnostics"])
        self.write_drift(1000, episodes=[self.drift_finding()])
        later = 1000 + 10_800_001
        view = reconcile(self.state_dir, now=later, sources=self.sources([], listing()))
        self.assertEqual((view["sources"]["drift"]["status"], view["findings"]), ("stale", []))
        self.assertTrue(view["complete"])

    def test_a_broken_drift_source_keeps_live_findings(self):
        parked = task(park={"waiting_on": "user", "reason": "review", "next_step": "look",
                            "at": 2500})
        path = self.state_dir / "drift.json"
        valid = {"schema": 1, "evaluated_at": 2000, "complete": True,
                 "window": {"from": "2026-08-01", "to": "2026-09-21"}, "episodes": [],
                 "resolved": [], "diagnostics": [], "coverage": {}}
        broken = [
            lambda: path.write_text("{not json"),
            lambda: path.write_text(json.dumps({**valid, "schema": 2})),
            lambda: path.write_text(json.dumps({**valid, "episodes": [{}]})),
            lambda: path.write_text(json.dumps({**valid, "episodes": "x"})),
            lambda: path.write_text(json.dumps({**valid, "resolved": [{"kind": "drift", "id": 1}]})),
            lambda: path.write_text(json.dumps({**valid, "coverage": [1]})),
            lambda: path.write_text(json.dumps({**valid, "episodes": [
                {"kind": "drift", "id": "d1", "first_seen": 1, "series": {}}]})),
            lambda: path.write_text(json.dumps({**valid, "episodes": [
                {"kind": "drift", "id": "d1", "first_seen": 1, "cause": 3,
                 "series": {"name": "x", "harness": "codex", "category": None, "model": None}}]})),
            lambda: path.mkdir(),                   # IsADirectoryError: an OSError on read
        ]
        for number, breakage in enumerate(broken):
            with self.subTest(number=number):
                if path.is_dir():
                    path.rmdir()
                elif path.exists():
                    path.unlink()
                breakage()
                view = reconcile(self.state_dir, now=3000 + number,
                                 sources=self.sources([parked], listing([agent("working")])))
                self.assertEqual(view["sources"]["drift"]["status"], "unreadable")
                self.assertIn({"kind": "unreadable_source", "source": "drift"}, view["diagnostics"])
                self.assertEqual([item["kind"] for item in view["findings"]], ["user-wait"])


class AdapterTests(unittest.TestCase):
    """The production sources, driven by fixtures under a temporary XDG layout."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = {"HOME": str(self.root), "XDG_STATE_HOME": str(self.root / "state"),
                    "XDG_CONFIG_HOME": str(self.root / "config")}
        self.state_dir = self.root / "state" / "obs"
        self.state_dir.mkdir(parents=True, mode=0o700)
        self.claims = self.root / "state" / "tasks" / "claims"
        self.claims.mkdir(parents=True)

    def register(self, **projects):
        config = self.root / "config" / "tasks"
        config.mkdir(parents=True)
        lines = ["[projects]"] + [f'{name} = "{path}"' for name, path in projects.items()]
        (config / "projects.toml").write_text("\n".join(lines) + "\n")

    def test_current_tasks_seeds_from_every_claim_store(self):
        (self.claims / "demo.toml").write_text(
            '[claims.demo-000001]\nowner = "w"\nsession = "codex:s"\nhost = "h"\n'
            'worktree = "/checkout"\nstarted = "2026-09-17T10:00:00Z"\nseen = "2026-09-17T10:05:00Z"\n'
            '[parks.demo-000002]\nowner = "w"\nsession = "sid:42"\nhost = "h"\nworktree = "/other"\n'
            'at = "2026-09-17T10:00:00Z"\nnext_step = "x"\nwaiting_on = "user"\ntitle = "t"\n')
        (self.claims / "lit.toml").write_text('[claims.lit-000001]\nsession = "claude:c"\nworktree = "/lit"\n')
        seeds = current_tasks(self.env)
        self.assertEqual(sorted(seeds), ["demo-000001", "demo-000002", "lit-000001"])
        self.assertEqual(seeds["demo-000001"]["session_key"], "codex:s")
        self.assertIsNone(seeds["demo-000002"]["session_key"])
        self.assertEqual(seeds["lit-000001"]["session_key"], "claude-code:c")
        self.assertTrue(seeds["demo-000002"]["evidence"][0].endswith("demo.toml:parks.demo-000002"))
        self.assertEqual(current_tasks({"HOME": str(self.root / "empty")}), {})

    def test_current_tasks_refuses_a_corrupt_store(self):
        (self.claims / "demo.toml").write_text("not = [toml\n")
        with self.assertRaises(ValueError):
            current_tasks(self.env)

    def test_task_detail_uses_the_worktree_then_the_registered_root(self):
        checkout = self.root / "checkout"
        checkout.mkdir()
        self.register(demo=str(checkout))
        calls = []

        def fake_read(task_id, worktree, store, run, env):
            self.assertEqual(env, self.env)
            calls.append((task_id, str(worktree), str(store)))
            return {"id": task_id, "open": True, "started": True, "park": None, "host": None,
                    "worktree": None, "session_key": "codex:s", "evidence": [], "diagnostics": []}
        def fake_run(argv, **kw):
            task_id = kw["input"].strip()
            return subprocess.CompletedProcess(argv, 0, json.dumps({"results": [
                {"input": task_id, "kind": "id", "status": "resolved", "id": task_id,
                 "prefix": task_id.rpartition("-")[0], "root": str(checkout)}], "warnings": []}), "")
        resolve = task_detail(self.env, Deadline(), run=fake_run)
        with patch("obs.observer.reconcile.read_task", fake_read):
            present = resolve({"id": "demo-000001", "worktree": str(checkout)})
            gone = resolve({"id": "demo-000002", "worktree": str(self.root / "removed")})
            with self.assertRaises(ValueError):
                resolve({"id": "other-000001", "worktree": None})
            # A released claim leaves the record without a location; the retained one survives.
            released = resolve({"id": "demo-000001", "worktree": str(checkout), "host": "host-a"})
        self.assertEqual(calls[0], ("demo-000001", str(checkout), str(self.claims / "demo.toml")))
        self.assertEqual(calls[1][1], str(checkout))
        self.assertEqual(present["diagnostics"], [])
        self.assertEqual(gone["diagnostics"], [{"kind": "worktree_missing"}])
        self.assertEqual((released["worktree"], released["host"]), (str(checkout), "host-a"))
        expired = task_detail(self.env, Deadline(seconds=0))
        with self.assertRaises(TimeoutError):
            expired({"id": "demo-000001", "worktree": str(checkout)})

    def test_task_detail_binds_tasks_show_to_the_deadline(self):
        checkout = self.root / "checkout"
        checkout.mkdir()
        timeouts = []

        def fake_run(argv, **kw):
            timeouts.append(kw["timeout"])
            self.assertEqual(kw["env"], self.env)
            if argv[:2] == ["tasks", "resolve"]:
                task_id = kw["input"].strip()
                return subprocess.CompletedProcess(argv, 0, json.dumps({"results": [
                    {"input": task_id, "kind": "id", "status": "resolved", "id": task_id,
                     "prefix": "demo", "root": str(checkout)}], "warnings": []}), "")
            show = {"task": {"id": "demo-000001", "status": "doing", "notes": []}}
            return subprocess.CompletedProcess(argv, 0, json.dumps(show), "")
        resolve = task_detail(self.env, Deadline(seconds=3), run=fake_run)
        detail = resolve({"id": "demo-000001", "worktree": str(checkout)})
        self.assertEqual(detail["status"], "doing")
        self.assertEqual(len(timeouts), 3)
        self.assertTrue(all(0 < timeout <= 3 for timeout in timeouts))
        self.assertEqual(timeouts, sorted(timeouts, reverse=True))

    def test_task_detail_alias_uses_canonical_claim_store_and_root_fallback(self):
        checkout = self.root / "checkout"
        former = self.root / "former"
        existing = self.root / "worktree"
        removed = self.root / "removed"
        for path in (checkout, former, existing):
            path.mkdir()
        self.register(demo=str(checkout), old=str(former))
        (self.claims / "demo.toml").write_text(
            '[claims.demo-000001]\nowner = "w"\nsession = "codex:s"\nhost = "h"\n'
            f'worktree = "{existing}"\nstarted = "2026-09-17T10:00:00Z"\nseen = "2026-09-17T10:05:00Z"\n')
        shown = []

        def fake_run(argv, **kw):
            self.assertEqual(kw["env"], self.env)
            self.assertLessEqual(kw["timeout"], 3)
            if argv[:2] == ["tasks", "resolve"]:
                task_id = kw["input"].strip()
                return subprocess.CompletedProcess(argv, 0, json.dumps({"results": [
                    {"input": task_id, "kind": "id", "status": "resolved", "id": "demo-000001",
                     "prefix": "demo", "root": str(checkout)}], "warnings": []}), "")
            shown.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, json.dumps({"task": {
                "id": "demo-000001", "status": "doing", "notes": []}}), "")

        resolve = task_detail(self.env, Deadline(seconds=3), run=fake_run)
        present = resolve({"id": "old-000001", "worktree": str(existing)})
        self.assertEqual(present["id"], "demo-000001")
        self.assertEqual(present["claim"]["session"], "codex:s")
        self.assertEqual(present["diagnostics"], [])
        self.assertEqual(shown, [["tasks", "-C", str(existing), "show", "demo-000001"]])

        shown.clear()
        missing = resolve({"id": "old-000001", "worktree": str(removed)})
        self.assertEqual(shown, [["tasks", "-C", str(checkout), "show", "demo-000001"]])
        self.assertEqual(missing["id"], "demo-000001")
        self.assertEqual(missing["claim"]["session"], "codex:s")
        self.assertEqual(missing["diagnostics"], [{"kind": "worktree_missing"}])

    def test_transcript_tail_reads_only_the_indexed_file(self):
        read = transcript_tail(self.state_dir, Deadline())
        self.assertEqual(read({"id": "demo-000001", "session_key": "codex:s"}), [])
        transcript = self.root / "session.jsonl"
        lines = [json.dumps({"timestamp": "2026-09-17T10:00:00Z", "type": "session_meta"}),
                 json.dumps({"timestamp": "2026-09-17T10:00:05Z", "type": "response_item"})]
        transcript.write_text("\n".join(lines) + "\n")
        conn = db.open_index(self.state_dir)
        conn.execute("INSERT INTO files (file_id, harness, path, inode, size, mtime_ms, indexed_at_ms) "
                     "VALUES (1, 'codex', ?, 1, 1, 1, 1)", (str(transcript),))
        conn.execute("INSERT INTO sessions (file_id, harness, session_id, subagent, interactive, "
                     "human_turns, assistant_msgs, tool_calls, compactions, interruptions, "
                     "active_seconds, questions, questions_with_rec, rec_accepted, rec_free_text, "
                     "tasks_cmds, commits, test_runs, waits) VALUES (1, 'codex', 's', 0, 1, 0, 0, 0, "
                     "0, 0, 0, 0, 0, 0, 0, '', 0, 0, '')")
        conn.close()
        events = read({"id": "demo-000001", "session_key": "codex:s"})
        self.assertEqual(events[0], {"kind": "window", "complete": True, "source": "transcript:codex:s"})
        self.assertEqual([e["kind"] for e in events[1:]], ["session_meta", "response_item"])
        self.assertEqual(events[-1]["at"], 1789639205000)
        self.assertEqual(read({"id": "demo-000001", "session_key": "codex:unknown"}), [])
        self.assertEqual(read({"id": "demo-000001", "session_key": None}), [])
        # A tail beyond the budget skips its partial first line and is labelled incomplete.
        transcript.write_bytes(b"x" * 300 * 1024 + b"\n" + ("\n".join(lines) + "\n").encode())
        events = read({"id": "demo-000001", "session_key": "codex:s"})
        self.assertFalse(events[0]["complete"])
        self.assertEqual(len(events), 3)

    def test_relay_listing_runs_the_registered_relay(self):
        self.register(relay=str(self.root / "relay"))
        calls = []

        def fake_run(argv, **kw):
            calls.append((argv, kw["timeout"]))
            return subprocess.CompletedProcess(argv, 0, '{"snapshot": null, "liveness": {}}', "")
        listing_value = relay_listing(self.env, Deadline(seconds=4), run=fake_run)
        self.assertEqual(listing_value, {"snapshot": None, "liveness": {}})
        self.assertEqual(calls[0][0], ["node", str(self.root / "relay" / "bin" / "relay.js"), "list", "--json"])
        self.assertLessEqual(calls[0][1], 4)
        failing = lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "boom")
        with self.assertRaises(ValueError):
            relay_listing(self.env, Deadline(), run=failing)
        with self.assertRaises(ValueError):
            relay_listing({"HOME": str(self.root / "nowhere")}, Deadline(), run=fake_run)


if __name__ == "__main__":
    unittest.main()
