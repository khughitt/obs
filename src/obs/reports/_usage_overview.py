"""Bounded terminal presentation of the existing usage-trend bucket and change aggregates."""
import collections
import datetime as dt
from zoneinfo import ZoneInfo

from obs.harness.stores import HARNESSES
from obs.views import style
from obs.views.table import display_width, wrap_display


_METRICS=(('start_context','Start context','tok','start'),
          ('requests','Requests','req','req'),
          ('active_min','Active time','min','active'),
          ('output','Output','tok','out'),
          ('cache_read','Cache read','tok','cache'),
          ('weighted','Weighted','ieq','wt'))
_HEADERS=('Metric','Raw mean (change)','Med chg','Adj chg','Top chg','obs/adj','Unr %')
_EXCLUDED_REASONS={'unrated_session','illustrative_weighting','weighting_basis_unestablished'}
_LEGENDS=(
    "[n]: smaller half's raw/adj count; Med chg: raw median.",
    "Top chg: heaviest tree's leave-one-out share of mean chg.",
    'Unrated % of observed total (values, not sessions).',
    'k=1,000; M=1,000,000; tok=tokens; ieq=illustrative input-eq.',
    'Adj chg: window size/complexity baselines; not causal.',
    'Active min: main session only. Missing usage is unknown.',
    'Partial buckets: mean only; cohorts add later tree activity.',
    'Codex weighting unknown; omit --compact for full detail.')


def _mean(rows):
    count=sum(r['n_observed'] for r in rows)
    if not count:
        return None,count
    total=sum(r['total_observed'] for r in rows if r['total_observed'] is not None)
    return total/count,count


def _number(value):
    if value is None:
        return 'n/a'
    suffix=''
    if abs(value)>=1_000_000:
        value/=1_000_000;suffix='M'
    elif abs(value)>=1000:
        value/=1000;suffix='k'
    return f'{value:.2f}'.rstrip('0').rstrip('.')+suffix


def _fmt_pct(pct):
    if pct is None:
        return 'n/a'
    if 0 < abs(pct) < 0.05:
        return ('+' if pct > 0 else '−') + '<0.1%'
    return f'{pct if pct else 0.0:+.1f}%'


def _fmt_counted_pct(pct, n_before, n_after, comparable):
    if not comparable:
        return 'n/a'
    return f'{_fmt_pct(pct)}[{min(n_before,n_after)}]'


def _fmt_share_pct(share, comparable):
    if not comparable or share is None:
        return 'n/a'
    pct=100*share
    if pct>999.9:
        return '>+999%'
    if pct<-999.9:
        return '<-999%'
    if 0 < abs(pct) < 0.05:
        return ('+' if pct > 0 else '−') + '<0.1%'
    return f'{pct if pct else 0.0:+.1f}%'


def _short_session(session_key):
    _,sep,sid=session_key.partition(':')
    if not sep:
        sid=session_key
    head=sid.split('-',1)[0]
    if len(sid)>12 and len(head)>=8 and all(c in '0123456789abcdefABCDEF' for c in head[:8]):
        return head[:8]
    return sid[:12] if len(sid)>12 else sid


def _top_tree_note(changes_by_metric):
    order=('requests',*(m for m,_,_,_ in _METRICS if m!='requests'))
    short_names={m:short for m,_,_,short in _METRICS}
    best=None
    for rank,m in enumerate(order):
        chg=changes_by_metric.get(m)
        if not chg or chg['top_session'] is None:
            continue
        pct_all,pct_ex=chg['mean_change_pct'],chg['mean_change_ex_top_pct']
        pct_shift=abs(pct_all-pct_ex) if pct_all is not None and pct_ex is not None else 0.0
        share=chg['top_change_share']
        if pct_shift>1e-9:
            impact=(1,pct_shift)
        elif share is not None and abs(share)>1e-9:
            impact=(0,abs(share))
        else:
            continue
        key=(impact,-rank)
        if best is None or key>best[0]:
            best=(key,m,chg)
    if best is None:
        return None
    _,m,chg=best
    tasks=chg['top_tasks']
    suffix=''
    if tasks:
        extra=f' +{len(tasks)-1}' if len(tasks)>1 else ''
        suffix=f' ({tasks[0]}{extra})'
    return f"top {short_names[m]}: {_short_session(chg['top_session'])}{suffix}"


