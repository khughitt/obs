"""Local calendar windows shared by reports and dashboard snapshots."""

import datetime as dt
import os
import zoneinfo
from obs import quiet_hours


def zone(env):
    """ops/obs.toml `tz`, else $TZ, else the zone /etc/localtime names; never a silent UTC."""
    configured = quiet_hours.quiet_config(env)
    if configured is not None:
        return configured[0]
    if env.get("TZ"):
        return zoneinfo.ZoneInfo(env["TZ"].removeprefix(":"))
    target = os.path.realpath("/etc/localtime")
    if "zoneinfo/" not in target:
        raise ValueError("no time zone: set tz in ops/obs.toml or TZ")
    return zoneinfo.ZoneInfo(target.split("zoneinfo/", 1)[1])


def window(now_ms, days, tz):
    """The `days` calendar days ending today in `tz`, today so far included."""
    today = dt.datetime.fromtimestamp(now_ms / 1000, tz).date()
    first = today - dt.timedelta(days=days - 1)
    start = dt.datetime.combine(first, dt.time.min, tzinfo=tz)
    return {"days": days, "first_day": first.isoformat(), "today": today.isoformat(),
            "start_ms": int(start.timestamp() * 1000), "end_ms": now_ms}


def register_day(conn, tz):
    """obs_day(ms): the calendar day of an epoch-ms timestamp in `tz`, usable in GROUP BY."""
    def day(at_ms):
        if at_ms is None:
            return None
        return dt.datetime.fromtimestamp(at_ms / 1000, tz).date().isoformat()
    conn.create_function("obs_day", 1, day, deterministic=True)


def buckets(start_ms, end_ms, tz, bucket):
    """Calendar day/Monday-week bounds, marking every edge clipped by the window."""
    if bucket not in ('day', 'week'):
        raise ValueError(f'unknown bucket {bucket!r}')
    if start_ms > end_ms:
        return []
    first = dt.datetime.fromtimestamp(start_ms / 1000, tz).date()
    last = dt.datetime.fromtimestamp(end_ms / 1000, tz).date()
    width = 1 if bucket == 'day' else 7
    if bucket == 'week':
        first -= dt.timedelta(days=first.weekday())
    rows = []
    day = first
    while day <= last:
        after = day + dt.timedelta(days=width)
        left = int(dt.datetime.combine(day, dt.time.min, tzinfo=tz).timestamp() * 1000)
        right = int(dt.datetime.combine(after, dt.time.min, tzinfo=tz).timestamp() * 1000)
        rows.append({'day': day.isoformat(), 'start_ms': max(start_ms, left),
                     'end_ms': min(end_ms, right),
                     'partial': start_ms > left or end_ms < right})
        day = after
    return rows
