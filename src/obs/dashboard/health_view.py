"""Windowed health values and their daily normal, computed only from snapshot rollups."""

from collections import Counter, defaultdict
import datetime as dt
import statistics as stats
import zoneinfo

WINDOWS = {'24h':1,'7d':7,'30d':30}
MIN_ROW_SESSIONS = 5
MIN_COLOUR_SESSIONS = 10
MIN_DAY_SESSIONS = 3
MIN_NORMAL_DAYS = 7
NORMAL_DAYS = 30
TABLES = ('health_sessions','health_hooks','health_daily','health_markers','health_commits')
DAY_MS = 86400000
COMPACTION_COLUMNS = ('compact_idle_observed','compact_idle_inferred',
                      'compact_pressure_inferred','compact_unknown')


def _rows(table):
    return [dict(zip(table['columns'],r)) for r in table['rows']]


def _day(at, tz):
    return dt.datetime.fromtimestamp(at/1000,tz).date()


def _normal_days(start_ms, tz):
    start_day = _day(start_ms,tz)
    return [(start_day-dt.timedelta(days=i)).isoformat() for i in range(NORMAL_DAYS,0,-1)]


def _median(rows, name):
    values = [r[name] for r in rows if r[name] is not None]
    return stats.median(values) if values else None


def _mean(rows, name):
    values = [r[name] for r in rows if r[name] is not None]
    return stats.mean(values) if values else None


def _error_rate(rows):
    known = [r for r in rows if r['errors'] is not None]
    calls = sum(r['calls'] for r in known)
    return sum(r['errors'] for r in known)/calls if calls else None


def _cell(value, daily, n):
    normal, band = None, None
    if len(daily) >= MIN_NORMAL_DAYS:
        normal = stats.median(daily)
        deciles = stats.quantiles(daily,n=10,method='inclusive')
        band = [deciles[0],deciles[8]]
    if value is None:
        state = 'unavailable'
    elif n < MIN_COLOUR_SESSIONS:
        state = 'dim'
    elif band is None:
        state = 'no_normal'
    else:
        lo, hi = band
        width = hi-lo
        state = ('far_high' if value>hi+width else 'far_low' if value<lo-width
                 else 'high' if value>hi else 'low' if value<lo else 'neutral')
    return {'value':value,'normal':normal,'band':band,'n':n,'state':state}


ROW_METRICS = {
    'turns':lambda rows:_median(rows,'turns'),
    'tokens':lambda rows:_median(rows,'tokens'),
    'active':lambda rows:_median(rows,'active_seconds'),
    'tool_err':_error_rate,
    'interr':lambda rows:_mean(rows,'interrupted'),
    'compact_idle_observed':lambda rows:_mean(rows,'compact_idle_observed'),
    'compact_idle_inferred':lambda rows:_mean(rows,'compact_idle_inferred'),
    'compact_pressure_inferred':lambda rows:_mean(rows,'compact_pressure_inferred'),
    'compact_unknown':lambda rows:_mean(rows,'compact_unknown'),
}
HOOK_METRICS = {'blocked_share':lambda rows:_mean(rows,'blocked'),
                'hook_ms':lambda rows:_median(rows,'hook_ms')}


def _cells(rows, at, start, end, tz, normal_days, metrics):
    current = [r for r in rows if start <= r[at] <= end]
    buckets = defaultdict(list)
    for row in rows:
        buckets[_day(row[at],tz).isoformat()].append(row)
    days = [buckets[d] for d in normal_days if len(buckets[d]) >= MIN_DAY_SESSIONS]
    cells = {}
    for name, metric in metrics.items():
        values = [value for daily in days if (value:=metric(daily)) is not None]
        cells[name] = _cell(metric(current),values,len(current))
    return current,cells


def _sessions(table, start, end, tz, normal_days):
    groups = defaultdict(list)
    for row in _rows(table):
        row.setdefault('compact_idle_observed', 0)
        row.setdefault('compact_idle_inferred', 0)
        row.setdefault('compact_pressure_inferred', 0)
        row.setdefault('compact_unknown', row['compacted'])
        groups[(row['harness'],row['model'])].append(row)
    rows = []
    for (harness,model), sessions in groups.items():
        current,cells = _cells(sessions,'start_ms',start,end,tz,normal_days,ROW_METRICS)
        n = len(current)
        if not n:
            continue
        cells['words'] = {**_cell(None,[],n),'waiting_on':''}
        rows.append({'harness':harness,'model':model,'sessions':n,'cells':cells})
    rows.sort(key=lambda r:(-r['sessions'],r['harness'],r['model'] or ''))
    return rows


def _hooks(table, recorded, start, end, tz, normal_days):
    """`recorded` maps a harness to whether it records hook runs (None: the snapshot
    predates that measure entry)."""
    groups = defaultdict(list)
    for row in _rows(table):
        groups[row['harness']].append(row)
    return [{'harness':harness,'recorded':recorded.get(harness),
             **_cells(groups[harness],'at_ms',start,end,tz,normal_days,HOOK_METRICS)[1]}
            for harness in sorted(set(recorded)|set(groups))]


def _daily(table, commits, today):
    groups = defaultdict(list)
    for row in _rows(table):
        groups[row['day']].append(row)
    counts = Counter(r['day'] for r in commits) if commits is not None else None
    daily = []
    for i in range(29,-1,-1):
        day = (today-dt.timedelta(days=i)).isoformat()
        rows = groups[day]
        tokens = [r['tokens'] for r in rows if r['tokens'] is not None]
        daily.append({'day':day,'tokens':sum(tokens) if tokens else None,
                      'error_rate':_error_rate(rows),'commits':counts[day] if counts is not None else None})
    return daily


def health(snap, window):
    if window not in WINDOWS:
        raise ValueError(f'unknown health window: {window}')
    end = snap['built_at_ms']
    start = end-WINDOWS[window]*DAY_MS
    tz = zoneinfo.ZoneInfo(snap['tz'])
    today = _day(end,tz)
    normal_days = _normal_days(start,tz)
    tables = snap['tables']
    result = {'window':window,'end_ms':end,'rows':None,'hooks':None,
              'daily':None,'trend_markers':None,'markers':None,'commits':None,'diagnostics':[],
              'missing':[name for name in TABLES if name not in tables]}
    if 'health_sessions' in tables:
        result['rows'] = _sessions(tables['health_sessions'],start,end,tz,normal_days)
    if 'health_hooks' in tables:
        recorded = dict.fromkeys(m['harness'] for m in snap['measures'])
        recorded.update((m['harness'],m['available']) for m in snap['measures']
                        if m['measure']=='hook_runs')
        result['hooks'] = _hooks(tables['health_hooks'],recorded,start,end,tz,normal_days)
    trend_first = (today-dt.timedelta(days=29)).isoformat()
    first = trend_first if window=='30d' else (today-dt.timedelta(days=6)).isoformat()
    for name in ('markers','commits'):
        table = tables.get('health_'+name)
        if table is not None:
            rows = _rows(table)
            rows.sort(key=lambda r:(r['day'],r.get('kind',''),r.get('text',r.get('subject',''))))
            result[name] = [r for r in rows if first<=r['day']<=today.isoformat()]
            if name=='markers':
                result['trend_markers'] = [r for r in rows if trend_first<=r['day']<=today.isoformat()]
            result['diagnostics'].extend(table.get('diagnostics',[]))
    if 'health_daily' in tables:
        commits = _rows(tables['health_commits']) if 'health_commits' in tables else None
        result['daily'] = _daily(tables['health_daily'],commits,today)
    return result
