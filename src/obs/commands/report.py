"""`obs report`: query a report view over the index."""

import contextlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

from obs.index import db
from obs.reports import interruptions
from obs.reports import runner, trace, usage_trend
from obs.views import apply, calendar, style
from obs.commands import dates
from obs.commands import _output
from obs.decoder import DecoderError
from obs.harness import metadata
from obs import state


def profile(conn, task_id, env, *, declarations):
    """The profile view of one task; `env` resolves its call targets. Other scope filters
    are the CLI's to refuse."""
    if task_id is None:
        raise ValueError('profile requires --task and rejects other scope filters')
    if env is None:
        raise ValueError('profile requires an env to resolve call targets')
    from obs.work import activity
    from obs.postmortem import task_profile
    apply.apply_views(conn, task_id=task_id, now_ms=time.time_ns() // 1_000_000,
                      declarations=declarations)
    snapshot = activity.load(conn)
    activity.resolve_calls(snapshot, conn, env)
    conn.execute('UPDATE temp.report_params SET now_ms = ?, any_status = 1',
                 (snapshot['as_of_ms'],))
    with apply.frozen_turn_owners(conn, declarations=declarations):
        return task_profile.assemble(conn,task_id,snapshot=snapshot, declarations=declarations)


def project_colors(env):
    """Each registered project's identity color as tasks JSON reports it; tasks owns the
    assignment, so a failed lookup fails the colored report rather than guessing."""
    try:
        done = subprocess.run(['tasks','projects','--json'],env=env,capture_output=True,
                              text=True,timeout=30,stdin=subprocess.DEVNULL,check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError(f'tasks projects failed: {error}') from error
    if done.returncode != 0:
        raise ValueError(f'tasks projects failed with exit {done.returncode}: {done.stderr.strip()}')
    try:
        return {row['prefix']:(row['color'],row['color_256']) for row in json.loads(done.stdout)['projects']
                if row.get('color') is not None}
    except (ValueError, KeyError, TypeError) as error:
        raise ValueError(f'tasks projects returned an unexpected document: {error!r}') from error


def usage_painter(args, env, stream):
    """Pretty usage-trend styling under the resolved color mode; JSON never reaches here."""
    if not style.color_enabled(stream,args.report_color):
        return style.PLAIN
    return style.Painter(enabled=True,truecolor=style.truecolor(env),
                         projects=project_colors(env) if args.project is not None else {})


def render(rows, *, compact=False, painter=style.PLAIN):
    """Specialized report payloads use their renderer; other views use runner.render."""
    if isinstance(rows,dict) and rows.get('view') == 'usage-trend':
        return usage_trend.render(rows,compact=compact,painter=painter)
    if isinstance(rows,dict) and rows.get('view') == 'profile':
        from obs.postmortem import task_profile
        return task_profile.render(rows)
    if isinstance(rows,dict) and rows.get('view') == 'trace':
        return trace.render(rows)
    return runner.render(rows)


CHECKOUT = Path(__file__).resolve().parents[3]


def run(args, mode: str) -> int:
    try:
        declarations = (metadata.declarations(os.environ, CHECKOUT)
                        if args.view in (*runner.DECLARED_VIEWS, 'profile', 'usage-trend', 'trace') else None)
        state_dir = state.state_dir(args)
        painter = (usage_painter(args,os.environ,sys.stdout)
                   if args.view == "usage-trend" and mode == "pretty" else style.PLAIN)
        pause_view = args.view in ('hooks', 'interruptions')
        index_unavailable = False
        if pause_view:
            try:
                conn = db.open_index_readonly(state_dir)
            except ValueError:
                conn = None
                index_unavailable = True
        else:
            conn = (db.open_index_readonly(state_dir) if args.view in ("profile","usage-trend","trace")
                    else db.open_index(state_dir))
        try:
            if args.view == "profile":
                with db.read_snapshot(conn):
                    rows = profile(conn,args.task,os.environ, declarations=declarations)
            elif args.view == "trace":
                with db.read_snapshot(conn):
                    rows = trace.report(conn, args.task, declarations=declarations)
            elif args.view == "usage-trend":
                now_ms=time.time_ns()//1_000_000
                tz=calendar.zone(os.environ)
                start=(calendar.window(now_ms,args.days,tz)['start_ms'] if args.days is not None
                       else dates.since_ms(args.since))
                with db.read_snapshot(conn):
                    rows=usage_trend.report(conn,start_ms=start,now_ms=now_ms,tz=tz,
                        project=args.project,harness=args.harness,bucket=args.bucket or 'day', declarations=declarations)
            else:
                start = dates.since_ms(args.since) if args.since else None
                end = dates.until_ms(args.until) if args.until else None
                handoff = interruptions.collect_handoff(
                    os.environ, harness=args.harness, since_ms=start, until_ms=end) if pause_view else None
                with db.read_snapshot(conn) if pause_view and conn is not None else contextlib.nullcontext():
                    rows = runner.run_view(conn, args.view, args.project, args.harness,
                                            since_ms=start, task_id=args.task, until_ms=end, handoff=handoff, declarations=declarations)
                if index_unavailable:
                    (rows['turn_pause'] if args.view == 'hooks' else rows)['diagnostics'].append(
                        {'reason': 'index_unavailable'})
        finally:
            if conn is not None:
                conn.close()
        print(json.dumps(rows) if mode == "json" else render(rows,compact=args.compact,painter=painter))
    except (OSError, ValueError, KeyError, sqlite3.Error, DecoderError) as error:
        return _output.fail(mode, "report_failed", _output.error_detail(error))
    return 0
