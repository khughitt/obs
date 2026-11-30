import json
from pathlib import Path
import tempfile
import unittest

from obs.index import db
from obs.reports import trace
from support.harness_metadata import DECLARATIONS
from support import trace_fixture as fx
from support.trace_fixture import TASK, at

REP = "claude-code:rep"


class TraceCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.conn = db.open_index(Path(tmp.name) / "obs")
        self.addCleanup(self.conn.close)

    def report(self, task_id=TASK):
        with db.read_snapshot(self.conn):
            return trace.report(self.conn, task_id, declarations=DECLARATIONS)

    def reporting_source(self, **kw):
        fx.source(self.conn, 1, "claude-code", "rep", **kw)


class Payload(TraceCase):
    def setUp(self):
        super().setUp()
        fx.index(self.conn)

    def test_payload_keys_and_view(self):
        payload = self.report()
        self.assertEqual(set(payload), {"schema", "view", "task_id", "indexed_at_ms", "missing_since_ms",
                                        "divergent", "index_run", "creation", "occurrences", "sessions",
                                        "visits", "diagnostics"})
        self.assertEqual((payload["schema"], payload["view"], payload["task_id"]), (1, "trace", TASK))
        self.assertEqual((payload["indexed_at_ms"], payload["missing_since_ms"], payload["divergent"]),
                         (at(9000), None, None))
        self.assertEqual(payload["index_run"], {"started_ms": at(8000), "finished_ms": at(8100), "complete": 1})

    def test_divergent_counts_checkouts_without_their_paths(self):
        paths = ["/PATH-MARKER/one/.worktrees/x", "/PATH-MARKER/two"]
        self.conn.execute("UPDATE task_records SET divergent = ?", (json.dumps(paths),))
        payload = self.report()
        self.assertEqual(payload["divergent"], {"checkouts": 2})
        self.assertNotIn("PATH-MARKER", json.dumps(payload))
        self.assertNotIn("PATH-MARKER", trace.render(payload))
        self.assertIn("divergent in 2 other checkouts", trace.render(payload))

    def test_occurrences_follow_note_order_and_skip_discussion(self):
        self.reporting_source()
        fx.occurrence(self.conn, 0, 0, "created", REP, {"origin": "agent"})
        fx.note(self.conn, 1, 5, REP)
        fx.occurrence(self.conn, 3, 20, "recurrence", None)
        fx.occurrence(self.conn, 2, 10, "recurrence", REP, {"origin": "user"})
        payload = self.report()
        self.assertEqual([o["note"] for o in payload["occurrences"]],
                         [{"task_id": TASK, "note_index": n} for n in (0, 2, 3)])
        self.assertEqual([o["state"] for o in payload["occurrences"]], ["created", "recurrence", "recurrence"])
        self.assertEqual(payload["creation"]["status"], "observed")
        self.assertEqual(payload["creation"]["value"], {"task_id": TASK, "note_index": 0})
        unstamped = payload["occurrences"][2]["reporting"]
        self.assertEqual((unstamped["status"], unstamped["reason"]), ("unavailable", "unstamped"))

    def test_old_creation_is_a_gap_beside_newer_recurrences(self):
        fx.occurrence(self.conn, 4, 10, "recurrence", REP)
        payload = self.report()
        self.assertEqual((payload["creation"]["status"], payload["creation"]["reason"]),
                         ("unavailable", "no_creation_occurrence"))
        self.assertEqual(len(payload["occurrences"]), 1)

    def test_reporting_session_is_observed_and_grouping_inferred(self):
        self.reporting_source()
        fx.source(self.conn, 2, "claude-code", "rep-old", superseded_by="rep")
        fx.occurrence(self.conn, 0, 0, "created", "claude-code:rep-old")
        occurrence = self.report()["occurrences"][0]
        self.assertEqual((occurrence["reporting"]["status"], occurrence["reporting"]["value"]),
                         ("observed", "claude-code:rep-old"))
        self.assertEqual((occurrence["group"]["status"], occurrence["group"]["value"]), ("inferred", REP))

    def test_unindexed_reporting_session_keeps_every_gap(self):
        fx.occurrence(self.conn, 0, 0, "created", "claude-code:gone")
        payload = self.report()
        occurrence = payload["occurrences"][0]
        self.assertEqual(occurrence["reporting"]["status"], "observed")
        self.assertEqual((occurrence["group"]["status"], occurrence["group"]["reason"]),
                         ("unavailable", "not_indexed"))
        self.assertEqual(payload["sessions"], {})

    def test_claimed_origins_are_normalized_at_read_time(self):
        self.reporting_source()
        fx.source(self.conn, 5, "claude-code", "abc")
        fx.occurrence(self.conn, 0, 0, "created", REP,
                      {"origin": "agent", "origin_session": "claude:abc", "root_session": "codex:r"})
        claims = self.report()["occurrences"][0]["claims"]
        self.assertEqual((claims["origin"]["status"], claims["origin"]["value"]), ("claimed", "agent"))
        self.assertEqual(claims["origin_session"]["status"], "claimed")
        self.assertEqual(claims["origin_session"]["value"], {"claimed": "claude:abc", "key": "claude-code:abc"})
        self.assertEqual(claims["origin_session"]["basis"]["lookup"],
                         {"status": "observed", "group": "claude-code:abc"})
        self.assertEqual(claims["root_session"]["value"], {"claimed": "codex:r", "key": "codex:r"})
        self.assertEqual(claims["root_session"]["basis"]["lookup"], {"status": "unavailable", "reason": "not_indexed"})

    def test_null_claims_are_gaps_not_failures(self):
        fx.occurrence(self.conn, 0, 0, "created", REP, {"origin": None, "origin_session": None})
        claims = self.report()["occurrences"][0]["claims"]
        self.assertEqual((claims["origin"]["status"], claims["origin"]["reason"]), ("claimed", "empty_claim"))
        self.assertEqual(claims["origin_session"]["value"], {"claimed": None, "key": None})
        self.assertEqual(claims["origin_session"]["basis"]["lookup"], {"status": "unavailable", "reason": "unjoinable"})

    def test_unjoinable_claimed_sessions_keep_their_string(self):
        fx.occurrence(self.conn, 0, 0, "created", REP, {"origin_session": "sid:1234", "root_session": "abc"})
        claims = self.report()["occurrences"][0]["claims"]
        for name, raw in (("origin_session", "sid:1234"), ("root_session", "abc")):
            self.assertEqual(claims[name]["value"], {"claimed": raw, "key": None})
            self.assertEqual(claims[name]["basis"]["lookup"], {"status": "unavailable", "reason": "unjoinable"})
        self.assertIsNone(claims["origin"])

    def test_session_availability_hides_paths(self):
        self.reporting_source(path="/PATH-MARKER/live.jsonl")
        fx.source(self.conn, 2, "claude-code", "rep-old", superseded_by="rep", missing=at(100),
                  read_path="/PATH-MARKER/archive.jsonl")
        fx.occurrence(self.conn, 0, 0, "created", REP)
        payload = self.report()
        files = {f["file_id"]: f for f in payload["sessions"][REP]["files"]}
        self.assertEqual(files[1], {"file_id": 1, "harness": "claude-code", "availability": "indexed",
                                    "missing_since_ms": None, "replayed": False})
        self.assertEqual(files[2], {"file_id": 2, "harness": "claude-code", "availability": "missing",
                                    "missing_since_ms": at(100), "replayed": True})
        self.assertEqual(sorted(payload["sessions"][REP]["keys"]), ["claude-code:rep", "claude-code:rep-old"])
        self.assertNotIn("PATH-MARKER", json.dumps(payload))

    def test_exposure_uses_surviving_rows_only(self):
        self.reporting_source(tasks_cmds={"prime": 2})
        fx.source(self.conn, 2, "claude-code", "rep", tasks_cmds={"prime": 2})
        fx.source(self.conn, 3, "claude-code", "rep-old", superseded_by="rep", tasks_cmds={"prime": 9})
        fx.occurrence(self.conn, 0, 0, "created", REP)
        exposure = self.report()["sessions"][REP]["exposure"]
        self.assertEqual((exposure["status"], exposure["value"]), ("observed", {"prime": 2}))
        self.conn.execute("UPDATE sessions SET tasks_cmds = ? WHERE file_id = 2", (json.dumps({"prime": 3}),))
        exposure = self.report()["sessions"][REP]["exposure"]
        self.assertEqual(exposure["status"], "ambiguous")
        self.assertNotIn("value", exposure)
        self.assertEqual(exposure["basis"]["alternatives"], [{"prime": 2}, {"prime": 3}])

    def test_index_run_absent_and_unfinished(self):
        self.conn.execute("DELETE FROM index_runs")
        payload = self.report()
        self.assertIsNone(payload["index_run"])
        self.assertIn({"reason": "no_index_run"}, payload["diagnostics"])
        fx.run(self.conn, at(8200), None, complete=0)
        payload = self.report()
        self.assertEqual(payload["index_run"]["started_ms"], at(8200))
        self.assertIn({"reason": "index_run_unfinished"}, payload["diagnostics"])


