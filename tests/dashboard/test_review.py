import datetime
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from obs.dashboard import render, review, snapshot
from obs.reports import approvals
from obs.spend import signals
from obs.state import write_private

UTC = datetime.timezone.utc
SINCE = datetime.date(2026, 9, 10)
MINUTE, HOUR = 60_000, 3_600_000
SINCE_MS = int(datetime.datetime(2026, 9, 10, tzinfo=UTC).timestamp() * 1000)
NOW = SINCE_MS + 7 * 24 * HOUR
UNITS = ("obs-index", "obs-spend", "obs-spend-baseline")
FAILED = "2026-09-11T01:00:00+00:00 host systemd[9]: obs-index.service: Failed with result 'exit-code'."
FINISHED = "2026-09-11T02:00:00+00:00 host systemd[9]: Finished Index harness transcripts into obs."


def finding(category=None, harness="codex", first_day="2026-09-11", cause="observed", numerator=6):
    return {"series": {"name": "injections.bytes/turns", "category": category, "harness": harness,
                       "model": None},
            "detector": "baseline", "direction": "down", "cause": cause,
            "first_day": first_day, "detected_day": first_day,
            "observed": {"day": first_day, "value": numerator / 40, "numerator": numerator, "denominator": 40},
            "baseline": {"min": 0.4, "max": 0.9}}


def record(status, published, resolved=None, **found):
    return {"status": status, "first_published_ms": published, "resolved_at": resolved,
            "finding": finding(**found)}


class ReviewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir, self.out = Path(temp.name) / "obs", Path(temp.name) / "page"
        self.out.mkdir()
        self.timers = {unit: NOW - 20 * MINUTE for unit in UNITS}
        self.listing = None
        self.journal = subprocess.CompletedProcess([], 0, FINISHED + "\n", "")
        self.drift([], {})
        self.markers([])
        write_private(self.dir, signals.SIGNALS, signals.view(
            generated_at=NOW - MINUTE, status="ok", baseline=None, credits={}, coverage=None, trees=[]))

    def drift(self, episodes, records, complete=True):
        write_private(self.dir, "drift.json", {
            "schema": 1, "evaluated_at": NOW - HOUR, "complete": complete, "episodes": episodes,
            "resolved": [], "diagnostics": [] if complete else [{"kind": "no_eligible_day"}]})
        write_private(self.dir, "drift_state.json", {"schema": 1, "records": records})

    def markers(self, rows, tables=("health_markers", "health_commits")):
        columns = {"health_markers": ["day", "kind", "harness", "text"],
                   "health_commits": ["day", "project", "hash", "subject"]}
        (self.out / "snapshot.js").write_text(snapshot.encode({
            "schema": snapshot.SCHEMA, "host": "fixture", "built_at_ms": NOW - 30 * MINUTE, "tz": "UTC",
            "index": {"last_complete_run_ms": NOW - 40 * MINUTE}, "measures": [],
            "tables": {name: {"columns": columns[name], "rows": rows if name == "health_markers" else [],
                              "diagnostics": []} for name in tables}}))

    def run_command(self, command, **kwargs):
        if command[0] == "journalctl":
            self.assertIn(self.since.isoformat(), command)
            if isinstance(self.journal, Exception):
                raise self.journal
            return self.journal
        if self.timers is None:
            return subprocess.CompletedProcess(command, int(self.listing is None), self.listing or "", "")
        return subprocess.CompletedProcess(command, 0, json.dumps(
            [{"unit": f"{unit}.timer", "last": at * 1000} for unit, at in self.timers.items()]), "")

    def review(self, since=SINCE):
        self.since = since
        return review.review(self.dir, self.out, NOW, since, {"PATH": "/usr/bin"},
                             run=self.run_command, tz=UTC)

    def text(self):
        return render.render_review(self.review(), width=200)

    # drift

    def test_new_and_resolved_count_publications_in_the_window(self):
        records = {
            "backlog": record("open", SINCE_MS - 1),
            "edge": record("open", SINCE_MS, category="a"),
            "passed": record("resolved", SINCE_MS + HOUR, SINCE_MS + 2 * HOUR),
            "old-resolved": record("resolved", SINCE_MS - HOUR, SINCE_MS),
            "before": record("resolved", SINCE_MS - 2 * HOUR, SINCE_MS - 1)}
        del records["passed"]["finding"]   # dropped once its 24-hour display ends
        self.drift([finding(), finding("a")], records)
        drift = self.review()["drift"]
        self.assertEqual((drift["open"], drift["new"], drift["resolved"]), (2, 2, 2))
        self.assertEqual([f["category"] for g in drift["groups"] for f in g["findings"]], ["a"])

    def test_unknown_drift_is_null_never_zero(self):
        cases = {"incomplete": lambda: self.drift([], {}, complete=False),
                 "missing": lambda: (self.dir / "drift.json").unlink(),
                 "unreadable": lambda: (self.dir / "drift.json").write_text("{nope")}
        for name, breaks in cases.items():
            with self.subTest(name):
                self.drift([], {"x": record("open", NOW)})
                breaks()
                drift = self.review()["drift"]
                self.assertEqual([drift[k] for k in ("open", "new", "resolved", "groups")], [None] * 4)
                self.assertIn("open ?, new ?, resolved ?", self.text())

    def test_lost_history_keeps_the_open_count(self):
        for name, breaks in {"missing": lambda p: p.unlink(), "unreadable": lambda p: p.write_text("{"),
                             "no records": lambda p: p.write_text('{"schema": 1}')}.items():
            with self.subTest(name):
                self.drift([finding()], {})
                breaks(self.dir / "drift_state.json")
                drift = self.review()["drift"]
                self.assertEqual([drift[k] for k in ("open", "new", "resolved", "groups")], [1, None, None, None])
                self.assertIn("open 1, new ?, resolved ?", self.text())

    def test_a_window_before_the_history_says_where_it_starts(self):
        self.drift([], {"a": record("open", SINCE_MS + HOUR), "b": record("open", NOW)})
        self.assertEqual(self.review()["drift"]["history_from_ms"], SINCE_MS + HOUR)
        self.assertIn("new 2, resolved 0 (publication history starts 2026-09-10 UTC)", self.text())
        self.drift([], {"a": record("open", SINCE_MS)})
        self.assertNotIn("history starts", self.text())

    def test_groups_separate_lost_input_and_keep_counts(self):
        self.drift([], {
            "a": record("open", NOW, category="user", cause="kind_share_fall"),
            "d": record("open", NOW, harness="agy", numerator=326352.0),
            "b": record("open", NOW, category="tool", cause="kind_loss", numerator=0),
            "c": record("open", NOW, category="x", cause="input_lost")})
        groups = self.review()["drift"]["groups"]
        self.assertEqual([(g["kind"], g["harness"], g["first_day"], len(g["findings"])) for g in groups],
                         [("loss", "codex", "2026-09-11", 2), ("shift", "agy", "2026-09-11", 1),
                          ("shift", "codex", "2026-09-11", 1)])
        share = groups[2]["findings"][0]
        self.assertEqual([share[k] for k in ("numerator", "denominator", "baseline_min", "baseline_max")],
                         [6, 40, 0.4, 0.9])
        text = self.text()
        self.assertIn("injections.bytes/turns[user] down 0.15 (6/40, was 0.4–0.9)", text)
        self.assertIn("injections.bytes/turns[tool] down 0 (0/40, was 0.4–0.9)", text)
        self.assertIn("(326352/40, was", text)

    # markers

    def test_group_markers_need_the_same_harness_within_a_day(self):
        self.markers([["2026-09-09", "harness_version", "codex", "codex 1 → 2"],
                      ["2026-09-10", "model", "codex", "codex m first seen"],
                      ["2026-09-11", "instruction_commit", None, "lore abc change"],
                      ["2026-09-12", "harness_version", "claude-code", "claude-code 3 → 4"]])
        self.drift([], {"a": record("open", NOW, first_day="2026-09-11")})
        result = self.review()
        self.assertEqual(result["drift"]["groups"][0]["markers"], ["codex m first seen"])
        self.assertEqual([m["text"] for m in result["changes"]["markers"]],
                         ["codex m first seen", "claude-code 3 → 4"])
        # codex markers on two adjacent days lie within a day of four; claude-code's one, of three
        self.assertEqual(result["changes"]["marker_days"], {"claude-code": 3, "codex": 4})
        text = self.text()
        self.assertIn("markers: codex m first seen\n", text)
        # every harness's density prints with the changes, so a mark needs no drift group
        self.assertIn("  days within a day of a marker, of the last 30: claude-code 3, codex 4", text)

    def test_markers_reach_back_to_yesterday_for_marks(self):
        self.markers([["2026-09-15", "model", "codex", "codex too old"],
                      ["2026-09-16", "model", "codex", "codex yesterday"]])
        changes = self.review(datetime.date(2026, 9, 17))["changes"]
        self.assertEqual([m["text"] for m in changes["markers"]], ["codex yesterday"])

    def test_missing_marker_input_is_unknown(self):
        self.drift([], {"a": record("open", NOW)})
        self.markers([], tables=("health_commits",))
        result = self.review()
        self.assertEqual(result["changes"], {"missing": ["health_markers"], "markers": None, "marker_days": None})
        self.assertIsNone(result["drift"]["groups"][0]["markers"])
        self.assertIn("markers: unknown", self.text())

    def test_an_absent_or_unreadable_snapshot_leaves_the_rest(self):
        self.drift([finding()], {"a": record("open", NOW)})
        page = self.out / "snapshot.js"
        bare = snapshot.encode({"schema": snapshot.SCHEMA, "tables": {}})
        for status, breaks in (("missing", lambda: None), ("unreadable", lambda: page.write_text("nope")),
                               ("unreadable", lambda: page.write_text(bare)), ("unreadable", page.mkdir)):
            with self.subTest(status):
                page.unlink(missing_ok=True)
                breaks()
                result = self.review()
                self.assertEqual((result["index"]["status"], result["index"]["index_age_ms"]), (status, None))
                self.assertEqual(result["changes"]["missing"], ["health_markers", "health_commits"])
                self.assertEqual(result["drift"]["new"], 1)

    def test_index_age_counts_to_now(self):
        index = self.review()["index"]
        self.assertEqual((index["status"], index["index_age_ms"], index["build_age_ms"]),
                         ("ok", 40 * MINUTE, 30 * MINUTE))
        self.assertIn("index 40 min old, build 30 min old", self.text())

    def test_ages_keep_their_minutes_past_the_stale_limit(self):
        self.timers["obs-index"] = NOW - 181 * MINUTE
        self.timers["obs-spend"] = NOW - 180 * MINUTE
        self.assertIn("obs-index 3 h 01 min ago, obs-spend 3 h 00 min ago", self.text())

    # units

    def test_streak_is_failures_with_no_finished_run_between(self):
        self.journal.stdout = "\n".join([FAILED, FINISHED, FAILED, FAILED,
            "2026-09-11T03:00:00+00:00 host python3[4]: Finished nothing, Failed with result", FAILED, FINISHED])
        self.assertEqual(self.review()["runs"], {"failed": 4, "longest_streak": 3, "unknown": None})
        self.assertIn("4 failed, longest streak 3", self.text())

    def test_unseen_runs_are_unknown(self):
        done = lambda code, out, err="": subprocess.CompletedProcess([], code, out, err)
        for name, journal in {"exit": done(1, "", "denied"), "no files": done(0, "", "No journal files were found.\n"),
                              "no entries": done(0, "-- No entries --\n"), "absent": FileNotFoundError("journalctl"),
                              "hung": subprocess.TimeoutExpired("journalctl", 30)}.items():
            with self.subTest(name):
                self.journal = journal
                runs = self.review()["runs"]
                self.assertEqual((runs["failed"], runs["longest_streak"]), (None, None))
                self.assertTrue(runs["unknown"])
                self.assertIn("index runs: unknown", self.text())

    def test_an_empty_journal_is_zero_only_when_the_timer_did_not_run(self):
        self.journal.stdout = "-- No entries --\n"
        self.timers["obs-index"] = SINCE_MS - 1
        self.assertEqual(self.review()["runs"], {"failed": 0, "longest_streak": 0, "unknown": None})
        for name, timers in {"at the date": {"obs-index": SINCE_MS}, "no timer": {}, "no listing": None}.items():
            with self.subTest(name):
                self.timers = timers
                self.assertIsNone(self.review()["runs"]["failed"])

    def test_timers_name_the_absent_and_the_unknown(self):
        del self.timers["obs-spend"]
        self.timers["obs-spend-baseline"] = 0
        timers = self.review()["timers"]
        self.assertEqual([(t["unit"], t["listed"], t["last_ms"]) for t in timers],
                         [("obs-index", True, NOW - 20 * MINUTE), ("obs-spend", False, None),
                          ("obs-spend-baseline", True, None)])
        self.assertIn("obs-index 20 min ago, obs-spend absent, obs-spend-baseline never ran", self.text())
        for listing in (None, "", "[{}]"):
            with self.subTest(listing=listing):
                self.timers, self.listing = None, listing
                self.assertIsNone(self.review()["timers"])
                self.assertIn("timers: unknown", self.text())

    # spend

    def test_spend_takes_the_highest_weekly_account(self):
        account = lambda used, change: {"weekly_used_percent": used, "weekly_used_change_24h": change}
        write_private(self.dir, signals.SIGNALS, signals.view(
            generated_at=NOW - MINUTE, status="partial", baseline=None, coverage=None,
            credits={".a": account(None, None), ".b": account(40.0, 3.0), ".c": account(81.0, None)}, trees=[
                signals.tree_entry(root="codex:abc", harness="codex", root_session="abc", root_resolved=True,
                    episode="codex:abc@5", value=900, threshold=400, value_info=1, first_crossed_at=5,
                    measured_at=NOW, observed_at=NOW, complete=True, children=2, last_context_tokens=7,
                    responses_last_hour=3, window_hours=72, info_window_hours=24, codex_home=".c",
                    credits_drawn_24h=None)]))
        spend = self.review()["spend"]
        self.assertEqual((spend["status"], spend["stale"]), ("partial", False))
        self.assertEqual(spend["credits"], {"account": ".c", "weekly_used_percent": 81.0, "weekly_used_change_24h": None})
        self.assertEqual([(t["root"], t["value"], t["threshold"]) for t in spend["trees"]], [("codex:abc", 900, 400)])
        text = self.text()
        self.assertIn("credits .c 81% (24 h change ?)", text)
        self.assertIn("codex:abc 900 tokens, threshold 400", text)

    def test_no_weekly_sample_is_not_an_unread_number(self):
        self.assertIsNone(self.review()["spend"]["credits"])
        self.assertIn("spend: ok, fresh, trees 0, credits none sampled", self.text())

    def test_missing_spend_view_is_unknown(self):
        (self.dir / signals.SIGNALS).unlink()
        spend = self.review()["spend"]
        self.assertEqual((spend["status"], spend["trees"], spend["credits"]), ("error", None, None))
        self.assertIn("spend: error (no_view), trees ?, credits ?", self.text())

    # approvals

    def approvals(self, repeats=1, **coverage):
        week = {"week": "all", "harness": "agy", "sessions": None, "requests": 30, "repeats": repeats,
                "boundary_named": 0, "repeat_sessions": 1, "most_in_session": repeats, "elapsed_median_min": 2.5,
                "elapsed_total_min": 2.5, "design_reviews": 0, "withdrawn": 0, "replies": None, "unrecorded": None}
        repeat = {"asked_ms": SINCE_MS, "session": "codex:a", "decision": "0199aaaa-1", "follows": "0199bbbb-2",
                  "follows_task": "demo-0000ff", "boundary": None,
                  "outcome": "accept", "elapsed_min": 2.5}
        return {"status": "ok", "weeks": [week], "baseline": [{**week, "week": "before 12-27", "requests": 77}],
                "repeats": [{**repeat, "task": f"demo-{number:06x}"} for number in range(repeats)],
                "unrecorded": [{"at_ms": SINCE_MS, "session": "codex:a", "form": "reply", "ref": "file:/t/a.jsonl#L7"}],
                "changes": [{"at_ms": SINCE_MS, "text": "rules changed"}],
                "coverage": {"projects": 2, "unreadable": [], "transcripts_unreadable": 0, "typed_only": ["agy", "pi"],
                             "typed_from_ms": SINCE_MS, **coverage}}

    def test_unreadable_approvals_are_unknown_and_leave_the_rest(self):
        payload = self.review()
        self.assertEqual((payload["approvals"]["status"], payload["index"]["status"]), ("unreadable", "ok"))
        self.assertIn("approvals: unknown (", render.render_review(payload))

    def test_approvals_take_the_review_window_and_list_what_to_judge(self):
        with patch.object(approvals, "collect", return_value=self.approvals()) as collect:
            text = self.text()
        self.assertEqual(collect.call_args.args, (self.dir, {"PATH": "/usr/bin"}, SINCE_MS, NOW, UTC))
        self.assertIn("approvals: ok, 2 projects, this host's transcripts, no transcripts read for agy, pi", text)
        self.assertIn("  09-10 00:00 UTC: rules changed", text)
        self.assertIn("    09-10 00:00 codex:a demo-000000 0199aaaa, follows demo-0000ff 0199bbbb: accept, 2.5 min elapsed, "
                      "boundary not named", text)
        self.assertIn("    09-10 00:00 reply file:/t/a.jsonl#L7", text)
        self.assertRegex(text, r"  period +harness ")
        self.assertRegex(text, r"total \(before 12-27\) +agy +- +77 ")
        self.assertRegex(text, r"\n  all +agy +- +30 ")
        self.assertIn("  baseline rows are totals since 2026-11-24, not weekly rates", text)
        self.assertNotIn("unreadable:", text)

    def test_approvals_omit_baseline_note_when_no_baseline_rows(self):
        for name, weeks in (("weeks only", self.approvals()["weeks"]), ("empty table", [])):
            with self.subTest(name):
                payload = {**self.approvals(), "baseline": [], "weeks": weeks}
                with patch.object(approvals, "collect", return_value=payload):
                    text = self.text()
                self.assertNotIn("baseline rows are totals", text)
                if weeks:
                    self.assertRegex(text, r"  period +harness ")
                    self.assertRegex(text, r"\n  all +agy +- +30 ")
                else:
                    self.assertNotIn("  period ", text)

    def test_long_approval_lists_keep_the_newest_and_gaps_are_named(self):
        with patch.object(approvals, "collect", return_value=self.approvals(
                21, unreadable=["demo-0000aa"], transcripts_unreadable=3)):
            text = self.text()
        self.assertIn("repeats to judge (UTC): 21", text)
        self.assertNotIn("demo-000000 ", text)
        self.assertIn("demo-000014 ", text)
        self.assertIn("    1 earlier in --json", text)
        self.assertIn("unreadable: demo-0000aa; 3 transcripts", text)


if __name__ == "__main__":
    unittest.main()
