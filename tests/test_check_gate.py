"""The commit gates reject a locally edited adopted contract before other checks."""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
COMPILE_CHECK = ROOT / "scripts" / "compile_check.py"
PATHSPECS = ("*.py", "bin/obs", "bin/session-logs")


class AdoptedContractGate(unittest.TestCase):
    def test_each_gate_checks_adopted_contracts_first(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            home = base / "home"
            home.mkdir()
            commands = base / "bin"
            commands.mkdir()
            tasks = commands / "tasks"
            tasks.write_text('''#!/bin/sh
case "$1" in
    where) echo '{"project": null, "holds_records": false, "warnings": []}' ;;
    *) echo "records ran" ;;
esac
''')
            tasks.chmod(0o755)
            env = {
                "PATH": str(commands) + os.pathsep + os.environ["PATH"],
                "HOME": str(home),
                "XDG_CONFIG_HOME": str(home / "config"),
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_AUTHOR_NAME": "Fixture",
                "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
                "GIT_COMMITTER_NAME": "Fixture",
                "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
                "TT_LOG": str(base / "runs.jsonl"),
            }

            def run(directory, *args):
                return subprocess.run(args, cwd=directory, env=env, capture_output=True, text=True)

            ops = base / "ops"
            project = base / "project"
            for directory in (ops, project):
                directory.mkdir()
                self.assertEqual(run(directory, "git", "init", "-b", "main").returncode, 0)
                self.assertEqual(run(directory, "git", "rev-parse", "--show-toplevel").stdout.strip(),
                                 str(directory.resolve()))
                git_dir = run(directory, "git", "rev-parse", "--absolute-git-dir").stdout.strip()
                self.assertTrue(Path(git_dir).is_relative_to(directory.resolve()))

            contract = '# Code organization\n\nFixture contract.\n'
            (ops / "docs").mkdir()
            (ops / "docs/code-organization.md").write_text(contract)
            self.assertEqual(run(ops, "git", "add", ".").returncode, 0)
            self.assertEqual(run(ops, "git", "commit", "-m", "fixture").returncode, 0)
            self.assertEqual(run(ops, "git", "symbolic-ref", "refs/remotes/origin/HEAD",
                                 "refs/remotes/origin/main").returncode, 0)
            registry = home / "config/tasks/projects.toml"
            registry.parent.mkdir(parents=True)
            registry.write_text(f'[projects]\nops = "{ops}"\n')
            shutil.copyfile(ROOT / "justfile", project / "justfile")
            tools = project / "tools"
            tools.mkdir()
            shutil.copyfile(ROOT / "tools/ops-check", tools / "ops-check")
            shutil.copyfile(ROOT / "tools/ops-docs", tools / "ops-docs")
            shutil.copyfile(ROOT / "tools/tt", tools / "tt")
            (project / "scripts").mkdir()
            shutil.copyfile(COMPILE_CHECK, project / "scripts/compile_check.py")
            adopted = tools / "code-organization.md"
            adopted.write_text(contract)
            # Below the root: ops-check refuses tracked source at a repository root.
            (project / "pkg").mkdir()
            (project / "pkg" / "example.py").write_text('value = 1\n')
            # hygiene ends with ops-docs check, which needs an identity and rendered guides.
            (project / "identity.toml").write_text(
                'name = "fixture"\naliases = []\npurpose = "A fixture project"\n'
                'abstract = """\nA fixture.\n"""\nauthority = []\nsubsystems = []\n')
            for guide in ("README.md", "AGENTS.md"):
                (project / guide).write_text("# fixture\n")
            rendered = run(project, "python3", "tools/ops-docs", "write", "--init")
            self.assertEqual(rendered.returncode, 0, rendered.stderr)
            self.assertEqual(run(project, "git", "add", ".").returncode, 0)
            self.assertEqual(run(project, "git", "commit", "-m", "fixture").returncode, 0)
            for gate in ("check", "hook-pre-commit", "hook-pre-commit-docs"):
                with self.subTest(gate=gate):
                    Path(env["TT_LOG"]).unlink(missing_ok=True)
                    adopted.write_text(contract)
                    clean = run(project, "just", gate)
                    self.assertEqual(clean.returncode, 0, clean.stderr)
                    self.assertIn("records ran", clean.stdout)
                    self.assertTrue(Path(env["TT_LOG"]).exists(), "gate did not record its invocation")
                    rows = [json.loads(line) for line in Path(env["TT_LOG"]).read_text().splitlines()]
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(rows[0]["target"],
                                     "check-hygiene" if gate == "check" else gate)
                    adopted.write_text('# Code organization\n\nEdited contract.\n')
                    drift = run(project, "just", gate)
                    self.assertNotEqual(drift.returncode, 0)
                    self.assertIn("edited in place", drift.stderr)
                    self.assertNotIn("records ran", drift.stdout)


class CompileCheck(unittest.TestCase):
    """The pre-commit compile check reads the blobs of the index the commit uses; check, gate
    and pre-push compile the working tree. Every case runs in an isolated repository."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        home = base / "home"
        home.mkdir()
        # Built key by key: no inherited GIT_* variable (a hook's GIT_INDEX_FILE or GIT_DIR)
        # or credential reaches the fixture.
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
        self.assertEqual(self.git("rev-parse", "--show-toplevel").stdout.strip(), str(self.repo.resolve()))
        self.assertTrue(Path(self.git("rev-parse", "--absolute-git-dir").stdout.strip())
                        .is_relative_to(self.repo.resolve()))
        self.write("pkg/a.py", "a = 1\n")
        self.write("pkg/b.py", "b = 2\n")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "fixture")

    def git(self, *args, env=None):
        result = subprocess.run(["git", *args], cwd=self.repo, env=env or self.env, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return subprocess.CompletedProcess(result.args, 0, result.stdout.decode(), result.stderr.decode())

    def write(self, name, text):
        path = self.repo / os.fsdecode(name) if isinstance(name, bytes) else self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def check(self, mode, **extra):
        # The timeout turns a blocking read (a FIFO at a tracked path) into a failure, not a hang.
        return subprocess.run(["python3", str(COMPILE_CHECK), mode, "--", *PATHSPECS], cwd=self.repo,
                              env={**self.env, **extra}, capture_output=True, timeout=30)

    def assertPasses(self, mode, **extra):
        result = self.check(mode, **extra)
        self.assertEqual(result.returncode, 0, result.stderr)

    def assertRefuses(self, mode, name, **extra):
        result = self.check(mode, **extra)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(os.fsencode(name), result.stderr)

    def test_a_broken_staged_blob_fails_though_the_working_tree_is_fixed(self):
        self.write("pkg/a.py", "def broken(:\n")
        self.git("add", "pkg/a.py")
        self.write("pkg/a.py", "a = 3\n")
        self.assertRefuses("index", "pkg/a.py")
        self.assertPasses("worktree")

    def test_a_clean_index_passes_despite_unstaged_breakage_or_deletion(self):
        self.write("pkg/a.py", "a = 4\n")
        self.git("add", "pkg/a.py")
        self.write("pkg/b.py", "def broken(:\n")
        self.assertPasses("index")
        self.assertRefuses("worktree", "pkg/b.py")
        (self.repo / "pkg/b.py").unlink()
        self.assertPasses("index")
        self.assertNotEqual(self.check("worktree").returncode, 0)

    def test_staged_additions_deletions_and_renames_use_the_index(self):
        self.write("pkg/new.py", "def broken(:\n")
        self.git("add", "pkg/new.py")
        self.assertRefuses("index", "pkg/new.py")
        self.git("rm", "-q", "--cached", "pkg/new.py")
        self.assertPasses("index")
        self.write("pkg/b.py", "def broken(:\n")
        self.git("add", "pkg/b.py")
        self.git("mv", "pkg/b.py", "pkg/moved.py")
        self.write("pkg/moved.py", "b = 5\n")   # fixed only in the working tree
        self.assertRefuses("index", "pkg/moved.py")
        self.git("rm", "-q", "--cached", "-f", "pkg/moved.py")
        self.assertPasses("index")

    def test_an_alternate_index_is_the_one_read(self):
        alternate = self.repo.parent / "alternate-index"
        alternate_env = {**self.env, "GIT_INDEX_FILE": str(alternate)}
        self.git("read-tree", "HEAD", env=alternate_env)
        self.write("pkg/a.py", "def broken(:\n")
        self.git("add", "pkg/a.py", env=alternate_env)
        self.write("pkg/a.py", "a = 1\n")
        self.assertPasses("index")
        self.assertRefuses("index", "pkg/a.py", GIT_INDEX_FILE=str(alternate))

    def test_names_with_spaces_unicode_and_invalid_utf8_compile_from_bytes(self):
        names = [b"pkg/with space.py", "pkg/ünïcode.py".encode(), b"pkg/latin\xe9.py"]
        for name in names:
            self.write(name, "x = 1\n")
        self.git("add", ".")
        self.assertPasses("index")
        self.assertPasses("worktree")
        for name in names:
            with self.subTest(name=name):
                self.write(name, "def broken(:\n")
                self.git("add", ".")
                self.assertRefuses("index", name)
                self.assertRefuses("worktree", name)
                self.write(name, "x = 1\n")
                self.git("add", ".")

    def test_both_modes_refuse_a_symlink_and_an_unmerged_path_refuses_only_the_hook(self):
        (self.repo / "pkg/link.py").symlink_to("a.py")
        self.git("add", "pkg/link.py")
        for mode in ("index", "worktree"):
            with self.subTest(mode=mode):
                self.assertRefuses(mode, "pkg/link.py")
                self.assertIn(b"has index mode 120000", self.check(mode).stderr)
        self.git("rm", "-q", "--cached", "pkg/link.py")
        (self.repo / "pkg/link.py").unlink()
        blob = self.git("hash-object", "-w", "pkg/a.py").stdout.strip()
        info = "".join(f"100644 {blob} {stage}\tpkg/a.py\n" for stage in (1, 2, 3))
        self.git("update-index", "--force-remove", "pkg/a.py")
        subprocess.run(["git", "update-index", "--index-info"], cwd=self.repo, env=self.env,
                       input=info.encode(), check=True)
        result = self.check("index")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"pkg/a.py is unmerged", result.stderr)
        self.assertPasses("worktree")   # the resolution in progress, compiled once
        self.write("pkg/a.py", "def broken(:\n")
        result = self.check("worktree")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stderr.count(b"pkg/a.py"), 1, result.stderr)
        (self.repo / "pkg/a.py").unlink()
        self.assertPasses("worktree")   # resolved by deleting the file
        (self.repo / "pkg/a.py").symlink_to("b.py")
        result = self.check("worktree")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"pkg/a.py is unmerged and a symlink in the working tree", result.stderr)
        (self.repo / "pkg/a.py").unlink()
        (self.repo / "pkg/a.py").mkdir()
        result = self.check("worktree")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"pkg/a.py is tracked but unreadable in the working tree: Is a directory", result.stderr)
        (self.repo / "pkg/a.py").rmdir()
        self.write("pkg/a.py", "a = 1\n")
        conflicted = f"120000 {blob} 3\tpkg/a.py\n"   # their side a symlink, the working tree a file
        subprocess.run(["git", "update-index", "--index-info"], cwd=self.repo, env=self.env,
                       input=conflicted.encode(), check=True)
        self.assertPasses("worktree")
        self.assertIn(b"pkg/a.py is unmerged", self.check("index").stderr)

    def test_worktree_refuses_an_unstaged_symlink_over_a_regular_file(self):
        (self.repo / "pkg/a.py").unlink()
        (self.repo / "pkg/a.py").symlink_to("b.py")   # the index still holds a.py as mode 100644
        result = self.check("worktree")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"pkg/a.py is a regular file in the index and a symlink in the working tree",
                      result.stderr)
        self.assertPasses("index")

    def test_a_tracked_path_the_working_tree_cannot_read_names_the_reason(self):
        (self.repo / "pkg/b.py").unlink()
        (self.repo / "pkg/b.py").mkdir()
        result = self.check("worktree")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"pkg/b.py is tracked but unreadable in the working tree: Is a directory", result.stderr)
        self.assertNotIn(b"Traceback", result.stderr)
        self.assertPasses("index")

    def test_a_fifo_at_a_tracked_path_is_refused_without_blocking(self):
        (self.repo / "pkg/b.py").unlink()
        os.mkfifo(self.repo / "pkg/b.py")
        result = self.check("worktree")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"pkg/b.py is tracked but unreadable in the working tree: not a regular file",
                      result.stderr)
        self.assertPasses("index")

    def test_worktree_refuses_a_path_under_a_symlinked_directory(self):
        (self.repo / "pkg").rename(self.repo / "other")
        (self.repo / "pkg").symlink_to("other")
        self.write("other/a.py", "def broken(:\n")   # would be reported as pkg/a.py
        result = self.check("worktree")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"pkg/a.py is under a symlinked directory in the working tree", result.stderr)
        self.assertNotIn(b"SyntaxError", result.stderr)
        self.assertPasses("index")

    def test_worktree_refuses_a_symlinked_directory_deeper_in_the_path(self):
        self.write("pkg/sub/c.py", "c = 3\n")
        self.git("add", ".")
        (self.repo / "pkg/sub").rename(self.repo / "elsewhere")
        (self.repo / "pkg/sub").symlink_to("../elsewhere")
        result = self.check("worktree")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"pkg/sub/c.py is under a symlinked directory in the working tree", result.stderr)

    def test_worktree_refuses_a_looping_symlinked_directory_even_for_an_unmerged_path(self):
        self.write("pkg/sub/c.py", "c = 3\n")
        self.git("add", ".")
        (self.repo / "pkg/sub/c.py").unlink()
        (self.repo / "pkg/sub").rmdir()
        (self.repo / "pkg/sub").symlink_to("sub")   # a loop: realpath cannot resolve it
        result = self.check("worktree")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"pkg/sub/c.py is under a symlinked directory in the working tree", result.stderr)
        blob = self.git("rev-parse", ":pkg/sub/c.py").stdout.strip()
        info = "".join(f"100644 {blob} {stage}\tpkg/sub/c.py\n" for stage in (1, 2, 3))
        self.git("update-index", "--force-remove", "pkg/sub/c.py")
        subprocess.run(["git", "update-index", "--index-info"], cwd=self.repo, env=self.env,
                       input=info.encode(), check=True)
        result = self.check("worktree")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"pkg/sub/c.py is under a symlinked directory in the working tree", result.stderr)

    def test_an_unmerged_path_under_an_unsearchable_directory_is_refused_not_skipped(self):
        self.write("pkg/sub/c.py", "c = 3\n")
        self.git("add", ".")
        blob = self.git("rev-parse", ":pkg/sub/c.py").stdout.strip()
        info = "".join(f"100644 {blob} {stage}\tpkg/sub/c.py\n" for stage in (1, 2, 3))
        self.git("update-index", "--force-remove", "pkg/sub/c.py")
        subprocess.run(["git", "update-index", "--index-info"], cwd=self.repo, env=self.env,
                       input=info.encode(), check=True)
        self.write("pkg/sub/c.py", "def broken(:\n")
        (self.repo / "pkg/sub").chmod(0)
        self.addCleanup((self.repo / "pkg/sub").chmod, 0o755)
        result = self.check("worktree")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"pkg/sub/c.py is tracked but unreadable in the working tree: Permission denied",
                      result.stderr)

    def test_a_name_with_a_control_character_is_quoted_on_one_line(self):
        self.write(b"pkg/new\nline.py", "def broken(:\n")
        self.git("add", ".")
        result = self.check("index")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stderr.count(b"\n"), 1, result.stderr)
        self.assertIn(b"'pkg/new\\nline.py':1: SyntaxError", result.stderr)

    def test_real_commits_hand_the_hook_the_index_they_will_record(self):
        hook = self.repo / ".git/hooks/pre-commit"
        hook.write_text(f"#!/bin/sh\nexec python3 {shlex.quote(str(COMPILE_CHECK))} index -- '*.py'\n")
        hook.chmod(0o755)
        commit = lambda *args: subprocess.run(["git", "commit", "-q", "-m", "x", *args], cwd=self.repo,
                                              env=self.env, capture_output=True)
        self.write("pkg/b.py", "def broken(:\n")
        self.git("add", "pkg/b.py")
        self.write("pkg/a.py", "a = 7\n")
        self.assertEqual(commit("pkg/a.py").returncode, 0)   # only a.py's working content is committed
        self.write("pkg/a.py", "def broken(:\n")
        refused = commit("pkg/a.py")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn(b"pkg/a.py", refused.stderr)
        self.write("pkg/a.py", "a = 8\n")
        self.assertNotEqual(commit().returncode, 0)          # the staged broken b.py is in this commit
        self.write("pkg/b.py", "b = 9\n")
        self.assertNotEqual(commit().returncode, 0)          # fixed only in the working tree
        self.assertEqual(commit("-a").returncode, 0)

    def test_literal_pathspecs_from_the_tasks_cli_do_not_hide_the_globs(self):
        self.assertPasses("index", GIT_LITERAL_PATHSPECS="1")
        self.assertPasses("worktree", GIT_LITERAL_PATHSPECS="1")

    def test_no_tracked_python_fails_explicitly(self):
        self.git("rm", "-q", "-r", "pkg")
        for mode in ("index", "worktree"):
            with self.subTest(mode=mode):
                result = self.check(mode)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"no tracked .py files", result.stderr)

    def test_an_unmerged_path_the_resolution_deletes_counts_as_untracked(self):
        self.git("rm", "-q", "pkg/b.py")
        blob = self.git("hash-object", "-w", "pkg/a.py").stdout.strip()
        self.git("update-index", "--force-remove", "pkg/a.py")
        info = "".join(f"100644 {blob} {stage}\tpkg/a.py\n" for stage in (1, 2, 3))
        subprocess.run(["git", "update-index", "--index-info"], cwd=self.repo, env=self.env,
                       input=info.encode(), check=True)
        (self.repo / "pkg/a.py").unlink()
        result = self.check("worktree")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"no tracked .py files", result.stderr)

    def test_pre_commit_compiles_the_index_and_the_other_gates_the_working_tree(self):
        dump = subprocess.run(["just", "--justfile", str(ROOT / "justfile"), "--dump", "--dump-format", "json"],
                              cwd=ROOT, env=self.env, capture_output=True, text=True, check=True)
        recipes = json.loads(dump.stdout)["recipes"]
        depends = lambda name: [d["recipe"] for d in recipes[name]["dependencies"]]
        self.assertIn("compile-staged", depends("_pre-commit"))
        self.assertNotIn("compile", depends("_pre-commit"))
        for name in ("_check-hygiene", "_push-checks"):
            self.assertIn("compile", depends(name))
        self.assertNotIn("compile", depends("_pre-commit-docs"))
        self.assertNotIn("compile-staged", depends("_pre-commit-docs"))
