"""`obs dashboard`: build the snapshot or render health and detail views."""

import json
import os
from pathlib import Path
import socket
import sqlite3
import sys
import time

from obs.dashboard import health_view, render, review, snapshot
from obs.index import lock
from obs.views import reuse, style
from obs.commands import _output
from obs.decoder import DecoderError
from obs.harness import metadata
from obs import state


def summary_usage_error(detail: str) -> int:
    """Print the summary's structured cross-option error without exposing _output."""
    _output.fail('json','invalid_usage',detail)
    return 2


CHECKOUT = Path(__file__).resolve().parents[3]


def _store_failure(report):
    """The kind and the line for stderr when the build's reuse report fails it (reuse.failed):
    the store's original error, or the daily check's counts and first sessions and tasks. The
    snapshot is from scratch in both cases."""
    if report["reason"] == "defect":
        error, removal = report["error"], report["removal_error"]
        tail = ("the store was removed" if removal is None else
                f"the store could not be removed ({removal['type']}: {removal['message']})")
        return "reuse_defect", (f"the reuse store failed ({error['type']}: {error['message']}); "
                                f"the snapshot was built from scratch and {tail}")
    check = report["verification"]
    sessions = ", ".join(f"{harness}:{session}" for harness, session in check["sessions"]) or "none"
    return "reuse_verification", (
        f"the reuse store's daily check found {check['owner_rows']} owner rows and "
        f"{check['bookkeeping']} bookkeeping entries different (sessions: {sessions}; tasks: "
        f"{', '.join(check['tasks']) or 'none'}); the snapshot was built from scratch and the "
        "store rewritten")


def run(args, mode: str) -> int:
    try:
        state_dir = state.state_dir(args)
        out_dir = args.out or state_dir / "dashboard"
        now = time.time_ns() // 1_000_000
        if args.dashboard_command == "build":
            declarations = metadata.declarations(os.environ, CHECKOUT)
            result = snapshot.build(state_dir, out_dir, now, args.days, os.environ,
                                     socket.gethostname(), declarations=declarations,
                                     lore_context_receipt=args.lore_context_receipt,
                                     lore_context_seal=args.lore_context_seal)
            print(json.dumps(result) if mode == "json" else _output.render_kv(result))
            if reuse.failed(result["reuse"]):
                return _output.fail(mode, *_store_failure(result["reuse"]))
            return 1 if result["errors"] else 0
        command = args.dashboard_command
        if command == "summary":
            payload = snapshot.summary(state_dir,out_dir,now,args.window)
            def text():
                width,rows = render.terminal_size(sys.stdout)
                return render.render_health(payload,style.color_enabled(sys.stdout,args.summary_color),
                                            width=width,terminal_rows=rows,graph_height=args.graph_height,
                                            truecolor=style.truecolor(os.environ))
        elif command == "tasks":
            payload = snapshot.task_records(out_dir)
            text = lambda:render.render_tasks(payload,width=render.terminal_size(sys.stdout)[0])
        elif command == "attention":
            payload = snapshot.attention_view(state_dir,now)
            text = lambda:render.render_attention(payload,group=not args.all,width=render.terminal_size(sys.stdout)[0])
        elif command == "review":
            payload = review.review(state_dir, out_dir, now, args.since, os.environ)
            text = lambda: render.render_review(payload, width=render.terminal_size(sys.stdout)[0])
        else:
            try:
                health = health_view.health(snapshot.read_snapshot(out_dir),args.window)
                payload = {key:health[key] for key in ("window","markers","commits","diagnostics")}
                payload["missing"] = [name for name in health["missing"]
                                      if name in ("health_markers","health_commits")]
            except FileNotFoundError:
                payload = {"window":args.window,"markers":None,"commits":None,"diagnostics":[],
                           "missing":["health_markers","health_commits"]}
            text = lambda:render.render_changes(payload,width=render.terminal_size(sys.stdout)[0])
    except lock.Busy as error:
        return _output.fail(mode, "busy", str(error))
    except (OSError, ValueError, KeyError, sqlite3.Error, DecoderError) as error:
        return _output.fail(mode, "dashboard_failed", _output.error_detail(error))
    print(json.dumps(payload) if mode == "json" else text())
    return 0
