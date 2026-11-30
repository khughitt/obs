"""Stream validated normalized index evidence from one pinned command process."""
from collections.abc import Mapping
import json
import importlib
import importlib.util
import math
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import sys
import tempfile
import time
from types import MappingProxyType

from obs.decoder import (DecoderError, resolve_revision, _environment, _integer, _json,
                         _markers, _meter_sample, _nullable_string, _path_facts, _require, _strings, _side_inputs)


def origin_kinds(value):
    """Validate an optional native-origin classification; an empty map is meaningful."""
    if value is None:
        return None
    _require(isinstance(value, dict), 'invalid origin classifications')
    for kind, fact in value.items():
        _require(isinstance(kind, str) and bool(kind) and isinstance(fact, dict)
                 and set(fact) == {'class', 'basis'}
                 and fact['class'] in ('user_typed', 'injected')
                 and fact['basis'] in ('native', 'convention', 'heuristic'),
                 'invalid origin classification')
    return value


def _fields(value, strings=(), nullable=(), integers=(), booleans=(), *, native_strings=(), native_nullable=(), check=_require):
    _require(isinstance(value, dict), 'expected typed fact object')
    _require(all(isinstance(value.get(k), str) for k in strings)
             and all(k in value and _nullable_string(value[k]) for k in nullable)
             and all(_integer(value.get(k)) for k in integers)
             and all(type(value.get(k)) is bool for k in booleans), 'invalid typed facts')
    for k in native_strings:
        _require(k in value, f'missing {k} fact')
        check(isinstance(value[k], str), f'invalid native {k} string')
    for k in native_nullable:
        _require(k in value, f'missing {k} fact')
        check(_nullable_string(value[k]), f'invalid native {k} string')


def _storage(value):
    """Opaque native storage JSON, never a semantic input to the mapper."""
    if value is None or type(value) in (str, bool, int):
        return True
    if type(value) is float:
        return math.isfinite(value)
    if isinstance(value, list):
        return all(_storage(item) for item in value)
    if isinstance(value, dict):
        return all(isinstance(key, str) and _storage(item) for key,item in value.items())
    return False


def _text_parts(value):
    """An injection's native text parts, one {sha256, utf8_bytes} each; None for a non-text value."""
    return value is None or isinstance(value, list) and all(
        isinstance(part, dict) and set(part) == {'sha256', 'utf8_bytes'}
        and isinstance(part['sha256'], str) and re.fullmatch('[0-9a-f]{64}', part['sha256']) is not None
        and _integer(part['utf8_bytes']) for part in value)


# Decoder 27's delivery/1 facts on an injection piece: all four or none (an older pin).
DELIVERY_FIELDS = frozenset(('record', 'event', 'segments', 'segment_reason'))
SEGMENT_ROLES = frozenset(('wrapper', 'user_instructions', 'project_doc', 'other'))
SEGMENT_REASONS = frozenset(('unrecognized_wrapper', 'no_separator', 'repeated_separator'))


def _delivery(piece):
    """A piece's delivery facts; segments must cover each native text part exactly."""
    _require(DELIVERY_FIELDS <= piece.keys(), 'incomplete injection delivery facts')
    _fields(piece, nullable=('record', 'event'))
    segments, reason = piece['segments'], piece['segment_reason']
    _require(reason is None or reason in SEGMENT_REASONS, 'invalid injection segment reason')
    if segments is None:
        return
    _require(reason is None and isinstance(segments, list) and segments, 'invalid injection segments')
    totals = {}
    for item in segments:
        _require(isinstance(item, dict) and set(item) == {'part', 'role', 'utf8_bytes', 'sha256'}
                 and _integer(item['part']) and _integer(item['utf8_bytes'])
                 and item['role'] in SEGMENT_ROLES and isinstance(item['sha256'], str)
                 and re.fullmatch('[0-9a-f]{64}', item['sha256']) is not None, 'invalid injection segment')
        totals[item['part']] = totals.get(item['part'], 0) + item['utf8_bytes']
    parts = piece['text_parts'] or []
    _require(totals == {i: part['utf8_bytes'] for i, part in enumerate(parts)},
             'injection segments do not cover their parts')


def _scalar(value):
    """A native JSON scalar passed through unrepaired; its type stays the mapper's test."""
    return value is None or type(value) in (str, bool, int) or type(value) is float and math.isfinite(value)


def _native_scalars(value, names, check):
    if value is not None:
        _require(isinstance(value, dict) and set(value) == set(names), 'invalid native scalar fields')
        check(all(_scalar(value[name]) for name in names), 'invalid native scalar')


def _checkpoint(value):
    _require(isinstance(value, dict) and set(value) == {'next_line','next_offset','digest','index'}
             and _integer(value['next_line'], 1) and _integer(value['next_offset'])
             and isinstance(value['digest'], str) and re.fullmatch('[0-9a-f]{64}', value['digest'])
             and isinstance(value['index'], dict), 'invalid index checkpoint')


