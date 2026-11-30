"""Compact the adapters' recorded-activity clock without reordering its ticks."""


def tick(state: dict, session_id: str, at_ms: int, offset: int) -> dict | None:
    clock = state.setdefault('activity_runs', {}).setdefault(session_id, {})
    last = clock.get('at_ms')
    run = clock.get('run')
    row = None
    if last is not None:
        gap = at_ms - last
        if 0 < gap < 600000:
            if run is None:
                run = {'table': 'activity_intervals', 'session_id': session_id,
                       'start_offset': clock['offset'], 'start_ms': last}
            run.update(end_offset=offset, end_ms=at_ms)
            row = dict(run)
        elif gap == 0:
            if run is not None:
                run['end_offset'] = offset
                row = dict(run)
        else:
            run = None
    clock.update(at_ms=at_ms, offset=offset, run=run)
    return row
