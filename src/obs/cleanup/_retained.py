"""Closed retained lifecycle envelopes; exact history is supplied by tasks' pinned reader."""
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[3]
# Vendored copies, never edited here: the retained-item schemas from tasks, and the two
# retention schemas from lore that they `$ref` by a path relative to tasks' own layout.
TASKS_SCHEMAS = ROOT / 'vendor' / 'tasks' / 'schemas'
LORE_SCHEMAS = ROOT / 'vendor' / 'lore' / 'schemas'
for directory in (TASKS_SCHEMAS, LORE_SCHEMAS):
    if not directory.is_dir():
        raise FileNotFoundError(f'retained-item schemas missing: {directory} is not a directory')

SCHEMAS = {p.name: json.loads(p.read_text()) for p in TASKS_SCHEMAS.glob('retained-*.schema.json')}
LORE_REF = '../tests/fixtures/retention/'
for name in ('record', 'manifest'):
    # The key is the `$ref` string the vendored schemas use; the file is the lore copy.
    path = LORE_SCHEMAS / (name + '.schema.json')
    if not path.is_file():
        raise FileNotFoundError(f'retained-item schemas missing: {LORE_SCHEMAS} lacks {path.name}')
    SCHEMAS[LORE_REF + path.name] = json.loads(path.read_text())
DOCUMENT = 'retained-operation.schema.json'


def _file_refs(node):
    """Every document a schema `$ref`s by file, at any depth."""
    if isinstance(node, dict):
        file = node['$ref'].partition('#')[0] if isinstance(node.get('$ref'), str) else ''
        return ({file} if file else set()).union(*map(_file_refs, node.values()))
    if isinstance(node, list):
        return set().union(*map(_file_refs, node))
    return set()


# An existing but empty or partial directory fails here, not as a KeyError at validation.
_unloaded = sorted(({DOCUMENT} | _file_refs(list(SCHEMAS.values()))) - set(SCHEMAS))
if _unloaded:
    raise FileNotFoundError('retained-item schemas missing: ' + '; '.join(
        f'{LORE_SCHEMAS} lacks {ref.removeprefix(LORE_REF)}' if ref.startswith(LORE_REF) else
        f'{TASKS_SCHEMAS} lacks {ref}' for ref in _unloaded))


def _matches(value, schema, document=DOCUMENT):
    if '$ref' in schema:
        file, _, pointer = schema['$ref'].partition('#')
        document = file or document
        target = SCHEMAS[document]
        for key in pointer.lstrip('/').split('/') if pointer else []:
            target = target[key.replace('~1', '/').replace('~0', '~')]
        if not _matches(value, target, document):
            return False
    types = dict(object=dict, array=list, string=str, integer=int, boolean=bool, null=type(None))
    if 'type' in schema and type(value) is not types[schema['type']]:
        return False
    if 'const' in schema and (type(value) is not type(schema['const']) or value != schema['const']):
        return False
    if 'enum' in schema and value not in schema['enum']:
        return False
    for key, want in [('allOf', lambda n, size: n == size),
                      ('anyOf', lambda n, size: n > 0), ('oneOf', lambda n, size: n == 1)]:
        if key in schema and not want(sum(_matches(value, s, document) for s in schema[key]), len(schema[key])):
            return False
    if 'if' in schema and _matches(value, schema['if'], document):
        if not _matches(value, schema.get('then', {}), document):
            return False
    if isinstance(value, dict):
        props = schema.get('properties', {})
        if (not set(schema.get('required', ())) <= value.keys() or
                (schema.get('additionalProperties') is False and value.keys() - props.keys())):
            return False
        if any(not _matches(v, props[k], document) for k, v in value.items() if k in props):
            return False
    if isinstance(value, list):
        if not schema.get('minItems', 0) <= len(value) <= schema.get('maxItems', float('inf')):
            return False
        if schema.get('uniqueItems') and len({json.dumps(v, sort_keys=True) for v in value}) != len(value):
            return False
        if 'items' in schema and any(not _matches(v, schema['items'], document) for v in value):
            return False
    if isinstance(value, str):
        if len(value) < schema.get('minLength', 0):
            return False
        if 'pattern' in schema and re.fullmatch(schema['pattern'], value) is None:
            return False
    if type(value) is int and value < schema.get('minimum', value):
        return False
    return True


