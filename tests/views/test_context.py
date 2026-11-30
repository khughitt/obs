"""Per-session composition reuses first-sequence context and calibrated pieces."""
from support.harness_metadata import DECLARATIONS
import tempfile
import unittest
from pathlib import Path
from obs.views import apply, context
from support.dashboard_fixtures import add_file, add_session, add_turn, open_fixture

class Composition(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.conn=open_fixture(Path(tmp.name)/'obs');self.addCleanup(self.conn.close)
        c=self.conn
        add_file(c,1,'claude-code')
        add_session(c,1,'claude-code','s','demo',0,2000)
        add_turn(c,1,'claude-code','s','first-seq',1,1500,context=100,output=10)
        add_turn(c,1,'claude-code','s','first-time',2,1000,context=999,output=0)
        c.execute('UPDATE turns SET output_text_bytes=40,prompt_bytes=40 WHERE seq=1')
        for offset in (0,1):
            c.execute("INSERT INTO injections VALUES (1,'claude-code','s',?,0,'first-seq',900,'instructions','/i',400,NULL)",(offset,))
        c.execute("INSERT INTO context_files VALUES ('claude-code','demo','project','/i',800,1,'')")
        apply.apply_views(c, declarations=DECLARATIONS)

    def pieces(self):
        return {r['piece']:r for r in context.sessions(self.conn,[(1,'claude-code','s')])}

    def test_calibrated_pieces_and_negative_remainder(self):
        rows=self.pieces()
        self.assertEqual(rows['/i']['bytes'],800)
        self.assertEqual(rows['/i']['estimated_tokens'],200)
        self.assertEqual(rows['prompt']['estimated_tokens'],10)
        self.assertEqual(rows['*']['context_tokens'],100)
        self.assertEqual(rows['*']['attributed_tokens'],210)
        self.assertEqual(rows['*']['unattributed_tokens'],-110)
        self.assertEqual(rows['*']['ratio_source'],'model')
        self.assertEqual(rows['/i']['scope'],'project')

    def test_scope_ambiguity_does_not_multiply_bytes(self):
        self.conn.execute("INSERT INTO context_files VALUES ('claude-code','','global','/i',800,1,'other')")
        rows=self.pieces()
        self.assertEqual(rows['/i']['scope'],'ambiguous')
        self.assertEqual(rows['/i']['estimated_tokens'],200)
        self.assertEqual(rows['*']['attributed_tokens'],210)

    def test_default_calibration_and_unclassified_source(self):
        self.conn.execute('UPDATE turns SET output_text_bytes=0')
        self.conn.execute('DELETE FROM context_files')
        rows=self.pieces()
        self.assertEqual(rows['*']['ratio_source'],'default')
        self.assertEqual(rows['/i']['estimated_tokens'],200)
        self.assertIsNone(rows['/i']['scope'])
        self.assertEqual(rows['/i']['flag'],'not_in_sweep')

    def test_all_model_calibration_fallback(self):
        self.conn.execute("UPDATE turns SET model='unmeasured',output_text_bytes=0 WHERE seq=1")
        self.conn.execute('UPDATE turns SET output_text_bytes=20,output_tokens=10 WHERE seq=2')
        rows=self.pieces()
        self.assertEqual(rows['*']['ratio_source'],'all')
        self.assertEqual(rows['/i']['estimated_tokens'],400)

    def test_unrequested_holder_is_not_returned(self):
        self.assertEqual(context.sessions(self.conn,[]),[])

    def test_sweep_diagnostics_include_unloaded_and_later_unswept_sources(self):
        c=self.conn
        for source in ('/never','/later'):
            c.execute("INSERT INTO context_files VALUES ('claude-code','demo','project',?,100,1,'')",(source,))
        for offset,source in [(2,'/later'),(3,'/outside-later')]:
            c.execute("INSERT INTO injections VALUES (1,'claude-code','s',?,0,'first-time',1000,'instructions',?,100,NULL)",(offset,source))
        rows=self.pieces()
        self.assertEqual(rows['/never']['flag'],'not_seen_loading')
        self.assertIsNone(rows['/never']['estimated_tokens'])
        self.assertNotIn('/later',rows)
        self.assertEqual(rows['/outside-later']['flag'],'not_in_sweep')
        self.assertIsNone(rows['/outside-later']['estimated_tokens'])
