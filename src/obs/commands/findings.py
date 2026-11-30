"""`obs reconcile` and `obs findings`: publish and print the findings view."""

import json
import os
import sqlite3
import subprocess
import time

from obs.observer import reconcile as reconciler
from obs.commands import _output
from obs import state


def _render_findings(view: dict) -> str:
    lines = [f"generated_at={view.get('generated_at')} complete={view.get('complete')} "
             f"stale={view.get('stale', False)} findings={len(view.get('findings', []))} "
             f"resolved={len(view.get('resolved', []))} diagnostics={len(view.get('diagnostics', []))}"]
    for finding in view.get("findings", []):
        if finding.get("kind") == "drift":
            series = finding["series"]
            name = series["name"] + (f"[{series['category']}]" if series.get("category") else "")
            lines.append(f"drift     {series['harness']:11} {name} cause={finding.get('cause')} "
                         f"detector={finding.get('detector')} since={finding.get('first_day')}")
            continue
        lines.append(f"{finding['kind']:9} {finding['task_id']:14} "
                     f"{finding['session_key'] or '-':24} owner={finding['owner'] or '-'} "
                     f"since={finding['first_seen']} next={finding['next_action'] or '-'}")
    return "\n".join(lines)


def run(args, mode: str) -> int:
    if args.command == "reconcile":
        try:
            state_dir = state.state_dir(args)
            deadline = reconciler.Deadline()
            sources = reconciler.production_sources(state_dir, os.environ, deadline)
            view = reconciler.reconcile(state_dir, time.time_ns() // 1_000_000, sources, deadline)
        except reconciler.Busy as error:
            return _output.fail(mode, "busy", str(error))
        except (OSError, ValueError, subprocess.SubprocessError, sqlite3.Error) as error:
            return _output.fail(mode, "reconcile_failed", str(error))
        payload = {"generated_at": view["generated_at"], "complete": view["complete"],
                   "findings": len(view["findings"]), "diagnostics": len(view["diagnostics"])}
        print(json.dumps(payload) if mode == "json" else _output.render_kv(payload))
        return 0 if view["complete"] else 1
    try:
        view = reconciler.read_view(state.state_dir(args), time.time_ns() // 1_000_000)
    except (OSError, ValueError) as error:
        return _output.fail(mode, "findings_failed", str(error))
    print(json.dumps(view) if mode == "json" else _render_findings(view))
    return 0 if not view["stale"] else 1
