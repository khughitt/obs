"""Frozen native outputs pin the Codex mapper across fresh, resumed and restarted reads."""
import copy
import gzip
from contextlib import closing
import json
from pathlib import Path
import unittest

from obs.evidence import coverage, failures
from obs.harness.index import IndexAdapter
from obs.index.db import Restart
from support.codex_index_facts import client_for, mapped, shared_coverage, stream, frames, framed
from support.index_facts import original_session_rows, source
from support.off_task_fixtures import RELAY_FUNCTION_ROWS, RELAY_ROWS


# Every test id of harness.test_codex at the Task 9 merge (obs bde22c99), each with one
# disposition (amendment 1, Amended Task 7).
INVENTORY = Path(__file__).resolve().parents[1] / 'fixtures' / 'codex_test_inventory.json'

LABELS = {'tool_calls':failures.CALL_COLUMNS, 'tool_commands':failures.COMMAND_COLUMNS,
          'injections':('text_parts',)}


def unlabelled(row):
    """A row as the direct reader gives it, without the failure labels and injection text
    parts it never had."""
    return {key:value for key,value in row.items() if key not in LABELS.get(row['table'], ())}


def kept_rows(rows):
    keys = {'activity_intervals':('session_id','start_offset'), 'turns':('response_id',),
            'tool_calls':('call_id',), 'skill_calls':('call_id','skill'),
            'injections':('record_offset','piece_index'), 'tool_runs':('run_id',),
            'tool_commands':('command_id',), 'file_writes':('call_id','seq'),
            'shell_calls':('call_id','seq'), 'task_commands':('call_id','seq'),
            'call_candidates':('call_id',), 'review_candidates':('record_offset',),
            'compaction_events':('session_id','record_offset')}
    return {(r['table'], *(r[k] for k in keys[r['table']])):r for r in rows}


