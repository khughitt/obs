"""Mirror the shared tt log without harvesting or retaining commands/owner text."""

from datetime import datetime, timedelta
import json
import math
import os
from pathlib import Path
import re

from obs.index import db
from obs.work import join

PARSER_VERSION = 4
AGENTS = {'claude': 'claude-code', 'codex': 'codex', 'agy': 'agy'}
SELECTIONS = {None, 'affected', 'packages', 'new-db'}
CONTENT_FORM = re.compile(r'[0-9a-f]{16}')
SLOWEST_KEEP = 5
REQUIRED = {'at', 'project', 'target', 'command', 'seconds', 'exit', 'tests', 'rev',
            'dirty', 'by', 'agent', 'session', 'source'}
CATEGORIES = ('wrapper', 'hook', 'harvest', 'malformed', 'unsupported_source')


def source_path(env):
    if env.get('XDG_DATA_HOME') and not Path(env['XDG_DATA_HOME']).is_absolute():
        raise ValueError('XDG_DATA_HOME must be absolute')
    if env.get('TT_LOG'):
        path = Path(env['TT_LOG'])
    elif env.get('XDG_DATA_HOME'):
        path = Path(env['XDG_DATA_HOME']) / 'ops/runs.jsonl'
    else:
        if not env.get('HOME'):
            raise ValueError('HOME is required when tt source overrides are unset')
        path = Path(env['HOME']) / '.local/share/ops/runs.jsonl'
    if not path.is_absolute():
        raise ValueError('tt source configuration must be absolute')
    return path.resolve()


def _string(value):
    return isinstance(value, str) and bool(value.encode('utf-8'))


def _integer(value):
    return type(value) is int and -(1 << 63) <= value < (1 << 63)


