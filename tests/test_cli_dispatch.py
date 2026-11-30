"""cli.main resolves the output mode and hands each command to its handler in commands/."""
import argparse
import ast
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from obs import cli  # noqa: E402

ARGV = {
    "ingest": ["ingest"],
    "cleanup": ["cleanup"],
    "join": ["join", "demo-000001"],
    "index": ["index"],
    "index-state": ["index-state"],
    "sweep": ["sweep"],
    "report": ["report", "context"],
    "postmortem": ["postmortem", "--hours", "1"],
    "baseline": ["baseline", "--input", "episodes.jsonl"],
    "reconcile": ["reconcile"],
    "findings": ["findings"],
    "drift": ["drift"],
    "dashboard": ["dashboard", "summary"],
    "outcomes": ["outcomes", "report"],
    "eval": ["eval", "list"],
    "spend": ["spend", "watch"],
    "env": ["env", "components"],
}


# The commands whose output is JSON unless a flag or OBS_FORMAT says otherwise.
JSON_BY_DEFAULT = {"join", "reconcile", "outcomes", "index-state", "spend"}


def dotted(node):
    """'a.b.c' for the expression `a.b.c`, or '' when it is not a dotted name."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return ".".join([node.id, *reversed(parts)]) if isinstance(node, ast.Name) else ""


def subcommands():
    parser = cli.build_parser()
    action = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    return set(action.choices)


class Dispatch(unittest.TestCase):
    def test_every_subcommand_has_a_handler(self):
        self.assertEqual(set(cli.HANDLERS) | {"help"}, subcommands())
        self.assertEqual(set(ARGV), set(cli.HANDLERS))

    def test_main_dispatches_each_command_to_its_handler(self):
        """Each output mode: --json, --pretty, OBS_FORMAT (which a flag overrides), and the
        command's own default."""
        for command, argv in ARGV.items():
            default = "json" if command in JSON_BY_DEFAULT else "pretty"
            for flags, env, mode in (["--json"], {}, "json"), (["--pretty"], {}, "pretty"), \
                    ([], {"OBS_FORMAT": "pretty"}, "pretty"), ([], {"OBS_FORMAT": "json"}, "json"), \
                    (["--json"], {"OBS_FORMAT": "pretty"}, "json"), \
                    (["--pretty"], {"OBS_FORMAT": "json"}, "pretty"), ([], {}, default):
                with self.subTest(command=command, flags=flags, env=env):
                    calls = {name: mock.Mock(return_value=index + 7)
                             for index, name in enumerate(cli.HANDLERS)}
                    environ = {k: v for k, v in os.environ.items() if k != "OBS_FORMAT"} | env
                    with mock.patch.dict(cli.HANDLERS, calls), \
                            mock.patch.dict(os.environ, environ, clear=True), \
                            mock.patch.object(sys, "argv", ["obs", *flags, *argv]):
                        result = cli.main()
                    self.assertEqual(result, list(cli.HANDLERS).index(command) + 7)
                    for name, stub in calls.items():
                        self.assertEqual(stub.call_count, int(name == command), name)
                    args, chosen = calls[command].call_args.args
                    self.assertEqual((args.command, chosen), (command, mode))

    def test_commands_never_import_cli(self):
        """By any import form, by `obs.cli` on an imported `obs`, or by its dotted name."""
        checked = 0
        for path in sorted((ROOT / "src" / "obs" / "commands").glob("*.py")):
            for node in ast.walk(ast.parse(path.read_text())):
                names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                         else [node.module or ""] + [f"{node.module}.{a.name}" for a in node.names]
                         if isinstance(node, ast.ImportFrom) else
                         [dotted(node)] if isinstance(node, ast.Attribute) else
                         [node.value] if isinstance(node, ast.Constant) and isinstance(node.value, str)
                         else [])
                for name in names:
                    checked += 1
                    self.assertFalse(name == "obs.cli" or str(name).startswith("obs.cli."),
                                     f"{path.name}:{node.lineno}: {name}")
        self.assertGreater(checked, 100)


if __name__ == "__main__":
    unittest.main()
