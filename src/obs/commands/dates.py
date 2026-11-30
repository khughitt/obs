"""Date arguments: calendar dates and ages, and the millisecond bounds they give."""

import datetime
import re

__all__ = ["when", "since_ms", "until_ms"]


def when(text: str) -> datetime.date:
    """A calendar date (YYYY-MM-DD), or a count of days/weeks back from today."""
    try:
        return datetime.date.fromisoformat(text)
    except ValueError:
        pass
    match = re.fullmatch(r"(\d+)([dw])", text)
    if not match:
        raise ValueError(f"{text!r} is not a date (YYYY-MM-DD) or an age (<n>d, <n>w)")
    count, unit = int(match.group(1)), match.group(2)
    return datetime.date.today() - datetime.timedelta(days=count * (7 if unit == "w" else 1))


def since_ms(day: datetime.date) -> int:
    """Midnight UTC of `day`, in milliseconds."""
    midnight = datetime.datetime.combine(day, datetime.time.min, tzinfo=datetime.timezone.utc)
    return int(midnight.timestamp() * 1000)


def until_ms(day: datetime.date) -> int:
    """The exclusive end of `day`: midnight UTC of the next day, in milliseconds."""
    return since_ms(day + datetime.timedelta(days=1))
