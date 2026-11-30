"""Pure, conservative parsing of cleanup assertions and retained-item records."""
import json
import re
from obs.cleanup import _retained

from obs.work.join import epoch_ms, normalize_session

_ID = r'[a-z][a-z0-9]{1,7}-[0-9a-f]{6}'
_COMMIT = re.compile(r'(?<![\w-])([0-9a-f]{7,40})(?![\w-])', re.I)
_SPAN = re.compile(r'(?<![\w-])([0-9a-f]{7,40})\.\.([0-9a-f]{7,40})(?![\w-])', re.I)
_UNCERTAIN = (r'if|unless|once|when|until|would|could|might|may|maybe|will|should|'
              r'perhaps|possible|possibly|probably|hypothetical|examples?')
_CONTEXT = re.compile(r'\b(?:' + _UNCERTAIN + r')\b', re.I)
_AUXILIARY = r'have|has|had|be|been|being|not|never|already|just|also|yet|perhaps|possibly|probably|maybe'
_LY_VERBS = (r'(?:(?:re|pre|mis|over|under|out|un|up|down|counter|inter|sub)?'
             r'(?:apply|reply|comply|imply|rely|supply|multiply|fly|ply))|ally|belly|bully|dally|jolly|rally|sally|sully|tally')
_FLAT_MODIFIER = r'well|even|still|seldom|indeed|almost|quite|rather'
_MODIFIER_BASE = (_AUXILIARY + r'|now|then|ever|often|sometimes|always|again|soon|later|here|there|today|tomorrow|yesterday|'
             r'in\s+fact|(?!(?:' + _LY_VERBS + r'|possibly|probably)\b)[a-z]+ly')
_MODIFIER = _MODIFIER_BASE + '|' + _FLAT_MODIFIER
_FUTURE = re.compile(
    r'\b(?:will|would|could|might|may|should)\s+(?:(?:' + _MODIFIER + r')\s+)*'
    r'(?!(?:' + _MODIFIER_BASE + '|' + _UNCERTAIN + r'|i|we|you|they|he|she|it|a|an|the|and|or|but|for|from|to|in|on|at|of|with|after|before|during|as)\b)(?P<verb>[a-z][\w-]*)\b', re.I)
_OPEN_TAIL = re.compile(r'\b(?:' + _MODIFIER + r'|will|would|could|might|may|should|i|we|you|they|he|she|it|that|if|unless|once|when|until|in)\s*$', re.I)
_AUXILIARY_HEAD = re.compile(r'\s*(?:have|has|had|be|been|being)\b', re.I)
_COMMIT_LABEL = re.compile(r'\b(?:implementation commit|implemented at|landed|merged|integrated|fast-forwarded)\b', re.I)
_ASSERTION = re.compile(
    r'\b(?:landed|merged|integrated|fast-forwarded|transferred|moved|attached|removed|deleted|discarded|'
    r'alias replacement|'
    r'cleanup[\W_]+(?:blocked|completed|deferred|retained)|blocker\s+(?:is\s+)?(?:cleared|lifted))\b', re.I)
_FACT = re.compile(r'\b(?:was|were|is|are|has|have|had)(?:\s+(?:' + _MODIFIER + r'))*\s+implemented\s+at\b', re.I)
_IMPERATIVE = re.compile(
    r'\s*(?:remove|delete|discard|move|attach|archive|retry|recheck|review|inspect|check|verify|run|record|restore|retain|keep|clean|prune|unlock|merge)\b', re.I)
_LABEL = re.compile(r'\s*(?:examples?|hypothetical)\s*:', re.I)
_CONDITION = re.compile(r'\s*(?:(?:but|and)\s+)?(?:(?:only|even)\s+)?(?:if|unless|once|when|until)\b', re.I)
_NONAFFIRMATIVE = re.compile(r"\b(?:not|never|no|cannot|" + _UNCERTAIN + r")\b|\b\w+n['’]t\b", re.I)
_DOCUMENT = re.compile(r'\b(?:baseline|upstream|plan|spec|review|digest|sha256)\b', re.I)
_REQUIRED = ('host', 'kind', 'path', 'state', 'verification', 'purpose', 'next_owner', 'cleanup_trigger')


