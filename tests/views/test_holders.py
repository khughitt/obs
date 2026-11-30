"""Holder ownership is stable across filtering and transcript expiry."""
import tempfile
import unittest
from pathlib import Path
from obs.views import calendar, holders
from support.dashboard_fixtures import NOW, TZ, add_file, add_session, add_turn, ms, open_fixture

class Holders(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.conn = open_fixture(Path(tmp.name)/'obs'); self.addCleanup(self.conn.close)
        for file_id, sid, project, hour in [(1,'later','b',10), (2,'earlier','a',9)]:
            add_file(self.conn, file_id, 'codex')
            add_session(self.conn, file_id,'codex',sid,project,
                        ms(2026,9,20,hour), ms(2026,9,20,12))
            add_turn(self.conn,file_id,'codex',sid,'copied',1,ms(2026,9,20,11))
        calendar.register_day(self.conn,TZ)

    def test_filter_cannot_reassign_copied_response(self):
        holders.prepare(self.conn,calendar.window(NOW,30,TZ))
        self.assertEqual(list(self.conn.execute('SELECT file_id,session_id FROM response_owner')),
                         [(2,'earlier')])
        rows = self.conn.execute('SELECT o.response_id FROM response_owner o JOIN sessions s '
            'ON s.file_id=o.file_id AND s.session_id=o.session_id WHERE s.project=?',('b',)).fetchall()
        self.assertEqual(rows,[])

    def test_missing_source_keeps_holder(self):
        self.conn.execute('UPDATE files SET missing_since_ms=1 WHERE file_id=2')
        holders.prepare(self.conn,calendar.window(NOW,30,TZ))
        self.assertEqual(list(self.conn.execute('SELECT file_id,session_id FROM response_owner')),
                         [(2,'earlier')])
