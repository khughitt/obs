#!/usr/bin/python3
"""Read-only tasks/git provider: replay exact frozen argv/stdin answers or refuse."""
import hashlib
import json
import os
from pathlib import Path
import re
import sys


def read_request(program, argv):
    args = argv[2:] if argv[:1] == ['-C'] and len(argv) >= 3 else argv
    if program == 'tasks':
        return bool(args) and args[0] in ('list', 'show', 'projects', 'resolve')
    return program == 'git' and args in (['worktree', 'list', '--porcelain'],
                                         ['rev-parse', '--show-toplevel'])


def request_key(program, argv, stdin):
    return hashlib.sha256(json.dumps([program, argv, stdin], separators=(',', ':')).encode()).hexdigest()


def _namespace_path(value):
    return re.fullmatch(r'/[A-Za-z0-9_./ -]{0,1023}', value) is not None


def _namespace_request(program, argv, stdin):
    # Called only for requests accepted by read_request. Constrain the exact inputs
    # independently of the replay allowlist, which admits other reads and payloads.
    if len(argv) > 256 or sum(map(len, argv)) + len(stdin) > 8192:
        return False
    if program == 'git':
        return not stdin and (argv[0] != '-C' or _namespace_path(argv[1]))
    if argv == ['resolve', '--stdin'] and stdin.endswith('\n'):
        inputs = stdin[:-1].split('\n')
    elif argv[:2] == ['resolve', '--json'] and len(argv) > 2 and not stdin:
        inputs = argv[2:]
    else:
        return False
    return all(_namespace_path(value) or re.fullmatch(r'[a-z][a-z0-9]{1,7}(?:-[0-9a-f]{6})?', value)
               for value in inputs)


def _record_undeclared(path, key, program, argv, stdin):
    row = {'reason': 'undeclared_frozen_request', 'request_sha256': key}
    if _namespace_request(program, argv, stdin):
        row.update(program=program, argv=argv, stdin=stdin)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return  # Keep the first refusal, including a refusal before archive replay.
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        handle.write(json.dumps(row, sort_keys=True) + '\n')


def prepare(bundle, expected, target):
    """Derive a compact, bound lookup once; retain the original answer bundle unchanged."""
    raw = Path(bundle).read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError('frozen answers changed')
    answers = json.loads(raw)['answers']
    target = Path(target)
    target.mkdir()
    requests = {}
    responses = target / 'responses.bin'
    with responses.open('xb') as handle:
        for row in answers:
            if not read_request(row['program'], row['argv']):
                raise ValueError('non-read frozen provider request')
            key = request_key(row['program'], row['argv'], row['stdin'])
            if key in requests:
                raise ValueError('duplicate frozen provider request')
            selected = json.dumps(row, separators=(',', ':')).encode()
            requests[key] = [handle.tell(), len(selected), hashlib.sha256(selected).hexdigest()]
            handle.write(selected)
    lookup = target / 'requests.json'
    lookup.write_text(json.dumps({'bundle_sha256': expected, 'requests': requests},
                                sort_keys=True, separators=(',', ':')))
    return {'FROZEN_REQUESTS': str(lookup),
            'FROZEN_REQUESTS_SHA256': hashlib.sha256(lookup.read_bytes()).hexdigest(),
            'FROZEN_RESPONSES': str(responses)}


def main():
    program, *argv = sys.argv[1:]
    if not read_request(program, argv):
        raise ValueError('non-read request')
    stdin = sys.stdin.read()
    raw = Path(os.environ['FROZEN_REQUESTS']).read_bytes()
    if hashlib.sha256(raw).hexdigest() != os.environ['FROZEN_REQUESTS_SHA256']:
        raise ValueError('frozen request lookup changed')
    lookup = json.loads(raw)
    if lookup['bundle_sha256'] != os.environ['FROZEN_TASKS_SHA256']:
        raise ValueError('frozen lookup source differs')
    key = request_key(program, argv, stdin)
    if key not in lookup['requests']:
        diagnostic = os.environ.get('FROZEN_REFUSAL_DIAGNOSTIC')
        if diagnostic:
            _record_undeclared(diagnostic, key, program, argv, stdin)
        raise ValueError('undeclared frozen request')
    offset, size, expected = lookup['requests'][key]
    with Path(os.environ['FROZEN_RESPONSES']).open('rb') as handle:
        handle.seek(offset)
        selected = handle.read(size)
    if len(selected) != size or hashlib.sha256(selected).hexdigest() != expected:
        raise ValueError('selected frozen answer changed')
    row = json.loads(selected)
    if (row['program'], row['argv'], row['stdin']) != (program, argv, stdin):
        raise ValueError('selected answer request differs')
    if type(row['status']) is not int or not 0 <= row['status'] <= 255:
        raise ValueError('invalid frozen command status')
    sys.stdout.write(row['stdout'])
    sys.stderr.write(row['stderr'])
    return row['status']


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (KeyError, OSError, ValueError, TypeError) as error:
        if 'FROZEN_REFUSALS' in os.environ:
            with open(os.environ['FROZEN_REFUSALS'], 'a') as handle:
                handle.write('64\n')
        print('frozen provider refused: ' + str(error), file=sys.stderr)
        raise SystemExit(64)
