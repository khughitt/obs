import json
import errno
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from obs.observer.envelopes import append_event


def envelope():
    return {
        "schema": 1, "type": "event", "subscriber": "obs",
        "event": {"schema": 1, "kind": "session-end", "harness": "codex",
                  "nativeEvent": "SessionEnd", "agentId": "codex:s",
                  "sessionId": "s", "cwd": "/checkout", "tool": None},
        "registry": {"generation": "00000000-0000-4000-8000-000000000001",
                     "revision": 2},
        "changed": True, "reaped": [],
    }


class RecordTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state_dir = Path(tmp.name) / "obs"

    def test_ingest_retains_session_end(self):
        append_event(self.state_dir, envelope(), received_at=2000)
        saved = json.loads((self.state_dir / "events.jsonl").read_text())
        self.assertEqual(saved["schema"], 1)
        self.assertEqual(saved["received_at"], 2000)
        self.assertEqual(saved["envelope"]["event"]["agentId"], "codex:s")
        self.assertEqual(saved["envelope"]["event"]["kind"], "session-end")

    def test_reconcile_and_reduced_tool_are_preserved(self):
        reap = envelope()
        reap.update(type="reconcile", event=None, reaped=["claude-code:old", "codex:gone"])
        no_snapshot = envelope()
        no_snapshot.update(type="reconcile", event=None, changed=False,
                           registry={"generation": None, "revision": None},
                           reaped=["opencode:opencode:42"])
        tool = envelope()
        tool["event"].update(kind="before-tool", nativeEvent="PreToolUse",
                             tool={"name": "Bash"}, stopHookActive=False)
        for item in (reap, no_snapshot, tool):
            append_event(self.state_dir, item, 2000)
        lines = (self.state_dir / "events.jsonl").read_text().splitlines()
        self.assertEqual([json.loads(line)["envelope"] for line in lines], [reap, no_snapshot, tool])
        self.assertEqual(stat.S_IMODE(self.state_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.state_dir / "events.jsonl").stat().st_mode), 0o600)

    def test_rejects_invalid_or_unreduced_envelopes_before_writing(self):
        cases = []
        for key, value in (("schema", 2), ("schema", True), ("type", "guard"),
                           ("subscriber", ""), ("changed", 1), ("reaped", ["sid:42"]),
                           ("extra", {"command": "private"}), ("event", None)):
            item = envelope()
            item[key] = value
            cases.append(item)
        for key, value in (("schema", True), ("kind", "child-start"),
                           ("agentId", "codex:other"), ("harness", "unknown"),
                           ("sessionId", ""), ("cwd", "relative"),
                           ("tool", {"name": "Bash"}), ("stopHookActive", 1),
                           ("input", {"command": "private"})):
            item = envelope()
            item["event"][key] = value
            cases.append(item)
        for tool in ({"name": "Bash", "input": {"command": "private"}},
                     {"name": "Bash", "command": "private"}, {"name": ""}, None):
            item = envelope()
            item["event"].update(kind="before-tool", tool=tool)
            cases.append(item)
        for registry in ({"generation": "invalid", "revision": 2},
                         {"generation": None, "revision": 2},
                         {"generation": None, "revision": None, "extra": "private"},
                         {"generation": envelope()["registry"]["generation"], "revision": -1}):
            item = envelope()
            item["registry"] = registry
            cases.append(item)
        cases.extend([None, [], {"schema": 1}])
        for item in cases:
            with self.subTest(envelope=item), self.assertRaises(ValueError):
                append_event(self.state_dir, item, 2000)
        self.assertFalse(self.state_dir.exists())

    def test_final_encoded_record_size_includes_wrapper_and_newline(self):
        item = envelope()
        item["event"]["cwd"] = "/" + "x" * 16050
        # Input itself fits; receiver metadata must not push the record over 16 KiB.
        self.assertLess(len(json.dumps(item, separators=(",", ":")).encode()), 16384)
        with self.assertRaises(ValueError):
            append_event(self.state_dir, item, 2000)
        self.assertFalse(self.state_dir.exists())

    def test_unsafe_state_paths_are_rejected_without_touching_target(self):
        target = self.state_dir.parent / "target"
        target.mkdir(mode=0o700)
        self.state_dir.symlink_to(target, target_is_directory=True)
        with self.assertRaises(OSError):
            append_event(self.state_dir, envelope(), 2000)
        self.assertEqual(list(target.iterdir()), [])
        self.state_dir.unlink()
        self.state_dir.mkdir(mode=0o700)
        destination = target / "private"
        destination.write_bytes(b"unchanged")
        log = self.state_dir / "events.jsonl"
        log.symlink_to(destination)
        with self.assertRaises(OSError):
            append_event(self.state_dir, envelope(), 2000)
        self.assertEqual(destination.read_bytes(), b"unchanged")
        log.unlink()
        os.link(destination, log)
        destination.chmod(0o600)
        with self.assertRaises(OSError):
            append_event(self.state_dir, envelope(), 2000)
        self.assertEqual(destination.read_bytes(), b"unchanged")

    def test_wrong_permissions_or_owner_are_rejected(self):
        self.state_dir.mkdir()
        self.state_dir.chmod(0o755)
        with self.assertRaises(OSError):
            append_event(self.state_dir, envelope(), 2000)
        self.state_dir.chmod(0o700)
        with patch("obs.observer.envelopes.os.getuid", return_value=os.getuid() + 1):
            with self.assertRaises(OSError):
                append_event(self.state_dir, envelope(), 2000)
        log = self.state_dir / "events.jsonl"
        log.touch()
        log.chmod(0o644)
        with self.assertRaises(OSError):
            append_event(self.state_dir, envelope(), 2000)
        self.assertEqual(log.read_bytes(), b"")

    def test_short_write_and_io_failure_surface_without_retry_or_repair(self):
        real_write = os.write
        def short_write(fd, data):
            return real_write(fd, data[:17])
        with patch("obs.observer.envelopes.os.write", side_effect=short_write):
            with self.assertRaises(OSError):
                append_event(self.state_dir, envelope(), 2000)
        log = self.state_dir / "events.jsonl"
        self.assertEqual(log.stat().st_size, 17)
        partial = log.read_bytes()
        with patch("obs.observer.envelopes.os.write", side_effect=OSError(errno.ENOSPC, "disk full")):
            with self.assertRaises(OSError):
                append_event(self.state_dir, envelope(), 2000)
        self.assertEqual(log.read_bytes(), partial)
        append_event(self.state_dir, envelope(), 3000)
        self.assertTrue(log.read_bytes().startswith(partial + b'{"schema":1,'))
        self.assertEqual(log.read_bytes().count(b"\n"), 1)


class CliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state_dir = self.root / "obs"
        self.command = [sys.executable, str(Path(__file__).resolve().parents[2] / "bin/obs"),
                        "--state-dir", str(self.state_dir), "ingest"]

    def run_cli(self, data):
        return subprocess.run(self.command, input=data, capture_output=True, timeout=3)

    def test_cli_appends_one_record_and_never_emits_guard_output(self):
        result = self.run_cli(json.dumps(envelope()).encode())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.stderr, b"")
        record = json.loads((self.state_dir / "events.jsonl").read_text())
        self.assertEqual(record["envelope"]["event"]["kind"], "session-end")
        self.assertGreater(record["received_at"], 0)

    def test_cli_failures_are_nonzero_without_echoing_private_input(self):
        private = envelope()
        private["event"].update(kind="before-tool",
                                tool={"name": "Bash", "input": {"command": "private-marker"}})
        for data in (b"not json private-marker", b"{}", b"\xff", b"x" * 16385,
                     json.dumps(private).encode(), b'{"schema":NaN}', b"[" * 2000):
            with self.subTest(data_length=len(data)):
                result = self.run_cli(data)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stdout, b"")
                diagnostic = json.loads(result.stderr)
                self.assertEqual(diagnostic["event"], "obs-ingest-failed")
                self.assertNotIn(b"private-marker", result.stderr)
                self.assertNotIn(b"Traceback", result.stderr)
        self.assertFalse(self.state_dir.exists())

    def test_no_eof_times_out_instead_of_waiting_for_producer(self):
        with subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as proc:
            proc.stdin.write(json.dumps(envelope()).encode())
            proc.stdin.flush()
            proc.wait(timeout=2)
            self.assertEqual(proc.returncode, 1)
            self.assertEqual(proc.stdout.read(), b"")
            self.assertEqual(json.loads(proc.stderr.read())["error"], "TimeoutError")
        self.assertFalse(self.state_dir.exists())

    def test_concurrent_writers_all_succeed_without_interleaving(self):
        processes = []
        try:
            for i in range(16):
                item = envelope()
                item["event"].update(sessionId=str(i), agentId=f"codex:{i}")
                proc = subprocess.Popen(self.command, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                processes.append(proc)
                proc.stdin.write(json.dumps(item).encode())
                proc.stdin.close()
            for proc in processes:
                proc.wait(timeout=3)
                self.assertEqual(proc.returncode, 0, proc.stderr.read())
                self.assertEqual(proc.stdout.read(), b"")
            rows = [json.loads(line) for line in (self.state_dir / "events.jsonl").read_text().splitlines()]
            self.assertEqual(len(rows), 16)
            self.assertEqual({r["envelope"]["event"]["sessionId"] for r in rows},
                             {str(i) for i in range(16)})
        finally:
            for proc in processes:
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
                proc.stdin.close()
                proc.stdout.close()
                proc.stderr.close()

    def test_cli_rejects_symlink_and_fifo_without_blocking(self):
        self.state_dir.mkdir(mode=0o700)
        target = self.root / "private"
        target.write_bytes(b"unchanged")
        log = self.state_dir / "events.jsonl"
        log.symlink_to(target)
        result = self.run_cli(json.dumps(envelope()).encode())
        self.assertEqual(result.returncode, 1)
        self.assertEqual(target.read_bytes(), b"unchanged")
        log.unlink()
        os.mkfifo(log, 0o600)
        result = self.run_cli(json.dumps(envelope()).encode())
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"")

    def test_xdg_default_and_regular_file_stdin(self):
        source = self.root / "envelope.json"
        source.write_text(json.dumps(envelope()))
        command = [self.command[0], self.command[1], "ingest"]
        with source.open("rb") as stdin:
            result = subprocess.run(command, stdin=stdin, capture_output=True, timeout=3,
                                    env={**os.environ, "XDG_STATE_HOME": str(self.root / "state")})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads((self.root / "state/obs/events.jsonl").read_text())["schema"], 1)


if __name__ == "__main__":
    unittest.main()
