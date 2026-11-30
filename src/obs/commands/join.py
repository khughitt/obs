"""`obs join`: print one task's normalized session join."""

import json
import os
from pathlib import Path
import subprocess

from obs.work import names
from obs.work.join import read_task, store_path
from obs.commands import _output


def run(args, mode: str) -> int:
    try:
        task_id = names.canonical_id(args.task_id, os.environ)
        store = args.claims or store_path(task_id, os.environ)
        worktree = args.worktree or Path.cwd()
        payload = read_task(task_id, worktree, store)
    except (OSError, ValueError, subprocess.SubprocessError, names.NamesError) as error:
        return _output.fail(mode, "join_failed", str(error))
    print(json.dumps(payload) if mode == "json" else _output.render_kv(payload))
    return 0
