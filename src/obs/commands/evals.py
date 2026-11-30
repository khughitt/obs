"""`obs eval`: validate case files, record verdicts and list verdict history."""

import json
import os
import subprocess

from obs import state
from obs.commands import _output
from obs.evals import cases, ledger, listing


def _eval(args, mode: str) -> int:
    if args.eval_command == "check":
        rows = cases.check_paths(args.paths)
        clean = all(not row["findings"] for row in rows)
        if mode == "json":
            print(json.dumps({"files": rows}, sort_keys=True))
        elif not clean:
            for row in rows:
                for finding in row["findings"]:
                    print(f"{row['path']}: {finding}")
        return 0 if clean else 1

    state_dir = state.state_dir(args)
    if args.eval_command == "record":
        text = args.input.read_bytes().decode("utf-8")
        counts = ledger.record(state_dir, text, dict(os.environ))
        print(json.dumps(counts, sort_keys=True) if mode == "json" else _output.render_kv(counts))
        return 0

    verdicts = ledger.load(state_dir)
    report = listing.fold(verdicts, project=args.project, case=args.case, subject=args.subject)
    print(json.dumps(report, sort_keys=True) if mode == "json" else listing.render(report))
    return 0


def run(args, mode: str) -> int:
    try:
        return _eval(args, mode)
    except (OSError, ValueError, KeyError, UnicodeError, subprocess.SubprocessError) as error:
        return _output.fail(mode, "eval_failed", _output.error_detail(error))