class Candidates(TraceCase):
    """Calls near an occurrence in the reporting group and its direct subagent children."""

    def setUp(self):
        super().setUp()
        fx.index(self.conn)
        self.reporting_source()

    def first(self, payload=None):
        return (payload or self.report())["occurrences"][0]["candidates"]

    def test_direct_subagent_children_only(self):
        fx.source(self.conn, 2, "claude-code", "kid", parent="rep", subagent=1)
        fx.source(self.conn, 3, "claude-code", "peer", parent="rep", subagent=0)
        fx.source(self.conn, 4, "claude-code", "grandkid", parent="kid", subagent=1)
        for file_id, sid, call_id in ((1, "rep", "c-rep"), (2, "kid", "c-kid"), (3, "peer", "c-peer"),
                                      (4, "grandkid", "c-gk")):
            fx.call(self.conn, file_id, "claude-code", sid, None, call_id, 50)
        fx.occurrence(self.conn, 0, 60, "created", REP)
        self.assertEqual(sorted(c["call_id"] for c in self.first()["items"]), ["c-kid", "c-rep"])

    def test_display_limit_keeps_ties_and_counts(self):
        for call_id, seconds in (("c1", 10), ("c2", 20), ("c3", 30), ("c4", 30), ("c5", 40)):
            fx.call(self.conn, 1, "claude-code", "rep", None, call_id, seconds)
        fx.occurrence(self.conn, 0, 100, "created", REP)
        found = self.first()
        self.assertEqual([c["call_id"] for c in found["items"]], ["c5", "c3", "c4"])
        self.assertEqual((found["count"], found["omitted"]), (5, 2))
        for call_id, seconds in (("c6", 30),):
            fx.call(self.conn, 1, "claude-code", "rep", None, call_id, seconds)
        found = self.first()
        self.assertEqual([c["call_id"] for c in found["items"]], ["c5", "c3", "c4", "c6"])
        self.assertEqual((found["count"], found["omitted"]), (6, 2))

    def test_calls_after_the_second_are_excluded(self):
        fx.call(self.conn, 1, "claude-code", "rep", None, "in", 100, offset_ms=999)
        fx.call(self.conn, 1, "claude-code", "rep", None, "out", 101)
        fx.occurrence(self.conn, 0, 100, "created", REP)
        self.assertEqual([c["call_id"] for c in self.first()["items"]], ["in"])

    def test_nearest_unique_is_inferred_and_ties_ambiguous(self):
        fx.call(self.conn, 1, "claude-code", "rep", None, "c1", 90)
        fx.call(self.conn, 1, "claude-code", "rep", None, "c2", 95)
        fx.occurrence(self.conn, 0, 100, "created", REP)
        found = self.first()
        self.assertEqual((found["edge"]["status"], found["edge"]["value"]),
                         ("inferred", {"harness": "claude-code", "call_id": "c2"}))
        self.assertEqual({c["filing"]["status"] for c in found["items"]}, {"inferred"})
        fx.call(self.conn, 1, "claude-code", "rep", None, "c3", 95)
        self.assertEqual(self.first()["edge"]["status"], "ambiguous")

    def test_distant_calls_stay_marked(self):
        fx.call(self.conn, 1, "claude-code", "rep", None, "old", 0)
        fx.occurrence(self.conn, 0, 130, "created", REP)
        item = self.first()["items"][0]
        self.assertEqual((item["distant"], item["offset_ms"]), (True, -130000))

    def test_no_calls_is_unavailable(self):
        fx.occurrence(self.conn, 0, 100, "created", REP)
        found = self.first()
        self.assertEqual((found["edge"]["status"], found["edge"]["reason"], found["items"]),
                         ("unavailable", "no_calls", []))

    def test_unindexed_or_unstamped_reporting_has_no_candidates(self):
        fx.call(self.conn, 1, "claude-code", "rep", None, "c1", 90)
        fx.occurrence(self.conn, 0, 100, "created", "claude-code:gone")
        fx.occurrence(self.conn, 1, 100, "recurrence", None)
        for occurrence in self.report()["occurrences"]:
            self.assertEqual(occurrence["candidates"]["edge"]["status"], "unavailable")
            self.assertEqual(occurrence["candidates"]["items"], [])

    def request(self, harness, sid):
        return self.first()["items"][0]["request"]

    def test_request_in_own_response_claude(self):
        fx.turn(self.conn, 1, "claude-code", "rep", "r1", 1, 90, prompt=50, offset_ms=400)
        fx.call(self.conn, 1, "claude-code", "rep", "r1", "c1", 90)
        fx.occurrence(self.conn, 0, 100, "created", REP)
        request = self.request("claude-code", "rep")
        self.assertEqual(request["status"], "inferred")
        self.assertEqual(request["value"], {"response_id": "r1", "file_id": 1, "seq": 1,
                                            "at_ms": at(90) + 400, "gap_ms": -400})

    def test_request_in_own_response_codex(self):
        fx.source(self.conn, 7, "codex", "cx", tasks_cmds={"feedback": 1})
        fx.turn(self.conn, 7, "codex", "cx", "x1", 1, 90, prompt=50, offset_ms=400)
        fx.call(self.conn, 7, "codex", "cx", "x1", "k1", 90)
        fx.occurrence(self.conn, 0, 100, "created", "codex:cx")
        request = self.request("codex", "cx")
        self.assertEqual((request["value"]["response_id"], request["value"]["gap_ms"]), ("x1", -400))

    def test_request_from_earlier_response_in_file(self):
        fx.source(self.conn, 2, "claude-code", "other")
        fx.turn(self.conn, 2, "claude-code", "other", "elsewhere", 9, 85, prompt=70)
        fx.turn(self.conn, 1, "claude-code", "rep", "r1", 1, 60, prompt=50)
        fx.turn(self.conn, 1, "claude-code", "rep", "r2", 2, 70)
        fx.turn(self.conn, 1, "claude-code", "rep", "r3", 3, 92)
        fx.call(self.conn, 1, "claude-code", "rep", "r3", "c1", 90)
        fx.occurrence(self.conn, 0, 100, "created", REP)
        request = self.request("claude-code", "rep")
        self.assertEqual((request["value"]["response_id"], request["value"]["gap_ms"]), ("r1", 30000))
        self.assertEqual(request["basis"]["rule"], "earlier_response_in_file")

    def test_no_prompt_in_file(self):
        fx.turn(self.conn, 1, "claude-code", "rep", "r1", 1, 90)
        fx.call(self.conn, 1, "claude-code", "rep", "r1", "c1", 90)
        fx.occurrence(self.conn, 0, 100, "created", REP)
        request = self.request("claude-code", "rep")
        self.assertEqual((request["status"], request["reason"]), ("unavailable", "no_prompt_in_file"))

    def test_call_without_response_has_no_anchor(self):
        fx.call(self.conn, 1, "claude-code", "rep", None, "c1", 90)
        fx.call(self.conn, 1, "claude-code", "rep", "ghost", "c0", 80)
        fx.occurrence(self.conn, 0, 100, "created", REP)
        items = self.first()["items"]
        self.assertEqual([(c["request"]["status"], c["request"]["reason"]) for c in items],
                         [("unavailable", "no_response_anchor")] * 2)

    def test_reader_pointers(self):
        fx.turn(self.conn, 1, "claude-code", "rep", "r1", 1, 90, prompt=50)
        fx.call(self.conn, 1, "claude-code", "rep", "r1", "c1", 90)
        fx.occurrence(self.conn, 0, 100, "created", REP)
        reader = self.first()["items"][0]["reader"]
        self.assertEqual(reader["call"]["value"], ["session-logs", "search", "--harness", "claude-code",
                                                   "--session", "rep", "--call", "c1", "--all-time"])
        self.assertEqual(reader["request"]["value"], ["session-logs", "search", "--harness", "claude-code",
                                                      "--session", "rep", "--role", "human", "--all-time"])
        self.assertEqual(reader["request"]["basis"]["response_id"], "r1")
        self.assertEqual(reader["request"]["basis"]["at_ms"], at(90))
        fx.source(self.conn, 2, "claude-code", "rep-old", superseded_by="rep")
        reader = self.first()["items"][0]["reader"]
        self.assertEqual(reader["call"]["value"][-1], "--copies")
        self.assertEqual(reader["request"]["value"][-1], "--copies")

    def test_reader_unsupported_harnesses(self):
        for file_id, harness in ((8, "agy"), (9, "pi")):
            fx.source(self.conn, file_id, harness, f"{harness}-s")
            fx.call(self.conn, file_id, harness, f"{harness}-s", None, f"{harness}-c", 90)
            fx.occurrence(self.conn, file_id, 100, "recurrence", f"{harness}:{harness}-s")
        for occurrence in self.report()["occurrences"]:
            reader = occurrence["candidates"]["items"][0]["reader"]
            for pointer in reader.values():
                self.assertEqual((pointer["status"], pointer["reason"]), ("unavailable", "reader_unsupported"))
                self.assertIn(pointer["basis"]["harness"], ("agy", "pi"))


