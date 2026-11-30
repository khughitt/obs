import unittest

from obs.spend._trees import parent_map, resolve_root
from support.spend_index import index_conn


class TreeTests(unittest.TestCase):
    def test_resolve_root_known_root_unknown_parent_cycle(self):
        parents = {("c", "root"): None, ("c", "a"): "root", ("c", "b"): "a",
                   ("c", "orphan"): "gone", ("c", "x"): "y", ("c", "y"): "x"}
        self.assertEqual(resolve_root(parents, "c", "b"), ("root", True))
        self.assertEqual(resolve_root(parents, "c", "root"), ("root", True))
        self.assertEqual(resolve_root(parents, "c", "orphan"), ("orphan", False))
        self.assertEqual(resolve_root(parents, "c", "x"), ("x", False))
        self.assertEqual(resolve_root(parents, "c", "unseen"), ("unseen", False))

    def test_parent_map_reads_sessions(self):
        conn, add_session, _ = index_conn(self)
        add_session("claude-code", "r")
        add_session("claude-code", "k", "r")
        self.assertEqual(parent_map(conn), {("claude-code", "r"): None, ("claude-code", "k"): "r"})


if __name__ == "__main__":
    unittest.main()
