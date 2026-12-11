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

    def test_the_calibration_samples_are_read_once_per_statement(self):
        # The calibration population joins every windowed response to its deduplicated turn,
        # the costly read here: a view that names its samples twice, or a statement that
        # names the view twice, repeats it. The plan shows each such read as one search of
        # turns by response.
        for view in ('calibration','context_pieces','context','growth'):
            plan=[row[3] for row in self.conn.execute(f'EXPLAIN QUERY PLAN SELECT * FROM {view}')]
            with self.subTest(view=view):
                self.assertEqual(len([line for line in plan if 'turns_by_response' in line]),1,plan)


class Calibration(unittest.TestCase):
    """A calibration population is the samples with a holder still open at the selection's start, in
    the selected project and harness; the index answers many selections over one set of samples."""

    SAMPLES = [
        {"harness": "claude-code", "model": "m1", "bytes": 400, "tokens": 100, "holders": {("a", 50)}},
        {"harness": "claude-code", "model": "m2", "bytes": 90, "tokens": 30, "holders": [("a", 10), ("b", 60)]},
        {"harness": "codex", "model": "m1", "bytes": 50, "tokens": 10, "holders": {(None, 70), ("a", None)}},
        {"harness": "codex", "model": "m3", "bytes": 7, "tokens": 0, "holders": [("b", 20), ("b", 40)]},
        {"harness": "codex", "model": "m4", "bytes": 1, "tokens": 1, "holders": {("a", None)}},
    ]

    def ratios(self, descending=False, **selection):
        # Production holders are a set: the latest end must decide in whatever order they arrive.
        samples = [{**sample, "holders": sorted(sample["holders"], key=lambda holder: holder[1] or 0,
                                                reverse=descending)} for sample in self.SAMPLES]
        return context.calibration(context.calibration_index(samples), **selection)

    def test_selections_by_window_project_harness_and_unresolved_project(self):
        for selection, expected in (
                ({"since_ms": 0}, {"m1": 450 / 110, "m2": 3.0, "m3": None, "*": 547 / 140}),
                # A holder whose end is exactly the start still counts; one that ended before does not.
                ({"since_ms": 50}, {"m1": 450 / 110, "m2": 3.0, "*": 540 / 140}),
                ({"since_ms": 51}, {"m2": 3.0, "m1": 5.0, "*": 140 / 40}),
                ({"since_ms": 71}, {"*": None}),
                # A project counts its own holders only: sample two's holder in `a` ended at 10.
                ({"since_ms": 20, "project": "a"}, {"m1": 4.0, "*": 4.0}),
                ({"since_ms": 20, "project": "b"}, {"m2": 3.0, "m3": None, "*": 97 / 30}),
                # Of one sample's holders in a project, the latest end decides.
                ({"since_ms": 30, "project": "b"}, {"m2": 3.0, "m3": None, "*": 97 / 30}),
                ({"since_ms": 41, "project": "b"}, {"m2": 3.0, "*": 3.0}),
                ({"since_ms": 0, "project": "absent"}, {"*": None}),
                ({"since_ms": 0, "harness": "codex"}, {"m1": 5.0, "m3": None, "*": 57 / 10}),
                ({"since_ms": 0, "project": "a", "harness": "codex"}, {"*": None}),
                # Unresolved selects holders with no project and ignores any project named beside it.
                ({"since_ms": 0, "unresolved_project": True}, {"m1": 5.0, "*": 5.0}),
                ({"since_ms": 0, "unresolved_project": True, "project": "a"}, {"m1": 5.0, "*": 5.0}),
                ({"since_ms": 0, "unresolved_project": True, "harness": "claude-code"}, {"*": None})):
            for descending in (False, True):
                with self.subTest(selection=selection, descending=descending):
                    self.assertEqual(self.ratios(descending, **selection), expected)

    def test_models_keep_the_order_their_samples_arrive_in(self):
        self.assertEqual(list(self.ratios(since_ms=0)), ["m1", "m2", "m3", "*"])
        self.assertEqual(list(self.ratios(since_ms=0, project="b")), ["m2", "m3", "*"])

    def test_no_samples(self):
        self.assertEqual(context.calibration(context.calibration_index([]), since_ms=0), {"*": None})