def _time(value):
    try:
        return epoch_ms(value)
    except (ValueError, TypeError):
        return None


def _future(text):
    match = _FUTURE.search(text)
    if not match:
        return None
    tail = text[match.end():].strip()
    # An adverb before an unfinished auxiliary is not the action's predicate.
    if (re.search(r'\b(?:have|has|had|be|been|being)\b', tail, re.I) and
            re.fullmatch(r'(?:(?:' + _MODIFIER + r')\s*)+', tail, re.I)):
        return None
    if (re.fullmatch(_FLAT_MODIFIER, match['verb'], re.I) and
            (not tail or re.fullmatch(r'(?:(?:' + _MODIFIER + r')\s*)+', tail, re.I))):
        return None
    return match


def _clause_kind(text):
    if _LABEL.match(text) or (text.endswith(':') and _CONTEXT.search(text)):
        return 'context'
    future = _future(text)
    if _CONDITION.match(text) and not future:
        if ',' in text and _IMPERATIVE.match(text.split(',', 1)[1]):
            return 'statement'
        return 'condition'
    if future or _ASSERTION.search(text) or _COMMIT.search(text):
        return 'statement'
    return 'context' if _CONTEXT.search(text) else 'neutral'


def _logical_clauses(sentence):
    # Bind verbal evidence operators before deciding whether a line continues a plan.
    sentence = _FACT.sub(lambda m: re.sub(r'\s+', ' ', m[0]), sentence)
    clauses = []
    for text in (c.strip() for c in re.split(r';|\n', sentence) if c.strip()):
        if (clauses and re.search(r'\bcleanup[\W_]*$', clauses[-1], re.I) and
                re.match(r'(?:blocked|completed|deferred|retained)\b', text, re.I)):
            clauses[-1] += ' ' + text
            continue
        if clauses and not clauses[-1].endswith(':'):
            previous = clauses[-1]
            future = _future(previous)
            complete = bool(_COMMIT.search(previous) or _ASSERTION.search(previous) or future)
            fact = _ASSERTION.search(text) or _FACT.search(text)
            operand = (not fact and _COMMIT_LABEL.search(previous) and not _COMMIT.search(previous) and
                       (_COMMIT.search(text) or _clause_kind(text) == 'neutral'))
            continuation = _CONTEXT.search(previous) and _OPEN_TAIL.search(previous) and not complete
            auxiliary = (_CONTEXT.search(previous) and _AUXILIARY_HEAD.match(text) and
                         not (fact and complete))
            consequent = _CONDITION.match(previous) and (previous.endswith(',') or _future(text))
            future_object = future and _clause_kind(text) in ('neutral', 'statement') and not fact
            if operand or continuation or auxiliary or consequent or future_object:
                clauses[-1] += ' ' + text
                continue
        clauses.append(text)
    result = []
    for text in clauses:
        kind = _clause_kind(text)
        if kind == 'condition' and result and result[-1][1] == 'statement':
            text = result[-1][0] + ' ' + text
            result[-1] = (text, _clause_kind(text))
        else:
            result.append((text, kind))
    return result


