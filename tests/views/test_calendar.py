"""Calendar buckets preserve local dates and label every clipped edge."""
import datetime as dt
import unittest
from zoneinfo import ZoneInfo
from obs.views import calendar

TZ = ZoneInfo('America/New_York')

def ms(text):
    return int(dt.datetime.fromisoformat(text).timestamp() * 1000)

class Calendar(unittest.TestCase):
    def test_both_clipped_edges_partial(self):
        rows = calendar.buckets(ms('2026-11-02T00:00:00+00:00'),
                                ms('2026-11-03T12:00:00-05:00'), TZ, 'day')
        self.assertEqual([(r['day'], r['partial']) for r in rows],
                         [('2026-11-01', True), ('2026-11-02', False), ('2026-11-03', True)])
        self.assertEqual(rows[0]['start_ms'], ms('2026-11-02T00:00:00+00:00'))
        self.assertEqual(rows[-1]['end_ms'], ms('2026-11-03T12:00:00-05:00'))

    def test_dst_calendar_days(self):
        rows = calendar.buckets(ms('2026-11-01T00:00:00-04:00'),
                                ms('2026-11-02T12:00:00-05:00'), TZ, 'day')
        self.assertEqual(rows[0]['end_ms'] - rows[0]['start_ms'], 25 * 3600_000)
        self.assertFalse(rows[0]['partial'])
        spring = calendar.buckets(ms('2026-03-08T00:00:00-05:00'),
                                  ms('2026-03-09T00:00:00-04:00'), TZ, 'day')
        self.assertEqual(spring[0]['end_ms'] - spring[0]['start_ms'], 23 * 3600_000)

    def test_monday_week_clipping(self):
        rows = calendar.buckets(ms('2026-11-04T00:00:00-05:00'),
                                ms('2026-11-17T12:00:00-05:00'), TZ, 'week')
        self.assertEqual([(r['day'], r['partial']) for r in rows],
                         [('2026-11-02', True), ('2026-11-09', False), ('2026-11-16', True)])

    def test_unknown_bucket_fails_explicitly(self):
        with self.assertRaisesRegex(ValueError, 'bucket'):
            calendar.buckets(1, 2, TZ, 'month')