class CodexMapping(unittest.TestCase):
    maxDiff = 3000

    def check_original_case(self, name, steps):
        checkpoints = []
        for number, step in enumerate(steps):
            with self.subTest(case=name, step=number):
                if 'resume' in step:
                    decoder, consumer, stored = copy.deepcopy(checkpoints[step['resume']])
                else:
                    decoder = {'usage_source': step['seed']} if 'seed' in step else {}
                    consumer, stored = {}, {}
                values = stream(step['lines'], decoder, incremental='decoder' in consumer)
                if 'test_polls_and_aborts' in name:
                    for event in values:
                        for fact in event.get('calls', []):
                            if fact['native_name'] == 'wait_agent':
                                self.assertEqual(fact['kind'], 'other')
                if 'restart' in step:
                    with self.assertRaises(Restart) as caught:
                        mapped(values, consumer)
                    self.assertEqual(str(caught.exception), step['restart'])
                    checkpoints.append(None)
                    continue
                rows, sessions, consumer = mapped(values, consumer)
                self.check_unprojected(name, number, rows, consumer)
                stored.update(kept_rows(map(unlabelled, rows)))
                expected = step['expected']
                self.assertEqual(stored, kept_rows(expected['rows']))
                self.assertEqual(original_session_rows(sessions), expected['sessions'])
                self.assertEqual(list(shared_coverage(coverage.rows(consumer))), expected['coverage'])
                self.assertEqual({key: consumer.get(key) for key in expected['state']}, expected['state'])
                checkpoints.append((decoder, consumer, stored))

    def check_unprojected(self, name, number, rows, state):
        if name.endswith('.test_parser_state_retains_no_transcript_content'):
            for term in ('base secret', 'prompt secret', 'command secret', 'result secret', 'summary secret'):
                self.assertNotIn(term, json.dumps(state))

        if name.endswith('.test_pending_lifecycle_keeps_no_command_text'):
            self.assertIn('call_t', state['consumer'].get('lifecycle', {}))
            self.assertNotIn('echo started', json.dumps(state))
        if name.endswith(('.test_relay_shapes_emit_one_row_per_call', '.test_rows_match_the_shared_relay_rows')):
            # The shapes case captures script, function, then script. The shared-rows case captures script.
            shared = RELAY_FUNCTION_ROWS if number == 1 else RELAY_ROWS
            expected = [{k: v for k, v in row.items() if k not in ('file_id', 'harness')} for row in shared]
            observed = [{k: json.loads(v) if k in ('tasks', 'paths', 'prefixes') else v
                         for k, v in row.items() if k != 'table'}
                        for row in rows if row['table'] == 'call_candidates']
            self.assertEqual(observed, expected)

    def test_pending_lifecycle_control_rejects_missing_call_and_retained_text(self):
        name = 'harness.test_codex.OutcomeEvidence.test_pending_lifecycle_keeps_no_command_text'
        step, = ORIGINAL_CASES[name]
        rows, _, state = mapped(stream(step['lines'], {}))
        missing = copy.deepcopy(state)
        del missing['consumer']['lifecycle']['call_t']
        leaked = copy.deepcopy(state)
        leaked['consumer']['lifecycle']['call_t']['command'] = 'tasks start demo-000004 && echo started'
        for defect, changed in [('missing call', missing), ('raw command', leaked)]:
            with self.subTest(defect=defect), self.assertRaises(AssertionError):
                self.check_unprojected(name, 0, rows, changed)

    def test_relay_controls_reject_duplicate_and_reordered_candidates(self):
        for case in ('test_relay_shapes_emit_one_row_per_call', 'test_rows_match_the_shared_relay_rows'):
            name = f'harness.test_codex.CallCandidates.{case}'
            for number, step in enumerate(ORIGINAL_CASES[name]):
                rows, _, state = mapped(stream(step['lines'], {}))
                candidates = [row for row in rows if row['table'] == 'call_candidates']
                for defect, changed in [('duplicate', [*candidates, candidates[-1]]),
                                        ('out of order', list(reversed(candidates)))]:
                    with self.subTest(case=case, step=number, defect=defect), self.assertRaises(AssertionError):
                        self.check_unprojected(name, number, changed, state)

    def test_original_codex_test_inventory_is_accounted_for(self):
        tests = json.loads(INVENTORY.read_text())['tests']
        self.assertEqual(set(ORIGINAL_CASES), {key for key, row in tests.items()
                                               if row['disposition'] != 'native'})
        self.assertEqual(len(tests), 126)
        for name, row in tests.items():
            if row['disposition'] == 'native':
                self.assertIn('tools/test_harness_evidence_index_codex.py', row['hq'])
                self.assertIn('tests/spend/test_readers.py', row['obs'])
            else:
                self.assertEqual(row['obs'], f'harness.test_codex_mapping.CodexMapping.{case_method(name)}')
                self.assertTrue(callable(getattr(self, case_method(name))))

    def test_open_cell_state_keeps_only_ids_until_the_cell_closes(self):
        from support.codex_records import CTX, META, streamed_cell_slices
        before, after = streamed_cell_slices()
        native = {}
        _, _, state = mapped(stream(list(enumerate([META, CTX, *before])), native))
        consumer = state['consumer']
        self.assertEqual(consumer['open_cells'], {'c1':'c1#c5'})
        self.assertEqual(consumer['call_roles']['c1'],
                         {'aggregate':'wait', 'operations':['wait'], 'kind':'script'})
        saved = json.dumps(state)
        self.assertNotIn('sleep 300', saved)
        self.assertNotIn('progress', saved)
        rows, _, state = mapped(stream(list(enumerate([META, CTX, *after])), native,
                                       incremental=True), json.loads(saved))
        consumer = state['consumer']
        self.assertEqual({r['run_id']:r['role'] for r in rows if r['table']=='tool_runs'
                          and r['call_id']=='c1'}, {'c1#c5':'wait', 'c1#s9':'wait'})
        # c3's cell was reused by c4 before any wait closed it, so it never closes.
        self.assertEqual(consumer['open_cells'], {'c3':'c3#c5'})
        self.assertEqual(set(consumer['call_roles']), {'c3'})


# Record ordinals, checkpoint lineage and published rows were captured together from
# the native test cases at the OBS revision recorded in the inventory.
with gzip.open(INVENTORY.with_name('codex-mapping-cases.json.gz'), 'rt') as corpus:
    ORIGINAL_CASES = json.load(corpus)


def case_method(name):
    cls, method = name.split('.')[-2:]
    return f'test_{cls}_{method.removeprefix("test_")}'


def original_test(name):
    def test(self):
        self.check_original_case(name, ORIGINAL_CASES[name])
    return test


for original_name in ORIGINAL_CASES:
    setattr(CodexMapping, case_method(original_name), original_test(original_name))


class NamedHarness(unittest.TestCase):
    """A caller that names the harness it indexes refuses a decoder placing the file as
    another harness, before any row (Ruling 27)."""

    def adapter(self, harness):
        from support.harness_metadata import DECLARATIONS
        return IndexAdapter(client_for([frames()]), source(), declaration=DECLARATIONS['codex'],
                            harness=harness)

    def test_a_named_harness_the_decoder_contradicts_is_refused(self):
        from obs.decoder import DecoderError
        rows = []
        with self.assertRaisesRegex(DecoderError, "as codex, not as the requested claude-code"):
            for row in self.adapter('claude-code').parse([], {}):
                rows.append(row)
        self.assertEqual(rows, [])

    def test_the_named_harness_the_decoder_confirms_maps_as_before(self):
        state = {}
        rows = list(self.adapter('codex').parse([], state))
        expected, _, expected_state = mapped(frames())
        self.assertEqual(rows, expected)
        self.assertEqual(state, expected_state)


