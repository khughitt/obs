"""`obs env sample` and `obs env stamp`: append a host sample or a session stamp to the
environment ledger in the state directory. `obs env show`, `diff` and `components`: read a
session's environment, or a window's sessions by one component, from the index."""

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time

from obs import state
from obs.commands import _output, dates
from obs.environment import sample
from obs.index import db
from obs.views import environment

QUERIES = ("show", "diff", "components")


def _summary(command, appended) -> str:
    record = appended["record"]
    head = f"{command} {record['kind']} offset={appended['offset']} host={record['host']}"
    if "same_as" in record:
        return f"{head} same_as={record['same_as']}"
    results = record["results"]
    found = sum(entry["status"] == "found" for entry in results["tools"])
    declared = sum(entry["status"] == "found" for entry in results["declared"])
    return (f"{head} tools={found}/{len(results['tools'])} skills={len(results['skills'])} "
            f"declared={declared}/{len(results['declared'])} declarations={record['declarations']}"
            + (f" session={record['session_key']}" if "session_key" in record else ""))


def _appended(command, appended) -> dict:
    """The JSON summary of an appended record: never the record itself, which can be megabytes."""
    record = appended["record"]
    summary = {"status": command, "kind": record["kind"], "offset": appended["offset"],
               "digest": appended["digest"]}
    if "same_as" in record:
        summary["same_as"] = record["same_as"]
    return summary


def run(args, mode: str, *, environ=os.environ, runner=subprocess.run) -> int:
    """Append one record; exit 1 on `not_configured`, `lock_timeout`, `no_session` or `error`.
    The index in the state directory, when there is one, is read only, for declared names."""
    if args.env_command in QUERIES:
        return _query(args, mode, environ)
    command = "sampled" if args.env_command == "sample" else "stamped"
    conn = None
    try:
        state_dir = state.state_dir(args)
        if (state_dir / "index.sqlite").is_file():
            conn = db.open_index_readonly(state_dir)
        now_ms = time.time_ns() // 1_000_000
        if args.env_command == "sample":
            appended = sample.host_sample(state_dir, environ, now_ms=now_ms, conn=conn, run=runner)
        else:
            appended = sample.session_stamp(state_dir, environ, now_ms=now_ms, cwd=Path.cwd(), conn=conn,
                                            run=runner)
    except sample.FAILURES as error:
        return _output.fail(mode, sample.status(error), sample.reason(error))
    finally:
        if conn is not None:
            conn.close()
    if mode == "json":
        print(json.dumps(_appended(command, appended)))
    else:
        print(_summary(command, appended))
    return 0


def _query(args, mode, environ) -> int:
    """Read the index in one snapshot; `environ` supplies HOME and resolves call targets."""
    since = dates.since_ms(args.since) if getattr(args, "since", None) else None
    until = dates.until_ms(args.until) if getattr(args, "until", None) else None
    try:
        conn = db.open_index_readonly(state.state_dir(args))
        try:
            with db.read_snapshot(conn):
                if args.env_command == "show":
                    result = environment.show(conn, args.session, env=environ)
                    text = environment.render_show
                elif args.env_command == "diff":
                    result = environment.diff(conn, args.component, env=environ, ref=args.ref, since=since,
                                              until=until, project=args.project, harness=args.harness,
                                              baseline=args.baseline)
                    text = environment.render_diff
                else:
                    result = environment.components(conn, since, until, env=environ)
                    text = environment.render_components
        finally:
            conn.close()
    except environment.SessionError as error:
        return _output.fail(mode, error.kind, str(error))
    except (OSError, ValueError, KeyError, sqlite3.Error) as error:
        return _output.fail(mode, "env_query_failed", _output.error_detail(error))
    print(json.dumps(result) if mode == "json" else text(result))
    return 0
