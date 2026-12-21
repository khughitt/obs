"""Publication follows a successful collection, independent of task freshness."""
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from obs.collect import _attribution as attribution
from obs.index import db
from obs.outcomes import report
from obs.work import names
from support.dashboard_fixtures import add_event, add_turn
from support.git_fixture import GitFixture
from support.review_writes import AT, CLAUDE, SID, TASK, seed, write


class Attribution(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        git = GitFixture(self.root)
        (self.root / "file").write_bytes(b"new\n")
        commit = git.commit("introduction", "1700000006 +0000")
        ref = dict(repository="demo:code", repo="code", path="file", commit=commit,
                   blob=git.run("rev-parse", "HEAD:file").strip(), sha256=sha256(b"new\n").hexdigest())
        self.state = self.root / "state"
        self.conn = db.open_index(self.state)
        self.addCleanup(self.conn.close)
        self.path, self.source = seed(self.conn, self.root)
        self.detail = dict(artifact="spec", round=1, revision=dict(status="bound", ref=ref,
                           source=dict(sha256="a"*64)), review_evidence=dict(status="bound",
                           dispositions="readable", findings=[]))
        add_event(self.conn, TASK, 1, AT+4000, "review", detail=json.dumps(self.detail))
        self.inputs = ({"demo": self.root}, {"demo": (self.root, "in-tree")},
                       {"demo": [self.root]}, [self.root], AT+7000)

    def evidence(self):
        raw, = self.conn.execute("SELECT detail FROM task_events WHERE kind='review'").fetchone()
        detail = json.loads(raw)
        self.assertEqual(detail["revision"], self.detail["revision"])
        self.assertEqual(detail["review_evidence"]["dispositions"], "readable")
        return detail["review_evidence"]

    def refresh(self):
        attribution.invalidate(self.conn)
        result = attribution.prepare(self.conn, *self.inputs)
        with db.transaction(self.conn):
            attribution.publish(self.conn, result)
        return self.evidence()

    def test_late_write(self):
        self.assertEqual(self.refresh()["author"]["reason"], "no-match")
        write(self.conn, self.path, self.source)
        both = self.refresh()
        self.assertEqual(both["author"]["status"], "observed")
        self.assertEqual(both["model_estimate"]["status"], "inferred")
        with patch("obs.collect._proof.execute", side_effect=AssertionError):
            self.assertEqual(self.refresh(), both)
            add_turn(self.conn, 1, CLAUDE, SID, "next", 2, AT+500, model="other")
            changed = self.refresh()
            self.assertEqual(changed["author"], both["author"])
            self.assertEqual(changed["model_estimate"]["reason"], "ambiguous")
        self.conn.execute("INSERT INTO file_writes VALUES(1,?,'rival','second',0,?,?,'ok')",
                          (CLAUDE, AT+600, self.path))
        self.assertEqual(self.refresh()["author"]["reason"], "incomplete")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM review_attribution").fetchone(), (1,))

    def test_invalidated_boundaries(self):
        write(self.conn, self.path, self.source)
        both = self.refresh()
        attribution.invalidate(self.conn)
        self.assertEqual(self.evidence()["author"]["reason"], "incomplete")
        result = attribution.prepare(self.conn, *self.inputs)
        self.assertEqual(self.evidence()["model_estimate"]["reason"], "incomplete")
        from obs.collect import pipeline
        db.begin_run(self.conn, AT)
        with patch.object(db, "finish_run", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            pipeline._finish(self.conn, result, AT, AT+200, True)
        self.assertEqual(self.evidence()["author"]["status"], "unknown")
        with patch("obs.collect._proof.execute", side_effect=AssertionError):
            self.assertEqual(self.refresh(), both)
        self.source.unlink()
        self.assertEqual(self.refresh(), both)
        self.conn.execute("UPDATE review_attribution SET version='stale'")
        self.assertEqual(self.refresh()["author"]["reason"], "unavailable")
        self.conn.execute("UPDATE task_records SET missing_since_ms=1")
        attribution.invalidate(self.conn)
        attribution.publish(self.conn, attribution.prepare(self.conn, *self.inputs))
        self.assertFalse(self.conn.execute("SELECT * FROM review_attribution").fetchall())

    def test_changed_prefix_and_recovery(self):
        write(self.conn, self.path, self.source)
        both = self.refresh()
        data = self.source.read_bytes()
        self.source.write_bytes(data.replace(b"new", b"now"))
        self.assertEqual(self.refresh()["author"]["status"], "unknown")
        self.source.write_bytes(data)
        self.assertEqual(self.refresh(), both)
        self.conn.execute("UPDATE task_events SET at_ms=? WHERE kind='start'", (AT+100,))
        self.assertEqual(self.refresh()["model_estimate"]["status"], "unknown")
        self.assertEqual(self.evidence()["author"]["status"], "unknown")

    def test_existing_schema_without_cache(self):
        for _ in range(2):
            self.conn.execute("DROP TABLE review_attribution")
            with db.open_index(self.state) as writable:
                self.assertEqual(writable.execute("PRAGMA user_version").fetchone(), (22,))
                self.assertFalse(writable.execute("SELECT * FROM review_attribution").fetchall())
            writable.close()

    def test_budget_and_fairness(self):
        write(self.conn, self.path, self.source)
        for n in range(2, 9):
            detail = dict(self.detail, round=n)
            add_event(self.conn, TASK, n, AT+4000, "review", detail=json.dumps(detail))
        # The last subject needs no decoder. Simulate seven distinct expensive proofs.
        from obs.collect import _proof
        original = _proof.prepare
        def run():
            def distinct(*args):
                proof = original(*args)
                proof.key = str(next(keys))
                return proof if proof.key != "8" else {"status": "unknown", "reason": "unsupported"}
            keys = iter(range(1, 9))
            ticks = iter(range(0, 61, 5))
            with patch.object(_proof, "prepare", distinct), patch.object(
                    _proof, "execute", return_value={"status": "unknown", "reason": "timeout"}):
                attribution.invalidate(self.conn)
                readings = attribution.prepare(self.conn, *self.inputs, clock=lambda: next(ticks))
                attribution.publish(self.conn, readings)
                return readings
        results = run()
        self.assertEqual([r.result["author"]["reason"] for r in results], ["timeout"]*6+["incomplete", "unsupported"])
        self.assertTrue(all(r.result["model_estimate"]["status"] == "inferred" for r in results))
        self.assertEqual(run()[6].result["author"]["reason"], "timeout")
        self.conn.execute("INSERT INTO file_writes VALUES(1,?,'other','second',0,?,?,'ok')", (CLAUDE, AT+300, self.path))
        self.assertEqual(self.refresh()["model_estimate"]["reason"], "incomplete")

    def test_share_and_coverage(self):
        write(self.conn, self.path, self.source)
        add_event(self.conn, TASK, 2, AT+4000, "review", detail=json.dumps(dict(self.detail, round=2)))
        from obs.collect import _proof
        with patch.object(_proof, "execute", wraps=_proof.execute) as decode:
            self.refresh()
            self.assertEqual(decode.call_count, 1)
        item = {"review_evidence": self.evidence()}
        rows = [item, {"review_evidence": {"status": "unknown"}}]
        self.assertEqual(report.review_coverage(rows), {
            "addresses": 2, "overlap": 1, "Exact author": {"known": 1, "unknown": 1},
            "Model estimate": {"known": 1, "unknown": 1, "includes_unlinked_changes": 0}})

    def test_layout_today_cannot_hide_an_old_deletion(self):
        git = GitFixture(self.root / "project")
        (git.root / "tasks").mkdir()
        (git.root / "tasks/x").write_text("records")
        base = git.commit("base", "1700000000 +0000")
        (git.root / "tasks/x").unlink()
        (git.root / "file").write_bytes(b"new\n")
        commit = git.commit("reviewed", "1700000006 +0000")
        comparison = dict(status="pinned", base=base, commit=commit,
                          checkout_sha256=sha256(str(git.root).encode()).hexdigest())
        self.detail.update(artifact="impl", comparison=comparison)
        self.detail["revision"]["ref"] = {"tree": git.run("rev-parse", "HEAD^{tree}").strip()}
        self.conn.execute("UPDATE task_events SET detail=? WHERE kind='review'", (json.dumps(self.detail),))
        write(self.conn, str(git.root/"file"), self.source)
        for layout in ("in-tree", "detached"):
            self.inputs = ({"demo": git.root}, {"demo": (git.root, layout)}, {"demo": [git.root]}, [self.root], AT+7000)
            result = self.refresh()
            for measure in ("author", "model_estimate"):
                self.assertEqual(result[measure], {"status": "unknown", "reason": "incomplete"})

    def linked_checkout(self, name="branch", path="file"):
        git = GitFixture(self.root / "project")
        self.project_git = git
        (git.root / path).parent.mkdir(exist_ok=True)
        (git.root / path).write_text("old")
        base = git.commit("base", "1700000000 +0000")
        (git.root / path).write_bytes(b"new\n")
        commit = git.commit("edit", "1700000006 +0000")
        storage = self.root / "storage"
        checkout = storage / name
        git.run("worktree", "add", "--detach", str(checkout), commit)
        (git.root / ".worktrees").symlink_to(storage)
        logical = git.root / ".worktrees" / name
        comparison = dict(status="pinned", base=base, commit=commit,
                          checkout_sha256=sha256(str(checkout).encode()).hexdigest())
        self.detail.update(artifact="impl", comparison=comparison)
        self.detail["revision"]["ref"] = {"tree": git.run("rev-parse", "HEAD^{tree}").strip()}
        self.conn.execute("UPDATE task_events SET detail=? WHERE kind='review'", (json.dumps(self.detail),))
        self.inputs = ({"demo": git.root}, {"demo": (git.root, "detached")},
                       {"demo": [git.root, checkout]}, [self.root], AT+7000)
        return git.root, checkout, logical

    def test_logical_worktree_root_precedes_relative_path(self):
        _, checkout, logical = self.linked_checkout()
        nested = logical / "unrelated"
        nested.mkdir()
        write(self.conn, str(checkout / "unrelated/file"), self.source)
        listed = self.refresh()
        for key in ("author", "model_estimate"):
            self.assertEqual(listed[key]["reason"], "no-match")
        # Only a movable link leads this spelling to the reviewed checkout.
        self.conn.execute("UPDATE file_writes SET path=?", (str(nested / "file"),))
        before = self.refresh()
        for key in ("author", "model_estimate"):
            self.assertEqual(before[key]["reason"], "incomplete")
        nested.rename(logical / "old")
        nested.symlink_to(".")
        self.assertEqual(self.refresh(), before)
        self.conn.execute("DELETE FROM tool_calls")
        self.conn.execute("DELETE FROM file_writes")
        write(self.conn, str(logical / "file"), self.source)
        valid = self.refresh()
        self.assertEqual(valid["author"]["status"], "observed")
        self.assertEqual(valid["model_estimate"]["status"], "inferred")

    def rival(self, path):
        from support.index_samples import index_sample
        from support.review_writes import transcript

        other = "d" + SID[1:]
        source = self.root / (other + ".jsonl")
        rows = transcript(str(path), at=AT+500)
        source.write_bytes(rows.replace(SID.encode(), other.encode()).replace(b'"call"', b'"rival"'))
        index_sample(self.conn, source, AT+800, store_origin="default")
        self.assertEqual(self.conn.execute("SELECT path,status FROM file_writes WHERE call_id='rival'").fetchone(),
                         (str(path), "ok"))

    def resolve_paths(self, *paths):
        config = self.root / "cfg"
        registry = config / "tasks/projects.toml"
        if not registry.exists():
            registry.parent.mkdir(parents=True)
            project = self.project_git.root
            (project / "tasks").mkdir()
            (project / "tasks/.config.toml").write_text('prefix = "demo"\n')
            registry.write_text(f'[projects]\ndemo = "{project}"\n')
        else:
            # Force a fresh resolution even for links outside the registry fingerprint.
            with registry.open("a") as handle:
                handle.write("\n")
        env = {**self.project_git.env, "XDG_CONFIG_HOME": str(config)}
        stats = names.Stats()
        found = names.lookup(self.conn, [str(p) for p in paths], env, stats)
        self.assertEqual(stats.resolved_now, len(paths))
        return found

    def test_sibling_directory_cannot_become_a_checkout_alias(self):
        _, checkout, logical = self.linked_checkout()
        sibling = checkout.parent / "sibling"
        self.project_git.run("worktree", "add", "--detach", str(sibling), "HEAD")
        self.inputs[2]["demo"].append(sibling)
        nested = sibling / "unrelated"
        nested.mkdir()
        path = nested / "file"
        write(self.conn, str(path), self.source)
        original = self.resolve_paths(sibling, path)
        self.assertEqual(original[str(path)]["relpath"], "unrelated/file")
        before = self.refresh()
        for key in ("author", "model_estimate"):
            self.assertEqual(before[key]["reason"], "no-match")
        nested.rename(sibling / "old")
        nested.symlink_to(checkout)
        refreshed = self.resolve_paths(sibling, path)
        self.assertEqual(refreshed[str(sibling)]["worktree"], str(sibling))
        self.assertEqual(refreshed[str(path)]["worktree"], str(checkout))
        self.assertEqual(refreshed[str(path)]["relpath"], "file")
        # The replaced path now reaches the reviewed file. It earns no credit and can block it.
        self.assert_unresolved()
        self.conn.execute("DELETE FROM tool_calls")
        self.conn.execute("DELETE FROM file_writes")
        write(self.conn, str(checkout / "file"), self.source)
        valid = self.refresh()
        self.assertEqual(valid["author"]["status"], "observed")
        self.assertEqual(valid["model_estimate"]["status"], "inferred")
        self.rival(path)
        self.assert_unresolved()
        # The same writer in the sibling's own directory is elsewhere.
        for own in ("file", "old/file"):
            self.conn.execute("UPDATE file_writes SET path=? WHERE call_id='rival'", (str(sibling / own),))
            self.assertEqual(self.refresh(), valid)
        self.conn.execute("DELETE FROM names WHERE input=?", (str(sibling),))
        self.assertEqual(self.refresh(), valid)
        logical_path = logical.parent / "sibling/file"
        self.resolve_paths(logical_path)
        self.conn.execute("UPDATE file_writes SET path=? WHERE call_id='rival'", (str(logical_path),))
        # Git lists the sibling's physical path. The storage link in this spelling could have moved.
        self.assert_unresolved()

    def test_link_in_another_project_earns_no_credit(self):
        _, checkout, _ = self.linked_checkout()
        other = GitFixture(self.root / "other").root
        self.inputs[0]["other"] = other
        (other / "linked").symlink_to(checkout)
        path = other / "linked/file"
        write(self.conn, str(other / "file"), self.source)
        for key in ("author", "model_estimate"):
            self.assertEqual(self.refresh()[key]["reason"], "no-match")
        self.conn.execute("UPDATE file_writes SET path=?", (str(path),))
        found = self.resolve_paths(path)
        self.assertEqual(found[str(path)]["worktree"], str(checkout))
        result = self.refresh()
        for key in ("author", "model_estimate"):
            self.assertEqual(result[key]["reason"], "incomplete")

    def test_missing_storage_cannot_hide_a_competitor(self):
        project, checkout, logical = self.linked_checkout()
        alias = self.root / "alias"
        alias.symlink_to(project)
        physical = checkout / "file"
        rival = alias / ".worktrees/branch/file"
        initial = self.resolve_paths(physical, alias, rival)
        self.assertEqual(initial[str(rival)]["worktree"], str(checkout))
        write(self.conn, str(physical), self.source)
        valid = self.refresh()
        self.assertEqual(valid["author"]["status"], "observed")
        self.assertEqual(valid["model_estimate"]["status"], "inferred")
        self.rival(rival)
        blocked = self.refresh()
        for key in ("author", "model_estimate"):
            self.assertEqual(blocked[key], {"status": "unknown", "reason": "incomplete"})
        logical.parent.unlink()
        self.assertEqual(self.refresh(), blocked)
        refreshed = self.resolve_paths(physical, alias, rival)
        self.assertEqual(refreshed[str(rival)]["relpath"], ".worktrees/branch/file")
        self.assertFalse(refreshed[str(rival)].get("worktree"))
        with self.subTest("refreshed"):
            self.assertEqual(self.refresh(), blocked)
        self.conn.execute("DELETE FROM names WHERE input=?", (str(rival),))
        with self.subTest("project only"):
            self.assertEqual(self.refresh(), blocked)
        # A replacement link can still reach the same checkout under a longer name.
        logical.parent.symlink_to(checkout.parent.parent)
        with self.subTest("retargeted"):
            self.assertEqual(self.refresh(), blocked)
        logical.parent.unlink()
        self.conn.execute("UPDATE file_writes SET path=? WHERE call_id='rival'",
                          (str(alias / ".worktrees/unrelated/file"),))
        # A different name is no proof of a different checkout.
        self.assert_unresolved()
        self.conn.execute("UPDATE file_writes SET path=? WHERE call_id='rival'", (str(rival),))
        self.conn.execute("UPDATE file_writes SET status='failed' WHERE call_id='rival'")
        self.assertEqual(self.refresh(), valid)

    def competing_alias(self, checkout, alias, *directories):
        physical = checkout / "file"
        path = alias / "file"
        self.assertTrue(path.samefile(physical))
        found = self.resolve_paths(checkout, physical, path, *directories)
        self.assertEqual(found[str(path)]["worktree"], str(checkout))
        self.assertEqual(found[str(path)]["relpath"], "file")
        write(self.conn, str(physical), self.source)
        valid = self.refresh()
        self.assertEqual(valid["author"]["status"], "observed")
        self.assertEqual(valid["model_estimate"]["status"], "inferred")
        self.rival(path)
        return valid

    def assert_unresolved(self):
        result = self.refresh()
        for key in ("author", "model_estimate"):
            self.assertEqual(result[key], {"status": "unknown", "reason": "incomplete"})

    def test_recorded_competitor_survives_moved_project_alias(self):
        project, checkout, _ = self.linked_checkout()
        sibling = checkout.parent / "sibling"
        self.project_git.run("worktree", "add", "--detach", str(sibling), "HEAD")
        self.inputs[2]["demo"].append(sibling)
        link = self.root / "alias"
        link.symlink_to(project)
        alias = link / ".worktrees" / checkout.name
        valid = self.competing_alias(checkout, alias)
        self.assert_unresolved()
        link.unlink()
        self.assert_unresolved()
        for target in (sibling, checkout, project):
            with self.subTest(target=target):
                link.symlink_to(target)
                # The resolver cache still contains the original checkout,
                # without a separate row for the project alias.
                self.assert_unresolved()
                self.resolve_paths(link)
                self.assert_unresolved()
                self.conn.execute("DELETE FROM names WHERE input=?", (str(link),))
            link.unlink()
        # A sibling can have the same storage link. Both the cached file
        # placement and its current destination still name the reviewed tree.
        (sibling / ".worktrees").symlink_to(checkout.parent)
        link.symlink_to(sibling)
        self.assertTrue((alias / "file").samefile(checkout / "file"))
        self.assert_unresolved()
        self.conn.execute("UPDATE file_writes SET status='failed' WHERE call_id='rival'")
        self.assertEqual(self.refresh(), valid)

    def test_recorded_checkout_alias_with_another_name(self):
        _, checkout, logical = self.linked_checkout()
        alias = logical.parent / "other-name"
        alias.symlink_to(checkout)
        valid = self.competing_alias(checkout, alias, alias)
        with self.subTest("linked"):
            self.assert_unresolved()
        alias.unlink()
        with self.subTest("removed"):
            self.assert_unresolved()
        alias.symlink_to(checkout)
        self.conn.execute("UPDATE file_writes SET status='failed' WHERE call_id='rival'")
        self.assertEqual(self.refresh(), valid)

    def test_checkout_alias_under_a_storage_directory(self):
        _, checkout, logical = self.linked_checkout()
        group = logical.parent / "group"
        group.mkdir()
        alias = group / "renamed"
        alias.symlink_to(checkout)
        self.competing_alias(checkout, alias, alias)
        self.assert_unresolved()
        # The resolver reports a grouping directory as a worktree. Git does not.
        found = self.resolve_paths(group)
        self.assertEqual(found[str(group)]["worktree"], str(checkout.parent / "group"))
        self.assert_unresolved()
        self.resolve_paths(group, alias, alias / "file", checkout, checkout / "file")
        self.assert_unresolved()
        group.rename(group.with_name("saved"))
        group.symlink_to(checkout)
        self.assert_unresolved()

    def test_competitor_survives_storage_moved_to_a_grouping_directory(self):
        self.moved_storage("group/branch")

    def test_competitor_survives_storage_moved_below_its_own_name(self):
        # The moved link gives the reviewed checkout a shorter name, above the competing path.
        self.moved_storage("branch/branch")

    def moved_storage(self, name):
        _, checkout, logical = self.linked_checkout(name)
        self.resolve_paths(checkout / "file", logical / "file")
        write(self.conn, str(checkout / "file"), self.source)
        self.assertEqual(self.refresh()["author"]["status"], "observed")
        self.rival(logical / "file")
        self.assert_unresolved()
        storage = logical.parent.parent
        storage.unlink()
        storage.symlink_to(checkout.parent)
        self.assert_unresolved()
        self.resolve_paths(logical.parent, logical, logical / "file")
        self.assert_unresolved()
        self.conn.execute("DELETE FROM names")
        self.assert_unresolved()

    def blocked_through_link(self, checkout, relative, path, link):
        """A write through a link inside a listed root still reaches the reviewed file."""
        physical = checkout / relative
        self.assertTrue(path.samefile(physical))
        found = self.resolve_paths(physical, path)
        self.assertEqual((found[str(path)]["worktree"], found[str(path)]["relpath"]), (str(checkout), relative))
        write(self.conn, str(physical), self.source)
        valid = self.refresh()
        self.assertEqual(valid["author"]["status"], "observed")
        self.assertEqual(valid["model_estimate"]["status"], "inferred")
        self.rival(path)
        self.assert_unresolved()
        target = link.readlink()
        link.unlink()
        with self.subTest("cached answer"):
            self.assert_unresolved()
        link.symlink_to(target)
        if path.name == physical.name:
            self.conn.execute("DELETE FROM names WHERE input=?", (str(path),))
            with self.subTest("current link"):
                self.assert_unresolved()
        if link.is_dir() and path.parent.samefile(checkout):
            self.resolve_paths(path.parent)
            link.unlink()
            with self.subTest("cached directory"):
                self.assert_unresolved()
        self.conn.execute("UPDATE file_writes SET status='failed' WHERE call_id='rival'")
        self.assertEqual(self.refresh(), valid)

    def test_competitor_through_another_project(self):
        project, checkout, _ = self.linked_checkout()
        other = GitFixture(self.root / "other").root
        self.inputs[0]["other"] = other
        (other / ".siblings").symlink_to(project.parent)
        path = other / ".siblings" / project.name / ".worktrees" / checkout.name / "file"
        self.blocked_through_link(checkout, "file", path, other / ".siblings")

    def test_competitor_through_a_sibling_storage_link(self):
        _, checkout, _ = self.linked_checkout()
        sibling = checkout.parent / "sibling"
        self.project_git.run("worktree", "add", "--detach", str(sibling), "HEAD")
        self.inputs[2]["demo"].append(sibling)
        (sibling / ".worktrees").symlink_to(checkout.parent)
        self.blocked_through_link(checkout, "file", sibling / ".worktrees/branch/file",
                                  sibling / ".worktrees")

    def test_competitor_through_a_project_link(self):
        project, checkout, _ = self.linked_checkout()
        (project / "linked").symlink_to(checkout)
        self.blocked_through_link(checkout, "file", project / "linked/file", project / "linked")

    def test_competitor_through_a_subdirectory_link(self):
        project, checkout, _ = self.linked_checkout(path="part/file")
        (project / "linked").symlink_to(checkout / "part")
        self.blocked_through_link(checkout, "part/file", project / "linked/file", project / "linked")

    def test_competitor_through_a_file_link(self):
        project, checkout, _ = self.linked_checkout()
        (project / "other-name").symlink_to(checkout / "file")
        self.blocked_through_link(checkout, "file", project / "other-name", project / "other-name")

    def test_competitor_with_an_unnormalized_path(self):
        project, checkout, _ = self.linked_checkout()
        write(self.conn, str(checkout / "file"), self.source)
        valid = self.refresh()
        self.assertEqual(valid["author"]["status"], "observed")
        (checkout.parent / "other").mkdir()
        self.rival(checkout.parent / "other/../branch/file")
        self.assert_unresolved()
        self.conn.execute("UPDATE file_writes SET path=? WHERE call_id='rival'",
                          (str(project / "missing/../file"),))
        self.assertEqual(self.refresh(), valid)

    def test_listed_root_inside_the_relative_path(self):
        _, checkout, _ = self.linked_checkout(path="part/file")
        other = GitFixture(self.root / "elsewhere/part").root
        self.inputs[0]["other"] = other
        write(self.conn, str(checkout / "part/file"), self.source)
        valid = self.refresh()
        self.assertEqual(valid["author"]["status"], "observed")
        self.rival(other / "file")
        self.assertEqual(self.refresh(), valid)

    def test_recorded_competitor_survives_moved_parent_alias(self):
        project, checkout, _ = self.linked_checkout()
        link = self.root / "parent"
        link.symlink_to(project.parent)
        self.competing_alias(checkout, link / project.name / ".worktrees" / checkout.name)
        self.assert_unresolved()
        link.unlink()
        link.symlink_to(project)
        self.assert_unresolved()

    def test_competitor_via_verified_project_alias(self):
        project, checkout, logical = self.linked_checkout()
        home = self.root / "home"
        home.mkdir()
        link = home / "d"
        link.symlink_to(project.parent)
        alias = link / project.name / ".worktrees" / checkout.name
        self.assertEqual(alias.resolve(), checkout)
        for directory in (checkout, alias):
            for relative in ("", "file"):
                path = str(directory / relative)
                name = dict(input=path, kind="path", prefix="demo", status="resolved", root=str(project),
                            via="storage", location=str(checkout.parent), worktree=str(checkout), relpath=relative)
                self.conn.execute("INSERT INTO names VALUES(?,?,?)", (path, json.dumps(name), "demo"))

        write(self.conn, str(checkout / "file"), self.source)
        initial = self.refresh()
        self.assertEqual(initial["author"]["status"], "observed")
        self.assertEqual(initial["model_estimate"]["status"], "inferred")
        self.rival(alias / "file")
        for case in ("verified", "directory only", "moved", "project only", "failed"):
            with self.subTest(case=case):
                if case == "directory only":
                    self.conn.execute("DELETE FROM names WHERE input=?", (str(alias / "file"),))
                if case == "moved":
                    link.unlink()
                    link.symlink_to(home / "elsewhere")
                if case == "project only":
                    self.conn.execute("DELETE FROM names WHERE input=?", (str(alias),))
                    path = str(link / project.name)
                    name = dict(input=path, kind="path", prefix="demo", status="resolved", root=str(project),
                                via="root", location=str(project), relpath="")
                    self.conn.execute("INSERT INTO names VALUES(?,?,?)", (path, json.dumps(name), "demo"))
                if case == "failed":
                    self.conn.execute("UPDATE file_writes SET status='failed' WHERE call_id='rival'")
                    self.assertEqual(self.refresh(), initial)
                    continue
                current = self.refresh()
                for key in ("author", "model_estimate"):
                    self.assertEqual(current[key], {"status": "unknown", "reason": "incomplete"})

    def test_project_alias_keeps_the_exact_relative_path(self):
        project, checkout, logical = self.linked_checkout()
        link = self.root / "other-name"
        link.symlink_to(project.parent)
        alias = link / logical.relative_to(project.parent)
        (logical / "nested").symlink_to(".")
        for relative in ("file", "nested/file"):
            with self.subTest(relative=relative):
                self.conn.execute("DELETE FROM tool_calls")
                self.conn.execute("DELETE FROM file_writes")
                path = str(alias / relative)
                # A resolver following the new directory link can return the shortened relative path.
                name = dict(input=path, kind="path", prefix="demo", status="resolved", root=str(project),
                            via="storage", location=str(checkout.parent), worktree=str(checkout), relpath="file")
                self.conn.execute("INSERT INTO names VALUES(?,?,?)", (path, json.dumps(name), "demo"))
                write(self.conn, path, self.source)
                result = self.refresh()
                if relative == "file":
                    self.assertEqual(result["author"]["status"], "observed")
                    self.assertEqual(result["model_estimate"]["status"], "inferred")
                else:
                    # Never credited. Nothing confirmed separates this spelling from the reviewed file.
                    self.assertEqual(result["author"]["reason"], "incomplete")
                    self.assertEqual(result["model_estimate"]["reason"], "incomplete")

    def test_current_storage_link_cannot_override_conflicting_placement(self):
        project, checkout, logical = self.linked_checkout()
        path = str(logical / "file")
        write(self.conn, path, self.source)
        self.assertEqual(self.refresh()["author"]["status"], "observed")
        old = self.root / "old-storage" / checkout.name
        name = dict(input=path, kind="path", prefix="demo", status="resolved", root=str(project),
                    via="storage", location=str(old.parent), worktree=str(old), relpath="file")
        self.conn.execute("INSERT INTO names VALUES(?,?,?)", (path, json.dumps(name), "demo"))
        result = self.refresh()
        for key in ("author", "model_estimate"):
            self.assertEqual(result[key], {"status": "unknown", "reason": "incomplete"})

    def test_removed_branch_and_checkout(self):
        git = GitFixture(self.root / "project")
        (git.root / "file").write_bytes(b"old\n")
        base = git.commit("base", "1700000000 +0000")
        checkout = git.root / ".worktrees/finished"
        git.run("worktree", "add", "-b", "task", str(checkout))
        (checkout / "file").write_bytes(b"new\n")
        git.run("-C", str(checkout), "commit", "-am", "edit",
                env={**git.env, "GIT_AUTHOR_DATE": "1700000006 +0000", "GIT_COMMITTER_DATE": "1700000006 +0000"})
        commit = git.run("rev-parse", "task").strip()
        tree = git.run("rev-parse", "task^{tree}").strip()
        git.run("merge", "--ff-only", "task")
        git.run("worktree", "remove", str(checkout))
        git.run("branch", "-d", "task")
        comparison = dict(status="pinned", base=base, commit=commit,
                          checkout_sha256=sha256(str(checkout).encode()).hexdigest())
        self.detail.update(artifact="impl", comparison=comparison)
        self.detail["revision"]["ref"] = {"tree": tree}
        self.conn.execute("UPDATE task_events SET detail=? WHERE kind='review'", (json.dumps(self.detail),))
        write(self.conn, str(checkout/"file"), self.source, tool="Edit")
        self.inputs = ({"demo": git.root}, {"demo": (git.root, "in-tree")},
                       {"demo": [git.root]}, [self.root], AT+7000)
        self.assertEqual(self.refresh()["author"]["reason"], "incomplete")
        name = dict(prefix="demo", status="resolved", root=str(git.root), worktree=str(checkout))
        self.conn.execute("INSERT INTO names VALUES(?,?,?)", (str(checkout), json.dumps(name), "demo"))
        self.assertEqual(self.refresh()["author"]["base"], base)
        self.assertEqual(self.evidence()["model_estimate"]["status"], "inferred")

    def test_late_codex_sibling_with_timeout(self):
        from support.dashboard_fixtures import add_file, add_session, add_task, add_call
        write(self.conn, self.path, self.source)
        task = "demo-000002"
        add_task(self.conn, task, "demo")
        add_file(self.conn, 2, "codex")
        self.conn.execute("UPDATE files SET extractors=? WHERE file_id=2", (db.extractor_stamp("codex"),))
        add_session(self.conn, 2, "codex", "worker", "demo", AT-500, AT+500)
        add_turn(self.conn, 2, "codex", "worker", "codex-response", 1, AT)
        add_event(self.conn, task, 0, AT-2000, "start", "codex:worker")
        other = self.root/"other"
        git = GitFixture(other)
        (other / "file").write_bytes(b"new\n")
        commit = git.commit("other", "1700000006 +0000")
        detail = json.loads(json.dumps(self.detail))
        detail["revision"]["ref"].update(repository="demo:records", repo="records", commit=commit)
        add_event(self.conn, task, 1, AT+4000, "review", detail=json.dumps(detail))
        add_call(self.conn, 2, "codex", "worker", "codex-response", "patch", AT, "exec")
        self.conn.execute("UPDATE tool_calls SET duration_ms=100 WHERE file_id=2")
        for i, path in enumerate([other/"file", other/"sibling"]):
            for call, at, status in [("patch", AT, "unknown"), ("exec-a", AT+50, "ok")]:
                self.conn.execute("INSERT INTO file_writes VALUES(2,'codex','worker',?,?,?,?,?)",
                                  (call, i, at, str(path), status))
        self.inputs[1]["demo"] = (other, "detached")

        def run():
            attribution.invalidate(self.conn)
            ticks = iter((0, 5))
            rows = attribution.prepare(self.conn, *self.inputs, budget=5, clock=lambda: next(ticks))
            attribution.publish(self.conn, rows)
            self.assertEqual(rows[0].result["author"]["reason"], "timeout")
            self.assertEqual(rows[0].result["model_estimate"]["status"], "inferred")
            return rows[1].result["model_estimate"]

        with patch("obs.decoder.proof.verify", return_value="timeout"):
            self.assertTrue(run()["includes_unlinked_changes"])
            self.assertTrue(run()["includes_unlinked_changes"])
            self.conn.execute("INSERT INTO file_writes VALUES(2,'codex','worker','exec-extra',0,?,?,'ok')",
                              (AT+55, str(other/"sibling")))
            self.assertEqual(run()["reason"], "incomplete")

    def test_cached_mismatch_and_marked_expiry(self):
        write(self.conn, self.path, self.source, content="different")
        negative = self.refresh()
        self.assertEqual(negative["author"]["reason"], "no-match")
        with patch("obs.collect._proof.execute", side_effect=AssertionError):
            self.assertEqual(self.refresh(), negative)
        self.conn.execute("DELETE FROM tool_calls")
        self.conn.execute("DELETE FROM file_writes")
        write(self.conn, self.path, self.source)
        positive = self.refresh()
        self.assertEqual(positive["author"]["status"], "observed")
        self.source.unlink()
        self.assertEqual(db.mark_missing(self.conn, CLAUDE, set(), AT+8000), 1)
        self.assertEqual(self.refresh(), positive)
        self.conn.execute("UPDATE files SET span_stable=0")
        self.assertEqual(self.refresh()["author"]["reason"], "incomplete")
