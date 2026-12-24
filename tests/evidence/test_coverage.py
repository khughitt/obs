import unittest

from obs.evidence import coverage


class CoverageTests(unittest.TestCase):
    def test_day_of_is_the_utc_date(self):
        self.assertEqual(coverage.day_of(1788566399000), "2026-09-04")
        self.assertIsNone(coverage.day_of(None))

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
