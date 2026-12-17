from support.harness_metadata import DECLARATIONS
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from obs.evidence import authorship
from obs.index import db
from obs.work import names
from obs.outcomes import derive
from obs.outcomes import report
from support.dashboard_fixtures import _insert, add_event, add_file, add_session, add_skill, add_turn
from support.places_fixture import fixed, resolve_run

MAIN = "/c/demo"
WT = MAIN + "/.worktrees/feat"
SPEC = WT + "/docs/specs/a-design.md"
RESOLVER = fixed({"demo": MAIN})


def candidate(conn, file_id, sid, offset, at, verdict, artifact="spec", labels="{}", form="findings",
              harness="claude-code"):
    _insert(conn, "review_candidates", file_id=file_id, harness=harness, session_id=sid,
            record_offset=offset, at_ms=at, form=form, verdict=verdict, artifact=artifact,
            artifact_path=None, rubric="p-scale" if labels != "{}" else "none", labels=labels,
            extractor="review-v1")


def write(conn, file_id, sid, call, at, path, status="ok", harness="claude-code"):
    _insert(conn, "file_writes", file_id=file_id, harness=harness, session_id=sid, call_id=call,
            seq=0, at_ms=at, path=path, status=status)


def shell(conn, file_id, sid, call, at, places, cleared=0, harness="claude-code"):
    _insert(conn, "shell_calls", file_id=file_id, harness=harness, session_id=sid, call_id=call, seq=0,
            at_ms=at, cleared=cleared, destinations="[]", extractor="clear-v1", places=json.dumps(places))


def stored(conn, n=1):
    return json.loads(conn.execute("SELECT authorship FROM outcome_rounds WHERE n = ?", (n,)).fetchone()[0])


def credit(conn, n=1):
    """A round's write attribution."""
    return stored(conn, n)["writes"]


def claims(conn, n=1):
    """A round's claim attribution."""
    return stored(conn, n)["claims"]


def tables(conn):
    return {table: conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2, 3").fetchall()
            for table in derive.TABLES}


