"""Verify both ends of the covered delta and follow introductions through merges."""

import hashlib
import os
from pathlib import Path
import tempfile
import unittest

from support.git_fixture import GitFixture
from obs.collect import _subjects as subjects


def at(n):
    return f"{1700000000+n} +0000"


class Subjects(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.git = GitFixture(self.root)
        self.write("code", "old")
        self.base = self.git.commit("base", at(1))
        self.repo = subjects.Repository(self.root, "detached")

    def write(self, path, text):
        path = self.root / path
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(text)

    def resolve(self, tip, base=None, tree=None):
        comparison = dict(status="pinned", base=base or self.base, commit=tip,
                          checkout_sha256=hashlib.sha256(str(self.root).encode()).hexdigest())
        return self.repo.implementation({"tree": tree or self.git.run("rev-parse", tip+"^{tree}").strip()},
                                        comparison, 1800000000000)

    def merge(self, first, second, n):
        env = {**self.git.env, "GIT_AUTHOR_DATE": at(n), "GIT_COMMITTER_DATE": at(n)}
        return self.git.run("commit-tree", "HEAD^{tree}", "-p", first, "-p", second, "-m", "merge", env=env).strip()

    def test_moved_main(self):
        self.git.run("switch", "-qc", "topic")
        self.write("code", "task")
        task = self.git.commit("task", at(3))
        self.git.run("switch", "-q", "main")
        self.write("other", "new base")
        base = self.git.commit("new base", at(5))
        self.write("code", "task")
        same = self.git.commit("same", at(6))
        self.git.run("branch", "-D", "topic")
        for first, second in [(task, base), (base, task)]:
            change, = self.resolve(self.merge(first, second, 8), base)
            self.assertEqual((change.path, change.cutoff), ("code", 1700000003000))
            self.assertEqual(change.base, b"old")
        with self.assertRaisesRegex(subjects.Unknown, "incomplete"):
            self.resolve(self.merge(task, same, 8), base)
        with self.assertRaisesRegex(subjects.Unknown, "incomplete"):
            self.resolve(self.merge(task, base, 2), base)
        self.write("code", "resolution")
        self.git.commit("resolved", at(7))
        change, = self.resolve(self.merge(task, base, 8), base)
        self.assertEqual(change.cutoff, 1700000008000)

    def test_exclusions_before_both_diffs(self):
        for name in ("tasks/x", "docs/plans/x", "docs/specs/x"):
            self.write(name, "uncovered")
        base = self.git.commit("records", at(2))
        for name in ("tasks/x", "docs/plans/x", "docs/specs/x"):
            (self.root / name).unlink()
        empty = self.git.commit("drop", at(3))
        self.write("docs/guide", "covered")
        tip = self.git.commit("handbook", at(4))
        for layout in ("linked", "detached"):
            self.repo = subjects.Repository(self.root, layout)
            with self.assertRaisesRegex(subjects.Unknown, "unsupported"):
                self.resolve(tip, base)
        self.repo = subjects.Repository(self.root, None)
        with self.assertRaisesRegex(subjects.Unknown, "incomplete"):
            self.resolve(tip, base)
        self.repo = subjects.Repository(self.root, "in-tree")
        self.assertEqual([t.path for t in self.resolve(tip, base)], ["docs/guide"])
        with self.assertRaisesRegex(subjects.Unknown, "unsupported"):
            self.resolve(empty, base)
        self.write("docs/specs/hidden", "edited")
        extra = self.git.commit("edit excluded", at(5))
        tree = self.git.run("rev-parse", tip+"^{tree}").strip()
        self.assertEqual(self.resolve(extra, base, tree)[0].cutoff, 1700000004000)

    def test_regular_files_only(self):
        for i in range(64):
            self.write(str(i), str(i))
        tip = self.git.commit("64", at(2))
        self.assertEqual(len(self.resolve(tip)), 64)
        self.write("65", "65")
        with self.assertRaisesRegex(subjects.Unknown, "incomplete"):
            self.resolve(self.git.commit("65", at(3)))
        os.chmod(self.root / "code", 0o755)
        with self.assertRaisesRegex(subjects.Unknown, "unsupported"):
            self.resolve(self.git.commit("mode", at(4)), tip)
        (self.root / "link").symlink_to("code")
        with self.assertRaisesRegex(subjects.Unknown, "unsupported"):
            self.resolve(self.git.commit("link", at(5)), tip)
        with self.assertRaisesRegex(subjects.Unknown, "incomplete"):
            self.resolve(tip, tree="f" * 40)

    def test_pinned_document(self):
        ref = dict(commit=self.base, path="code", blob=self.git.run("rev-parse", "HEAD:code").strip(),
                   sha256=hashlib.sha256(b"old").hexdigest())
        self.write("code", "new")
        self.git.commit("later", at(2))
        self.write("code", "old")
        self.git.commit("restore", at(3))
        self.assertEqual(self.repo.document(ref, 1800000000000)[0].cutoff, 1700000001000)
        for update in [dict(path="../code"), dict(blob="0"*40), dict(commit=None), dict(sha256="0"*64)]:
            with self.assertRaises(subjects.Unknown):
                self.repo.document({**ref, **update}, 1800000000000)

    def test_removal_rename_and_missing_history(self):
        self.write("code", "modified")
        tip = self.git.commit("change", at(2))
        self.write("extra", "unrelated")
        other = self.git.commit("later", at(3))
        with self.assertRaisesRegex(subjects.Unknown, "incomplete"):
            self.repo._introduced(other, "code", self.git.run("rev-parse", "HEAD:code").strip(),
                                  1800000000000, tip)
        (self.root / "code").rename(self.root / "renamed")
        move = self.git.commit("rename", at(3))
        with self.assertRaisesRegex(subjects.Unknown, "unsupported"):
            self.resolve(move)
        self.git.run("update-index", "--add", "--cacheinfo", f"160000,{tip},sub")
        self.git.run("commit", "-qm", "sub")
        with self.assertRaisesRegex(subjects.Unknown, "unsupported"):
            self.resolve(self.git.run("rev-parse", "HEAD").strip(), move)
        self.repo = subjects.Repository(self.root, "detached")
        parent = self.root / ".git/objects" / self.base[:2] / self.base[2:]
        parent.unlink()
        with self.assertRaisesRegex(subjects.Unknown, "incomplete"):
            self.resolve(tip)