class TerminalPolicy(unittest.TestCase):
    def test_context_observation_backfills_record_turns_but_snapshot_does_not(self):
        events = [e for e in frames() if e['object'] == 'index_event']
        response = next(e for e in events if e['response'])
        response['provenance']['response.id'] = {'basis':'native'}
        response['provenance'].pop('context.context_window', None)
        response['response']['id'] = 'recorded'
        response['context']['context_window'] = None
        context = copy.deepcopy(next(e for e in events if e['context'] and not e['response']))
        context['context']['context_window'] = 123
        rows, _, _ = mapped(framed([*events, context]))
        self.assertIsNone(kept_rows(rows)['turns','recorded']['context_window'])
        context['provenance']['context.context_window'] = {'source':'context_window_observation'}
        rows, _, _ = mapped(framed([*events, context]))
        self.assertEqual(kept_rows(rows)['turns','recorded']['context_window'], 123)
        response['response']['id'] = 'counted'
        response['provenance']['response.id'] = {'basis':'convention'}
        rows, _, _ = mapped(framed([*events, context, response]))
        self.assertIsNone(kept_rows(rows)['turns','counted']['context_window'])

    def test_terminal_missing_vs_explicit_storage_values(self):
        for value in (None, False, True, 2.5, 'stored', [], {}):
            for present in (False, True):
                with self.subTest(value=value, present=present):
                    values = frames()
                    response = next(e['response'] for e in values if e.get('response'))
                    response['usage']['output'] = value
                    response['usage_present']['output'] = present
                    rows, _, _ = mapped(values)
                    turn = next(r for r in rows if r['table'] == 'turns')
                    self.assertEqual(turn['output_tokens'], value if present else 0)

    def test_question_policy_counts_calls_and_suffixes_without_recommendations(self):
        values = frames()
        call = next(e['calls'][0] for e in values if e.get('calls'))
        call.update(kind='question', commands=[], operations=None, command=None)
        _, sessions, _ = mapped(values)
        self.assertEqual(sessions[0]['questions'], 2)
        self.assertEqual(sessions[0]['questions_with_rec'], 0)

    def test_all_call_text_scanned_and_prompt_bytes_accumulate(self):
        events = [e for e in frames() if e['object'] == 'index_event']
        user = next(e for e in events if e['message'] and e['message']['text'] == 'please do x')
        call = next(e['calls'][0] for e in events if e['calls'])
        call.update(kind='other', input_text='tasks note demo-000001; git commit; just test', commands=[])
        response = events.pop()
        rows, sessions, _ = mapped(framed([*events, user, response]))
        self.assertEqual(sessions[0]['tasks_cmds'], {'note':1})
        self.assertEqual((sessions[0]['commits'], sessions[0]['test_runs']), (1,1))
        self.assertEqual(next(r['prompt_bytes'] for r in rows if r['table']=='turns'),22)

    def test_named_call_survives_unnamed_completed_calls(self):
        events = [e for e in frames() if e['object'] == 'index_event']
        call_event = next(e for e in events if e['calls'])
        output = next(e for e in events if e['results'])
        response = next(e for e in events if e['response'])
        body = events[:2] + [call_event, output, response]
        for number in range(257):
            call, result, usage = copy.deepcopy((call_event, output, response))
            call_id = f'script-{number}'
            call['calls'][0].update(id=call_id, kind='script', operations=[], commands=[])
            for fact in call['execution']['call_updates']:
                fact['call_id'] = call_id
            call['execution']['operations'] = []
            result['results'][0]['call_id'] = call_id
            for fact in result['execution']['call_updates']:
                fact['call_id'] = call_id
            result['execution']['operations'] = []
            usage['response']['id'] = f'usage-{number}'
            body.extend([call, result, usage])
        late = copy.deepcopy(output)
        late['results'] = []
        late['execution']['operations'] = []
        late['execution']['call_updates'][0]['error'] = True
        rows, _, state = mapped(framed([*body, late]))
        self.assertTrue(kept_rows(rows)['tool_calls','call_1']['is_error'])
        self.assertEqual(len(state['consumer']['recent_calls']), 1)

    def test_original_script_role_assertions_also_use_normalized_operations(self):
        from obs.harness.index import _roles
        cases = [(None,'run'), ([], 'run'),
                 ([{'op':'launch','command':'cat log'}], 'run'),
                 ([{'op':'launch','command':'sleep 1'}], 'wait'),
                 ([{'op':'poll','command':None}, {'op':'launch','command':'cat log'}], 'wait'),
                 ([{'op':'poll','command':None}, {'op':'launch','command':'just test'}], 'run'),
                 ([{'op':'launch','command':None}], 'run')]
        for operations, expected in cases:
            with self.subTest(operations=operations):
                self.assertEqual(_roles({'kind':'script','command':None,'operations':operations})['aggregate'], expected)

    def test_completed_call_classifications_retire_without_losing_late_run_roles(self):
        values = frames()
        result = next(e for e in values if e.get('results'))
        run = {'session_id':'c1','call_id':'call_1','run_id':'call_1',
               'start_ms':1,'start_hi_ms':1,'end_lo_ms':2,'end_ms':2,
               'mode':'foreground','end_basis':'result','status':'completed',
               'exit_code':None,'operation_seq':None}
        result['execution']['runs'] = [run]
        rows, _, state = mapped(values)
        self.assertEqual(state['consumer']['call_roles'], {})
        late = copy.deepcopy(result)
        late['results'] = []
        late['execution']['operations'] = []
        late['execution']['runs'][0].update(status='exited', exit_code=1)
        rows, _, state = mapped(framed([late], incremental=True), state)
        self.assertEqual(next(r['role'] for r in rows if r['table']=='tool_runs'), 'run')
        saved = json.dumps(state['consumer'])
        self.assertNotIn('ls -l', saved)
        self.assertNotIn('input_text', saved)

    def test_terminal_arithmetic_presence_and_sqlite_storage(self):
        import sqlite3
        from obs.index import db
        # Portable normalized counters: absent operands, one missing operand,
        # booleans, fractions, negatives and oversized SQLite integers.
        cases = [(None,None,None,False,False,False,(0,0,0)),
                 (None,5,-5,False,True,True,(0,5,-5)),
                 (8,None,8,True,False,True,(8,0,8)),
                 (True,False,1,True,True,True,(True,False,1)),
                 (2.5,4.5,-2.0,True,True,True,(2.5,4.5,-2.0)),
                 (2**70,0,2**70,True,True,True,(2**70,0,2**70))]
        for context, cached, uncached, has_context, has_cached, has_uncached, expected in cases:
            with self.subTest(expected=expected):
                values = frames()
                response = next(e['response'] for e in values if e.get('response'))
                response['usage'].update(context_total=context, cache_read=cached,
                                         input_uncached=uncached, uncached_total=uncached)
                response['usage_present'].update(context_total=has_context, cache_read=has_cached,
                                                input_uncached=has_uncached, uncached_total=has_uncached)
                rows, _, _ = mapped(values)
                row = next(r for r in rows if r['table']=='turns')
                self.assertEqual(tuple(row[k] for k in ('context_tokens','cached_tokens','uncached_tokens')), expected)
                with closing(sqlite3.connect(':memory:')) as conn:
                    conn.executescript(db.SCHEMA)
                    if context == 2**70:
                        with self.assertRaises(OverflowError): db._insert_adapter_row(conn, 1, 'codex', row)
                    else:
                        db._insert_adapter_row(conn, 1, 'codex', row)
                        self.assertEqual(conn.execute('SELECT context_tokens,cached_tokens,uncached_tokens FROM turns').fetchone(), expected)
        for field in ('output', 'thinking', 'cache_write'):
            for value in (None, False, 2.5, 'stored', [], {}):
                with self.subTest(field=field, value=value):
                    values = frames()
                    response = next(e['response'] for e in values if e.get('response'))
                    response['usage'][field] = value
                    response['usage_present'][field] = True
                    rows, _, _ = mapped(values)
                    row = next(r for r in rows if r['table']=='turns')
                    with closing(sqlite3.connect(':memory:')) as conn:
                        conn.executescript(db.SCHEMA)
                        if value is None:
                            with self.assertRaises(sqlite3.IntegrityError): db._insert_adapter_row(conn, 1, 'codex', row)
                        elif isinstance(value, (list, dict)):
                            with self.assertRaises(sqlite3.ProgrammingError): db._insert_adapter_row(conn, 1, 'codex', row)
                        else:
                            db._insert_adapter_row(conn, 1, 'codex', row)

    def test_foreground_role_window_is_bounded_and_session_role_survives_it(self):
        events = [e for e in frames() if e['object']=='index_event']
        call = next(e for e in events if e['calls'])
        output = next(e for e in events if e['results'])
        usage = next(e for e in events if e['response'])
        body = events[:2]
        for number in range(258):
            called, result, response = copy.deepcopy((call, output, usage))
            call_id = f'call-{number}'
            called['calls'][0]['id'] = call_id
            result['results'][0]['call_id'] = call_id
            for event in (called, result):
                for group in ('call_updates','operations'):
                    for fact in event['execution'][group]: fact['call_id'] = call_id
            result['execution']['runs'] = [{'session_id':'c1','call_id':call_id,'run_id':call_id,
                'start_ms':1,'start_hi_ms':1,'end_lo_ms':2,'end_ms':2,
                'mode':'exec_session' if number==0 else 'foreground',
                'end_basis':'result','status':'completed','exit_code':None,'operation_seq':None}]
            response['response']['id'] = f'usage-{number}'
            body.extend((called, result, response))
        _, _, state = mapped(framed(body))
        consumer = state['consumer']
        self.assertEqual(consumer['call_roles'], {})
        self.assertEqual(len(consumer['recent_run_roles']), 256)
        self.assertEqual(consumer['session_roles'], {'call-0':'run'})
        self.assertNotIn('call-1', [run_id for run_id,role in consumer['recent_run_roles']])


