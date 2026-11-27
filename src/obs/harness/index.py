"""Consumer measurement policy over the pinned normalized index stream."""
import hashlib
import json
import re
from obs.decoder import DecoderError
from obs.evidence import calls, call_targets, coverage, dispatch, failures, review_text, session_labels, waits
from obs.harness import activity_runs
from obs.harness import _compactions
from obs.harness import _failure_labels
from obs.harness.usage import PI_TOTALS
from obs.index import db

RECENT_LABELS = 256  # the decoder's own bound on loose command items
COMMAND_TEXT = frozenset({'operation_seq', 'command', 'empty', 'diagnostic'})
ACTIVE_GAP_MS = 10 * 60 * 1000
TASKS_CMD = re.compile(r"\btasks\s+(start|done|park|note|add|edit|drop|dep|feedback|prime|ready|next|list|show|check)\b")
GIT_COMMIT = re.compile(r"\bgit\s+(?:-C\s+\S+\s+)?commit\b")
TEST_CMD = re.compile(r"\b(just\s+(test|test-fast|gate|check)|npm\s+test|cargo\s+test|pytest|uv\s+run\s+pytest|tt\s+)")


def _tick(session, at_ms):
    session["start_ms"] = at_ms if session["start_ms"] is None else min(
        session["start_ms"], at_ms)
    session["end_ms"] = at_ms if session["end_ms"] is None else max(
        session["end_ms"], at_ms)
    last = session["_last_ms"]
    if last is not None and 0 < at_ms - last < ACTIVE_GAP_MS:
        session["active_seconds"] += (at_ms - last) / 1000
    session["_last_ms"] = at_ms

def _human_turn(session, at_ms):
    session["human_turns"] += 1
    if session["_last_assistant_ms"] is not None:
        session["waits"].append([session["_last_assistant_ms"], at_ms])

def _scan_command(session, command):
    for match in TASKS_CMD.finditer(command):
        name = match.group(1)
        session["tasks_cmds"][name] = session["tasks_cmds"].get(name, 0) + 1
    if GIT_COMMIT.search(command):
        session["commits"] += 1
    if TEST_CMD.search(command):
        session["test_runs"] += 1

def _run_row(run, end_ms, basis, status, exit_code):
    """A tool_runs row; Claude times come from top-level records, so both bounds are exact."""
    return {"table": "tool_runs", "session_id": run["session_id"], "run_id": run["call_id"],
            "call_id": run["call_id"], "start_ms": run["start_ms"],
            "start_hi_ms": run["start_ms"], "end_lo_ms": end_ms, "end_ms": end_ms,
            "mode": run["mode"], "end_basis": basis, "role": run["role"], "status": status,
            "exit_code": exit_code}

def _evidence_rows(call, status):
    """A call's write and lifecycle rows. A lifecycle command counts `ok` only when the
    result is not an error; an error or a missing result leaves it `unknown`."""
    evidence = call["evidence"]
    found = evidence["found"]
    return (calls.write_rows(call["session_id"], call["call_id"], call["at_ms"],
                                     evidence["writes"], status)
            + calls.lifecycle_rows(call["session_id"], call["call_id"], call["at_ms"], found,
                                           ["ok" if status == "ok" else "unknown"] * len(found)))

def _normalized(value):
    return str(value).replace("(Recommended)", "").strip()

def _digest(value):
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:16]

def _remember_questions(state, call_id, session_id, questions):
    saved = []
    for question in questions:
        labels = [_normalized(option.get("label", ""))
                  for option in question.get("options", [])]
        recommended = next((label for option, label in zip(
            question.get("options", []), labels)
                            if "Recommended" in option.get("label", "")), None)
        saved.append({
            "q": _digest(question.get("question", "")),
            "rec": _digest(recommended) if recommended is not None else None,
            "labels": [_digest(label) for label in labels],
        })
    state.setdefault("pending_questions", {})[call_id] = {
        "session_id": session_id, "questions": saved}

def _score_answers(state, call_id, tool_use_result):
    pending = state.setdefault("pending_questions", {}).pop(call_id, None)
    if pending is None:
        return
    session = state["sessions"][pending["session_id"]]
    result = tool_use_result if isinstance(tool_use_result, dict) else {}
    answers = result.get("answers") or {}
    answer_hashes = {
        _digest(question): _digest(_normalized(answer))
        for question, answer in answers.items()
    }
    for question in pending["questions"]:
        if question["rec"] is None:
            continue
        session["questions_with_rec"] += 1
        answer = answer_hashes.get(question["q"], _digest(""))
        if answer == question["rec"]:
            session["rec_accepted"] += 1
        elif answer not in question["labels"]:
            session["rec_free_text"] += 1

def _text_parts(piece):
    """The piece's per-part hashes as stored in `injections.text_parts`: compact JSON, or None."""
    parts = piece['text_parts']
    return None if parts is None else json.dumps(parts, separators=(',', ':'))

def _injection(piece, response_id=None):
    return {key: value for key, value in piece.items() if key != "emitted"} | {
        "table": "injections", "response_id": response_id}

