from support.harness_metadata import DECLARATIONS
import json
import unittest

from obs.evidence import calls as ce


class ClaudeWrites(unittest.TestCase):
    def test_structured_writers(self):
        # The decoder supplies write intent/path; the mapper retains literal paths.
        from obs.harness import index
        from support.index_facts import frames, source, wire_client
        def writes(kind, path):
            values = frames('write-paths.jsonl')
            event = next(value for value in values if value.get('calls'))
            fact = event['calls'][0]
            fact.update(kind=kind, raw_path=path)
            event['calls'] = [fact]
            rows = list(index.IndexAdapter(wire_client([values]), source(), declaration=DECLARATIONS['claude-code']).parse([], {}))
            return [row['path'] for row in rows if row['table'] == 'file_writes'
                    and row['call_id'] == fact['id']]
        self.assertEqual(writes('file_edit', '/w/docs/specs/a.md'), ['/w/docs/specs/a.md'])
        self.assertEqual(writes('file_edit', '/w/a.py'), ['/w/a.py'])
        self.assertEqual(writes('file_edit', '/w/b.py'), ['/w/b.py'])
        self.assertEqual(writes('file_edit', '/w/n.ipynb'), ['/w/n.ipynb'])
        self.assertEqual(writes('file_edit', None), [None])
        self.assertEqual(writes('file_read', '/w/a.py'), [])


class Walk(unittest.TestCase):
    def test_walk_tracks_directory_per_segment(self):
        self.assertEqual(ce.walk("cd ../ops && ls", "/w/relay"),
                         [(["cd", "../ops"], "/w/relay"), (["ls"], "/w/ops")])

    def test_walk_unreadable_cd_makes_directory_unknown(self):
        self.assertEqual(ce.walk("cd ~ && ls", "/w/relay")[1], (["ls"], None))

    def test_walk_unparsed(self):
        self.assertIsNone(ce.walk(None, "/w/relay"))


class Lifecycle(unittest.TestCase):
    def test_executed_positions_only(self):
        self.assertEqual(ce.lifecycle('tasks start demo-000001 && tasks note demo-000001 "review: spec round 1 — x"'),
                         [{"verb": "start", "task_id": "demo-000001", "certain": True},
                          {"verb": "review", "task_id": "demo-000001", "certain": True}])
        self.assertEqual(ce.lifecycle('echo "tasks start demo-000001"'), [])
        self.assertEqual(ce.lifecycle("echo '&&' tasks start demo-000001"), [])
        self.assertEqual(ce.lifecycle("false || tasks start --force demo-000002"),
                         [{"verb": "start", "task_id": "demo-000002", "certain": False}])
        self.assertEqual(ce.lifecycle('tasks note demo-000001 "$(cat f)"'), [])
        self.assertEqual(ce.lifecycle('tasks note demo-000001 "plain note"'), [])
        self.assertEqual(ce.lifecycle(None), [])

    def test_verb_and_option_values_are_skipped_to_find_the_id(self):
        self.assertEqual(ce.lifecycle("tasks -C /w/d start demo-000001"),
                         [{"verb": "start", "task_id": "demo-000001", "certain": True}])
        self.assertEqual(
            ce.lifecycle('tasks --color never park --waiting-on user --reason review demo-000001 "next"'),
            [{"verb": "park", "task_id": "demo-000001", "certain": True}])

    def test_repeatable_require_and_pin_values_leave_the_park_association_intact(self):
        expected = [{"verb": "park", "task_id": "demo-abcdef", "certain": True}]
        for command in (
                'tasks park --waiting-on user --reason quiet --minutes 35 --require tty demo-abcdef "next"',
                'tasks park --reason quiet --minutes 35 --require idle --require user-present '
                '--require sessions-exited=claude-code,codex --require stop-service=dropbox demo-abcdef "next"',
                'tasks park --reason quiet --minutes 35 --pin main@01234567 demo-abcdef "next"',
                "tasks park --reason quiet --minutes 35 --require idle "
                "--pin 'main@e5feb249:src/a.rs,src/(b).rs' --pin zz:dev@e5feb249 demo-abcdef 'next'",
                'tasks --color never park --waiting-on user --reason dependency --pin main@01234567 demo-abcdef "next"'):
            with self.subTest(command=command):
                self.assertEqual(ce.lifecycle(command), expected)

    def test_historical_needs_value_is_still_skipped(self):
        self.assertEqual(ce.lifecycle('tasks park --reason quiet --needs idle --minutes 40 demo-abcdef "next"'),
                         [{"verb": "park", "task_id": "demo-abcdef", "certain": True}])

    def test_require_and_pin_take_values_for_park_only(self):
        # `start` has no such options, so a following task id is its positional
        for flag in ("--require", "--pin", "--on-decision", "--decision"):
            self.assertEqual(ce.lifecycle(f"tasks start {flag} demo-abcdef"),
                             [{"verb": "start", "task_id": "demo-abcdef", "certain": True}])

    def test_decision_and_on_decision_flags_before_task_id_keep_park_association(self):
        expected = [{"verb": "park", "task_id": "demo-abcdef", "certain": True}]
        decision_uuid = "0451668e-c216-4339-873e-703205d87453"
        for command in (
                f'tasks park --waiting-on user --reason review --decision {decision_uuid} demo-abcdef "next"',
                'tasks park --waiting-on user --reason approval --decision-kind approval '
                '--decision-origin agent --decision-text "Approve spec" '
                '--artifact-repo records --artifact-path docs/spec.md '
                '--artifact-commit 0123456789abcdef0123456789abcdef01234567 '
                '--by worker --source "relayed note" demo-abcdef "next"',
                'tasks park --waiting-on user --reason approval --decision-kind approval '
                '--decision-origin agent --decision-text "Approve file" '
                '--artifact-path docs/spec.md '
                f'--artifact-sha256 {"a" * 64} demo-abcdef "next"',
                f'tasks park --waiting-on agent --reason dependency --on-decision aa-faedb2:{decision_uuid} '
                'demo-abcdef "next"',
                f'tasks park --reason dependency --on-decision aa-faedb2:{decision_uuid} '
                '--pin main@78f53b1d:a.rs demo-abcdef "next"'):
            with self.subTest(command=command):
                self.assertEqual(ce.lifecycle(command), expected)


