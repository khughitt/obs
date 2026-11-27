"""Decoded-only controls and wire transport for the scratch index tests."""
import copy
import json
from pathlib import Path
from obs.decoder.index import IndexClient
from obs.evidence import failures

ROOT = Path(__file__).resolve().parents[2]
CORPUS = json.loads((ROOT / 'tests/fixtures/harness-evidence/index/controls.json').read_text())
# Older captured controls predate the shared result exit status and decoder 26's injection
# text parts. Upgrade the test wire to the current contract (the failure text facts too);
# keep its independently captured obs rows unchanged.
for case in CORPUS['cases'].values():
    for stream in (case['full'], *case.get('replay', [])):
        for item in stream:
            for result in item.get('results', []):
                result['exit_code'] = None
                result.update(dict.fromkeys(('empty', 'diagnostic', 'harness_text')))
            for piece in item.get('injections') or []:
                piece['text_parts'] = None
PRODUCER = CORPUS['producer']


def restore(value):
    if isinstance(value, dict):
        if set(value) == {'$old_float'}:
            return float.fromhex(value['$old_float'])
        return {k: restore(v) for k, v in value.items()}
    return [restore(v) for v in value] if isinstance(value, list) else value


def original_index_rows(rows):
    """The frozen oracle predates the compaction-event table, the failure labels and the
    injection text parts."""
    dropped = {'tool_calls': failures.CALL_COLUMNS, 'injections': ('text_parts',)}
    return [{key: value for key, value in row.items() if key not in dropped.get(row['table'], ())}
            for row in rows if row['table'] != 'compaction_events']


def original_session_rows(sessions):
    """The frozen session oracles predate the session intent and outcome labels."""
    return [{key: value for key, value in row.items() if key not in ('intent', 'outcome')}
            for row in sessions]


def wire_client(responses):
    client = IndexClient.__new__(IndexClient)
    client.harnesses = ("claude-code",)
    client.capabilities = {}
    client.commit, client.version = PRODUCER, CORPUS['cases']['sizes.jsonl']['full'][0]['decoder']['version']
    client.checkpoint = client.restart = None
    client.process = None
    client._request, client._failed, client._closed = 0, False, False
    client.requests, client.drained = [], []
    def objects(request):
        client.requests.append(copy.deepcopy(request))
        response = responses.pop(0)
        for item in response:
            item = copy.deepcopy(item)
            item['request'] = request['id']
            if item.get('object') == 'file_start': item['path'] = request['files'][0]['path']
            yield item
        client.drained.append(request['id'])
    client._objects = objects
    return client


def source(size=10000000):
    return {'path':'/synthetic/projects/P/source.jsonl', 'size':size,
            'identity':{'device':1,'inode':2}}


def frames(name='sizes.jsonl'):
    return copy.deepcopy(CORPUS['cases'][name]['full'])


def storage_case(response_id):
    values=frames('task2-usage-storage.jsonl')
    body=[value for value in values if value.get('response',{} ) and value['response']['id']==response_id]
    body.append(values[-3])
    end=values[-2]
    end['count']=len(body)
    return [values[0],*body,end,values[-1]]
