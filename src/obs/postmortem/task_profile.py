"""Read-only task profiles over one caller-owned index/response snapshot."""
from collections import Counter, defaultdict
import json
import re
import time

from obs import intervals
from obs.harness import usage
from obs.work import off_task
from obs.outcomes import report
from obs.postmortem import metadata
from obs.reports import quiet
from obs.views import table
from obs.work import activity
from obs.timing import tt_report
from obs.timing import tt_runs

TOKEN_FIELDS = ('context_tokens','cached_tokens','cache_write_tokens','uncached_tokens',
                'output_tokens','thinking_tokens')
TASK_ID = re.compile(r'[a-z][a-z0-9]{1,7}-[0-9a-f]{6}')
STRETCH_EXAMPLES = 5


def examples(rows):
    return {'rows':rows[:20],'shown':min(20,len(rows)),'total':len(rows),'truncated':len(rows)>20}


def _window_ref(w):
    return (w['task_id'],w['session_key'],w['open_ms'],w['open_note'],w['basis'])


def _without_own_call(spans, own, a, b):
    """The most credited time between consecutive own calls (and the bounds) in [a, b)."""
    points = sorted({a, b, *(t for t in own if a < t < b)})
    return max((intervals.union_ms([(max(x, lo), min(y, hi)) for x, y in spans])
                for lo, hi in zip(points, points[1:])), default=0)


def window_diagnostics(windows, events, fragments, as_of_ms, calls):
    """`calls` maps a session key to its calls' (at_ms, verdict) pairs relative to the
    profiled task: own, foreign, neutral or unknown."""
    by_task = defaultdict(list)
    for e in events:
        by_task[e['task_id']].append(e)
    result = []
    for w in windows:
        end = as_of_ms if w['close_ms'] is None else min(w['close_ms'],as_of_ms)
        if w['open_ms'] >= end:
            continue
        before = [e for e in by_task[w['task_id']] if e['at_ms'] < end]
        last = max(before,key=lambda e:(e['at_ms'],e['note_index'])) if before else None
        points = sorted({w['open_ms'],end,
                         *(e['at_ms'] for e in before if w['open_ms'] < e['at_ms'])})
        a,b = max(zip(points,points[1:]),key=lambda pair:(pair[1]-pair[0],-pair[0]))
        owned = [f for f in fragments if _window_ref(w) in f['window_refs']]
        spans = [(max(w['open_ms'],f['start_ms']),min(end,f['end_ms'])) for f in owned]
        gap = [(max(a,x),min(b,y)) for x,y in spans]
        keys = {w['session_key'], *(f"{f['harness']}:{f['session_id']}" for f in owned)}
        credited = defaultdict(list)
        for f, span in zip(owned, spans):
            if not f.get('off_task'):
                credited[f"{f['harness']}:{f['session_id']}"].append(span)
        inside = [(key, at, verdict) for key in sorted(keys) for at, verdict in calls.get(key, ())
                  if w['open_ms'] <= at < end]
        anchors = examples([ref for f in owned for ref in f['source_refs']])
        attributed = intervals.union_ms(spans)/activity.HOUR_MS
        result.append({'task_id':w['task_id'],'session_key':w['session_key'],
            'open_ms':w['open_ms'],'close_ms':w['close_ms'],'evaluation_bound_ms':end,
            'open_note':w['open_note'],'close_note':w['close_note'],'basis':w['basis'],
            'attributed_hours':attributed,
            'off_task_hours':intervals.union_ms([s for f,s in zip(owned,spans) if f.get('off_task')])/activity.HOUR_MS,
            'longest_without_own_call_hours':max((_without_own_call(
                credited[key],[at for k,at,verdict in inside if k == key and verdict == 'own'],
                w['open_ms'],end) for key in credited), default=0)/activity.HOUR_MS,
            'unknown_target_share':(sum(verdict == 'unknown' for _,_,verdict in inside)/len(inside)
                                    if inside else None),
            'empty':attributed == 0 and anchors['total'] == 0,
            'last_task_event':({k:last[k] for k in ('at_ms','kind','note_index','session_key')}
                               if last is not None else None),
            'hours_since_last_task_event':(end-last['at_ms'])/activity.HOUR_MS if last else None,
            'missing_event_evidence':last is None,
            'longest_gap':{'start_ms':a,'end_ms':b,'duration_ms':b-a,
                           'attributed_hours':intervals.union_ms(gap)/activity.HOUR_MS},
            'source_anchors':anchors})
    return result


