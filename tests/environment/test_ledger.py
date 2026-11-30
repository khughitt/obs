import fcntl
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from obs.environment import _ledger as ledger

SRC = Path(__file__).resolve().parents[2] / "src"


def full(i=0):
    """A host sample carrying results."""
    return {"schema": 1, "kind": "host_sample", "host": "h1", "observed_at_ms": 1000 + i,
            "sampler": {"revision": "a" * 40, "dirty": False}, "config_sha256": "c" * 64,
            "results": {"tools": [{"name": f"t{i}", "status": "not_found", "winner": None, "skipped": [],
                                   "shadowed": []}], "skills": [], "declared": []},
            "reflog": [{"checkout": "~/src/project", "new": "b" * 40, "at_s": 5, "message": "commit: x"}]}


def stamp(target_digest, i=0):
    """A session stamp naming an earlier full record."""
    return {"schema": 1, "kind": "session_stamp", "host": "h1", "observed_at_ms": 2000 + i,
            "sampler": {"revision": "a" * 40, "dirty": True}, "config_sha256": "c" * 64,
            "same_as": target_digest, "session_key": f"s{i}", "path": ["~/.local/bin", "/usr/bin"],
            "cwd": "~/src/project"}


# The child appends 200 records; it gets sys.path, not an inherited environment.
CHILD = """
import sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from obs.environment import _ledger as ledger
for i in range(200):
    ledger.append(Path(sys.argv[2]), {"schema": 1, "kind": "host_sample", "host": "h1",
        "observed_at_ms": i, "sampler": {"revision": "a" * 40, "dirty": False},
        "config_sha256": "c" * 64, "results": {"tools": [], "skills": [], "declared": []},
        "reflog": []})
"""


class LedgerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / "state"
        self.file = ledger.path(self.state)

    def write_raw(self, data):
        """Write bytes straight into the ledger, as a crash or another writer would leave them."""
        self.state.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(self.file, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)

    def snapshot(self):
        if not self.state.exists():
            return None
        entries = {}
        for entry in sorted(self.state.iterdir()):
            info = entry.lstat()
            entries[entry.name] = (info.st_mode, info.st_size, info.st_mtime_ns,
                                   hashlib.sha256(entry.read_bytes()).hexdigest())
        return self.state.stat().st_mtime_ns, entries

    def test_append_then_read_roundtrip(self):
        self.assertEqual(self.file, self.state / "environment.jsonl")
        first, second = full(1), stamp(ledger.digest(full(1)), 2)
        self.assertEqual(ledger.append(self.state, first), 0)
        offset = ledger.append(self.state, second)
        line = self.file.read_bytes().split(b"\n")[0]
        self.assertEqual(offset, len(line) + 1)
        self.assertEqual(ledger.digest(first), hashlib.sha256(line).hexdigest())
        self.assertEqual(oct(self.file.stat().st_mode & 0o777), oct(0o600))
        batch = ledger.read(self.state, None)
        self.assertEqual(batch.records, ((0, first), (offset, second)))
        self.assertEqual(batch.diagnostics, ())
        self.assertFalse(batch.pending_tail)
        info = self.file.stat()
        data = self.file.read_bytes()
        self.assertEqual(batch.next, ledger.Cursor(info.st_dev, info.st_ino, len(data),
                                                   hashlib.sha256(data).hexdigest()))
        for bad in ({**first, "schema": 2}, {**first, "kind": "other"}, {**first, "same_as": "d" * 64},
                    {k: v for k, v in first.items() if k != "host"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ledger.append(self.state, bad)
        self.assertEqual(self.file.read_bytes(), data)

    def test_crashed_partial_tail_is_deferred_then_isolated(self):
        self.write_raw(b'{"schema":1,')
        batch = ledger.read(self.state, None)
        self.assertEqual((batch.records, batch.diagnostics), ((), ()))
        self.assertTrue(batch.pending_tail)
        self.assertEqual(batch.next.offset, 0)
        offset = ledger.append(self.state, full())
        self.assertEqual(offset, len(b'{"schema":1,\n'))
        batch = ledger.read(self.state, batch.next)
        self.assertEqual(batch.diagnostics, ({"kind": "damaged_line", "offset": 0},))
        self.assertEqual(batch.records, ((offset, full()),))
        self.assertFalse(batch.pending_tail)
        self.assertTrue(self.file.read_bytes().startswith(b'{"schema":1,\n'))

    def test_interleaved_append_and_read(self):
        home = self.root / "home"
        home.mkdir()
        env = {"PATH": os.environ["PATH"], "HOME": str(home)}
        child = subprocess.Popen([sys.executable, "-c", CHILD, str(SRC), str(self.state)], env=env,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: child.poll() is None and child.kill())
        seen, diagnostics, cursor = [], [], None
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            done = child.poll() is not None
            if self.file.exists():
                batch = ledger.read(self.state, cursor)
                seen += [record["observed_at_ms"] for _offset, record in batch.records]
                diagnostics += batch.diagnostics
                self.assertFalse(batch.pending_tail)
                cursor = batch.next
            if done:
                break
        _out, err = child.communicate(timeout=10)
        self.assertEqual(child.returncode, 0, err.decode())
        self.assertEqual(diagnostics, [])
        self.assertEqual(seen, list(range(200)))

    def test_resume_from_cursor_and_replaced_source(self):
        ledger.append(self.state, full(1))
        ledger.append(self.state, full(2))
        first = ledger.read(self.state, None)
        self.assertEqual([r for _o, r in first.records], [full(1), full(2)])
        offset = ledger.append(self.state, full(3))
        second = ledger.read(self.state, first.next)
        self.assertEqual(second.records, ((offset, full(3)),))
        third = ledger.read(self.state, second.next)
        self.assertEqual((third.records, third.next), ((), second.next))

        data = self.file.read_bytes()
        flipped = bytearray(data)
        flipped[5] ^= 1
        fd = os.open(self.file, os.O_WRONLY)
        try:
            os.pwrite(fd, bytes(flipped), 0)
        finally:
            os.close(fd)
        with self.assertRaises(ledger.LedgerReplaced):
            ledger.read(self.state, second.next)

        copy = self.state / "copy"
        fd = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        os.rename(copy, self.file)
        with self.assertRaises(ledger.LedgerReplaced):
            ledger.read(self.state, second.next)

        os.truncate(self.file, offset)
        with self.assertRaises(ledger.LedgerReplaced):
            ledger.read(self.state, second.next)

        os.unlink(self.file)
        with self.assertRaises(ledger.LedgerReplaced):
            ledger.read(self.state, second.next)

    def test_same_as_must_reference_earlier_full_record(self):
        a = full(1)
        ledger.append(self.state, a)
        first = ledger.read(self.state, None)
        later = full(9)
        valid = ledger.append(self.state, stamp(ledger.digest(a), 1))
        unknown = ledger.append(self.state, stamp("e" * 64, 2))
        forward = ledger.append(self.state, stamp(ledger.digest(later), 3))
        later_offset = ledger.append(self.state, later)
        chained = ledger.append(self.state, stamp(ledger.digest(stamp(ledger.digest(a), 1)), 4))
        # Resuming past `a` still resolves it: the earlier records are not in this batch.
        batch = ledger.read(self.state, first.next, known_full={ledger.digest(a): 0}.get)
        self.assertEqual(batch.records, ((valid, stamp(ledger.digest(a), 1)), (later_offset, later)))
        self.assertEqual(batch.diagnostics, tuple({"kind": "damaged_line", "offset": o}
                                                  for o in (unknown, forward, chained)))

    def test_reverse_read_handles_chunk_boundaries_and_partial_tail(self):
        a, b = full(1), full(2)
        self.assertEqual(ledger.append(self.state, a), 0)
        offset = ledger.append(self.state, b)
        with open(self.file, "ab") as handle:
            handle.write(b'{"kind":"host_sample"')
        with patch.object(ledger, "_BLOCK_SIZE", 37):
            self.assertEqual(list(ledger.reverse_records(self.state)), [(offset, b), (0, a)])

    def test_shape_failures_are_damaged_lines(self):
        ledger.append(self.state, full())
        bad = [b'{"schema":2}', b"[1]", b"\xff", b'{"schema":1,"kind":"host_sample"}', b"",
               b'{"schema":1}  NaN']
        self.write_raw(b"\n".join(bad) + b"\n")
        ledger.append(self.state, full(1))
        batch = ledger.read(self.state, None)
        self.assertEqual([r for _o, r in batch.records], [full(), full(1)])
        self.assertEqual(len(batch.diagnostics), len(bad))

    def test_malformed_entries_are_damaged_lines(self):
        winner = {"kind": "file", "realpath": "~/bin/t", "sha256": "1" * 64, "size": 1, "mtime_ns": 1,
                  "inode": 1, "dir": "~/bin"}
        tool = {"name": "t", "status": "found", "winner": winner, "skipped": [], "shadowed": []}
        skill = {"namespace": "skill", "dir": "~/skills", "name": "review",
                 "identity": {"kind": "dir", "realpath": "~/skills/review", "content": "unfingerprinted"}}
        event = {"checkout": "demo:main", "new": "b" * 40, "at_s": 5, "message": "commit: x"}

        def with_results(tools=(tool,), skills=(skill,), declared=()):
            return {**full(), "results": {"tools": list(tools), "skills": list(skills),
                                          "declared": list(declared)}}

        def without(entry, key):
            return {k: v for k, v in entry.items() if k != key}

        good = with_results()
        bad = [with_results(tools=[without(tool, "name")]), with_results(tools=[without(tool, "status")]),
               with_results(tools=[{**tool, "status": "maybe"}]), with_results(tools=[{**tool, "winner": "x"}]),
               with_results(tools=[{**tool, "winner": without(winner, "sha256")}]),
               with_results(tools=[{**tool, "winner": {**winner, "kind": "socket"}}]),
               with_results(tools=[{**tool, "winner": without(winner, "dir")}]),
               with_results(tools=[{**tool, "winner": {**winner, "runtime": {"kind": "file"}}}]),
               with_results(tools=[{**tool, "winner": None}]), with_results(tools=["t"]),
               with_results(declared=[without(tool, "status")]),
               with_results(skills=[without(skill, "identity")]), with_results(skills=[without(skill, "dir")]),
               with_results(skills=[{**skill, "namespace": "tool"}]),
               {**good, "reflog": [without(event, "message")]}, {**good, "reflog": [{**event, "at_s": "5"}]},
               {**stamp(ledger.digest(good)), "reflog": [without(event, "new")]}]
        ledger.append(self.state, good)
        self.write_raw(b"".join(ledger._canonical(record) + b"\n" for record in bad))
        after = ledger.append(self.state, full(1))
        batch = ledger.read(self.state, None)
        self.assertEqual(batch.records, ((0, good), (after, full(1))))
        self.assertEqual(len(batch.diagnostics), len(bad))
        self.assertEqual({diagnostic["kind"] for diagnostic in batch.diagnostics}, {"damaged_line"})
        for record in bad:
            with self.subTest(record=record), self.assertRaises(ValueError):
                ledger.append(self.state, record)

    def test_reader_never_writes(self):
        before = self.snapshot()
        self.assertEqual(ledger.read(self.state, None).records, ())
        self.assertFalse(self.state.exists())
        self.state.mkdir(mode=0o700)
        self.assertEqual(ledger.read(self.state, None).next, None)
        self.assertEqual(list(self.state.iterdir()), [])
        self.state.rmdir()
        self.assertEqual(self.snapshot(), before)

        ledger.append(self.state, full())
        self.write_raw(b'{"partial":')
        before = self.snapshot()
        time.sleep(0.01)
        batch = ledger.read(self.state, None)
        ledger.read(self.state, batch.next)
        self.assertTrue(batch.pending_tail)
        self.assertEqual(self.snapshot(), before)

    def test_lock_timeout(self):
        ledger.append(self.state, full())
        data = self.file.read_bytes()
        holder = os.open(self.file, os.O_RDONLY)
        self.addCleanup(os.close, holder)
        fcntl.flock(holder, fcntl.LOCK_SH)
        started = time.monotonic()
        with self.assertRaises(ledger.LockTimeout):
            ledger.append(self.state, full(1), timeout_s=0.2)
        self.assertGreaterEqual(time.monotonic() - started, 0.2)
        self.assertEqual(self.file.read_bytes(), data)
        self.assertEqual(len(ledger.read(self.state, None, timeout_s=0.2).records), 1)
        fcntl.flock(holder, fcntl.LOCK_EX)
        with self.assertRaises(ledger.LockTimeout):
            ledger.read(self.state, None, timeout_s=0.2)
        fcntl.flock(holder, fcntl.LOCK_UN)
        self.assertEqual(ledger.append(self.state, full(1), timeout_s=0.2), len(data))


if __name__ == "__main__":
    unittest.main()