class RecentOccurrences(unittest.TestCase):
    """Normalized counterparts of the oracle's ordered256-entry recent windows."""

    def occurrence(self, number, call_id='reused', command=None):
        events = [e for e in frames() if e['object']=='index_event']
        call = next(e for e in events if e['calls'])
        result = next(e for e in events if e['results'])
        usage = next(e for e in events if e['response'])
        command = command or ('sleep 1' if number % 2 == 0 else 'just test')
        start = 1000 + number * 10
        call['at_ms'], result['at_ms'], usage['at_ms'] = start, start+2, start+3
        call['calls'][0].update(id=call_id, kind='shell', command=command,
            commands=[{'command':command,'cwd':'/repo'}], operations=None,
            input_text=command, input_bytes=number+10)
        for event in (call, result, usage):
            for group in ('runs','commands','call_updates','writes','operations'):
                event['execution'][group] = []
        result['results'][0].update(call_id=call_id, bytes=number+100)
        result['execution']['call_updates'] = [{'session_id':'c1','call_id':call_id,
            'error':False,'interrupted':False,'duration_ms':2,'diagnostic':None}]
        result['execution']['runs'] = [{'session_id':'c1','call_id':call_id,'run_id':call_id,
            'start_ms':start,'start_hi_ms':start,'end_lo_ms':start+2,'end_ms':start+2,
            'mode':'foreground','end_basis':'result','status':'completed',
            'exit_code':None,'operation_seq':None}]
        usage['response']['id'] = f'response-{number}'
        return [call, result, usage]

    def late(self, occurrence):
        event = copy.deepcopy(occurrence[1])
        event['results'] = []
        event['execution']['call_updates'][0]['error'] = True
        event['execution']['runs'][0].update(status='exited', exit_code=1)
        return event

    def indexed(self, events, state=None):
        # Checkpoint JSON is the actual consumer resume boundary, not deepcopy.
        if state is not None:
            state = json.loads(json.dumps(state))
        return mapped(framed(events, incremental=state is not None), state)

    def test_reused_id_late_update_selects_first_response_and_role_after_resume(self):
        first, second = self.occurrence(0), self.occurrence(1)
        rows, _, state = self.indexed(first)
        expected_call = kept_rows(rows)['tool_calls','reused'] | {'is_error':True, 'failure_mode':'unclassified'}
        expected_run = kept_rows(rows)['tool_runs','reused'] | {'status':'exited','exit_code':1}
        _, _, state = self.indexed(second, state)
        for _ in range(2):
            rows, _, state = self.indexed([self.late(first)], state)
            with self.subTest(window='calls'):
                self.assertEqual(kept_rows(rows)['tool_calls','reused'], expected_call)
            with self.subTest(window='roles'):
                self.assertEqual(kept_rows(rows)['tool_runs','reused'], expected_run)
        self.assertEqual(len(state['consumer']['recent_calls']), 2)
        self.assertEqual(len(state['consumer']['recent_run_roles']), 2)

    def test_eviction_counts_occurrences_and_advances_first_match_after_resume(self):
        occurrences = [self.occurrence(n) for n in range(257)]
        _, _, state = self.indexed([event for group in occurrences[:256] for event in group])
        _, _, state = self.indexed(occurrences[256], state)
        rows, _, state = self.indexed([self.late(occurrences[1])], state)
        with self.subTest(window='calls'):
            self.assertEqual(kept_rows(rows)['tool_calls','reused']['response_id'], 'response-1')
            self.assertEqual(kept_rows(rows)['tool_calls','reused']['input_bytes'], 11)
            self.assertEqual(len(state['consumer']['recent_calls']), 256)
        with self.subTest(window='roles'):
            self.assertEqual(kept_rows(rows)['tool_runs','reused']['role'], 'run')
            self.assertEqual(len(state['consumer']['recent_run_roles']), 256)
        # A distinct completed occurrence also evicts one repeated occurrence.
        _, _, state = self.indexed(self.occurrence(257, call_id='distinct'), state)
        rows, _, state = self.indexed([self.late(occurrences[2])], state)
        self.assertEqual(kept_rows(rows)['tool_calls','reused']['response_id'], 'response-2')
        self.assertEqual(kept_rows(rows)['tool_runs','reused']['role'], 'wait')

    def test_pending_call_precedes_first_retained_occurrence_after_resume(self):
        first, second = self.occurrence(0), self.occurrence(1)
        _, _, state = self.indexed(first)
        _, _, state = self.indexed(second, state)
        third = self.occurrence(2)
        _, _, state = self.indexed(third[:1], state)
        late = self.late(third)
        # A pending direct completion publishes a call update, not a recent run.
        late['execution']['runs'] = []
        rows, _, state = self.indexed([late], state)
        call = kept_rows(rows)['tool_calls','reused']
        self.assertIsNone(call['response_id'])
        self.assertEqual((call['input_bytes'],call['is_error']), (12,True))
        rows, _, state = self.indexed([late], state)
        self.assertEqual(kept_rows(rows)['tool_calls','reused']['input_bytes'], 12)


