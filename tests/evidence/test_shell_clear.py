import unittest

from obs.evidence.shell_clear import clearance


def cleared(command):
    return clearance(command)["cleared"]


class ReadOnly(unittest.TestCase):
    def test_recognized_forms_and_pipelines(self):
        for command in ("ls -la docs", "cat a.md | head -5", "rg -n foo src && wc -l x",
                        "rg -g '*.py' --no-heading foo", "git rev-parse --show-toplevel",
                        "git -C /w merge-base main HEAD", "git --no-pager branch --list",
                        "git worktree list", "tasks show demo-000001",
                        "sed -n 120,180p file.jsonl", "sed -n '1p' a b", "find . -name '*.py' -type f",
                        "grep -c x y 2>/dev/null", "LC_ALL=C jq -r . a.json",
                        "head -20 a 2>&1"):
            self.assertTrue(cleared(command), command)
            self.assertEqual(clearance(command)["destinations"], [], command)

    def test_listed_option_on_read_command_is_cleared(self):
        for command in ("ls -la", "head -n 5 a", "tail -n 10 a", "wc -l a",
                        "cut -d, -f1,2 file"):
            self.assertTrue(cleared(command), command)

    def test_double_quoted_argument_without_expansion_chars_stays_cleared(self):
        for command in ('grep -c "plain text" f', 'echo "tasks start demo-000001"'):
            self.assertTrue(cleared(command), command)

    def test_fd_duplication_target_still_clears(self):
        # regression: an ASCII-digit-only fd target must keep clearing after
        # restricting the digit check to ASCII digits (round 3).
        self.assertTrue(cleared("head -20 a 2>&1"))


class KnownDestinations(unittest.TestCase):
    def test_tasks_writers(self):
        self.assertEqual(clearance('TASKS_AGENT=codex tasks note demo-000001 "x" && tasks park demo-000001 y'),
                         {"cleared": True, "destinations": ["tasks"]})

    def test_mkdir_records_its_paths(self):
        self.assertEqual(clearance("mkdir -p docs/plans out"),
                         {"cleared": True, "destinations": ["mkdir:docs/plans", "mkdir:out"]})

    def test_tasks_edit_with_a_field_option_is_a_writer(self):
        self.assertEqual(clearance("tasks edit demo-000001 --status done"),
                          {"cleared": True, "destinations": ["tasks"]})

    def test_tasks_global_option_value_is_not_mistaken_for_the_verb(self):
        # "-C"'s value is "show"; the real verb is "note", a writer.
        self.assertEqual(clearance("tasks -C show note x y"),
                          {"cleared": True, "destinations": ["tasks"]})


class Chain(unittest.TestCase):
    def test_segments_and_all_and(self):
        from obs.evidence.shell_clear import chain
        self.assertEqual(chain("FOO=1 tasks start demo-000001 && python x.py"),
                         {"segments": [["tasks", "start", "demo-000001"], ["python", "x.py"]], "all_and": True})
        self.assertEqual(chain("ls; tasks start demo-000001")["all_and"], False)
        self.assertEqual(chain('echo "tasks start demo-000001"')["segments"], [["echo", "tasks start demo-000001"]])
        self.assertIsNone(chain('tasks note demo-000001 "$(cat f)"'))
        self.assertEqual(chain("echo '&&' tasks start demo-000001"),
                         {"segments": [["echo", "&&", "tasks", "start", "demo-000001"]], "all_and": True})
        self.assertIsNone(chain("echo \\&\\& tasks start demo-000001"))

    def test_mid_word_hash_is_literal_not_a_comment(self):
        from obs.evidence.shell_clear import chain
        self.assertEqual(chain("echo x#y; tasks start demo-000001")["segments"],
                          [["echo", "x#y"], ["tasks", "start", "demo-000001"]])

    def test_newline_splits_segments(self):
        from obs.evidence.shell_clear import chain
        self.assertEqual(chain("ls\ntasks start demo-000001"),
                          {"segments": [["ls"], ["tasks", "start", "demo-000001"]], "all_and": False})

    def test_escaped_quote_inside_double_quotes_is_unparsable(self):
        from obs.evidence.shell_clear import chain
        self.assertIsNone(chain('echo "a\\" #"; tasks start d-1'))


