"""bin/obs and bin/session-logs run from any working directory, through a symlink, and
without PYTHONPATH, as the systemd unit and the session-archive prune start them."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
OBS = ROOT / "bin" / "obs"
SESSION_LOGS = ROOT / "bin" / "session-logs"


class Launchers(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "home").mkdir()
        # Built key by key: the launchers must not depend on PYTHONPATH or the caller's cwd.
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.root / "home")}

    def run_it(self, command, **kwargs):
        return subprocess.run(command, cwd=kwargs.pop("cwd", self.root), env=kwargs.pop("env", self.env),
                              capture_output=True, text=True, timeout=60, **kwargs)

    def test_bin_obs_help_from_any_cwd(self):
        done = self.run_it([str(OBS), "--help"])
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(done.stdout.startswith("usage: obs "), done.stdout[:80])

    def test_bin_obs_through_symlink(self):
        link = self.root / "links" / "obs"
        link.parent.mkdir()
        link.symlink_to(OBS)
        done = self.run_it([str(link), "--help"])
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(done.stdout.startswith("usage: obs "), done.stdout[:80])

    def test_bin_session_logs_usage(self):
        done = self.run_it([str(SESSION_LOGS)])
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertTrue(done.stderr.startswith("usage: session-logs"), done.stderr[:80])

    def test_scripts_that_import_the_renderer_find_the_copy(self):
        for name in ("health_calibration.py", "postmortem_calibrate.py"):
            with self.subTest(name=name):
                done = self.run_it([sys.executable, "-B", str(ROOT / "scripts" / name), "--help"])
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertTrue(done.stdout.startswith(f"usage: {name}"), done.stdout[:80])

    def test_python_m_obs(self):
        done = self.run_it([sys.executable, "-m", "obs", "--help"], cwd=ROOT,
                           env={**self.env, "PYTHONPATH": "src:vendor/ops"})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(done.stdout.startswith("usage: obs "), done.stdout[:80])


class InstallRecipe(unittest.TestCase):
    """`just install` links ~/.local/bin/obs to the main checkout's bin/obs and refuses a
    worktree, whose link would break on removal and run unmerged code meanwhile."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.home = base / "home"
        self.home.mkdir()
        commands = base / "commands"
        commands.mkdir()
        # tt asks `tasks where` for the project; the fixture answers for no project.
        tasks = commands / "tasks"
        tasks.write_text('#!/bin/sh\necho \'{"project": null, "holds_records": false, "warnings": []}\'\n')
        tasks.chmod(0o755)
        self.env = {
            "PATH": str(commands) + os.pathsep + os.environ["PATH"],
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.home / "config"),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
            "TT_LOG": str(base / "runs.jsonl"),
        }
        self.main = base / "main"
        self.main.mkdir()
        self.assertEqual(self.run_in(self.main, "git", "init", "-b", "main").returncode, 0)
        self.assertEqual(self.run_in(self.main, "git", "rev-parse", "--show-toplevel").stdout.strip(),
                         str(self.main))
        git_dir = self.run_in(self.main, "git", "rev-parse", "--absolute-git-dir").stdout.strip()
        self.assertTrue(Path(git_dir).is_relative_to(self.main))
        shutil.copyfile(ROOT / "justfile", self.main / "justfile")
        (self.main / "tools").mkdir()
        shutil.copyfile(ROOT / "tools" / "tt", self.main / "tools" / "tt")
        (self.main / "bin").mkdir()
        shutil.copy2(OBS, self.main / "bin" / "obs")
        self.assertEqual(self.run_in(self.main, "git", "add", ".").returncode, 0)
        self.assertEqual(self.run_in(self.main, "git", "commit", "-m", "fixture").returncode, 0)
        self.link = self.home / ".local" / "bin" / "obs"

    def run_in(self, directory, *args):
        return subprocess.run(args, cwd=directory, env=self.env, capture_output=True, text=True, timeout=60)

    def test_links_the_main_checkout(self):
        done = self.run_in(self.main, "just", "install")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(self.link.is_symlink())
        self.assertEqual(self.link.resolve(), (self.main / "bin" / "obs").resolve())
        again = self.run_in(self.main, "just", "install")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(self.link.resolve(), (self.main / "bin" / "obs").resolve())

    def test_refuses_a_worktree(self):
        worktree = self.main.parent / "wt"
        added = self.run_in(self.main, "git", "worktree", "add", "-b", "wt", str(worktree))
        self.assertEqual(added.returncode, 0, added.stderr)
        done = self.run_in(worktree, "just", "install")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("worktree", done.stderr)
        self.assertIn(str(self.main), done.stderr)
        self.assertFalse(self.link.exists() or self.link.is_symlink())

    def test_refuses_a_worktree_whose_hook_exports_the_main_git_dir(self):
        worktree = self.main.parent / "wt"
        added = self.run_in(self.main, "git", "worktree", "add", "-b", "wt", str(worktree))
        self.assertEqual(added.returncode, 0, added.stderr)
        env = {**self.env, "GIT_DIR": str(self.main / ".git")}
        done = subprocess.run(["just", "install"], cwd=worktree, env=env, capture_output=True,
                              text=True, timeout=60)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("worktree", done.stderr)
        self.assertFalse(self.link.exists() or self.link.is_symlink())

    def test_replaces_a_dangling_link(self):
        self.link.parent.mkdir(parents=True)
        self.link.symlink_to(self.home / "gone" / "obs")
        done = self.run_in(self.main, "just", "install")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.link.resolve(), (self.main / "bin" / "obs").resolve())

    def test_refuses_a_directory_at_the_link(self):
        self.link.mkdir(parents=True)
        done = self.run_in(self.main, "just", "install")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("not a symlink", done.stderr)
        self.assertTrue(self.link.is_dir())
        self.assertEqual(list(self.link.iterdir()), [])

    def test_refuses_to_replace_a_file_that_is_not_a_link(self):
        self.link.parent.mkdir(parents=True)
        self.link.write_text("someone else's obs\n")
        done = self.run_in(self.main, "just", "install")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("not a symlink", done.stderr)
        self.assertFalse(self.link.is_symlink())
        self.assertEqual(self.link.read_text(), "someone else's obs\n")


if __name__ == "__main__":
    unittest.main()
