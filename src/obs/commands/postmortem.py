"""`obs postmortem`: compare task activity or file configured investigations."""

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time

from obs.postmortem import investigate
from obs.postmortem import filing
from obs.commands import _output
from obs.decoder import DecoderError
from obs.harness import metadata
from obs import state


CHECKOUT = Path(__file__).resolve().parents[3]


def run(args, mode: str) -> int:
    try:
        declarations = metadata.declarations(os.environ, CHECKOUT)
        payload = investigate.run(state.state_dir(args), os.environ, hours=args.hours,
                                 projects=args.project, file=args.file,
                                 now_ms=time.time_ns() // 1_000_000, declarations=declarations)
    except filing.Busy as error:
        return _output.fail(mode, "busy", str(error))
    except ValueError as error:
        return _output.fail(mode, "postmortem_failed", str(error))
    except (OSError, KeyError, sqlite3.Error, subprocess.SubprocessError, DecoderError):
        return _output.fail(mode, "postmortem_failed", "postmortem snapshot or private state unavailable")
    print(json.dumps(payload, allow_nan=False) if mode == "json" else investigate.render(payload))
    return 0 if payload['complete'] else 1