def _clauses(text, *, literal_paths=False):
    lines = []; fence = None; quoted_paragraph = False
    for line in text.splitlines():
        marker = re.match(r'^\s*(`{3,}|~{3,})(.*)$', line)
        if fence:
            if (marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence)
                    and not marker[2].strip()):
                fence = None
            continue
        if not line.strip():
            quoted_paragraph = False
            lines.append('')
            continue
        if line.lstrip().startswith('>'):
            quoted_paragraph = True
        if quoted_paragraph:
            continue
        if marker:
            fence = marker[1]
            lines.append('')
            continue
        lines.append(line)
    text = '\n'.join(lines)
    paths = {}
    def quoted(match):
        value = match[0]
        if value.startswith('`') and _COMMIT.fullmatch(value[1:-1]):
            return value
        if (literal_paths and value.startswith('"') and re.match(r'\s*Moved\b', text, re.I)
                and re.search(r'\b(?:from|to)\s*$', text[:match.start()], re.I)):
            token = f'\0path{len(paths)}\0'
            paths[token] = value
            return token
        return ' '
    masked = re.sub(r'"[^"]*"|“[^”]*”|(?<!\w)\'[^\']*\'(?!\w)|‘[^’]*’|`[^`]*`', quoted, text)
    out = []
    for paragraph in re.split(r'\n\s*\n', masked):
        enclosing = ''
        for sentence in re.split(r'\.(?=\s|$)', paragraph):
            context = ''
            clauses = _logical_clauses(sentence)
            for i, (clause, kind) in enumerate(clauses):
                if kind == 'context' and (clause.endswith(':') or _LABEL.match(clause)):
                    enclosing += ' ' + clause
                following = clauses[i + 1] if i + 1 < len(clauses) else ('', 'neutral')
                affirmation = clause + ' ' + enclosing + ' ' + context
                if following[1] == 'condition':
                    affirmation += ' ' + following[0]
                if re.match(r'\s*cleanup[\W_]+(?:blocked|deferred|retained)\b', clause, re.I):
                    affirmation = re.sub(r'\buntil\b', ' ', affirmation, flags=re.I)
                # Project prefixes inside task IDs are data, not condition words.
                predicate = re.sub(r'(?<![\w-])' + _ID + r'\b', ' ', affirmation, flags=re.I)
                if '?' not in clause and not _NONAFFIRMATIVE.search(predicate):
                    for token, value in paths.items():
                        clause = clause.replace(token, value)
                    out.append(clause)
                # A completed assertion consumes fragment context; paragraph labels keep theirs.
                if kind == 'statement':
                    context = ''
                elif kind in ('context', 'condition'):
                    context += ' ' + clause
    return out


def _release(record):
    purpose = record.get('purpose', '')
    clauses = _clauses(purpose, literal_paths=True)
    head = clauses[0] if clauses else ''
    affirmative = re.sub(r'(?<![\w-])' + _ID + r'\b', ' ', ' ; '.join(_clauses(purpose)), flags=re.I)
    transfer = re.match(r'Transferred\s+to\s+(' + _ID + r')\b', head, re.I)
    alias = bool(re.search(r'\b(?:verified\s+)?alias replacement\b', affirmative, re.I))
    disposal = bool(re.search(r'\b(?:removed|deleted|discarded)\b', affirmative, re.I))
    move = re.match(r'Moved\s+(?:from\s+"[^"]+"\s+)?to\s+"([^"]+)"', head, re.I)
    attach = re.match(r'Attached\s+(?:to\s+(' + _ID + r')\s+as\s+(\S+)|under\s+(\S+))', head, re.I)
    kinds = [('transfer', transfer.group(1) if transfer else None)] if transfer else []
    if alias:
        kinds.append(('alias', None))
    if disposal:
        kinds.append(('disposal', None))
    if move:
        kinds.append(('move', move.group(1)))
    # A separate report attached alongside disposal does not attach the worktree itself.
    if attach and not disposal:
        kinds.append(('attachment', attach.group(1) or attach.group(3)))
    if len(kinds) > 1:
        return 'unknown', None, ['conflicting_release']
    return (*kinds[0], []) if kinds else ('unknown', None, [])


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


def _json_constant(value):
    raise ValueError('non-JSON constant: ' + value)


