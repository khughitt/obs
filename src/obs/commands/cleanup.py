"""`obs cleanup`: inventory worktrees and explain cleanup findings."""

import json
import os
import subprocess

from obs.cleanup import inventory
from obs.commands import _output


def run(args, mode: str) -> int:
    try:
        payload = inventory.run(os.environ, args.project)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return _output.fail(mode, "cleanup_failed", str(error))
    print(json.dumps(payload) if mode == "json" else inventory.render(payload))
    return 0 if payload["complete"] else 1
