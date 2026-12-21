"""Independent exact and inferred results with controlled transcript and index evidence."""

from hashlib import sha256
from pathlib import Path
import json
import tempfile
import unittest

from obs.collect import _proof, _estimate
from obs.collect._subjects import Target, Unknown
from obs.collect._writers import Index
from obs.index import db
from support.dashboard_fixtures import add_call, add_turn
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

    def replace_rows(self, rows):
        data = b"".join(json.dumps(row).encode() + b"\n" for row in rows)
        self.source.write_bytes(data)
        self.conn.execute("UPDATE files SET size=?,byte_offset=?,span_sha256=?",
                          (len(data), len(data), sha256(data).hexdigest()))

    def test_native_session(self):
        rows = [json.loads(line) for line in self.source.read_bytes().splitlines()]
        for row in rows:
            row["sessionId"] = "d" + SID[1:]
        self.replace_rows(rows)
        self.assertEqual(self.observe()[0]["status"], "unknown")

    def test_native_response(self):
        add_turn(self.conn, 1, CLAUDE, SID, "other", 2, AT+200, effort="low")
        self.conn.execute("UPDATE tool_calls SET response_id='other'")
        self.assertEqual(self.observe()[0]["status"], "unknown")
        rows = [json.loads(line) for line in self.source.read_bytes().splitlines()]
        rows[0].update(requestId="other", effort="low")
        self.replace_rows(rows)
        self.assertEqual(self.observe()[0]["effort"], "low")
        self.conn.execute("UPDATE tool_calls SET response_id='response'")
        self.assertEqual(self.observe()[0]["status"], "unknown")

    def test_effort_on_tool_fragment(self):
        from support.index_samples import index_sample
        from support.dashboard_fixtures import add_task, add_event

        self.conn = db.open_index(self.root / "native")
        self.addCleanup(self.conn.close)
        add_task(self.conn, TASK, "demo")
        add_event(self.conn, TASK, 0, AT-2000, "start", f"{CLAUDE}:{SID}")
        call, result = [json.loads(line) for line in self.source.read_bytes().splitlines()]
        fragment = dict(call, uuid="fragment", message=dict(call["message"], content=[dict(type="text", text="ok")]))
        for tool, later in [("low", "high"), ("high", "high"), (None, "high"), ("low", None)]:
            with self.subTest(tool=tool, later=later):
                rows = [dict(call, effort=tool), dict(fragment, effort=later), result]
                self.source.write_text("".join(json.dumps(row) + "\n" for row in rows))
                index_sample(self.conn, self.source, AT+500, store_origin="default", full=True)
                self.assertEqual(self.conn.execute("SELECT effort FROM turns").fetchall(), [(later,)])
                exact, estimate = self.observe()
                self.assertEqual(estimate["status"], "inferred")
                if tool and later and tool != later:
                    self.assertEqual(exact, {"status": "unknown", "reason": "incomplete"})
                else:
                    self.assertEqual(exact["status"], "observed")
                    self.assertEqual(exact["effort"], tool if later else None)
                    self.assertEqual(exact["writes"][0]["result_line"], 3)

    def test_synthetic_call(self):
        rows = [json.loads(line) for line in self.source.read_bytes().splitlines()]
        rows[0]["message"]["model"] = "<synthetic>"
        self.replace_rows(rows)
        self.conn.execute("UPDATE turns SET model='<synthetic>'")
        self.assertEqual(self.observe()[0]["status"], "unknown")

    def test_unbounded_before_window(self):
        add_call(self.conn, 1, CLAUDE, "other", "r", "earlier", AT-3000, "Write")
        self.conn.execute("UPDATE tool_calls SET duration_ms=NULL,result_bytes=NULL WHERE call_id='earlier'")
        self.conn.execute("INSERT INTO file_writes VALUES (1,?,'other','earlier',0,?,?,'unknown')",
                          (CLAUDE, AT-3000, self.path))
        for answer in self.observe():
            self.assertEqual(answer, {"status": "unknown", "reason": "incomplete"})
        self.conn.execute("UPDATE file_writes SET status='failed' WHERE call_id='earlier'")
        self.assertEqual([a["status"] for a in self.observe()], ["observed", "inferred"])

    def test_later_file_symlink(self):
        other = self.root / "unrelated" / "file"
        other.parent.mkdir()
        self.conn.execute("DELETE FROM file_writes")
        self.conn.execute("DELETE FROM tool_calls")
        write(self.conn, str(other), self.source)
        before = self.observe()
        self.assertTrue(all(a["status"] == "unknown" for a in before))
        self.assertTrue(all(a["reason"] == "no-match" for a in before))
        other.symlink_to("../file")
        # The path now reaches the reviewed file, which proves nothing about the earlier write.
        with self.assertRaisesRegex(Unknown, "^incomplete$"):
            self.observe()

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