def _session(state, identity, harness):
    session_id = identity['index_session']
    sessions = state.setdefault('sessions', {})
    session = sessions.setdefault(session_id, {
        "session_id": session_id,
        "cwd": identity["cwd"],
        "entrypoint": identity["entrypoint"],
        "harness_version": identity["version"],
        "model_first": None,
        "parent_session": None,
        "subagent": None,
        "start_ms": None,
        "end_ms": None,
        "human_turns": 0,
        "assistant_msgs": 0,
        "tool_calls": 0,
        "compactions": 0,
        "interruptions": 0,
        "active_seconds": 0.0,
        "questions": 0,
        "questions_with_rec": 0,
        "rec_accepted": 0,
        "rec_free_text": 0,
        "tasks_cmds": {},
        "commits": 0,
        "test_runs": 0,
        "waits": [],
        "intent": None,
        "outcome": None,
        "_last_ms": None,
        "_last_assistant_ms": None,
        "_prompt_bytes": 0,
        "_after_compaction": False,
    })
    session['cwd'] = session['cwd'] or identity['cwd']
    session['entrypoint'] = session['entrypoint'] or identity['entrypoint']
    session['harness_version'] = session['harness_version'] or identity['version']
    if harness in ('claude-code', 'codex'):
        # Claude and Codex facts can refine an early false role to true (Codex's native
        # OR-accumulated role); preserve their measured policy.
        session['subagent'] = bool(session['subagent'] or identity['subagent'])
    elif identity['subagent'] is not None:
        if session['subagent'] is not None and session['subagent'] != identity['subagent']:
            raise DecoderError('Conflicting known session roles')
        session['subagent'] = identity['subagent']
    session['parent_session'] = session['parent_session'] or identity['parent']
    return session



def _flush_request(state):
    request_id = state.pop('open_request', None)
    if request_id is None:
        return None
    request = state['requests'][request_id]
    usage = request['usage']
    inp, write, read = (usage[k] if usage[k] is not None else 0
                        for k in ('input_uncached','cache_write','cache_read'))
    context, uncached = request.get('totals', (inp + write + read, inp + write))
    return {'table':'turns', **{k:request[k] for k in ('session_id','response_id','seq','at_ms',
            'model','effort','after_compaction','output_text_bytes','prompt_bytes','native')},
            'context_tokens':context,'cached_tokens':read,'cache_write_tokens':write,
            'uncached_tokens':uncached,'output_tokens':usage['output'] if request['usage_present']['output'] else 0,
            'thinking_tokens':usage['thinking'] if request['usage_present']['thinking'] else 0,'context_window':None}


def _open_request(state, event, session, *, auxiliary, harness):
    response, at_ms = event['response'], event['at_ms']
    request_id = response['id']
    requests = state.setdefault('requests', {})
    if request_id not in requests:
        state['seq'] = state.get('seq',0)+1
        prompt_bytes = 0 if auxiliary else session['_prompt_bytes']
        requests[request_id] = {'session_id':session['session_id'],'response_id':request_id,
            'seq':state['seq'],'after_compaction':session['_after_compaction'],
            'output_text_bytes':0,'prompt_bytes':prompt_bytes}
        if not auxiliary:
            session['_after_compaction'] = False
            session['_prompt_bytes'] = 0
        if harness == 'pi':
            totals = [response['usage'][name] for name in PI_TOTALS]
            # The schema stores non-null numbers. Presence keeps unavailable totals unknown.
            requests[request_id]['totals'] = [value if value is not None else 0 for value in totals]
            coverage.applied(state, session['session_id'], coverage.day_of(at_ms), 'usage',
                             {name: value is not None for name, value in zip(PI_TOTALS, totals)})
    request = requests[request_id]
    model = response['model']
    if harness == 'pi' and event['provenance'].get('response.model', {}).get('rule') == 'pi_requested_model':
        model = None
    request.update(at_ms=at_ms,model=model,effort=response['effort'],
                   usage=response['usage'],usage_present=response['usage_present'],native=response['native'])
    state['open_request'] = request_id
    return request


def _candidate(call, cwd):
    if 'commands' in call and call['kind'] != 'dispatch':
        return call_targets.merge([call_targets.shell(item['command'], item['cwd']) for item in call['commands']]
            + [{'parsed':call['paths_complete'], 'tasks':[], 'paths':call['paths'], 'prefixes':[]}])
    result = {'parsed':call['paths_complete'],'tasks':[],'paths':call['paths'],'prefixes':[]}
    if call['kind']=='shell':
        return call_targets.shell(call['command'],cwd)
    if call['kind']=='dispatch':
        result['tasks'] = dispatch.prompt_ids(call['prompt'])
    return result


def _tool_result(state, result, at_ms, harness):
    call = state.setdefault('pending_tools',{}).pop(result['call_id'],None)
    if call is None:
        return []
    cut = result['truncation']
    failed = bool(result['error']) or result['exit_code'] not in (None, 0)
    rows = [{'table':'tool_calls', **{k:call[k] for k in ('session_id','response_id','call_id','at_ms','tool','input_bytes')},
        'result_bytes':result['bytes'],'is_error':failed,
        'interrupted':bool(result['interrupted']),'duration_ms':at_ms-call['at_ms'],
        'truncation':cut['kind'] if cut is not None else None,
        'original_tokens':cut['original_tokens'] if cut is not None else None,
        'original_bytes':cut['original_bytes'] if cut is not None else None,
        **(_failure_labels.claude(call,result,failed) if harness == 'claude-code' else {})}]
    if call['kind']=='shell':
        run = {'session_id':call['session_id'],'call_id':call['call_id'],'start_ms':call['at_ms'],'role':call['role']}
        if call['background'] or result['background_id']:
            run['mode']='background'
            state.setdefault('pending_runs',{})[call['call_id']]=run
            rows.append(_run_row(run,None,None,None,None))
        else:
            run['mode']='foreground'
            status='interrupted' if result['interrupted'] else 'failed' if failed else 'completed'
            rows.append(_run_row(run,at_ms,'result',status,result['exit_code']))
    if call['dispatch'] is not None and not failed and result['child_session']:
        rows.append({'table':'dispatch_prompts','session_id':call['session_id'],'call_id':call['call_id'],
                     'child_session':result['child_session'],'at_ms':call['at_ms'],
                     'task_ids':json.dumps(call['dispatch'])})
    rows += _evidence_rows(call,'failed' if failed else 'ok')
    return rows