def _proof_attributes(proof, *, declaration=False):
    required = {'native_paths','coverage_keys','basis','rule'}
    allowed = required | {'source'} if declaration else required | {'source','ref'}
    _require(isinstance(proof, dict) and proof.keys() <= allowed
             and (not declaration or required <= proof.keys()), 'invalid provenance attributes')
    for name, item in proof.items():
        if name in ('native_paths','coverage_keys'):
            _require(_strings(item), 'invalid provenance array')
        elif name == 'basis':
            _require(isinstance(item, str) and item in ('native','convention','heuristic'),
                     'invalid provenance basis')
        else:
            _require(isinstance(item, str) and (name == 'source' or bool(item)),
                     'invalid provenance string')
    return MappingProxyType({name:tuple(item) if isinstance(item,list) else item
                             for name,item in proof.items()})


def _defaults(value):
    _require(value.get('provenance_format') == 'defaults/1', 'unknown provenance format')
    defaults = value.get('provenance_defaults')
    _require(isinstance(defaults, dict) and bool(defaults)
             and all(isinstance(field,str) and bool(field) for field in defaults),
             'invalid provenance declarations')
    return MappingProxyType({field:_proof_attributes(proof,declaration=True)
                             for field,proof in defaults.items()})


def _changes(value, defaults):
    _require(isinstance(value, dict) and value.keys() <= defaults.keys(), 'invalid provenance fields')
    return MappingProxyType({field:_proof_attributes(proof) for field,proof in value.items()})


def expand_provenance(event: Mapping, defaults: Mapping) -> dict[str, dict]:
    """Expand checked sparse metadata explicitly, returning fresh full proof dicts/lists."""
    result = {}
    for field, declaration in defaults.items():
        proof = {**declaration, 'ref':event['ref'], 'revision':event['decoder']['revision'],
                 **event['provenance'].get(field,{})}
        result[field] = {name:list(item) if isinstance(item,(tuple,list)) else item
                         for name,item in proof.items()}
    return result


