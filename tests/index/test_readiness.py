"""obs index-state: contract 2's ready rule over a real index."""
import errno
import hashlib
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from support.index_samples import index_harness
from obs.index import db
from obs.index import readiness
from index.test_db import Stub, line

THREAD = "11111111-1111-4111-8111-111111111111"


def rollout(thread, response="r1"):
    def rec(kind, payload):
        return json.dumps({"timestamp": "2026-09-01T00:00:00Z", "type": kind, "payload": payload}) + "\n"
    return (rec("session_meta", {"id": thread, "cwd": "/checkout"})
            + rec("token_usage_record", {"response_id": response, "usage": {"input_tokens": 10}}))


def base_row(**overrides):
    row = {"path": f"/s/rollout-2026-09-01T00-00-00-{THREAD}.jsonl", "harness": "codex",
           "size": 10, "mtime_ms": 5, "device": 1, "inode": 2, "byte_offset": 10,
           "partial_tail": 0, "indexed_schema": db.FILE_SCHEMA,
           "missing_since_ms": None, "span_sha256": "ab",
           "span_stable": 1, "malformed_lines": 0, "unrecognized": 0,
           "identity": json.dumps({"thread_id": THREAD, "ancestors": [], "conflicts": []})}
    row.update(overrides)
    row.setdefault("extractors", db.extractor_stamp(row["harness"]))
    return row


def naming(rows):
    from obs import decoder
    with tempfile.TemporaryDirectory() as home:
        env = {'PATH':os.environ['PATH'], 'HOME':home, 'XDG_CONFIG_HOME':home+'/config',
               'GIT_CONFIG_GLOBAL':'/dev/null', 'GIT_CONFIG_NOSYSTEM':'1'}
        return decoder.filename_claims(env, Path(__file__).resolve().parents[2], rows, roots=[],
                                       harnesses=('claude-code', 'codex'))


def evaluate(row, observed):
    return readiness.evaluate(row, observed, filename_claim=naming([row])[row['path']])


def state(conn, now, *, filename_claims=None):
    # As `obs index-state` does: filename claims come from the reader profile; agy has none.
    rows = [dict(zip(('path', 'harness'), row)) for row in conn.execute('SELECT path, harness FROM files')
            if row[1] in ('claude-code', 'codex')]
    claims = naming(rows) if filename_claims is None else filename_claims
    return readiness.state(conn, now, filename_claims=claims)


def stat(device=1, inode=2, size=10, mtime_ms=5):
    return SimpleNamespace(st_dev=device, st_ino=inode, st_size=size,
                           st_mtime_ns=mtime_ms * 1_000_000 + 999_999)


