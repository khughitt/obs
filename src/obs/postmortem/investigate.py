"""Post-mortem runs: approved settings, the filing preflight and lock, and one frozen snapshot
decided and, in file mode, filed project by project."""
import json
import subprocess
import re

from obs.postmortem import eligibility
from obs.postmortem import metadata
from obs.work import activity


def settings(env):
    """Read approved settings without creating config or supplying a threshold default."""
    from datetime import datetime, timezone
    from pathlib import Path
    import tomllib

    config_home = env.get('XDG_CONFIG_HOME')
    if not config_home and not env.get('HOME'):
        raise ValueError('configuration home unavailable')
    path = (Path(config_home) if config_home else Path(env['HOME'])/'.config')/'obs/postmortem.toml'
    try:
        data = tomllib.loads(path.read_text())
    except FileNotFoundError:
        return {'enabled': False, 'projects': {}}
    except (OSError, ValueError) as exc:
        raise ValueError('invalid postmortem configuration') from exc
    if (set(data) != {'schema', 'filing_host', 'hours', 'projects'}
            or type(data['schema']) is not int or data['schema'] != 1
            or not isinstance(data['filing_host'], str) or not data['filing_host'].strip()
            or any(c.isspace() for c in data['filing_host'])
            or not isinstance(data['projects'], dict)):
        raise ValueError('invalid global postmortem settings')
    metadata.hours(data['hours'])
    projects = {}
    for prefix, fields in data['projects'].items():
        try:
            if (not re.fullmatch('[a-z][a-z0-9]{1,7}', prefix) or not isinstance(fields, dict)
                    or set(fields) != {'activation_cutoff'}
                    or not isinstance(fields['activation_cutoff'], str)
                    or not fields['activation_cutoff'].endswith('Z')):
                raise ValueError('invalid project settings')
            date = datetime.fromisoformat(fields['activation_cutoff'])
            if date.utcoffset() != timezone.utc.utcoffset(date):
                raise ValueError('cutoff must be UTC')
            cutoff = metadata._ms(int(date.timestamp() * 1000))
            projects[prefix] = {'activation_cutoff_ms': cutoff}
        except (ValueError, TypeError, OverflowError):
            projects[prefix] = {'error': 'invalid_project_config'}
    return {'enabled': True, 'filing_host': data['filing_host'], 'hours': data['hours'],
            'projects': projects}


def filing_preflight(config, index_run, now_ms):
    import socket

    if not config['enabled']:
        raise ValueError('postmortem filing disabled: approved configuration missing')
    if config['filing_host'] != socket.gethostname():
        raise ValueError('wrong designated filing host')
    age = metadata._ms(now_ms) - metadata._ms(index_run['finished_ms'])
    if age < 0 or age > 3*metadata.HOUR:
        raise ValueError('index must have completed within the last three hours')


def filing_lock(state_dir):
    from obs.postmortem import filing
    return filing.filing_lock(state_dir)


def _policy_records(records):
    result = []
    for row in records:
        key = row['canonical_source_task_id']
        data = row.get('canonical_metadata')
        result.append({'id': row['id'], 'source': metadata.SOURCE+key,
                       'body': '' if row.get('metadata_error') else
                       ('```obs-postmortem/1\n'+json.dumps(data)+'\n```')
                       if data is not None else row.get('body')})
    return result


def _configured_project(config, requested, prefix, env, runner):
    from obs.postmortem import filing as client

    matches = []
    for key, fields in config['projects'].items():
        if key == prefix or key == requested:
            matches.append(fields)
        else:
            try:
                canonical = client._resolve([key], env, runner)[key]['prefix']
            except client.Invalid:
                continue  # An unselected, unreachable config entry cannot block this project.
            if canonical == prefix:
                matches.append(fields)
    if len(matches) > 1:
        raise client.Invalid('conflicting_project_config')
    return matches[0] if matches else None