def _event(value, harness, features, check=_require):
    _require({'native_kind','identity','at_ms','eligible','response','flush_response','message',
              'calls','results','injections','notifications','compaction','interruption',
              'fork_boundary','turn_end','provenance'} <= value.keys(), 'missing normalized evidence')
    _fields(value, strings=('native_kind',), booleans=('eligible','flush_response'))
    _fields(value.get('identity'), native_nullable=('session','index_session','agent','parent','cwd','entrypoint','version'),
            check=check)
    _require('subagent' in value['identity'] and (type(value['identity']['subagent']) is bool
             or value['identity']['subagent'] is None),
             'invalid child identity')
    _require(value.get('at_ms') is None or type(value['at_ms']) is int, 'invalid event time')
    _require(not value['eligible'] or value['identity']['index_session'] is not None
             and (harness == 'codex' or type(value['at_ms']) is int), 'eligible event lacks identity/time')
    response = value.get('response')
    if response is not None:
        _fields(response, native_nullable=('id','model','effort'), check=check)
        phase = response.get('phase', 'fragment')
        _require(phase == ('terminal' if harness == 'codex' else 'fragment'), 'invalid response phase')
        _require(harness == 'codex' or response['id'] is not None, 'missing fragment id')
        present = response.get('usage_present')
        _require(isinstance(present, dict) and set(present)==({'input_uncached','cache_read','cache_write','output','thinking','context_total','uncached_total'}
                                              if phase == 'terminal' else {'output','thinking'})
                 and all(type(value) is bool for value in present.values()), 'invalid usage presence')
        usage = response.get('usage')
        names = {'input_uncached','cache_read','cache_write','output','thinking','context_total','uncached_total'}
        _require(isinstance(usage, dict) and set(usage) == names and 'native' in response and _storage(response['native']),
                 'invalid response usage')
        # Intermediate fragments can carry invalid values overwritten before the flush.
        # Only arithmetic components are normalized by the producer; native stays opaque.
        _require(all(_storage(v) if k in ('output','thinking') or phase == 'terminal' and k == 'cache_write'
                     else v is None or isinstance(v, (int,float)) for k,v in usage.items()),
                 'invalid arithmetic component or opaque counter storage')
        if phase == 'terminal':
            _require(all(not present[key] or usage[key] is not None for key in
                         ('input_uncached','cache_read','context_total','uncached_total')),
                     'present terminal arithmetic is null')
    message = value.get('message')
    if message is not None:
        # Codex passes through payload.role; the other adapters select their own channel.
        _fields(message, strings=('text',), integers=('joined_bytes','assistant_output_bytes'),
                booleans=('joined_nonempty',), native_strings=('channel',),
                check=check if harness == 'codex' else _require)
        origin = message.get('origin')
        _fields(origin, nullable=('native_kind',))
        _require(_strings(origin.get('flags')), 'invalid origin flags')
        _markers(origin.get('markers'))
        tags = origin.get('unrecognized_tag')
        _require(isinstance(tags, dict) and all(type(tags.get(k)) is bool for k in ('lead','joined')),
                 'invalid origin tag')
        _require(isinstance(message.get('blocks'), list), 'invalid message blocks')
        for block in message['blocks']:
            _fields(block, strings=('text',), integers=('block','bytes'))
    for key in ('calls','results','injections','notifications'):
        _require(isinstance(value.get(key), list), f'invalid {key}')
    for call in value['calls']:
        _require(isinstance(call,dict) and ({'commands','operations','skills','patch_paths','input_text','paths'}
                                         if harness == 'codex' else {'background','questions','paths'}) <= call.keys(),
                 'missing call facts')
        _fields(call, strings=('kind',), native_strings=('native_name',), native_nullable=('id',), check=check,
                nullable=('command',) if harness == 'codex' else ('command','raw_path','skill','prompt'),
                integers=('input_bytes','block'), booleans=('paths_complete',))
        _require(call['kind'] in ('shell','file_read','file_edit','dispatch','question','skill','other','script','patch','poll')
                 and _strings(call.get('paths')) and isinstance(call.get('questions', []), list)
                 and (call.get('background') is None or type(call['background']) is bool), 'invalid call facts')
        if harness == 'codex':
            _call_execution(call, check)
        for question in call.get('questions', []):
            _require(isinstance(question, dict), 'invalid question')
            # The consumer hashes str(question); its value is not limited to text.
            _require('question' not in question or _storage(question['question']), 'invalid question policy value')
            _require(isinstance(question.get('options', []), list), 'invalid options')
            if features.get('question_option_labels', True):
                for option in question.get('options', []):
                    _require(isinstance(option, dict) and ('label' not in option or isinstance(option['label'], str)),
                             'invalid option')
            else:
                _require(_storage(question.get('options', [])), 'invalid option storage')
    for result in value['results']:
        _require(isinstance(result,dict) and {'error','interrupted','native_duration_ms','answers','truncation','exit_code'}
                 <= result.keys(), 'missing result facts')
        _require(result['exit_code'] is None or type(result['exit_code']) is int, 'invalid result exit')
        _fields(result, native_nullable=('call_id',), check=check, nullable=('background_id','agent','child_session'),
                integers=('bytes',))
        # Answers are scored only after matching; native duration is presence evidence.
        _require(all(result.get(k) is None or type(result[k]) is bool for k in ('error','interrupted'))
                 and _storage(result['native_duration_ms']) and _storage(result['answers']), 'invalid result facts')
        _failure_text(result, flags=('empty', 'harness_text'))
        cut = result.get('truncation')
        _require(cut is None or isinstance(cut, dict) and cut.get('kind') in ('none','dropped','persisted','tool_preview')
                 and all(k in cut and (cut[k] is None or type(cut[k]) is int)
                         for k in ('original_tokens','original_bytes')), 'invalid truncation facts')
    for piece in value['injections']:
        _fields(piece, strings=('native_kind',), integers=('piece','bytes'))
        _require('source' in piece and _storage(piece['source']), 'invalid injection storage source')
        _require('text_parts' in piece and _text_parts(piece['text_parts']), 'invalid injection text_parts')
        if piece.keys() & DELIVERY_FIELDS:
            _delivery(piece)
    for notice in value['notifications']:
        _fields(notice, nullable=('call_id','status'))
        _require('exit_code' in notice and (notice['exit_code'] is None or type(notice['exit_code']) is int),
                 'invalid notification exit')
    for key,flags in (('compaction',('summary',)), ('interruption',('user_marker','system')),
                      ('fork_boundary',('next_response','copied_response'))):
        if value[key] is not None:
            _fields(value[key], strings=('rule',), booleans=flags)
            _require(value[key].get('basis') in ('native','convention','heuristic'), f'invalid {key} basis')
    compaction = value['compaction']
    if compaction is not None:
        _require(all(compaction.get(key) is None or isinstance(compaction[key], str)
                     for key in ('id','trigger','reason')), 'invalid compaction identity or reason')
    turn = value.get('turn_end')
    if turn is not None:
        _fields(turn, strings=('id',), nullable=('turn',), integers=('errors_bytes',), booleans=('blocked',))
        _require(isinstance(turn.get('hooks'), list), 'invalid hooks')
        for hook in turn['hooks']:
            _require(isinstance(hook, dict) and 'command' in hook and _storage(hook['command']) and type(hook.get('blocked')) is bool
                     and all(k in hook and (hook[k] is None or type(hook[k]) is int)
                             for k in ('duration_ms','reason_bytes')), 'invalid hook facts')
    if harness == 'codex':
        _require({'context','execution'} <= value.keys(), 'missing context/execution')
        context = value['context']
        _require(response is None or context is not None, 'terminal response lacks context snapshot')
        if context is not None:
            _fields(context, native_nullable=('model','effort','cwd'), check=check)
            _require(set(context) == {'model','effort','cwd','context_window'} and _storage(context['context_window']),
                     'invalid context')
        _execution(value['execution'], check, native_kind=value['native_kind'])
        # Compaction evidence: own-session flag, turn starts/contexts, occupancy, usage record.
        _require(type(value['identity'].get('own')) is bool, 'invalid own-session identity')
        _require({'turn','occupancy'} <= value.keys(), 'missing compaction evidence')
        turn = value['turn']
        _require(turn is None or isinstance(turn, dict) and set(turn) == {'id','start'}
                 and type(turn['start']) is bool, 'invalid turn evidence')
        if turn is not None:
            check(_scalar(turn['id']), 'invalid native turn id')
        _require(turn is None or turn['start'] or context is not None, 'turn context lacks context')
        _native_scalars(value['occupancy'], ('input_tokens','context_window'), check)
        if compaction is not None:
            _require('usage_record' in compaction, 'missing compaction usage record')
            _native_scalars(compaction['usage_record'], ('turn_id','response_id','input_tokens','model'), check)