def _diagnostics(payload, harness, painter):
    sessions=collections.defaultdict(set)
    scopes=collections.defaultdict(set)
    unknown=set()
    for row in payload['diagnostics']:
        reason=row['reason']
        if row['harness']!=harness or reason in _EXCLUDED_REASONS:
            continue
        sessions[reason]
        if row.get('scope'):
            scopes[reason].add(row['scope'])
        if row.get('session') is None:
            unknown.add(reason)
        else:
            sessions[reason].add(row['session'])
    reasons=sorted(sessions,key=lambda reason:(reason in unknown,-len(sessions[reason]),reason))
    lines=[]
    for reason in reasons[:3]:
        count=len(sessions[reason])
        label='session count unknown' if reason in unknown else f'{count} session'+('s' if count!=1 else '')
        if scopes[reason]:
            label+=' ('+'; '.join(sorted(scopes[reason]))+')'
        lines.append((f'  {reason}: {label}',[(2,2+len(reason),painter.role('caution'))]))
    if len(reasons)>3:
        lines.append(_chrome(f'  {len(reasons)-3} reasons omitted; see full report'))
    return lines


_SPACES=str.maketrans('\t\n\r\v\f','     ')


def _chrome(text):
    return text,[(0,len(text),style.CHROME)]


def _marks(text, token, sgr):
    """Spans for every occurrence of token."""
    spans=[];at=text.find(token)
    while at>=0:
        spans.append((at,at+len(token),sgr));at=text.find(token,at+len(token))
    return spans


def _paint(text, offset, spans, painter):
    """Paint the part of a logical line starting at offset; spans index the logical line."""
    out=[];at=0
    for start,end,sgr in sorted(spans):
        start,end=max(start-offset,at),min(end-offset,len(text))
        if start>=end or sgr is None:
            continue
        out+=[text[at:start],painter.paint(text[start:end],sgr)];at=end
    return ''.join(out)+text[at:]


def _wrap(lines, width, painter):
    """Wrap each (text, spans) line, hard-breaking unbroken words, then paint each part."""
    wrapped=[]
    for text,spans in lines:
        # textwrap expands tabs and replaces other whitespace; a 1:1 space keeps offsets.
        text=text.translate(_SPACES)
        if not text:
            wrapped.append('')
        at=0
        for part in wrap_display(text,width):
            at=text.index(part,at)
            wrapped.append(_paint(part,at,spans,painter))
            at+=len(part)
    return '\n'.join(wrapped)


def _pack(fields, width):
    line = ''
    for field in (field for field in fields if field):
        if line and display_width(f'{line} {field}') > width:
            yield line
            line = field
        else:
            line = f'{line} {field}'.lstrip()
    if line:
        yield line


def _comparison(changes_by_metric, bucket):
    req=changes_by_metric.get('requests')
    if req is None or req['earlier_span'] is None:
        return False,[f'No comparison: fewer than two complete {bucket} buckets']
    n_early,n_late=req['n_earlier_sessions'],req['n_later_sessions']
    if not (n_early and n_late):
        missing='earlier and later' if not (n_early or n_late) else ('earlier' if not n_early else 'later')
        title=f'No comparison: {missing} half has no sessions'
    else:
        top=_top_tree_note(changes_by_metric)
        title=f'Compare complete {bucket} buckets'+(f' | {top}:' if top else ':')
    return True,[title,f"  {req['earlier_span']} ({n_early} sessions) -> {req['later_span']} ({n_late} sessions)"]


