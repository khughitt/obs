"""Fresh-process trial-window worker; select the target checkout before importing obs."""
import datetime
import json
import os
from pathlib import Path
import runpy
import signal
import socket
import sqlite3
import sys
import time

# The harness population the index-window pilot was recorded over
# (pilots.index_window.WINDOW_HARNESSES). Kept here because the worker imports `obs` from
# a target build that may predate that constant; Pi joined obs's public harnesses later
# (obs-5cff80) and stays outside this pilot.
WINDOW_HARNESSES = ('claude-code', 'codex', 'agy')


def _bind(now_ms, hostname):
    observed = {'now_ms': now_ms, 'hostname': hostname, 'time_reads': 0, 'host_reads': 0}
    def seconds():
        observed['time_reads'] += 1
        return now_ms / 1000
    def nanoseconds():
        observed['time_reads'] += 1
        return now_ms * 1_000_000
    def host():
        observed['host_reads'] += 1
        return hostname
    original = os.uname()
    time.time, time.time_ns = seconds, nanoseconds
    socket.gethostname = host
    os.uname = lambda: os.uname_result((original.sysname, host(), original.release,
                                       original.version, original.machine))
    original_datetime = datetime.datetime
    class FixedDateTime(original_datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(seconds(), tz)
    datetime.datetime = FixedDateTime
    return observed


def _reset_run_log(state, now_ms):
    """Preserve/reset only the excluded operational row for the fixed scratch clock."""
    conn = sqlite3.connect(Path(state) / 'index.sqlite')
    try:
        before = conn.execute('SELECT started_ms,finished_ms,complete FROM index_runs '
                              'WHERE started_ms=?', (now_ms,)).fetchall()
        conn.execute('DELETE FROM index_runs WHERE started_ms=?', (now_ms,))
        conn.commit()
        return [list(row) for row in before]
    finally:
        conn.close()


def _live_pipeline(job):
    """One production update of a scratch backup, with this worker's bound clock/host."""
    from obs.collect import pipeline
    from obs.harness import metadata
    state = Path(job['state'])
    if (state / 'index.sqlite').exists():
        _reset_run_log(state, job['now_ms'])
    report = pipeline.run(state, dict(os.environ), list(WINDOW_HARNESSES), None, False,
                          job['now_ms'], clock=lambda: job['now_ms'],
                          declarations=metadata.declarations(dict(os.environ), Path(job['checkout'])))
    if report['tasks']['failed'] or report['names']['status'] != 'ok' or 'skipped' in report.get('outcomes', {}):
        raise ValueError('live-source scratch update failed')
    return {'complete': True, 'report': report}


def main():
    job = json.loads(Path(sys.argv[1]).read_text())
    checkout = Path(job['checkout']).resolve(strict=True)
    sys.path.insert(0, str(checkout / 'src'))
    sys.dont_write_bytecode = True
    # All children, including git worktree list's inherited environment, use this freeze.
    os.environ.clear()
    os.environ.update(job['env'])
    observed = _bind(job['now_ms'], job['hostname'])
    if time.time_ns() != job['now_ms'] * 1_000_000 or socket.gethostname() != job['hostname']:
        raise ValueError('declared process clock/hostname not bound')
    def stopped(signum, frame):
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, stopped)
    import obs
    if Path(obs.__file__).resolve() != checkout / 'src/obs/__init__.py':
        raise ValueError('wrong selected obs package')
    if job['mode'] == 'live-index':
        try:
            result = _live_pipeline(job)
            status = 0
        except BaseException as error:
            receipt = Path(job['receipt'])
            previous = json.loads(receipt.read_text()) if receipt.exists() else {}
            receipt.write_text(json.dumps({**previous, 'status': 1, 'clock': observed,
                                           'failure': type(error).__name__}, sort_keys=True) + '\n')
            raise
    elif job['mode'] == 'cli':
        sys.argv = [str(checkout / 'bin/obs'), '--json', '--state-dir', job['state'],
                    'outcomes', 'report', '--since', job['since'], '--until', job['until'],
                    '--cohort', '--units']
        result = {'entrypoint': str(checkout / 'bin/obs')}
        try:
            runpy.run_path(str(checkout / 'bin/obs'), run_name='__main__')
            status = 0
        except SystemExit as error:
            status = error.code
    else:
        raise ValueError('unknown trial-window worker mode')
    for name, module in tuple(sys.modules.items()):
        if name.startswith('obs.') and getattr(module, '__file__', None):
            if not Path(module.__file__).resolve().is_relative_to(checkout / 'src/obs'):
                raise ValueError('mixed source package in trial-window worker')
    Path(job['receipt']).write_text(json.dumps({'status': status, 'clock': observed,
                                                'result': result, 'package': str(obs.__file__)},
                                               sort_keys=True) + '\n')
    return status


if __name__ == '__main__':
    raise SystemExit(main())