class Derive(unittest.TestCase):
    def test_relative_paths_are_never_declared(self):  # Review Focus 3
        write(self.conn, 2, "a", "t9", 2100, "rel/x.py")
        shell(self.conn, 2, "a", "b9", 2200, ["rel/checkout"])
        self.conn.execute("UPDATE task_records SET plan = ?", ("rel/plan.md",))
        self.conn.execute("UPDATE review_candidates SET artifact_path = ?", ("rel/review.md",))
        seen = []

        def place(paths):
            seen.extend(paths)
            return RESOLVER(paths)
        derive.derive(self.conn, place, 10_000)
        self.assertNotIn("rel/x.py", seen)
        self.assertTrue(all(os.path.isabs(p) for p in seen), seen)

    def test_a_cold_cache_lookup_inside_derive_joins_its_transaction(self):
        # Review: plan round 1, finding 1. derive holds BEGIN IMMEDIATE while it places paths;
        # an uncached write path makes lookup store answers inside that transaction.
        derive.derive(self.conn, RESOLVER, 10_000)
        expected = tables(self.conn)
        stats = names.Stats()
        place = lambda paths: names.places(self.conn, paths, {}, stats, run=resolve_run({"demo": MAIN}))
        derive.derive(self.conn, place, 10_000)
        self.assertGreater(stats.resolved_now, 0)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM names").fetchone()[0], stats.resolved_now)
        self.assertEqual(tables(self.conn), expected)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.conn = db.open_index(Path(tmp.name) / "obs"); self.addCleanup(self.conn.close)
        c = self.conn
        _insert(c, "task_records", project="demo", task_id="demo-000001", status="doing", title="t",
                started_ms=1000, child_count=0, indexed_at_ms=0, spec="docs/specs/a-design.md")
        add_event(c, "demo-000001", 0, 1000, "start", key="claude-code:a")
        add_event(c, "demo-000001", 1, 2500, "park", key="claude-code:a")      # parked for review
        add_event(c, "demo-000001", 2, 3100, "resume", key="claude-code:a")
        add_file(c, 1, "claude-code"); add_file(c, 2, "claude-code"); add_file(c, 3, "codex")
        # The resumed session's older copy has the lower file id and is superseded by `a`. It was
        # cut before the write's result arrived: its copy of the write is still `unknown`.
        add_session(c, 1, "claude-code", "a-old", "demo", 1000, 3500, worktree="feat", cwd=WT,
                    superseded_by="a")
        add_session(c, 2, "claude-code", "a", "demo", 1000, 9000, worktree="feat", cwd=WT,
                    waits=json.dumps([[2900, 3000], [4900, 5000]]))
        write(c, 1, "a-old", "t1", 2000, SPEC, status="unknown")
        write(c, 2, "a", "t1", 2000, SPEC)
        add_turn(c, 2, "claude-code", "a", "r1", 1, 1500, model="opus")
        add_turn(c, 2, "claude-code", "a", "r2", 2, 4000, model="sonnet")
        add_skill(c, 2, "claude-code", "a", "r2", "k1", 4000, "tdd")
        candidate(c, 1, "a-old", 10, 3000, "revise", labels='{"P1": 2}')
        candidate(c, 2, "a", 10, 3000, "revise", labels='{"P1": 2}')
        candidate(c, 2, "a", 20, 5000, "accept", form="pending")

    def test_series_across_a_park_with_canonical_sessions_and_interval_configuration(self):
        counts = derive.derive(self.conn, RESOLVER, 10_000)
        self.assertEqual((counts["series"], counts["rounds"], counts["unplaced"]), (1, 2, 0))
        self.assertEqual(self.conn.execute("SELECT source, complete, rounds FROM outcome_series").fetchall(),
                         [("inferred", 1, 2)])
        first = credit(self.conn)
        # The canonical copy's settled write is kept, once; the stale `unknown` copy is not.
        self.assertEqual((first["authors"], first["unresolved"]), (["claude-code:a"], 0))
        self.assertEqual(first["factors"]["harness"], {"state": "attributed", "values": ["claude-code"]})
        self.assertEqual(first["factors"]["model"], {"state": "attributed", "values": ["opus"]})
        self.assertEqual(first["factors"]["skill:tdd"]["values"], [False])

    def test_a_stale_copy_with_the_higher_file_id_loses_to_the_settled_row(self):
        add_file(self.conn, 4, "claude-code")
        add_session(self.conn, 4, "claude-code", "a-older", "demo", 1000, 2200, worktree="feat", cwd=WT,
                    superseded_by="a")
        write(self.conn, 4, "a-older", "t1", 2000, SPEC, status="unknown")
        derive.derive(self.conn, RESOLVER, 10_000)
        first = credit(self.conn)
        self.assertEqual((first["authors"], first["unresolved"], first["factors"]["harness"]["state"]),
                         (["claude-code:a"], 0, "attributed"))

    def test_self_superseded_moved_copy_does_not_mask_cross_session_resume(self):
        add_file(self.conn, 4, "claude-code", missing_since=500)
        add_session(self.conn, 4, "claude-code", "a-old", "demo", 1000, 3500, worktree="feat", cwd=WT,
                    superseded_by="a-old")
        self.assertEqual(derive.canonical_sessions(self.conn)["claude-code:a-old"], "claude-code:a")
        derive.derive(self.conn, RESOLVER, 10_000)
        first = credit(self.conn)
        self.assertEqual((first["authors"], first["unresolved"]), (["claude-code:a"], 0))

    def test_live_session_with_forked_segment_keeps_its_own_canonical_identity(self):
        add_file(self.conn, 5, "claude-code")
        add_session(self.conn, 5, "claude-code", "a-fork", "demo", 1000, 2200, worktree="feat", cwd=WT)
        for fid in (0, 4):
            with self.subTest(fid=fid):
                self.conn.execute("DELETE FROM sessions WHERE file_id IN (0, 4)")
                self.conn.execute("DELETE FROM files WHERE file_id IN (0, 4)")
                add_file(self.conn, fid, "claude-code", missing_since=500)
                add_session(self.conn, fid, "claude-code", "a", "demo", 1000, 1800, worktree="feat", cwd=WT,
                            superseded_by="a-fork")
                self.assertEqual(derive.canonical_sessions(self.conn)["claude-code:a"], "claude-code:a")
                derive.derive(self.conn, RESOLVER, 10_000)
                self.assertEqual(credit(self.conn)["authors"], ["claude-code:a"])
                self.assertEqual([p["session"] for p in claims(self.conn)["participants"]], ["claude-code:a"])

    def test_a_relative_path_the_adapter_could_not_base_is_an_unresolved_write(self):
        # The adapter bases a relative patch path on the directory current at the write;
        # one still relative had none. The session's first directory is never used for it.
        for cwd in (MAIN, WT, None):
            with self.subTest(cwd=cwd):
                self.conn.execute("DELETE FROM sessions WHERE session_id = 'c'")
                self.conn.execute("DELETE FROM file_writes WHERE session_id = 'c'")
                add_session(self.conn, 3, "codex", "c", "demo", 1000, 9000, worktree="feat", cwd=cwd)
                write(self.conn, 3, "c", "p1", 2500, "docs/specs/a-design.md", harness="codex")
                derive.derive(self.conn, RESOLVER, 10_000)
                first = credit(self.conn)
                self.assertEqual((first["authors"], first["unresolved"]), (["claude-code:a"], 1))

    def test_a_based_patch_path_in_the_worktree_is_located_there(self):
        add_session(self.conn, 3, "codex", "c", "demo", 1000, 9000, worktree="main", cwd=MAIN)
        write(self.conn, 3, "c", "p1", 2500, SPEC, harness="codex")
        derive.derive(self.conn, RESOLVER, 10_000)
        first = credit(self.conn)
        self.assertEqual((first["authors"], first["factors"]["harness"]["state"]),
                         (["claude-code:a", "codex:c"], "mixed"))

    def test_a_write_no_checkout_holds_is_not_this_artifact(self):
        write(self.conn, 2, "a", "t2", 2600, "/tmp/scratch/docs/specs/a-design.md")
        derive.derive(self.conn, RESOLVER, 10_000)
        first = credit(self.conn)
        self.assertEqual((first["authors"], first["unresolved"], first["factors"]["harness"]["state"]),
                         (["claude-code:a"], 0, "attributed"))

    def test_a_write_at_the_previous_arrival_belongs_to_the_earlier_round_only(self):
        add_session(self.conn, 3, "codex", "c", "demo", 1000, 9000, worktree="feat", cwd=WT)
        write(self.conn, 3, "c", "p1", 3000, SPEC, harness="codex")
        derive.derive(self.conn, RESOLVER, 10_000)
        self.assertEqual(credit(self.conn, 1)["authors"], ["claude-code:a", "codex:c"])
        self.assertEqual(credit(self.conn, 2)["authors"], [])

    def test_failed_write_is_ignored_and_unknown_write_is_unresolved(self):
        add_session(self.conn, 3, "codex", "c", "demo", 1000, 9000, worktree="feat", cwd=WT)
        write(self.conn, 3, "c", "p1", 2500, SPEC, status="failed", harness="codex")
        derive.derive(self.conn, RESOLVER, 10_000)
        self.assertEqual(credit(self.conn)["factors"]["harness"]["state"], "attributed")
        write(self.conn, 3, "c", "p2", 2600, SPEC, status="unknown", harness="codex")
        derive.derive(self.conn, RESOLVER, 10_000)
        self.assertEqual((credit(self.conn)["unresolved"], credit(self.conn)["factors"]["harness"]["state"]),
                         (1, "incomplete"))

    def test_a_claimant_the_index_holds_no_session_for(self):
        # A stamped claim from a session this index never read takes the task over and hands it back.
        add_event(self.conn, "demo-000001", 3, 4000, "resume", key="codex:ghost")
        add_event(self.conn, "demo-000001", 4, 4500, "resume", key="claude-code:a")
        counts = derive.derive(self.conn, RESOLVER, 10_000)
        self.assertEqual((counts["series"], counts["rounds"], counts["unplaced"]), (1, 2, 0))
        self.assertEqual(credit(self.conn, 2)["authors"], [])

    def test_a_task_link_is_normalized_before_attribution(self):
        self.conn.execute("UPDATE task_records SET spec = './docs/specs/x/../a-design.md'")
        derive.derive(self.conn, RESOLVER, 10_000)
        self.assertEqual(credit(self.conn)["authors"], ["claude-code:a"])
        self.conn.execute("UPDATE task_records SET spec = '../elsewhere/a-design.md'")
        derive.derive(self.conn, RESOLVER, 10_000)
        self.assertEqual((credit(self.conn)["authors"], credit(self.conn)["reason"]), ([], "no_path"))

    def test_the_tasks_own_spec_and_plan_paths_reach_both_attributions(self):
        seen = []
        real = authorship.attribute, authorship.claimed

        def attribute(*args, own):
            seen.append(("writes", own)); return real[0](*args, own=own)

        def claimed(*args, own):
            seen.append(("claims", own)); return real[1](*args, own=own)

        self.conn.execute("UPDATE task_records SET plan = 'docs/superpowers/plans/p.md'")
        with patch.object(authorship, "attribute", attribute), patch.object(authorship, "claimed", claimed):
            derive.derive(self.conn, RESOLVER, 10_000)
        own = frozenset({"docs/specs/a-design.md", "docs/superpowers/plans/p.md"})
        self.assertEqual(set(seen), {("writes", own), ("claims", own)})

    def test_unplaced_candidate_and_recorded_series(self):
        candidate(self.conn, 2, "a", 30, 500, "revise", labels='{"P2": 1}')   # before any claim
        _insert(self.conn, "task_commands", file_id=2, harness="claude-code", session_id="a", call_id="n1",
                seq=0, at_ms=3050, verb="review", task_id="demo-000001", status="ok")
        add_event(self.conn, "demo-000001", 3, 3060, "review", state="revise", detail=json.dumps(
            {"artifact": "spec", "round": 1, "verdict": "revise", "findings": {"P1": 2}, "reviewer": "codex/x"}))
        counts = derive.derive(self.conn, RESOLVER, 10_000)
        self.assertEqual(self.conn.execute("SELECT reason FROM outcome_unplaced").fetchall(), [("no_task",)])
        # One source per series: the recorded note is the series; the unrecorded 5000
        # acceptance arrives after the last recorded round, so it neither counts nor truncates.
        self.assertEqual(self.conn.execute("SELECT source, complete, reason, rounds FROM outcome_series").fetchall(),
                         [("recorded", 1, None, 1)])
        self.assertEqual(self.conn.execute("SELECT recipient, evidence FROM outcome_rounds").fetchall(),
                         [("claude-code:a", "claimed")])
        self.assertEqual(counts["unplaced"], 1)

    def test_a_failed_note_command_names_no_recipient(self):
        _insert(self.conn, "task_commands", file_id=2, harness="claude-code", session_id="a", call_id="n1",
                seq=0, at_ms=3050, verb="review", task_id="demo-000001", status="failed")
        add_event(self.conn, "demo-000001", 3, 3060, "review", state="revise", detail=json.dumps(
            {"artifact": "spec", "round": 1, "verdict": "revise", "findings": {"P1": 2}, "reviewer": "codex/x"}))
        derive.derive(self.conn, RESOLVER, 10_000)
        self.assertEqual(self.conn.execute("SELECT complete, reason FROM outcome_series").fetchall(),
                         [(0, "unmatched_arrival")])
        self.assertEqual(self.conn.execute("SELECT recipient FROM outcome_rounds").fetchall(), [(None,)])

    def test_an_unrecorded_earlier_review_truncates_the_recorded_series(self):
        candidate(self.conn, 2, "a", 5, 2000, "revise", labels='{"P2": 1}')
        _insert(self.conn, "task_commands", file_id=2, harness="claude-code", session_id="a", call_id="n1",
                seq=0, at_ms=3050, verb="review", task_id="demo-000001", status="ok")
        add_event(self.conn, "demo-000001", 3, 3060, "review", state="revise", detail=json.dumps(
            {"artifact": "spec", "round": 1, "verdict": "revise", "findings": {"P1": 2}, "reviewer": "codex/x"}))
        derive.derive(self.conn, RESOLVER, 10_000)
        self.assertEqual(self.conn.execute("SELECT source, complete, reason FROM outcome_series").fetchall(),
                         [("recorded", 0, "unmatched_candidate")])

    def test_a_session_started_in_the_main_checkout_writing_the_worktree_by_path_is_the_author(self):
        # The pilot's defect: a flow session starts in the main checkout and writes the
        # spec in .worktrees/feat by path; the write places it in the worktree.
        self.conn.execute("UPDATE sessions SET worktree = 'main', cwd = ?", (MAIN,))
        bundle = derive.load(self.conn, RESOLVER, 10_000)
        self.assertEqual(bundle["places"]["claude-code:a"],
                         [(1000, ("demo", "main")), (2000, ("demo", "feat"))])
        self.assertEqual(derive.placed(bundle, "claude-code:a", (1000, 3000)),
                         {("demo", "main"), ("demo", "feat")})
        derive.derive(self.conn, RESOLVER, 10_000)
        first = credit(self.conn)
        self.assertEqual((first["authors"], first["factors"]["harness"]["state"]),
                         (["claude-code:a"], "attributed"))

    def test_shell_directories_place_a_session_by_their_time(self):
        self.conn.execute("UPDATE sessions SET worktree = 'main', cwd = ?", (MAIN,))
        # the superseded copy's row is the canonical session's placement
        shell(self.conn, 1, "a-old", "b1", 1500, [MAIN, WT], cleared=1)
        bundle = derive.load(self.conn, RESOLVER, 10_000)
        self.assertEqual(bundle["places"]["claude-code:a"],
                         [(1000, ("demo", "main")), (1500, ("demo", "main")), (1500, ("demo", "feat")),
                          (2000, ("demo", "feat"))])
        # after the call, the last placement before an interval is the worktree
        self.assertEqual(derive.placed(bundle, "claude-code:a", (1600, 1900)), {("demo", "feat")})

    def test_load_declares_each_distinct_directory_and_file_once_per_call(self):
        path = WT + "/src/x.py"
        shell(self.conn, 2, "a", "b1", 1500, [WT], cleared=1)
        write(self.conn, 2, "a", "w1", 1500, path)
        write(self.conn, 2, "a", "w2", 1600, path)
        plan = MAIN + "/docs/plans/p.md"
        cited = WT + "/docs/specs/cited.md"
        self.conn.execute("UPDATE task_records SET spec = ?, plan = ?", (SPEC, plan))
        self.conn.execute("UPDATE review_candidates SET artifact_path = ?", (cited,))
        seen = []

        def place(paths):
            seen.append(paths)
            return RESOLVER(paths)

        bundle = derive.load(self.conn, place, 10_000)
        self.assertEqual(seen, [{WT, SPEC, path, plan, cited}])
        self.assertEqual(bundle["locate"](path), ("demo", "feat", "src/x.py"))
        derive.load(self.conn, place, 10_000)
        self.assertEqual(seen, [{WT, SPEC, path, plan, cited}, {WT, SPEC, path, plan, cited}])

    def test_a_bare_worktrees_directory_places_nothing(self):
        # Places maps `<main>/.worktrees` itself to main; it is no checkout's directory.
        shell(self.conn, 2, "a", "b1", 1500, [MAIN + "/.worktrees", MAIN + "/.worktrees/"], cleared=1)
        bundle = derive.load(self.conn, RESOLVER, 10_000)
        self.assertEqual(bundle["places"]["claude-code:a"], [(1000, ("demo", "feat")), (2000, ("demo", "feat"))])

    def test_a_placement_after_round_one_does_not_widen_its_checkouts(self):
        add_session(self.conn, 3, "codex", "b", "demo", 1000, 9000, worktree="main", cwd=MAIN)
        write(self.conn, 3, "b", "p1", 2500, MAIN + "/.worktrees/y/docs/specs/a-design.md", harness="codex")
        shell(self.conn, 2, "a", "b1", 3500, [MAIN + "/.worktrees/y"], cleared=1)
        bundle = derive.load(self.conn, RESOLVER, 10_000)
        self.assertEqual(derive._checkouts(bundle, "demo-000001", (1000, 3000), "claude-code:a",
                                          bundle["holding"].claimants("demo-000001", *(1000, 3000))),
                         {("demo", "feat")})
        self.assertEqual(derive._checkouts(bundle, "demo-000001", (3001, 5000), "claude-code:a",
                                          bundle["holding"].claimants("demo-000001", *(3001, 5000))),
                         {("demo", "feat"), ("demo", "y")})
        derive.derive(self.conn, RESOLVER, 10_000)
        self.assertEqual((credit(self.conn, 1)["authors"], credit(self.conn, 1)["factors"]["harness"]["state"]),
                         (["claude-code:a"], "attributed"))
        self.assertEqual(credit(self.conn, 2)["authors"], [])

    def test_a_session_placed_in_the_worktree_later_is_screened_only_from_then(self):
        add_session(self.conn, 3, "codex", "c", "demo", 1000, 9000, worktree="main", cwd=MAIN)
        shell(self.conn, 3, "c", "x1", 3500, [MAIN, WT], cleared=0, harness="codex")
        derive.derive(self.conn, RESOLVER, 10_000)
        self.assertEqual(credit(self.conn, 1)["uncleared"], [])
        self.assertEqual(credit(self.conn, 2)["uncleared"], ["codex:c"])

    def test_each_round_stores_both_attributions(self):
        derive.derive(self.conn, RESOLVER, 10_000)
        self.assertEqual(sorted(stored(self.conn)), ["claims", "writes"])
        first = claims(self.conn)
        self.assertEqual((first["version"], first["participants"]),
                         ("claims-v4", [{"session": "claude-code:a", "evidence": "write", "claimant": True}]))
        self.assertEqual((first["factors"]["harness"], first["cross"]["harness"], first["cross"]["model"]),
                         ({"state": "attributed", "values": ["claude-code"]}, "agree", "agree"))

    def test_a_claimants_shell_edit_in_the_worktree_is_claim_attributed(self):
        # The pilot's shape: the spec is revised by a shell edit no structured write records.
        self.conn.execute("DELETE FROM file_writes")
        self.conn.execute("UPDATE sessions SET worktree = 'main', cwd = ?", (MAIN,))
        shell(self.conn, 2, "a", "e1", 2000, [MAIN, WT])                         # cd .worktrees/feat && python edit.py
        derive.derive(self.conn, RESOLVER, 10_000)
        self.assertEqual(credit(self.conn)["factors"]["harness"]["state"], "unknown")
        first = claims(self.conn)
        self.assertEqual(first["participants"],
                         [{"session": "claude-code:a", "evidence": "possible_writer", "claimant": True}])
        self.assertEqual((first["factors"]["harness"], first["factors"]["model"]),
                         ({"state": "attributed", "values": ["claude-code"]},
                          {"state": "attributed", "values": ["opus"]}))
        self.assertEqual(first["cross"]["harness"], "write_unavailable")

    def test_a_shell_call_outside_every_checkout_is_out_of_scope_and_one_with_no_directory_is_placed_by_its_session(self):
        self.conn.execute("DELETE FROM file_writes")
        shell(self.conn, 2, "a", "e1", 2000, ["/elsewhere/x", MAIN + "/.worktrees"])
        shell(self.conn, 2, "a", "e2", 5000, [])
        bundle = derive.load(self.conn, RESOLVER, 10_000)
        self.assertEqual([row["checkouts"] for row in bundle["shells"].rows], [frozenset(), None])
        derive.derive(self.conn, RESOLVER, 10_000)
        self.assertEqual(claims(self.conn, 1)["participants"], [])
        self.assertEqual(claims(self.conn, 2)["participants"],
                         [{"session": "claude-code:a", "evidence": "possible_writer", "claimant": True}])

    def test_a_reading_subagent_inheriting_the_claim_is_no_participant(self):
        add_file(self.conn, 4, "claude-code")
        add_session(self.conn, 4, "claude-code", "rev", "demo", 1500, 2800, worktree="feat", cwd=WT,
                    parent="a", subagent=1)
        add_turn(self.conn, 4, "claude-code", "rev", "q1", 1, 1600, model="haiku")
        shell(self.conn, 4, "rev", "r1", 1700, [WT], cleared=1)
        bundle = derive.load(self.conn, RESOLVER, 10_000)
        self.assertIn("claude-code:rev", bundle["holding"].claimants("demo-000001", 1000, 3000))
        derive.derive(self.conn, RESOLVER, 10_000)
        first = claims(self.conn)
        self.assertEqual([p["session"] for p in first["participants"]], ["claude-code:a"])
        self.assertEqual(first["factors"]["model"], {"state": "attributed", "values": ["opus"]})
        # nor does an uncleared command (the gate, a test run) beside the session that wrote
        shell(self.conn, 4, "rev", "r2", 1800, [WT], cleared=0)
        derive.derive(self.conn, RESOLVER, 10_000)
        self.assertEqual([p["session"] for p in claims(self.conn)["participants"]], ["claude-code:a"])
        self.assertEqual(claims(self.conn)["factors"]["model"], {"state": "attributed", "values": ["opus"]})

    def test_task_outcome_row(self):
        add_event(self.conn, "demo-000001", 3, 6000, "close", key="claude-code:a", state="done")
        write(self.conn, 2, "a", "t9", 5500, WT + "/src/x.py")
        counts = derive.derive(self.conn, RESOLVER, 6000 + 31 * 86_400_000)
        first_close, complete, stored_credit = self.conn.execute(
            "SELECT first_close_ms, window_complete, authorship FROM outcome_tasks").fetchone()
        self.assertEqual((first_close, complete, counts["tasks"]), (6000, 1, 1))
        found = json.loads(stored_credit)
        self.assertEqual(found["claims"]["factors"]["harness"]["state"], "attributed")
        self.assertEqual(found["claims"]["participants"],
                         [{"session": "claude-code:a", "evidence": "write", "claimant": True}])
        # Task authorship is the implementation rule over the whole task: the spec write at
        # 2000 is the task's own spec, no implementation work; the code write is.
        self.assertEqual((found["writes"]["authors"], found["writes"]["factors"]["harness"]["state"]),
                         (["claude-code:a"], "attributed"))

    def test_gate_record_recovery_is_excluded_on_each_derivation(self):
        add_event(self.conn, "demo-000001", 3, 6000, "close", key="claude-code:a", state="done")
        add_event(self.conn, "demo-000001", 4, 7000, "resume", key="claude-code:a")
        add_event(self.conn, "demo-000001", 5, 7000, "gate", state="implementing",
                  detail="— reopened: verified gate recorded commit f5eaf94 instead of the required content fingerprint")
        add_event(self.conn, "demo-000001", 6, 7000, "close", key="claude-code:a", state="done")
        now = 6000 + 31 * 86_400_000
        derive.derive(self.conn, RESOLVER, now)
        self.assertEqual(self.conn.execute(
            "SELECT first_close_ms, window_complete, reopens, reopens_excluded FROM outcome_tasks").fetchall(),
                         [(6000, 1, 0, 1)])
        first = tables(self.conn)
        derive.derive(self.conn, RESOLVER, now)
        self.assertEqual(tables(self.conn), first)

    def test_task_authorship_runs_from_the_first_start_to_the_first_eligible_close(self):
        add_event(self.conn, "demo-000001", 3, 6000, "close", key="claude-code:a", state="done")
        add_event(self.conn, "demo-000001", 4, 7000, "start", key="claude-code:a")
        add_event(self.conn, "demo-000001", 5, 8000, "close", key="claude-code:a", state="done")
        write(self.conn, 2, "a", "t9", 5500, WT + "/src/x.py")
        write(self.conn, 2, "a", "t10", 7500, WT + "/src/y.py")
        seen = []
        real = authorship.attribute

        def attribute(kind, task_id, interval, *args, own):
            seen.append((kind, interval)); return real(kind, task_id, interval, *args, own=own)

        with patch.object(authorship, "attribute", attribute):
            derive.derive(self.conn, RESOLVER, 10_000)
        self.assertIn(("impl", (1000, 6000)), seen)
        self.assertEqual(self.conn.execute(
            "SELECT first_close_ms, window_complete, reopens, reopens_excluded FROM outcome_tasks").fetchall(),
                         [(6000, 0, 1, 0)])

    def test_an_unstamped_start_note_opens_the_task_interval(self):
        # Before stamped notes a start carries no session: it makes no claim window, yet it
        # is the task's first start.
        add_event(self.conn, "demo-000001", 3, 6000, "close", key="claude-code:a", state="done")
        self.conn.execute("UPDATE task_events SET at_ms = 500, session_key = NULL WHERE note_index = 0")
        self.conn.execute("UPDATE task_records SET started_ms = NULL")
        seen = []
        real = authorship.attribute

        def attribute(kind, task_id, interval, *args, own):
            seen.append((kind, interval)); return real(kind, task_id, interval, *args, own=own)

        with patch.object(authorship, "attribute", attribute):
            derive.derive(self.conn, RESOLVER, 10_000)
        self.assertIn(("impl", (500, 6000)), seen)

    def test_the_first_known_start_is_stored(self):
        add_event(self.conn, "demo-000001", 3, 6000, "close", key="claude-code:a", state="done")
        self.conn.execute("UPDATE task_events SET at_ms = 500, session_key = NULL WHERE note_index = 0")
        derive.derive(self.conn, RESOLVER, 10_000)
        self.assertEqual(self.conn.execute("SELECT first_start_ms FROM outcome_tasks").fetchall(), [(500,)])

    def test_a_task_with_no_known_start_stores_null_and_attributes_from_its_close(self):
        # No record start, no claim window, no start note: the stored start stays unknown,
        # while the attribution interval still falls back to the close.
        add_event(self.conn, "demo-000001", 3, 6000, "close", key="claude-code:a", state="done")
        self.conn.execute("DELETE FROM task_events WHERE kind IN ('start', 'park', 'resume')")
        self.conn.execute("UPDATE task_records SET started_ms = NULL")
        seen = []
        real = authorship.attribute

        def attribute(kind, task_id, interval, *args, own):
            seen.append((kind, interval)); return real(kind, task_id, interval, *args, own=own)

        with patch.object(authorship, "attribute", attribute):
            derive.derive(self.conn, RESOLVER, 10_000)
        self.assertIn(("impl", (6000, 6000)), seen)
        self.assertEqual(self.conn.execute(
            "SELECT first_close_ms, first_start_ms FROM outcome_tasks").fetchall(), [(6000, None)])

    def test_a_task_with_no_eligible_close_has_no_outcome_row(self):
        add_event(self.conn, "demo-000001", 3, 6000, "close", key="claude-code:a", state="dropped")
        add_event(self.conn, "demo-000001", 4, 6500, "close", key="claude-code:a", detail="ambiguous")
        derive.derive(self.conn, RESOLVER, 10_000)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM outcome_tasks").fetchone()[0], 0)

    def test_a_stale_task_record_has_no_outcome_row(self):
        # A record the tasks CLI no longer lists (a renamed prefix) stays out of the outcome data.
        add_event(self.conn, "demo-000001", 3, 6000, "close", key="claude-code:a", state="done")
        self.conn.execute("UPDATE task_records SET missing_since_ms = 5 WHERE task_id = 'demo-000001'")
        self.assertEqual(derive.derive(self.conn, RESOLVER, 10_000)["tasks"], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM outcome_tasks").fetchone()[0], 0)

    def test_dispositions_of_the_last_verified_gate_before_the_close(self):
        add_event(self.conn, "demo-000001", 3, 5000, "gate", state="verified",
                  detail="tree:" + "a" * 40 + " — checks: ok; review: important addressed x; reviewer: codex/x")
        add_event(self.conn, "demo-000001", 4, 6000, "close", key="claude-code:a", state="done")
        derive.derive(self.conn, RESOLVER, 10_000)
        self.assertEqual(json.loads(self.conn.execute("SELECT dispositions FROM outcome_tasks").fetchone()[0]),
                         {"important_addressed": 1, "important_deferred": 0,
                          "minor_addressed": 0, "minor_deferred": 0})

    def test_an_unparsed_verified_review_is_stored_as_unparsed(self):
        add_event(self.conn, "demo-000001", 3, 5000, "gate", state="verified",
                  detail="tree:" + "a" * 40 + " — checks: ok; review: P1 fixed; reviewer: codex/x")
        add_event(self.conn, "demo-000001", 4, 6000, "close", key="claude-code:a", state="done")
        derive.derive(self.conn, RESOLVER, 10_000)
        self.assertEqual(json.loads(self.conn.execute("SELECT dispositions FROM outcome_tasks").fetchone()[0]),
                         "unparsed")

    def test_a_verified_gate_without_a_review_field_is_stored_as_no_verdict(self):
        add_event(self.conn, "demo-000001", 3, 5000, "gate", state="verified",
                  detail="tree:" + "a" * 40 + " — checks: ok; reviewer: codex/x")
        add_event(self.conn, "demo-000001", 4, 6000, "close", key="claude-code:a", state="done")
        derive.derive(self.conn, RESOLVER, 10_000)
        self.assertEqual(json.loads(self.conn.execute("SELECT dispositions FROM outcome_tasks").fetchone()[0]),
                         "no_verdict")

    def test_a_verified_gate_deferring_its_review_is_stored_as_review_deferred(self):
        add_event(self.conn, "demo-000001", 3, 5000, "gate", state="verified",
                  detail="tree:" + "a" * 40 + " — checks: ok; review: deferred to demo-0a0b0c; reviewer: none")
        add_event(self.conn, "demo-000001", 4, 6000, "close", key="claude-code:a", state="done")
        derive.derive(self.conn, RESOLVER, 10_000)
        self.assertEqual(json.loads(self.conn.execute("SELECT dispositions FROM outcome_tasks").fetchone()[0]),
                         "review_deferred")

    def test_a_verified_gate_covered_by_another_tasks_review_is_stored_as_review_covered(self):
        add_event(self.conn, "demo-000001", 3, 5000, "gate", state="verified",
                  detail="tree:" + "a" * 40 + " — checks: ok; review: covered by other-0a0b0c impl 1 sha256:"
                         + "b" * 64 + "; reviewer: none")
        add_event(self.conn, "demo-000001", 4, 6000, "close", key="claude-code:a", state="done")
        derive.derive(self.conn, RESOLVER, 10_000)
        self.assertEqual(json.loads(self.conn.execute("SELECT dispositions FROM outcome_tasks").fetchone()[0]),
                         "review_covered")

    def test_links_recorded_beats_judged_and_counts_defects(self):
        add_event(self.conn, "demo-000001", 3, 6000, "close", key="claude-code:a", state="done")
        _insert(self.conn, "task_records", project="demo", task_id="demo-000002", status="todo", title="f",
                created_ms=7000, child_count=0, indexed_at_ms=0)
        _insert(self.conn, "task_records", project="demo", task_id="demo-000003", status="todo", title="g",
                created_ms=8000, child_count=0, indexed_at_ms=0)
        add_event(self.conn, "demo-000002", 0, 7001, "concerns", state="defect",
                  detail=json.dumps({"concerns": "demo-000001", "kind": "defect"}))
        judged = [{"followup": "demo-000002", "concerned": "demo-000001", "kind": "change",
                   "rubric": "followup-rubric-v4", "judge": "j"},
                  {"followup": "demo-000003", "concerned": "demo-000001", "kind": "extension",
                   "rubric": "followup-rubric-v4", "judge": "j"}]
        counts = derive.derive(self.conn, RESOLVER, 10_000, judged)
        links = self.conn.execute("SELECT followup, kind, evidence, conflict FROM outcome_links ORDER BY followup").fetchall()
        self.assertEqual(links, [("demo-000002", "defect", "claimed", 1), ("demo-000003", "extension", "inferred", 0)])
        self.assertEqual(self.conn.execute("SELECT defects, changes, extensions FROM outcome_tasks").fetchone(), (1, 0, 1))
        self.assertEqual(counts["links"], 2)

    def test_a_judged_none_beside_a_recorded_kind_is_a_conflict(self):
        add_event(self.conn, "demo-000001", 3, 6000, "close", key="claude-code:a", state="done")
        _insert(self.conn, "task_records", project="demo", task_id="demo-000002", status="todo", title="f",
                created_ms=7000, child_count=0, indexed_at_ms=0)
        add_event(self.conn, "demo-000002", 0, 7001, "concerns", state="defect",
                  detail=json.dumps({"concerns": "demo-000001", "kind": "defect"}))
        derive.derive(self.conn, RESOLVER, 10_000,
                        [{"followup": "demo-000002", "concerned": "demo-000001", "kind": "none",
                          "rubric": "followup-rubric-v4", "judge": "j"}])
        self.assertEqual(self.conn.execute("SELECT kind, evidence, conflict FROM outcome_links").fetchall(),
                         [("defect", "claimed", 1)])
        self.assertEqual(self.conn.execute("SELECT defects FROM outcome_tasks").fetchone(), (1,))

    def test_links_count_only_within_the_window_and_only_current_rubric_judgments(self):
        add_event(self.conn, "demo-000001", 3, 6000, "close", key="claude-code:a", state="done")
        for task, created in (("demo-000002", 6000 + 31 * 86_400_000), ("demo-000003", 8000),
                              ("demo-000004", 9000), ("demo-000005", 9500)):
            _insert(self.conn, "task_records", project="demo", task_id=task, status="todo", title="f",
                    created_ms=created, child_count=0, indexed_at_ms=0)
        judged = [{"followup": task, "concerned": "demo-000001", "kind": kind, "rubric": rubric, "judge": "j"}
                  for task, kind, rubric in (("demo-000002", "defect", "followup-rubric-v4"),
                                             ("demo-000003", "defect", "followup-rubric-v1"),
                                             ("demo-000004", "none", "followup-rubric-v4"),
                                             ("demo-000005", "change", "followup-rubric-v4"))]
        derive.derive(self.conn, RESOLVER, 10_000, judged)
        # past the window: a link, not counted; an older rubric's judgment and `none`: no link
        self.assertEqual(self.conn.execute("SELECT followup, kind FROM outcome_links ORDER BY 1").fetchall(),
                         [("demo-000002", "defect"), ("demo-000005", "change")])
        self.assertEqual(self.conn.execute("SELECT defects, changes, extensions FROM outcome_tasks").fetchone(), (0, 1, 0))

    def test_derive_is_idempotent_and_records_its_versions(self):
        derive.derive(self.conn, RESOLVER, 10_000)
        first = tables(self.conn)
        derive.derive(self.conn, RESOLVER, 11_000)
        self.assertEqual(tables(self.conn), first)
        versions, counts = self.conn.execute(
            "SELECT versions, counts FROM outcome_derivations WHERE derived_at_ms = 11000").fetchone()
        self.assertEqual(json.loads(versions),
                         {"authorship": "authorship-v4", "claims": "claims-v4", "clear": "clear-v1",
                          "followup": "followup-rubric-v4", "place": "place-v3", "review": "review-v1",
                          "tasks": 2})
        self.assertEqual(json.loads(counts),
                         {"series": 1, "rounds": 2, "unplaced": 0, "disagreements": 0, "tasks": 0, "links": 0})

    def test_a_failed_derivation_leaves_the_previous_tables(self):
        derive.derive(self.conn, RESOLVER, 10_000)
        before = tables(self.conn)
        with patch.object(derive.authorship, "attribute", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                derive.derive(self.conn, RESOLVER, 11_000)
        self.assertEqual(tables(self.conn), before)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM outcome_derivations").fetchone()[0], 1)
        self.assertFalse(self.conn.in_transaction)

    def test_rederivation_restores_reporting(self):
        derive.derive(self.conn, RESOLVER, 10_000)
        self.conn.execute("UPDATE outcome_derivations SET versions = ?",
                          (json.dumps({"tasks": 2, "authorship": "authorship-v3", "claims": "claims-v3"}),))
        with self.assertRaisesRegex(ValueError, "run obs index"):
            report.report(self.conn, declarations=DECLARATIONS)
        derive.derive(self.conn, RESOLVER, 11_000)
        versions = json.loads(self.conn.execute(
            "SELECT versions FROM outcome_derivations ORDER BY derived_at_ms DESC LIMIT 1").fetchone()[0])
        self.assertEqual((versions["authorship"], versions["claims"]), ("authorship-v4", "claims-v4"))
        self.assertEqual(report.report(self.conn, declarations=DECLARATIONS)["measures"]["m1"]["series"], 1)


class MigrationPaths(unittest.TestCase):
    def derive_path(self, root, relative, *, with_shell=False, via="root"):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        conn = db.open_index(Path(tmp.name) / "obs"); self.addCleanup(conn.close)
        _insert(conn, "task_records", project="demo", task_id="demo-000001", status="done", title="t",
                started_ms=1000, child_count=0, indexed_at_ms=0)
        add_event(conn, "demo-000001", 0, 1000, "start", key="claude-code:a")
        add_event(conn, "demo-000001", 1, 4000, "close", key="claude-code:a", state="done")
        add_file(conn, 1, "claude-code")
        # Only the write places this claimant: neither cwd nor shell directories can do it.
        add_session(conn, 1, "claude-code", "a", None, 1000, 4000, cwd=None)
        add_turn(conn, 1, "claude-code", "a", "r1", 1, 1500, model="opus")
        path = root + "/" + relative
        write(conn, 1, "a", "w1", 2000, path)
        if with_shell:
            shell(conn, 1, "a", "s1", 2100, [])
        candidate(conn, 1, "a", 10, 3000, "accept", artifact="impl")

        def place(paths):
            self.assertEqual(set(paths), {path})
            return names.Places({path: {"kind": "path", "status": "resolved", "prefix": "demo",
                                       "root": MAIN if via == "records" else root,
                                       "via": via, "location": root, "relpath": relative}})

        derive.derive(conn, place, 10_000)
        task = json.loads(conn.execute("SELECT authorship FROM outcome_tasks").fetchone()[0])
        return task, stored(conn)

    def test_relocated_documents_keep_exclusion_and_shell_placement(self):
        before = self.derive_path(MAIN, "docs/notes/brief.md", with_shell=True)
        after = self.derive_path("/records/demo", "docs/notes/brief.md", with_shell=True, via="records")
        self.assertEqual(before, after)
        for result in (*before, *after):
            self.assertEqual(result["writes"]["authors"], [])
            self.assertEqual(result["writes"]["unresolved"], 0)
            self.assertEqual(result["claims"]["participants"],
                             [{"session": "claude-code:a", "evidence": "possible_writer", "claimant": True}])

    def test_overlay_guides_and_tools_are_implementation(self):
        for relative in ("AGENTS.md", "identity.toml", "tools/run.py"):
            with self.subTest(relative=relative):
                for result in self.derive_path("/overlay/demo", relative):
                    self.assertEqual(result["writes"]["authors"], ["claude-code:a"])
                    self.assertEqual(result["claims"]["participants"],
                                     [{"session": "claude-code:a", "evidence": "write", "claimant": True}])


class Placed(unittest.TestCase):
    A, B, C = ("demo", "main"), ("demo", "a"), ("demo", "b")

    def test_inside_the_interval_plus_the_last_placement_before_it(self):
        bundle = {"places": {"s": [(1000, self.A), (2000, self.B), (5000, self.C)]}}
        self.assertEqual(derive.placed(bundle, "s", (1500, 3000)), {self.A, self.B})
        self.assertEqual(derive.placed(bundle, "s", (2500, 3000)), {self.B})
        self.assertEqual(derive.placed(bundle, "s", (2000, 5000)), {self.B, self.A, self.C})
        self.assertEqual(derive.placed(bundle, "s", (6000, 7000)), {self.C})

    def test_a_placement_after_the_interval_never_counts(self):
        bundle = {"places": {"s": [(5000, self.C)]}}
        self.assertEqual(derive.placed(bundle, "s", (1000, 3000)), frozenset())

    def test_a_session_with_no_placements_is_placed_nowhere(self):
        self.assertEqual(derive.placed({"places": {}}, "s", (1000, 3000)), frozenset())


class Spans(unittest.TestCase):
    DAY = derive._Spans.WIDTH

    def test_overlap_is_inclusive_at_both_ends(self):
        spans = derive._Spans({"a": (100, 200), "b": (201, 300), "c": (50, 99)})
        self.assertEqual(spans.overlapping(200, 200), {"a"})
        self.assertEqual(spans.overlapping(99, 100), {"a", "c"})
        self.assertEqual(spans.overlapping(301, 400), set())

    def test_long_spans_and_long_intervals_cross_buckets(self):
        day = self.DAY
        spans = derive._Spans({"long": (0, 40 * day), "late": (30 * day + 5, 30 * day + 9),
                               "edge": (day - 1, day), "far": (90 * day, 90 * day)})
        self.assertEqual(spans.overlapping(20 * day, 20 * day), {"long"})
        self.assertEqual(spans.overlapping(day, day), {"long", "edge"})
        self.assertEqual(spans.overlapping(30 * day + 9, 89 * day), {"long", "late"})
        self.assertEqual(spans.overlapping(41 * day, 95 * day), {"far"})

    def test_matches_a_scan_of_every_span(self):
        day = self.DAY
        found = {f"s{i}": (start, start + (i * 7919) % (3 * day))
                 for i, start in enumerate(range(0, 20 * day, day // 3 + 17))}
        spans = derive._Spans(found)
        for start in range(-day, 22 * day, day // 2 + 31):
            for length in (0, 1, day // 5, 2 * day, 9 * day):
                end = start + length
                self.assertEqual(spans.overlapping(start, end),
                                 {key for key, (s, e) in found.items() if s <= end and e >= start})


class ScopedAttribution(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conn = db.open_index(Path(tmp.name) / "obs")
        self.addCleanup(self.conn.close)
        c = self.conn
        _insert(c, "task_records", project="demo", task_id="demo-000001", status="doing", title="t",
                started_ms=1000, child_count=0, indexed_at_ms=0, spec="docs/specs/a-design.md")
        add_event(c, "demo-000001", 0, 1000, "start", key="claude-code:a")
        add_file(c, 1, "claude-code")
        add_file(c, 2, "codex")
        add_session(c, 1, "claude-code", "a", "demo", 1000, 9000, worktree="feat", cwd=WT)
        add_turn(c, 1, "claude-code", "a", "r1", 1, 1500, model="opus")
        # An unrelated project session active in the exact same interval.
        add_session(c, 2, "codex", "other", "other", 1000, 9000, worktree="main", cwd="/c/other")
        add_turn(c, 2, "codex", "other", "r2", 1, 1500, model="gpt")
        write(c, 2, "other", "w-other", 2000, "/c/other/src/x.py", harness="codex")
        shell(c, 2, "other", "s-other", 2000, ["/c/other"], cleared=0, harness="codex")
        # A cleared shell with no mkdir destination in the task's own worktree.
        shell(c, 1, "a", "s-cleared", 2100, [WT], cleared=1)
        # A cleared shell WITH a mkdir destination in the task's own worktree.
        _insert(c, "shell_calls", file_id=1, harness="claude-code", session_id="a", call_id="s-mkdir",
                seq=0, at_ms=2200, cleared=1, destinations='["mkdir:docs/specs"]',
                extractor="clear-v1", places=json.dumps([WT]))
        # An uncleared shell on main only (same project, different checkout from feat).
        add_session(c, 1, "claude-code", "main-only", "demo", 1000, 9000, worktree="main", cwd=MAIN)
        shell(c, 1, "main-only", "s-main", 2300, [MAIN], cleared=0)
        self.resolver = fixed({"demo": MAIN, "other": "/c/other"})

    def test_attribute_excludes_unrelated_projects_and_cleared_non_mkdir_shells(self):
        write(self.conn, 1, "a", "w1", 2000, WT + "/src/app.py")
        bundle = derive.load(self.conn, self.resolver, 10_000)
        seen = []
        real_attr = derive.authorship.attribute

        def spy(*args, **kw):
            seen.append({"sessions": set(args[6]), "writes": list(args[7]), "shells": list(args[8])})
            return real_attr(*args, **kw)

        with patch.object(derive.authorship, "attribute", side_effect=spy):
            credit = derive._attribute(bundle, "demo-000001", "impl", (1000, 3000), None, None, frozenset())
        self.assertEqual(credit["writes"]["authors"], ["claude-code:a"])
        self.assertEqual(len(seen), 1)
        # Unrelated project and main-only session are excluded when impl scope is feat.
        self.assertEqual(seen[0]["sessions"], {"claude-code:a"})
        self.assertEqual([w["rel"] for w in seen[0]["writes"]], ["src/app.py"])
        # Cleared shell with no mkdir is excluded; cleared shell with mkdir is kept.
        self.assertEqual([s["at_ms"] for s in seen[0]["shells"]], [2200])

    def test_attribute_keeps_carryover_placement_and_unresolved_writes_in_roots(self):
        # Session b starts in feat at 500 (before interval), then has an unresolved relative
        # write at 2000 and an uncleared shell at 2100 without re-entering feat inside [1000, 3000].
        add_session(self.conn, 2, "codex", "b", "demo", 500, 9000, worktree="feat", cwd=WT)
        write(self.conn, 2, "b", "w-rel", 2000, "src/rel.py", harness="codex")
        shell(self.conn, 2, "b", "s-b", 2100, [], cleared=0, harness="codex")
        # Session c visited feat at 500, moved to other at 800 (before interval), stays in other.
        add_session(self.conn, 2, "codex", "c", "demo", 500, 9000, worktree="feat", cwd=WT)
        shell(self.conn, 2, "c", "s-move", 800, ["/c/other"], cleared=1, harness="codex")
        shell(self.conn, 2, "c", "s-other2", 2200, ["/c/other"], cleared=0, harness="codex")
        bundle = derive.load(self.conn, self.resolver, 10_000)
        seen = []
        real_attr = derive.authorship.attribute

        def spy(*args, **kw):
            seen.append({"sessions": set(args[6])})
            return real_attr(*args, **kw)

        with patch.object(derive.authorship, "attribute", side_effect=spy):
            credit = derive._attribute(bundle, "demo-000001", "impl", (1000, 3000), None, None, frozenset())
        # b is still placed in feat by carryover; c left feat before the interval.
        self.assertEqual(seen[0]["sessions"], {"claude-code:a", "codex:b"})
        self.assertEqual(credit["writes"]["unresolved"], 1)
        # Both a (via its mkdir shell in setUp) and b (carryover uncleared shell) are uncleared.
        self.assertEqual(credit["writes"]["uncleared"], ["claude-code:a", "codex:b"])

    def test_attribute_empty_roots_passes_no_writes_or_shells(self):
        # Task in a project where claimant has no checkout placement.
        _insert(self.conn, "task_records", project="empty", task_id="empty-000001", status="doing",
                title="e", started_ms=1000, child_count=0, indexed_at_ms=0)
        add_event(self.conn, "empty-000001", 0, 1000, "start", key="claude-code:a")
        bundle = derive.load(self.conn, self.resolver, 10_000)
        seen = []
        real_attr = derive.authorship.attribute

        def spy(*args, **kw):
            seen.append({"sessions": set(args[6]), "writes": list(args[7]), "shells": list(args[8])})
            return real_attr(*args, **kw)

        with patch.object(derive.authorship, "attribute", side_effect=spy):
            credit = derive._attribute(bundle, "empty-000001", "impl", (1000, 3000), None, None, frozenset())
        self.assertEqual(seen[0], {"sessions": {"claude-code:a"}, "writes": [], "shells": []})
        self.assertEqual(credit["writes"]["authors"], [])


class LeanLoad(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conn = db.open_index(Path(tmp.name) / "obs")
        self.addCleanup(self.conn.close)
        add_file(self.conn, 1, "claude-code")
        add_file(self.conn, 2, "claude-code")
        add_session(self.conn, 1, "claude-code", "a-old", "demo", 1000, 3000, worktree="main", cwd=MAIN,
                    superseded_by="a")
        add_session(self.conn, 2, "claude-code", "a", "demo", 1000, 9000, worktree="main", cwd=MAIN)

    def test_load_turns_dedupes_latest_file_and_factors_handle_constant_and_varying_sessions(self):
        # Duplicate response r1: file 2 (opus/high) beats file 1 (haiku/low).
        add_turn(self.conn, 1, "claude-code", "a-old", "r1", 1, 2000, model="haiku", effort="low")
        add_turn(self.conn, 2, "claude-code", "a", "r1", 1, 2000, model="opus", effort="high")
        add_turn(self.conn, 2, "claude-code", "a", "r2", 2, 5000, model="opus", effort="high")
        # Session b varies model/effort across turns, including a None effort.
        add_session(self.conn, 2, "claude-code", "b", "demo", 1000, 9000, worktree="main", cwd=MAIN)
        add_turn(self.conn, 2, "claude-code", "b", "b1", 1, 2000, model="opus", effort="high")
        add_turn(self.conn, 2, "claude-code", "b", "b2", 2, 4000, model="sonnet", effort="high")
        add_turn(self.conn, 2, "claude-code", "b", "b3", 3, 6000, model="sonnet", effort=None)
        # Constant session c with effort=None keeps model and returns None effort.
        add_session(self.conn, 2, "claude-code", "c", "demo", 1000, 9000, worktree="main", cwd=MAIN)
        add_turn(self.conn, 2, "claude-code", "c", "c1", 1, 2000, model="opus", effort=None)
        canon = derive.canonical_sessions(self.conn)
        turns = derive._load_turns(self.conn, canon)
        factors_of = derive._factors_of(turns, [])
        # Constant session a: inclusive endpoints, gap between turns returns None.
        self.assertEqual(factors_of("claude-code:a", (2000, 2000)),
                         {"harness": "claude-code", "model": "opus", "effort": "high"})
        self.assertEqual(factors_of("claude-code:a", (2001, 4999)),
                         {"harness": "claude-code", "model": None, "effort": None})
        self.assertEqual(factors_of("claude-code:a", (5000, 5000)),
                         {"harness": "claude-code", "model": "opus", "effort": "high"})
        self.assertEqual(factors_of("claude-code:c", (2000, 2000)),
                         {"harness": "claude-code", "model": "opus", "effort": None})
        # Varying session b: single turn, mixed models with shared effort, known + None effort.
        self.assertEqual(factors_of("claude-code:b", (1500, 2500)),
                         {"harness": "claude-code", "model": "opus", "effort": "high"})
        self.assertEqual(factors_of("claude-code:b", (1500, 4500)),
                         {"harness": "claude-code", "model": None, "effort": "high"})
        self.assertEqual(factors_of("claude-code:b", (3500, 6500)),
                         {"harness": "claude-code", "model": "sonnet", "effort": None})

    def test_shell_same_timestamp_tie_breaking_and_lazy_shells_view(self):
        # Two shells at identical at_ms=2000 with different call_id; higher call_id sorts last
        # and becomes the last placement before (2500, 3000).
        shell(self.conn, 2, "a", "c2", 2000, [WT], cleared=1)
        shell(self.conn, 2, "a", "c1", 2000, [MAIN], cleared=1)
        # Duplicate call_id c3 across files: file 2 wins over file 1.
        shell(self.conn, 1, "a-old", "c3", 4000, [MAIN], cleared=0)
        shell(self.conn, 2, "a", "c3", 4000, [WT], cleared=0)
        bundle = derive.load(self.conn, RESOLVER, 10_000)
        self.assertEqual(bundle["places"]["claude-code:a"],
                         [(1000, ("demo", "main")), (2000, ("demo", "main")), (2000, ("demo", "feat")),
                          (4000, ("demo", "feat"))])
        self.assertEqual(derive.placed(bundle, "claude-code:a", (2500, 3000)), {("demo", "feat")})
        # Lazy shells view stays unmaterialized until .rows/.between is accessed.
        self.assertIsInstance(bundle["shells"], derive._LazyShells)
        self.assertIsNone(bundle["shells"]._built)
        self.assertEqual(len(bundle["shells"].rows), 3)
        self.assertEqual([r["at_ms"] for r in bundle["shells"].between(2000, 4000)], [2000, 2000, 4000])
        # Only the non-cleared shell c3 is indexed in shells_by_session.
        self.assertEqual([r["at_ms"] for r in bundle["shells_by_session"]["claude-code:a"].rows], [4000])


if __name__ == "__main__":
    unittest.main()
