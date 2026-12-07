"""Published reader roles are policy over normalized origin evidence."""

from obs.harness import stores
from obs.session_logs import _place

_TYPED = frozenset({'command_name', 'bash_input'})
_LOCAL_OUTPUT = frozenset({'local_command_stdout', 'local_command_stderr', 'bash_stdout', 'bash_stderr'})


def published(record: dict, header: dict) -> tuple[str, str]:
    if record['harness'] not in stores.READER_HARNESSES:
        raise ValueError(_place.refusal(record['harness']))
    role, rule = record['role'], record['rule']
    origin = record.get('origin')
    if origin is None or role in {'assistant', 'tool_call', 'tool_output', 'metadata'} or rule == 'kind':
        return role, rule
    if rule == 'origin' and 'prompt' not in record['flags']:
        return role, rule
    # Attachments, agent messages and system local commands already have structural roles.
    if rule not in {'origin', 'conflict', 'prefix_rule', 'local_command'} and 'prompt' not in record['flags']:
        return role, rule
    starts = {marker['name'] for marker in origin['markers'] if marker['lead'] == 'start'}
    injected = starts - {'pasted_content', 'interrupt', 'agents_md'}
    # OBS preserves each reader's published authorship policy over normalized evidence.
    if record['harness'] == 'codex':
        if injected or 'agents_md' in starts or origin['unrecognized_tag']['lead']:
            return 'injected', 'prefix_rule'
        return ('dispatch' if header.get('child') else 'human'), 'prefix_rule'
    native = origin['native_kind']
    flags = set(origin['flags'])
    if 'interrupt' in starts:
        return 'injected', 'structure'
    if native == 'human' and not flags & {'meta', 'compaction_summary'}:
        result = 'human', 'origin'
    elif native is not None and native != 'human':
        result = 'injected', 'origin'
    elif flags & {'meta', 'compaction_summary'}:
        result = 'injected', 'structure'
    elif starts & _TYPED:
        result = 'human', 'local_command'
    elif starts & _LOCAL_OUTPUT:
        result = 'injected', 'local_command'
    elif injected or origin['unrecognized_tag']['lead']:
        result = 'injected', 'prefix_rule'
    else:
        result = 'human', 'prefix_rule'
    if result[0] == 'human' and (header.get('subagent') or record.get('dispatch')):
        return 'dispatch', 'structure'
    return result
