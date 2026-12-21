"""Byte verification uses the pinned decoder's actual correlated records."""

from hashlib import sha256
from pathlib import Path
import tempfile
import unittest

from obs.decoder import proof
from support.review_writes import AT, SID, transcript


class Verify(unittest.TestCase):
    def test_confirmations_and_edits(self):
        path = "/tmp/synthetic"
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / (SID + ".jsonl")
            for tool, base, result, error, ok in [
                    ("Write", None, f"File created successfully at: {path}", None, True),
                    ("Write", None, None, False, True),
                    ("Write", None, "ok", False, False), ("Write", None, "", None, False),
                    ("Write", None, None, True, False),
                    ("Write", None, f"The file {path} has been updated successfully."+proof.SUFFIX, None, True),
                    ("Edit", b"old\n", None, False, True), ("Edit", b"oldold", None, False, False),
                    ("Edit", None, None, False, False), ("Edit", b"old\n", f"File created successfully at: {path}", None, False),
                    ("Edit", b"old!\n", None, False, False)]:
                with self.subTest(tool=tool, result=result, base=base, error=error):
                    data = transcript(path, tool, result, error)
                    source.write_bytes(data+b"not indexed")
                    request = dict(call="call", response="response", parent=None, session=SID, tool=tool, path=path, start=AT, end=AT+100,
                                   effort="high", model="m1", digest=sha256(b"new\n").hexdigest(), base=base.hex() if base else None)
                    job = dict(path=str(source), size=len(data), digest=sha256(data).hexdigest(), requests=[request])
                    answer = proof.verify([job], 5)
                    self.assertEqual(answer == {"lines": [[1, 2]], "missing": []}, ok, answer)

    def test_timeout_reaps(self):
        import os
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "blocked"
            os.mkfifo(path)
            self.assertEqual(proof.verify([dict(path=str(path), size=1)], 0.5), "timeout")
            with self.assertRaises(ChildProcessError):
                os.waitpid(-1, os.WNOHANG)
