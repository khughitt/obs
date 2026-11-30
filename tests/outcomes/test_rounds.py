import unittest

from obs.outcomes._rounds import series


def note(index, at, n, verdict="revise", findings=None, recipient="claude-code:a", artifact="spec"):
    return {"note_index": index, "at_ms": at, "artifact": artifact, "round": n, "verdict": verdict,
            "findings": {"P1": 1} if findings is None else findings, "reviewer": "codex/x",
            "recipient": recipient}


def cand(at, verdict="revise", labels=None, session="claude-code:a", artifact="spec"):
    return {"locator": f"{session}#{at}", "session": session, "at_ms": at, "artifact": artifact,
            "verdict": verdict, "labels": {"P1": 1} if labels is None else labels, "rubric": "p-scale",
            "artifact_path": None}


TURNS = {"claude-code:a": [100, 200, 300]}


class Recorded(unittest.TestCase):
    def test_matched_first_note_is_complete(self):
        [found] = series([note(0, 101, 1), note(1, 301, 2, "accept", {})],
                         [cand(100), cand(300, "accept", {})], TURNS)
        self.assertEqual((found["source"], found["complete"], found["reason"]), ("recorded", True, None))
        self.assertEqual([(r["n"], r["at_ms"], r["evidence"]) for r in found["rounds"]],
                         [(1, 100, "claimed"), (2, 300, "claimed")])
        self.assertEqual(found["disagreements"], [])

    def test_earlier_unmatched_review_truncates(self):
        [found] = series([note(0, 301, 1)], [cand(100), cand(300)], TURNS)
        self.assertEqual((found["complete"], found["reason"]), (False, "unmatched_candidate"))

    def test_numbering_gap_truncates(self):
        [found] = series([note(0, 101, 1), note(1, 301, 3, "accept", {})],
                         [cand(100), cand(300, "accept", {})], TURNS)
        self.assertEqual(found["reason"], "numbering")

    def test_numbers_must_follow_arrival_order(self):
        [found] = series([note(0, 101, 2), note(1, 301, 1, "accept", {})],
                         [cand(100), cand(300, "accept", {})], TURNS)
        self.assertEqual(found["reason"], "numbering")

    def test_two_notes_cannot_share_one_review(self):
        [found] = series([note(0, 101, 1), note(1, 150, 2)], [cand(100)], TURNS)
        self.assertEqual((found["complete"], found["reason"]), (False, "unmatched_arrival"))

    def test_unknown_recipient_truncates(self):
        [found] = series([note(0, 101, 1, recipient=None)], [], TURNS)
        self.assertEqual(found["reason"], "unmatched_arrival")

    def test_disagreement_is_recorded_not_counted(self):
        [found] = series([note(0, 101, 1, "accept")], [cand(100, "revise")], TURNS)
        self.assertEqual(found["disagreements"], [{"note_index": 0, "field": "verdict"}])

    def test_unknown_rubric_label_does_not_raise(self):
        [found] = series([note(0, 101, 1, findings={"Nit": 2})], [cand(100)], TURNS)
        self.assertEqual(found["rounds"][0]["rubric"], "unknown")
        self.assertEqual(found["rounds"][0]["findings"], {"Nit": 2})

    def test_unmatched_unknown_artifact_candidate_does_not_truncate(self):
        [found] = series([note(0, 101, 1), note(1, 301, 2, "accept", {})],
                         [cand(100), cand(300, "accept", {}), cand(150, artifact="unknown")], TURNS)
        self.assertEqual((found["complete"], found["reason"]), (True, None))

    def test_artifact_disagreement_still_matches(self):
        found = series([note(0, 101, 1)], [cand(100, artifact="plan")], TURNS)
        spec = next(s for s in found if s["artifact"] == "spec")
        self.assertEqual(spec["disagreements"], [{"note_index": 0, "field": "artifact"}])
        self.assertEqual(len(spec["rounds"]), 1)
        self.assertEqual(spec["rounds"][0]["evidence"], "claimed")


class Inferred(unittest.TestCase):
    def test_inferred_series_orders_rounds(self):
        found = series([], [cand(300, "accept", {}), cand(100)], TURNS)
        self.assertEqual([(s["source"], [r["n"] for r in s["rounds"]]) for s in found],
                         [("inferred", [1, 2])])
        self.assertEqual([r["verdict"] for r in found[0]["rounds"]], ["revise", "accept"])

    def test_artifacts_split_and_recorded_artifact_wins(self):
        found = series([note(0, 101, 1)], [cand(100), cand(250, artifact="plan")], TURNS)
        self.assertEqual(sorted((s["artifact"], s["source"]) for s in found),
                         [("plan", "inferred"), ("spec", "recorded")])


if __name__ == "__main__":
    unittest.main()
