"""Dependencies of normalized token values on indexed effective usage inputs."""

# Pi supplies these totals as nullable normalized values without applied coverage keys.
PI_TOTALS = ("context_total", "uncached_total")

# Normalized OBS token columns and their decoded fields; counter names belong to HQ.
FIELDS = {'context_tokens': 'response.usage.context_total',
          'cached_tokens': 'response.usage.cache_read',
          'cache_write_tokens': 'response.usage.cache_write',
          'uncached_tokens': 'response.usage.uncached_total',
          'output_tokens': 'response.usage.output', 'thinking_tokens': 'response.usage.thinking'}


def presence(harness, counts, *, declarations):
    """True for complete, False for partial, None without a population, 'absent' if unrecorded.

    Application counts can exceed response rows; compare present with seen only.
    """
    if harness not in declarations:
        raise ValueError(f'unknown harness {harness!r}')
    dependencies = {}
    for column, field in FIELDS.items():
        keys = declarations[harness]['fields'][field]['coverage_keys']
        if not keys and field in declarations[harness].get('absent', {}):
            dependencies[column] = None
            continue
        if not keys or any(not key.startswith('applied:usage/input:') for key in keys):
            raise ValueError(f'{field} has no declared usage input coverage')
        dependencies[column] = tuple(key.split('/', 1)[1] for key in keys)
    result = {}
    for column, names in dependencies.items():
        if names is None:
            result[column] = 'absent'
            continue
        states = []
        for name in names:
            seen, present = counts.get(name, (0, 0))
            states.append(present == seen if seen > 0 else None)
        result[column] = False if False in states else None if None in states else True
    return result


def absent(declarations):
    """Each (harness, column) whose counter the harness declares it does not record."""
    return {(harness, column) for harness in declarations
            for column, state in presence(harness, {}, declarations=declarations).items()
            if state == 'absent'}
