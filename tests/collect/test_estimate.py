"""Codex completion estimates require unique whole-call matching."""

from pathlib import Path
import tempfile
import unittest

from obs.collect import _estimate, _proof
from obs.collect._subjects import Target
from obs.collect._writers import Index
from obs.index import db
from support.dashboard_fixtures import add_call, add_turn
from support.review_writes import AT, SID, TASK, seed


class Estimates(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.conn = db.open_index(self.root / "state")
        self.addCleanup(self.conn.close)
        self.path, _ = seed(self.conn, self.root, harness="codex")
        add_call(self.conn, 1, "codex", SID, "response", "patch", AT, "exec")
        self.conn.execute("UPDATE tool_calls SET duration_ms=100")
        for i, path in enumerate([self.path, str(self.root/"sibling")]):
            for call, at, status in [("patch", AT, "unknown"), ("exec-file", AT+50, "ok")]:
                self.conn.execute("INSERT INTO file_writes VALUES(1,'codex',?,?,?,?,?,?)",
                                  (SID, call, i, at, path, status))

    def results(self, partial=False):
        index = Index.load(self.conn, AT+6000)
        targets = [Target("file", "0"*64, AT+2000)]
        if partial:
            targets.append(Target("other", "0"*64, AT+2000))
        selected = index.select(TASK, self.root, targets)
        exact = _proof.execute(_proof.prepare(index, selected, "a"*40, None, [self.root]), 5)
        self.assertEqual(exact["status"], "unknown")
        return _estimate.evaluate(index, selected)

    def test_pin_of_original_completion(self):
        current = db.extractor_stamp("codex")
        for expiry in (None, AT+1000):
            for stamp in ("", current.replace(db.DECODER_EXTRACTOR, "decoder:old"), current):
                with self.subTest(expiry=expiry, stamp=stamp):
                    self.conn.execute("UPDATE files SET missing_since_ms=?,extractors=?", (expiry, stamp))
                    self.assertEqual(self.results()["status"], "inferred" if stamp == current else "unknown")
        self.conn.execute("DELETE FROM file_writes WHERE call_id='patch'")
        self.conn.execute("UPDATE files SET extractors=''")
        self.assertEqual(self.results()["reason"], "incomplete")

    def test_unbounded_sibling_without_call(self):
        self.conn.execute("INSERT INTO file_writes VALUES (1,'codex',?,'rival',0,?,?,'unknown')",
                          (SID, AT-50, str(self.root/"sibling")))
        self.assertEqual(self.results()["reason"], "incomplete")
        self.conn.execute("UPDATE file_writes SET call_id='exec-previous', status='ok' WHERE call_id='rival'")
        self.assertEqual(self.results()["status"], "inferred")

    def test_command_rows(self):
        self.assertEqual(self.results(), dict(status="inferred", source="obs-write-window-v1", harness="codex",
                                              model="m1", includes_unlinked_changes=True))
        self.conn.execute("INSERT INTO shell_calls VALUES (1,'codex',?,'patch',0,?,0,'[]','v','[]')", (SID, AT))
        self.assertEqual(self.results()["reason"], "incomplete")
        self.conn.execute("""INSERT INTO tool_commands(file_id,harness,session_id,command_id,call_id,end_ms,timing,
                          exit_code,source,attribution) VALUES (1,'codex',?,'cmd','patch',?,'exact',0,'test','exact')""",
                          (SID, AT))
        self.assertEqual(self.results()["reason"], "incomplete")
        self.conn.execute("DELETE FROM shell_calls")
        self.assertEqual(self.results()["reason"], "incomplete")

    def test_uniqueness_and_timing(self):
        for sql in ["UPDATE tool_calls SET command_count=1", "UPDATE tool_calls SET is_error=1",
                    "UPDATE tool_calls SET duration_ms=NULL", "UPDATE tool_calls SET duration_ms=50",
                    "UPDATE tool_calls SET duration_ms=40", "UPDATE tool_calls SET truncation='dropped'",
                    "UPDATE tool_calls SET result_bytes=NULL", "UPDATE tool_calls SET exit_code=1",
                    "UPDATE tool_calls SET tool='other'", "UPDATE file_writes SET path=path||'/..' WHERE seq=1",
                    "DELETE FROM file_writes WHERE call_id='patch' AND seq=1",
                    "UPDATE file_writes SET path=(SELECT path FROM file_writes WHERE seq=0 LIMIT 1)",
                    "UPDATE file_writes SET status='failed' WHERE call_id='exec-file' AND seq=1",
                    "UPDATE file_writes SET call_id='wrong' WHERE call_id='exec-file'",
                    "UPDATE file_writes SET at_ms=at_ms-50 WHERE call_id='exec-file'",
                    "UPDATE file_writes SET at_ms=at_ms+10 WHERE call_id='exec-file' AND seq=1",
                    "INSERT INTO file_writes SELECT file_id,harness,session_id,'exec-extra',seq,at_ms,path,status "
                    "FROM file_writes WHERE call_id='exec-file' AND seq=1"]:
            with self.subTest(sql=sql):
                self.conn.execute("SAVEPOINT adverse")
                self.conn.execute(sql)
                self.assertEqual(self.results()["status"], "unknown")
                self.conn.execute("ROLLBACK TO adverse")
                self.conn.execute("RELEASE adverse")

    def test_turns_and_coverage(self):
        self.assertEqual(self.results(True)["reason"], "no-match")
        self.conn.execute("UPDATE file_writes SET status='resolved' WHERE call_id='patch'")
        self.assertEqual(self.results()["status"], "inferred")
        add_turn(self.conn, 1, "codex", SID, "other", 2, AT-50, model="m2")
        self.assertEqual(self.results()["reason"], "ambiguous")
        self.conn.execute("UPDATE turns SET model='<synthetic>'")
        self.assertEqual(self.results()["reason"], "incomplete")
        self.conn.execute("DELETE FROM file_writes WHERE call_id='exec-file'")
        self.assertEqual(self.results()["reason"], "no-match")

    def test_native_relative_header(self):
        from support.codex_index_facts import mapped, stream
        from support.codex_records import CTX, DONE, META, exec_output, exec_script, rec

        script = 'await tools.apply_patch("*** Begin Patch\\n*** Update File: file\\n*** End Patch")'
        item = dict(type="FileChange", id="exec-file", status="completed", changes={"/checkout/file": {}})
        lines = [META, CTX, exec_script("patch", script, "2026-09-04T09:38:29.000Z"),
                 rec("event_msg", dict(type="item_completed", thread_id="t", turn_id="u", item=item),
                     "2026-09-04T09:38:29.050Z"),
                 exec_output("patch", "2026-09-04T09:38:29.100Z", DONE)]
        rows, _, _ = mapped(stream(list(enumerate(lines)), {}))
        changes = {row["call_id"]: (row["path"], row["status"]) for row in rows if row["table"] == "file_writes"}
        self.assertEqual(changes, {"exec-file": ("/checkout/file", "ok"), "patch": ("/checkout/file", "unknown")})
        self.assertEqual(self.results()["includes_unlinked_changes"], True)

    def test_two_writers_and_overlapping_calls(self):
        from support.dashboard_fixtures import add_file, add_session
        add_file(self.conn, 2, "codex")
        self.conn.execute("UPDATE files SET extractors=? WHERE file_id=2", (db.extractor_stamp("codex"),))
        add_session(self.conn, 2, "codex", "child", "demo", AT-100, AT+500, parent=SID)
        add_turn(self.conn, 2, "codex", "child", "child-turn", 1, AT+200)
        self.conn.execute("INSERT INTO file_writes VALUES(2,'codex','child','exec-child',0,?,?,'ok')",
                          (AT+200, self.path))
        self.assertEqual(self.results()["status"], "inferred")
        add_call(self.conn, 1, "codex", SID, "response", "rival", AT+100, "exec")
        self.conn.execute("INSERT INTO file_writes VALUES(1,'codex',?,'rival',0,?,?,'resolved')",
                          (SID, AT+100, str(self.root/"sibling")))
        self.assertEqual(self.results()["reason"], "incomplete")

    def test_unlinked_must_have_no_call_under_id(self):
        self.conn.execute("DELETE FROM file_writes WHERE call_id='patch'")
        add_call(self.conn, 1, "codex", "other", "response", "exec-file", AT, "exec")
        self.assertEqual(self.results()["status"], "unknown")
