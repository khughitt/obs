"""UTC days, close windows and timestamps as text, shared by the close reports."""

import datetime


def utc_day(at_ms: int) -> datetime.date:
    return datetime.datetime.fromtimestamp(at_ms / 1000, tz=datetime.timezone.utc).date()


def iso_utc(at_ms: int) -> str:
    return datetime.datetime.fromtimestamp(at_ms / 1000, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def within(at_ms: int, since_ms: int | None, until_ms: int | None) -> bool:
    return (since_ms is None or at_ms >= since_ms) and (until_ms is None or at_ms < until_ms)


def days(since_ms: int | None, until_ms: int | None) -> dict:
    """The first and last UTC day a window includes; null where it is open."""
    return {"since": utc_day(since_ms).isoformat() if since_ms is not None else None,
            "until": utc_day(until_ms - 1).isoformat() if until_ms is not None else None}
