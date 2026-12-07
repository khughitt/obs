"""Lore context receipts: launch verdicts, comparison, seals, replay and the CLI."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from obs.reports import _lore_deliveries as ld
from obs.reports import lore_context as lc

ROOT = Path(__file__).resolve().parents[2]
DAY = 86_400_000
BEFORE = {"since_ms": 20 * DAY, "until_ms": 34 * DAY}
AFTER = {"since_ms": 40 * DAY, "until_ms": 54 * DAY}


def capture_input(role="before", **extra):
    value = {"schema": lc.INPUT, "role": role, "routes": "unknown", "sources": ["fixture"], "cutovers": [],
             "band_root": None, "projection": {"status": "unknown", "reason": "fixture"},
             "threshold": {"bytes": 90_000, "status": "proposed"}}
    value.update(extra)
    return value


def row(n, *, project: str | None = "obs", F=95_000, H=1_000, measured=True, complete=True, exact=None, mixed=None,
        exposure="static"):
    amounts = {b: {"exact": 0, "mixed": 0} for b in ld.BINS}
    amounts["initial"] = {"exact": exact if exact is not None else F, "mixed": mixed if mixed is not None else H}
    return {"id": f"{n:016x}", "harness": "claude-code", "home": ".claude", "project": project,
            "role": "interactive", "model": "m", "task": None, "exclusion": None, "start_day": 21,
            "exposure": exposure,
            "launch": {"status": "measured", "reason": None, "F": F, "H": H} if measured
            else {"status": "unmeasured", "reason": "non_text", "F": None, "H": None},
            "deliveries": amounts, "channels": dict.fromkeys(ld.CHANNELS, "bounded"),
            "classification": "complete" if complete else "partial", "reasons": [], "global_parts": [],
            "inherited_pieces": 0, "lore_reads": 0}


def receipt(rows, *, role="before", window=BEFORE, fresh=True, before=None, **extra):
    extra.pop("before", None)
    value = {"schema": lc.RECEIPT, "measure": ld.MEASURE, "revision": lc.REVISION, "window": window,
             "captured_at_ms": window["until_ms"] + DAY, "revisions": {"obs": "x", "decoder": "y"},
             "input": capture_input(role, **extra),
             "completeness": {"fresh": fresh, "index_complete_run_started_ms": window["until_ms"],
                              "index_complete_run_finished_ms": window["until_ms"] + 1,
                              "harnesses": {"claude-code": {"complete": fresh}}},
             "exclusions": {}, "rows": rows, "band": [], "predecessor": extra.get("corrects"), "before": before}
    return lc.validate(value)


CUTOVER = {"harness": "claude-code", "home": ".claude", "kind": "selected", "at_ms": AFTER["since_ms"] - 1,
           "evidence": "fixture activation"}


def sealed_pair(before_rows, after_rows, threshold=90_000):
    before = receipt(before_rows)
    seal = lc.seal(before, {"routes": ["claude-code personal"], "projection": {"status": "supported"},
                            "threshold_bytes": threshold}, 0)
    after_rows = [{**r, "exposure": "selected"} if r["exposure"] == "static" else r for r in after_rows]
    after = receipt(after_rows, role="after", window=AFTER, routes=["claude-code personal"], cutovers=[CUTOVER],
                    before={"sha256": lc.digest(before), "seal": seal, "receipt": before})
    return before, seal, after


def verdict(rows, **kw):
    cell, = lc.report(receipt(rows, **kw))["cells"]
    return cell["verdict"]


class VerdictTests(unittest.TestCase):
    def test_eighty_percent_coverage_is_the_floor(self):
        eight = [row(n) for n in range(8)] + [row(n, measured=False) for n in range(8, 10)]
        self.assertEqual(verdict(eight), "breach")
        seven = [row(n) for n in range(7)] + [row(n, measured=False) for n in range(7, 10)]
        self.assertEqual(verdict(seven), "dormant")

    def test_five_measured_launches_are_required(self):
        self.assertEqual(verdict([row(n) for n in range(4)]), "dormant")
        self.assertEqual(verdict([row(n) for n in range(5)]), "breach")

    def test_equality_is_in_range_and_one_byte_over_breaches(self):
        self.assertEqual(verdict([row(n, F=89_000, H=1_000) for n in range(5)]), "in_range")
        self.assertEqual(verdict([row(0, F=89_001, H=1_000)] + [row(n, F=89_000, H=1_000) for n in range(1, 5)]),
                         "breach")

    def test_verified_empty_hooks_count_as_zero(self):
        cell, = lc.report(receipt([row(n, F=80_000, H=0) for n in range(5)]))["cells"]
        self.assertEqual((cell["mean_H"], cell["hook_share"], cell["verdict"]), (0, 0, "in_range"))

    def test_stale_inventory_is_unavailable(self):
        self.assertEqual(verdict([row(n) for n in range(5)], fresh=False), "unavailable")

    def test_unassigned_launches_stay_outside_named_cells(self):
        view = lc.report(receipt([row(n) for n in range(5)] + [row(9, project=None)]))
        self.assertEqual((view["cells"][0]["eligible"], view["unassigned"]), (5, {"claude-code:interactive": 1}))

    def test_tokens_divide_summed_bytes_by_four(self):
        cell, = lc.report(receipt([row(0, F=1, H=1), row(1, F=1, H=2)] + [row(n, F=0, H=0) for n in range(2, 5)]))[
            "cells"]
        self.assertEqual((cell["mean_U"], cell["estimated_tokens"]["launch_mean"]), (1.0, 0))


class ComparisonTests(unittest.TestCase):
    def transition(self, before_rows, after_rows):
        entry, = lc.report(sealed_pair(before_rows, after_rows)[2])["comparison"]
        return entry

    def test_moving_file_bytes_into_a_hook_keeps_the_breach(self):
        entry = self.transition([row(n, F=95_000, H=1_000) for n in range(5)],
                                [row(n, F=86_000, H=10_000) for n in range(5)])
        self.assertEqual((entry["transition"], entry["launch_mean_U"]["absolute"]), ("still_firing", 0))
        self.assertFalse(entry["launch_bounded_reduction"])

    def test_removing_bytes_clears_it(self):
        entry = self.transition([row(n, F=95_000, H=1_000) for n in range(5)],
                                [row(n, F=80_000, H=1_000) for n in range(5)])
        self.assertEqual(entry["transition"], "quiet_confirmed")
        self.assertTrue(entry["launch_bounded_reduction"])

    def test_dormant_after_window_does_not_count_as_quiet(self):
        entry = self.transition([row(n) for n in range(5)], [row(n, F=10) for n in range(3)])
        self.assertEqual((entry["before"], entry["after"], entry["transition"]), ("breach", "dormant", "unconfirmed"))
        self.assertIsNone(entry["launch_mean_U"])
        self.assertFalse(entry["launch_bounded_reduction"])

    def test_mixed_or_reverted_exposure_is_shown_but_never_compared(self):
        view = lc.report(sealed_pair([row(n) for n in range(5)],
                                     [row(n, F=10, exposure="mixed") for n in range(5)])[2])
        self.assertEqual([c["exposure"] for c in view["cells"]], ["mixed"])
        self.assertEqual([e["transition"] for e in view["comparison"]], ["unmatched"])

    def test_exposure_follows_each_home_cutover(self):
        cut = [{**CUTOVER, "at_ms": 100}, {**CUTOVER, "kind": "reverted", "at_ms": 200}]
        session = lambda start, end, home=".claude": {"harness": "claude-code", "home": home,
                                                      "start_ms": start, "end_ms": end}
        self.assertEqual([lc.exposure(session(*span), cut) for span in ((10, 20), (110, 120), (90, 110),
                                                                        (210, 220))],
                         ["static", "selected", "mixed", "reverted"])
        self.assertEqual(lc.exposure(session(110, 120, ".claude-work"), cut), "static")

    def test_zero_before_mean_has_no_percentage(self):
        entry = self.transition([row(n, F=0, H=0, exact=0, mixed=0) for n in range(5)],
                                [row(n, F=10, H=0, exact=10, mixed=0) for n in range(5)])
        self.assertEqual(entry["whole_upper_mean"], {"absolute": 10, "percent": None})

    def test_whole_session_change_needs_five_complete_sessions_each(self):
        entry = self.transition([row(n) for n in range(5)], [row(n, complete=n < 4) for n in range(5)])
        self.assertIsNone(entry["whole_upper_mean"])
        self.assertFalse(entry["bounded_reduction"])

    def test_a_reduction_needs_after_upper_below_before_lower(self):
        entry = self.transition([row(n, exact=90_000, mixed=5_000) for n in range(5)],
                                [row(n, exact=80_000, mixed=9_000) for n in range(5)])
        self.assertTrue(entry["bounded_reduction"])
        entry = self.transition([row(n, exact=90_000, mixed=5_000) for n in range(5)],
                                [row(n, exact=85_000, mixed=9_000) for n in range(5)])
        self.assertFalse(entry["bounded_reduction"])

    def test_one_sided_cells_are_unmatched(self):
        entry_list = lc.report(sealed_pair([row(n) for n in range(5)],
                                           [row(n, project="tasks") for n in range(5)])[2])["comparison"]
        self.assertEqual([e["transition"] for e in entry_list], ["unmatched", "unmatched"])


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_write_is_atomic_idempotent_and_refuses_a_different_document(self):
        value = receipt([row(0)])
        first = lc.write(self.dir / "r.json", value)
        self.assertTrue(first["written"])
        self.assertFalse(lc.write(self.dir / "r.json", value)["written"])
        with self.assertRaises(lc.ReceiptError):
            lc.write(self.dir / "r.json", receipt([row(1)]))
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["r.json"])

    def test_corrections_name_their_predecessor_and_both_survive(self):
        old = receipt([row(0)])
        lc.write(self.dir / "old.json", old)
        new = receipt([row(1)], corrects=lc.digest(old))
        lc.write(self.dir / "new.json", new)
        self.assertEqual(lc.load(self.dir / "new.json")["predecessor"], lc.digest(old))
        self.assertEqual(lc.load(self.dir / "old.json"), old)

    def test_an_edited_receipt_or_invalid_bytes_are_refused(self):
        original = receipt([row(n) for n in range(5)])
        seal = lc.seal(original, {"routes": ["r"], "projection": {"status": "supported"},
                                  "threshold_bytes": 90_000}, 0)
        lc.write(self.dir / "r.json", original)
        lc.write(self.dir / "seal.json", seal)
        text = (self.dir / "r.json").read_text()
        (self.dir / "r.json").write_text(json.dumps(json.loads(text), indent=1))
        with self.assertRaises(lc.ReceiptError):
            lc.load(self.dir / "r.json")
        # A canonical edit changes the digest, so the seal no longer binds it.
        (self.dir / "r.json").write_text(text.replace('"F":95000', '"F":95001', 1))
        with self.assertRaises(lc.ReceiptError):
            lc.load_seal(self.dir / "seal.json", lc.load(self.dir / "r.json"))
        bad = copy.deepcopy(receipt([row(0)]))
        bad["rows"][0]["launch"]["F"] = -1
        with self.assertRaises(lc.ReceiptError):
            lc.validate(bad)

    def test_seal_binds_one_receipt_and_needs_a_supported_projection(self):
        before = receipt([row(n) for n in range(5)])
        with self.assertRaises(lc.ReceiptError):
            lc.seal(before, {"routes": ["r"], "projection": {"status": "inconclusive"}, "threshold_bytes": 90_000}, 0)
        seal = lc.seal(before, {"routes": ["r"], "projection": {"status": "supported"}, "threshold_bytes": 80_000}, 0)
        lc.write(self.dir / "before.json", before)
        lc.write(self.dir / "seal.json", seal)
        self.assertEqual(lc.load_seal(self.dir / "seal.json", before)["threshold_bytes"], 80_000)
        with self.assertRaises(lc.ReceiptError):
            lc.load_seal(self.dir / "seal.json", receipt([row(9)]))
        view = lc.report(before, seal_value=seal)
        self.assertEqual(view["threshold"], {"bytes": 80_000, "status": "sealed"})
        self.assertEqual(lc.report(before)["threshold"]["status"], "provisional")

    def test_unsupported_projection_seal_requires_user_decision_and_reason(self):
        before = receipt([row(n) for n in range(5)])
        invalid = (
            {"status": "unsupported"},
            {"status": "unsupported", "decision": "13e6aca2"},
            {"status": "unsupported", "reason": "expected still firing"},
            {"status": "unsupported", "decision": "   ", "reason": "expected still firing"},
            {"status": "unsupported", "decision": "13e6aca2", "reason": "  "},
            {"status": "inconclusive", "decision": "13e6aca2", "reason": "cannot bypass"},
            {"status": "unknown", "decision": "13e6aca2", "reason": "cannot bypass"},
        )
        for projection in invalid:
            with self.subTest(projection=projection), self.assertRaises(lc.ReceiptError):
                lc.seal(before, {"routes": ["r"], "projection": projection, "threshold_bytes": 90_000}, 0)
        authorized = {"status": "unsupported", "decision": "13e6aca2-abea-4b01-8d9c-04e2516dea4e",
                      "reason": "expected still firing through milestone 3"}
        seal = lc.seal(before, {"routes": ["r"], "projection": authorized, "threshold_bytes": 90_000}, 0)
        lc.write(self.dir / "seal.json", seal)
        loaded = lc.load_seal(self.dir / "seal.json", before)
        self.assertEqual(loaded["projection"], authorized)
        view = lc.report(before, seal_value=loaded)
        self.assertEqual(view["threshold"], {"bytes": 90_000, "status": "sealed"})
        self.assertIn("projection unsupported (user-authorized: 13e6aca2-abea-4b01-8d9c-04e2516dea4e)", lc.render(view))
        # A paired after receipt preserves the authorized unsupported seal.
        after = receipt([row(n, exposure="selected") for n in range(5)], role="after", window=AFTER, routes=["r"],
                        cutovers=[CUTOVER], before={"sha256": lc.digest(before), "seal": loaded, "receipt": before})
        self.assertEqual(lc.report(after)["projection"], authorized)
        # Loading or validating a seal with an unauthorized unsupported projection fails early.
        bad_seal = copy.deepcopy(seal)
        bad_seal["projection"] = {"status": "unsupported"}
        lc.write(self.dir / "bad-seal.json", bad_seal)
        with self.assertRaises(lc.ReceiptError):
            lc.load_seal(self.dir / "bad-seal.json", before)
        bad_after = copy.deepcopy(after)
        bad_after["before"]["seal"] = bad_seal
        with self.assertRaises(lc.ReceiptError):
            lc.validate(bad_after)

    def test_an_after_receipt_needs_its_sealed_before_receipt(self):
        before, _, after = sealed_pair([row(n) for n in range(5)], [row(n) for n in range(5)])
        self.assertEqual(lc.report(after)["before_receipt_sha256"], lc.digest(before))
        tampered = copy.deepcopy(after)
        tampered["before"]["receipt"]["rows"][0]["launch"]["F"] = 1
        with self.assertRaises(lc.ReceiptError):
            lc.validate(tampered)
        other = copy.deepcopy(after)
        other["before"]["seal"]["receipt_sha256"] = "0" * 64
        with self.assertRaises(lc.ReceiptError):
            lc.validate(other)

    def test_after_capture_must_agree_with_its_seal(self):
        before, seal, _ = sealed_pair([row(n) for n in range(5)], [row(n) for n in range(5)])
        paired = {"sha256": lc.digest(before), "seal": seal, "receipt": before}
        cases = (capture_input("after", routes=["claude-code personal"], cutovers=[CUTOVER],
                               threshold={"bytes": 80_000, "status": "proposed"}),
                 capture_input("after", routes=["codex personal"], cutovers=[CUTOVER]),
                 capture_input("after", routes=["claude-code personal"]))
        for value in cases:
            with self.subTest(value=value), self.assertRaises(lc.ReceiptError):
                lc.capture(None, since_ms=AFTER["since_ms"], until_ms=AFTER["until_ms"], capture_input=value,
                           read_native=None, lore_roots=[], now_ms=AFTER["until_ms"], revisions={}, before=paired)

    def test_capture_input_cannot_declare_its_own_verdict(self):
        with self.assertRaises(lc.ReceiptError):
            lc.check_input(capture_input(verdict="breach"))
        with self.assertRaises(lc.ReceiptError):
            lc.check_input({**capture_input(), "projection": {"status": "unknown"}})


class CaptureTests(unittest.TestCase):
    """Capture through the index and the pinned decoder, then replay with the transcripts gone."""

    def test_capture_replay_seal_and_pair(self):
        from support.index_samples import index_harness
        from obs import decoder
        from obs.decoder.index import IndexClient
        from obs.index import db
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            projects = home / ".claude/projects/-w"
            projects.mkdir(parents=True)
            conn = db.open_index(home / "state")
            now = 1_800_000_000_000
            for n in range(5):
                common = {"sessionId": f"s{n}", "cwd": "/w", "entrypoint": "cli", "version": "2.1.300",
                          "isSidechain": False}

                def line(k, **body):
                    return json.dumps({**common, "uuid": f"u{n}-{k}", "timestamp": f"2026-11-20T1{n}:00:0{k}.000Z",
                                       **body}) + "\n"
                (projects / f"s{n}.jsonl").write_text("".join([
                    line(0, type="attachment", attachment={"type": "instructions", "files": [
                        {"path": str(home / ".claude/CLAUDE.md"), "content": "G" * 95_000}]}),
                    line(1, type="attachment", attachment={"type": "hook_additional_context", "content": ["h" * 500],
                                                           "hookEvent": "SessionStart"}),
                    line(2, type="user", message={"role": "user", "content": [{"type": "text", "text": "hi"}]}),
                    line(3, type="assistant", message={"role": "assistant", "id": f"m{n}", "model": "m",
                                                       "content": [{"type": "text", "text": "ok"}],
                                                       "usage": {"input_tokens": 1, "output_tokens": 1}})]))
                index_harness(conn, "claude-code", projects / f"s{n}.jsonl", now)
            conn.execute("UPDATE sessions SET project = 'obs', interactive = 1")
            conn.execute("INSERT INTO index_runs VALUES (?, ?, 1)", (now, now + 1))
            conn.commit()
            env = {"PATH": os.defpath, "HOME": str(home), "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
            since = 1_795_000_000_000
            with IndexClient(env, ROOT, decoder.pinned_revision(ROOT),
                             roots=[{"harness": "claude-code", "path": str(home / ".claude/projects")}],
                             harnesses=("claude-code",)) as client:
                before = lc.capture(conn, since_ms=since, until_ms=now, capture_input=capture_input(),
                                    read_native=lc.decoder_reader(client), lore_roots=[], now_ms=now + 2,
                                    revisions={"obs": "x", "decoder": "y"})
            conn.close()
            lc.write(home / "before.json", before)
            for path in projects.iterdir():
                path.unlink()
            replayed = lc.report(lc.load(home / "before.json"))
            cell, = replayed["cells"]
            self.assertEqual((cell["measured"], cell["mean_F"], cell["mean_H"], cell["verdict"]),
                             (5, 95_000, 500, "breach"))
            self.assertEqual(replayed["threshold"]["status"], "provisional")
            self.assertEqual(replayed["projection"]["status"], "unknown")
            seal = lc.seal(lc.load(home / "before.json"), {"routes": ["claude-code personal"],
                                                           "projection": {"status": "supported"},
                                                           "threshold_bytes": 90_000}, now)
            self.assertEqual(seal["receipt_sha256"], lc.digest(before))
            with self.assertRaises(lc.ReceiptError):
                lc.capture(None, since_ms=now, until_ms=now + DAY, capture_input=capture_input("after"),
                           read_native=None, lore_roots=[], now_ms=now + 2 * DAY, revisions={})


class CommandTests(unittest.TestCase):
    def run_obs(self, *args, home):
        env = {"PATH": os.environ["PATH"], "HOME": str(home), "XDG_STATE_HOME": str(home / "state"),
               "XDG_CONFIG_HOME": str(home / "config"), "GIT_CONFIG_GLOBAL": "/dev/null",
               "GIT_CONFIG_NOSYSTEM": "1"}
        return subprocess.run([sys.executable, str(ROOT / "bin/obs"), "--json", "report", "lore-context", *args],
                              env=env, capture_output=True, text=True, check=False)

    def test_replay_and_seal_through_the_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            before = receipt([row(n) for n in range(5)])
            lc.write(home / "before.json", before)
            (home / "seal-input.json").write_text(json.dumps(
                {"routes": ["claude-code personal"], "projection": {"status": "supported"}, "threshold_bytes": 90_000}))
            replay = self.run_obs("--receipt", str(home / "before.json"), home=home)
            self.assertEqual(replay.returncode, 0, replay.stderr)
            self.assertEqual(json.loads(replay.stdout)["cells"], json.loads(json.dumps(lc.report(before)["cells"])))
            sealed = self.run_obs("--receipt", str(home / "before.json"), "--seal-input", str(home / "seal-input.json"),
                                  "--write-seal", str(home / "seal.json"), home=home)
            self.assertEqual(sealed.returncode, 0, sealed.stderr)
            again = self.run_obs("--receipt", str(home / "before.json"), "--seal", str(home / "seal.json"), home=home)
            self.assertEqual(json.loads(again.stdout)["threshold"]["status"], "sealed")
            (home / "other.json").write_text("{}\n")
            refused = self.run_obs("--receipt", str(home / "other.json"), home=home)
            self.assertNotEqual(refused.returncode, 0)
            usage = self.run_obs("--receipt", str(home / "before.json"), "--since", "2026-11-16", home=home)
            self.assertEqual(usage.returncode, 2)


if __name__ == "__main__":
    unittest.main()
