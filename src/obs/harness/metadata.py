"""Checked decoder declarations for each indexed harness."""

import json
from pathlib import Path

from obs import decoder
from obs.decoder.index import origin_kinds
from obs.harness import stores, usage


def _decoded(harness, source):
    index = source['index']
    result = {'fields': source['fields'], **{key: index[key] for key in
              ('watched', 'applied', 'tool_kinds', 'features')}, 'absent': index.get('absent', {})}
    for key in ('fields', 'watched', 'applied', 'tool_kinds', 'features', 'absent'):
        if not isinstance(result[key], dict):
            raise ValueError(f'{harness} declaration {key} must be an object')
    for key in ('native_skill_events', 'question_option_labels'):
        if type(result['features'][key]) is not bool:
            raise ValueError(f'{harness} feature {key} must be boolean')
    if not all(isinstance(name, str) and isinstance(kind, str)
               for name, kind in result['tool_kinds'].items()):
        raise ValueError(f'{harness} tool kinds must map names to normalized kinds')
    if not all(isinstance(name, str) and isinstance(reason, str)
               for name, reason in result['absent'].items()):
        raise ValueError(f'{harness} absent fields must map names to reasons')
    if 'stateful_execution' in result['features']:
        if type(result['features']['stateful_execution']) is not bool:
            raise ValueError(f'{harness} stateful_execution feature must be boolean')
        if result['features']['stateful_execution']:
            origins = index.get('execution_origin_tools')
            if (not isinstance(origins, list)
                    or not all(isinstance(name, str) and name for name in origins)
                    or len(set(origins)) != len(origins)):
                raise ValueError(f'{harness} execution_origin_tools must be a list of unique names')
            result['execution_origin_tools'] = origins
    if 'origin_kinds' in index:
        result['origin_kinds'] = origin_kinds(index['origin_kinds'])
    if harness == 'pi':
        fields = dict(result['fields'])
        if not result['tool_kinds']:
            fields.setdefault('calls[].prompt', {'coverage_keys': [], 'provenance': []})
        for name in usage.PI_TOTALS:
            field = 'response.usage.' + name
            fields[field] = {**fields[field], 'coverage_keys': ['applied:usage/input:' + name]}
        result['fields'] = fields
        result['applied'] = {**result['applied'], 'usage': [*result['applied']['usage'], *usage.PI_TOTALS]}
    dispatch_availability({harness: result})
    return result


def declarations(env: dict, checkout: Path) -> dict:
    return _declarations(decoder.capabilities(env, checkout))


def cached_declarations(checkout: Path, revision: str) -> dict:
    """Load checked capability declarations without opening a decoder process."""
    root = checkout / ".cache" / "harness-evidence" / revision / "harness_evidence"
    try:
        if (root / "REVISION").read_text().strip() != revision:
            raise ValueError("cached declaration revision mismatch")
        view = json.loads((root / "capabilities.json").read_text())
        return _declarations(view)
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise ValueError("pinned decoder declarations unavailable; run just setup") from error


def _declarations(view):
    checked = {harness: _decoded(harness, view['harnesses'][harness]) for harness in stores.HARNESSES}
    return checked


def dispatch_availability(declarations):
    """Known dispatch-prompt availability; malformed provenance is never absence."""
    available = {}
    for harness, declaration in declarations.items():
        fields = declaration.get('fields') if isinstance(declaration, dict) else None
        field = fields.get('calls[].prompt') if isinstance(fields, dict) else None
        if not isinstance(field, dict):
            raise ValueError(f'{harness} calls[].prompt field declaration must be an object')
        provenance = field.get('provenance')
        if not isinstance(provenance, list) or not all(isinstance(path, str) for path in provenance):
            raise ValueError(f'{harness} calls[].prompt provenance must be a list of strings')
        # OBS measures Claude dispatch rows only; Codex prompt facts feed candidates.
        available[harness] = harness != 'codex' and bool(provenance)
    return available
