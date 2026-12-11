"""The pre-push lineage guard refuses any pushed commit that reaches a root other than the
public one. Every case runs in an isolated repository whose public root is its first commit."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
GUARD = ROOT / "scripts" / "lineage_guard.py"
ZERO = "0" * 40


class LineageGuard(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        home = base / "home"
        home.mkdir()
        # Built key by key: no inherited GIT_* variable or credential reaches the fixture.
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / "config"),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        }
        self.repo = base / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.assertEqual(self.git("rev-parse", "--show-toplevel"), str(self.repo.resolve()))
        self.assertTrue(Path(self.git("rev-parse", "--absolute-git-dir")).is_relative_to(self.repo.resolve()))
        self.public_root = self.commit("public root")
        self.public_tip = self.commit("public work")
        self.git("checkout", "-q", "--orphan", "private")
        self.private_root = self.commit("private root")
        self.private_tip = self.commit("private work")
        self.git("checkout", "-q", "main")

    def git(self, *args):
        result = subprocess.run(["git", *args], cwd=self.repo, env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def commit(self, message):
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def guard(self, *lines, root=None):
        refs = "".join(f"{line}\n" for line in lines)
        return subprocess.run(["python3", str(GUARD), root or self.public_root], cwd=self.repo, env=self.env,
                              input=refs, capture_output=True, text=True, timeout=30)

    def test_a_push_on_the_public_lineage_passes(self):
        result = self.guard(f"refs/heads/main {self.public_tip} refs/heads/main {ZERO}")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_commit_rooted_in_the_private_lineage_is_refused_by_ref(self):
        result = self.guard(f"refs/heads/main {self.public_tip} refs/heads/main {ZERO}",
                            f"refs/heads/private {self.private_tip} refs/heads/topic {ZERO}")
        self.assertEqual(result.returncode, 1)
        self.assertIn("refs/heads/private", result.stderr)
        self.assertIn(self.private_root, result.stderr)

    def test_a_merge_of_both_lineages_is_refused(self):
        self.git("merge", "-q", "--allow-unrelated-histories", "-m", "merge", "private")
        merged = self.git("rev-parse", "HEAD")
        result = self.guard(f"refs/heads/main {merged} refs/heads/main {self.public_tip}")
        self.assertEqual(result.returncode, 1)
        self.assertIn(self.private_root, result.stderr)

    def test_a_deletion_passes(self):
        result = self.guard(f"(delete) {ZERO} refs/heads/topic {self.private_tip}")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_an_empty_push_passes(self):
        self.assertEqual(self.guard().returncode, 0)

    def test_a_malformed_line_is_refused(self):
        result = self.guard("refs/heads/main not-an-object refs/heads/main")
        self.assertEqual(result.returncode, 2)
        self.assertIn("malformed", result.stderr)

    def test_an_unknown_public_root_is_refused(self):
        result = self.guard(f"refs/heads/main {self.public_tip} refs/heads/main {ZERO}", root="f" * 40)
        self.assertEqual(result.returncode, 1)
        self.assertIn(self.public_root, result.stderr)

    def test_a_replace_graft_cannot_hide_a_private_root(self):
        self.git("replace", "--graft", self.private_root, self.public_tip)
        result = self.guard(f"refs/heads/private {self.private_tip} refs/heads/topic {ZERO}")
        self.assertEqual(result.returncode, 1)
        self.assertIn(self.private_root, result.stderr)

    def test_an_info_grafts_line_cannot_hide_a_private_root(self):
        grafts = Path(self.git("rev-parse", "--absolute-git-dir")) / "info" / "grafts"
        grafts.parent.mkdir(exist_ok=True)
        grafts.write_text(f"{self.private_root} {self.public_tip}\n")
        result = self.guard(f"refs/heads/private {self.private_tip} refs/heads/topic {ZERO}")
        self.assertEqual(result.returncode, 1)
        self.assertIn(self.private_root, result.stderr)

    def test_a_tree_valued_ref_is_refused(self):
        tree = self.git("rev-parse", "HEAD^{tree}")
        result = self.guard(f"refs/tags/tree {tree} refs/tags/tree {ZERO}")
        self.assertEqual(result.returncode, 2)
        self.assertIn("refs/tags/tree", result.stderr)


if __name__ == "__main__":
    unittest.main()
