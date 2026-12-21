"""Independent exact and inferred results with controlled transcript and index evidence."""

from hashlib import sha256
from pathlib import Path
import tempfile
import unittest

from obs.collect import _proof, _estimate
from obs.collect._subjects import Target
from obs.collect._writers import Index
from obs.index import db
from support.dashboard_fixtures import add_turn
from support.review_writes import AT, SID, CLAUDE, TASK, seed, write


class Proof(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.conn = db.open_index(self.root / "state")
        self.addCleanup(self.conn.close)
        self.path, self.source = seed(self.conn, self.root)
        write(self.conn, self.path, self.source)

    def observe(self, data=b"new\n"):
        index = Index.load(self.conn, AT + 6000)
        target = Target("file", sha256(data).hexdigest(), AT + 3000)
        chosen = index.select(TASK, self.root, [target])
        job = _proof.prepare(index, chosen, "a"*40, None, [self.root])
        return _proof.execute(job, 5), _estimate.evaluate(index, chosen)

    def test_independence(self):
        observed, inferred = self.observe()
        self.assertEqual(observed["status"], "observed")
        self.assertEqual(observed["writes"][0]["result_line"], 2)
        self.assertEqual((observed["model"], observed["effort"]), ("m1", "high"))
        self.assertEqual(observed["session"], CLAUDE+":"+SID)
        self.assertEqual(inferred["status"], "inferred")
        self.assertNotIn("session", inferred)
        self.assertNotIn("effort", inferred)
        self.assertEqual(self.observe(b"new")[0]["status"], "unknown")
        self.assertEqual(self.observe(b"new")[1], inferred)
        add_turn(self.conn, 1, CLAUDE, SID, "later", 2, AT+200, model="other")
        self.assertEqual(self.observe(), (observed, {"status": "unknown", "reason": "ambiguous"}))
        self.assertTrue(all(result["status"] == "unknown" for result in self.observe(b"old")))

    def test_prefix_and_linkage(self):
        for sql in ["UPDATE files SET span_sha256='x'", "UPDATE files SET extractors='old'",
                    "UPDATE files SET byte_offset=byte_offset-1", "UPDATE tool_calls SET duration_ms=101",
                    "UPDATE tool_calls SET response_id='other'", "UPDATE tool_calls SET interrupted=1",
                    "UPDATE turns SET model='wrong'", "UPDATE files SET span_stable=0"]:
            with self.subTest(sql=sql):
                self.conn.execute("SAVEPOINT negative")
                self.conn.execute(sql)
                self.assertEqual(self.observe()[0]["status"], "unknown")
                self.conn.execute("ROLLBACK TO negative")
                self.conn.execute("RELEASE negative")
        self.conn.execute("UPDATE turns SET model=NULL,effort=NULL")
        exact, estimate = self.observe()
        self.assertIsNone(exact["effort"])
        self.assertIsNone(exact["model"])
        self.assertEqual(estimate["reason"], "incomplete")
        self.source.unlink()
        self.assertEqual(self.observe()[0]["status"], "unknown")
