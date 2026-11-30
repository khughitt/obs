import unittest

from obs.evidence import coverage

WATCHED = {"turn_context": {
    "sources": ("payload.model", "payload.effort",
                "payload.collaboration_mode.settings.reasoning_effort"),
    "inputs": {"effort": ("payload.effort",
                          "payload.collaboration_mode.settings.reasoning_effort")}}}


class CoverageTests(unittest.TestCase):
    def test_get_path_walks_dicts_and_stops_at_non_dicts(self):
        record = {"payload": {"a": {"b": 1}, "c": [1]}}
        self.assertEqual(coverage.get_path(record, "payload.a.b"), 1)
        self.assertIsNone(coverage.get_path(record, "payload.c.d"))
        self.assertIsNone(coverage.get_path(record, "payload.x"))

    def test_day_of_is_the_utc_date(self):
        self.assertEqual(coverage.day_of(1788566399000), "2026-09-04")
        self.assertIsNone(coverage.day_of(None))

    def test_counts_records_sources_and_inputs_with_fallback(self):
        state = {}
        both = {"payload": {"model": "m", "effort": "high"}}
        fallback = {"payload": {"collaboration_mode": {"settings": {"reasoning_effort": "low"}}}}
        for record in (both, fallback):
            coverage.count(state, "s", "2026-09-04", "turn_context", True, record, WATCHED)
        coverage.count(state, "s", "2026-09-04", "brand_new", False, {}, WATCHED)
        records, fields = coverage.rows(state)
        self.assertIn({"session_id": "s", "day": "2026-09-04", "record_kind": "turn_context",
                       "known": 1, "records": 2}, records)
        self.assertIn({"session_id": "s", "day": "2026-09-04", "record_kind": "brand_new",
                       "known": 0, "records": 1}, records)
        by_field = {row["field"]: (row["seen"], row["present"]) for row in fields}
        self.assertEqual(by_field["payload.effort"], (2, 1))
        self.assertEqual(by_field["payload.model"], (2, 1))
        self.assertEqual(by_field["input:effort"], (2, 2))
        self.assertNotIn("brand_new", {row["record_kind"] for row in fields})

    def test_applied_sites_count_what_the_parser_drew_from(self):
        state = {}
        coverage.applied(state, "s", "2026-09-04", "usage", {"output_tokens": True, "input_tokens": True})
        coverage.applied(state, "s", "2026-09-04", "usage", {"output_tokens": False, "input_tokens": True})
        coverage.applied(state, "s", None, "usage", {"output_tokens": True})
        records, fields = coverage.rows(state)
        self.assertEqual(records, [])
        by_field = {(row["record_kind"], row["field"]): (row["seen"], row["present"]) for row in fields}
        self.assertEqual(by_field, {("applied:usage", "input:output_tokens"): (2, 1),
                                    ("applied:usage", "input:input_tokens"): (2, 2)})

    def test_undated_records_and_missing_sessions(self):
        state = {}
        coverage.count(state, None, None, "turn_context", True, {}, WATCHED)
        coverage.count(state, None, "2026-09-04", "turn_context", True, {}, WATCHED)
        records, _ = coverage.rows(state)
        self.assertEqual(records, [{"session_id": "", "day": "2026-09-04",
                                    "record_kind": "turn_context", "known": 1, "records": 1}])