P, S1, S2, S3 = "demo-0000f0", "demo-0000f1", "demo-0000f2", "demo-0000f3"


class Owners(TraceCase):
    """Who owned the filing response, under which stage visit, at what attributed cost."""

    def setUp(self):
        super().setUp()
        fx.index(self.conn)
        self.reporting_source()

    def task(self, task_id, *, parent=None, process="direct", start=0, park=None, key=REP):
        fx.task(self.conn, task_id, parent=parent, process=process)
        fx.lifecycle(self.conn, task_id, 0, start, "start", key)
        if park is not None:
            fx.lifecycle(self.conn, task_id, 90, park, "park", key)

    def filing(self, response="r1", seconds=50, file_id=1, harness="claude-code", sid="rep", report_key=REP):
        fx.turn(self.conn, file_id, harness, sid, response, 1, seconds, prompt=10)
        fx.call(self.conn, file_id, harness, sid, response, "c-" + response, seconds)
        fx.occurrence(self.conn, 0, seconds + 5, "created", report_key)

    def item(self, payload=None):
        return (payload or self.report())["occurrences"][0]["candidates"]["items"][0]

    def test_sole_owner_is_inferred_owned(self):
        self.task(S1)
        self.filing()
        item = self.item()
        self.assertEqual((item["ownership"]["status"], item["ownership"]["value"]), ("inferred", "owned"))
        [owner] = item["owners"]
        self.assertEqual((owner["task_id"], owner["rule"], owner["basis"]), (S1, "sole", "window"))
        self.assertEqual(owner["window"]["session_key"], REP)

    def test_continuation_owner_shows_its_basis(self):
        self.task(S1, park=10)
        fx.gate(self.conn, S1, 91, 100, "implementing")
        self.filing(seconds=50)
        [owner] = self.item()["owners"]
        self.assertEqual((owner["task_id"], owner["basis"]), (S1, "continuation"))

    def test_shared_lists_sharers_and_is_not_ambiguous(self):
        fx.task(self.conn, P)
        for sibling in (S1, S2, S3):
            self.task(sibling, parent=P)
        self.filing()
        item = self.item()
        self.assertEqual((item["ownership"]["status"], item["ownership"]["value"]), ("inferred", "shared"))
        self.assertEqual(sorted(o["task_id"] for o in item["owners"]), [S1, S2, S3])
        self.assertTrue(all(o["cause"] for o in item["owners"]))
        self.assertEqual((item["common_ancestor"]["status"], item["common_ancestor"]["value"]), ("observed", P))

    def test_unowned_indexed_response_is_none(self):
        self.filing()
        item = self.item()
        self.assertEqual((item["ownership"]["status"], item["ownership"]["value"], item["owners"]),
                         ("inferred", "none", []))

    def test_unavailable_anchor_gives_unavailable_ownership(self):
        self.task(S1)
        fx.call(self.conn, 1, "claude-code", "rep", None, "c0", 50)
        fx.occurrence(self.conn, 0, 55, "created", REP)
        item = self.item()
        self.assertEqual((item["ownership"]["status"], item["ownership"]["reason"]),
                         ("unavailable", "no_response_anchor"))

    def test_contradictory_owner_rows_fail(self):
        from obs.reports import _trace_owners as owners
        rows = [{"task_id": S1, "ownership": "sole"}, {"task_id": S2, "ownership": "sole"}]
        with self.assertRaises(ValueError):
            owners.ownership(rows, True)
        with self.assertRaises(ValueError):
            owners.ownership([{"task_id": S1, "ownership": "sole"}, {"task_id": S2, "ownership": "shared"}], True)

    def test_common_ancestor_none_when_roots_differ(self):
        from obs.reports import _trace_owners as owners
        found = owners.common_ancestor({S1: None, S2: None}, [S1, S2])
        self.assertEqual((found["status"], found["value"]), ("observed", "none"))

    def test_cyclic_parent_chain_is_unavailable(self):
        from obs.reports import _trace_owners as owners
        cyclic = owners.common_ancestor({S1: S2, S2: S1, S3: None}, [S1, S3])
        self.assertEqual((cyclic["status"], cyclic["reason"]), ("unavailable", "parent_cycle"))
        missing = owners.common_ancestor({S1: "demo-gone00", S2: None}, [S1, S2])
        self.assertEqual((missing["status"], missing["reason"]), ("unavailable", "missing_parent"))

    def test_stage_anchor_claimed_or_implicit(self):
        self.task(S1)
        fx.gate(self.conn, S1, 1, 10, "implementing")
        self.filing()
        payload = self.report()
        [owner] = self.item(payload)["owners"]
        self.assertEqual((owner["stage_anchor"]["status"], owner["stage_anchor"]["value"]),
                         ("claimed", {"task_id": S1, "note_index": 1}))
        self.assertEqual(payload["visits"][owner["visit"]]["owned_responses"], 1)

    def test_implicit_stage_anchor_and_visit_cost(self):
        self.task(P, process="planned")
        self.task(S1, parent=P, start=5, park=20)
        self.filing(seconds=50)
        payload = self.report()
        [owner] = self.item(payload)["owners"]
        self.assertEqual((owner["task_id"], owner["stage"]), (P, "implementing"))
        self.assertEqual((owner["stage_anchor"]["status"], owner["stage_anchor"]["basis"]["rule"]),
                         ("inferred", "implicit_implementing"))
        visit = payload["visits"][owner["visit"]]
        self.assertEqual((visit["stage_implicit"], visit["stage_open_note"], visit["owned_responses"]), (1, None, 1))

    def test_unstaged_owner_has_no_visit(self):
        self.task(S1)
        self.filing()
        payload = self.report()
        [owner] = self.item(payload)["owners"]
        self.assertEqual((owner["stage"], owner["stage_anchor"], owner["visit"]), ("unstaged", None, None))
        self.assertEqual(payload["visits"], {})

    def test_visit_cost_is_unsplit_and_charged_once(self):
        fx.task(self.conn, P)
        self.task(S1, parent=P)
        fx.gate(self.conn, S1, 1, 1, "implementing")
        fx.turn(self.conn, 1, "claude-code", "rep", "own-a", 1, 10, uncached=100, output=5)
        fx.turn(self.conn, 1, "claude-code", "rep", "own-b", 2, 20, uncached=200, output=7, prompt=3)
        self.task(S2, parent=P, start=30, park=45)
        fx.turn(self.conn, 1, "claude-code", "rep", "shr-c", 3, 40, uncached=300, output=11)
        fx.call(self.conn, 1, "claude-code", "rep", "shr-c", "c-c", 40)
        fx.call(self.conn, 1, "claude-code", "rep", "shr-c", "c-c2", 40, offset_ms=1)
        fx.occurrence(self.conn, 0, 42, "created", REP)
        fx.occurrence(self.conn, 1, 43, "recurrence", REP)
        payload = self.report()
        [visit] = [v for v in payload["visits"].values() if v["task_id"] == S1]
        self.assertEqual((visit["owned_responses"], visit["shared_responses"]), (2, 1))
        self.assertEqual(visit["owned"], {"uncached_tokens": 300, "output_tokens": 12, "billing": 312})
        self.assertEqual(visit["owned_plus_shared"], {"uncached_tokens": 600, "output_tokens": 23, "billing": 623})
        self.assertEqual(len([v for v in payload["visits"].values() if v["task_id"] == S1]), 1)

    def test_same_open_time_gates_get_distinct_keys(self):
        self.task(S1)
        for note_index, stage in ((1, "scoped"), (2, "designed"), (3, "planned"), (4, "implementing")):
            fx.gate(self.conn, S1, note_index, 10, stage)
        self.filing()
        [owner] = self.item()["owners"]
        self.assertEqual(owner["visit"], f"{S1}:implementing:{at(10)}:4")
        self.task(S2, start=60)
        fx.gate(self.conn, S2, 1, 61, "implementing")
        fx.turn(self.conn, 1, "claude-code", "rep", "r9", 9, 70, prompt=1)
        fx.call(self.conn, 1, "claude-code", "rep", "r9", "c-r9", 70)
        fx.occurrence(self.conn, 5, 75, "recurrence", REP)
        owners = [o for o in self.report()["occurrences"][1]["candidates"]["items"][0]["owners"]]
        self.assertIn(f"{S2}:implementing:{at(61)}", [o["visit"] for o in owners])

    def test_repeated_stage_visits_are_separate(self):
        self.task(S1)
        fx.gate(self.conn, S1, 1, 10, "implementing")
        fx.turn(self.conn, 1, "claude-code", "rep", "early", 1, 15, prompt=1)
        fx.gate(self.conn, S1, 2, 20, "verified")
        fx.gate(self.conn, S1, 3, 30, "implementing")
        fx.turn(self.conn, 1, "claude-code", "rep", "late", 2, 40, prompt=1)
        fx.call(self.conn, 1, "claude-code", "rep", "early", "c-e", 15)
        fx.call(self.conn, 1, "claude-code", "rep", "late", "c-l", 40)
        fx.occurrence(self.conn, 0, 16, "created", REP)
        fx.occurrence(self.conn, 4, 41, "recurrence", REP)
        visits = self.report()["visits"]
        self.assertEqual(sorted(visits), [f"{S1}:implementing:{at(10)}", f"{S1}:implementing:{at(30)}"])
        self.assertEqual([v["owned_responses"] for _, v in sorted(visits.items())], [1, 1])

    def test_unrecorded_codex_usage_is_counted(self):
        fx.source(self.conn, 7, "codex", "cx", usage_source="none")
        self.task(S1, key="codex:cx")
        fx.gate(self.conn, S1, 1, 10, "implementing")
        self.filing(file_id=7, harness="codex", sid="cx", report_key="codex:cx")
        payload = self.report()
        [owner] = self.item(payload)["owners"]
        self.assertEqual(payload["visits"][owner["visit"]]["usage_unrecorded_responses"], 1)


