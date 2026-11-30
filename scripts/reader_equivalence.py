#!/usr/bin/env python3
"""Compare complete reader outputs on frozen inputs with fixed clock, host and index.

Queries are JSON objects with argv and optional home, cwd, index and env fields.
Paths may contain {inputs} and {state}; index defaults to the --index snapshot.
Each query runs in a fresh subprocess and writes only in the temporary state copy.
--timing-report-only discloses timing failures without making them fail equality.
"""
import argparse
import json
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile

_WORKER = '''import io,json,socket,sys,time
from pathlib import Path
request=json.load(sys.stdin)
sys.path.insert(0,str(Path(request['checkout'])/'src'))
from obs.session_logs.cli import main
socket.gethostname=lambda:request['hostname']
out,err=io.StringIO(),io.StringIO()
start=time.perf_counter()
code=main(request['argv'],request['env'],out,err,request['now_ms'])
print(json.dumps({'code':code,'stdout':out.getvalue(),'stderr':err.getvalue(),'seconds':time.perf_counter()-start}))
'''


def first_difference(old: str, new: str) -> dict | None:
    if old == new:
        return None
    before, after = old.splitlines(), new.splitlines()
    for number in range(max(len(before), len(after))):
        a = before[number] if number < len(before) else None
        b = after[number] if number < len(after) else None
        if a != b:
            def parsed(value):
                try:
                    return json.loads(value) if value is not None else None
                except ValueError:
                    return value
            return {'object': number + 1, 'old': parsed(a), 'new': parsed(b)}
    raise AssertionError('unequal outputs must have a difference')


def run(checkout, query, args, scratch):
    state = scratch.parent / 'state'
    if state.exists():
        shutil.rmtree(state)
    state.mkdir()
    def expand(value):
        return str(value).replace('{inputs}', str(args.inputs)).replace('{state}', str(state))
    home = expand(query.get('home', '{inputs}/home'))
    snapshot = Path(expand(query.get('index', str(args.index))))
    if snapshot.is_file():
        (state / 'obs').mkdir()
        shutil.copyfile(snapshot, state / 'obs/index.sqlite')
    env = {'PATH': '/usr/bin:/bin', 'HOME': home, 'XDG_STATE_HOME': str(state),
           'XDG_CONFIG_HOME': str(state / 'config'), 'GIT_CONFIG_GLOBAL': '/dev/null',
           'GIT_CONFIG_NOSYSTEM': '1', 'LANG': 'C.UTF-8'}
    env.update({key: expand(value) for key, value in query.get('env', {}).items()})
    request = {'checkout': str(checkout), 'argv': [expand(value) for value in query['argv']],
               'env': env, 'hostname': args.hostname, 'now_ms': args.now_ms}
    completed = subprocess.run([sys.executable, '-c', _WORKER], input=json.dumps(request),
                               cwd=expand(query.get('cwd', '{inputs}')), env=env,
                               capture_output=True, text=True, timeout=120)
    if completed.returncode:
        raise RuntimeError(f"reader subprocess exited {completed.returncode}: {completed.stderr}")
    return json.loads(completed.stdout)


def compare(args):
    queries = json.loads(args.queries.read_text())
    mismatches, timings = [], []
    with tempfile.TemporaryDirectory(prefix='reader-equivalence-') as directory:
        scratch = Path(directory)
        for number, query in enumerate(queries):
            results = {}
            for label in ('old', 'new'):
                place = scratch / f'{number}-{label}'
                place.mkdir()
                results[label] = run(getattr(args, label), query, args, place)
            old, new = results['old'], results['new']
            differences = {key: first_difference(old[key], new[key]) for key in ('stdout', 'stderr')
                           if old[key] != new[key]}
            if old['code'] != new['code']:
                differences['code'] = {'old': old['code'], 'new': new['code']}
            if differences:
                mismatch = {'query': query, 'differences': differences}
                mismatches.append(mismatch)
                print(json.dumps(mismatch))
            if query.get('timing'):
                samples = {label: [results[label]['seconds']] for label in ('old', 'new')}
                for repeat in range(2):
                    for label in ('old', 'new'):
                        place = scratch / f'{number}-{label}-repeat-{repeat}'
                        place.mkdir()
                        result = run(getattr(args, label), query, args, place)
                        # Repeats must reproduce complete output, too.
                        if any(result[key] != results[label][key] for key in ('code', 'stdout', 'stderr')):
                            mismatches.append({'query': query, 'repeat': repeat, 'side': label})
                        samples[label].append(result['seconds'])
                medians = {label: statistics.median(values) for label, values in samples.items()}
                ratio = medians['new'] / medians['old']
                timings.append({'query': query, 'samples': samples, 'median': medians,
                                'ratio': ratio, 'bound': 1.5, 'passed': ratio <= 1.5})
        result = {'queries': len(queries), 'mismatches': len(mismatches), 'timing': timings,
                  'timing_enforced': not args.timing_report_only,
                  'passed': not mismatches and (args.timing_report_only or all(item['passed'] for item in timings))}
        print(json.dumps(result))
        return 0 if result['passed'] else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('old', 'new', 'inputs', 'index', 'queries'):
        parser.add_argument('--' + name, required=True, type=Path)
    parser.add_argument('--now-ms', required=True, type=int)
    parser.add_argument('--hostname', required=True)
    parser.add_argument('--timing-report-only', action='store_true',
                        help='report the original timing verdict; fail only on output mismatches')
    args = parser.parse_args(argv)
    return compare(args)


if __name__ == '__main__':
    raise SystemExit(main())