def _event_provenance(value, defaults, harness):
    value['provenance'] = _changes(value.get('provenance'), defaults)
    if harness == 'codex' and value.get('context') is not None:
        source = value['provenance'].get('context.context_window', {}).get(
            'source', defaults['context.context_window'].get('source'))
        _require(source in ('context_window_snapshot','context_window_observation'),
                 'invalid context-window source')



def _optional_ints(value, names):
    _require(all(name in value and (value[name] is None or type(value[name]) is int)
                 for name in names), 'invalid optional integer')


def _call_execution(call, check):
    _fields(call, strings=('input_text',))
    _require(_strings(call['skills']) and isinstance(call['commands'], list)
             and isinstance(call['patch_paths'], list)
             and all(_nullable_string(path) for path in call['patch_paths']), 'invalid call execution')
    for command in call['commands']:
        _fields(command, nullable=('command',), native_nullable=('cwd',), check=check)
        _require(set(command) == {'command','cwd'}, 'invalid command fields')
    operations = call['operations']
    _require(operations is None or isinstance(operations, list), 'invalid operations')
    for operation in operations or []:
        _fields(operation, strings=('op',), nullable=('command','session_id'))
        _require(set(operation) == {'op','command','session_id'}
                 and operation['op'] in ('launch','poll'), 'invalid operation')
    if call['kind'] == 'dispatch':
        _fields(call, nullable=('prompt',))


def _failure_text(value, flags=()):
    """Text that explains a failure, and what it says of itself; null is a value here."""
    _fields(value, nullable=('diagnostic',))
    _require(all(name in value and (value[name] is None or type(value[name]) is bool) for name in flags),
             'invalid failure text facts')


def _execution(value, check=_require, *, native_kind=None):
    groups = {'runs','commands','call_updates','writes','operations','diagnostics'}
    _require(isinstance(value, dict) and set(value) == groups, 'invalid execution fields')
    for group in groups - {'diagnostics'}:
        _require(isinstance(value[group], list), 'invalid execution collection')
    for row in value['runs']:
        _fields(row, strings=('mode',), native_strings=('session_id',), nullable=('end_basis','status'),
                native_nullable=('call_id',), check=check)
        _optional_ints(row, ('start_ms','start_hi_ms','end_lo_ms','end_ms','exit_code','operation_seq'))
        _require(row['operation_seq'] is None or row['operation_seq'] >= 0, 'invalid operation index')
        _require(set(row) == {'session_id','run_id','call_id','start_ms','start_hi_ms','end_lo_ms','end_ms',
                              'mode','end_basis','operation_seq','status','exit_code'}, 'invalid run fields')
        # A foreground run reuses the native call ID. Other run IDs are constructed strings.
        copied = row['mode'] == 'foreground' and row['run_id'] == row['call_id']
        validate_id = check if copied else _require
        validate_id(_nullable_string(row['run_id']), 'invalid run id')
    for row in value['commands']:
        _fields(row, strings=('timing','source','attribution'), native_strings=('session_id',),
                native_nullable=('call_id',), check=check)
        _optional_ints(row, ('start_ms','end_ms','exit_code','operation_seq'))
        _require(set(row) == {'session_id','command_id','call_id','start_ms','end_ms','timing','exit_code',
                              'source','attribution','operation_seq','command','empty','diagnostic'},
                 'invalid command fields')
        copied = row['attribution'] == 'call_id' and row['command_id'] == row['call_id']
        # A completion joined by process ID carries the generated run ID. When a tool
        # output supplies the launch after the item arrived, the row keeps the native item ID.
        item_id = row['source'] == 'item' and (
            native_kind == 'event_msg:item_completed' and row['attribution'] in ('none', 'position')
            or native_kind in ('response_item:function_call_output', 'response_item:custom_tool_call_output')
            and row['attribution'] == 'process_id')
        validate_id = check if copied or item_id else _require
        validate_id(_nullable_string(row['command_id']), 'invalid command id')
        _require(row['operation_seq'] is None or row['operation_seq'] >= 0, 'invalid operation index')
        _fields(row, nullable=('command',))
        _failure_text(row, flags=('empty',))
    for row in value['call_updates']:
        _fields(row, native_strings=('session_id',), native_nullable=('call_id',), check=check, booleans=('error','interrupted'))
        _optional_ints(row, ('duration_ms',))
        _require(set(row) == {'session_id','call_id','error','interrupted','duration_ms','diagnostic'},
                 'invalid call update')
        _failure_text(row)
    for row in value['writes']:
        _fields(row, strings=('status',), native_strings=('session_id',), native_nullable=('call_id',),
                check=check, nullable=('path',), integers=('seq',))
        _optional_ints(row, ('at_ms',))
        _require(set(row) == {'session_id','call_id','at_ms','seq','path','status'}
                 and row['status'] in ('ok','failed','unknown','resolved'), 'invalid write')
    for row in value['operations']:
        _fields(row, strings=('status',), native_nullable=('call_id',), check=check, integers=('seq',))
        _require(set(row) == {'call_id','seq','status'} and row['status'] in ('ok','failed','unknown'),
                 'invalid operation outcome')
    _diagnostics(value['diagnostics'])


