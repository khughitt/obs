"""Terminal health and detail views, rendered from snapshot payloads."""

from collections import defaultdict
import datetime as dt
import os

import ops_terminal as terminal

from obs.dashboard import _cohorts, _terminal
from obs.dashboard.health_view import COMPACTION_COLUMNS
from obs.views import style as terminal_style
from obs.views.table import table, wrap_lines

COLUMNS = ('turns','tokens','active','tool_err','interr','words')


def terminal_size(stream) -> tuple[int, int | None]:
    try:
        size = os.get_terminal_size(stream.fileno())
    except OSError:
        return 100,None
    return (size.columns if size.columns>0 else 100,
            size.lines if size.lines>0 else None)


MARKER_KINDS = {'harness_version':'v','model':'m','instruction_commit':'l'}
# Most significant first; an unknown kind ranks last.
MARKER_PRIORITY = 'vml?'


def _markers(daily, markers):
    days = defaultdict(list)
    for marker in markers:
        days[marker['day']].append(MARKER_KINDS.get(marker['kind'],'?'))
    strip = ''
    for row in daily:
        kinds = days[row['day']]
        if not kinds:
            strip += ' '
            continue
        glyph = min(kinds,key=MARKER_PRIORITY.index)
        strip += glyph.upper() if len(kinds)>1 else glyph
    return strip


def _graphs(health, height, width, painter):
    daily = health['daily']
    series = []
    for name,title,style in (('tokens','tokens/day',None),
                             ('error_rate','tool err %/day','1'),
                             ('commits','tooling commits/day','2')):
        values = [r[name] for r in daily]
        known = [v for v in values if v is not None]
        if not known:
            maximum = 'unknown'
        elif name=='tokens':
            maximum = _cohorts.format_value(max(known), 'tokens')
        elif name=='error_rate':
            value = max(known)*100
            maximum = '<0.1%' if 0<value<.05 else f'{value:.1f}%'
        else:
            maximum = str(max(known))
        series.append((f'{title} max {maximum}',_terminal.spark(values,height),style))
    label_width = max(len(label) for label,_rows,_style in series)
    markers = health['trend_markers']
    if label_width + 2 + len(daily) > width:
        blocks = []
        stamp = _markers(daily,markers) if markers is not None else None
        for start in range(0, len(daily), width):
            end = min(start + width, len(daily))
            if len(daily)>width:
                blocks.extend(_terminal.wrap(f"{daily[start]['day'][5:]} to {daily[end-1]['day'][5:]}",width))
            for label,rows,style in series:
                blocks.extend(_terminal.wrap(label,width))
                blocks.extend(painter.paint(row[start:end],style) for row in rows)
            if stamp is not None:
                blocks.extend(_terminal.wrap('changes',width))
                blocks.append(stamp[start:end])
        return blocks
    lines = []
    for label,rows,style in series:
        for i,row in enumerate(rows):
            lines.append(f'{label if i==0 else "":>{label_width}}  '+painter.paint(row,style))
    if markers is not None:
        lines.append(f'{"changes":>{label_width}}  '+_markers(daily,markers))
    return lines


LEGEND = ('medians: turns/tokens/active; pooled rate: tool err; incidence: interr/compaction',
          'Δ in ( ): difference from normal, the median of the preceding 30 full local days (n ≥5)',
          '↑ ↓: outside the p10–p90 normal band; ↑↑ ↓↓: more than one band-width outside (n ≥10)',
          'low n: <10; partial/no normal: history support; –: unavailable; sign is not good/bad')
TREND_KEY = ('· recorded zero; × none recorded (inactivity/coverage undistinguished)',
             'changes: v version; m model; l instructions; ? unknown; '
             'V M L: several that day, most significant')


def _missing(names):
    return [f'{name}: not built; run obs dashboard build' for name in names]


def _count(value):
    return '–' if value is None else str(value)


