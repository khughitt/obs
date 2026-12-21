"""Refuse a misplaced fixture before staging files."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from support.git_fixture import GitFixture


class FixturePaths(unittest.TestCase):
    def test_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / "repo"
            paths = {"--show-toplevel": root, "--absolute-git-dir": root / ".git", "index": root / ".git/index"}
            for key in [*paths, None]:
                def answer(command, *args):
                    if command == "init":
                        return ""
                    return str(root.parent if args[-1] == key else paths[args[-1]])
                with self.subTest(key=key), patch.object(GitFixture, "run", side_effect=answer):
                    if key:
                        with self.assertRaises(AssertionError):
                            GitFixture(root)
                    else:
                        GitFixture(root)
