"""`obs baseline`: count the pre-flow status-question proxy."""

import json
import sqlite3
import time

from obs.outcomes import baseline as proxy
from obs.index import db
from obs.commands import _output
from obs import state


def run(args, mode: str) -> int:
    try:
        state_dir = state.state_dir(args)
        conn = db.open_index(state_dir)
        try:
            population = proxy.indexed_population(conn)
        finally:
            conn.close()
        result = proxy.baseline_run(state_dir, args.input, args.window_minutes * 60_000,
                                    time.time_ns() // 1_000_000, population, args.summary)
    except (OSError, ValueError, sqlite3.Error) as error:
        return _output.fail(mode, "baseline_failed", str(error))
    print(json.dumps(result) if mode == "json" else proxy.render(result))
    return 0
