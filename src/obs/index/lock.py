"""The state dir's single-run index lock."""

import contextlib
import fcntl
import os
import time
from pathlib import Path

from obs.state import private, state_directory


LOCK = "index.lock"


class Busy(RuntimeError):
    """Another run holds the state dir's single-run index lock."""


def _holder(lock):
    """The kernel's flock owner, independent of lock-file contents."""
    info = os.fstat(lock)
    identity = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:{info.st_ino}"
    for line in Path("/proc/locks").read_text().splitlines():
        fields = line.split()
        if fields[1:4] == ["FLOCK", "ADVISORY", "WRITE"] and fields[5] == identity:
            return int(fields[4])
    return None


@contextlib.contextmanager
def _held(state_dir, name, what, mode):
    """Hold `name` in the state dir with flock `mode`; name the kernel's writer on contention.

    A refused attempt is Busy only when a writer is found holding the file. An exclusive
    attempt kept out by shared holders alone retries until they end.
    """
    directory = state_directory(Path(state_dir))
    try:
        lock = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        private(os.fstat(lock), 0o600)
        while True:
            try:
                fcntl.flock(lock, mode | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                pid = _holder(lock)
                if pid is not None:
                    raise Busy(f"{what} is already holding {state_dir} (pid {pid})") from error
                # No writer holds it: the holder exited before the kernel snapshot, or
                # shared holders stand. Try acquiring again.
                time.sleep(0.01)
        yield
    finally:
        os.close(lock)


def hold(state_dir, *, name=LOCK, what="an index run"):
    """Hold the state dir's single-run lock `name`; name the kernel owner on contention."""
    return _held(state_dir, name, what, fcntl.LOCK_EX)


def shared(state_dir):
    """Hold the index lock shared without waiting; Busy names the writer when an index run holds it."""
    return _held(state_dir, LOCK, "an index run", fcntl.LOCK_SH)