class InjectionTextParts(unittest.TestCase):
    """The pinned decoder's per-part hashes reach `injections.text_parts` unchanged."""

    def test_injection_rows_keep_text_parts(self):
        import hashlib
        import sqlite3
        from obs.index import db
        from support.codex_records import META, rec
        blocks = ['# AGENTS.md instructions for /checkout\n', '<INSTRUCTIONS>\nbe kind é\n</INSTRUCTIONS>']
        agents = rec('response_item', {'type': 'message', 'role': 'user',
                                       'content': [{'type': 'input_text', 'text': text} for text in blocks]})
        rows, _ = routes([META, agents])
        def parts(*texts):
            return json.dumps([{'sha256': hashlib.sha256(t.encode()).hexdigest(), 'utf8_bytes': len(t.encode())}
                               for t in texts], separators=(',', ':'))
        expected = {'base_instructions': parts('B' * 50), 'user_injection:# AGENTS.md': parts(*blocks)}
        injections = {row['kind']: row for key, row in rows.items() if key[0] == 'injections'}
        self.assertEqual({kind: row['text_parts'] for kind, row in injections.items()}, expected)
        with closing(sqlite3.connect(':memory:')) as conn:
            conn.executescript(db.SCHEMA)
            for row in injections.values():
                db._insert_adapter_row(conn, 1, 'codex', row)
            self.assertEqual(dict(conn.execute('SELECT kind, text_parts FROM injections')), expected)


