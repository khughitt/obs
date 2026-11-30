"""The optional quiet-hours configuration ops/obs-index reads, and waits with it removed."""

import datetime as dt
from pathlib import Path
import tomllib
import zoneinfo

__all__ = ["quiet_config", "quiet_seconds", "awake"]


def quiet_config(env):
    """Read the same optional quiet-hours configuration as ops/obs-index."""
    if env.get('XDG_CONFIG_HOME'):
        path = Path(env['XDG_CONFIG_HOME']) / 'ops' / 'obs.toml'
    elif env.get('HOME'):
        path = Path(env['HOME']) / '.config' / 'ops' / 'obs.toml'
    else:
        return None
    if not path.is_file():
        return None
    data = tomllib.loads(path.read_text())
    if 'tz' not in data and 'quiet' not in data:
        return None
    windows = []
    for text in data.get('quiet', []):
        start, end = text.split('-')
        windows.append(tuple(int(h) * 60 + int(m)
                             for h, m in (start.split(':'), end.split(':'))))
    return zoneinfo.ZoneInfo(data['tz']), windows


# Ported from ops/obs-index; its intervals are seconds, indexed waits are milliseconds.
def quiet_seconds(t0, t1, quiet):
    """Seconds of [t0, t1] (unix) that fall inside the quiet windows, in the quiet tz.
    Walks the interval a day at a time so waits spanning nights are handled."""
    if quiet is None or t1 <= t0:
        return 0.0
    tz, windows = quiet
    total = 0.0
    start = dt.datetime.fromtimestamp(t0, tz)
    end = dt.datetime.fromtimestamp(t1, tz)
    day = start.replace(hour=0, minute=0, second=0, microsecond=0)
    while day <= end:
        for lo, hi in windows:
            spans = [(lo, hi)] if lo <= hi else [(lo, 24 * 60), (0, hi)]
            for a, b in spans:
                w0 = day + dt.timedelta(minutes=a)
                w1 = day + dt.timedelta(minutes=b)
                overlap = (min(end, w1) - max(start, w0)).total_seconds()
                if overlap > 0:
                    total += overlap
        day += dt.timedelta(days=1)
    return total


def awake(t0, t1, quiet):
    """The wait between t0 and t1 with quiet hours removed."""
    return max(0.0, (t1 - t0) - quiet_seconds(t0, t1, quiet))