def _seconds(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _content(value):
    return value is None or (isinstance(value, str) and CONTENT_FORM.fullmatch(value) is not None)


def _slowest(value):
    return value is None or (
        isinstance(value, list) and len(value) <= SLOWEST_KEEP
        and all(isinstance(entry, dict) and set(entry) == {'test', 'seconds'}
                and _string(entry['test']) and _seconds(entry['seconds'])
                for entry in value))


def parse_line(text, record_offset):
    try:
        record = json.loads(text)
        if not isinstance(record, dict):
            return 'malformed', None
        if set(record) == {'harvest'} and _string(record['harvest']):
            return 'harvest', None
        source = record.get('source')
        if source == 'hook':
            return 'hook', None
        if _string(source) and source != 'wrapper':
            return 'unsupported_source', None
        if source != 'wrapper' or not REQUIRED <= record.keys():
            return 'malformed', None
        if any(record[k] is not None and not _string(record[k])
               for k in ('project', 'rev', 'agent', 'session')):
            return 'malformed', None
        selection = record.get('selection')
        content = record.get('content')
        slowest = record.get('slowest')
        if (not _string(record['target']) or not isinstance(record['command'], str)
                or record['by'] is not None and not isinstance(record['by'], str)
                or selection is not None and not _string(selection)
                or record['dirty'] is not None and type(record['dirty']) is not bool):
            return 'malformed', None
        seconds, exit_code, tests = record['seconds'], record['exit'], record['tests']
        present = [key in record for key in ('execution', 'execution_reason')]
        if any(present) and not all(present):
            return 'malformed', None
        execution = record.get('execution', 'ran')
        reason = record.get('execution_reason', 'default')
        if execution == 'ran':
            if not _integer(exit_code) or reason not in ('default', 'policy-enabled', 'forced'):
                return 'malformed', None
        elif execution == 'skipped':
            if reason != 'policy-disabled' or any(record.get(k) is not None
                                                  for k in ('exit', 'tests', 'selection', 'slowest')):
                return 'malformed', None
        else:
            return 'malformed', None
        if (not _seconds(seconds) or not _content(content) or not _slowest(slowest)
                or tests is not None and (not _integer(tests) or tests < 0)
                or not isinstance(record['at'], str)):
            return 'malformed', None
        at = datetime.fromisoformat(record['at'])
        if at.tzinfo is None or at.utcoffset() != timedelta(0) or at.microsecond:
            return 'malformed', None
        harness = AGENTS.get(record['agent'])
        key = (join.normalize_session(record['session'], harness)
               if harness and record['session'] is not None else None)
        return 'wrapper', {
            'record_offset': record_offset, 'at_ms': int(at.timestamp() * 1000),
            'project': record['project'], 'target': record['target'], 'seconds': seconds,
            'exit_code': exit_code, 'tests': tests, 'rev': record['rev'],
            'dirty': record['dirty'], 'agent': record['agent'], 'session': record['session'],
            'selection': selection, 'content': content, 'slowest': slowest,
            'harness': harness, 'session_key': key,
            'execution': execution, 'execution_reason': reason,
        }
    except (ValueError, OverflowError):
        return 'malformed', None


def _source(conn):
    cursor = conn.execute('SELECT * FROM tt_source WHERE source_id = 1')
    row = cursor.fetchone()
    return dict(zip((c[0] for c in cursor.description), row)) if row else None


def source_status(conn):
    saved = _source(conn)
    return {'path': saved['path'] if saved else None,
            'indexed_at_ms': saved['indexed_at_ms'] if saved else None,
            'missing_since_ms': saved['missing_since_ms'] if saved else None,
            'missing': not saved or saved['missing_since_ms'] is not None,
            'partial_tail': bool(saved and saved['partial_tail']),
            'counts': json.loads(saved['counts']) if saved else dict.fromkeys(CATEGORIES, 0),
            'evidence_class': 'observed'}


def _save(conn, metadata):
    names = ', '.join(metadata)
    marks = ', '.join('?' for _ in metadata)
    updates = ', '.join(f'{name}=excluded.{name}' for name in metadata if name != 'source_id')
    conn.execute(f'INSERT INTO tt_source ({names}) VALUES ({marks}) '
                 f'ON CONFLICT(source_id) DO UPDATE SET {updates}', tuple(metadata.values()))


def ingest(conn, env, now_ms, full=False):
    path = source_path(env)
    saved = _source(conn)
    try:
        handle = path.open('rb')
    except FileNotFoundError:
        if saved and saved['path'] != str(path) or not saved and env.get('TT_LOG'):
            raise ValueError(f'tt source does not exist: {path}') from None
        metadata = saved or {'source_id': 1, 'path': str(path), 'byte_offset': 0,
                             'parser_version': PARSER_VERSION, 'counts': json.dumps(dict.fromkeys(CATEGORIES, 0))}
        metadata.update(indexed_at_ms=now_ms,
                        missing_since_ms=metadata.get('missing_since_ms') or now_ms)
        conn.execute('BEGIN IMMEDIATE')
        try:
            _save(conn, metadata)
            conn.execute('COMMIT')
        except BaseException:
            conn.execute('ROLLBACK')
            raise
        return {'bytes': 0, 'rows': 0, 'restarted': False, 'source': source_status(conn)}
    with handle:
        info = os.fstat(handle.fileno())
        identity = (str(path), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
        previous = tuple(saved[k] for k in ('path', 'device', 'inode', 'size', 'mtime_ns')) if saved else None
        current = bool(saved and saved['parser_version'] == PARSER_VERSION)
        if not full and current and identity == previous:
            # A previously absent source may have reappeared unchanged; refresh its status.
            conn.execute('UPDATE tt_source SET indexed_at_ms = ?, missing_since_ms = NULL '
                         'WHERE source_id = 1', (now_ms,))
            return {'bytes': 0, 'rows': 0, 'restarted': False, 'source': source_status(conn)}
        restart = bool(saved and (full or not current or identity[:3] != previous[:3]
                                 or saved['size'] is None or info.st_size <= saved['size']))
        offset = 0 if not saved or restart else saved['byte_offset']
        counts = dict.fromkeys(CATEGORIES, 0) if not saved or restart else json.loads(saved['counts'])
        conn.execute('BEGIN IMMEDIATE')
        try:
            lines, new_offset, partial = db.read_lines(path, offset, handle=handle, size=info.st_size)
            bytes_read = handle.tell() - offset
            if restart:
                conn.execute('DELETE FROM tt_slowest WHERE source_id = 1')
                conn.execute('DELETE FROM tt_runs WHERE source_id = 1')
            metadata = dict(zip(('path', 'device', 'inode', 'size', 'mtime_ns'), identity))
            metadata.update(source_id=1, byte_offset=new_offset, parser_version=PARSER_VERSION,
                            indexed_at_ms=now_ms, missing_since_ms=None,
                            partial_tail=int(partial), counts=json.dumps(counts))
            _save(conn, metadata)
            inserted = 0
            for record_offset, text in lines:
                kind, row = parse_line(text, record_offset)
                counts[kind] += 1
                if row is not None:
                    slowest = row.pop('slowest')
                    names = ', '.join(row)
                    marks = ', '.join('?' for _ in row)
                    conn.execute(f'INSERT INTO tt_runs (source_id, {names}) VALUES (1, {marks})',
                                 tuple(row.values()))
                    if slowest:
                        conn.executemany(
                            'INSERT INTO tt_slowest (source_id, record_offset, rank, test, seconds) '
                            'VALUES (1, ?, ?, ?, ?)',
                            [(record_offset, rank, entry['test'], entry['seconds'])
                             for rank, entry in enumerate(slowest)])
                    inserted += 1
            conn.execute('UPDATE tt_source SET counts = ? WHERE source_id = 1', (json.dumps(counts),))
            conn.execute('COMMIT')
        except BaseException:
            conn.execute('ROLLBACK')
            raise
    return {'bytes': bytes_read, 'rows': inserted, 'restarted': restart, 'source': source_status(conn)}


def runs(conn, project=None, harness=None, since_ms=None):
    cursor = conn.execute(
        'SELECT * FROM tt_runs WHERE (? IS NULL OR project = ?) '
        'AND (? IS NULL OR harness = ?) AND (? IS NULL OR at_ms >= ?) ORDER BY record_offset',
        (project, project, harness, harness, since_ms, since_ms))
    names = [c[0] for c in cursor.description]
    return [dict(zip(names, row)) for row in cursor]


def root_coverage(conn, project=None, harness=None, since_ms=None):
    rows = runs(conn, project, harness, since_ms)
    roots = {f'{h}:{sid}' for h, sid in conn.execute('SELECT DISTINCT harness, session_id FROM sessions')}
    matched = sum(r['session_key'] in roots for r in rows)
    return {'runs': len(rows), 'usable_session_runs': sum(r['session_key'] is not None for r in rows),
            'root_matches': matched, 'root_match_rate': matched / len(rows) if rows else None,
            'unknown_agent_runs': sum(r['agent'] is not None and r['agent'] not in AGENTS for r in rows),
            'unknown_selection_runs': sum(r['selection'] not in SELECTIONS for r in rows)}