def _unique(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError('duplicate JSON key')
        out[key] = value
    return out


def decode(raw, kind):
    def constant(value):
        raise ValueError('non-JSON constant')
    value = json.loads(raw, object_pairs_hook=_unique, parse_constant=constant)
    if not _matches(value, {'$ref': '#/$defs/' + kind}):
        raise ValueError('invalid lifecycle envelope')
    return value


def parse(raw, kind, meta):
    out = dict(meta, raw=raw, note=None, valid=False, format='retained-lifecycle-1',
               basis_status='unvalidated', bytes_inspected=False, errors=[])
    try:
        out['note'] = decode(raw, kind)
        out['valid'] = True
    except (ValueError, TypeError, RecursionError):
        out['errors'].append('invalid_lifecycle_envelope')
    return out


def validate_source(entry, kind, task, ordinal, query):
    if not entry['valid']:
        return
    try:
        current = query(task)
        if not _matches(current, {'$ref': '#/$defs/State'}) or current['task'] != task:
            raise ValueError('invalid pinned state response')
        sources = current['operations' if kind == 'OperationNote' else 'checkpoints']
        if not any(row['source'] == dict(basis=current['basis'], ordinal=ordinal)
                   and row['note'] == entry['note'] for row in sources):
            raise ValueError('note differs from its exact pinned source')
        n = entry['note']
        if kind == 'OperationNote':
            entry['reservation_status'] = n['phase']
            for value in n['input_bases']:
                query(value['task'], value['basis'])
            for value in n['outputs'].get('publications', []) + n['outputs'].get('ready_bases', []):
                old = query(value['task'], value['basis'])
                if not any(r['note']['key'] == n['key'] and r['note']['phase'] == value['phase']
                           for r in old['operations']):
                    raise ValueError('publication phase absent at its pinned basis')
            if n['phase'] == 'reconcile_ready':
                coordinator = n['input_bases'][0]
                terminal = query(coordinator['task'], coordinator['basis'], follow_ref=True)
                matches = [r for r in terminal['operations'] if r['note']['key'] == n['key'] and
                           r['note']['phase'] == 'reconciled' and
                           r['note']['outputs']['reconciliation_id'] == n['outputs']['reconciliation_id']]
                if matches:
                    proof = matches[-1]
                    ready = [p for p in proof['note']['outputs']['ready_bases'] if p['task'] == task]
                    if len(ready) != 1 or not any(r['source']['ordinal'] == ordinal and r['note'] == n
                            for r in query(task, ready[0]['basis'])['operations']):
                        raise ValueError('terminal does not bind this exact ready source')
                    entry.update(reservation_status='reconciled', reconciliation_proof=proof['source'])
        elif n['complete']:
            old = query(task, n['basis'], n['host'])
            counts = dict(kept_verified=0, kept_unknown=0, released=0)
            if not old['complete']:
                raise ValueError('checkpoint scope is incomplete')
            for row in old['items']:
                r = row['record']
                if r is None:
                    raise ValueError('checkpoint inventory is blocked')
                counts['released' if r['state'] == 'released' else 'kept_' + r['verification']] += 1
            if counts != n['counts']:
                raise ValueError('checkpoint counts disagree with exact scope')
            entry['accounting_complete'] = True
        else:
            entry['accounting_complete'] = False
        entry.update(basis_status='validated', proof_basis=current['basis'])
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as error:
        entry['errors'].append('lifecycle_source_unvalidated')
        entry['validation_detail'] = str(error)
