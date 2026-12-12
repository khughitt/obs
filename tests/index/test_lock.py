import os
import stat
import tempfile
import threading
import unittest
from pathlib import Path

from obs.index import lock


class LockTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "obs"

    def test_a_shared_hold_is_refused_during_an_index_run(self):
        with lock.hold(self.state):
            with self.assertRaises(lock.Busy) as caught:
                with lock.shared(self.state):
                    self.fail("a shared hold must not be granted during an index run")
        self.assertIn(f"pid {os.getpid()}", str(caught.exception))

    def test_an_index_run_waits_for_a_shared_hold_and_then_runs(self):
        acquired = threading.Event()
        errors = []

        def run():
            try:
                with lock.hold(self.state):
                    acquired.set()
            except BaseException as error:  # reported through the main thread
                errors.append(error)

        with lock.shared(self.state):
            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            self.assertFalse(acquired.wait(0.3), "the index run took the lock during a shared hold")
        thread.join(10)
        self.assertFalse(thread.is_alive(), "the index run never acquired after the shared hold ended")
        self.assertEqual(errors, [])
        self.assertTrue(acquired.is_set())

    def test_two_shared_holds_coexist(self):
        with lock.shared(self.state):
            with lock.shared(self.state):
                pass

    def test_a_named_lock_refuses_its_second_holder_and_names_what_holds_it(self):
        with lock.hold(self.state, name="other.lock", what="a dashboard build"):
            with self.assertRaises(lock.Busy) as caught:
                with lock.hold(self.state, name="other.lock", what="a dashboard build"):
                    self.fail("a second holder must be refused")
        self.assertIn("a dashboard build is already holding", str(caught.exception))
        self.assertIn(f"pid {os.getpid()}", str(caught.exception))

    def test_the_named_lock_and_the_index_lock_are_independent(self):
        with lock.hold(self.state):
            with lock.hold(self.state, name="other.lock", what="a dashboard build"):
                pass
        with lock.hold(self.state, name="other.lock", what="a dashboard build"):
            with lock.hold(self.state):
                pass

    def test_lock_files_are_private(self):
        with lock.hold(self.state), lock.hold(self.state, name="other.lock", what="x"):
            for name in (lock.LOCK, "other.lock"):
                with self.subTest(name=name):
                    mode = stat.S_IMODE((self.state / name).stat().st_mode)
                    self.assertEqual(mode, 0o600)


if __name__ == "__main__":
    unittest.main()
