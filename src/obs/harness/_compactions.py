"""Classify owned compaction events with evidence from the same file and session."""


def event(session_id, offset, event_id, at_ms, pressure=False):
    return {'table':'compaction_events', 'session_id':session_id, 'record_offset':offset,
            'event_id':event_id, 'at_ms':at_ms,
            'class':'pressure_inferred' if pressure else 'unknown'}


def idle_gap(previous_ms, compact_ms, next_ms):
    return (previous_ms is not None and next_ms is not None
            and previous_ms <= compact_ms <= next_ms and next_ms - previous_ms >= 30 * 60 * 1000)


def pressure(used, window):
    """Context pressure: at least 60 % of an integer window in use (native Codex rule)."""
    return type(used) is int and type(window) is int and window > 0 and used * 5 >= window * 3