def _human(message):
    origin = message['origin']
    starts = {m['name'] for m in origin['markers'] if m['joined']=='start'}
    tagged = starts - {'interrupt','agents_md'}
    return (message['joined_nonempty'] and 'meta' not in origin['flags']
            and ('pasted_content' in starts or not tagged and not origin['unrecognized_tag']['joined']))


def _command_record(message):
    """A Claude command record: the user ran a slash command, which the human rule excludes."""
    origin = message['origin']
    return ('meta' not in origin['flags']
            and any(m['name'] == 'command_name' and m['joined'] in ('start', 'inside')
                    for m in origin['markers']))


def _compaction(facts, session, offset, at_ms):
    event_id = facts.get('id')
    if facts['rule'] == 'compact_boundary':
        session['_compact_boundary'] = [event_id, facts.get('trigger')]
    elif facts['summary']:
        boundary = session.pop('_compact_boundary', None)
        manual = boundary is not None and event_id is not None and boundary[0] == event_id and boundary[1] == 'manual'
        row = _compactions.event(session['session_id'], offset, event_id, at_ms)
        before = session.pop('_response_ms', None)
        session['_pending_compaction'] = [row, before if facts['rule'] == 'compact_summary' and not manual else None]
        return row
    elif facts.get('reason') == 'idle' and event_id is not None:
        pending = session.get('_pending_compaction')
        if pending and pending[0]['event_id'] == event_id:
            session.pop('_pending_compaction')
            return {**pending[0], 'class':'idle_observed'}
    return None


