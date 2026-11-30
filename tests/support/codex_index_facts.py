"""Checked normalized transport for existing native oracle controls.

Original unit cases use integer line ordinals as offsets. Preserve those row keys
while assigning one-byte synthetic spans to the decoded-only framing. Physical
byte framing is tested separately with the command producer.
"""
import copy
import importlib
import importlib.util
import json
from pathlib import Path
import sys

from obs.decoder import pinned_revision
from obs.decoder.index import IndexClient
from obs.harness.index import IndexAdapter
from obs.index.db import Restart
from support.harness_metadata import DECLARATIONS
from support.index_facts import ROOT, source


def producer():
    revision = pinned_revision(ROOT)
    root = ROOT / '.cache/harness-evidence' / revision / 'harness_evidence'
    name = '_codex_control_' + revision
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, root / '__init__.py',
                                                     submodule_search_locations=[str(root)])
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return (importlib.import_module(name + '.index_codex'),
            importlib.import_module(name + '.lines'), revision,
            json.loads((root / 'capabilities.json').read_text())['decoder_version'])


def stream(lines, native, incremental=False):
    profile, positions, revision, version = producer()
    place = positions.Place('codex', 'file', None, 'explicit', source()['path'], Path(source()['path']))
    base = {'schema': 'harness-evidence/1', 'decoder': {'revision': revision, 'version': version},
            'request': 1, 'file': 0, 'harness': 'codex', 'harness_version': None}
    start = {**base, 'object': 'file_start', 'key': 'file', 'path': source()['path'],
             'place': {'harness': 'codex', 'home': 'file', 'project': None,
                       'store': 'explicit', 'relpath': source()['path']},
             'filename_identity': None,
             'path_facts': None,
             'provenance_format': 'defaults/1', 'provenance_defaults': profile.provenance_defaults(),
             'replaces': {'from_line': native.get('next_line', 1)} if incremental else 'all'}
    values = [start]
    restart = None
    try:
        for fact in profile.extract(lines, native, place=place, text=True):
            fact = copy.deepcopy(fact)
            if 'offset' in fact:
                fact['end'] = fact['offset'] + 1
            values.append({**base, **fact})
    except Exception as error:
        if type(error).__name__ != 'Restart':
            raise
        restart = {'reason': error.reason, 'seed': error.seed}
    offset = max([e.get('end', 0) for e in values])
    checkpoint = {'next_line': native.get('next_line', 1), 'next_offset': offset,
                  'digest': '0' * 64, 'index': {}}
    values.append({**base, 'object': 'file_end', 'key': 'end', 'status': 'ok',
                   'count': len(values) - 1, 'offset': offset, 'restart': restart,
                   'state': checkpoint if restart is None else None,
                   'metadata': profile.metadata(native) if restart is None else None})
    values.append({k: v for k, v in base.items() if k != 'file'} |
                  {'object': 'request_end', 'files': 1})
    return values


def client_for(responses):
    revision, version = (responses[0][0]['decoder'][key] for key in ('revision','version'))
    client = IndexClient.__new__(IndexClient)
    client.harnesses, client.capabilities = ('claude-code', 'codex'), {}
    client.commit, client.version = revision, version
    client.checkpoint = client.restart = None
    client._request, client._closed, client._failed = 0, False, False
    client.drained = []
    def objects(request):
        for fact in responses.pop(0):
            yield copy.deepcopy(fact) | {'request': request['id']}
        client.drained.append(request['id'])
    client._objects = objects
    return client


def shared_coverage(rows):
    """Coverage rows the direct reader also keeps: it does not read a command item's text."""
    records, fields = rows
    return records, [row for row in fields if not (row['record_kind'] == 'applied:command_item'
                                                   and row['field'] in ('input:command', 'input:output'))]


def mapped(values, state=None):
    state = {} if state is None else state
    client = client_for([values])
    adapter = IndexAdapter(client, source(), declaration=DECLARATIONS['codex'])
    rows = list(adapter.parse([], state))
    return rows, adapter.session_rows(state), state


def frames():
    # The frozen capture predates the shared result exit status (decoder 22 emits null for
    # Codex), the compaction evidence (HQ 166af313) and decoder 26's injection text parts,
    # null here as for Claude. Upgrade the test wire to the current
    # contract from each event's own facts, as index_facts does for Claude: its single
    # session is the file's own, its turn context has no turn id, and its count records
    # the response's native input against the context window.
    values = json.loads((ROOT / 'tests/fixtures/harness-evidence/index/codex.json').read_text())
    current = producer()[0].provenance_defaults()
    added = ('identity.own', 'turn.id', 'turn.start', 'occupancy.input_tokens',
             'occupancy.context_window', 'compaction.id', 'compaction.trigger',
             'compaction.reason', 'compaction.usage_record', 'results[].empty', 'results[].diagnostic',
             'results[].harness_text', 'execution.commands[].command', 'execution.commands[].diagnostic',
             'execution.call_updates[].diagnostic')
    values[0]['provenance_defaults'].update({field: current[field] for field in added})
    for value in values:
        for result in value.get('results', []):
            result['exit_code'] = None
            result.update(dict.fromkeys(('empty', 'diagnostic', 'harness_text')))
        execution = value.get('execution') or {}
        for command in execution.get('commands', []):
            command.update(dict.fromkeys(('operation_seq', 'command', 'empty', 'diagnostic')))
        for update in execution.get('call_updates', []):
            update['diagnostic'] = None
        for piece in value.get('injections') or []:
            piece['text_parts'] = None
        if value['object'] == 'index_event':
            value['identity']['own'] = value['eligible']
            value['turn'] = {'id': None, 'start': False} if value['native_kind'] == 'turn_context' else None
            value['occupancy'] = ({'input_tokens': value['response']['native'].get('input_tokens'),
                                   'context_window': value['context']['context_window']}
                                  if value['native_kind'] == 'event_msg:token_count' else None)
    return values


def framed(events, *, metadata=None, incremental=False):
    """Reframe portable normalized events without manufacturing native records."""
    values = frames()
    start = values[0]
    start['replaces'] = {'from_line':1} if incremental else 'all'
    body = []
    for number, event in enumerate(events, 1):
        item = copy.deepcopy(event)
        item.update(key=f'E{number-1}', line=number, offset=number-1, end=number,
                    ref=f"file:{source()['path']}#L{number}")
        body.append(item)
    end = values[-2]
    end.update(count=len(body)+1, offset=len(body))
    end['state'].update(next_line=len(body)+1, next_offset=len(body))
    if metadata is not None:
        end['metadata'] = metadata
    return [start, *body, values[-3], end, values[-1]]
