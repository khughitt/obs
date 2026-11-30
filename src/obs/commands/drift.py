"""`obs drift`: evaluate metric drift and publish drift.json."""

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time

from obs.drift import evaluate
from obs.commands import _output
from obs.decoder import DecoderError
from obs.harness import metadata
from obs import state


CHECKOUT = Path(__file__).resolve().parents[3]


def run(args, mode: str) -> int:
    try:
        declarations = metadata.declarations(os.environ, CHECKOUT)
        state_dir = state.state_dir(args)
        if args.drift_command == "replay":
            payload = evaluate.replay(state_dir, os.environ, args.since, declarations=declarations)
            print(json.dumps(payload) if mode == "json" else evaluate.render_replay(payload))
        elif args.drift_command == "catalog":
            rows = evaluate.catalog_rows(state_dir, declarations=declarations)
            print(json.dumps(rows) if mode == "json" else evaluate.render_catalog(rows))
        else:
            view = evaluate.run(state_dir, os.environ, time.time_ns() // 1_000_000, declarations=declarations)
            payload = {"evaluated_at": view["evaluated_at"], "complete": view["complete"],
                       "episodes": len(view["episodes"]), "resolved": len(view["resolved"]),
                       "diagnostics": len(view["diagnostics"])}
            print(json.dumps(payload) if mode == "json" else _output.render_kv(payload))
    except evaluate.Busy as error:
        return _output.fail(mode, "busy", str(error))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, sqlite3.Error, DecoderError) as error:
        return _output.fail(mode, "drift_failed", str(error))
    return 0
