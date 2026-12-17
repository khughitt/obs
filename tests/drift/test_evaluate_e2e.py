from support.harness_metadata import DECLARATIONS
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from obs.drift import _catalog as metric_catalog
from obs.drift import evaluate
from obs.index import db
from obs.drift import _series
from support.drift_fixtures import Fixture, day

STEP = 35
GAP_START, GAP_END = 30, 74   # 74 - 30 + 1 = 45 days


def from_step(harness, offset, record, change):
    return change(record) if harness == "codex" and offset >= STEP else record


def drift_items(view):
    return [item for item in view["findings"] if item["kind"] == "drift"]


def pick(items, name, category=None, model=None, harness="codex"):
    return [item for item in items if item["series"]["name"] == name
            and item["series"]["category"] == category and item["series"]["model"] == model
            and item["series"]["harness"] == harness]


class E2E(unittest.TestCase):
    def fixture(self, mutate=None, seed=0, usage_record=lambda offset: False):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Fixture(Path(tmp.name), seed=seed, mutate=mutate, usage_record=usage_record)

    def run_through(self, fixture, *, last_day=44, overrides=None):
        fixture.write(0, last_day)
        fixture.index(last_day + 2)
        fixture.drift(last_day + 2, **(overrides or {}))
        return fixture.findings(last_day + 2)

    def assert_replay_agrees(self, fixture, at, expect_nonempty=True, overrides=None):
        """An incremental sequence of runs and a cold `replay` over the
        final index derive the same derived ids, detection days and resolutions.

        Checked against the FULL published state — open AND resolved — not just the open
        set: an episode that fully recovered leaves both sides' open sets empty, so a
        comparison of open ids alone can't tell a correct replay from a corrupted one. A
        published "revised" entry has no replay counterpart by construction (its derived
        id no longer derives at all over the current index — that is what "revised"
        means) and is skipped.
        """
        view = fixture.findings(at)
        published = ([item for item in view["findings"] if item["kind"] == "drift"] +
                     [item for item in view["resolved"] if item["kind"] == "drift"])
        if expect_nonempty:
            self.assertTrue(published, "expected at least one published drift finding")
        replayed = {item["derived_id"]: item
                    for item in fixture.replay(at, **(overrides or {}))["episodes"]}
        for item in published:
            if item["resolution"] == "revised":
                continue
            self.assertIn(item["derived_id"], replayed, item["derived_id"])
            found = replayed[item["derived_id"]]
            self.assertEqual(
                (found["detected_day"], found["resolution"], found["resolved_day"]),
                (item["detected_day"], item["resolution"], item["resolved_day"]),
                item["derived_id"])
        return published

    def raw_cells(self, fixture, overrides=None):
        """Series cells straight from the index, bypassing publication — used where the
        published findings alone don't expose a distinction (e.g. an inevaluable cell,
        which never publishes any finding, versus a zero one, which can)."""
        conn = db.open_index_readonly(fixture.state)
        try:
            with db.read_snapshot(conn):
                loaded = metric_catalog.load(conn, metric_catalog.METRICS,
                                             fixture.overrides(overrides or {}), declarations=DECLARATIONS)
                last = db.latest_eligible_day(conn)
                return _series.compute(conn, loaded, loaded.evaluate_from, last)
        finally:
            conn.close()

    def test_behaviour_step_with_a_version_bump(self):
        def change(record):
            payload = record.get("payload", {})
            if record["type"] == "session_meta":
                payload["cli_version"] = "0.2.0"
            if payload.get("role") == "assistant":
                payload["content"][0]["text"] = "done."
            return record
        fixture = self.fixture(lambda h, o, r: from_step(h, o, r, change))
        view = self.run_through(fixture)
        [found] = pick(drift_items(view), "sessions.questions/human_turns")
        self.assertEqual((found["detector"], found["cause"], found["first_day"]),
                         ("zero-collapse", "observed", day(STEP).isoformat()))
        self.assertIn("codex 0.1.0 → 0.2.0", [e["text"] for e in found["possible_explanations"]])
        self.assertTrue(found["explanations_complete"])
        self.assertEqual(view["sources"]["drift"]["status"], "fresh")
        self.assert_replay_agrees(fixture, 46)

    def test_field_rename_is_missing_input_not_zero(self):
        def change(record):
            info = record.get("payload", {}).get("info")
            if info is not None:
                info["last_usage"] = info.pop("last_token_usage")
            return record
        fixture = self.fixture(lambda h, o, r: from_step(h, o, r, change))
        items = drift_items(self.run_through(fixture))
        [field] = pick(items, "field_presence",
                       "event_msg:token_count/payload.info.last_token_usage.output_tokens")
        self.assertEqual((field["cause"], field["input_held"]), ("source_field_loss", False))
        [usage] = pick(items, "field_presence", "applied:usage/input:output_tokens")
        self.assertEqual(usage["cause"], "input_loss")
        tokens = [item for item in items if item["series"]["name"].startswith("turns.")
                  and item["series"]["name"] != "turns.effort"]
        self.assertTrue(tokens)
        self.assertEqual({item["cause"] for item in tokens}, {"input_lost"})
        self.assert_replay_agrees(fixture, 46)

    def test_a_counter_renamed_inside_a_healthy_usage_object(self):
        def change(record):
            info = record.get("payload", {}).get("info")
            if info is not None:
                usage = info["last_token_usage"]
                usage["out_tokens"] = usage.pop("output_tokens")
            return record
        fixture = self.fixture(lambda h, o, r: from_step(h, o, r, change))
        items = drift_items(self.run_through(fixture))
        [leaf] = pick(items, "field_presence",
                      "event_msg:token_count/payload.info.last_token_usage.output_tokens")
        self.assertEqual(leaf["cause"], "source_field_loss")
        [counter] = pick(items, "field_presence", "applied:usage/input:output_tokens")
        self.assertEqual(counter["cause"], "input_loss")
        [output] = pick(items, "turns.output_tokens/turns")
        self.assertEqual((output["detector"], output["cause"]), ("zero-collapse", "input_lost"))
        self.assertEqual(pick(items, "field_presence", "applied:usage/input:input_tokens"), [])
        self.assert_replay_agrees(fixture, 46)

    def test_a_renamed_text_key_is_missing_input_not_a_behaviour_change(self):
        def change(record):
            payload = record.get("payload", {})
            if payload.get("type") == "message":
                for block in payload["content"]:
                    block["value"] = block.pop("text")
            return record
        fixture = self.fixture(lambda h, o, r: from_step(h, o, r, change))
        items = drift_items(self.run_through(fixture))
        [text] = pick(items, "field_presence", "applied:text_block/input:text")
        self.assertEqual(text["cause"], "input_loss")
        [turns] = pick(items, "sessions.human_turns/sessions")
        self.assertEqual(turns["cause"], "input_lost")
        values = [item for item in items if item["series"]["name"].startswith(("sessions.", "turns."))]
        self.assertEqual({item["cause"] for item in values}, {"input_lost"})
        self.assert_replay_agrees(fixture, 46)

    def test_a_usage_source_transition_keeps_token_inputs_and_context_window(self):
        fixture = self.fixture(usage_record=lambda offset: offset >= STEP)
        items = drift_items(self.run_through(fixture))
        self.assertEqual([item for item in items if item["series"]["name"].startswith("turns.")], [])
        self.assertEqual([item for item in items if item["series"]["name"] == "field_presence"
                          and item["series"]["category"].startswith("applied:usage/")], [])
        self.assertEqual(pick(items, "null_share(turns.context_window)"), [])
        # A new record kind (token_usage_record) dilutes every other known kind's share
        # of the day's records: each one legitimately crosses the baseline threshold as a
        # falling share, not a loss, since as many are written as before, and the new
        # kind itself pools into "(other)" because nothing in the catalog names
        # it. Pin the full finding set so any other finding — in particular a spurious
        # one from a fixture timing artifact — fails this test.
        actual = {(item["series"]["name"], item["series"]["category"], item["series"]["model"],
                  item["series"]["harness"], item["cause"], item["direction"])
                  for item in items}
        expected = {
            ("record_counts.record_kind", "(other)", None, "codex", "kind_gain", "gain"),
            ("record_counts.record_kind", "event_msg:token_count", None, "codex",
             "kind_share_fall", "down"),
            ("record_counts.record_kind", "response_item:custom_tool_call", None, "codex",
             "kind_share_fall", "down"),
            ("record_counts.record_kind", "response_item:custom_tool_call_output", None, "codex",
             "kind_share_fall", "down"),
            ("record_counts.record_kind", "response_item:message", None, "codex",
             "kind_share_fall", "down"),
            ("record_counts.record_kind", "session_meta", None, "codex",
             "kind_share_fall", "down"),
            ("record_counts.record_kind", "turn_context", None, "codex",
             "kind_share_fall", "down"),
        }
        self.assertEqual(actual, expected)
        self.assert_replay_agrees(fixture, 46)

    def test_loss_in_the_selected_source_is_not_hidden_by_an_ignored_one(self):
        def change(record):
            if record["type"] == "token_usage_record":
                record["payload"]["usage"].pop("output_tokens")
            return record
        fixture = self.fixture(lambda h, o, r: from_step(h, o, r, change),
                               usage_record=lambda offset: True)
        items = drift_items(self.run_through(fixture))
        [applied] = pick(items, "field_presence", "applied:usage/input:output_tokens")
        self.assertEqual(applied["cause"], "input_loss")
        [output] = pick(items, "turns.output_tokens/turns")
        self.assertEqual(output["cause"], "input_lost")
        self.assertEqual(pick(items, "field_presence",
                              "event_msg:token_count/payload.info.last_token_usage.output_tokens"), [])
        self.assert_replay_agrees(fixture, 46)

    def test_record_kind_rename(self):
        def change(record):
            if record["type"] == "turn_context":
                record["type"] = "turn_ctx"
            return record
        fixture = self.fixture(lambda h, o, r: from_step(h, o, r, change))
        items = drift_items(self.run_through(fixture))
        [gone] = pick(items, "record_counts.record_kind", "turn_context")
        self.assertEqual((gone["cause"], gone["direction"]), ("kind_loss", "loss"))
        [new] = pick(items, "record_counts.record_kind", "(unrecognized)")
        self.assertEqual((new["cause"], new["unrecognized"], new["direction"]), ("kind_gain", True, "loss"))
        [high] = pick(items, "turns.effort", "high")
        self.assertEqual(high["cause"], "input_lost")
        self.assertEqual([item for item in items if item["series"]["name"] == "field_presence"
                          and item["series"]["category"].startswith("turn_context/")], [])
        # The renamed kind's field_presence cells are inevaluable, not zero: with no turn_context records at all on a post-rename day, `_presence`
        # never emits a row for it, so no Cell exists to compute a (misleading) zero
        # share from — contrasted with record_counts.record_kind's own cell, which stays
        # evaluable at a real zero because its denominator is the day's total records,
        # not turn_context's own count.
        cells = self.raw_cells(fixture)
        probe_day = day(40)
        self.assertNotIn(probe_day, cells.get(("field_presence", "codex", None,
                                                "turn_context/payload.effort"), {}))
        kind_cell = cells[("record_counts.record_kind", "codex", None, "turn_context")][probe_day]
        self.assertTrue(kind_cell.evaluable)
        self.assertEqual(kind_cell.value, 0.0)
        self.assert_replay_agrees(fixture, 46)

    def test_a_kind_is_lost_only_once_none_are_written(self):
        """Half the sessions stop writing turn_context, then all of them do: the first is a
        falling share, and the values it carried report their own absence as a NULL share;
        the second is a loss, and turns the open fall into one."""
        def mutate(harness, offset, record):
            if harness != "codex" or offset < STEP or record["type"] != "turn_context":
                return record
            odd = int(record["timestamp"][11:13]) % 2
            return record if odd and offset < STEP + 5 else None
        fixture = self.fixture(mutate)
        rarer = drift_items(self.run_through(fixture, last_day=STEP + 4))
        [fall] = pick(rarer, "record_counts.record_kind", "turn_context")
        self.assertEqual((fall["cause"], fall["direction"], fall["detector"], fall["first_day"]),
                         ("kind_share_fall", "down", "baseline", day(STEP).isoformat()))
        [high] = pick(rarer, "turns.effort", "high")
        [null] = pick(rarer, "turns.effort", "NULL")
        self.assertEqual((high["cause"], null["cause"]), ("observed", "input_loss"))
        fixture.write(STEP + 5, STEP + 9)
        fixture.index(STEP + 11)
        fixture.drift(STEP + 11)
        gone = {item["detector"]: (item["cause"], item["first_day"])
                for item in pick(drift_items(fixture.findings(STEP + 11)),
                                 "record_counts.record_kind", "turn_context")}
        self.assertEqual(gone, {"baseline": ("kind_loss", day(STEP).isoformat()),
                                "zero-collapse": ("kind_loss", day(STEP + 5).isoformat())})
        self.assert_replay_agrees(fixture, STEP + 11)

    def test_a_kind_that_stops_after_an_earlier_empty_day_is_lost(self):
        def mutate(harness, offset, record):
            gone = harness == "codex" and (offset == STEP - 10 or offset >= STEP)
            return None if gone and record["type"] == "turn_context" else record
        fixture = self.fixture(mutate)
        items = drift_items(self.run_through(fixture))
        [gone] = pick(items, "record_counts.record_kind", "turn_context")
        self.assertEqual((gone["cause"], gone["direction"], gone["detector"], gone["first_day"]),
                         ("kind_loss", "loss", "baseline", day(STEP).isoformat()))
        [high] = pick(items, "turns.effort", "high")
        self.assertEqual(high["cause"], "input_lost")
        self.assert_replay_agrees(fixture, 46)

    def test_effort_fallback_keeps_the_input(self):
        def change(record):
            if record["type"] == "turn_context":
                record["payload"].pop("effort")
            return record
        fixture = self.fixture(lambda h, o, r: from_step(h, o, r, change))
        items = drift_items(self.run_through(fixture))
        [field] = pick(items, "field_presence", "turn_context/payload.effort")
        self.assertEqual((field["cause"], field["input_held"]), ("source_field_loss", True))
        self.assertEqual(pick(items, "field_presence", "turn_context/input:effort"), [])
        self.assertEqual(pick(items, "turns.effort", "NULL"), [])
        self.assert_replay_agrees(fixture, 46)

    def test_effort_drop_like_codex_0_156_1(self):
        def change(record):
            if record["type"] == "turn_context":
                record["payload"].pop("effort")
                record["payload"]["collaboration_mode"]["settings"]["reasoning_effort"] = None
            return record
        fixture = self.fixture(lambda h, o, r: from_step(h, o, r, change))
        items = drift_items(self.run_through(fixture))
        [field] = pick(items, "field_presence", "turn_context/payload.effort")
        self.assertEqual((field["cause"], field["input_held"]), ("source_field_loss", False))
        [effort] = pick(items, "field_presence", "turn_context/input:effort")
        self.assertEqual(effort["cause"], "input_loss")
        [null] = pick(items, "turns.effort", "NULL")
        self.assertEqual(null["cause"], "input_loss")
        self.assert_replay_agrees(fixture, 46)

    def test_coverage_gain(self):
        def mutate(harness, offset, record):
            if harness == "codex" and offset < STEP and record["type"] == "session_meta":
                record["payload"].pop("cli_version")
            return record
        fixture = self.fixture(mutate)
        items = drift_items(self.run_through(fixture))
        [gain] = pick(items, "field_presence", "session_meta/payload.cli_version")
        self.assertEqual((gain["cause"], gain["direction"]), ("source_field_gain", "gain"))
        # A coverage gain publishes only gains — never a loss direction alongside it.
        self.assertEqual([item for item in items if item["direction"] == "loss"], [])
        self.assert_replay_agrees(fixture, 46)

    def test_level_shift_is_confirmed_against_the_frozen_range(self):
        def change(record):
            info = record.get("payload", {}).get("info")
            if info is not None:
                info["last_token_usage"]["output_tokens"] *= 2
            return record
        fixture = self.fixture(lambda h, o, r: from_step(h, o, r, change))
        items = drift_items(self.run_through(fixture))
        [shift] = pick(items, "turns.output_tokens/turns")
        self.assertEqual((shift["detector"], shift["first_day"], shift["detected_day"], shift["cause"]),
                         ("baseline", day(STEP).isoformat(), day(STEP + 2).isoformat(), "observed"))
        self.assertEqual(shift["direction"], "up")
        self.assertGreater(shift["observed"]["value"], shift["baseline"]["max"])
        self.assert_replay_agrees(fixture, 46)

    def questions_stop(self, until=None):
        def change(record):
            payload = record.get("payload", {})
            if payload.get("role") == "assistant":
                payload["content"][0]["text"] = "done."
            return record
        return lambda h, o, r: (from_step(h, o, r, change) if until is None or o < until else r)

    def test_a_break_on_the_step_day_is_replay_only(self):
        brk = {"break": [{"series": "sessions.questions/human_turns", "harness": "codex",
                          "day": day(STEP).isoformat(), "reason": "fixture"}]}
        fixture = self.fixture(self.questions_stop())
        view = self.run_through(fixture, overrides=brk)
        self.assertEqual(pick(drift_items(view), "sessions.questions/human_turns"), [])
        replayed = pick(fixture.replay(46, **brk)["episodes"], "sessions.questions/human_turns")
        self.assertEqual([(item["first_day"], item["resolution"]) for item in replayed],
                         [(day(STEP).isoformat(), "acknowledged")])
        # Nothing published for this series (open or resolved): a break dated on the step
        # day acknowledges the episode before any run ever showed it open, so there is
        # nothing here for the incremental/replay comparison to agree on.
        self.assert_replay_agrees(fixture, 46, expect_nonempty=False, overrides=brk)

    def test_a_break_committed_after_publication_acknowledges(self):
        fixture = self.fixture(self.questions_stop())
        self.run_through(fixture)
        brk = {"break": [{"series": "sessions.questions/human_turns", "harness": "codex",
                          "day": day(STEP).isoformat(), "reason": "fixture"}]}
        fixture.drift(46, **brk)
        view = fixture.findings(46)
        [closed] = pick(view["resolved"], "sessions.questions/human_turns")
        self.assertEqual(closed["resolution"], "acknowledged")
        # The finding left the live open set once acknowledged.
        self.assertEqual(pick(drift_items(view), "sessions.questions/human_turns"), [])
        self.assert_replay_agrees(fixture, 46, overrides=brk)

    def test_recovery_and_incremental_equals_replay(self):
        fixture = self.fixture(self.questions_stop(until=40))
        fixture.write(0, 44)
        fixture.index(STEP + 4)
        fixture.drift(STEP + 4)
        self.assertEqual(len(pick(drift_items(fixture.findings(STEP + 4)),
                                  "sessions.questions/human_turns")), 1)
        fixture.index(46)
        fixture.drift(46)
        [closed] = pick(fixture.findings(46)["resolved"], "sessions.questions/human_turns")
        self.assertEqual((closed["resolution"], closed["resolved_day"]),
                         ("recovered", day(41).isoformat()))
        # Compare the full published state (open AND resolved), not just
        # the open set — the episode recovered, so both sides' open sets are empty and an
        # open-only comparison would pass even under a corrupted replay (see
        # assert_replay_agrees's docstring). The resolved side here is non-empty.
        self.assert_replay_agrees(fixture, 46)

    def test_a_late_file_revises_the_episode(self):
        def change(record):
            info = record.get("payload", {}).get("info")
            if info is not None:
                info["last_token_usage"]["output_tokens"] *= 2
            return record
        late = {"on": False}
        fixture = self.fixture(lambda h, o, r: (change(r) if h == "codex" and (o >= STEP or late["on"])
                                                else r))
        fixture.write(0, 40)
        fixture.index(42)
        fixture.drift(42)
        [first] = pick(drift_items(fixture.findings(42)), "turns.output_tokens/turns")
        late["on"] = True
        fixture.write(33, 34, extra_sessions=4, session_offset=10)
        fixture.index(43)
        fixture.drift(43)
        view = fixture.findings(43)
        [revised] = pick(view["resolved"], "turns.output_tokens/turns")
        [replacement] = pick(drift_items(view), "turns.output_tokens/turns")
        self.assertEqual((revised["id"], revised["resolution"], revised["superseded_by"]),
                         (first["id"], "revised", replacement["id"]))
        self.assertEqual(replacement["first_day"], day(33).isoformat())
        self.assert_replay_agrees(fixture, 43)

    def test_losing_publication_state_is_a_cold_start(self):
        fixture = self.fixture(self.questions_stop())
        before = {item["id"] for item in drift_items(self.run_through(fixture))}
        self.assertTrue(before)
        (fixture.state / "drift_state.json").unlink()
        view = fixture.drift(46)
        self.assertTrue(view["coverage"]["cold_start"])
        self.assertEqual({item["id"] for item in view["episodes"]}, before)
        self.assertEqual(view["resolved"], [])
        # Every derived open episode republishes at generation 0: published id == derived id.
        self.assertTrue(view["episodes"])
        self.assertTrue(all(item["id"] == item["derived_id"] for item in view["episodes"]))
        self.assert_replay_agrees(fixture, 46)

    def test_context_failure_never_suppresses_findings(self):
        fixture = self.fixture(self.questions_stop())
        # Keep `git log`'s directory discovery from walking above the fixture root: once
        # "dots"' own .git is removed below, discovery must fail outright rather than
        # accidentally succeed against some ancestor repository that happens to contain
        # the test's temp directory.
        ceiling = os.environ.get("GIT_CEILING_DIRECTORIES")
        os.environ["GIT_CEILING_DIRECTORIES"] = str(fixture.root)
        self.addCleanup(lambda: (os.environ.pop("GIT_CEILING_DIRECTORIES", None) if ceiling is None
                                 else os.environ.__setitem__("GIT_CEILING_DIRECTORIES", ceiling)))
        dots = fixture.root / "dots"
        (dots / "x.md").write_text("instructions")
        commit_env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null",
                     "GIT_AUTHOR_DATE": f"{day(STEP).isoformat()}T12:00:00Z",
                     "GIT_COMMITTER_DATE": f"{day(STEP).isoformat()}T12:00:00Z"}
        subprocess.run(["git", "-C", str(dots), "add", "x.md"], check=True, env=commit_env)
        subprocess.run(["git", "-C", str(dots), "-c", "user.name=t", "-c", "user.email=t@t",
                        "-c", "commit.gpgsign=false", "commit", "-qm", "instr"],
                       check=True, env=commit_env)
        fixture.write(0, 44)
        fixture.index(46)
        conn = db.open_index(fixture.state)
        conn.execute("INSERT INTO context_files (harness, project, scope, path, bytes, swept_at_ms, source) "
                     "VALUES ('codex', '', 'global', ?, 1, 1, '')", (str(dots / "x.md"),))
        conn.close()
        healthy = fixture.drift(46)
        self.assertTrue(healthy["complete"])
        [found] = pick(healthy["episodes"], "sessions.questions/human_turns")
        self.assertTrue(found["explanations_complete"])
        self.assertIn("instruction_commit", [e["kind"] for e in found["possible_explanations"]])
        self.assertTrue(any(e["text"].startswith("dots ") for e in found["possible_explanations"]
                            if e["kind"] == "instruction_commit"))
        # Now break the "dots" root itself — its own .git is gone, and with
        # GIT_CEILING_DIRECTORIES capping discovery at the fixture root, `git log` in
        # this registered root now genuinely fails rather than finding an ancestor repo.
        shutil.rmtree(dots / ".git")
        view = fixture.drift(46)
        self.assertTrue(view["complete"])
        [found] = pick(view["episodes"], "sessions.questions/human_turns")
        self.assertFalse(found["explanations_complete"])
        self.assertIn("context_unavailable", [item["kind"] for item in view["diagnostics"]])
        self.assertEqual(fixture.findings(46)["sources"]["drift"]["status"], "fresh")
        self.assert_replay_agrees(fixture, 46)

    def test_a_failing_resolver_never_suppresses_findings(self):
        for breakage in ("malformed", "unreadable"):
            with self.subTest(breakage=breakage):
                if breakage == "unreadable" and os.geteuid() == 0:
                    self.skipTest("root reads a mode-000 file")
                fixture = self.fixture(self.questions_stop())
                fixture.write(0, 44)
                fixture.index(46)
                registry = fixture.root / "cfg" / "tasks" / "projects.toml"
                if breakage == "malformed":
                    registry.write_text("[projects\n")
                else:
                    registry.chmod(0)
                    self.addCleanup(registry.chmod, 0o600)
                view = fixture.drift(46)
                self.assertTrue(view["complete"])
                [found] = pick(view["episodes"], "sessions.questions/human_turns")
                self.assertFalse(found["explanations_complete"])
                self.assertIn({"kind": "context_unavailable", "source": "instruction_roots"},
                              [{"kind": d["kind"], "source": d["source"]} for d in view["diagnostics"]])
                self.assert_replay_agrees(fixture, 46)

    def test_replay_since_keeps_an_episode_still_open_from_before(self):
        fixture = self.fixture(self.questions_stop())
        self.run_through(fixture)
        replayed = evaluate.replay(fixture.state, fixture.env, day(40), overrides=fixture.overrides({}), declarations=DECLARATIONS)
        [found] = pick(replayed["episodes"], "sessions.questions/human_turns")
        self.assertEqual((found["first_day"], found["status"]), (day(STEP).isoformat(), "open"))
        self.assert_replay_agrees(fixture, 46)

    def test_a_kind_that_vanishes_for_45_days_recovers(self):
        """A record kind absent for 45 days inside a 90-day fixture stays
        an open, evaluable-at-zero kind_loss episode throughout the gap — including once
        it has left every 28-day baseline window and would otherwise pool into "(other)"
        — and recovers once the kind returns."""
        def drop_turn_context(record):
            return None if record["type"] == "turn_context" else record
        def mutate(harness, offset, record):
            return (drop_turn_context(record) if harness == "codex" and GAP_START <= offset <= GAP_END
                    else record)
        fixture = self.fixture(mutate)
        fixture.write(0, GAP_END)
        fixture.index(GAP_END + 2)
        fixture.drift(GAP_END + 2)
        mid = drift_items(fixture.findings(GAP_END + 2))
        [gone] = pick(mid, "record_counts.record_kind", "turn_context")
        self.assertEqual((gone["cause"], gone["direction"], gone["detector"], gone["first_day"]),
                         ("kind_loss", "loss", "zero-collapse", day(GAP_START).isoformat()))
        gone_id = gone["derived_id"]
        # Well past every 28-day baseline window that ever held a nonzero turn_context
        # share, the episode is still open under the same derived id — evaluable at zero,
        # not dropped.
        cells = self.raw_cells(fixture)
        deep = cells[("record_counts.record_kind", "codex", None, "turn_context")][day(GAP_END - 2)]
        self.assertTrue(deep.evaluable)
        self.assertEqual(deep.value, 0.0)
        self.assert_replay_agrees(fixture, GAP_END + 2)
        fixture.write(GAP_END + 1, 89)
        fixture.index(91)
        fixture.drift(91)
        final = fixture.findings(91)
        self.assertEqual(pick(drift_items(final), "record_counts.record_kind", "turn_context"), [])
        [recovered] = [item for item in final["resolved"] if item["kind"] == "drift"
                      and item["series"]["name"] == "record_counts.record_kind"
                      and item["series"]["category"] == "turn_context"
                      and item["series"]["harness"] == "codex"]
        self.assertEqual((recovered["derived_id"], recovered["resolution"], recovered["first_day"]),
                         (gone_id, "recovered", day(GAP_START).isoformat()))
        self.assert_replay_agrees(fixture, 91)

    def test_injection_free_fixtures_stay_quiet(self):
        for seed in range(20):
            with self.subTest(seed=seed):
                fixture = self.fixture(seed=seed)
                fixture.write(0, 44)
                fixture.index(46)
                drift_view = fixture.drift(46)
                view = fixture.findings(46)
                self.assertEqual(drift_items(view), [])
                self.assertEqual(view["sources"]["drift"]["status"], "fresh")
                self.assertGreater(drift_view["coverage"]["evaluable_cells"], 0)
