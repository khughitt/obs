"""`obs sweep`: snapshot static harness context."""

import json
import os
import sqlite3
import time

from obs.index import db
from obs.work import registry
from obs.drift import sweep as context_sweep
from obs.commands import _output
from obs import state


def run(args, mode: str) -> int:
    try:
        state_dir = state.state_dir(args)
        conn = db.open_index(state_dir)
        try:
            rows = context_sweep.sweep(
                conn, registry.registry(os.environ), os.environ,
                time.time_ns() // 1_000_000,
            )
        finally:
            conn.close()
    except (OSError, ValueError, sqlite3.Error, json.JSONDecodeError) as error:
        return _output.fail(mode, "sweep_failed", str(error))
    if mode == "json":
        print(json.dumps(rows))
    else:
        print("project  harness       scope       bytes  source       path")
        for row in rows:
            print(f"{row['project'] or '-':8} {row['harness']:13} "
                  f"{row['scope']:10} {row['bytes']:7}  "
                  f"{row['source'] or '-':11}  {row['path']}")
    return 0