def _map(event, state, *, harness, declaration):
    features = declaration["features"]
    if not event['eligible']:
        return
    if event['flush_response'] and event['response'] is None:
        turn = _flush_request(state)
        if turn is not None:
            yield turn
    identity, at_ms, offset = event['identity'],event['at_ms'],event['offset']
    session = _session(state,identity,harness)
    session_id = session['session_id']
    _tick(session,at_ms)
    run = activity_runs.tick(state,session_id,at_ms,offset)
    if run is not None:
        yield run
    for notice in event['notifications']:
        run = state.setdefault('pending_runs',{}).pop(notice['call_id'],None)
        if run is not None:
            yield _run_row(run,at_ms,'notification',notice['status'],notice['exit_code'])
    if event['interruption'] and (event['interruption']['user_marker'] or event['interruption']['system']):
        session['interruptions'] += 1
    if event['injections']:
        pending = state.setdefault('pending_injections',[])
        for piece in event['injections']:
            pending.append({'session_id':session_id,'record_offset':offset,'piece_index':piece['piece'],
                'at_ms':at_ms,'kind':piece['native_kind'],'source':piece['source'],
                'bytes':piece['bytes'],'text_parts':_text_parts(piece),'emitted':False})
    compaction = event['compaction']
    if compaction:
        row = _compaction(compaction, session, offset, at_ms)
        if row is not None:
            yield row
    compacting = bool(compaction and compaction['summary'])
    if compacting:
        session['compactions'] += 1
        if event['response'] is None:
            session['_after_compaction'] = True
            return
    response = event['response']
    message = event['message']
    if response is not None:
        auxiliary = compacting or (harness == 'pi' and message['channel'] != 'assistant')
        copied = bool(event['fork_boundary'] and event['fork_boundary'].get('copied_response'))
        if state.get('open_request') is not None and state['open_request'] != response['id']:
            turn = _flush_request(state)
            if turn is not None:
                yield turn
        if not copied:
            compact = session.pop('_pending_compaction', None)
            if compact and _compactions.idle_gap(compact[1], compact[0]['at_ms'], at_ms):
                yield {**compact[0], 'class':'idle_inferred'}
            session['_response_ms'] = at_ms
        request = _open_request(state,event,session,auxiliary=auxiliary,harness=harness)
        pending = []
        for piece in state.get('pending_injections',[]):
            if piece['session_id']==session_id:
                yield _injection(piece,response['id'])
            else:
                pending.append(piece)
        state['pending_injections']=pending
        if compacting:
            session['_after_compaction'] = True
        elif not auxiliary:
            session['assistant_msgs'] += 1
            session['_last_assistant_ms'] = at_ms
            request['output_text_bytes'] += message['assistant_output_bytes']
            for block in message['blocks']:
                review_text.on_assistant_text(session,block['text'])
                session_labels.on_assistant_text(session,block['text'])
        session['model_first'] = session['model_first'] or request['model']
        for fact in event['calls']:
            kind, call_id = fact['kind'],fact['id']
            session['tool_calls'] += 1
            commands = [fact['command']] if kind=='shell' else []
            call = {'session_id':session_id,'response_id':response['id'],'call_id':call_id,'at_ms':at_ms,
                'tool':fact['native_name'],'kind':kind,'input_bytes':fact['input_bytes'],'emitted':False,
                'role':waits.shell_role(fact['command']) if kind=='shell' else None,
                'background':bool(fact['background']),
                'dispatch':dispatch.prompt_ids(fact['prompt']) if kind=='dispatch' and not copied else None,
                'evidence':{'writes':[fact['raw_path']] if kind=='file_edit' else [],
                            'found':[calls.lifecycle(command) for command in commands]}}
            if harness == 'claude-code':
                call['facts'] = _failure_labels.call_facts(fact)
            state.setdefault('pending_tools',{})[call_id]=call
            yield from calls.shell_rows(session_id,call_id,at_ms,commands,[identity['cwd']]*len(commands))
            yield call_targets.row(session_id,call_id,offset,fact['block'],at_ms,_candidate(fact,identity['cwd']))
            if kind=='skill' and fact['skill']:
                yield {'table':'skill_calls','session_id':session_id,'response_id':response['id'],
                       'call_id':call_id,'at_ms':at_ms,'skill':fact['skill'],'kind':'native' if features['native_skill_events'] else 'inferred',
                       'source':fact['native_name']}
            if kind=='question':
                session['questions'] += 1
                if features['question_option_labels']:
                    _remember_questions(state,call_id,session_id,fact['questions'])
            elif kind=='shell':
                _scan_command(session,fact['command'])
        return
    for fact in event['calls']:
        if fact['kind'] != 'skill' or not fact['skill']:
            raise DecoderError('Non-response events require named skill calls')
        yield {'table':'skill_calls','session_id':session_id,'response_id':None,
               'call_id':fact['id'],'at_ms':at_ms,'skill':fact['skill'],
               'kind':'native' if features['native_skill_events'] else 'inferred','source':fact['native_name']}
    if event['results']:
        for result in event['results']:
            yield from _tool_result(state,result,at_ms,harness)
            if features['question_option_labels']:
                _score_answers(state,result['call_id'],{'answers':result['answers']})
        return
    if message is not None and message['channel'] == 'user':
        kinds = declaration.get('origin_kinds')
        if kinds is None:
            human = not event['injections'] and _human(message)
            origin_class = 'unclassified'
        else:
            fact = kinds.get(message['origin']['native_kind'])
            origin_class = fact['class'] if fact is not None else 'unclassified'
            human = origin_class == 'user_typed' and message['joined_nonempty']
        if human:
            _human_turn(session, at_ms)
            session['_prompt_bytes'] = message['joined_bytes']
            session_labels.on_human_turn(session, message['text'], session['cwd'])
            found = review_text.on_human_turn(session, message['text'])
            if found is not None:
                yield {'table':'review_candidates','session_id':session_id,'record_offset':offset,'at_ms':at_ms,**found}
        else:
            if _command_record(message):
                session_labels.on_command(session, message['text'], session['cwd'])
            if kinds is not None:
                counts = state.setdefault('nonhuman_user_events', {})
                counts[origin_class] = counts.get(origin_class, 0) + 1
    turn = event['turn_end']
    if turn is not None:
        yield {'table':'turn_ends','session_id':session_id,'turn_end_id':turn['id'],'at_ms':at_ms,
               'hooks':len(turn['hooks']),'blocked':turn['blocked'],'reason_bytes':turn['errors_bytes']}
        for seq,hook in enumerate(turn['hooks']):
            yield {'table':'hook_runs','session_id':session_id,'turn_end_id':turn['id'],'seq':seq,'at_ms':at_ms,**hook}



def _turn(state, session):
    turn = state.get('open_turn')
    if turn is None:
        turn = state['open_turn'] = {'model':state.get('model'), 'effort':state.get('effort'),
            'after_compaction':session['_after_compaction'], 'output_text_bytes':0, 'prompt_bytes':0}
        session['_after_compaction'] = False
    return turn


def _terminal_call_rows(call):
    yield {'table':'tool_calls', **call['row'], **_failure_labels.codex_row(call)}
    for skill in call['skills']:
        yield {'table':'skill_calls', **{key:call['row'][key] for key in
               ('session_id','response_id','call_id','at_ms')}, 'skill':skill,
               'kind':'inferred', 'source':call['row']['tool']}


def _retire_call(state, call_id):
    call = state['pending_tools'].pop(call_id)
    if call['kind'] in ('script', 'poll'):
        return
    # Reused ids remain separate occurrences; late updates select the first retained one.
    recent = state.setdefault('recent_calls', [])
    recent.append(call)
    del recent[:-256]


def _terminal_response(event, state, session, defaults):
    response = event['response']
    usage, present = response['usage'], response['usage_present']
    state['seq'] = state.get('seq', 0) + 1
    turn = _turn(state, session)
    columns = {'context_tokens':'context_total', 'cached_tokens':'cache_read',
               'cache_write_tokens':'cache_write', 'uncached_tokens':'uncached_total',
               'output_tokens':'output', 'thinking_tokens':'thinking'}
    row = {'table':'turns', 'session_id':session['session_id'], 'response_id':response['id'],
           'seq':state['seq'], 'at_ms':event['at_ms'], **turn,
           **{column:usage[name] if present[name] else 0 for column,name in columns.items()},
           'context_window':event['context']['context_window'], 'native':response['native']}
    # Native response identity distinguishes recorded from convention-generated counts.
    proof = event['provenance'].get('response.id', {})
    basis = proof.get('basis', defaults['response.id']['basis'])
    if basis == 'native':
        recent = state.setdefault('turns_since_count', [])
        recent.append(dict(row))
        del recent[:-256]
    yield row
    state.pop('open_turn', None)
    for piece in state.pop('pending_injections', []):
        yield _injection(piece, response['id'])
    for call_id, call in list(state.get('pending_tools', {}).items()):
        if call['row']['response_id'] is not None:
            continue
        call['row']['response_id'] = response['id']
        call['emitted'] = True
        yield from _terminal_call_rows(call)
        if call['row']['result_bytes'] is not None:
            _retire_call(state, call_id)