def _v1_fields(r):
    """Frozen retention-1 field variants; payload/owner inspection stays separate."""
    errors = []
    allowed = set(_REQUIRED) | {'version'}
    path_pattern = r'(?:/|\$WORK_ROOT/)[^\x00\r\n]+'
    if r.get('state') == 'released':
        path_pattern = r'(?:\.worktrees/|/|\$WORK_ROOT/)[^\x00\r\n]+'
    else:
        if r.get('next_owner') == 'user':
            allowed.add('handoff')
        if r.get('verification') == 'unknown':
            allowed.add('verification_action')
        if r.get('kind') == 'worktree':
            path_pattern = r'(?:\.worktrees/|/)[^\x00\r\n]+'
        elif r.get('kind') in ('scratch', 'evidence'):
            allowed.update(('sha256', 'manifest'))
            if r.get('kind') == 'scratch' and 'manifest' not in r:
                errors.append('missing_manifest')
            if 'sha256' not in r:
                errors.append('missing_sha256')
            if r.get('verification') == 'verified' and (
                    not isinstance(r.get('sha256'), str) or not re.fullmatch('[0-9a-f]{64}', r['sha256'])):
                errors.append('invalid_v1_sha256')
            if 'manifest' in r and not (r.get('verification') == 'unknown' and r['manifest'] is None):
                if not isinstance(r['manifest'], str) or not re.fullmatch(r'(?:/|\$WORK_ROOT/)[^\x00\r\n]+', r['manifest']):
                    errors.append('invalid_v1_manifest')
    if isinstance(r.get('next_owner'), str) and re.search(r'\s', r['next_owner']):
        errors.append('invalid_next_owner')
    if set(r) - allowed:
        errors.append('unexpected_v1_fields')
    if not isinstance(r.get('path'), str) or not re.fullmatch(path_pattern, r['path']):
        errors.append('invalid_v1_path')
    if isinstance(r.get('cleanup_trigger'), str) and re.search(r'[\x00\r\n]', r['cleanup_trigger']):
        errors.append('invalid_cleanup_trigger')
    return errors


def _retained_note(text, meta):
    raw = text[len('retained: '):]
    item = dict(meta, record=None, raw=raw, valid=False, errors=[], release_kind=None, target=None, format='unknown')
    try:
        r = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_json_constant)
    except (ValueError, RecursionError):
        item['errors'].append('malformed_json')
        return item
    if not isinstance(r, dict):
        item['errors'].append('record_not_object')
        return item
    # Raw JSON preserves unsupported nested values without recursive output copies.
    item['nested_fields'] = [key for key, value in r.items() if isinstance(value, (dict, list))]
    item['record'] = {key: value for key, value in r.items() if key not in item['nested_fields']}
    errors = item['errors']
    if 'version' not in r:
        item['format'] = 'historical-unversioned'
    elif type(r['version']) is not int or r['version'] != 1:
        item['format'] = 'unsupported-version'
        errors.append('unsupported_retention_version')
        return item
    else:
        item['format'] = 'retention-1'
        errors.extend(_v1_fields(r))
    for field in _REQUIRED:
        if not isinstance(r.get(field), str) or not r[field].strip():
            errors.append('invalid_' + field)
    if r.get('kind') not in ('worktree', 'scratch', 'evidence'):
        errors.append('invalid_kind')
    if r.get('state') not in ('kept', 'released'):
        errors.append('invalid_state')
    if r.get('verification') not in ('verified', 'unknown'):
        errors.append('invalid_verification')
    if r.get('state') == 'released':
        if r.get('verification') != 'verified' or r.get('next_owner') != 'none' or r.get('cleanup_trigger') != 'none':
            errors.append('invalid_release')
        if isinstance(r.get('purpose'), str):
            item['release_kind'], item['target'], release_errors = _release(r)
            errors.extend(release_errors)
    else:
        owner = r.get('next_owner', '')
        valid_owner = isinstance(owner, str) and bool(re.fullmatch('task:' + _ID, owner))
        if isinstance(owner, str) and owner.startswith('session:'):
            try:
                valid_owner = normalize_session(owner[8:], None) == owner[8:]
            except ValueError:
                valid_owner = False
        if owner == 'user':
            valid_owner = isinstance(r.get('handoff'), str) and bool(r['handoff'].strip())
        if not valid_owner:
            errors.append('invalid_next_owner')
        if r.get('cleanup_trigger') == 'none':
            errors.append('invalid_cleanup_trigger')
        if r.get('verification') == 'unknown':
            if not isinstance(r.get('verification_action'), str) or not r['verification_action'].strip():
                errors.append('missing_verification_action')
            if r.get('kind') in ('scratch', 'evidence') and r.get('sha256') is not None:
                errors.append('unknown_hash_must_be_null')
        elif r.get('kind') in ('scratch', 'evidence'):
            if not isinstance(r.get('sha256'), str) or not re.fullmatch(r'[0-9a-fA-F]{64}', r['sha256']):
                errors.append('invalid_sha256')
            if (r.get('kind') == 'scratch' or 'manifest' in r) and (
                    not isinstance(r.get('manifest'), str) or not r['manifest'].strip()):
                errors.append('invalid_manifest')
    item['valid'] = not errors
    return item


