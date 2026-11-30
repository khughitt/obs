"""Pin published reader roles, including historical differences from evidence labels."""
import tomllib
import unittest

from support.session_logs_harness import read_place
from obs.session_logs._lines import Place
from support.session_logs_harness import FIXTURES, no_parent


SAMPLES = tomllib.loads((FIXTURES / "CATALOGUE.toml").read_text())["sample"]
CASES = [sample for sample in SAMPLES if "expected" in sample]


class OriginCorpusTests(unittest.TestCase):
    def test_reader_roles_and_bases_match_catalogue(self):
        self.assertEqual(len(CASES), 44)
        for case in CASES:
            with self.subTest(path=case["path"]):
                path = FIXTURES / case["path"]
                place = Place(case["harness"], "file", None, "explicit", case["path"], path)
                read = read_place(place)
                line = 1 if case["harness"] == "claude-code" else 3
                prompt = [row for row in read.records if row["line"] == line]
                self.assertTrue(prompt)
                expected = case["expected"]
                self.assertEqual([(row["role"], row["role_basis"]) for row in prompt],
                                 [(expected["reader_role"], expected["reader_basis"])] * len(prompt))
