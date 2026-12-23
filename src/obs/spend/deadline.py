"""The time budget of one spend cycle."""

import time


class Deadline:
    """One monotonic budget shared by subprocesses and the checks between reads."""

    def __init__(self, seconds: float, clock=time.monotonic):
        self.clock = clock
        self.end = clock() + seconds

    def remaining(self) -> float:
        return max(0.0, self.end - self.clock())

    def expired(self) -> bool:
        return self.clock() >= self.end