def _verdicts(snapshot, keys, task_id):
    """Each session's calls as (at_ms, verdict) pairs relative to `task_id`'s scope."""
    scope_ids, project = activity.scope(snapshot, task_id)
    result = {}
    for key in keys:
        found = []
        for call in snapshot['calls'].get(key, ()):
            targets = off_task.targets(call, snapshot['resolutions'], snapshot['home'])
            found.append((call['at_ms'], 'unknown' if targets is None
                          else off_task.classify(targets, scope_ids, project)))
        result[key] = found
    return result


def _stretches(snapshot, stretches, included):
    """The stretches that removed attributed time from the profiled task's windows, as
    content-free call references; a close at or after the bound is not yet known. Each
    one's `excluded_hours` is the task's own off-task time inside it, so a stretch over
    another task's window lists nothing. Examples are bounded, longest exclusion first."""
    bound, rows, removed = snapshot['as_of_ms'], [], defaultdict(list)
    for f in included:
        if f.get('off_task'):
            ref = f['source_refs'][0]
            removed[(f"{f['harness']}:{f['session_id']}", ref['file_id'], ref['start_offset'])].append(
                (f['start_ms'], min(f['end_ms'], bound)))
    for key, found in sorted(stretches.items()):
        for stretch in found['stretches']:
            spans = []
            for run in snapshot['runs'][key]:
                part = off_task.part(stretch, run)
                if part is not None:
                    spans.extend((max(a, part[0]), min(b, part[1]))
                                 for a, b in removed[(key, run['file_id'], run['start_offset'])])
            hours = sum(b-a for a,b in intervals.union(spans))/activity.HOUR_MS
            if not hours:
                continue
            close = stretch['close'] if stretch['close'] and stretch['close']['at_ms'] < bound else None
            rows.append({'session_key':key,'open':stretch['open'],'close':close,'excluded_hours':hours})
    rows.sort(key=lambda r:(-r['excluded_hours'],r['session_key'],r['open']['record_offset']))
    return {'count':len(rows),
            'examples':{'rows':rows[:STRETCH_EXAMPLES],'shown':min(STRETCH_EXAMPLES,len(rows)),
                        'total':len(rows),'truncated':len(rows)>STRETCH_EXAMPLES},
            'meaning':'foreign-to-own call spans that removed this task\'s attributed time from its clock; '
                      'unresolved, not proven unrelated'}


def _collect(conn, snapshot, declarations):
    bound = snapshot['as_of_ms']
    owners = [r for r in activity.rows(conn,'SELECT * FROM turn_owners') if r['at_ms'] < bound]
    turns = [r for r in activity.rows(conn,'SELECT harness, response_id, session_id, at_ms '
                                         'FROM turns_unique') if r['at_ms'] < bound]
    invocations = [r for r in tt_runs.runs(conn) if r['at_ms'] < bound]
    source = activity.rows(conn,'SELECT indexed_at_ms, missing_since_ms, partial_tail FROM tt_source')
    derivation = conn.execute('SELECT 1 FROM outcome_derivations LIMIT 1').fetchone()
    round_state = 'unavailable'
    if derivation:
        try:
            report.check_derivation(conn)
        except ValueError:
            round_state = 'unavailable'
        else:
            round_state = 'available'
    return {'owners':owners,'turns':turns,'tt':tt_report.resolve(conn,invocations, declarations=declarations),
            'tt_source':source[0] if source else None,'round_state':round_state,
            'rounds':[r for r in activity.rows(conn,'SELECT * FROM outcome_rounds') if r['at_ms'] < bound],
            'unplaced':[r for r in activity.rows(conn,'SELECT rowid AS source_row, at_ms FROM outcome_unplaced')
                        if r['at_ms'] < bound],
            'events':activity.rows(conn,'SELECT * FROM task_events'),
            'tools':activity.rows(conn,'SELECT * FROM tool_runs')}


