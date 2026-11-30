"""Linked checkouts, end to end: sessions in a linked code
checkout and its worktrees index under the linked project's prefix through the real tasks
resolver, and a foreign clone nested in a registered project keeps the answer it had."""
from support.hq_homes import hq_path
from support.harness_metadata import DECLARATIONS
import json
import os
import re
from pathlib import Path
import subprocess
import tempfile
import unittest

from obs.index import db
from obs.work import names
from obs.collect import pipeline
from obs.harness import stores
from harness.test_claude import rec


def sh(env, cwd, *argv):
    return subprocess.run(argv, cwd=cwd, env=env, check=True, text=True, capture_output=True).stdout


def write_session(store, sid, cwd):
    path = store / f"-{sid}" / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    row = rec("user", "2026-10-08T09:00:00.000Z", sessionId=sid, cwd=cwd, uuid=f"u-{sid}",
              message={"role": "user", "content": [{"type": "text", "text": "go"}]})
    path.write_text(json.dumps({**json.loads(row), "sessionId": sid, "cwd": cwd}) + "\n")


def sessions(state, env, now_ms):
    pipeline.run(state, env, list(stores.HARNESSES), None, False, now_ms, declarations=DECLARATIONS)
    conn = db.open_index_readonly(state)
    try:
        return {r[0]: (r[1], r[2]) for r in conn.execute("SELECT session_id, project, worktree FROM sessions")}
    finally:
        conn.close()


class LinkedPlacesTests(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        base = Path(holder.name).resolve()
        home, cfg, xstate = base / "home", base / "cfg", base / "xstate"
        for d in (home, cfg, xstate, base / "codex"):
            d.mkdir(parents=True)
        self.env = {"PATH": hq_path(os.environ["PATH"]), "HOME": str(home), "XDG_CONFIG_HOME": str(cfg),
                    "XDG_STATE_HOME": str(xstate), "OBS_CLAUDE_PROJECTS": str(base / "claude"),
                    "OBS_CODEX_SESSIONS": str(base / "codex"), "TASKS_OWNER": "fixture",
                    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
                    "PYTHONPYCACHEPREFIX": os.environ.get("PYTHONPYCACHEPREFIX", str(base / "pycache"))}
        sh(self.env, base, "tasks", "where", "--json")  # the resolver must be installed
        self.base = base
        # An in-tree project holding an independent clone (the nested foreign case).
        self.own = base / "own"
        self.own.mkdir()
        sh(self.env, self.own, "git", "init", "-q")
        sh(self.env, self.own, "tasks", "init", "--prefix", "own")
        self.clone = self.own / "vendor" / "clone"
        self.clone.mkdir(parents=True)
        sh(self.env, self.clone, "git", "init", "-q")
        # The linked layout: a code repository with a .worktrees link into separate storage.
        self.code = base / "code"
        self.code.mkdir()
        sh(self.env, self.code, "git", "init", "-q")
        sh(self.env, self.code, "git", "commit", "-q", "--allow-empty", "-m", "init")
        self.storage = base / "storage" / "code"
        self.storage.mkdir(parents=True)
        (self.code / ".worktrees").symlink_to(self.storage)
        for name in ("w1", "w2"):
            sh(self.env, self.code, "git", "worktree", "add", "-q", "-b", name, f".worktrees/{name}")
        self.overlay = base / "overlay"
        (self.overlay / "nexc").mkdir(parents=True)
        sh(self.env, self.overlay, "git", "init", "-q")
        self.state = base / "obs"
        self.state.mkdir(mode=0o700)
        claude = base / "claude"
        write_session(claude, "s-main", str(self.code))
        write_session(claude, "s-wt", str(self.code / ".worktrees" / "w1"))
        write_session(claude, "s-phys", str(self.storage / "w1"))
        write_session(claude, "s-gone", str(self.code / ".worktrees" / "w2"))
        write_session(claude, "s-nested", str(self.clone))

    def link(self):
        sh(self.env, self.overlay / "nexc", "tasks", "init", "--prefix", "nexc", "--checkout", str(self.code))

    def test_linked_sessions_carry_the_prefix_and_a_nested_clone_keeps_its_answer(self):
        before = sessions(self.state, self.env, 1_000)
        self.link()
        sh(self.env, self.code, "git", "worktree", "remove", ".worktrees/w2")
        after = sessions(self.state, self.env, 2_000)
        self.assertEqual(before["s-nested"], ("own", "main"), before)
        self.assertEqual(after["s-main"], ("nexc", "main"), after)
        for sid in ("s-wt", "s-phys"):
            self.assertEqual(after[sid], ("nexc", "w1"), (sid, after))
        self.assertEqual(after["s-gone"], ("nexc", "w2"), after)
        self.assertEqual(after["s-nested"], before["s-nested"], (before, after))

    def test_the_cache_fingerprint_follows_the_checkout_and_its_storage(self):
        self.link()
        first = names.fingerprint(self.env)
        config = self.overlay / "nexc" / "tasks" / ".config.toml"
        original = config.read_text()
        self.assertIn("[checkout]", original)
        # The other checkout links to the same storage, so only the config bytes differ.
        (self.base / "elsewhere").mkdir()
        (self.base / "elsewhere" / ".worktrees").symlink_to(self.storage)
        (self.code / ".worktrees").unlink()
        (self.code / ".worktrees").symlink_to(self.storage)
        config.write_text(re.sub(r'(?m)^path = .*$', f'path = "{self.base / "elsewhere"}"', original))
        self.assertNotEqual(first, names.fingerprint(self.env), "a [checkout] edit")
        config.write_text(original)
        self.assertEqual(first, names.fingerprint(self.env))
        unreadable = self.own / "tasks" / ".config.toml"
        unreadable.chmod(0)
        try:
            names.fingerprint(self.env)  # an unreadable config is the resolver's to report
        finally:
            unreadable.chmod(0o644)
        moved = self.base / "storage2"
        (self.code / ".worktrees").unlink()
        (self.code / ".worktrees").symlink_to(moved)
        self.assertNotEqual(first, names.fingerprint(self.env), "the checkout's storage retarget")


if __name__ == "__main__":
    unittest.main()