def _roles(fact):
    operations = fact['operations']
    roles = ['wait' if op['op'] == 'poll' else waits.shell_role(op['command'] or '')
             for op in operations or []]
    if fact['kind'] == 'script':
        quiet = all(op['op'] == 'poll' or isinstance(op['command'], str)
                    and waits.shell_kind(op['command']) in ('wait','read') for op in operations or [])
        aggregate = 'wait' if roles and quiet and 'wait' in roles else 'run'
    else:
        aggregate = waits.shell_role(fact['command'] or '')
    return {'aggregate':aggregate, 'operations':roles, 'kind':fact['kind']}


def _retained_call(state, call_id):
    """The call a late fact updates: the open one, else the first retained occurrence."""
    call = state.setdefault('pending_tools', {}).get(call_id)
    if call is None:
        call = next((entry for entry in state.get('recent_calls', [])
                     if entry['row']['call_id'] == call_id), None)
    return call


def _latest_call(state, call_id):
    """The call a command belongs to: the open one, else its latest retained occurrence."""
    call = state.setdefault('pending_tools', {}).get(call_id)
    if call is None:
        call = next((entry for entry in reversed(state.get('recent_calls', []))
                     if entry['row']['call_id'] == call_id), None)
    return call


def _operation(operations, call_id, seq):
    """A scripted operation's shell facts; None when the call or operation is unknown."""
    known = operations.get(call_id)
    if known is None or seq is None:
        return None
    if seq >= len(known):
        raise DecoderError('Execution fact refers to an absent operation')
    return known[seq]


def _forget_call(state, call_id):
    """A reused id starts afresh: what its earlier occurrence left explains nothing new."""
    for name in ('session_facts', 'loose_labels'):
        entries = state.get(name, {})
        for key in [key for key, entry in entries.items() if entry['call_id'] == call_id]:
            del entries[key]


def _command_rows(execution, state):
    """Command rows with their labels. A later fact for the same command can carry no
    text, so its earlier label is the base it adds to."""
    operations, sessions = state.get('operation_facts', {}), state.setdefault('session_facts', {})
    loose = state.setdefault('loose_labels', {})
    for run in execution['runs']:
        if run['mode'] == 'exec_session' and run['run_id'] not in sessions:
            call_id, seq = run['call_id'], run['operation_seq']
            call = _latest_call(state, call_id)
            facts = _operation(operations, call_id, seq)
            if facts is None:
                facts = call['facts'] if call is not None and seq is None else {}
            sessions[run['run_id']] = {'call_id': call_id, 'facts': facts}
    rows = []
    for fact in execution['commands']:
        command_id, call_id = fact['command_id'], fact['call_id']
        direct = call_id is not None and command_id == call_id
        # A direct command updates the call its late events update.
        call = (None if call_id is None else
                _retained_call(state, call_id) if direct else _latest_call(state, call_id))
        operation = _operation(operations, call_id, fact['operation_seq'])
        if fact['command'] is not None:
            facts = failures.shell_facts(fact['command'])
        elif command_id in sessions:
            facts = sessions[command_id]['facts']
        elif operation is not None:
            facts = operation
        elif direct and call is not None:
            facts = call['facts']
        else:
            facts = {}
        # A direct command is its call: the call's own text explains it too.
        previous = None
        if call is not None:
            previous = call['candidate'] if direct else call['commands'].get(command_id)
        if previous is None and command_id in loose:
            previous = loose.pop(command_id)['candidate']
        candidate = _failure_labels.codex_command(fact, facts, previous)
        if call is None:
            loose[command_id] = {'call_id': call_id, 'candidate': candidate}
            while len(loose) > RECENT_LABELS:
                del loose[next(iter(loose))]
        else:
            call['commands'][command_id] = candidate
            if direct:
                call['candidate'] = dict(candidate)
                # Its row can be out already: an index run ends before the call's output.
                call['emitted'] = False
        rows.append({'table':'tool_commands', **{k:v for k,v in fact.items() if k not in COMMAND_TEXT},
                     **failures.command_fields(fact['exit_code'], candidate)})
    return rows


