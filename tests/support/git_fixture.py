"""Git repositories isolated from host configuration and inherited hook variables."""

import os
from pathlib import Path
import subprocess


class GitFixture:
    def __init__(self, root, branch="main"):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.root),
                    "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_AUTHOR_NAME": "fixture", "GIT_AUTHOR_EMAIL": "fixture@example.test",
                    "GIT_COMMITTER_NAME": "fixture", "GIT_COMMITTER_EMAIL": "fixture@example.test"}
        self.run("init", "-q", "-b", branch)
        assert Path(self.run("rev-parse", "--show-toplevel").strip()) == self.root
        assert Path(self.run("rev-parse", "--absolute-git-dir").strip()).resolve().is_relative_to(self.root)
        index = Path(self.run("rev-parse", "--path-format=absolute", "--git-path", "index").strip())
        assert index.is_absolute() and index.resolve().is_relative_to(self.root)

    def run(self, *args, env=None):
        return subprocess.run(["git", "-C", str(self.root), *args], env=env or self.env,
                              text=True, capture_output=True, check=True).stdout

    def commit(self, subject, at):
        env = {**self.env, "GIT_AUTHOR_DATE": at, "GIT_COMMITTER_DATE": at}
        self.run("add", ".")
        self.run("commit", "-qm", subject, env=env)
        return self.run("rev-parse", "HEAD").strip()