def routes(*chunks):
    """Index appended chunks, replaying from zero with the decoder seed on Restart."""
    decoder, consumer, stored, lines = {}, None, {}, []
    for chunk in chunks:
        part = list(enumerate(chunk, len(lines)))
        lines.extend(part)
        try:
            rows, _, consumer = mapped(stream(part, decoder, incremental=consumer is not None), consumer)
        except Restart as restart:
            consumer = {'restarted': True, **restart.state}
            decoder, stored = dict(restart.state['decoder']), {}
            rows, _, consumer = mapped(stream(lines, decoder), consumer)
        stored.update(kept_rows(rows))
        decoder, consumer = (json.loads(json.dumps(value)) for value in (decoder, consumer))
    return stored, coverage.rows(consumer)


def compactions(rows):
    return sorted((key[2], row['event_id'], row['class']) for key, row in rows.items()
                  if key[0] == 'compaction_events')


class CompactionPolicy(unittest.TestCase):
    """Amendment 1 Task 10 controls: native compaction rows through the shared route."""

    def same(self, *chunks):
        rows, _ = routes(*chunks)
        return compactions(rows)

    def test_inherited_session_compaction_is_not_classified(self):
        from support.codex_records import count, meta, rec
        compact = rec('compacted', {'compaction_response_id': 'a'}, '2026-09-04T09:39:00Z')
        self.assertEqual(self.same([meta('child', parent_thread_id='parent'), meta('parent'),
                                    count(240000), compact]), [])
        self.assertEqual(self.same([meta('child'), count(240000), meta('parent'), compact,
                                    meta('child'), count(1)]), [])

    def test_the_first_session_meta_is_own(self):
        from support.codex_records import count, meta, rec
        compact = rec('compacted', {'compaction_response_id': 'a'}, '2026-09-04T09:39:00Z')
        self.assertEqual(self.same([meta('c1'), compact]), [(1, 'a', 'unknown')])
        self.assertEqual(self.same([meta('c1', forked_from_id='p'), meta('p'), meta('c1'),
                                    count(240000), compact]), [(4, 'a', 'pressure_inferred')])

    def test_record_usage_source_still_observes_occupancy(self):
        from support.codex_records import META, count, rec, record
        compact = rec('compacted', {'compaction_response_id': 'a'}, '2026-09-04T09:39:00Z')
        self.assertEqual(self.same([META, record('r1'), count(240000), compact]),
                         [(3, 'a', 'pressure_inferred')])

    def test_a_null_window_never_infers_pressure(self):
        from support.codex_records import META, rec
        usage = rec('event_msg', {'type': 'token_count', 'info': {'last_token_usage': {'input_tokens': 9},
                                  'model_context_window': None}}, '2026-09-04T10:00:00Z')
        compact = rec('compacted', {'compaction_response_id': 'a'}, '2026-09-04T10:05:00Z')
        after = rec('event_msg', {'type': 'token_count', 'info': {'last_token_usage': {'input_tokens': 1},
                                  'model_context_window': None}}, '2026-09-04T10:40:00Z')
        self.assertEqual(self.same([META, usage, compact, after]), [(2, 'a', 'idle_inferred')])

    def test_bool_and_float_occupancy_behave_as_native(self):
        from support.codex_records import META, rec
        compact = rec('compacted', {'compaction_response_id': 'a'}, '2026-09-04T10:05:00Z')
        for used, window in ((True, 1), (2.0, 3), (2, 3.0), (2, True), (240000, 258400)):
            with self.subTest(used=used, window=window):
                usage = rec('event_msg', {'type': 'token_count', 'info': {
                    'last_token_usage': {'input_tokens': used}, 'model_context_window': window}},
                    '2026-09-04T10:00:00Z')
                expected = 'pressure_inferred' if (used, window) == (240000, 258400) else 'unknown'
                self.assertEqual(self.same([META, usage, compact]), [(2, 'a', expected)])

    def test_turn_started_counts_as_unknown_and_starts_a_turn(self):
        from support.codex_records import META, count, rec
        started = rec('event_msg', {'type': 'turn_started', 'turn_id': 'resume'}, '2026-09-04T10:00:00Z')
        compact = rec('compacted', {'compaction_response_id': 'c',
            'latest_token_usage_record': {'response_id': 'c', 'turn_id': 'resume',
                                          'usage': {'input_tokens': 216410}},
            'resume_metadata': {'previous_turn_settings': {'model': 'm'}}}, '2026-09-04T10:01:00Z')
        context = rec('turn_context', {'model': 'm', 'turn_id': 'resume'}, '2026-09-04T10:01:01Z')
        window = count(1000, ts='2026-09-04T10:01:02Z')
        self.assertEqual(self.same([META, started, compact, context, window]), [(2, 'c', 'pressure_inferred')])
        _, old_coverage = routes([META, started])
        self.assertIn(('event_msg:turn_started', 0, 1), [(row['record_kind'], row['known'], row['records'])
                                                         for row in old_coverage[0]])

    def test_a_turn_start_forgets_the_turn_model(self):
        from support.codex_records import META, count, rec
        started = rec('event_msg', {'type': 'task_started', 'turn_id': 'resume'}, '2026-09-04T10:00:00Z')
        context = rec('turn_context', {'model': 'm', 'turn_id': 'resume'}, '2026-09-04T10:00:01Z')
        compact = rec('compacted', {'compaction_response_id': 'c',
            'latest_token_usage_record': {'response_id': 'c', 'turn_id': 'resume',
                                          'usage': {'input_tokens': 216410}},
            'resume_metadata': {'previous_turn_settings': {'model': 'm'}}}, '2026-09-04T10:01:00Z')
        window = count(1000, ts='2026-09-04T10:01:02Z')
        self.assertEqual(self.same([META, started, context, compact, window]), [(3, 'c', 'pressure_inferred')])
        self.assertEqual(self.same([META, started, context, compact, started, window]), [(3, 'c', 'unknown')])

    def test_every_split_between_compaction_and_its_re_yield(self):
        from support.codex_records import META, count, rec
        started = rec('event_msg', {'type': 'task_started', 'turn_id': 'resume'}, '2026-09-04T10:00:00Z')
        compact = rec('compacted', {'compaction_response_id': 'c',
            'latest_token_usage_record': {'response_id': 'c', 'turn_id': 'resume',
                                          'usage': {'input_tokens': 216410}},
            'resume_metadata': {'previous_turn_settings': {'model': 'm'}}}, '2026-09-04T10:01:00Z')
        context = rec('turn_context', {'model': 'm', 'turn_id': 'resume'}, '2026-09-04T10:01:01Z')
        lines = [META, started, compact, context, count(1000, ts='2026-09-04T10:01:02Z')]
        for cut in range(1, len(lines)):
            with self.subTest(cut=cut):
                self.assertEqual(self.same(lines[:cut], lines[cut:]), [(2, 'c', 'pressure_inferred')])

    def test_a_seeded_restart_rebuilds_compaction_state(self):
        from support.codex_records import META, count, rec, record
        usage = count(10000, ts='2026-09-04T10:00:00Z')
        compact = rec('compacted', {'compaction_response_id': 'a'}, '2026-09-04T10:05:00Z')
        after = count(20000, ts='2026-09-04T10:31:00Z')
        self.assertEqual(self.same([META, usage, compact], [record('r1'), after]),
                         [(2, 'a', 'idle_inferred')])

    def test_a_seeded_restart_starts_from_fresh_compaction_state(self):
        # The occupancy line follows the compaction in the file but is timed before it, so
        # only a consumer that kept its pre-restart context would find a valid, pressured
        # context when it re-reads the compaction (Ruling 26, M2).
        from support.codex_records import META, count, rec, record
        compact = rec('compacted', {'compaction_response_id': 'a'}, '2026-09-04T10:05:00Z')
        usage = count(240000, ts='2026-09-04T10:00:00Z')
        self.assertEqual(self.same([META, compact, usage]), [(1, 'a', 'unknown')])
        native = {}
        _, _, consumer = mapped(stream(list(enumerate([META, compact, usage])), native))
        with self.assertRaises(Restart):     # the second chunk does restart
            mapped(stream([(3, record('r1'))], native, incremental=True), consumer)
        self.assertEqual(self.same([META, compact, usage], [record('r1')]), [(1, 'a', 'unknown')])

    def test_a_later_compaction_supersedes_a_pending_row(self):
        # A is valid and below pressure, so it waits for the next timed occupancy; B arrives
        # first and drops it, and B itself has no context of its own (Ruling 26, M1).
        from support.codex_records import META, count, rec
        lines = [META, count(10000, ts='2026-09-04T10:00:00Z'),
                 rec('compacted', {'compaction_response_id': 'a'}, '2026-09-04T10:05:00Z'),
                 rec('compacted', {'compaction_response_id': 'b'}, '2026-09-04T10:06:00Z'),
                 count(20000, ts='2026-09-04T10:40:00Z')]
        expected = [(2, 'a', 'unknown'), (3, 'b', 'unknown')]
        self.assertEqual(self.same(lines), expected)
        for cut in range(1, len(lines)):
            with self.subTest(cut=cut):
                self.assertEqual(self.same(lines[:cut], lines[cut:]), expected)