def render(payload, *, width, painter=style.PLAIN):
    window=payload['window']
    tz=ZoneInfo(window['tz'])
    start=dt.datetime.fromtimestamp(window['start_ms']/1000,tz)
    end=dt.datetime.fromtimestamp(window['end_ms']/1000,tz)
    scope=('unresolved projects' if window['unresolved_project'] else
           'all projects' if window['project'] is None else 'project '+window['project'])
    cohort='Task-associated: implementation/design/review/scoping'
    bounds=f'Usage overview | {start:%Y-%m-%d %H:%M} -> {end:%Y-%m-%d %H:%M}'
    texts=([bounds,f"{window['tz']} | {scope} | {window['bucket']}",cohort] if width<80 else
           [f"{bounds} | {window['tz']}",f"{scope} | {window['bucket']} | {cohort}"])
    lines=[(text,[]) for text in texts]
    lines[0][1].append((0,len('Usage overview'),style.HEADING))
    if window['project'] is not None and not window['unresolved_project']:
        text,spans=next(line for line in lines if scope in line[0])
        at=text.index(scope)+len('project ')
        spans.append((at,at+len(window['project']),painter.project(window['project'])))
    harnesses=[window['harness']] if window['harness'] is not None else [h for h in HARNESSES if any(r['harness'] == h for r in payload['rows'])]
    for harness in harnesses:
        rows=[r for r in payload['rows'] if r['harness']==harness]
        changes_by_metric={r['metric']:r for r in payload['changes'] if r['harness']==harness}
        cohort_rows=[r for r in rows if r['metric']=='requests']
        name={'claude-code': 'Claude Code', 'codex': 'Codex', 'agy': 'Antigravity'}[harness]
        identity=painter.harness(harness)
        lines.append((f"{name} | sessions {sum(r['n_sessions'] for r in cohort_rows)} | "
                      f"rated {sum(r['n_rated'] for r in cohort_rows)}",
                      [(0,len(name),style.HEADING+(';'+identity if identity else ''))]))
        comparable,comparison=_comparison(changes_by_metric,window['bucket'])
        lines.extend((text,[]) for text in comparison)
        table_rows=[]
        narrow_lines=[]
        for metric,label,unit,_ in _METRICS:
            rs=[r for r in rows if r['metric']==metric]
            chg=changes_by_metric[metric]
            mean,n=_mean(rs)
            nadj=sum(r['n_adjusted'] for r in rs)
            total=sum(r['total_observed'] for r in rs if r['total_observed'] is not None)
            unrated=sum(r['unrated_observed'] for r in rs if r['unrated_observed'] is not None)
            share=f'{100*unrated/total:.1f}%' if total>0 else 'n/a'
            raw=_number(mean)+(f' {unit}' if mean is not None else '')
            raw_change=_fmt_counted_pct(chg['mean_change_pct'],chg['n_earlier'],chg['n_later'],comparable)
            med_change=_fmt_pct(chg['median_change_pct']) if comparable else 'n/a'
            adj_change=_fmt_counted_pct(chg['adjusted_mean_change_pct'],chg['n_earlier_adjusted'],
                                        chg['n_later_adjusted'],comparable)
            top_share=_fmt_share_pct(chg['top_change_share'],comparable)
            counts=f'{n}/{nadj}'
            reading = f'{raw} ({raw_change})' if not raw_change.startswith('n/a') else raw
            missing = f'raw {raw_change}' if reading == raw else ''
            table_rows.append((label, f'{reading} {missing}'.rstrip(), med_change, adj_change,
                               top_share, counts, share))
            inline_change = f'({raw_change})' if reading != raw else ''
            narrow_lines.extend(_pack(
                (f'{label}:', raw, inline_change, f'| obs/adj {counts}', f'| Unr {share}'), width))
            narrow_lines.extend(_pack(
                (missing, f'med {med_change}', f'adj {adj_change}', f'top {top_share}'), width))
        widths=[max(display_width(h),*(display_width(r[i]) for r in table_rows))
                for i,h in enumerate(_HEADERS)]
        if sum(widths) + len(widths) - 1 <= width:
            fmt=lambda r:f'{r[0]:{widths[0]}} '+' '.join(f'{r[i]:>{widths[i]}}' for i in range(1,len(_HEADERS)))
            lines.append(_chrome(' '.join(h.ljust(size) for h, size in zip(_HEADERS, widths)).rstrip()))
            lines.extend((text,_marks(text,'n/a',style.CHROME)) for text in (fmt(r) for r in table_rows))
        else:
            lines.extend((text,_marks(text,'n/a',style.CHROME)) for text in narrow_lines)
        lines.extend(_diagnostics(payload,harness,painter))
        lines.append(('', []))
    lines.append(_chrome('Key'))
    lines.extend(_chrome(text) for text in _LEGENDS)
    return _wrap(lines,width,painter)