def _diagnostics(value):
    _require(isinstance(value, dict) and all(isinstance(k, str) and _integer(v) for k,v in value.items()),
             'invalid diagnostics')


def _metadata(value, check=_require):
    _require(isinstance(value, dict) and set(value) == {'identity','usage_source','run_diagnostics','command_diagnostics'},
             'invalid terminal metadata')
    identity = value['identity']
    if identity is not None:
        _fields(identity, native_nullable=('thread_id',), check=check)
        _require(set(identity) == {'thread_id','ancestors','conflicts'}
                 and isinstance(identity['ancestors'], list) and isinstance(identity['conflicts'], list),
                 'invalid metadata identity')
        check(_strings(identity['ancestors']) and _strings(identity['conflicts']), 'invalid native metadata identity')
    _require(value['usage_source'] in (None,'none','count','record'), 'invalid usage source')
    for name in ('run_diagnostics','command_diagnostics'):
        if value[name] is not None:
            _diagnostics(value[name])


def _metadata_declarations(value, defaults):
    for name in ('run_diagnostics','command_diagnostics'):
        if isinstance(value, dict) and isinstance(value.get(name), dict):
            _require(set(value[name]) == {key.removeprefix('metadata.' + name + '.') for key in defaults
                                          if key.startswith('metadata.' + name + '.')}, 'undeclared metadata counters')

def _coverage(value):
    _fields(value, integers=('malformed',), booleans=('partial_tail',))
    for kind in ('records','fields'):
        _require(isinstance(value.get(kind), list), 'invalid coverage rows')
        keys = set()
        for row in value[kind]:
            _fields(row, strings=('session_id','day','record_kind'),
                    integers=('records','known') if kind == 'records' else ('seen','present'))
            if kind == 'fields':
                _fields(row, strings=('field',))
                _require(row['present'] <= row['seen'], 'invalid presence count')
            else:
                _require(row['known'] in (0,1), 'invalid known count')
            key = tuple(row[k] for k in ('session_id','day','record_kind')) + ((row['field'],) if kind=='fields' else ())
            _require(key not in keys, 'duplicate coverage row')
            keys.add(key)


class SourceParseError(DecoderError):
    """A drained request contained unusable source evidence. Its client can be reused."""

    def __init__(self, error_type: str, error_message: str):
        super().__init__(f"{error_type}: {error_message}")
        self.error_type = error_type
        self.error_message = error_message


def _rate_limits(value, harness):
    if "rate_limits" not in value:
        return
    _require(harness == "codex" and (value["object"] == "index_event" or
             value["object"] == "unparsed" and value.get("reason") == "malformed"
             and value.get("provisional") is False), "unexpected rate_limits")
    meter = value["rate_limits"]
    if meter is None and value["object"] == "index_event":
        return
    _require(isinstance(meter, dict) and meter.get("basis") == "native"
             and meter.get("rule") == "codex_rate_limits", "invalid meter provenance")
    common = {"status", "basis", "rule"}
    if meter.get("status") == "malformed":
        _require(set(meter) == common | {"reason"} and isinstance(meter["reason"], str)
                 and bool(meter["reason"]), "invalid malformed meter")
    else:
        _require(meter.get("status") == "ok" and
                 set(meter) == common | {"at_ms", "balance", "weekly_used_percent"}, "invalid meter")
        _meter_sample(meter)


class DeadlineExceeded(DecoderError):
    """A request reached its whole-request `until`: its decoder was killed, and nothing the
    request produced is a checkpoint or a restart."""