class Places(unittest.TestCase):
    def test_brief_cases(self):
        self.assertEqual(ce.places("cd /w/.worktrees/x && ls", "/w"), ["/w", "/w/.worktrees/x"])
        self.assertEqual(ce.places("cd sub && cd .. && ls", "/w"), ["/w", "/w/sub", "/w"])
        self.assertEqual(ce.places("cd $D && ls", "/w"), ["/w"])
        self.assertEqual(ce.places(None, "/w"), ["/w"])
        self.assertEqual(ce.places("ls", None), [])

    def test_targets_resolve_lexically_against_the_current_directory(self):
        self.assertEqual(ce.places("cd .worktrees/x/../y; ls", "/w"), ["/w", "/w/.worktrees/y"])
        self.assertEqual(ce.places("cd a && cd b", "/w"), ["/w", "/w/a", "/w/a/b"])
        self.assertEqual(ce.places("cd /x/", "/w"), ["/w", "/x"])
        # a relative target with no known current directory is skipped; an absolute one is not
        self.assertEqual(ce.places("cd sub && cd /x", None), ["/x"])
        self.assertEqual(ce.places("ls", "relative/dir"), [])

    def test_a_target_that_cannot_be_read_skips_it_and_forgets_the_directory(self):
        self.assertEqual(ce.places("cd ~/x && cd sub", "/w"), ["/w"])
        self.assertEqual(ce.places("cd '$D' && cd sub", "/w"), ["/w"])
        self.assertEqual(ce.places("cd .worktrees/* && cd sub", "/w"), ["/w"])
        self.assertEqual(ce.places("cd && cd sub", "/w"), ["/w"])
        self.assertEqual(ce.places("cd - && cd /x", "/w"), ["/w", "/x"])
        self.assertEqual(ce.places("cd -P sub", "/w"), ["/w"])

    def test_unparsable_command_keeps_only_the_working_directory(self):
        self.assertEqual(ce.places("cd /x && echo $(pwd)", "/w"), ["/w"])

    def test_only_consecutive_duplicates_are_dropped_so_the_last_directory_survives(self):
        self.assertEqual(ce.places("cd /w && cd /x && cd /w", "/w"), ["/w", "/x", "/w"])
        self.assertEqual(ce.places("cd .worktrees/x && cd ../..", "/w"), ["/w", "/w/.worktrees/x", "/w"])
        self.assertEqual(ce.places("cd /w && cd /w/ && ls", "/w"), ["/w"])

    def test_version(self):
        self.assertEqual(ce.PLACE_VERSION, "place-v3")


class Rows(unittest.TestCase):
    def test_shell_rows_carry_each_commands_places(self):
        shells = ce.shell_rows("s1", "c1", 5, ["cd /w/.worktrees/x && ls", None], ["/w", "/v"])
        self.assertEqual([json.loads(r["places"]) for r in shells], [["/w", "/w/.worktrees/x"], ["/v"]])
        self.assertEqual(ce.shell_rows("s1", "c1", 5, [], []), [])
        with self.assertRaises(ValueError):
            ce.shell_rows("s1", "c1", 5, ["ls"], [])

    def test_row_builders(self):
        writes = ce.write_rows("s1", "c1", 5, ["/w/a.py", None], "ok")
        self.assertEqual([(r["table"], r["seq"], r["path"], r["status"]) for r in writes],
                         [("file_writes", 0, "/w/a.py", "ok"), ("file_writes", 1, None, "ok")])
        shells = ce.shell_rows("s1", "c1", 5, ["tasks show demo-000001", None], ["/w", "/w"])
        self.assertEqual([(r["cleared"], json.loads(r["destinations"])) for r in shells], [(True, []), (False, [])])
        commands = ["tasks start demo-000001 && python x.py", "false || tasks park demo-000001 x"]
        found = ce.lifecycle_rows("s1", "c1", 5, [ce.lifecycle(c) for c in commands], ["ok", "ok"])
        self.assertEqual([(r["seq"], r["verb"], r["task_id"], r["status"]) for r in found],
                         [(0, "start", "demo-000001", "ok"), (1, "park", "demo-000001", "unknown")])

    def test_status_is_validated_and_seqs_are_kept(self):
        with self.assertRaises(ValueError):
            ce.write_rows("s1", "c1", 5, [], "done")
        self.assertEqual([r["seq"] for r in ce.write_rows("s1", "c1", 5, ["/w/b.py"], "resolved", seqs=[1])], [1])

    def test_mismatched_lengths_raise(self):
        with self.assertRaises(ValueError):
            ce.write_rows("s1", "c1", 5, ["/w/a.py", "/w/b.py"], "ok", seqs=[0])
        with self.assertRaises(ValueError):
            ce.lifecycle_rows("s1", "c1", 5, [[], []], ["ok"])
