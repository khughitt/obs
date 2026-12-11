"""Per-holder calibrated composition, shared with the context aggregate view."""


from pathlib import Path

PARTS = Path(__file__).parent / 'sql' / 'staged' / 'context_parts.sql'


def statement(sql):
    """Inline the one shared CTE block; another view layer exceeds SQLite's depth."""
    return sql.replace('-- @context_parts', PARTS.read_text()) if '-- @context_parts' in sql else sql


def sessions(conn, holders):
    """Read selected first-turn pieces and their summary without interpreting paths."""
    if not holders:
        return []
    conn.execute('DROP TABLE IF EXISTS temp.context_holders')
    conn.execute('CREATE TEMP TABLE context_holders(file_id,harness,session_id, '
                 'PRIMARY KEY(file_id,harness,session_id))')
    conn.executemany('INSERT OR IGNORE INTO context_holders VALUES (?,?,?)', holders)
    cursor = conn.execute('SELECT p.* FROM context_pieces p JOIN context_holders h '
                          'USING(file_id,harness,session_id) ORDER BY file_id,session_id,piece')
    rows = [dict(zip([c[0] for c in cursor.description], row)) for row in cursor]
    scopes, intended = {}, {}
    for harness, project, path, scope in conn.execute(
            'SELECT harness,project,path,scope FROM context_files'):
        scopes.setdefault((harness,path), set()).add((project,scope))
        intended.setdefault((harness,project), set()).add(path)
    observed = {}
    for file_id,harness,sid,source in conn.execute(
            "SELECT DISTINCT i.file_id,i.harness,i.session_id,i.source FROM injections i "
            "JOIN context_holders h USING(file_id,harness,session_id) "
            "WHERE i.kind='instructions' AND i.source IS NOT NULL"):
        observed.setdefault((file_id,harness,sid), set()).add(source)
    out, summaries, representatives, present = [], set(), {}, {}
    for row in rows:
        identity = {key:row[key] for key in ('file_id','harness','session_id')}
        key = tuple(identity.values())
        representatives[key] = row
        present.setdefault(key,set()).add(row['piece'])
        ratio_source = ('model','all','default')[row['ratio_rank']]
        if key not in summaries:
            summaries.add(key)
            out.append({**identity, 'piece':'*', 'context_tokens':row['context_tokens'],
                        'attributed_tokens':row['attributed'],
                        'unattributed_tokens':row['unattributed'], 'ratio_source':ratio_source})
        matches = {scope for project,scope in scopes.get((row['harness'],row['piece']), ())
                   if project in ('',row['project'])} if row['kind']=='instructions' else set()
        scope = next(iter(matches)) if len(matches)==1 else 'ambiguous' if matches else None
        out.append({**identity, 'piece':row['piece'], 'bytes':row['bytes'],
                    'estimated_tokens':row['estimated'], 'ratio_source':ratio_source,
                    'scope':scope,
                    'flag':'not_in_sweep' if row['kind']=='instructions' and not matches else None})
    for key,row in representatives.items():
        planned = intended.get((row['harness'],''),set()) | intended.get((row['harness'],row['project']),set())
        seen = observed.get(key,set())
        diagnostics = [(path,'not_seen_loading') for path in planned - seen]
        diagnostics += [(path,'not_in_sweep') for path in seen - planned - present[key]]
        for path,flag in sorted(diagnostics):
            matches = {scope for project,scope in scopes.get((row['harness'],path), ())
                       if project in ('',row['project'])}
            out.append({'file_id':key[0], 'harness':key[1], 'session_id':key[2],
                        'piece':path, 'bytes':None, 'estimated_tokens':None,
                        'ratio_source':('model','all','default')[row['ratio_rank']],
                        'scope':next(iter(matches)) if len(matches)==1 else 'ambiguous' if matches else None,
                        'flag':flag})
    return out


def byte_ratio(byte_count, token_count):
    """The calibrated bytes per text token; shared by SQLite and report summaries."""
    return byte_count/token_count if token_count else None


def estimate(byte_count, ratio):
    """Estimated context tokens from observed bytes and a selected calibration."""
    return byte_count/ratio


def register(conn):
    conn.create_function('obs_context_ratio',2,byte_ratio,deterministic=True)
    conn.create_function('obs_context_tokens',2,estimate,deterministic=True)


def calibration_index(samples):
    """The samples arranged for many `calibration` calls: each once among all holders and once
    per holder project, with the latest end of its holders there, in the order given."""
    everything, projects = [], {}
    for sample in samples:
        row = (sample['harness'], sample['model'], sample['bytes'], sample['tokens'])
        latest = {}
        overall = None
        for project, end in sample['holders']:
            if end is None:
                continue
            if overall is None or end > overall:
                overall = end
            if project not in latest or end > latest[project]:
                latest[project] = end
        if overall is not None:
            everything.append((*row, overall))
        for project, end in latest.items():
            projects.setdefault(project, []).append((*row, end))
    return {'all': everything, 'projects': projects}


def calibration(index, *, since_ms, project=None, harness=None, unresolved_project=False):
    """Select distinct calibration samples by the context report's holder/window rule: a sample
    counts when one of its holders in the selected project (any project when none is named, no
    project when unresolved) ends at or after `since_ms`. `index` comes from `calibration_index`."""
    rows = index['projects'].get(None, ()) if unresolved_project else \
        index['all'] if project is None else index['projects'].get(project, ())
    totals = {}
    all_bytes = all_tokens = 0
    for sample_harness, model, size, tokens, latest in rows:
        if latest < since_ms or (harness is not None and sample_harness != harness):
            continue
        pair=totals.setdefault(model,[0,0])
        pair[0]+=size;pair[1]+=tokens
        all_bytes+=size;all_tokens+=tokens
    ratios={model:byte_ratio(*pair) for model,pair in totals.items()}
    ratios['*']=byte_ratio(all_bytes,all_tokens)
    return ratios


def recalibrate(pieces, model, ratios):
    """Revalue captured pieces for a filter population, preserving null diagnostics."""
    if not pieces:
        return []
    specific=ratios.get(model) if model is not None else None
    general=ratios.get('*')
    ratio=specific if specific is not None else general if general is not None else 4.0
    source='model' if specific is not None else 'all' if general is not None else 'default'
    out=[];summary=None;attributed=0
    for piece in pieces:
        p={**piece,'ratio_source':source}
        if p['piece']=='*':
            summary=p
        else:
            p['estimated_tokens']=estimate(p['bytes'],ratio) if p['bytes'] is not None else None
            if p['estimated_tokens'] is not None:attributed+=p['estimated_tokens']
            out.append(p)
    if summary is not None:
        summary.update(attributed_tokens=attributed,
                       unattributed_tokens=summary['context_tokens']-attributed)
        out.insert(0,summary)
    return out
