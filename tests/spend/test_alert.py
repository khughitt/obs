"""The spend producer's desktop alert: one bounded `notify-send` call reporting its own failure."""
import functools
from pathlib import Path
import subprocess
import tempfile
import unittest

from obs.spend import _alert as alert


class Run:
    """A `subprocess.run` stand-in that records its call and answers with `result`."""

    def __init__(self, result):
        self.result, self.calls = result, []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


class AlertTests(unittest.TestCase):
    def test_success_runs_critical_notify_send_with_timeout(self):
        run = Run(subprocess.CompletedProcess(["notify-send"], 0, "", ""))
        self.assertIsNone(alert.send("Title", "Body", timeout_s=2.5, run=run))
        argv, kwargs = run.calls[0]
        self.assertEqual(argv, ["notify-send", "--app-name=obs-spend", "--urgency=critical", "Title", "Body"])
        self.assertEqual(kwargs["timeout"], 2.5)

    def test_nonzero_exit_returns_error_text(self):
        run = Run(subprocess.CompletedProcess(["notify-send"], 1, "", "no bus\n"))
        error = alert.send("T", "B", timeout_s=1.0, run=run)
        self.assertIn("exit 1", error)
        self.assertIn("no bus", error)

    def test_timeout_error_text_is_the_same_whatever_the_timeout(self):
        """A send that hangs every cycle records one error, so the state is not rewritten for it."""
        errors = {alert.send("T", "B", timeout_s=timeout_s, run=Run(subprocess.TimeoutExpired(["notify-send"], 1.0)))
                  for timeout_s in (1.0, 4.5, 5.0)}
        self.assertEqual(errors, {"notify-send timed out"})

    def test_missing_binary_returns_error_text(self):
        with tempfile.TemporaryDirectory() as empty, tempfile.TemporaryDirectory() as home:
            env = {"PATH": empty, "HOME": home}
            run = functools.partial(subprocess.run, env=env)
            error = alert.send("T", "B", timeout_s=5.0, run=run)
        self.assertIsNotNone(error)
        self.assertIn("notify-send not found", error)

    def test_undecodable_output_is_replaced_not_raised(self):
        with tempfile.TemporaryDirectory() as bindir, tempfile.TemporaryDirectory() as home:
            script = Path(bindir) / "notify-send"
            script.write_text("#!/bin/sh\nprintf 'bad \\377\\376 bytes' >&2\nexit 1\n")
            script.chmod(0o700)
            run = functools.partial(subprocess.run, env={"PATH": bindir, "HOME": home})
            error = alert.send("T", "B", timeout_s=5.0, run=run)
        self.assertEqual(error, "notify-send exit 1: bad \ufffd\ufffd bytes")


if __name__ == "__main__":
    unittest.main()