def _owner_groups(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[(row['harness'],row['response_id'])].append(row)
    return groups


def _responses(evidence, task_ids, session_keys, unrecorded):
    """`unrecorded`: (harness, column) pairs the harness declares it does not record. A
    total that includes such a response is unmeasured, never the stored 0."""
    included, shared_outside, outside = [], 0, 0
    groups = _owner_groups(evidence['owners'])
    for key, rows in groups.items():
        ids = {r['task_id'] for r in rows}
        if ids <= task_ids:
            included.append(rows)
        elif ids & task_ids:
            shared_outside += 1
        else:
            outside += 1
    def add(total, row, name):
        if total is None or (row['harness'], name) in unrecorded:
            return None
        return total + row[name]
    totals = dict.fromkeys(TOKEN_FIELDS, 0)
    models = {}
    for rows in included:
        row = rows[0]
        stages = {r['stage'] for r in rows}
        stage = next(iter(stages)) if len(stages)==1 else 'shared_stages'
        key = row['model'],stage
        group = models.setdefault(key,{'model':row['model'],'stage':stage,'responses':0,
                                      **dict.fromkeys(TOKEN_FIELDS,0)})
        group['responses'] += 1
        for name in TOKEN_FIELDS:
            group[name] = add(group[name], row, name)
            totals[name] = add(totals[name], row, name)
    in_tree = [t for t in evidence['turns'] if f"{t['harness']}:{t['session_id']}" in session_keys]
    return {'availability':'available' if in_tree or included else 'unavailable',
            'count':len(included),**totals,
            'by_model_stage':sorted(models.values(),key=lambda r:(str(r['model']),r['stage'])),
            'coverage':{'shared_inside_scope':sum(len({r['task_id'] for r in rows})>1 for rows in included),
                'shared_outside_scope':shared_outside,'outside_scope_global':outside,
                'unassigned_in_tree':sum((t['harness'],t['response_id']) not in groups for t in in_tree)},
            'ownership_method':'existing frozen turn_owners; independent of interval ownership'}


def _tests(evidence, task_ids):
    owner_ids = {key:{r['task_id'] for r in rows} for key,rows in _owner_groups(evidence['owners']).items()}
    coverage = Counter()
    groups, included = {}, []
    for row in evidence['tt']:
        if row['task_state']=='owned':
            state = 'owned' if row['task_id'] in task_ids else 'outside_scope'
        elif row['task_state']=='shared':
            ids = owner_ids.get((row['harness'],row['response_id']),set())
            state = 'shared_inside_scope' if ids and ids <= task_ids else 'shared_outside_scope'
        else:
            state = row['task_state']
        coverage[state] += 1
        if state not in ('owned','shared_inside_scope'):
            continue
        included.append({k:row[k] for k in ('source_id','record_offset','at_ms','target','seconds',
                    'exit_code','tests','harness','session_key','executing_session','response_id','task_state')})
        target = groups.setdefault(row['target'],{'target':row['target'],'runs':0,'seconds':0,
            'failures':0,'known_test_counts':0,'unknown_test_counts':0,'zero_test_successes':0})
        target['runs'] += 1
        target['seconds'] += row['seconds']
        target['failures'] += row['exit_code'] != 0
        target['known_test_counts'] += row['tests'] is not None
        target['unknown_test_counts'] += row['tests'] is None
        target['zero_test_successes'] += row['tests']==0 and row['exit_code']==0
    for state in ('owned','outside_scope','shared_inside_scope','shared_outside_scope','unresolved','unassigned'):
        coverage.setdefault(state,0)
    source = evidence['tt_source']
    availability = 'unavailable'
    if source and source['missing_since_ms'] is None:
        availability = 'partial' if source['partial_tail'] else 'available'
    return {'availability':availability,
            'source':source,'rows':sorted(groups.values(),key=lambda r:r['target']),
            'coverage':{'global_runs':len(evidence['tt']),**coverage},'examples':examples(included),
            'meaning':'per-target invocation durations, including failures; targets may overlap or nest'}


def _session_tree(snapshot, task_ids):
    keys = {w['session_key'] for w in snapshot['windows'] if w['task_id'] in task_ids}
    children = defaultdict(list)
    for key,row in snapshot['sessions'].items():
        children[row['parent_key']].append(key)
    pending = list(keys)
    while pending:
        for child in children[pending.pop()]:
            if child not in keys:
                keys.add(child)
                pending.append(child)
    unavailable = {r['session_key'] for r in snapshot['coverage']['unavailable_sessions']}
    nodes = []
    for key in sorted(keys):
        row = snapshot['sessions'].get(key)
        nodes.append({'session_key':key,'parent_key':row['parent_key'] if row else None,
                      'available':row is not None and key not in unavailable})
    roots = [r['session_key'] for r in nodes if r['parent_key'] not in keys]
    return {'roots':roots,'sessions':nodes}


def _rounds(evidence, task_ids):
    selected = []
    for r in evidence['rounds']:
        if r['task_id'] in task_ids:
            selected.append({**{k:r[k] for k in ('task_id','artifact','seq','n','at_ms','verdict','rubric','evidence')},
                             'findings':json.loads(r['findings']),
                             'source_anchor':{'task_id':r['task_id'],'artifact':r['artifact'],'sequence':r['seq']}})
    return {'availability':evidence['round_state'],'rows':selected,
            'unplaced_global':examples(evidence['unplaced'])}


def _tool_leads(evidence, keys, bound):
    leads, opened = [], 0
    for row in evidence['tools']:
        if f"{row['harness']}:{row['session_id']}" not in keys or row['start_ms'] >= bound:
            continue
        if row['end_ms'] is None:
            opened += 1
            continue
        low,high = quiet.duration_range(row)
        if high >= quiet.MIN_RUN_MS:
            leads.append({k:row[k] for k in ('file_id','harness','session_id','run_id','call_id',
                                            'start_ms','start_hi_ms','end_lo_ms','end_ms','mode','status')}
                         | {'duration_min_ms':low,'duration_max_ms':high})
    leads.sort(key=lambda r:(-r['duration_max_ms'],r['start_ms'],r['run_id']))
    return {'availability':'available' if leads or opened else 'no_recorded_long_spans',
            'open_spans':opened,'examples':examples(leads),
            'meaning':'tool-span source leads, not model compute time or proof of waste'}


def assemble(conn, task_id, *, snapshot, declarations):
    """`snapshot` is activity.load's, with resolve_calls applied."""
    if not isinstance(task_id,str) or not TASK_ID.fullmatch(task_id):
        raise ValueError('profile requires a canonical indexed task id')
    if task_id not in snapshot['tasks']:
        raise ValueError(f'unknown indexed task {task_id}')
    ids = activity.descendants(snapshot['tasks'],task_id)
    if 'attributed' not in snapshot:
        snapshot['attributed'] = activity.attribute(snapshot)
    if 'profile_evidence' not in snapshot:
        snapshot['profile_evidence'] = _collect(conn,snapshot,declarations)
    if 'read_at_ms' not in snapshot:
        snapshot['read_at_ms'] = time.time_ns()//1000000
    attributed,evidence = snapshot['attributed'],snapshot['profile_evidence']
    # Splitting leaves every union unchanged, so only fragments touching the scope are split.
    touching = [f for f in attributed['fragments'] if ids.intersection(f['candidate_ids'])]
    scoped, stretches = activity.scope_fragments(snapshot,touching,task_id)
    fragments = scoped + [f for f in attributed['fragments'] if not ids.intersection(f['candidate_ids'])]
    included = [f for f in scoped if set(f['candidate_ids']) <= ids]
    tree = _session_tree(snapshot,ids)
    keys = {r['session_key'] for r in tree['sessions']}
    metrics = activity.measure(fragments,ids)
    unknown = (any(not r['available'] for r in tree['sessions'])
               or bool(ids.intersection(snapshot['coverage']['blocked_task_ids'])))
    available = any(r['available'] for r in tree['sessions'])
    state = ('partial' if available else 'unavailable') if unknown else ('available' if keys else 'no_task_windows')
    if state=='unavailable':
        for field in ('activity_estimate_hours','agent_hours','ordinary_activity_hours',
                      'off_task_hours','continuation_only_hours','eligible_activity_hours'):
            metrics[field] = None
    task = snapshot['tasks'][task_id]
    windows = [w for w in attributed['windows'] if w['task_id'] in ids]
    anchors = {(r['file_id'],r['start_offset'],r['end_offset']) for f in included for r in f['source_refs']}
    return {'schema':1,'method_version':metadata.METHOD_VERSION,'view':'profile','task':{
                'id':task_id,**{k:task[k] for k in ('status','process','size','complexity','lane')}},
            'task_ids':sorted(ids),'as_of_ms':snapshot['as_of_ms'],'index_run':snapshot['index_run'],
            'index_age_ms':snapshot['read_at_ms']-snapshot['index_run']['finished_ms'],
            'method':{'measure':'inferred recorded activity','accepted_gap_ms':'0 < gap < 600000',
                      'productive_time_verified':False,'cross_harness_unclaimed_children':'globally unassigned'},
            'measurement_availability':state,'metrics':metrics,'session_tree':tree,
            'coverage':snapshot['coverage'],'diagnostics':snapshot['diagnostics'],
            'windows':window_diagnostics(windows,evidence['events'],included,snapshot['as_of_ms'],
                                         _verdicts(snapshot,keys,task_id)),
            'off_task_stretches':_stretches(snapshot,stretches,included),
            'registry_fingerprint':snapshot['registry_fingerprint'],
            'source_anchors':examples([{'file_id':f,'start_offset':a,'end_offset':b} for f,a,b in sorted(anchors)]),
            'responses':_responses(evidence,ids,keys,usage.absent(declarations)),'tests':_tests(evidence,ids),
            'rounds':_rounds(evidence,ids),'tool_leads':_tool_leads(evidence,keys,snapshot['as_of_ms']),
            'optional_studies':{name:{'availability':'unavailable','owner_tasks':[]} for name in (
                'fast_full_comparability','repeat_by_round','revision_linked_growth','model_versus_tool_time')}}


def render(payload):
    lines = [f"task {payload['task']['id']} as_of_ms={payload['as_of_ms']} "
             f"index_age_hours={payload['index_age_ms']/activity.HOUR_MS:.2f}",
             'inferred recorded activity; useful work is not verified',
             f"measurement {payload['measurement_availability']}",
             table.table([{k:v for k,v in payload['metrics'].items() if not isinstance(v,(list,dict))}])]
    lines.extend(['session tree',table.table(payload['session_tree']['sessions'])])
    lines.append('global source coverage: ' + json.dumps({
        'available_sessions':payload['coverage']['available_sessions'],
        'unavailable_sessions':len(payload['coverage']['unavailable_sessions']),
        'blocked_tasks':len(payload['coverage']['blocked_task_ids'])},sort_keys=True))
    if payload['diagnostics']:
        lines.append('global diagnostics: ' + json.dumps(Counter(d['kind'] for d in payload['diagnostics']),sort_keys=True))
    for name in ('responses','tests','rounds','tool_leads'):
        section = payload[name]
        lines.append(f"{name}: {section['availability']}")
        if name=='responses':
            lines.append(table.table(section['by_model_stage']))
        elif name=='tests':
            lines.append(table.table(section['rows']))
        elif name=='rounds':
            lines.append(table.table([{**r,'findings':json.dumps(r['findings'],sort_keys=True)}
                                        for r in section['rows']]))
            lines.append(f"global unplaced reviews: {section['unplaced_global']['total']}")
        if 'coverage' in section:
            lines.append(name + ' coverage: ' + json.dumps(section['coverage'],sort_keys=True))
    window_rows = []
    for w in payload['windows']:
        last = w['last_task_event']
        window_rows.append({'task_id':w['task_id'],'session_key':w['session_key'],
            'open_ms':w['open_ms'],'evaluation_bound_ms':w['evaluation_bound_ms'],
            'last_event_kind':last['kind'] if last else None,
            'last_event_note':last['note_index'] if last else None,
            'last_event_session':last['session_key'] if last else None,
            'hours_since_last_task_event':w['hours_since_last_task_event'],
            'longest_gap_hours':w['longest_gap']['duration_ms']/activity.HOUR_MS,
            'gap_attributed_hours':w['longest_gap']['attributed_hours'],
            'off_task_hours':w['off_task_hours'],
            'longest_without_own_call_hours':w['longest_without_own_call_hours'],
            'unknown_target_share':w['unknown_target_share'],'empty':w['empty']})
    lines.append(table.table(window_rows))
    stretches = payload['off_task_stretches']
    lines.append(f"off-task stretches: {stretches['count']} (unresolved, not proven unrelated)")
    lines.append(table.table([{'session_key':r['session_key'],'excluded_hours':r['excluded_hours'],
        **{f'{end}_{k}':(r[end] or {}).get(k) for end in ('open','close') for k in ('file_id','record_offset')}}
        for r in stretches['examples']['rows']]))
    for name,block in [('source anchors',payload['source_anchors']),
                       ('test sources',payload['tests']['examples']),
                       ('tool span sources',payload['tool_leads']['examples'])]:
        lines.append(f"{name}: shown={block['shown']} total={block['total']} truncated={block['truncated']}")
        lines.append(table.table(block['rows']))
    for name,study in payload['optional_studies'].items():
        lines.append(f"{name}: {study['availability']}")
    return '\n'.join(line for line in lines if line)