def _execution_rows(event, state):
    execution = event['execution']
    pending = state.setdefault('pending_tools', {})
    # Every state update comes before any row: a result must not retire a call whose
    # failure this event still has to record.
    commands = _command_rows(execution, state)
    results = [(result, pending[result['call_id']]) for result in event['results']
               if pending.get(result['call_id']) is not None]
    for result, call in results:
        _failure_labels.codex_result(call, result)
    late = []
    for update in execution['call_updates']:
        call = _retained_call(state, update['call_id'])
        if call is None:
            raise DecoderError('Execution update has no retained consumer call')
        call['row'].update(is_error=update['error'], interrupted=update['interrupted'],
                           duration_ms=update['duration_ms'])
        _failure_labels.codex_update(call, update)
        if update['call_id'] in pending:
            call['emitted'] = False
        else:
            # Late native outcomes replace the call row without re-emitting inferred skills.
            late.append({'table':'tool_calls', **call['row'], **_failure_labels.codex_row(call)})
    yield from late
    for result, call in results:
        cut = result['truncation']
        call['row'].update(result_bytes=result['bytes'], truncation=cut['kind'],
                           original_tokens=cut['original_tokens'], original_bytes=None)
        call['emitted'] = False
        if call['row']['response_id'] is not None:
            yield from _terminal_call_rows(call)
            _retire_call(state, result['call_id'])
    role_calls = state.setdefault('call_roles', {})
    session_roles = state.setdefault('session_roles', {})
    recent_roles = state.setdefault('recent_run_roles', [])
    # A yielded cell keeps its call's classification until its own run closes: later
    # events can carry more of the call's output, and a later wait the close.
    open_cells = state.setdefault('open_cells', {})
    finished = {result['call_id'] for result in event['results']}
    for fact in execution['runs']:
        roles = role_calls.get(fact['call_id'])
        seq, run_id = fact['operation_seq'], fact['run_id']
        if roles is not None:
            if seq is not None and seq >= len(roles['operations']):
                raise DecoderError('Execution run refers to an absent operation')
            role = roles['aggregate'] if seq is None else roles['operations'][seq]
        else:
            role = (session_roles.get(run_id) if fact['mode'] == 'exec_session' else
                    next((role for saved_id,role in recent_roles if saved_id == run_id), None))
            if role is None:
                raise DecoderError('Execution run has no retained consumer classification')
        if fact['mode'] == 'exec_session':
            # Native past launches can be revised later without a recent-window limit.
            # Keep only the classification, never the originating command or operations.
            session_roles[run_id] = role
        elif fact['mode'] == 'foreground' and roles is not None and roles['kind'] == 'shell':
            # Match the producer's foreground occurrence window, including reused ids.
            recent_roles.append([run_id, role])
            del recent_roles[:-256]
        if fact['mode'] == 'exec_cell' and fact['end_ms'] is None:
            open_cells[fact['call_id']] = run_id
        elif fact['operation_seq'] is None and fact['mode'] != 'exec_session':
            if fact['call_id'] in open_cells and open_cells[fact['call_id']] == run_id:
                del open_cells[fact['call_id']]
            finished.add(fact['call_id'])
        yield {'table':'tool_runs', **{k:v for k,v in fact.items() if k != 'operation_seq'}, 'role':role}
    for call_id in finished - open_cells.keys():
        role_calls.pop(call_id, None)
        state.get('operation_facts', {}).pop(call_id, None)
    yield from commands
    for fact in execution['writes']:
        yield {'table':'file_writes', **fact}
    changed = set()
    for operation in execution['operations']:
        entry = state.get('lifecycle', {}).get(operation['call_id'])
        if entry is not None:
            entry['statuses'][operation['seq']] = operation['status']
            changed.add(operation['call_id'])
    for call_id in changed:
        entry = state['lifecycle'][call_id]
        yield from calls.lifecycle_rows(entry['session_id'], call_id, entry['at_ms'],
                                        entry['found'], entry['statuses'])
        if not any(fact['id'] == call_id for fact in event['calls']):
            del state['lifecycle'][call_id]


def _usage_record(compaction, turn):
    """The embedded usage record belongs to this compaction when its turn and response
    ids equal the current own turn and the compaction id, and it names a model."""
    record = compaction['usage_record']
    if (turn is None or compaction['id'] is None or record is None or record['turn_id'] != turn
            or record['response_id'] != compaction['id'] or record['model'] is None):
        return None
    return [turn, record['model'], record['input_tokens']]


def _codex_compaction(event, state, session_id, offset, at_ms):
    """Codex compaction classification over the file's own session: the current turn and
    its model, the last occupancy, and one pending row that the next timed occupancy
    re-yields as pressure- or idle-inferred. A pending row is never flushed at EOF."""
    turn = event['turn']
    if turn is not None:
        if turn['start']:
            state['compaction_turn'] = turn['id']
            state.pop('compaction_model', None)
            state.pop('compaction_context', None)
        elif turn['id'] is not None and turn['id'] == state.get('compaction_turn'):
            state['compaction_model'] = event['context']['model']
    occupancy = event['occupancy']
    if occupancy is not None and at_ms is not None:
        window = occupancy['context_window']
        pending = state.pop('pending_compaction', None)
        if pending:
            row, before, embedded = pending
            if (embedded and embedded[0] == state.get('compaction_turn')
                    and embedded[1] == state.get('compaction_model')
                    and row['at_ms'] <= at_ms and _compactions.pressure(embedded[2], window)):
                yield {**row, 'class':'pressure_inferred'}
            elif _compactions.idle_gap(before, row['at_ms'], at_ms):
                yield {**row, 'class':'idle_inferred'}
        state['compaction_context'] = [at_ms, occupancy['input_tokens'], window]
    compaction = event['compaction']
    if compaction is not None and compaction['summary'] and at_ms is not None:
        previous_ms, used, window = state.pop('compaction_context', [None, None, None])
        valid = previous_ms is not None and previous_ms <= at_ms
        embedded = _usage_record(compaction, state.get('compaction_turn'))
        if embedded and embedded[1] == state.get('compaction_model'):
            used = embedded[2]
        pressure = valid and _compactions.pressure(used, window)
        row = _compactions.event(session_id, offset, compaction['id'], at_ms, pressure)
        state.pop('pending_compaction', None)
        if not pressure and (valid or embedded):
            state['pending_compaction'] = [row, previous_ms if valid else None, embedded]
        yield row


