import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
import unittest.mock

from obs.environment import _resolver as resolver
from support.git_fixture import GitFixture


def registry(*projects):
    """`tasks projects --paths --json` output for (prefix, checkout) pairs, in its real shape."""
    rows = [{"prefix": prefix, "name": prefix, "purpose": "", "color": "#000000", "color_256": 0,
             "id_color": "#000000", "root": str(checkout), "records": str(checkout), "kind": "detached",
             "reachable": True, "counts": {"todo": 0}, "total": 0, "last_activity": None,
             "checkout": str(checkout)} for prefix, checkout in projects]
    return json.dumps({"projects": rows, "warnings": []})


def fake_run(stdout):
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(stdout=stdout, returncode=0)
    return run, calls


def executable(path, text="#!/bin/sh\n", mode=0o755):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)
    return path


class ResolverTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.home)}

    def projects(self, *pairs):
        return resolver.Projects.load(fake_run(registry(*pairs))[0])

    def kwargs(self, projects=None, cache=None):
        return {"projects": projects or self.projects(), "cache": {} if cache is None else cache,
                "git": resolver.Git(self.env)}

    def repo(self, name="demo"):
        fixture = GitFixture(self.root / name)
        executable(fixture.root / "bin" / "tool")
        (fixture.root / "README").write_text("one\n")
        fixture.commit("init", "2026-11-26T00:00:00Z")
        return fixture

    def test_projects_load_reads_the_registry(self):
        run, calls = fake_run(registry(("demo", self.root / "demo")))
        projects = resolver.Projects.load(run)
        self.assertEqual(calls[0][0], ["tasks", "projects", "--paths", "--json"])
        top = str(self.root / "demo")
        self.assertEqual(projects.match(top, top + "/.git"), ("demo", "main"))
        self.assertIsNone(projects.match(str(self.root / "other"), str(self.root / "other/.git")))

    def test_first_eligible_executable_wins(self):
        dirs = [self.root / f"dir{n}" for n in range(1, 6)]
        for directory in dirs:
            directory.mkdir()
        (dirs[0] / "jq").symlink_to(self.root / "missing")
        (dirs[1] / "jq").mkdir()
        executable(dirs[2] / "jq", mode=0o644)
        executable(dirs[3] / "jq", "#!/bin/sh\necho 4\n")
        executable(dirs[4] / "jq", "#!/bin/sh\necho 5\n")
        result = resolver.resolve("jq", [(f"d{n}", d) for n, d in enumerate(dirs, 1)], runtimes={},
                                  **self.kwargs())
        self.assertEqual(result["name"], "jq")
        self.assertEqual(result["status"], "found")
        self.assertEqual(result["skipped"], [{"dir": "d1", "resolved_dir": str(dirs[0]), "reason": "dangling"},
                                             {"dir": "d2", "resolved_dir": str(dirs[1]), "reason": "directory"},
                                             {"dir": "d3", "resolved_dir": str(dirs[2]),
                                              "reason": "not_executable"}])
        self.assertEqual(result["shadowed"], [{"dir": "d5", "resolved_dir": str(dirs[4])}])
        self.assertEqual(result["winner"]["dir"], "d4")
        self.assertEqual(result["winner"]["kind"], "file")
        self.assertEqual(result["winner"]["realpath"], str(dirs[3] / "jq"))
        self.assertNotIn("runtime", result["winner"])
        missing = resolver.resolve("nope", [("d1", dirs[0])], runtimes={}, **self.kwargs())
        self.assertEqual((missing["status"], missing["winner"], missing["skipped"], missing["shadowed"]),
                         ("not_found", None, [], []))

    def test_checkout_install_records_head_and_dirty(self):
        fixture = self.repo()
        projects = self.projects(("demo", fixture.root))
        bin_dir = self.home / ".local/bin"
        bin_dir.mkdir(parents=True)
        (bin_dir / "tool").symlink_to(fixture.root / "bin" / "tool")
        head = fixture.run("rev-parse", "HEAD").strip()

        def observe():
            return resolver.resolve("tool", [("~/.local/bin", bin_dir)], runtimes={},
                                    **self.kwargs(projects))["winner"]

        clean = observe()
        self.assertEqual({k: clean[k] for k in ("kind", "realpath", "project", "location", "head", "dirty",
                                                "diff_sha256", "untracked_only")},
                         {"kind": "checkout", "realpath": str(fixture.root / "bin" / "tool"), "project": "demo",
                          "location": "main", "head": head, "dirty": False, "diff_sha256": None,
                          "untracked_only": False})
        (fixture.root / "README").write_text("two\n")
        diff = subprocess.run(["git", "-C", str(fixture.root), "diff", "--binary", "HEAD"], env=fixture.env,
                              capture_output=True, check=True).stdout
        edited = observe()
        self.assertEqual((edited["dirty"], edited["diff_sha256"], edited["untracked_only"]),
                         (True, hashlib.sha256(diff).hexdigest(), False))
        fixture.run("checkout", "--", "README")
        (fixture.root / "scratch").write_text("x\n")
        untracked = observe()
        self.assertEqual((untracked["head"], untracked["dirty"], untracked["diff_sha256"],
                          untracked["untracked_only"]), (head, True, None, True))

    def test_identity_key_clean_vs_untracked_only_differ(self):
        fixture = self.repo()
        projects = self.projects(("demo", fixture.root))
        tool = fixture.root / "bin" / "tool"
        clean = resolver.identity(tool, **self.kwargs(projects))
        (fixture.root / "scratch").write_text("x\n")
        untracked = resolver.identity(tool, **self.kwargs(projects))
        self.assertNotEqual(resolver.identity_key(clean), resolver.identity_key(untracked))

    def test_two_untracked_only_states_compare_equal_and_are_flagged(self):
        fixture = self.repo()
        projects = self.projects(("demo", fixture.root))
        tool = fixture.root / "bin" / "tool"
        (fixture.root / "scratch").write_text("x\n")
        first = resolver.identity(tool, **self.kwargs(projects))
        (fixture.root / "scratch").unlink()
        (fixture.root / "other").write_text("y\n")
        second = resolver.identity(tool, **self.kwargs(projects))
        self.assertTrue(first["untracked_only"] and second["untracked_only"])
        self.assertEqual(resolver.identity_key(first), resolver.identity_key(second))
        self.assertNotIn("untracked_only", json.loads(resolver.identity_key(first)))

    def test_file_identity_key_includes_all_fields(self):
        path = executable(self.root / "copy" / "tool")
        first = resolver.identity(path, **self.kwargs())
        info = path.stat()
        self.assertEqual(first, {"kind": "file", "realpath": str(path),
                                 "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                                 "size": info.st_size, "mtime_ns": info.st_mtime_ns, "inode": info.st_ino})
        self.assertEqual(json.loads(resolver.identity_key(first)), first)
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000))
        second = resolver.identity(path, **self.kwargs())
        self.assertEqual({k: v for k, v in second.items() if k != "mtime_ns"},
                         {k: v for k, v in first.items() if k != "mtime_ns"})
        self.assertNotEqual(resolver.identity_key(first), resolver.identity_key(second))

    def test_runtime_change_with_unchanged_launcher_changes_key(self):
        bin_dir = self.root / "bin"
        executable(bin_dir / "relay")
        (self.root / "runtime" / "v0.7.0").mkdir(parents=True)
        (self.root / "runtime" / "v0.8.0").mkdir()
        current = self.root / "runtime" / "current"
        current.symlink_to("v0.7.0")

        def observe():
            return resolver.resolve("relay", [(str(bin_dir), bin_dir)], runtimes={"relay": current},
                                    **self.kwargs())["winner"]

        before = observe()
        self.assertEqual(before["runtime"], {"kind": "dir", "realpath": str(self.root / "runtime" / "v0.7.0"),
                                             "content": "unfingerprinted"})
        current.unlink()
        current.symlink_to("v0.8.0")
        after = observe()
        self.assertEqual({k: v for k, v in before.items() if k != "runtime"},
                         {k: v for k, v in after.items() if k != "runtime"})
        self.assertNotEqual(resolver.identity_key(before), resolver.identity_key(after))

    def test_skills_inventoried_separately(self):
        bin_dir, skills = self.root / "bin", self.root / "skills"
        executable(bin_dir / "jq")
        (skills / "jq").mkdir(parents=True)
        (skills / "tidy").mkdir()
        found = resolver.resolve("jq", [(str(bin_dir), bin_dir), (str(skills), skills)], runtimes={},
                                 **self.kwargs())
        self.assertEqual(found["winner"]["realpath"], str(bin_dir / "jq"))
        self.assertEqual(found["shadowed"], [])
        only_bin = resolver.resolve("jq", [(str(bin_dir), bin_dir)], runtimes={}, **self.kwargs())
        self.assertEqual(found["winner"], only_bin["winner"])
        inventory = resolver.inventory_skills([skills], **self.kwargs())
        self.assertEqual(inventory, [
            {"namespace": "skill", "dir": str(skills), "name": "jq",
             "identity": {"kind": "dir", "realpath": str(skills / "jq"), "content": "unfingerprinted"}},
            {"namespace": "skill", "dir": str(skills), "name": "tidy",
             "identity": {"kind": "dir", "realpath": str(skills / "tidy"), "content": "unfingerprinted"}}])

    def test_worktree_and_submodule_locations(self):
        lib = self.repo("lib")
        fixture = self.repo("demo")
        fixture.run("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(lib.root), "vendor/lib")
        fixture.commit("add lib", "2026-11-26T00:01:00Z")
        fixture.run("worktree", "add", "-q", "-b", "side", str(self.root / "trees" / "side"))
        projects = self.projects(("demo", fixture.root))
        cases = {"main": fixture.root / "bin" / "tool",
                 "worktree:side": self.root / "trees" / "side" / "bin" / "tool",
                 "submodule:vendor/lib": fixture.root / "vendor" / "lib" / "bin" / "tool"}
        for location, path in cases.items():
            with self.subTest(location=location):
                found = resolver.identity(path, **self.kwargs(projects))
                self.assertEqual((found["kind"], found["project"], found["location"]),
                                 ("checkout", "demo", location))
        unregistered = resolver.identity(lib.root / "bin", **self.kwargs(projects))
        self.assertEqual((unregistered["kind"], unregistered["reason"]), ("unknown", "unregistered_checkout"))

    def test_copy_identity_hash_cached(self):
        path = executable(self.root / "copy" / "tool")
        cache = {}
        first = resolver.identity(path, **self.kwargs(cache=cache))
        info = path.stat()
        key = (str(path), info.st_ino, info.st_size, info.st_mtime_ns)
        self.assertEqual(cache, {key: first["sha256"]})
        cache[key] = "cached"
        self.assertEqual(resolver.identity(path, **self.kwargs(cache=cache))["sha256"], "cached")
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000))
        self.assertEqual(resolver.identity(path, **self.kwargs(cache=cache))["sha256"], first["sha256"])

    def test_git_runs_once_per_checkout_and_without_inherited_git_variables(self):
        fixture = self.repo()
        git = resolver.Git(self.env)
        self.assertEqual(git.env, {"PATH": self.env["PATH"], "HOME": self.env["HOME"],
                                   "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"})
        self.assertIs(git.state(str(fixture.root)), git.state(str(fixture.root)))

    def test_git_runs_no_optional_repository_helper(self):
        fixture = self.repo()
        marker = self.root / "helper-ran"
        helper = executable(self.root / "helper", f"#!/bin/sh\necho \"$0 $*\" >> {marker}\nexit 1\n")
        fixture.run("config", "core.fsmonitor", str(helper))
        fixture.run("config", "diff.external", str(helper))
        fixture.run("config", "diff.shown.textconv", str(helper))
        (fixture.root / ".gitattributes").write_text("README diff=shown\n")
        (fixture.root / "README").write_text("two\n")
        git = resolver.Git(self.env)
        with unittest.mock.patch.object(resolver.subprocess, "run", wraps=subprocess.run) as run:
            state = git.state(str(fixture.root))
        self.assertTrue(state["dirty"])
        self.assertIsNotNone(state["diff_sha256"])
        self.assertFalse(marker.exists(), marker.read_text() if marker.exists() else "")
        argvs = [call.args[0] for call in run.call_args_list]
        self.assertTrue(argvs)
        for argv in argvs:
            self.assertEqual(argv[:3], ["git", "-c", "core.fsmonitor=false"], argv)
        diff, = [argv for argv in argvs if "diff" in argv]
        self.assertIn("--no-ext-diff", diff)
        self.assertIn("--no-textconv", diff)

    def test_written_entries_record_their_resolved_directory(self):
        cwd = self.root / "work"
        (cwd / "jq").mkdir(parents=True)
        executable(cwd / "rel" / "jq", "#!/bin/sh\necho rel\n")
        executable(self.root / "abs" / "jq", "#!/bin/sh\necho abs\n")
        dirs = resolver.path_dirs(f":rel:{self.root / 'abs'}:rel", cwd)
        result = resolver.resolve("jq", dirs, runtimes={}, **self.kwargs())
        self.assertEqual(result["skipped"], [{"dir": "", "resolved_dir": str(cwd), "reason": "directory"}])
        self.assertEqual((result["winner"]["dir"], result["winner"]["resolved_dir"]), ("rel", str(cwd / "rel")))
        self.assertEqual(result["shadowed"], [{"dir": str(self.root / "abs")},
                                              {"dir": "rel", "resolved_dir": str(cwd / "rel")}])
        absolute = resolver.resolve("jq", [(str(self.root / "abs"), self.root / "abs")], runtimes={},
                                    **self.kwargs())
        self.assertNotIn("resolved_dir", absolute["winner"])

    def test_path_dirs_empty_and_relative_entries(self):
        cwd = Path("/work/here")
        self.assertEqual(resolver.path_dirs(":/usr/bin:rel::x/y:", cwd),
                         [("", cwd), ("/usr/bin", Path("/usr/bin")), ("rel", cwd / "rel"), ("", cwd),
                          ("x/y", cwd / "x/y"), ("", cwd)])


if __name__ == "__main__":
    unittest.main()