class Uncleared(unittest.TestCase):
    def test_forms_whose_writes_are_not_established(self):
        for command in ("git apply /tmp/change.patch", "python rewrite.py", "python3 -c 'open(1)'",
                        "just test-fast", "npm test", "sed -i s/a/b/ f", "echo x > docs/specs/a.md",
                        "cat a | tee b", "cp a b", "mv a b", "rm -f a", "git restore docs/specs",
                        "git checkout -- a", "git stash", "git commit -m x", "git tag v1",
                        "git add input", "git fetch --upload-pack=./writer.sh origin", "git fetch origin",
                        "git status --short", "git log --oneline -3", "git diff --stat", "cd /w && git diff",
                        "GIT_EXTERNAL_DIFF=./writer.sh git diff", "GIT_DIR=x git rev-parse HEAD",
                        "git -c core.fsmonitor=./w.sh rev-parse HEAD", "git ls-files",
                        "git diff --output=/tmp/reviewed.py", "git log --ext-diff -p",
                        "git show --textconv HEAD:a", "sed -n 1p -e 'w /tmp/reviewed.py' input",
                        "sed -n 's/a/b/w out' f", "sqlite3 -readonly db '.shell touch /tmp/r.py'",
                        "rg --pre cat foo", "find . -delete", "find . -exec rm {} +",
                        "find . -fprint out", "sort -o out in", "echo $(rm x)",
                        "cat <<'EOF' > f\nx\nEOF", "(cd a && ls)", "git worktree add x",
                        "git branch -D x", "sudo ls", "unknowncmd", "ls 'unbalanced",
                        # added on review: option allowlists (round 1)
                        "ls --some-unknown-flag", "head --unknown", "tail --unknown",
                        "wc --unknown", "cat --unknown",
                        # added on review: expansion/substitution bypasses (Critical 1)
                        "sed -n 1p \\-i artifact.md", "sed -n 1p {-i,} artifact.md",
                        "find . \\-delete", "find . {-delete,}", "find . $'-delete'",
                        "rg foo \\--pre=./w.sh", "X=--pre=./w.sh; rg $X foo",
                        "p=s/a/b/w/tmp/o; sed -n $p f",
                        # added on review: operators/comments hidden from the lexer (Critical 2)
                        "cat a#x; rm -rf artifact.md", "cat a |& tee artifact.md",
                        "ls&&(rm artifact.md)|cat", "ls;(rm artifact.md);",
                        "cat <(touch artifact.md)|head", "cat < ; rm x",
                        # added on review: unscreened leading assignments (Important 1)
                        "PATH=/tmp/evil:$PATH cat a", "PATH=/tmp/evil; ls", "LD_PRELOAD=./w.so ls",
                        "PYTHONPATH=./evil tasks show x", "EDITOR=./writer.sh tasks edit x",
                        "tasks edit demo-000001",
                        # added on review: tasks recognized with any option (Important 2)
                        "tasks check --fix", "tasks --project show note x y",
                        # added on review: git branch clears only with --list (minor)
                        "git branch", "git branch -v", "git branch -a", "git branch --show-current",
                        # added on review: further probes named in the review
                        "ls -lQ", "tail -f a", "date -s x",
                        # added on re-review: quote joined to unquoted text (Critical, round 2)
                        "sed -n 1p '-'i f", "find . '-'delete", "rg foo '--'pre=./w.sh",
                        # added on re-review: double-quoted parameter expansion (Critical, round 2)
                        'find . "$D"', 'find . "${D}"', 'rg "$X" foo',
                        # added on re-review: escaped quote inside double quotes (Critical, round 2)
                        'echo "a\\" #"; cp a b', 'echo "x\\" " ; cp a b ; echo y"z"',
                        # added on re-review: non-tab/space/newline whitespace, and Unicode
                        # digits in an fd-duplication target (Important + pre-existing, round 3)
                        "ls >&1\vx", "ls >&1\fx", "ls >&1\xa0x", "ls >&1\rx", "ls >&²"):
            self.assertFalse(cleared(command), command)

    def test_none_is_never_cleared(self):
        self.assertEqual(clearance(None), {"cleared": False, "destinations": []})

    def test_uncleared_result_is_not_a_shared_object(self):
        first = clearance("unknowncmd")
        first["destinations"].append("tasks")
        self.assertEqual(clearance("unknowncmd"), {"cleared": False, "destinations": []})
