"""Pin index policy independently of the decoder's origin evidence labels."""
import tempfile
import tomllib
import unittest
from pathlib import Path

from support.codex_index_facts import mapped, stream
from support.index_samples import index_sample
from obs.index import db
from support.session_logs_harness import FIXTURES


SAMPLES = tomllib.loads((FIXTURES / "CATALOGUE.toml").read_text())["sample"]
CASES = [sample for sample in SAMPLES if "expected" in sample]


class OriginCorpusTests(unittest.TestCase):
    def test_claude_index_human_turns_match_catalogue(self):
        cases = [case for case in CASES if case["harness"] == "claude-code"]
        self.assertEqual(len(cases), 23)
        for case in cases:
            with self.subTest(path=case["path"]), tempfile.TemporaryDirectory() as tmp:
                conn = db.open_index(Path(tmp) / "index")
                try:
                    index_sample(conn, FIXTURES / case["path"], 1)
                    self.assertEqual(conn.execute("SELECT SUM(human_turns) FROM sessions").fetchone()[0],
                                     int(case["expected"]["claude_index_human"]))
                finally:
                    conn.close()

    def test_codex_adapter_classification_matches_catalogue(self):
        cases = [case for case in CASES if case["harness"] == "codex"]
        self.assertEqual(len(cases), 21)
        for case in cases:
            with self.subTest(path=case["path"]):
                with (FIXTURES / case["path"]).open() as source:
                    rows, sessions, _ = mapped(stream(list(enumerate(source)), {}))
                humans = [row["human_turns"] for row in sessions]
                injected = [row for row in rows if row["table"] == "injections"
                            and row["kind"].startswith("user_injection:")]
                expected = case["expected"]["codex_index"]
                self.assertEqual(humans, [int(expected == "human")])
                self.assertEqual(len(injected), int(expected == "injected"))