class EvaluateTests(unittest.TestCase):
    def test_strict_index_claim_is_independent_of_ordinary_filename_claim(self):
        lower = 'abcdefab-1111-4111-8111-111111111111'
        for name, expected in ((f'rollout-time-{lower}.jsonl',lower),
            (f'rollout-time-{lower}_{THREAD}.jsonl',lower),
            (f'rollout-time-{lower.upper()}.jsonl',None),
            (f'prefix-{lower}.jsonl',None), ('malformed.jsonl',None)):
            with self.subTest(name=name):
                row = base_row(path='/missing/'+name,
                    identity=json.dumps({'thread_id':lower,'ancestors':[],'conflicts':[]}))
                result = evaluate(row,FileNotFoundError(errno.ENOENT,'gone'))
                self.assertEqual(result['identity']['filename_id'],expected)
                self.assertEqual(result['observed_error'],'ENOENT')
                self.assertEqual('identity_mismatch' in result['not_ready'],expected is None)

    def test_a_current_complete_proven_file_is_ready(self):
        record = evaluate(base_row(), stat())
        self.assertEqual((record["ready"], record["not_ready"]), (True, []))
        self.assertEqual(record["indexed_span"], {"length": 10, "sha256": "ab"})
        self.assertEqual(record["observed"], {"device": 1, "inode": 2, "size": 10, "mtime_ms": 5})
        self.assertEqual(record["identity"], {"thread_id": THREAD, "filename_id": THREAD,
                                              "ancestors": [], "conflicts": []})
        self.assertEqual(set(record), {
            "path", "harness", "size", "mtime_ms", "device", "inode", "byte_offset",
            "partial_tail", "indexed_schema", "missing_since_ms", "indexed_span", "observed",
            "observed_error", "malformed_lines", "unrecognized_records", "identity", "ready",
            "not_ready"})
        self.assertIs(record["partial_tail"], False)

    def test_each_condition_yields_its_code_alone(self):
        cases = {
            "index_schema_stale": (base_row(indexed_schema=13), stat()),
            "extractors_stale": (base_row(extractors="old"), stat()),
            "missing": (base_row(missing_since_ms=7), stat()),
            "replaced": (base_row(), stat(inode=3)),
            "modified": (base_row(), stat(mtime_ms=6)),
            "fingerprint_missing": (base_row(span_sha256=None), stat()),
            "observation_unstable": (base_row(span_stable=0), stat()),
            "unread_bytes": (base_row(byte_offset=9), stat()),
            "identity_missing": (base_row(identity=json.dumps(
                {"thread_id": None, "ancestors": [], "conflicts": []}),
                path="/s/rollout-x.jsonl"), stat()),
            "identity_conflict": (base_row(identity=json.dumps(
                {"thread_id": THREAD, "ancestors": [], "conflicts": ["x"]})), stat()),
            "identity_mismatch": (base_row(path="/s/rollout-2026-09-01T00-00-00-"
                                           "22222222-2222-4222-8222-222222222222.jsonl"), stat()),
        }
        for code, (row, observed) in cases.items():
            record = evaluate(row, observed)
            expected = [code] if code != "identity_missing" else ["identity_missing", "identity_mismatch"]
            self.assertEqual(record["not_ready"], expected, code)
            self.assertFalse(record["ready"], code)

    def test_a_partial_tail_also_leaves_bytes_unread(self):
        record = evaluate(base_row(partial_tail=1, byte_offset=8), stat())
        self.assertEqual(record["not_ready"], ["partial_tail", "unread_bytes"])

    def test_a_failed_stat_is_unavailable_with_its_errno_name_and_skips_stat_codes(self):
        for error, name in ((FileNotFoundError(errno.ENOENT, "gone"), "ENOENT"),
                            (PermissionError(errno.EACCES, "denied"), "EACCES")):
            record = evaluate(base_row(), error)
            self.assertEqual((record["not_ready"], record["observed"], record["observed_error"]),
                             (["unavailable"], None, name))

    def test_a_legacy_row_without_device_or_digest(self):
        record = evaluate(base_row(device=None, span_sha256=None, span_stable=0,
                                               indexed_schema=13), stat())
        self.assertEqual(record["not_ready"],
                         ["index_schema_stale", "replaced", "fingerprint_missing"])
        self.assertIsNone(record["indexed_span"])

    def test_codes_follow_the_contract_order(self):
        record = evaluate(
            base_row(indexed_schema=13, extractors="old", missing_since_ms=1, span_sha256=None,
                     partial_tail=1, byte_offset=1, path="/s/x.jsonl",
                     identity=json.dumps({"thread_id": THREAD, "ancestors": [], "conflicts": ["y"]})),
            stat(inode=9, size=11))
        self.assertEqual(record["not_ready"], [code for code in readiness.REASONS
                                               if code in record["not_ready"]])
        self.assertEqual(len(record["not_ready"]), 10)

    def test_claude_rows_carry_no_identity(self):
        record = evaluate(base_row(harness="claude-code", identity=None,
                                               path="/p/a.jsonl"), stat())
        self.assertEqual((record["identity"], record["ready"]), (None, True))

    def test_agy_rows_require_known_role_for_readiness(self):
        ready = readiness.evaluate(base_row(harness="agy", identity=None, role_unknown=0,
                                            path="/brain/s/transcript_full.jsonl"), stat(), filename_claim=None)
        self.assertEqual((ready["identity"], ready["ready"], ready["not_ready"]), (None, True, []))
        unknown = readiness.evaluate(base_row(harness="agy", identity=None, role_unknown=1,
                                              path="/brain/s/transcript_full.jsonl"), stat(), filename_claim=None)
        self.assertEqual((unknown["identity"], unknown["ready"], unknown["not_ready"]),
                         (None, False, ["identity_missing"]))

    def test_diagnostic_counts_do_not_block_readiness(self):
        record = evaluate(base_row(malformed_lines=2, unrecognized=3), stat())
        self.assertEqual((record["malformed_lines"], record["unrecognized_records"], record["ready"]),
                         (2, 3, True))


class StateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.state_dir = self.dir / "obs"
        self.writer = db.open_index(self.state_dir)
        self.addCleanup(lambda: self.writer.close())
        self.store = self.dir / "sessions"
        self.store.mkdir()

    def codex(self, name, thread=THREAD, text=None):
        path = self.store / name
        path.write_text(rollout(thread) if text is None else text)
        index_harness(self.writer, "codex", path, 1)
        return path

    def claude(self, name, text):
        path = self.store / name
        path.write_bytes(text)
        db.index_file(self.writer, "claude-code", path, Stub, 1)
        return path

    def snapshot(self):
        conn = db.open_index_readonly(self.state_dir)
        try:
            return {Path(f["path"]): f for f in state(conn, 42)["files"]}
        finally:
            conn.close()

    def test_contract_header_and_a_ready_codex_rollout(self):
        path = self.codex(f"rollout-2026-09-01T00-00-00-{THREAD}.jsonl")
        conn = db.open_index_readonly(self.state_dir)
        try:
            payload = state(conn, 42)
        finally:
            conn.close()
        self.assertEqual((payload["contract"], payload["schema"], payload["observed_at_ms"]),
                         (2, db.FILE_SCHEMA, 42))
        record = payload["files"][0]
        self.assertEqual((record["ready"], record["not_ready"]), (True, []))
        # Consumers refuse a ready file whose stamp differs from the published schema.
        self.assertEqual(record["indexed_schema"], payload["schema"])
        self.assertEqual(record["indexed_span"]["sha256"],
                         hashlib.sha256(path.read_bytes()).hexdigest())

    def test_symlink_fact_for_regular_alias_and_vanished_paths(self):
        regular = self.claude("regular.jsonl", line("r1").encode())
        alias = self.claude("alias.jsonl", line("r2").encode())
        vanished = self.claude("vanished.jsonl", line("r3").encode())
        target = self.dir / "archived.jsonl"
        alias.rename(target)
        alias.symlink_to(target)
        vanished.unlink()
        db.mark_missing(self.writer, "claude-code", {str(regular)}, 9)

        found = self.snapshot()
        for path, expected in ((regular, False), (alias, True), (vanished, None)):
            with self.subTest(path=path):
                self.assertIn("symlink", found[path])
                self.assertIs(found[path]["symlink"], expected)
        self.assertTrue(found[regular]["ready"])
        self.assertEqual(found[alias]["not_ready"], ["missing"])
        self.assertFalse(found[alias]["ready"])
        self.assertEqual(found[alias]["observed"]["inode"], target.stat().st_ino)
        self.assertEqual(found[vanished]["observed_error"], "ENOENT")

    def test_state_marks_role_unknown_agy_file_not_ready_with_identity_missing(self):
        known = self.store / "known.jsonl"
        known.write_bytes(line("r1").encode())
        db.index_file(self.writer, "agy", known, Stub, 1)
        unknown = self.store / "unknown.jsonl"
        unknown.write_bytes(line("r2").encode())
        db.index_file(self.writer, "agy", unknown, Stub, 1)
        self.writer.execute("UPDATE sessions SET subagent = NULL, interactive = NULL WHERE file_id = 2")
        self.writer.commit()
        files = self.snapshot()
        self.assertEqual((files[known]["ready"], files[known]["not_ready"], files[known]["identity"]),
                         (True, [], None))
        self.assertEqual((files[unknown]["ready"], files[unknown]["not_ready"], files[unknown]["identity"]),
                         (False, ["identity_missing"], None))

    def test_harness_extractor_bump_only_reparses_its_own_files(self):
        paths = {
            "claude-code": self.claude("claude.jsonl", line("r1").encode()),
            "codex": self.codex(f"rollout-a-{THREAD}.jsonl"),
        }
        self.assertTrue(all(file["ready"] for file in self.snapshot().values()))
        versions = {}
        for changed, token in (("claude-code", "claude-test-v2"), ("codex", "codex-test-v2")):
            versions[changed] = (token,)
            with self.subTest(changed=changed), patch.object(db, "_HARNESS_EXTRACTORS", versions):
                files = self.snapshot()
                self.assertEqual({harness: files[path]["not_ready"] for harness, path in paths.items()},
                                 {harness: ["extractors_stale"] if harness == changed else []
                                  for harness in paths})

                results = {
                    "claude-code": db.index_file(self.writer, "claude-code", paths["claude-code"], Stub, 2),
                    "codex": index_harness(self.writer, "codex", paths["codex"], 2),
                }
                for harness, result in results.items():
                    self.assertEqual(result["unchanged"], harness != changed)
                    self.assertEqual(result["bytes"], paths[harness].stat().st_size if harness == changed else 0)
                self.assertTrue(all(file["ready"] for file in self.snapshot().values()))

    def test_stale_partial_missing_unavailable_replaced_and_truncated_files(self):
        stale_schema = self.codex(f"rollout-a-{THREAD}.jsonl")
        stale_extractors = self.codex(f"rollout-b-{THREAD}.jsonl")
        partial = self.codex(f"rollout-c-{THREAD}.jsonl", text=rollout(THREAD) + '{"open":')
        missing = self.codex(f"rollout-d-{THREAD}.jsonl")
        gone = self.codex(f"rollout-e-{THREAD}.jsonl")
        replaced = self.codex(f"rollout-f-{THREAD}.jsonl")
        truncated = self.codex(f"rollout-g-{THREAD}.jsonl")
        self.writer.execute("UPDATE files SET indexed_schema = 13 WHERE path = ?", (str(stale_schema),))
        self.writer.execute("UPDATE files SET extractors = 'old' WHERE path = ?", (str(stale_extractors),))
        db.mark_missing(self.writer, "codex", {str(p) for p in self.store.iterdir() if p != missing}, 9)
        gone.unlink()
        copy = self.dir / "copy"
        shutil.copy2(replaced, copy)
        copy.replace(replaced)
        truncated.write_text(rollout(THREAD)[:20])
        found = self.snapshot()
        self.assertEqual(found[stale_schema]["not_ready"], ["index_schema_stale"])
        self.assertEqual(found[stale_extractors]["not_ready"], ["extractors_stale"])
        self.assertEqual(found[partial]["not_ready"], ["partial_tail", "unread_bytes"])
        self.assertEqual(found[missing]["not_ready"], ["missing"])
        self.assertEqual(found[gone]["not_ready"], ["unavailable"])
        self.assertEqual(found[replaced]["not_ready"], ["replaced"])
        self.assertEqual(found[truncated]["not_ready"], ["modified"])

    def test_a_legacy_row_without_a_fingerprint_is_not_ready(self):
        path = self.codex(f"rollout-a-{THREAD}.jsonl")
        self.writer.execute("UPDATE files SET span_sha256 = NULL, span_stable = 0, device = NULL, "
                            "indexed_schema = 13")
        self.assertEqual(self.snapshot()[path]["not_ready"],
                         ["index_schema_stale", "replaced", "fingerprint_missing"])

    def test_codex_identity_mismatch_and_inherited_parent_meta(self):
        other = "22222222-2222-4222-8222-222222222222"
        mismatch = self.codex(f"rollout-a-{other}.jsonl")
        fork_text = (json.dumps({"timestamp": "2026-09-01T00:00:00Z", "type": "session_meta",
                                 "payload": {"id": other, "forked_from_id": THREAD}}) + "\n"
                     + rollout(THREAD))
        fork = self.codex(f"rollout-b-{other}.jsonl", text=fork_text)
        found = self.snapshot()
        self.assertEqual(found[mismatch]["not_ready"], ["identity_mismatch"])
        self.assertEqual(found[mismatch]["identity"]["filename_id"], other)
        self.assertEqual(found[fork]["not_ready"], [])
        self.assertEqual(found[fork]["identity"]["ancestors"], [THREAD])

    def test_codex_continuation_segment_claims_its_first_uuid(self):
        # Codex 0.165+ continues a thread in rollout-<ts>-<thread>_<segment>.jsonl, whose
        # session_meta records <thread>; the segment UUID appears nowhere in the content.
        other = "22222222-2222-4222-8222-222222222222"
        segment = "33333333-3333-7333-8333-333333333333"
        continuation = self.codex(f"rollout-2026-09-01T01-00-00-{THREAD}_{segment}.jsonl")
        misnamed = self.codex(f"rollout-2026-09-01T02-00-00-{other}_{THREAD}.jsonl")
        found = self.snapshot()
        self.assertEqual((found[continuation]["ready"], found[continuation]["not_ready"]), (True, []))
        self.assertEqual(found[continuation]["identity"]["filename_id"], THREAD)
        self.assertEqual(found[misnamed]["not_ready"], ["identity_mismatch"])
        self.assertEqual(found[misnamed]["identity"]["filename_id"], other)

    def test_codex_unrelated_second_session_meta_is_an_identity_conflict(self):
        stranger = "44444444-4444-4444-8444-444444444444"
        text = rollout(THREAD) + rollout(stranger).splitlines(keepends=True)[0]
        path = self.codex(f"rollout-c-{THREAD}.jsonl", text=text)
        record = self.snapshot()[path]
        self.assertEqual(record["not_ready"], ["identity_conflict"])
        self.assertEqual(record["identity"]["conflicts"], [stranger])

    def test_an_empty_claude_file_is_ready_with_the_empty_digest(self):
        path = self.claude("a.jsonl", b"")
        record = self.snapshot()[path]
        self.assertEqual((record["ready"], record["indexed_span"]),
                         (True, {"length": 0, "sha256": hashlib.sha256(b"").hexdigest()}))

    def test_a_same_stat_rewrite_is_ready_but_fails_the_consumer_digest_check(self):
        # stat cannot see this rewrite; the consumer's own hash must.
        path = self.claude("a.jsonl", (line("r1") + line("r2")).encode())
        info = path.stat()
        with open(path, "r+b") as handle:
            handle.write(line("r8").encode())
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        record = self.snapshot()[path]
        self.assertTrue(record["ready"])
        live = hashlib.sha256(path.read_bytes()[:record["indexed_span"]["length"]]).hexdigest()
        self.assertNotEqual(live, record["indexed_span"]["sha256"])

    def test_unusual_paths_round_trip_through_json(self):
        path = self.claude("späce dir é.jsonl", line("r1").encode())
        conn = db.open_index_readonly(self.state_dir)
        try:
            text = json.dumps(state(conn, 1))
        finally:
            conn.close()
        self.assertEqual(json.loads(text)["files"][0]["path"], str(path))

    def test_two_reads_of_an_unchanged_index_print_the_same_files(self):
        self.codex(f"rollout-b-{THREAD}.jsonl")
        self.codex(f"rollout-a-{THREAD}.jsonl")
        conn = db.open_index_readonly(self.state_dir)
        try:
            first, second = state(conn, 1), state(conn, 2)
        finally:
            conn.close()
        self.assertEqual(json.dumps(first["files"]), json.dumps(second["files"]))
        self.assertEqual([f["path"] for f in first["files"]],
                         sorted(f["path"] for f in first["files"]))

    def test_reads_one_snapshot_and_never_writes(self):
        self.claude("a.jsonl", line("r1").encode())
        self.writer.close()
        database = self.state_dir / "index.sqlite"
        before = hashlib.sha256(database.read_bytes()).hexdigest()
        conn = db.open_index_readonly(self.state_dir)
        try:
            with patch.object(db, "read_snapshot", wraps=db.read_snapshot) as snapshot:
                state(conn, 1)
            snapshot.assert_called_once_with(conn)
        finally:
            conn.close()
        self.assertEqual(hashlib.sha256(database.read_bytes()).hexdigest(), before)
        self.writer = db.open_index(self.state_dir)

    def test_an_open_write_transaction_neither_blocks_nor_leaks(self):
        self.claude("a.jsonl", line("r1").encode())
        self.writer.execute("BEGIN IMMEDIATE")
        self.writer.execute("INSERT INTO files (harness, path, inode, size, mtime_ms, indexed_at_ms) "
                            "VALUES ('claude-code', '/uncommitted', 1, 1, 1, 1)")
        try:
            paths = [p.name for p in self.snapshot()]
        finally:
            self.writer.execute("ROLLBACK")
        self.assertEqual(paths, ["a.jsonl"])

    def test_render_lists_each_file_and_the_ready_count(self):
        self.claude("a.jsonl", line("r1").encode())
        conn = db.open_index_readonly(self.state_dir)
        try:
            text = readiness.render(state(conn, 1))
        finally:
            conn.close()
        self.assertIn("ready", text.splitlines()[0])
        self.assertTrue(text.rstrip().endswith("ready 1/1"))

    def test_unrecognized_records_sum_unknown_kinds_from_a_real_index(self):
        extra = "".join(
            json.dumps({"timestamp": "2026-09-01T00:00:01Z", "type": kind, "payload": {}}) + "\n"
            for kind in ("mystery_a", "mystery_a", "mystery_b")
        ) + "not json\n"
        noisy = self.codex(f"rollout-a-{THREAD}.jsonl", text=rollout(THREAD) + extra)
        clean = self.codex(f"rollout-b-{THREAD}.jsonl")
        found = self.snapshot()
        self.assertEqual((found[noisy]["unrecognized_records"], found[noisy]["malformed_lines"],
                          found[noisy]["ready"]), (3, 1, True))
        self.assertEqual(found[clean]["unrecognized_records"], 0)

    def test_missing_paths_keep_filename_and_recorded_identity_distinct(self):
        from obs import decoder
        # Historical logical path outside configured roots, and a readable archive alias.
        path = self.dir/f'historical/rollout-time-{THREAD}.jsonl'
        alias = self.dir/'archive-copy'
        alias.touch()
        self.writer.execute("INSERT INTO files (harness,path,inode,size,mtime_ms,indexed_at_ms,parser_state) VALUES ('codex',?,1,0,1,1,?)",
            (str(path),json.dumps({'identity':{'thread_id':'recorded','ancestors':['ancestor'],'conflicts':[]},
                                  'decoder':{'identity':{'thread_id':'opaque'}}})))
        env = {'PATH':os.environ['PATH'],'HOME':str(self.dir),'XDG_CONFIG_HOME':str(self.dir/'config'),
               'GIT_CONFIG_GLOBAL':'/dev/null','GIT_CONFIG_NOSYSTEM':'1'}
        rows = [{'path':str(path),'harness':'codex','read_path':str(alias)}]
        claims = decoder.filename_claims(env,Path(__file__).resolve().parents[2],rows,
                    roots=[{'harness':'codex','path':str(self.store)}],harnesses=('claude-code','codex'))
        self.assertEqual(claims[str(path)]['index_thread'],THREAD)
        payload = state(self.writer,42,filename_claims=claims)
        record = payload['files'][0]
        self.assertEqual(record['identity'],{'thread_id':'recorded','filename_id':THREAD,
                                            'ancestors':['ancestor'],'conflicts':[]})
        self.assertEqual(record['observed_error'],'ENOENT')
        self.assertIn('identity_mismatch',record['not_ready'])


class DecodedHarnessReadinessTests(unittest.TestCase):
    def test_agy_rows_need_no_reader_claim_while_codex_rows_still_require_one(self):
        with tempfile.TemporaryDirectory() as name:
            conn = db.open_index(Path(name) / "obs")
            try:
                for harness, path in (("agy", Path(name) / "brain/a/transcript_full.jsonl"),
                                      ("codex", Path(name) / f"rollout-x-{THREAD}.jsonl")):
                    conn.execute("INSERT INTO files (harness,path,inode,size,mtime_ms,indexed_at_ms,parser_state,indexed_schema)"
                                 " VALUES (?,?,1,0,1,1,'{}',?)", (harness, str(path), db.FILE_SCHEMA))
                codex_path = str(Path(name) / f"rollout-x-{THREAD}.jsonl")
                payload = readiness.state(conn, 42, filename_claims={codex_path: None})
                self.assertEqual({row["harness"]: row["identity"] is None for row in payload["files"]},
                                 {"agy": True, "codex": False})
                with self.assertRaises(KeyError):
                    readiness.state(conn, 42, filename_claims={})
            finally:
                conn.close()
