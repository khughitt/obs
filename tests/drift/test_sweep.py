import json
import tempfile
import unittest
from pathlib import Path

from obs.index import db
from obs.drift import sweep


class SweepTests(unittest.TestCase):
    def test_lists_loaded_files_with_scopes_and_bytes(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        root = home / "group" / "proj"
        root.mkdir(parents=True)
        (home / "group" / "CLAUDE.md").write_text("i" * 3)
        (home / ".claude").mkdir()
        (home / ".claude" / "CLAUDE.md").write_text("g" * 10)
        (root / "AGENTS.md").write_text("p" * 20)
        (root / ".claude" / "rules").mkdir(parents=True)
        (root / ".claude" / "rules" / "r.md").write_text("r" * 5)

        skills = home / ".claude" / "skills"
        injected = skills / "injected"
        unreferenced = skills / "unreferenced"
        injected.mkdir(parents=True)
        unreferenced.mkdir()
        injected_file = injected / "SKILL.md"
        injected_file.write_text("---\nname: injected\ndescription: loaded\n---\nbody")
        unreferenced_file = unreferenced / "SKILL.md"
        unreferenced_file.write_text("---\nname: unreferenced\ndescription: listed\n---\nbody")
        command = f"cat {injected_file}"
        (home / ".claude" / "settings.json").write_text(json.dumps(
            {"hooks": {"SessionStart": [{"hooks": [
                {"type": "command", "command": command}
            ]}]}}
        ))
        (home / ".codex").mkdir()
        (home / ".codex" / "AGENTS.md").write_text("c" * 7)

        conn = db.open_index(home / "state")
        self.addCleanup(conn.close)
        rows = sweep.sweep(conn, {"demo": root}, {"HOME": str(home)}, 1000)
        got = {(row["harness"], row["project"], row["scope"], row["path"],
                row["source"]): row["bytes"] for row in rows}
        self.assertEqual(got[("claude-code", "", "global",
                              str(home / ".claude" / "CLAUDE.md"), "")], 10)
        self.assertEqual(got[("claude-code", "demo", "project",
                              str(root / "AGENTS.md"), "")], 20)
        self.assertEqual(got[("claude-code", "demo", "project",
                              str(root / ".claude" / "rules" / "r.md"), "")], 5)
        self.assertEqual(got[("claude-code", "demo", "ancestor",
                              str(home / "group" / "CLAUDE.md"), "")], 3)
        self.assertEqual(got[("claude-code", "", "skill", str(injected_file),
                              "description")], len("description: loaded"))
        self.assertEqual(got[("claude-code", "", "skill", str(unreferenced_file),
                              "description")], len("description: listed"))
        self.assertEqual(got[("claude-code", "", "skill", str(injected_file),
                              "body")], injected_file.stat().st_size)
        self.assertNotIn(("claude-code", "", "skill", str(unreferenced_file),
                          "body"), got)
        hook_path = f"{home / '.claude' / 'settings.json'}#SessionStart/0/0"
        self.assertEqual(got[("claude-code", "", "hook", hook_path, "command")],
                         len(command))
        self.assertEqual(got[("codex", "", "global",
                              str(home / ".codex" / "AGENTS.md"), "")], 7)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM context_files").fetchone()[0], len(rows))

    def test_project_relative_hook_path_loads_skill_body(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        root = home / "proj"
        skill = root / ".claude" / "skills" / "foo" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("---\nname: foo\ndescription: short\n---\nbody")
        settings = root / ".claude" / "settings.json"
        settings.write_text(json.dumps({"hooks": {"SessionStart": [{"hooks": [{
            "type": "command",
            "command": "cat .claude/skills/foo/SKILL.md",
        }]}]}}))
        conn = db.open_index(home / "state")
        self.addCleanup(conn.close)

        rows = sweep.sweep(conn, {"demo": root}, {"HOME": str(home)}, 1000)

        self.assertIn((str(skill), "body"),
                      {(row["path"], row["source"]) for row in rows})

    def test_repeat_sweep_replaces_the_snapshot(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        root = home / "proj"
        root.mkdir()
        (home / ".claude").mkdir()
        (home / ".claude" / "CLAUDE.md").write_text("g" * 10)
        (root / "AGENTS.md").write_text("p" * 20)
        conn = db.open_index(home / "state")
        self.addCleanup(conn.close)

        sweep.sweep(conn, {"demo": root}, {"HOME": str(home)}, 1000)
        sweep.sweep(conn, {"demo": root}, {"HOME": str(home)}, 2000)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM context_files WHERE scope = 'global'"
        ).fetchone()[0], 1)
        (root / "AGENTS.md").unlink()
        sweep.sweep(conn, {"demo": root}, {"HOME": str(home)}, 3000)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM context_files WHERE project = 'demo'"
        ).fetchone()[0], 0)

    def test_linked_project_sweeps_code_checkout(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        overlay = home / "overlay" / "demo"
        (overlay / "tasks").mkdir(parents=True)
        (overlay / "AGENTS.md").write_text("overlay-only")
        code = home / "group" / "code"
        code.mkdir(parents=True)
        (overlay / "tasks" / ".config.toml").write_text(
            'prefix = "demo"\n\n[checkout]\npath = "../../group/code"\n'
        )
        (home / "group" / "CLAUDE.md").write_text("a" * 4)
        (code / "AGENTS.md").write_text("p" * 20)
        (code / ".claude" / "rules").mkdir(parents=True)
        (code / ".claude" / "rules" / "r.md").write_text("r" * 5)
        skill = code / ".claude" / "skills" / "foo" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("---\nname: foo\ndescription: linked\n---\nbody")
        (code / ".claude" / "settings.json").write_text(json.dumps({
            "hooks": {"SessionStart": [{"hooks": [{
                "type": "command",
                "command": "cat .claude/skills/foo/SKILL.md",
            }]}]}
        }))
        (code / ".codex").mkdir()
        (code / ".codex" / "extra.md").write_text("x" * 6)

        conn = db.open_index(home / "state")
        self.addCleanup(conn.close)
        rows = sweep.sweep(conn, {"demo": overlay}, {"HOME": str(home)}, 1000)
        got = {(row["harness"], row["project"], row["scope"], row["path"],
                row["source"]): row["bytes"] for row in rows if row["project"] == "demo"}

        self.assertNotIn(("claude-code", "demo", "project",
                          str(overlay / "AGENTS.md"), ""), got)
        self.assertEqual(got[("claude-code", "demo", "project",
                              str(code / "AGENTS.md"), "")], 20)
        self.assertEqual(got[("claude-code", "demo", "project",
                              str(code / ".claude" / "rules" / "r.md"), "")], 5)
        self.assertEqual(got[("claude-code", "demo", "ancestor",
                              str(home / "group" / "CLAUDE.md"), "")], 4)
        self.assertEqual(got[("claude-code", "demo", "skill",
                              str(skill), "description")], len("description: linked"))
        self.assertEqual(got[("claude-code", "demo", "skill",
                              str(skill), "body")], skill.stat().st_size)
        self.assertEqual(got[("codex", "demo", "project",
                              str(code / "AGENTS.md"), "")], 20)
        self.assertEqual(got[("codex", "demo", "project",
                              str(code / ".codex" / "extra.md"), "")], 6)


if __name__ == "__main__":
    unittest.main()