def _map_terminal(event, state, defaults):
    """Codex measurement policy: independent messages and terminal usage observations."""
    if not event['eligible']:
        return
    identity, at_ms, offset = event['identity'], event['at_ms'], event['offset']
    session = _session(state, identity, 'codex')
    session_id = session['session_id']
    if at_ms is not None:
        _tick(session, at_ms)
        run = activity_runs.tick(state, session_id, at_ms, offset)
        if run is not None:
            yield run
    if event['identity']['own']:
        yield from _codex_compaction(event, state, session_id, offset, at_ms)
    context = event['context']
    if context is not None:
        window = context['context_window']
        proof = event['provenance'].get('context.context_window', {})
        source = proof.get('source', defaults['context.context_window']['source'])
        if source == 'context_window_observation':
            for turn in state.pop('turns_since_count', []):
                if turn['context_window'] != window:
                    turn['context_window'] = window
                    yield turn
        # A context event without usage updates the open turn; usage snapshots don't.
        if event['response'] is None and source != 'context_window_observation':
            state.update(model=context['model'], effort=context['effort'], turn_cwd=context['cwd'])
            session['cwd'] = session['cwd'] or context['cwd']
            session['model_first'] = session['model_first'] or context['model']
            _turn(state, session).update(model=context['model'], effort=context['effort'])
    for piece in event['injections']:
        state.setdefault('pending_injections', []).append({'session_id':session_id,
            'record_offset':offset, 'piece_index':piece['piece'], 'at_ms':at_ms,
            'kind':piece['native_kind'], 'source':piece['source'], 'bytes':piece['bytes'],
            'text_parts':_text_parts(piece), 'emitted':False})
    if event['compaction'] and event['compaction']['summary']:
        session['compactions'] += 1
        session['_after_compaction'] = True
    if event['interruption'] and event['interruption']['system']:
        session['interruptions'] += 1
    message = event['message']
    if message is not None:
        if message['channel'] == 'user' and not event['injections']:
            origin = message['origin']
            pasted = any(m['name'] == 'pasted_content' and m['joined'] == 'start'
                         for m in origin['markers'])
            # Codex counts a paste or untagged nonempty user-channel text as human.
            if message['joined_nonempty'] and (pasted or not origin['unrecognized_tag']['joined']
                    and not any(m['joined'] == 'start' and m['name'] != 'interrupt' for m in origin['markers'])):
                _human_turn(session, at_ms)
                _turn(state, session)['prompt_bytes'] += message['joined_bytes']
                session_labels.on_human_turn(session, message['text'], session['cwd'])
                found = review_text.on_human_turn(session, message['text'])
                if found is not None:
                    yield {'table':'review_candidates','session_id':session_id,
                           'record_offset':offset,'at_ms':at_ms, **found}
        elif message['channel'] == 'assistant':
            session['assistant_msgs'] += 1
            session['_last_assistant_ms'] = at_ms
            _turn(state, session)['output_text_bytes'] += message['assistant_output_bytes']
            review_text.on_assistant_text(session, message['text'])
            session_labels.on_assistant_text(session, message['text'])
            if message['text'].strip().endswith('?'):
                session['questions'] += 1
    for fact in event['calls']:
        call_id = fact['id']
        session['tool_calls'] += 1
        # Codex counts question calls but does not score recommendations or dispatch rows.
        if fact['kind'] == 'question':
            session['questions'] += 1
        _scan_command(session, fact['input_text'])
        _turn(state, session)['output_text_bytes'] += fact['input_bytes']
        commands = [item['command'] for item in fact['commands']]
        yield from calls.shell_rows(session_id, call_id, at_ms, commands,
                                    [item['cwd'] for item in fact['commands']])
        yield call_targets.row(session_id, call_id, offset, fact['block'], at_ms,
                               _candidate(fact, state.get('turn_cwd')))
        found = [calls.lifecycle(command) for command in commands]
        if any(found):
            state.setdefault('lifecycle', {})[call_id] = {'session_id':session_id, 'at_ms':at_ms,
                'found':found, 'statuses':['unknown'] * len(found)}
        if fact['kind'] in ('shell', 'script'):
            state.setdefault('call_roles', {})[call_id] = _roles(fact)
        if fact['kind'] == 'script':
            state.setdefault('operation_facts', {})[call_id] = _failure_labels.operation_facts(fact)
        _forget_call(state, call_id)
        state.setdefault('pending_tools', {})[call_id] = {'row':{
            'session_id':session_id, 'response_id':None, 'call_id':call_id, 'at_ms':at_ms,
            'tool':fact['native_name'], 'input_bytes':fact['input_bytes'], 'result_bytes':None,
            'is_error':False, 'interrupted':False, 'duration_ms':None, 'truncation':None,
            'original_tokens':None, 'original_bytes':None}, 'skills':fact['skills'], 'kind':fact['kind'], 'emitted':False,
            **_failure_labels.codex_call(fact)}
    yield from _execution_rows(event, state)
    if event['response'] is not None:
        yield from _terminal_response(event, state, session, defaults)