class IndexClient:
    """One lazily started process; events and terminals are validated without held files."""
    timeout = 60

    def __init__(self, env: dict, checkout: Path, revision: str, *, roots: list[dict], harnesses,
                 route: str = 'command', child_rss_out: Path | None = None):
        if route not in ('command','import'):
            raise DecoderError('Expected command or import route')
        if route == 'import' and child_rss_out is not None:
            raise DecoderError('Import route has no separate child RSS')
        self.route = route
        self.root = resolve_revision(env, Path(checkout), revision)
        self.commit = revision
        try:
            view = _json((self.root/'harness_evidence/capabilities.json').read_text())
            self.version = view['decoder_version']
            self.capabilities = view.get('harnesses', {})
            for source in self.capabilities.values():
                origin_kinds(source.get('index', {}).get('origin_kinds'))
        except (OSError, KeyError) as error:
            raise DecoderError('Missing decoder capability version') from error
        self.roots = roots
        self.harnesses = harnesses
        self.env = _environment(env)
        self.child_rss_out = Path(child_rss_out) if child_rss_out is not None else None
        if self.child_rss_out is not None:
            _require(not self.child_rss_out.exists(), 'RSS output already exists')
            self.env['LC_ALL'] = 'C'
        self.process = self.pgid = self._stderr = None
        self.checkpoint = self.restart = self.metadata = None
        self._request, self._failed, self._closed = 0, False, False
        self._buffer = b''
        self.child_rss_kib = None

    def __enter__(self):
        return self

    def _start(self):
        self._stderr = tempfile.TemporaryFile(mode='w+b')
        argv = [sys.executable,'-S','-m','harness_evidence','decode']
        if self.child_rss_out is not None:
            argv = ['/usr/bin/time','-f','%M','-o',str(self.child_rss_out),*argv]
        try:
            self.process = subprocess.Popen(argv,cwd=self.root,env=self.env,stdin=subprocess.PIPE,
                                            stdout=subprocess.PIPE,stderr=self._stderr,start_new_session=True)
            self.pgid = self.process.pid
        except OSError as error:
            self._stderr.close()
            raise DecoderError(f'Cannot start index decoder: {error}') from error

    def _stop_group(self):
        # Let GNU time reap its decoder before stopping any remaining group members.
        _require(self.pgid != os.getpgrp(), 'decoder group is caller group')
        if self.child_rss_out is not None and self.process.poll() is None:
            children = Path(f'/proc/{self.process.pid}/task/{self.process.pid}/children')
            try:
                child_pids = [int(value) for value in children.read_text().split()]
            except FileNotFoundError:
                child_pids = []
            for pid in child_pids:
                try:
                    if os.getpgid(pid) == self.pgid:
                        os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        try:
            os.killpg(self.pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(self.pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.process.wait()

    def __exit__(self, exc_type, exc, traceback):
        self._closed = True
        process = self.process
        if process is None:
            return
        failure = None
        try:
            if exc_type is not None or self._failed:
                self._stop_group()
            else:
                try:
                    process.stdin.close()
                    code = process.wait(timeout=5)
                except (BrokenPipeError, subprocess.TimeoutExpired):
                    self._stop_group()
                    raise DecoderError('Index decoder failed to exit after EOF') from None
                if code:
                    failure = DecoderError(f'Index decoder exited {code}')
            if self.child_rss_out is not None and exc_type is None and not self._failed and failure is None:
                try:
                    rss = self.child_rss_out.read_text().strip()
                except OSError as error:
                    raise DecoderError(f'Missing decoder RSS: {error}') from error
                _require(re.fullmatch('[0-9]+',rss) is not None and int(rss)>0, 'invalid decoder RSS KiB')
                self.child_rss_kib = int(rss)
        finally:
            for stream in (process.stdin,process.stdout,self._stderr):
                try:
                    stream.close()
                except BrokenPipeError:
                    pass
        if failure:
            raise failure

    def _expire(self):
        """End a request at its `until`: kill the decoder's group at once, without the
        SIGTERM grace `_stop_group` allows, since the caller's admitted time is spent."""
        _require(self.pgid != os.getpgrp(), 'decoder group is caller group')
        self._failed = True
        try:
            os.killpg(self.pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.process.wait()
        raise DeadlineExceeded('Index decoder request reached its deadline')

    def _ready(self, selector, deadline, until):
        """Wait for the decoder pipe until the per-read `deadline`; at or past the
        whole-request `until`, expire the request instead."""
        if until is None:
            remaining = deadline-time.monotonic()
            return remaining>0 and bool(selector.select(remaining))
        while True:
            now = time.monotonic()
            if now >= until:
                self._expire()
            remaining = deadline-now
            if remaining <= 0:
                return False
            if selector.select(min(remaining, until-now)):
                return True

    def _read(self, until=None):
        if until is not None and time.monotonic() >= until:
            self._expire()
        deadline = time.monotonic()+self.timeout
        chunks, chunk = [], self._buffer
        with selectors.DefaultSelector() as selector:
            selector.register(self.process.stdout,selectors.EVENT_READ)
            while True:
                line, separator, tail = chunk.partition(b'\n')
                if separator:
                    chunks.append(line)
                    self._buffer = tail
                    return _json(b''.join(chunks).decode('utf-8'))
                chunks.append(chunk)
                if not self._ready(selector, deadline, until):
                    self._stop_group()
                    raise DecoderError('Index decoder response timed out')
                chunk = os.read(self.process.stdout.fileno(),65536)
                if not chunk:
                    raise DecoderError(f'Index decoder ended before terminal (exit {self.process.poll()})')

    def _send(self, payload, until=None):
        """Bound transmission even when the live decoder stops consuming its stdin."""
        fd = self.process.stdin.fileno()
        os.set_blocking(fd, False)
        pending = memoryview(payload)
        deadline = time.monotonic()+self.timeout
        with selectors.DefaultSelector() as selector:
            selector.register(fd, selectors.EVENT_WRITE)
            while pending:
                if not self._ready(selector, deadline, until):
                    self._stop_group()
                    raise DecoderError('Index decoder request timed out')
                try:
                    sent = os.write(fd, pending)
                except BlockingIOError:
                    continue
                if sent == 0:
                    raise DecoderError('Index decoder request pipe closed')
                pending = pending[sent:]

    def _objects(self, request, until=None):
        if getattr(self, 'route', 'command') == 'import':
            # A unique package name prevents another pinned revision leaking into this run.
            name = '_obs_index_decoder_' + self.commit
            try:
                if name not in sys.modules:
                    spec = importlib.util.spec_from_file_location(name, self.root/'harness_evidence/__init__.py',
                                submodule_search_locations=[str(self.root/'harness_evidence')])
                    package = importlib.util.module_from_spec(spec)
                    sys.modules[name] = package
                    spec.loader.exec_module(package)
                _require(Path(sys.modules[name].__file__).resolve() == (self.root/'harness_evidence/__init__.py').resolve(),
                         'imported decoder is from a different resolved package')
                objects = importlib.import_module(name + '.index_stream').objects
                for value in objects(request, {'schema':'harness-evidence/1',
                                     'decoder':{'revision':self.commit,'version':self.version}}):
                    pending, checked = [value], set()
                    while pending:
                        item = pending.pop()
                        if isinstance(item, float):
                            _require(math.isfinite(item), 'non-finite imported number')
                        elif isinstance(item, (dict, list, tuple)):
                            if id(item) in checked:
                                continue
                            checked.add(id(item))
                            pending.extend(item)
                            if isinstance(item, dict):
                                pending.extend(item.values())
                    yield value
            except Exception as error:
                raise DecoderError(f'Imported decoder failed: {error}') from error
            return
        if self.process is None:
            self._start()
        self._send((json.dumps(request,allow_nan=False)+'\n').encode('ascii'), until)
        while True:
            value = self._read(until)
            yield value
            if value.get('object') == 'request_end':
                if self.process.poll() not in (None,0):
                    raise DecoderError(f'Index decoder exited {self.process.returncode}')
                return

    def events(self, source: dict, *, until: float | None = None, harness: str | None = None,
               append_only: bool = False):
        """Yield current-file facts; checkpoint/restart become usable only after both terminals.
        `until` is an absolute `time.monotonic()` bound on the whole request: every protocol
        read waits at most `min(self.timeout, until - now)`, and at or past it the decoder is
        killed and `DeadlineExceeded` raised with neither checkpoint nor restart set. None
        keeps the per-read timeout alone. For a direct Codex store, `append_only` allows
        resume from a bound checkpoint without reading the prefix again."""
        if self._closed or self._failed:
            raise DecoderError('Index decoder is closed or failed')
        if until is not None and getattr(self, 'route', 'command') == 'import':
            raise DecoderError('A whole-request until needs the command route')
        wire_source = dict(source)
        source_harness = wire_source.pop('harness', None)
        if harness is not None and source_harness is not None and harness != source_harness:
            raise DecoderError('Conflicting expected harnesses')
        expected_harness = harness if harness is not None else source_harness
        self.checkpoint = self.restart = self.metadata = None
        self._request += 1
        request = {'id':self._request,'files':[wire_source],'roots':getattr(self,'roots',[]),
                   'extract':'index','cross_file':False,'raw':False,'text':True}
        if append_only:
            request['append_only'] = True
        start = end = defaults = None
        keys, count, covered, last_end, last_line = set(),0,False,None,None
        terminal = False
        source_error = None

        def check_source(condition, message):
            # Remember the first unusable source value and continue checking the entire wire.
            nonlocal source_error
            if not condition and source_error is None:
                source_error = SourceParseError('DecoderFactError', message)

        objects = self._objects(request) if until is None else self._objects(request, until)
        try:
            for value in objects:
                _require(isinstance(value,dict), 'expected index object')
                value = dict(value)
                _require(value.get('schema') == 'harness-evidence/1'
                         and value.get('decoder') == {'revision':self.commit,'version':self.version},
                         'wrong schema/revision/version')
                value['decoder'] = MappingProxyType(dict(value['decoder']))
                _require(type(value.get('request')) is int and value['request']==self._request, 'wrong request')
                kind = value.get('object')
                _require(kind in ('file_start', 'index_event', 'unparsed', 'coverage', 'file_end', 'request_end'),
                         'missing or invalid index object kind')
                if kind == 'request_end':
                    _require(not terminal and end is not None and 'file' not in value and 'key' not in value
                             and type(value.get('files')) is int and value['files']==1, 'invalid request terminal')
                    terminal = True
                    continue
                _require(not terminal and end is None and type(value.get('file')) is int
                         and value['file']==0, 'wrong file framing')
                if start is not None:
                    _require(value.get('harness') == harness, 'wrong file harness')
                    if kind == 'index_event' and harness == 'codex' and 'rate_limits' in defaults:
                        _require('rate_limits' in value, 'missing declared rate_limits')
                _rate_limits(value, expected_harness if start is None else harness)
                key = value.get('key')
                _require(isinstance(key,str) and key not in keys, 'missing/duplicate key')
                keys.add(key)
                if start is None:
                    _require(kind=='file_start' and key=='file' and value.get('path')==source['path'], 'invalid file start')
                    _fields(value, strings=('harness',), nullable=('harness_version',))
                    _require(value['harness'] in self.harnesses, 'unsupported index harness')
                    _require(expected_harness is None or value['harness'] == expected_harness,
                             f"Decoder placed {source['path']} as {value['harness']}, "
                             f"not as the requested {expected_harness}")
                    harness = value['harness']
                    _require(isinstance(value.get('place'),dict) and 'filename_identity' in value, 'invalid file metadata')
                    _path_facts(value,value['harness'])
                    declaration = self.capabilities.get(value['harness'], {})
                    _side_inputs(value, declaration)
                    features = declaration.get('index', {}).get('features', {})
                    replacement = value.get('replaces')
                    _require(replacement=='all' or isinstance(replacement,dict) and set(replacement)=={'from_line'}
                             and _integer(replacement['from_line'],1), 'invalid replacement')
                    defaults = _defaults(value)
                    if harness == 'codex':
                        if 'rate_limits' in declaration.get('fields', {}):
                            field = declaration['fields']['rate_limits']
                            proof = defaults.get('rate_limits')
                            _require(proof is not None and proof['basis'] == 'native'
                                     and proof['rule'] == 'codex_rate_limits'
                                     and sorted(proof['native_paths']) == sorted(field['provenance'])
                                     and sorted(proof['coverage_keys']) == sorted(field['coverage_keys']),
                                     'missing or invalid rate_limits declaration')
                        _require({'context.context_window','response.phase','response.id',
                                  'execution.runs','execution.commands','execution.call_updates',
                                  'execution.writes','execution.operations','metadata.identity.thread_id',
                                  'metadata.identity.ancestors','metadata.identity.conflicts',
                                  'metadata.usage_source','identity.own','turn.id','turn.start',
                                  'occupancy.input_tokens','occupancy.context_window','compaction.id',
                                  'compaction.usage_record'} <= defaults.keys(), 'missing profile declarations')
                        _require(defaults['context.context_window'].get('source') in
                                 ('context_window_snapshot','context_window_observation'),
                                 'invalid context-window declaration')
                    value['provenance_defaults'] = defaults
                    # Keep validation independent of caller-replaceable yielded bindings.
                    place = value['place']
                    home = 'file' if place['store']=='explicit' else place['home']
                    relpath = place['relpath']
                    from_line = None if replacement=='all' else replacement['from_line']
                    start = True
                    yield value
                    continue
                if kind=='file_end':
                    _require(key=='end' and _integer(value.get('count')) and value['count']==count,
                             'invalid file count/terminal')
                    _require(value.get('status') in ('ok', 'source_error') and _integer(value.get('offset'))
                             and value['offset']<=source['size'], 'invalid file offset/status')
                    if value['status'] == 'source_error':
                        error = value.get('error')
                        _require(isinstance(error, dict) and set(error) == {'type','message'}
                                 and isinstance(error['type'], str) and bool(error['type'])
                                 and isinstance(error['message'], str)
                                 and all(k in value and value[k] is None for k in ('state','restart','metadata'))
                                 and (last_end is None or value['offset'] >= last_end),
                                 'invalid source-error terminal')
                        source_error = source_error or SourceParseError(error['type'], error['message'])
                        end = value
                        continue
                    restart = value.get('restart')
                    _require('restart' in value, 'missing restart')
                    if restart is None:
                        _require(covered, 'missing final coverage')
                        _checkpoint(value.get('state'))
                        _require(value['offset']==value['state']['next_offset'], 'checkpoint offset differs')
                        if last_end is not None:
                            _require(value['offset']>=last_end, 'checkpoint precedes events')
                    else:
                        _require(isinstance(restart,dict) and isinstance(restart.get('reason'),str)
                                 and bool(restart['reason']) and isinstance(restart.get('seed'),dict)
                                 and value.get('state') is None, 'invalid restart seed')
                    if harness == 'codex':
                        _require('metadata' in value, 'missing terminal metadata')
                        if restart is not None:
                            _require(value['metadata'] is None, 'restart has metadata')
                        else:
                            _metadata_declarations(value['metadata'], defaults)
                            _metadata(value['metadata'], check_source)
                    end = value
                    continue
                _require(not covered and kind in ('index_event','unparsed','coverage'), 'unexpected file object')
                count += 1
                if kind=='coverage':
                    _require(key=='coverage', 'invalid coverage key')
                    _coverage(value)
                    covered = True
                else:
                    _require(_integer(value.get('offset')) and _integer(value.get('end'))
                             and value['end']>value['offset'] and value['end']<=source['size']
                             and _integer(value.get('line'),1) and key==f"E{value['offset']}"
                             and isinstance(value.get('ref'),str) and isinstance(value.get('sha256'),str)
                             and re.fullmatch('[0-9a-f]{64}',value['sha256']), 'invalid event position/identity')
                    _require(last_end is None or value['offset']>=last_end, 'unordered event positions')
                    _require(last_line is None or value['line']>last_line, 'unordered event lines')
                    _require(from_line is None or value['line']>=from_line,
                             'event precedes replacement')
                    last_end,last_line = value['end'],value['line']
                    if kind=='index_event':
                        _require(value['ref']==f"{home}:{relpath}#L{value['line']}", 'wrong event source ref')
                        _event_provenance(value, defaults, harness)
                        _event(value, harness, features, check_source)
                    else:
                        _require(value.get('reason') in ('malformed','truncated')
                                 and type(value.get('provisional')) is bool, 'invalid source error evidence')
                        if value['provisional']:
                            last_end = value['offset']
                if source_error is None:
                    yield value
            _require(terminal and end is not None, 'missing file/request terminal')
            if source_error is not None:
                raise source_error
            self.checkpoint,self.restart,self.metadata = end['state'],end['restart'],end.get('metadata')
        except SourceParseError:
            raise
        except (OSError,UnicodeError,ValueError) as error:
            self._failed = True
            raise DecoderError(f'Index decoder I/O failed: {error}') from error
        except DecoderError:
            self._failed = True
            raise
