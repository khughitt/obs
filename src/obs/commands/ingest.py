"""`obs ingest`: append one relay observer envelope from stdin."""

import json
import sys
import time

from obs.observer.envelopes import append_event, read_envelope
from obs import state


def run(args, mode: str) -> int:
    try:
        append_event(state.state_dir(args), read_envelope(sys.stdin.fileno()), time.time_ns() // 1_000_000)
    except (OSError, ValueError, RecursionError) as error:
        # Report the category, never echo an untrusted input or filesystem path.
        print(json.dumps({"event": "obs-ingest-failed", "error": type(error).__name__,
                          "errno": getattr(error, "errno", None)}), file=sys.stderr)
        return 1
    return 0
