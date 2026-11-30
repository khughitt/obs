"""Synthetic producer stores; native spellings are confined to this fixture builder."""
from datetime import datetime, timezone
import json
import sqlite3

SESSION = 'b9000000-0000-4000-8000-000000000001'
UNKNOWN = 'b9000000-0000-4000-8000-000000000002'


def _iso(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat().replace('+00:00', 'Z')


def build(root, capabilities, cwd):
    brain = root / 'brain'
    paths = []
    for session in (SESSION, UNKNOWN):
        path = brain / session / '.system_generated/logs/transcript_full.jsonl'
        path.parent.mkdir(parents=True)
        steps = [
            dict(step_index=0, source='USER_EXPLICIT', type='USER_INPUT', status='DONE',
                 created_at='2026-11-03T15:00:00Z', content='<USER_REQUEST>Run the checks</USER_REQUEST>'),
            dict(step_index=1, source='MODEL', type='PLANNER_RESPONSE', status='DONE',
                 created_at='2026-11-03T15:00:02Z', content='Running.', model='gemini-3-pro-high',
                 input_tokens=120, cache_read_tokens=4000, output_tokens=55),
            dict(step_index=2, source='SYSTEM', type='USER_INPUT', status='DONE',
                 created_at='2026-11-03T15:00:03Z', content='Injected context'),
        ]
        if session == UNKNOWN:
            for step in steps:
                step['created_at'] = step['created_at'].replace('15:00:', '15:01:')
        path.write_text(''.join(json.dumps(s) + '\n' for s in steps))
        paths.append(path)
    mirror = paths[0].with_name('transcript.jsonl')
    mirror.write_bytes(paths[0].read_bytes())
    declaration = next(iter(capabilities['harnesses']['agy']['side_inputs'].values()))
    columns = declaration['columns']
    quoted = ', '.join(f'"{c}" TEXT' for c in columns)
    with sqlite3.connect(root / declaration['path']) as conn:
        conn.execute(f'CREATE TABLE "{declaration["table"]}" ({quoted})')
        conn.execute(f'INSERT INTO "{declaration["table"]}" VALUES ({",".join("?" for _ in columns)})',
                     [SESSION, '', json.dumps([cwd.as_uri()]), ''])
    conn.close()
    return brain, paths, declaration


def build_timed(root, capabilities, cwd, *, start_ms, hours):
    """One root session with five-minute ticks across `hours`, for activity/pilot fixtures."""
    brain = root / 'brain'
    path = brain / SESSION / '.system_generated/logs/transcript_full.jsonl'
    path.parent.mkdir(parents=True)
    steps = []
    for n, at_ms in enumerate(range(start_ms, start_ms + hours * 3600000 + 1, 5 * 60000)):
        steps.append(dict(step_index=2 * n, source='USER_EXPLICIT', type='USER_INPUT', status='DONE',
                          created_at=_iso(at_ms), content='<USER_REQUEST>private prompt sentinel</USER_REQUEST>'))
        steps.append(dict(step_index=2 * n + 1, source='MODEL', type='PLANNER_RESPONSE', status='DONE',
                          created_at=_iso(at_ms + 2000), content='ok', model='gemini-3-pro-high',
                          input_tokens=10, cache_read_tokens=0, output_tokens=5))
    path.write_text(''.join(json.dumps(s) + '\n' for s in steps))
    declaration = next(iter(capabilities['harnesses']['agy']['side_inputs'].values()))
    columns = declaration['columns']
    quoted = ', '.join(f'"{c}" TEXT' for c in columns)
    with sqlite3.connect(root / declaration['path']) as conn:
        conn.execute(f'CREATE TABLE "{declaration["table"]}" ({quoted})')
        conn.execute(f'INSERT INTO "{declaration["table"]}" VALUES ({",".join("?" for _ in columns)})',
                     [SESSION, '', json.dumps([cwd.as_uri()]), ''])
    conn.close()
    return brain, path
