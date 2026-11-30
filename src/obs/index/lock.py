"""The state dir's single-run index lock."""

import contextlib
import fcntl
import os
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
def hold(state_dir):
    """Hold the state dir's single-run index lock; name the kernel owner on contention."""
    directory = state_directory(Path(state_dir))
    try:
        lock = os.open(LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        private(os.fstat(lock), 0o600)
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                pid = _holder(lock)
                if pid is not None:
                    raise Busy(f"an index run is already holding {state_dir} (pid {pid})") from error
                # The holder exited before the kernel snapshot; try acquiring again.
        yield
    finally:
        os.close(lock)