def _finish_terminal(state):
    # An EOF publishes provisional calls/injections, but never closes a Codex turn.
    for piece in state.get('pending_injections', []):
        if not piece['emitted']:
            piece['emitted'] = True
            yield _injection(piece)
    for call in state.get('pending_tools', {}).values():
        if not call['emitted']:
            call['emitted'] = True
            yield from _terminal_call_rows(call)

def _finish(state):
    turn = _flush_request(state)
    if turn is not None:
        yield turn
    for piece in state.get('pending_injections',[]):
        if not piece['emitted']:
            piece['emitted']=True
            yield _injection(piece)
    for call in state.get('pending_tools',{}).values():
        yield from _evidence_rows(call,'unknown')
        if not call['emitted']:
            call['emitted']=True
            yield {'table':'tool_calls',**{k:call[k] for k in ('session_id','response_id','call_id','at_ms','tool','input_bytes')},
                   'result_bytes':None,'is_error':False,'interrupted':False,'duration_ms':None,
                   'truncation':None,'original_tokens':None,'original_bytes':None,
                   **(_failure_labels.unresolved(call) if 'facts' in call else {})}


def _save_coverage(state, value, consumer):
    bucket = {'records':{},'fields':{}}
    for row in value['records']:
        key='\t'.join(row[k] for k in ('session_id','day','record_kind'))
        bucket['records'][key]=[row['known'],row['records']]
    for row in value['fields']:
        key='\t'.join(row[k] for k in ('session_id','day','record_kind','field'))
        bucket['fields'][key]=[row['seen'],row['present']]
    bucket['fields'].update(consumer.get('coverage', {}).get('fields', {}))
    state['coverage'],state['malformed'] = bucket,value['malformed']


class IndexAdapter:
    """Reuse index_file's transactions/retries while keeping decoder state opaque.

    `harness` names the harness the caller indexes the file as; a decoder that places the
    file as another harness is refused before any row. A caller that names none (spend's
    reader, which accepts what the decoder places) keeps the decoder's placement."""
    def __init__(self, client, source, *, declaration, harness=None):
        self.client,self.source = client,source
        self.declaration = declaration
        self.expected_harness = harness
        self.harness = None

    def parse(self, lines, state):
        self.rate_samples: list[dict] = []
        retry = bool(state.pop('restarted',False))
        source = dict(self.source)
        incremental = 'decoder' in state and not retry
        if 'decoder' in state:
            source['state']=state['decoder']
        else:
            source.pop('state',None)
        consumer = state.setdefault('consumer',{})

        # index_file owns the native span/hash read. It is deliberately measured twice.
        for _offset,_line in lines:
            pass
        _line = None
        discard = False
        if self.expected_harness is not None:
            source['harness'] = self.expected_harness
        for value in self.client.events(source):
            kind=value['object']
            if kind=='file_start':
                if self.expected_harness is not None and value['harness'] != self.expected_harness:
                    raise DecoderError(f"Decoder placed {source['path']} as {value['harness']}, "
                                       f"not as the requested {self.expected_harness}")
                self.harness = value['harness']
                state['side_inputs'] = value.get('side_inputs')
                discard = incremental and value['replaces']=='all'
                harness = value['harness']
                consumer['harness'] = harness
                defaults = value['provenance_defaults']
                if harness != 'codex':
                    # Claude and agy usage is always recorded; Codex publishes its own source.
                    state.setdefault('usage_source', 'record')
            if discard:
                continue
            meter = value.get('rate_limits')
            if meter is not None:
                if meter['status'] == 'malformed':
                    state['rate_malformed'] = state.get('rate_malformed', 0) + 1
                else:
                    self.rate_samples.append({k: meter[k] for k in ('at_ms','balance','weekly_used_percent')})
            if kind=='index_event':
                if harness == 'codex':
                    yield from _map_terminal(value, consumer, defaults)
                else:
                    yield from _map(value,consumer,harness=self.harness,declaration=self.declaration)
            elif kind=='coverage':
                _save_coverage(state,value,consumer)
        if self.client.restart is not None:
            if retry:
                raise DecoderError('Index decoder requested a repeated restart')
            raise db.Restart(self.client.restart['reason'], {'decoder':self.client.restart['seed']})
        if discard:
            raise db.Restart('Decoder replaced an incremental checkpoint', {})
        if harness == 'codex':
            yield from _finish_terminal(consumer)
            for key,value in self.client.metadata.items():
                if value is not None:
                    state[key] = value
        else:
            yield from _finish(consumer)
        state['decoder'] = self.client.checkpoint

    def session_rows(self, state):
        internal={'_last_ms','_last_assistant_ms','_prompt_bytes','_after_compaction',
                  '_review_pending','_open_revise','_compact_boundary','_pending_compaction','_response_ms'}
        rows=[]
        for session in state.get('consumer',{}).get('sessions',{}).values():
            row={k:v for k,v in session.items() if k not in internal}
            # A session with no opening or no assistant text yet is labelled 'none'. Reader
            # state saved before the labels (the spend readers keep theirs across runs) has
            # no label keys; its labels stay unknown (NULL).
            for label in ('intent', 'outcome'):
                row[label] = (row[label] or 'none') if label in row else None
            # The harness-specific interactive populations are existing measurement policy.
            row['interactive'] = (None if row['subagent'] is None else
                                  not row['subagent'] if self.harness == 'agy' else
                                  not row['subagent'] and row['entrypoint'] in (
                                      ('codex-tui', 'codex_exec') if self.harness == 'codex' else ('cli',)))
            rows.append(row)
        return rows
