"""An observed claim must cover the introduction and the whole write."""

import unittest

from obs.collect._subjects import Unknown
from obs.collect._writers import Ownership


def event(at, kind="start", session="holder", task="demo"):
    return dict(task_id=task, at_ms=at, kind=kind, session_key=session)


class Workers(unittest.TestCase):
    def test_claim_and_eligibility(self):
        events = [event(1100), event(3000), event(5000, "park"), event(6000, "resume"),
                  event(9000, session="new"), event(11000, "close"), event(13000)]
        owners = Ownership(events, {"child": {"holder"}, "other": {"missing"}}, 20000)
        first = owners.scope("demo", 4000)
        self.assertEqual(first.start, 2000)
        self.assertTrue(owners.eligible(first, "child", 2000, 3999))
        self.assertTrue(owners.eligible(first, "holder", 2000, 3999))
        for worker, start, end in [("other", 2000, 2100), ("unknown", 2000, 2200),
                                   ("holder", 1900, 3000), ("holder", 3000, 4000)]:
            self.assertFalse(owners.eligible(first, worker, start, end))
        for limit in (1000, 5000, 6000, 9000, 12000):
            with self.assertRaises(Unknown):
                owners.scope("demo", limit)
        self.assertEqual(owners.scope("demo", 8000).start, 7000)
        self.assertEqual(owners.scope("demo", 10000).holder, "new")
        self.assertEqual(owners.scope("demo", 16000).start, 14000)

    def test_lifecycle_ties(self):
        for close in ("park", "close"):
            with self.subTest(close=close):
                owners = Ownership([event(1000), event(1000, close)], {}, 6000)
                with self.assertRaisesRegex(Unknown, "incomplete"):
                    owners.scope("demo", 5000)
        owners = Ownership([event(1000), event(1000), event(3000)], {}, 6000)
        self.assertEqual(owners.scope("demo", 5000).start, 2000)

    def test_ambiguous_links_and_intervening_hold(self):
        events = [event(1000), event(2500, task="other"), event(2700, "close", task="other")]
        for parents in [{"child": {"holder", "rival"}}, {"child": {"holder"}, "holder": {"child"}}]:
            owners = Ownership(events, parents, 6000)
            self.assertFalse(owners.eligible(owners.scope("demo", 5000), "child", 3000, 3500))
        owners = Ownership(events, {"child": {"holder"}}, 6000)
        self.assertFalse(owners.eligible(owners.scope("demo", 5000), "child", 2000, 3500))
        with self.assertRaises(Unknown):
            Ownership([event(1000, session=None)], {}, 6000).scope("demo", 5000)


class Placements(unittest.TestCase):
    def test_worktree_digest_and_siblings(self):
        import hashlib
        import tempfile
        from pathlib import Path
        from obs.index import db
        from obs.collect._writers import Index
        from obs.collect._subjects import Target
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            storage = root / "work"
            storage.mkdir()
            (root / ".worktrees").symlink_to(storage)
            checkout = storage / "deleted"
            conn = db.open_index(root / "index")
            try:
                conn.execute("INSERT INTO files(file_id,harness,path,inode,size,mtime_ms,indexed_at_ms) "
                             "VALUES(1,'codex','fake',1,1,0,0)")
                for i, path in enumerate([root / ".worktrees/deleted/code", checkout / "sibling"]):
                    conn.execute("INSERT INTO file_writes VALUES (1,'codex','holder','exec-x',?,3000,?,'ok')",
                                 (i, str(path)))
                owners = Ownership([event(1000, session="codex:holder")], {}, 8000)
                digest = hashlib.sha256(str(checkout).encode()).hexdigest()
                index = Index(conn, {}, owners)
                args = ("demo", root, (Target("code", "f"*64, 5000),))
                subjects = index.select(*args, digest, [checkout])
                self.assertEqual(len(subjects[0].writes), 1)
                self.assertEqual(len(index.group(subjects[0].writes[0])), 2)
                with self.assertRaises(Unknown):
                    index.select(*args, "0"*64, [checkout])
            finally:
                conn.close()