def _commits(text, meta):
    out = []
    for clause in _clauses(text):
        if _DOCUMENT.search(clause):
            continue
        integration = bool(re.search(r'\b(?:landed|merged|integrated|fast-forwarded)\b', clause, re.I))
        kind = 'integration' if integration else (
            'implementation' if re.search(r'\b(?:implementation commit|implemented at)\b', clause, re.I)
            else 'reference')
        target = re.search(r'\b(?:into|on)\s+([^\s(),;]+)', clause, re.I) if integration else None
        spans = list(_SPAN.finditer(clause))
        covered = set()
        for span in spans:
            out.append(dict(meta, kind=kind, sha=span[2].lower(), target_ref=target[1] if target else None,
                            range_start=span[1].lower(), range_end=span[2].lower(), context=clause))
            covered.update(range(span.start(), span.end()))
        for match in _COMMIT.finditer(clause):
            if match.start() not in covered:
                out.append(dict(meta, kind=kind, sha=match[1].lower(), target_ref=target[1] if target else None,
                                range_start=None, range_end=None, context=clause))
        if integration and target and not spans and not _COMMIT.search(clause):
            out.append(dict(meta, kind=kind, sha=None, target_ref=target[1], range_start=None,
                            range_end=None, context=clause))
    return out


def parse_notes(task: dict) -> dict:
    """Keep note order/identity; proposed commits need local verification by the collector."""
    out = {key: [] for key in ('retained', 'cleanup', 'commits', 'notes', 'checkpoints')}
    for i, note in enumerate(task.get('notes') or []):
        text = note['text']
        meta = {'source': f"task:{task['id']}:note:{i}", 'at_ms': _time(note.get('at'))}
        out['notes'].append(dict(note, **meta))
        if text.startswith('retention operation: '):
            out.setdefault('operations', []).append(_retained.parse(
                text[len('retention operation: '):], 'OperationNote', meta))
            continue
        if text.startswith('retention checkpoint:'):
            raw = text[len('retention checkpoint:'):].lstrip()
            if raw.startswith('{'):
                out['checkpoints'].append(_retained.parse(raw, 'CheckpointNote', dict(meta, text=text,
                    harness_session=note.get('harness_session'),
                    harness_session_source=note.get('harness_session_source'))))
                continue
            out['checkpoints'].append(dict(meta, text=text,
                harness_session=note.get('harness_session'),
                harness_session_source=note.get('harness_session_source')))
            continue
        if text.startswith('retained: '):
            item = _retained_note(text, meta)
            out['retained'].append(item)
            r = item['record']
            if item['valid'] and r.get('state') == 'released' and isinstance(r.get('purpose'), str):
                out['commits'].extend(_commits(r['purpose'], meta))
            continue
        clauses = _clauses(text)
        completed = False
        for clause in clauses:
            match = re.match(r'cleanup[\W_]+(blocked|completed|deferred|retained)\b', clause, re.I)
            if match:
                kind = match[1].lower()
                out['cleanup'].append(dict(meta, kind=kind, text=text))
                completed |= kind == 'completed'
        if completed and any(re.search(r'\b(?:prior\s+)?(?:sandbox\s+)?blocker\s+(?:is\s+)?(?:cleared|lifted)\b', c, re.I)
                             for c in clauses):
            out['cleanup'].append(dict(meta, kind='blocker_resolved', text=text))
        out['commits'].extend(_commits(text, meta))
    return out