class Render(TraceCase):
    def test_render_shows_shared_owners_separately(self):
        fx.index(self.conn)
        self.reporting_source()
        fx.task(self.conn, P)
        for sibling in (S1, S2):
            fx.task(self.conn, sibling, parent=P)
            fx.lifecycle(self.conn, sibling, 0, 0, "start", REP)
        fx.turn(self.conn, 1, "claude-code", "rep", "r1", 1, 50, prompt=10)
        fx.call(self.conn, 1, "claude-code", "rep", "r1", "c1", 50)
        fx.occurrence(self.conn, 0, 55, "created", REP)
        lines = trace.render(self.report()).splitlines()
        owner_lines = [line for line in lines if "owner" in line and (S1 in line or S2 in line)]
        self.assertEqual(len(owner_lines), 2)
        self.assertTrue(any(S1 in line and S2 not in line for line in owner_lines))


class Refusals(TraceCase):
    def test_rejects_bad_ids_and_old_evidence(self):
        fx.index(self.conn)
        for task_id in ("demo-ffffff", "x' OR 1=1", "123-abcdef", "a-abcdef", "abcdefghi-abcdef"):
            with self.subTest(task_id=task_id), self.assertRaises(ValueError):
                self.report(task_id)
        fx.task(self.conn, "demo-00000b", evidence=6)
        with self.assertRaisesRegex(ValueError, "obs index"):
            self.report("demo-00000b")


if __name__ == "__main__":
    unittest.main()
