"""Pinned Git objects and completed-file protocol acceptance, without live stores."""
import copy
import importlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


PRODUCER = r'''
import json
from pathlib import Path
import sys

MODE = MODE_VALUE
CHANGES = CHANGES_VALUE
DROP = DROP_VALUE
REV = Path(__file__).with_name("REVISION").read_text().strip()
BASE = {"schema": "harness-evidence/1", "decoder": {"version": "8", "revision": REV}}
def emit(value):
    wire = json.dumps(value)
    if MODE == "utf8" and value.get("request") == 2 and value.get("file") == 0 and value.get("object") == "file_end":
        sys.stdout.buffer.write(wire.encode() + b"\n\xff\n")
        sys.stdout.buffer.flush()
        return
    if value.get("request", 0) > 1 and value.get("file") == 1 and value.get("object") == "file_start":
        if MODE == "nan":
            wire = wire[:-1] + ', "extra":NaN}'
        elif MODE == "overflow":
            wire = wire[:-1] + ', "extra":1e999}'
        elif MODE == "duplicate_json":
            wire = wire.replace('"request": 2', '"request": 2, "request": 2')
    print(wire, flush=True)

if sys.argv[1] == "capabilities":
    emit({**BASE, "entries": []})
elif sys.argv[1] == "discover":
    emit({**BASE, "object": "root", "path": "root", "harness": "codex"})
    emit({**BASE, "object": "discover_end", "roots": 1, "files": 0})
else:
    for line in sys.stdin:
        request = json.loads(line)
        if MODE == "nonzero":
            sys.exit(4)
        for i, file in enumerate(request["files"]):
            base = {**BASE, "request": request["id"], "file": i}
            start = {**base, "object": "file_start", "key": "file", "path": file["path"],
                     "harness": "codex", "harness_version": None, "place": {},
                     "filename_identity": {"thread": "t", "segment": "s", "basis": "convention"}, "path_facts": None, "replaces": "all"}
            state = {"next_line": 3, "next_offset": 20, "digest": "a" * 64}
            record = {**base, "object": "record", "type": "record", "key": "L2", "line": 2,
                      "offset": 10, "end": 20, "ref": "codex:s#L2", "sha256": "b" * 64,
                      "harness": "codex", "home": ".codex", "profile": None, "store": "sessions",
                      "session": None, "at": None, "role": "metadata", "role_basis": "structure",
                      "kind": "event_msg/task_started", "rule": "structure", "basis": "native",
                      "flags": ["task_started"], "turn_id": "turn-1", "abort_reason": None,
                      "turn_end_message": None, "readable_text": False}
            if not request.get("text"):
                del record["turn_end_message"]
            if MODE == "unparsed":
                record = {key: record[key] for key in ("schema", "decoder", "request", "file", "key", "line", "offset", "end", "ref", "sha256")}
                record.update(object="unparsed", reason="malformed", provisional=False)
            if request["id"] > 1 and i == 1:
                record.update(CHANGES)
                for field in DROP:
                    record.pop(field, None)
            if MODE == "variants":
                record.update(CHANGES)
            if request["id"] == 1:
                record.update(line=1, key="L1", offset=0, end=10)
                state.update(next_line=2, next_offset=10)
            elif MODE == "resume":
                if file.get("state") != {"next_line": 2, "next_offset": 10, "digest": "a" * 64}:
                    sys.exit(7)
                start["replaces"] = {"from_line": 2}
            session = {**base, "object": "session", "key": "session", "header": {},
                       "links": [], "unresolved_forks": []}
            end = {**base, "object": "file_end", "key": "end", "status": "ok",
                   "offset": state["next_offset"], "state": state, "count": 2}
            if request["id"] > 1 and i == 1:
                if MODE == "die":
                    emit(start)
                    sys.exit(5)
                if MODE == "json":
                    print("not JSON", flush=True)
                    sys.exit(0)
                if MODE == "schema":
                    start["schema"] = "harness-evidence/2"
                if MODE == "revision":
                    start["decoder"]["revision"] = "f" * 40
                if MODE == "version":
                    start["decoder"]["version"] = 99
                if MODE == "request":
                    start["request"] += 1
                if MODE == "file":
                    start["file"] = 3
                if MODE == "path":
                    start["path"] = "wrong"
                if MODE == "count":
                    end["count"] = 3
                if MODE == "boolcount":
                    end["count"] = True
                if MODE == "state":
                    end["state"]["digest"] = "bad"
                if MODE == "offset":
                    end["offset"] += 1
                if MODE == "linekey":
                    record["key"] = "L999"
                if MODE == "session":
                    session["header"] = []
                if MODE == "replacement":
                    start["replaces"] = {"from_line": 0}
                if MODE == "missing_meta":
                    del start["harness_version"]
                if MODE == "boundary":
                    start["replaces"] = {"from_line": 2}
                    record.update(key="L1", line=1)
            emit(start)
            emit(record)
            emit(session)
            if MODE != "missing_end" or request["id"] == 1 or i != 1:
                emit(end)
        if MODE == "missing_request" and request["id"] > 1:
            sys.exit(0)
        emit({**BASE, "request": request["id"], "object": "request_end",
              "files": len(request["files"])})
'''


class DecoderTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec("obs.decoder"), "pinned decoder client is absent")
        self.decoder = importlib.import_module("obs.decoder")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.checkout = self.root / "obs"
        self.checkout.mkdir()

    def env(self, **extra):
        return {"PATH": os.environ["PATH"], "HOME": str(self.home), **extra}

    def git(self, repo, *args):
        env = self.env(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
                       GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
                       GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid")
        return subprocess.run(["git", "-C", str(repo), *args], env=env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def producer(self, mode="resume", *, changes=None, drop=()):
        repo = self.root / "hq"
        repo.mkdir()
        self.git(repo, "init", "-q")
        self.assertEqual(Path(self.git(repo, "rev-parse", "--show-toplevel")), repo)
        self.assertTrue(Path(self.git(repo, "rev-parse", "--absolute-git-dir")).is_relative_to(repo))
        package = repo / "tools/harness_evidence"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("")
        (package / "__main__.py").write_text(PRODUCER.replace("MODE_VALUE", repr(mode)).replace("CHANGES_VALUE", repr(changes or {})).replace("DROP_VALUE", repr(drop)))
        (package / "capabilities.json").write_text('{"decoder_version": "8"}\n')
        self.git(repo, "add", ".")
        self.git(repo, "commit", "-qm", "fixture")
        commit = self.git(repo, "rev-parse", "HEAD")
        self.pin(commit)
        return repo, commit

    def pin(self, commit):
        (self.checkout / "harness-evidence.toml").write_text(
            f'commit = "{commit}"\nremote = "https://example.invalid/hq.git"\n')

    def test_pinned_revision_validates_full_commit(self):
        self.pin("a" * 40)
        self.assertEqual(self.decoder.pinned_revision(self.checkout), "a" * 40)
        for invalid in ("HEAD", "a" * 39, "A" * 40, 17):
            self.pin(invalid)
            with self.subTest(invalid=invalid), self.assertRaises(self.decoder.DecoderError):
                self.decoder.pinned_revision(self.checkout)

    def test_resolves_objects_not_working_tree_and_reuses_offline_cache(self):
        repo, commit = self.producer()
        (repo / "tools/harness_evidence/capabilities.json").write_text('dirty')
        root = self.decoder.resolve(self.env(OBS_HQ_GIT=str(repo)), self.checkout)
        self.assertEqual(root, self.checkout / ".cache/harness-evidence" / commit)
        self.assertEqual((root / "harness_evidence/REVISION").read_text().strip(), commit)
        self.assertEqual((root / "harness_evidence/capabilities.json").read_text(), '{"decoder_version": "8"}\n')
        self.assertEqual(self.decoder.resolve(self.env(OBS_HQ_GIT="absent"), self.checkout), root)
        self.assertEqual(list(root.parent.iterdir()), [root])

    def test_archive_ignores_inherited_git_redirects(self):
        repo, commit = self.producer()
        env = self.env(OBS_HQ_GIT=str(repo), GIT_DIR=str(self.root / "wrong"),
                       GIT_WORK_TREE=str(self.root), GIT_INDEX_FILE="wrong", GIT_CONFIG_COUNT="1",
                       GIT_CONFIG_KEY_0="core.bare", GIT_CONFIG_VALUE_0="true")
        resolved = self.decoder.resolve(env, self.checkout)
        self.assertEqual((resolved / "harness_evidence/REVISION").read_text().strip(), commit)

    def test_missing_commit_names_pin_and_setup(self):
        repo, _ = self.producer()
        self.pin("f" * 40)
        with self.assertRaisesRegex(self.decoder.DecoderError, "f{40}.*just setup"):
            self.decoder.resolve(self.env(OBS_HQ_GIT=str(repo)), self.checkout)
        cache = self.checkout / ".cache/harness-evidence"
        self.assertFalse(cache.exists() and list(cache.iterdir()))

    def test_malformed_pin_and_cache_fail_explicitly(self):
        repo, commit = self.producer()
        resolved = self.decoder.resolve(self.env(OBS_HQ_GIT=str(repo)), self.checkout)
        (resolved / "harness_evidence/REVISION").write_text("wrong")
        with self.assertRaises(self.decoder.DecoderError):
            self.decoder.resolve(self.env(OBS_HQ_GIT=str(repo)), self.checkout)
        self.pin("HEAD")
        with self.assertRaises(self.decoder.DecoderError):
            self.decoder.resolve(self.env(OBS_HQ_GIT=str(repo)), self.checkout)

    def test_registry_lookup_preserves_config_but_not_git_redirection(self):
        repo, commit = self.producer()
        config = self.root / "config"
        (config / "tasks").mkdir(parents=True)
        (config / "tasks/projects.toml").write_text(f'[projects]\nhq = "{repo}"\n')
        env = self.env(XDG_CONFIG_HOME=str(config), GIT_DIR="absent")
        root = self.decoder.resolve(env, self.checkout)
        self.assertEqual(root.name, commit)

    def test_completed_file_survives_failure_and_later_files_stay_old(self):
        for mode in ("die", "json", "utf8", "nan", "overflow", "duplicate_json", "schema", "revision", "version",
                     "request", "file", "path", "count", "boolcount", "state", "offset",
                     "linekey", "session", "replacement", "missing_meta", "boundary", "missing_end"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temp:
                # Each producer has one immutable pin and independent held state.
                previous_root = self.root
                self.root = Path(temp)
                repo, _ = self.producer(mode)
                self.root = previous_root
                files = [{"path": name, "size": 20} for name in ("A", "B", "C")]
                with self.decoder.Client(self.env(OBS_HQ_GIT=str(repo)), self.checkout, harnesses=('claude-code', 'codex')) as client:
                    first = client.request(files)
                    old_b, old_c = client.held["B"], client.held["C"]
                    with self.assertRaises(self.decoder.DecoderError):
                        client.request(files)
                    self.assertEqual(client.held["A"].state["next_offset"], 20)
                    self.assertEqual(set(client.held["A"].objects), {"file", "L2", "session"})
                    self.assertIs(client.held["B"], old_b)
                    self.assertIs(client.held["C"], old_c)
                    self.assertEqual(first[1].state["next_offset"], 10)

    def test_resume_echoes_opaque_state_and_applies_decoder_replacement(self):
        repo, _ = self.producer()
        with self.decoder.Client(self.env(OBS_HQ_GIT=str(repo)), self.checkout, harnesses=('claude-code', 'codex')) as client:
            files = [{"path": "A", "size": 20}]
            first = client.request(files)[0]
            result = client.request(files)[0]
            self.assertEqual(set(result.objects), {"file", "L1", "L2", "session"})
            self.assertEqual(result.state, {"next_line": 3, "next_offset": 20, "digest": "a" * 64})
            self.assertEqual(result.offset, 20)
            self.assertEqual(list(result.objects), ["file", "L1", "L2", "session"])
            self.assertEqual(first.state["next_offset"], 10)
            self.assertEqual(set(first.objects), {"file", "L1", "session"})

    def test_missing_request_terminal_preserves_completed_output(self):
        repo, _ = self.producer("missing_request")
        with self.decoder.Client(self.env(OBS_HQ_GIT=str(repo)), self.checkout, harnesses=('claude-code', 'codex')) as client:
            files = [{"path": "A", "size": 20}]
            client.request(files)
            with self.assertRaises(self.decoder.DecoderError):
                client.request(files)
            self.assertEqual(client.held["A"].offset, 20)

    def test_nonzero_exit_and_context_cleanup(self):
        repo, _ = self.producer("nonzero")
        with self.decoder.Client(self.env(OBS_HQ_GIT=str(repo)), self.checkout, harnesses=('claude-code', 'codex')) as client:
            with self.assertRaises(self.decoder.DecoderError):
                client.request([{"path": "A", "size": 20}])
            process = client.process
        self.assertEqual(process.poll(), 4)
        self.assertTrue(process.stdin.closed)
        self.assertTrue(process.stdout.closed)

    def test_one_shot_commands_use_same_pin(self):
        repo, commit = self.producer()
        env = self.env(OBS_HQ_GIT=str(repo))
        self.assertEqual(self.decoder.capabilities(env, self.checkout)["decoder"]["revision"], commit)
        found = self.decoder.discover(env, self.checkout, roots=[], home=self.home, harnesses=('claude-code', 'codex', 'agy', 'unknown'))
        self.assertEqual([item["object"] for item in found], ["root"])

    def test_discovery_rejects_malformed_filename_lookup_facts(self):
        from unittest import mock
        good = {"session_ids": ["T", "friendly-session"], "basis": "convention", "rule": "rollout_name_lookup"}
        for value in (None, {**good, "session_ids": []}, good):
            with self.subTest(accepted=value):
                values = [{"object": "root", "harness": "codex", "aliases": [{"filename_lookup": value, "path_facts": None}]},
                          {"object": "file", "harness": "codex", "filename_lookup": value, "path_facts": None},
                          {"object": "discover_end", "roots": 1, "files": 1}]
                with mock.patch.object(self.decoder, "_once", return_value=values):
                    self.assertEqual(len(self.decoder.discover(self.env(), self.checkout, harnesses=('claude-code', 'codex', 'agy', 'unknown'))), 2)
        for value in ([], "T", {}, {**good, "session_ids": "T"}, {**good, "session_ids": [1]},
                      {**good, "session_ids": ["T", "T"]}, {**good, "session_ids": ["z", "a"]},
                      {**good, "basis": "native"}, {**good, "rule": []}):
            for alias in (False, True):
                with self.subTest(rejected=value, alias=alias):
                    item = {"filename_lookup": value, "path_facts": None}
                    values = ([{"object": "root", "harness": "codex", "aliases": [item]}] if alias else [{"object": "file", "harness": "codex", **item}])
                    values.append({"object": "discover_end", "roots": int(alias), "files": int(not alias)})
                    with mock.patch.object(self.decoder, "_once", return_value=values):
                        with self.assertRaises(self.decoder.DecoderError):
                            self.decoder.discover(self.env(), self.checkout, harnesses=('claude-code', 'codex', 'agy', 'unknown'))
        for item in ({}, None):
            with self.subTest(missing=item):
                values = [{"object": "root", "aliases": [item]},
                          {"object": "discover_end", "roots": 1, "files": 0}]
                with mock.patch.object(self.decoder, "_once", return_value=values):
                    with self.assertRaises(self.decoder.DecoderError):
                        self.decoder.discover(self.env(), self.checkout, harnesses=('claude-code', 'codex', 'agy', 'unknown'))

    def test_all_replacement_discards_prior_lines_and_metadata(self):
        repo, _ = self.producer("restart")
        with self.decoder.Client(self.env(OBS_HQ_GIT=str(repo)), self.checkout, harnesses=('claude-code', 'codex')) as client:
            files = [{"path": "A", "size": 20}]
            first = client.request(files)[0]
            second = client.request(files)[0]
            self.assertEqual(list(second.objects), ["file", "L2", "session"])
            self.assertEqual(first.objects["session"]["request"], 1)
            self.assertEqual(second.objects["session"]["request"], 2)

    def test_path_facts_validate_types_nulls_and_source_refs_on_files_and_aliases(self):
        from unittest import mock
        place = {"harness": "claude-code", "home": "claude", "store": "live", "relpath": "projects/p/P.jsonl"}
        good = {"session": "P", "agent": None, "parent": None, "subagent": False,
                "resume_group": "projects/p", "basis": "convention", "rule": "claude_path_layout",
                "ref": "claude:projects/p/P.jsonl"}
        lookup = {"session_ids": ["P"], "basis": "convention", "rule": "claude_name_lookup"}
        for alias in (False, True):
            def metadata(fact, hint=lookup):
                item = {"place": place, "path_facts": fact, "filename_lookup": hint}
                return ([{"object": "root", "harness": "claude-code", "aliases": [item]}] if alias else
                        [{"object": "file", "harness": "claude-code", **item}])
            def published(values):
                rows = [*values, {"object": "discover_end", "roots": int(alias), "files": int(not alias)}]
                with mock.patch.object(self.decoder, "_once", return_value=rows):
                    return self.decoder.discover(self.env(), self.checkout, harnesses=('claude-code', 'codex', 'agy', 'unknown'))
            with self.subTest(valid=alias):
                try:
                    self.assertEqual(len(published(metadata(good))), 1)
                    self.assertEqual(len(published(metadata(good, {**lookup, "session_ids": []}))), 1)
                except self.decoder.DecoderError as error:
                    self.fail(f'valid version8 naming facts must be accepted: {error}')
            cases = [None, [], {**good, "subagent": 0}, {**good, "subagent": 1},
                     {**good, "session": 1}, {**good, "agent": False}, {**good, "parent": []},
                     {**good, "resume_group": 3}, {**good, "basis": "native"},
                     {**good, "rule": []}, {**good, "ref": 7}, {**good, "ref": "wrong:P"},
                     {**good, "ref": "claude:projects/p/P.jsonl#L1"}]
            cases.extend({key: value for key, value in good.items() if key != missing} for missing in good)
            for fact in cases:
                with self.subTest(alias=alias, malformed=fact):
                    with self.assertRaises(self.decoder.DecoderError):
                        published(metadata(fact))
            for hint in (None, {**lookup, "rule": "rollout_name_lookup"}):
                with self.subTest(alias=alias, wrong_rule=hint):
                    with self.assertRaises(self.decoder.DecoderError):
                        published(metadata(good, hint))
        for harness in ("codex", "unknown"):
            with self.subTest(non_claude=harness):
                item = {"object": "file", "harness": harness, "path_facts": good, "filename_lookup": None}
                rows = [item, {"object": "discover_end", "roots": 0, "files": 1}]
                with mock.patch.object(self.decoder, "_once", return_value=rows):
                    with self.assertRaises(self.decoder.DecoderError):
                        self.decoder.discover(self.env(), self.checkout, harnesses=('claude-code', 'codex', 'agy', 'unknown'))
        for harness in (None, [], True):
            with self.subTest(invalid_context=harness):
                rows = [{"object": "file", "harness": harness, "filename_lookup": None, "path_facts": None},
                        {"object": "discover_end", "roots": 0, "files": 1}]
                with mock.patch.object(self.decoder, "_once", return_value=rows):
                    with self.assertRaises(self.decoder.DecoderError):
                        self.decoder.discover(self.env(), self.checkout, harnesses=('claude-code', 'codex', 'agy', 'unknown'))

    def test_missing_file_start_path_fact_preserves_prior_completed_output(self):
        repo, _ = self.producer("missing_path_facts")
        package = repo / "tools/harness_evidence/__main__.py"
        source = package.read_text().replace('emit(start)\n            emit(record)',
                                           'if request["id"] > 1 and i == 1: start.pop("path_facts")\n            emit(start)\n            emit(record)')
        package.write_text(source)
        self.git(repo, "add", ".")
        self.git(repo, "commit", "-qm", "missing path fact")
        self.pin(self.git(repo, "rev-parse", "HEAD"))
        with self.decoder.Client(self.env(OBS_HQ_GIT=str(repo)), self.checkout, harnesses=('claude-code', 'codex')) as client:
            first = client.request([{"path": name, "size": 20} for name in ("A", "B")])
            with self.assertRaises(self.decoder.DecoderError):
                client.request([{"path": name, "size": 20} for name in ("A", "B")])
            self.assertEqual(client.held["A"].offset, 20)
            self.assertIs(client.held["B"], first[1])

    def test_closed_client_refuses_requests_explicitly(self):
        repo, _ = self.producer()
        with self.decoder.Client(self.env(OBS_HQ_GIT=str(repo)), self.checkout, harnesses=('claude-code', 'codex')) as client:
            client.request([])
        with self.assertRaises(self.decoder.DecoderError):
            client.request([])

    def test_broken_input_pipe_still_closes_and_reaps_without_masking_fault(self):
        repo, _ = self.producer()
        client = self.decoder.Client(self.env(OBS_HQ_GIT=str(repo)), self.checkout, harnesses=('claude-code', 'codex'))
        with self.assertRaises(self.decoder.DecoderError):
            with client:
                client.process.terminate()
                client.process.wait(timeout=5)
                client.request([])
        self.assertIsNotNone(client.process.returncode)
        self.assertTrue(client.process.stdin.closed)
        self.assertTrue(client.process.stdout.closed)

    def assert_rejected_record_preserves_files(self, *, changes=None, drop=()):
        with tempfile.TemporaryDirectory() as temp:
            previous_root = self.root
            self.root = Path(temp)
            try:
                repo, _ = self.producer("record_fault", changes=changes, drop=drop)
            finally:
                self.root = previous_root
            files = [{"path": name, "size": 20} for name in ("A", "B", "C")]
            with self.decoder.Client(self.env(OBS_HQ_GIT=str(repo)), self.checkout, harnesses=('claude-code', 'codex')) as client:
                first = client.request(files)
                snapshots = copy.deepcopy(first)
                with self.assertRaises(self.decoder.DecoderError):
                    client.request(files)
                self.assertEqual(client.held["A"].offset, 20)
                self.assertEqual(list(client.held["A"].objects), ["file", "L2", "session"])
                self.assertIs(client.held["B"], first[1])
                self.assertIs(client.held["C"], first[2])
                self.assertEqual(first, snapshots)

    def test_missing_mandatory_record_fields_preserve_previous_file(self):
        fields = ("type", "harness", "home", "profile", "store", "session", "at", "role",
                  "role_basis", "kind", "rule", "basis", "flags", "turn_id", "abort_reason",
                  "turn_end_message", "readable_text")
        for field in fields:
            with self.subTest(missing=field):
                self.assert_rejected_record_preserves_files(drop=(field,))
        with self.subTest(missing="all normalized fields"):
            self.assert_rejected_record_preserves_files(drop=fields)

    def test_wrong_record_types_and_evidence_provenance_preserve_previous_file(self):
        cases = (
            {"type": "message"}, {"harness": []}, {"home": []}, {"profile": []}, {"store": []},
            {"session": {}}, {"at": []}, {"role": []}, {"role_basis": []}, {"kind": []},
            {"rule": []}, {"rule": "different"}, {"basis": "unrecorded"}, {"flags": [None]},
            {"turn_id": []}, {"abort_reason": []}, {"turn_end_message": []}, {"readable_text": 0},
            {"waits_for_user": "false"}, {"stop_class": []}, {"answer_phase": []},
            {"copy": "sample", "copy_basis": [], "copy_rule": "fixture", "copy_scope": ["A"]},
            {"copy": "sample", "copy_basis": "native", "copy_rule": [], "copy_scope": ["A"]},
            {"copy": "sample", "copy_basis": "native", "copy_rule": "fixture", "copy_scope": [None]},
            {"copy": "sample"}, {"model": {"value": "sample"}}, {"model": {"value": [], "basis": "runtime"}},
            {"origin": {}},
            {"origin": {"native_kind": None, "flags": [], "markers": [{"name": "sample", "lead": [], "joined": None}], "unrecognized_tag": {"lead": False, "joined": False}}},
            {"origin": {"native_kind": None, "flags": [], "markers": [], "unrecognized_tag": {"lead": False, "joined": "false"}}},
            {"conflict": [{"markers": "wrong"}]},
        )
        for changes in cases:
            with self.subTest(changes=changes):
                self.assert_rejected_record_preserves_files(changes=changes)

    def test_valid_record_variants_keep_optional_normalized_evidence(self):
        variants = (
            {"harness": "claude-code", "role": "assistant", "kind": None, "session": None,
             "turn_id": None, "stop_class": None, "answer_phase": None,
             "model": {"value": "model", "basis": "runtime"}, "readable_text": True},
            {"harness": "codex", "role": "tool_call", "waits_for_user": False, "stop_class": "other",
             "turn_id": "turn", "abort_reason": "reason", "turn_end_message": "done",
             "copy": "sample", "copy_basis": "heuristic", "copy_rule": "fixture", "copy_scope": ["A"]},
            {"harness": "claude-code", "role": "unknown", "basis": "heuristic", "role_basis": "conflict", "rule": "conflict",
             "origin": {"native_kind": "sample", "flags": ["meta"], "markers": [{"name": "sample", "lead": "start", "joined": None}], "unrecognized_tag": {"lead": False, "joined": True}},
             "conflict": [{"native_kind": "sample"}, {"markers": [{"name": "sample", "lead": "inside", "joined": "start"}]}]},
        )
        for changes in variants:
            with self.subTest(changes=changes), tempfile.TemporaryDirectory() as temp:
                previous_root = self.root
                self.root = Path(temp)
                try:
                    repo, _ = self.producer("variants", changes=changes)
                finally:
                    self.root = previous_root
                with self.decoder.Client(self.env(OBS_HQ_GIT=str(repo)), self.checkout, harnesses=('claude-code', 'codex')) as client:
                    result = client.request([{"path": "A", "size": 20}])[0]
                    for field, value in changes.items():
                        self.assertEqual(result.objects["L1"][field], value)

    def test_unparsed_rows_and_text_disabled_records_still_validate(self):
        for mode, text in (("unparsed", True), ("resume", False)):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temp:
                previous_root = self.root
                self.root = Path(temp)
                try:
                    repo, _ = self.producer(mode)
                finally:
                    self.root = previous_root
                with self.decoder.Client(self.env(OBS_HQ_GIT=str(repo)), self.checkout, harnesses=('claude-code', 'codex')) as client:
                    result = client.request([{"path": "A", "size": 20}], text=text)[0]
                    self.assertEqual(result.objects["L1"]["object"], "unparsed" if mode == "unparsed" else "record")
                    if not text:
                        self.assertNotIn("turn_end_message", result.objects["L1"])


class FilenameClaimTests(unittest.TestCase):
    def test_zero_byte_batch_preserves_missing_and_alias_claims(self):
        from obs import decoder
        from unittest.mock import patch, MagicMock
        with tempfile.TemporaryDirectory() as home:
            root = Path(home)
            files = [{'harness':'codex','path':str(root/'historical'/'rollout-missing.jsonl'),
                      'read_path':str(root/'archive')},
                     {'harness':'claude-code','path':str(root/'other'/'gone.jsonl')}]
            claim = {'thread':'t','segment':None,'basis':'convention','index_thread':None}
            client = MagicMock()
            client.request.side_effect = [
                {0:decoder.FileOutput({'file':{'harness':'codex','filename_identity':claim},
                    'session':{}},{'next_line':1},0,'vanished')},
                {0:decoder.FileOutput({'file':{'harness':'claude-code','filename_identity':None},
                    'session':{}},{'next_line':1},0,'unreadable')}]
            env = {'PATH':os.environ['PATH'],'HOME':home,'XDG_CONFIG_HOME':home+'/config',
                   'GIT_CONFIG_GLOBAL':'/dev/null','GIT_CONFIG_NOSYSTEM':'1'}
            with patch.object(decoder,'Client') as factory:
                factory.return_value.__enter__.return_value = client
                result = decoder.filename_claims(env,root,files,roots=[],harnesses=('claude-code','codex'))
            self.assertEqual(result,{files[0]['path']:claim,files[1]['path']:None})
            factory.assert_called_once_with(env,root,harnesses=('claude-code','codex'))
            self.assertTrue(factory.return_value.__exit__.called)
            for call, file in zip(client.request.call_args_list,files):
                self.assertEqual(call.args[0],[{'path':file['path'],'size':0,
                    **({'read_path':file['read_path']} if 'read_path' in file else {})}])
                self.assertEqual(call.kwargs,{'roots':[{'harness':file['harness'],
                    'path':str(Path(file['path']).parent)}],'cross_file':False,'text':False})

    def test_malformed_claim_and_record_read_fail_visibly(self):
        from obs import decoder
        from unittest.mock import patch, MagicMock
        valid = {'thread':'t','segment':None,'basis':'convention','index_thread':'t'}
        for claim, offset, extra in (({},0,{}), ({**valid,'index_thread':[]},0,{}),
                                    (valid,2,{}), (valid,0,{'L1':{}})):
            with self.subTest(claim=claim,offset=offset,extra=extra):
                client = MagicMock()
                client.request.return_value = {0:decoder.FileOutput({
                    'file':{'harness':'codex','filename_identity':claim},'session':{},**extra},
                    {'next_line':1},offset,'ok')}
                with patch.object(decoder,'Client') as factory:
                    factory.return_value.__enter__.return_value = client
                    with self.assertRaises(decoder.DecoderError):
                        decoder.filename_claims({},Path('.'),[{'path':'/old/name','harness':'codex'}],roots=[],
                                                harnesses=('claude-code','codex'))


class ReaderNamingHarnessTests(unittest.TestCase):
    def test_naming_refuses_a_harness_outside_the_reader_profile(self):
        from obs import decoder
        from unittest.mock import patch, MagicMock
        with patch.object(decoder, 'Client') as factory:
            factory.return_value.__enter__.return_value = MagicMock()
            with self.assertRaisesRegex(decoder.DecoderError, 'naming harness'):
                decoder.filename_claims({}, Path('.'), [{'path': '/b/transcript_full.jsonl', 'harness': 'agy'}],
                                        roots=[], harnesses=('claude-code', 'codex'))
        factory.assert_called_once_with({}, Path('.'), harnesses=('claude-code', 'codex'))