def _project(conn, snapshot, attributed, config, requested, prefix, state_dir, env,
             hours, file, now_ms, runner, declarations):
    from obs.postmortem import filing as client
    from obs.postmortem import task_profile

    result = {'project': prefix, 'complete': False, 'decisions': [], 'effects': [],
              'diagnostics': [], 'index_run': snapshot['index_run'], 'as_of_ms': snapshot['as_of_ms']}
    try:
        fields = _configured_project(config, requested, prefix, env, runner)
        if fields is not None and fields.get('error'):
            raise client.Invalid(fields['error'])
        if fields is None and file:
            raise client.Invalid('project_not_allowlisted')
        cutoff = (fields['activation_cutoff_ms'] if fields else
                  snapshot['as_of_ms']//(24*metadata.HOUR)*(24*metadata.HOUR) - 60*24*metadata.HOUR)
        if file and cutoff > now_ms:
            raise client.Invalid('activation_cutoff_in_future')
        result.update(activation_cutoff_ms=cutoff, threshold_hours=hours,
                      simulated_cutoff=fields is None)
        indexed = {k: r for k,r in snapshot['tasks'].items() if r['project'] == prefix}
        if not indexed:
            raise client.Invalid('indexed_project_unavailable')
        observed = client.collect(env, prefix, run=runner)
        identities = client._resolve(indexed, env, runner)
        blocked = set(attributed['coverage']['blocked_task_ids'])
        for key, answer in identities.items():
            if answer['kind'] != 'id' or answer['id'] != key:
                blocked.update(activity.descendants(snapshot['tasks'], key))
                blocked.update(activity.lineage(snapshot['tasks'], key, 'parent')[0])
                result['diagnostics'].append({'kind': 'snapshot_task_identity_changed', 'task_id': key})
        for key in observed['divergent_task_ids']:
            if key in snapshot['tasks']:
                blocked.update(activity.descendants(snapshot['tasks'], key))
                blocked.update(activity.lineage(snapshot['tasks'], key, 'parent')[0])
                result['diagnostics'].append({'kind': 'task_copies_divergent', 'task_id': key})
        for row in observed['investigations']:
            original = client.recovery(row, observed['project'], state_dir, env, run=runner)
            if original['state'] == 'conflict' or (original['state'] == 'recoverable'
                    and 'canonical_metadata' in row
                    and original['original_metadata'] != metadata.metadata(row['body'])):
                row['metadata_error'] = 'investigation_original_conflict'
            if 'metadata_error' in row:
                result['diagnostics'].append({'kind': row['metadata_error'], 'investigation_id': row['id'],
                    'task_id': row['canonical_source_task_id'], 'recovery': original})
                affected = {row['canonical_source_task_id']}
                affected.update(original.get('original_metadata', {}).get('covered_task_ids', []))
                affected.update(row.get('canonical_metadata', {}).get('covered_task_ids', []))
                for task_id in affected:
                    task_id = observed['aliases'].get(task_id, task_id)
                    if task_id in snapshot['tasks']:
                        blocked.update(activity.descendants(snapshot['tasks'], task_id))
                        blocked.update(activity.lineage(snapshot['tasks'], task_id, 'parent')[0])
                if row['canonical_source_task_id'] not in snapshot['tasks']:
                    blocked.update(k for k,r in snapshot['tasks'].items() if r['project'] == prefix)
        local = {**attributed, 'coverage': {**attributed['coverage'], 'blocked_task_ids': sorted(blocked)}}
        investigations = _policy_records(observed['investigations'])
        def evaluate():
            return eligibility.decide(snapshot, local, hours=hours, cutoffs={prefix: cutoff}, investigations=investigations)
        evaluated = evaluate()
        result['diagnostics'].extend(evaluated['diagnostics'])
        current = {r['task_id']: r for r in evaluated['decisions']}
        order = list(current)
        complete = evaluated['complete']
        settings_for_project = {**config, 'projects': {prefix: fields}}
        for position, key in enumerate(order):
            row = current[key]
            result['decisions'].append(row)
            if row['state'] != 'would_file':
                continue
            profile = task_profile.assemble(conn, key, snapshot=snapshot, declarations=declarations)
            row['profile'] = profile
            if not file:
                continue
            candidate = {**row, 'index_run': snapshot['index_run'], '_snapshot': snapshot}
            effect = client.file_one(candidate, profile, settings_for_project, state_dir, env, run=runner)
            result['effects'].append({'task_id': key, **effect})
            if effect['outcome'] not in ('created', 'reused'):
                complete = False
                result['diagnostics'].append({'kind': 'project_sequence_stopped', 'task_id': key,
                                              'reason': effect.get('error', 'filing_unknown')})
                for rest in order[position+1:]:
                    result['decisions'].append({**current[rest], 'state': 'unknown',
                        'eligible_activity_hours': None, 'eligible_off_task_hours': None,
                        'coverage_deductions': [],
                        'threshold_crossed_ms': None, 'first_eligible_hour_ms': None,
                        'catch_up_candidate': False})
                break
            investigations.append({'id': effect['investigation_id'], 'source': metadata.SOURCE+key,
                'body': '```obs-postmortem/1\n'+json.dumps(effect['metadata'])+'\n```'})
            # A recovered original trigger can have older bounds than this run's proposal.
            refreshed = evaluate()
            current = {r['task_id']: r for r in refreshed['decisions']}
            complete = complete and refreshed['complete']
        result['complete'] = complete
    except client.Invalid as exc:
        result['diagnostics'].append({'kind': str(exc)})
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        result['diagnostics'].append({'kind': 'project_evidence_unavailable'})
    return result


def run(state_dir, env, *, hours, projects, file, now_ms, run=subprocess.run, declarations):
    """One frozen WAL snapshot and independent project sequences; never index implicitly."""
    from contextlib import nullcontext
    from pathlib import Path
    import sqlite3

    from obs.index import db
    from obs.views import apply
    from obs.postmortem import filing as client

    if file:
        if hours is not None or not projects:
            raise ValueError('file mode requires projects and excludes hours')
    else:
        metadata.hours(hours)
    config = settings(env)
    if file and not config['enabled']:
        raise ValueError('postmortem filing disabled: approved configuration missing')
    try:
        conn = db.open_index_readonly(Path(state_dir))
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise ValueError('postmortem snapshot unavailable') from exc
    try:
        with db.read_snapshot(conn):
            try:
                apply.apply_views(conn, now_ms=now_ms, any_status=True, declarations=declarations)
                snapshot = activity.load(conn)
            except (ValueError, sqlite3.Error) as exc:
                raise ValueError('postmortem snapshot unusable') from exc
            conn.execute('UPDATE report_params SET now_ms=?', (snapshot['as_of_ms'],))
            activity.resolve_calls(snapshot, conn, env)
            snapshot['read_at_ms'] = now_ms
            snapshot['events'] = activity.rows(conn, 'SELECT * FROM task_events ORDER BY task_id, note_index')
            attributed = activity.attribute(snapshot)
            snapshot['attributed'] = attributed
            if file:
                filing_preflight(config, snapshot['index_run'], now_ms)
            selected = projects or sorted({t['project'] for t in snapshot['tasks'].values()})
            results, seen = [], set()
            with filing_lock(state_dir) if file else nullcontext(), apply.frozen_turn_owners(conn, declarations=declarations):
                for requested in selected:
                    label = requested if isinstance(requested, str) and re.fullmatch('[a-z][a-z0-9]{1,7}', requested) else '<invalid-project>'
                    try:
                        if label == '<invalid-project>':
                            raise client.Invalid('invalid_project_selection')
                        answer = client._resolve([requested], env, run)[requested]
                        prefix = answer['prefix']
                        if answer['kind'] != 'prefix':
                            raise client.Invalid('invalid_project_selection')
                    except client.Invalid as exc:
                        results.append({'project': label, 'complete': False, 'decisions': [],
                                        'effects': [], 'diagnostics': [{'kind': str(exc)}],
                                        'index_run': snapshot['index_run']})
                        continue
                    if prefix in seen:
                        continue
                    seen.add(prefix)
                    results.append(_project(conn, snapshot, attributed, config, requested, prefix,
                        state_dir, env, config['hours'] if file else hours, file, now_ms, run, declarations))
            return {'schema': 1, 'method_version': metadata.METHOD_VERSION, 'complete': all(p['complete'] for p in results),
                    'filing_enabled': config['enabled'], 'mode': 'file' if file else 'read_only',
                    'index_run': snapshot['index_run'], 'as_of_ms': snapshot['as_of_ms'],
                    'projects': results, 'diagnostics': [] if config['enabled'] else [{'kind': 'filing_disabled'}]}
    finally:
        conn.close()


def render(payload):
    from collections import Counter
    from obs.views import table

    lines = [f"postmortem mode={payload['mode']} complete={payload['complete']} "
             f"filing_enabled={payload['filing_enabled']}",
             'inferred recorded activity; productive time is not verified']
    for project in payload['projects']:
        lines.append(f"project {project['project']} complete={project['complete']} "
                     f"H={project.get('threshold_hours')} C={project.get('activation_cutoff_ms')} "
                     f"simulated_cutoff={project.get('simulated_cutoff', False)}")
        lines.append(table.table([{k: r.get(k) for k in ('task_id', 'state', 'eligible_activity_hours',
            'initial_eligible_activity_hours', 'ineligible_reason', 'catch_up_candidate')}
            for r in project['decisions']]))
        for effect in project['effects']:
            lines.append(f"{effect['task_id']}: {effect['outcome']} {effect.get('investigation_id') or ''}")
        if project['diagnostics']:
            lines.append('diagnostics: '+json.dumps(Counter(d['kind'] for d in project['diagnostics']), sort_keys=True))
    return '\n'.join(line for line in lines if line)