class PressureParity(unittest.TestCase):
    def test_compactions_pressure_copies_the_native_threshold(self):
        from obs.harness import _compactions
        values = (None, True, False, 0, 1, -1, 3, 5, 60, 100, 2.0, 0.6, 3.0, '3', [3])
        for used in values:
            for window in values:
                with self.subTest(used=used, window=window):
                    self.assertIs(_compactions.pressure(used, window), (type(used) is int and type(window) is int
                                   and window > 0 and used * 5 >= window * 3))


class CompactionEvidenceValidation(unittest.TestCase):
    """Passed-through native values are JSON scalars; shapes are exact."""

    def rejects(self, change):
        from obs.decoder import DecoderError
        values = frames()
        events = [e for e in values if e['object'] == 'index_event']
        change(events)
        with self.assertRaises(DecoderError):
            mapped(values)

    def test_accepts_scalars_of_any_native_type(self):
        values = frames()
        events = [e for e in values if e['object'] == 'index_event']
        events[1]['turn'] = {'id': 7.5, 'start': False}
        events[-1]['occupancy'] = {'input_tokens': True, 'context_window': None}
        events[0]['compaction'] = {'summary': True, 'basis': 'native', 'rule': 'codex_compacted', 'id': None,
                                   'trigger': None, 'reason': None, 'usage_record': {
                                       'turn_id': 1, 'response_id': None, 'input_tokens': 2.5, 'model': 'm'}}
        mapped(values)

    def test_rejects_missing_or_malformed_compaction_evidence(self):
        cases = {
            'own missing': lambda e: e[0]['identity'].pop('own'),
            'own not bool': lambda e: e[0]['identity'].update(own=1),
            'turn missing': lambda e: e[0].pop('turn'),
            'occupancy missing': lambda e: e[0].pop('occupancy'),
            'turn id list': lambda e: e[1].update(turn={'id': ['t'], 'start': False}),
            'turn start not bool': lambda e: e[1].update(turn={'id': 't', 'start': 1}),
            'turn extra key': lambda e: e[1].update(turn={'id': 't', 'start': True, 'x': 1}),
            'turn context without context': lambda e: e[0].update(turn={'id': 't', 'start': False}),
            'occupancy object': lambda e: e[-1].update(occupancy={'input_tokens': {}, 'context_window': 1}),
            'occupancy missing key': lambda e: e[-1].update(occupancy={'input_tokens': 1}),
            'usage record list value': lambda e: e[0].update(compaction={
                'summary': True, 'basis': 'native', 'rule': 'codex_compacted', 'id': None, 'trigger': None,
                'reason': None, 'usage_record': {'turn_id': [1], 'response_id': None, 'input_tokens': 1, 'model': None}}),
            'usage record missing': lambda e: e[0].update(compaction={
                'summary': True, 'basis': 'native', 'rule': 'codex_compacted', 'id': None, 'trigger': None,
                'reason': None}),
        }
        for name, change in cases.items():
            with self.subTest(case=name):
                self.rejects(change)

    def test_requires_the_compaction_evidence_declarations(self):
        from obs.decoder import DecoderError
        for field in ('identity.own', 'turn.id', 'occupancy.context_window', 'compaction.usage_record'):
            with self.subTest(field=field):
                values = frames()
                values[0]['provenance_defaults'].pop(field)
                with self.assertRaises(DecoderError):
                    mapped(values)