def render_health(payload, depth, *, width=100, terminal_rows=None, graph_height=2):
    snap = payload['snapshot']
    if snap['status']!='ok':
        return 'snapshot: missing; run obs dashboard build'
    health = payload['health']
    index = 'index age unknown' if snap['index_age_ms'] is None else f"index {snap['index_age_ms']//60000} min old"
    stale = ' (stale)' if snap['stale'] else ''
    warnings = (['STALE'] if snap['stale'] else [])
    if snap['index_age_ms'] is None:
        warnings.append('index age unknown')
    warning_title = ' · '.join(['obs', *warnings])
    description = f"last {health['window']} · typical session"
    title = warning_title+' · '+description
    footer = f"obs · {terminal.clip(snap['host'],16)} · built {snap['age_ms']//60000} min ago{stale} · {index}"
    content_width = max(1, width-4)
    prefix, intro = [], []
    if len(title)>width-6:
        if len(warning_title)<=width-6:
            title = warning_title
            intro = _terminal.wrap(description,content_width)
        else:
            title = None
            if warnings:
                compact = '; '.join(warnings)
                prefix = ([compact] if len(compact)<=width else
                          [line for i,warning in enumerate(warnings)
                           for line in _terminal.wrap(warning+(';' if i<len(warnings)-1 else ''),width)])
            intro = _terminal.wrap('obs · '+description,content_width)

    def chrome(text, painter):
        return painter.paint(text,terminal_style.CHROME)

    def key(texts, painter):
        return [chrome(line,painter) for text in texts for line in _terminal.wrap(text,content_width)]

    def missing(names):
        return [line for text in _missing(name for name in names if name in health['missing'])
                for line in _terminal.wrap(text,content_width)]

    def details(painter):
        paint = lambda text: chrome(text,painter)
        hooks = missing(['health_hooks'])
        if health['hooks'] is not None:
            hooks += _cohorts.table(health['hooks'],['blocked_share','hook_ms'],
                                    ['blocked','ms/turn end'],content_width,painter,hooks=True)
        tail = _terminal.panel('hooks · turn-end samples',hooks,width,chrome=paint)
        trend = []
        if health['daily'] is not None:
            trend += _graphs(health,graph_height,content_width,painter)
            trend += [_terminal.Rule(), *key(TREND_KEY,painter)]
        trend += missing(['health_daily','health_commits'])
        markers = health['markers'] if health['window']=='30d' else (health['markers'] or [])[-5:]
        if markers or 'health_markers' in health['missing']:
            trend.append(_terminal.Rule('recent changes · versions/instructions/configuration'))
            trend += [terminal.clip(f"{m['day'][5:]} {m['text']}",content_width) for m in markers or []]
            trend += missing(['health_markers'])
            if markers:
                trend += _terminal.wrap('details: obs dashboard changes',content_width)
        tail += _terminal.panel('30 days · trend and change markers',trend,width,chrome=paint)
        elsewhere = payload['elsewhere']
        lines = []
        for text in (f"{_count(elsewhere['recurrences'])} recurrences missed · "
                     f"{_count(elsewhere['revisits'])} elapsed deferrals · "
                     f"{_count(elsewhere['doc_finding_count'])} aged doc findings · "
                     f"{_count(elsewhere['long_doing'])} long doing → obs dashboard tasks",
                     f"{_count(elsewhere['drift_open'])} drift open → obs dashboard attention"):
            lines += _terminal.wrap(text,content_width)
        tail += _terminal.panel('elsewhere',lines,width,footer=footer,chrome=paint)
        return tail

    plain_tail = details(terminal_style.PLAIN)

    def compose(hidden, painter=terminal_style.PLAIN):
        lines = intro + missing(['health_sessions'])
        if health['rows'] is not None:
            visible = [r for i,r in enumerate(health['rows']) if i not in hidden]
            names = [name for name in COLUMNS if name!='words' or
                     any(r['cells']['words']['value'] is not None for r in visible)]
            lines += _cohorts.table(visible,names,[name.replace('_',' ') for name in names],
                                    content_width,painter)
            lines.append(_terminal.Rule('compaction incidence by session tree'))
            lines += _cohorts.table(visible,COMPACTION_COLUMNS,
                                    [name.removeprefix('compact_').replace('_',' ') for name in COMPACTION_COLUMNS],
                                    content_width,painter)
            if hidden:
                sessions = sum(health['rows'][i]['sessions'] for i in hidden)
                lines += _terminal.wrap(f"other: {len(hidden)} cohort{'s' if len(hidden)!=1 else ''} · "
                                        f"{sessions} session{'s' if sessions!=1 else ''}",content_width)
            lines += [_terminal.Rule(), *key(LEGEND,painter)]
        return (prefix + _terminal.panel(title,lines,width,chrome=lambda text: chrome(text,painter))
                + (details(painter) if painter.depth else plain_tail))

    def physical(lines):
        # Layout uses unstyled blocks; SGR never contributes terminal cells.
        return sum(max(1,(terminal.display_width(line)+width-1)//width) for line in lines)

    full = compose(set())
    small = [i for i,r in enumerate(health['rows'] or []) if r['sessions']<5]
    hidden = set()
    if len(small)>=2:
        size = physical(full)
        population = sum(health['rows'][i]['sessions'] for i in small)
        all_small = set(small)
        if population>=10 and physical(compose(all_small))<size:
            hidden = all_small
        elif terminal_rows is not None and size>max(0,terminal_rows-1):
            for count in range(2,len(small)+1):
                candidate = set(small[-count:])
                length = physical(compose(candidate))
                if length<size and length<=max(0,terminal_rows-1):
                    hidden = candidate
                    break
            else:
                if physical(compose(all_small))<size:
                    hidden = all_small
    return '\n'.join(compose(hidden,terminal_style.Painter(depth)))


def _stale(table):
    count = table["stale_records"]
    if not count:
        return ""
    return f"; may be incomplete: {count} task record{'s' if count != 1 else ''} indexed before this evidence"


def render_tasks(payload, *, width=100):
    lines = []
    missed = payload["recurrences"]
    if missed is None:
        lines.append("recurrences: not built")
    else:
        lines.append(f"recurrences: {len(missed['rows'])} missed, as of the snapshot's index"
                     + _stale(missed))
        for row in missed["rows"]:
            overdue = "-" if row["days_overdue"] is None else f"{row['days_overdue']}d"
            lines.append(f"  {row['task_id']:14} every={row['every']} due={row['due'] or 'never completed'} "
                         f"overdue={overdue} {row['title']}")
    revisits = payload["revisits"]
    if revisits is None:
        lines.append("revisits: not built")
    else:
        count = len(revisits["rows"])
        lines.append(f"revisits: {count} elapsed deferral{'s' if count != 1 else ''}, as of the snapshot's index"
                     + _stale(revisits))
        for row in revisits["rows"]:
            lines.append(f"  {row['task_id']:14} defer={row['defer']} elapsed={row['days_elapsed']}d "
                         f"open dependents={row['open_dependents']} parent={row['parent'] or '-'} "
                         f"waiting on={row['claimed_waiting_on'] or '-'} reason={row['claimed_reason'] or '-'} "
                         f"{row['title']}")
    aged = payload["doc_findings"]
    if aged is None:
        lines.append("doc findings: not built")
    else:
        lines.append(f"doc findings: {len(aged['rows'])} rows, {sum(row['findings'] for row in aged['rows'])} "
                     f"findings unresolved {aged['min_days']} days or more, as of the snapshot's index"
                     + _stale(aged))
        for row in aged["rows"]:
            state = row["owner_status"] if row["state"] == "open" else row["state"]
            lines.append(f"  {row['owner'] or '-':14} review={row['review_task']} {state} "
                         f"open={row['days_unresolved']}d findings={row['findings']} {row['finding']}")
    long = payload["long_doing"]
    if long is None:
        lines.append("long doing: not built")
    else:
        rows = long["rows"]
        lines.append(f"long doing: {len(rows)} task{'s' if len(rows) != 1 else ''} "
                     f"({sum(bool(r['done_on_branch']) for r in rows)} done-on-branch, "
                     f"{sum(bool(r['no_start']) for r in rows)} no-start), as of the snapshot's index")
        for row in rows:
            lines.append(f"  {row['task_id']:14} shape={row['inferred_shape']} "
                         f"waiting on={row['claimed_waiting_on'] or '-'} reason={row['claimed_reason'] or '-'} "
                         f"{row['title']}")
    if any(table is None for table in payload.values()):
        lines.append('run obs dashboard build')
    return "\n".join(wrap_lines(lines, width))


def render_attention(payload, group=True, *, width=100):
    lines = []
    for name, block in payload.items():
        complete = ''
        if block['complete'] is False:
            kinds = ', '.join(f'{kind} x{count}' for kind,count in block['diagnostics'].items())
            complete = f', incomplete ({kinds})'
        lines.append(f"{name}: {block['status']}{complete}, {len(block['entries'])} open, "
                     f"{'stale' if block['stale'] else 'fresh'}")
        if not group:
            lines.extend(f"  drift {e['harness'] or '-':11} {e['series']} cause={e['cause']} "
                         f"since={e['first_day']} category={e['category'] or '-'} model={e['model'] or '-'}"
                         for e in block['entries'])
            continue
        groups = defaultdict(list)
        for entry in block['entries']:
            groups[(entry['harness'],entry['series'],entry['cause'])].append(entry)
        grouped=[]
        for (harness,series,cause), entries in groups.items():
            first = min((e['first_day'] for e in entries if e['first_day']),default='-')
            n = len({(e.get('category'),e.get('model')) for e in entries})
            grouped.append((first,harness or '-',series,str(cause),n))
        for first,harness,series,cause,n in sorted(grouped):
            lines.append(f'  drift {harness} {series} cause={cause} since={first} ({n} categories/models)')
    return '\n'.join(wrap_lines(lines, width))


def render_changes(payload, *, width=100):
    entries = [(m['day'],m['kind'],'-',m['text']) for m in payload['markers'] or []]
    entries += [(c['day'],c['project'],c['hash'],c['subject']) for c in payload['commits'] or []]
    lines = ['changes:']+[' '.join(e) for e in sorted(entries)]
    lines.extend(_missing(n for n in payload['missing'] if n in ('health_markers','health_commits')))
    return '\n'.join(wrap_lines(lines, width))


def _age(ms):
    minutes = ms // 60_000
    if minutes < 120:
        return f'{minutes} min'
    return f'{minutes // 60} h {minutes % 60:02} min' if minutes < 48 * 60 else f'{minutes // 1440} d'


def _known(value):
    if value is None:
        return '?'
    return str(int(value)) if value == int(value) else f'{value:.3g}'


def _finding(found):
    name = found['series'] + (f"[{found['category']}]" if found['category'] else '')
    model = f" {found['model']}" if found['model'] else ''
    return (f"{name}{model} {found['direction']} {_known(found['value'])} "
            f"({_known(found['numerator'])}/{_known(found['denominator'])}, "
            f"was {_known(found['baseline_min'])}–{_known(found['baseline_max'])})")


def _review_group(group):
    lines = [f"  {group['kind']} {group['harness']} {group['first_day']} ({len(group['findings'])}):"]
    lines += [f'    {_finding(found)}' for found in group['findings'][:4]]
    if len(group['findings']) > 4:
        lines.append(f"    {len(group['findings']) - 4} more in --json")
    return [*lines, '    markers: ' + ('unknown' if group['markers'] is None else
                                       '; '.join(group['markers']) or 'none within a day')]


def _history(payload):
    """Where the publication history starts, when that is inside the window."""
    start = payload['drift']['history_from_ms']
    if start is None or start <= payload['since_ms']:
        return ''
    return f" (publication history starts {dt.datetime.fromtimestamp(start / 1000, dt.timezone.utc).date()} UTC)"


APPROVAL_COLUMNS = (('week', 'period'), ('harness', 'harness'), ('sessions', 'sessions'), ('requests', 'asked'),
                    ('repeats', 'repeats'), ('boundary_named', 'boundary named'),
                    ('repeat_sessions', 'sessions repeating'), ('most_in_session', 'most in one'),
                    ('elapsed_median_min', 'elapsed median min'), ('unrecorded', 'unrecorded'))
APPROVAL_LINES = 20
APPROVAL_BASELINE_SINCE = '2026-11-24'


def _utc(at_ms):
    return f'{dt.datetime.fromtimestamp(at_ms / 1000, dt.timezone.utc):%m-%d %H:%M}'


def _latest(title, rows, line):
    """The newest rows of one approval list, oldest first, and how many were left out."""
    lines = [f'  {title}: {len(rows) or "none"}'] + [f'    {line(row)}' for row in rows[-APPROVAL_LINES:]]
    if len(rows) > APPROVAL_LINES:
        lines.append(f'    {len(rows) - APPROVAL_LINES} earlier in --json')
    return lines


def _approvals(found):
    if found['status'] != 'ok':
        return [f"approvals: unknown ({found['reason']})"]
    coverage = found['coverage']
    lines = [f"approvals: ok, {coverage['projects']} projects, this host's transcripts, no transcripts read for "
             f"{', '.join(coverage['typed_only'])}"]
    if coverage['unreadable'] or coverage['transcripts_unreadable']:
        lines.append(f"  unreadable: {', '.join(coverage['unreadable']) or 'no records'}; "
                     f"{coverage['transcripts_unreadable']} transcripts")
    rows = [{**row, 'week': f"total ({row['week']})"} for row in found['baseline']] + list(found['weeks'])
    lines += ['  ' + line for line in table([{title: row[key] for key, title in APPROVAL_COLUMNS}
                                             for row in rows]).splitlines()]
    if found['baseline']:
        lines.append(f'  baseline rows are totals since {APPROVAL_BASELINE_SINCE}, not weekly rates')
    lines += [f"  {_utc(change['at_ms'])} UTC: {change['text']}" for change in found['changes']]
    lines += _latest('repeats to judge (UTC)', found['repeats'], lambda row: (
        f"{_utc(row['asked_ms'])} {row['session']} {row['task']} {row['decision'][:8]}, "
        f"follows {row['follows_task']} {row['follows'][:8]}: {row['outcome']}, "
        + ('no answer yet' if row['elapsed_min'] is None else f"{row['elapsed_min']} min elapsed")
        + f", boundary {row['boundary'] or 'not named'}"))
    return lines + _latest('approvals no typed decision records (UTC)', found['unrecorded'], lambda row: (
        f"{_utc(row['at_ms'])} {row['form']} {row['ref']}"))


def render_review(payload, *, width=100):
    index, runs, drift = payload['index'], payload['runs'], payload['drift']
    changes, spend = payload['changes'], payload['spend']
    lines = [f"review: {payload['host']} since {payload['since']}"]
    if index['status'] == 'ok':
        indexed = 'unknown' if index['index_age_ms'] is None else f"{_age(index['index_age_ms'])} old"
        lines.append(f"index: ok, index {indexed}, build {_age(index['build_age_ms'])} old")
    else:
        lines.append(f"index: snapshot {index['status']}")
    lines.append(f"index runs: unknown ({runs['unknown']})" if runs['unknown'] else
                 f"index runs: {runs['failed']} failed, longest streak {runs['longest_streak']}")
    lines.append('timers: unknown' if payload['timers'] is None else 'timers: ' + ', '.join(
        f"{t['unit']} " + ('absent' if not t['listed'] else 'never ran' if t['last_ms'] is None else
                           f"{_age(payload['generated_at_ms'] - t['last_ms'])} ago") for t in payload['timers']))
    lines.append(f"drift: {drift['status']}, {'complete' if drift['complete'] else 'incomplete'}, "
                 f"{'stale' if drift['stale'] else 'fresh'}, open {_known(drift['open'])}, "
                 f"new {_known(drift['new'])}, resolved {_known(drift['resolved'])}" + _history(payload))
    for group in drift['groups'] or ():
        lines += _review_group(group)
    lines.append('spend: ' + spend['status'] + (f" ({', '.join(spend['diagnostics'])})" if spend['diagnostics'] else
                 ', stale' if spend['stale'] else ', fresh') +
                 f", trees {'?' if spend['trees'] is None else len(spend['trees'])}, credits " +
                 ('?' if spend['trees'] is None else 'none sampled' if spend['credits'] is None else
                  f"{spend['credits']['account']} {_known(spend['credits']['weekly_used_percent'])}% "
                  f"(24 h change {_known(spend['credits']['weekly_used_change_24h'])})"))
    lines += [f"  {tree['root']} {tree['value']} tokens, threshold {tree['threshold']}"
              + (', stale' if tree['stale'] else '') for tree in spend['trees'] or ()]
    if changes['markers'] is None:
        lines.append('changes: unknown')
    else:
        lines.append(f"changes: {len(changes['markers'])} harness version and model markers")
        lines += [f"  {m['day']} {m['kind']} {m['text']}" for m in changes['markers']]
        lines.append('  days within a day of a marker, of the last 30: ' +
                     (', '.join(f'{harness} {days}' for harness, days in changes['marker_days'].items()) or 'none'))
    lines.extend(_missing(changes['missing']))
    # The approval table and its refs keep their columns and stay copyable, so they do not wrap.
    return '\n'.join([*wrap_lines(lines, width), *_approvals(payload['approvals'])])
