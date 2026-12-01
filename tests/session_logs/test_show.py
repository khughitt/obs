"""`session-logs show`: targets and views, bounds, links, changed lines and outcomes,
replayed against the vendored fixtures (cases SL2, SL3, SL8, SL9 and SL10B)."""
import json
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from unittest import mock
import uuid

from obs.session_logs import _show as sw
from support.session_logs_harness import FIXTURES, build_index, cli_env, materialize, ref_of, run_cli

CA_ID = "c0000000-0000-4000-8000-00000000000a"
CF_ID = "c0000000-0000-4000-8000-00000000000f"
XA_ID = "01900000-0000-7000-8000-0000000000a2"
XP_ID = "01900000-0000-7000-8000-0000000000a1"
XC_ID = "01900000-0000-7000-8000-0000000000c1"
AG_SESSION = "agent-a0000000000000b01"
SDK = "captures/sdk-stream.jsonl"  # as given, relative to FIXTURES


def file_ref(short):
    """A store file's ref, without a line."""
    return ref_of(f"{short}:1").rsplit("#L", 1)[0]


def walk_keys(value):
    if isinstance(value, dict):
        for key, inner in value.items():
            yield key
            yield from walk_keys(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from walk_keys(inner)


class ShowTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.state = self.tmp / "state"

    def home(self, name):
        return materialize(name, self.tmp)

    def env(self, home):
        return cli_env(home, self.state, None)

    def index(self, home):
        build_index(self, home, self.state, int(time.time() * 1000))

    def cli(self, args, env, cwd=None):
        return run_cli(["show", *args], env, cwd or self.tmp)

    def show(self, args, env, cwd=None):
        """A completed run's objects and its coverage."""
        code, objects, stderr = self.cli(args, env, cwd)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(objects[-1]["type"], "coverage")
        return objects[:-1], objects[-1]

    def outcome(self, cov):
        return cov["outcome"], cov["outcome_basis"]


class Targets(ShowTest):
    def test_show_record_ref_prints_its_turn_with_pairs(self):
        """SL2: CA:4#0's turn, then every record of it, each call followed by its result."""
        env = self.env(self.home("home"))
        objects, cov = self.show([ref_of("CA:4#0")], env)
        turn, records = objects[0], objects[1:]
        self.assertEqual((turn["type"], turn["turn"]), ("turn", ref_of("CA:1")))
        self.assertEqual({o["type"] for o in records}, {"record"})
        self.assertEqual([o["ref"] for o in records], [ref_of(s) for s in (
            "CA:1", "CA:2", "CA:3#0", "CA:4#0", "CA:7#0", "CA:5#0", "CA:6#0", "CA:8#0", "CA:9#0",
            "CA:11#0", "CA:12#0", "CA:13")])  # the request blob CA:10 is collapsed
        by_ref = {o["ref"]: o for o in records}
        self.assertEqual(by_ref[ref_of("CA:4#0")]["call"]["peer"], ref_of("CA:7#0"))
        self.assertTrue(by_ref[ref_of("CA:7#0")]["call"]["is_error"])
        self.assertEqual(self.outcome(cov), ("found", "readable_record"))
        self.assertEqual(cov["target"]["line"]["state"], "present")
        self.assertEqual(cov["limits"]["limit"], 500)
        objects, _cov = self.show([ref_of("CA:4#0"), "--copies"], env)
        self.assertIn(ref_of("CA:10#1"), [o.get("ref") for o in objects])

    def test_show_session_view_orders_candidates(self):
        """Own first, then child, then the own file's turns; a file ref gives the same."""
        env = self.env(self.home("home"))
        objects, cov = self.show([CA_ID], env)
        self.assertEqual([o["type"] for o in objects], ["session", "session", "turn", "turn"])
        self.assertEqual([(o["ref"], o["relation"]) for o in objects[:2]],
                         [(file_ref("CA"), "own"), (file_ref("AG"), "child")])
        self.assertEqual([o["turn"] for o in objects[2:]], [ref_of("CA:1"), ref_of("CA:14")])
        self.assertEqual(objects[1]["lines"], 4)  # the child is read for its session object
        self.assertEqual(self.outcome(cov), ("found", "readable_file"))
        self.assertEqual(cov["sessions"], {"count": 1, "items": [{"id": CA_ID, "candidates": 2,
                                                                   "own": 1}]})
        self.assertEqual(cov["limits"]["limit"], 200)
        same, _cov = self.show([file_ref("CA")], env)
        self.assertEqual(same, objects)

    def test_show_lines_and_explicit_file(self):
        """SL9's capture as an explicit file: a line view, then a record ref's turn."""
        env = self.env(self.home("home"))
        objects, cov = self.show(["--file", SDK, "--lines", "4-5"], env, cwd=FIXTURES)
        self.assertEqual([o["ref"] for o in objects],
                         [ref_of("SDK:4#0", SDK), ref_of("SDK:5#0", SDK)])
        self.assertEqual({o["type"] for o in objects}, {"record"})
        self.assertEqual(self.outcome(cov), ("found", "readable_file"))
        self.assertEqual(cov["roots"], [])
        objects, cov = self.show([f"file:{SDK}#L4"], env, cwd=FIXTURES)
        self.assertEqual((objects[0]["type"], objects[0]["turn"]), ("turn", ref_of("SDK:2", SDK)))
        self.assertEqual([o["ref"] for o in objects[1:]], [ref_of(s, SDK) for s in (
            "SDK:2#0", "SDK:8#0", "SDK:3#0", "SDK:9#0", "SDK:4#0", "SDK:7#0", "SDK:5#0",
            "SDK:6#0", "SDK:10")])
        self.assertEqual(self.outcome(cov), ("found", "readable_record"))
        objects, _cov = self.show(["--file", SDK], env, cwd=FIXTURES)
        self.assertEqual([o["type"] for o in objects], ["session", "turn"])
        self.assertNotIn("relation", objects[0])
        self.assertEqual(objects[0]["store"], "explicit")

    def test_explicit_agy_transcript_and_targets_refuse_naming_obs_b09712(self):
        from obs import decoder
        from support.agy_store import SESSION, build
        home = self.home("home")
        env = self.env(home)
        _, paths, _ = build(home / ".gemini" / "antigravity-cli",
                            decoder.capabilities(env, FIXTURES.parents[2]), self.tmp)
        for cmd in (["show", "--file", str(paths[0])],
                    ["search", "--file", str(paths[0]), "Run"],
                    ["show", SESSION],
                    ["search", "--session", SESSION, "Run"]):
            code, objects, stderr = run_cli(cmd, env, self.tmp)
            self.assertEqual((code, objects), (1, []), f"{cmd}: {stderr}")
            err = json.loads(stderr)["error"]
            self.assertEqual(err["kind"], "unsupported_harness")
            self.assertIn("obs-b09712", err["detail"])
        for cmd in (["show", f"agy:{SESSION}"],
                    ["show", f"agy:brain/{SESSION}/.system_generated/logs/transcript_full.jsonl"],
                    ["search", "--home", "agy", "Run"]):
            code, objects, stderr = run_cli(cmd, env, self.tmp)
            self.assertEqual((code, objects), (2, []))
            self.assertIn("obs-b09712", stderr)
        other = self.tmp / "unknown.jsonl"
        other.write_text('{"unrelated": true}\n')
        code, objects, stderr = run_cli(["show", "--file", str(other)], env, self.tmp)
        self.assertEqual((code, objects), (1, []))
        self.assertEqual(json.loads(stderr)["error"]["kind"], "unknown_format")

    def test_a_continuation_segments_file_ref_is_its_threads_own_file(self):
        """A Codex 0.165+ continuation `rollout-<ts>-<thread>_<segment>` is named for its
        thread by the first UUID, so its file ref resolves to that thread's own file."""
        home = self.home("home")
        base = home / ".codex" / "sessions" / "2026" / "10" / "08" / Path(file_ref("XP")).name
        meta = base.read_text().splitlines()[0]
        name = base.name.removesuffix(".jsonl") + "_01900000-0000-7000-8000-0000000000a7.jsonl"
        (base.parent / name).write_text(meta + "\n")
        target = f"codex:sessions/2026/10/08/{name}"
        objects, cov = self.show([target], self.env(home))
        self.assertEqual([(o["ref"], o["relation"]) for o in objects if o["type"] == "session"],
                         [(target, "own")])
        self.assertEqual(self.outcome(cov), ("found", "readable_file"))

    def test_a_threads_segments_are_shown_as_parts_not_divergent_copies(self):
        """A thread's base and its continuation segment are both its own files, with or
        without an index: neither is divergent and no segment line is hidden as a copy, even
        where it equals the base's line at the same number."""
        home = self.home("home")
        base = home / ".codex" / "sessions" / "2026" / "10" / "08" / Path(file_ref("XP")).name
        name = f"rollout-2026-10-08T12-00-00-{XP_ID}_01900000-0000-7000-8000-0000000000a7.jsonl"
        (base.parent / name).write_text("".join(base.read_text().splitlines(keepends=True)[:3]))
        env = self.env(home)
        for indexed in (False, True):
            with self.subTest(indexed=indexed):
                if indexed:
                    self.index(home)
                objects, cov = self.show([XP_ID], env)
                sessions = [o for o in objects if o["type"] == "session" and o["relation"] == "own"]
                self.assertEqual([(o["ref"], o["relation"], o.get("divergent")) for o in sessions],
                                 [(file_ref("XP"), "own", None),
                                  (f"codex:sessions/2026/10/08/{name}", "own", None)])
                self.assertNotIn("duplicate_file", cov["copies"]["by_kind"])

    def test_turn_view_of_a_session(self):
        """--turn: every turn of the target, each followed by its records, and no session
        objects (they belong to the session view)."""
        objects, _cov = self.show([CA_ID, "--turn"], self.env(self.home("home")))
        types = [o["type"] for o in objects]
        self.assertEqual(types.count("turn"), 2)
        self.assertNotIn("session", types)
        self.assertEqual((objects[0]["turn"], objects[1]["ref"]), (ref_of("CA:1"), ref_of("CA:1")))
        second = types.index("turn", 1)
        self.assertEqual(objects[second]["turn"], ref_of("CA:14"))
        self.assertEqual([o["ref"] for o in objects[second + 1:]],
                         [ref_of(s) for s in ("CA:14", "CA:15", "CA:16", "CA:17#0", "CA:18#0",
                                              "CA:19#0")])

    def test_several_own_files_are_read_in_root_order(self):
        """A later root's identical lines collapse as duplicate_file; files that differ
        are both marked divergent."""
        home = self.home("home")
        archived = home / ".codex" / "archived_sessions" / Path(file_ref("XA")).name
        live = home / ".codex" / "sessions" / "2026" / "09" / "20" / archived.name
        live.parent.mkdir(parents=True)
        shutil.copy2(archived, live)
        live_ref = f"codex:sessions/2026/09/20/{archived.name}"
        objects, cov = self.show([XA_ID], self.env(home))
        sessions = [o for o in objects if o["type"] == "session"]
        self.assertEqual([(o["ref"], o["relation"]) for o in sessions],
                         [(live_ref, "own"), (file_ref("XA"), "own")])
        self.assertFalse(any(o.get("divergent") for o in sessions))
        turns = [o for o in objects if o["type"] == "turn"]
        self.assertTrue(turns)
        self.assertTrue(all(o["turn"].startswith(live_ref) for o in turns))
        self.assertGreater(cov["copies"]["by_kind"]["duplicate_file"], 0)
        with archived.open("a") as handle:
            handle.write('{"type":"event_msg","timestamp":"2026-09-20T10:00:00.000Z",'
                         '"payload":{"type":"token_count"}}\n')
        objects, _cov = self.show([XA_ID], self.env(home))
        sessions = [o for o in objects if o["type"] == "session"]
        self.assertEqual([o.get("divergent") for o in sessions], [True, True])


class Links(ShowTest):
    def test_show_links_adds_bindings(self):
        """SL8 and SL3: one hop to the linked session, with the binding records."""
        env = self.env(self.home("home"))
        plain, _cov = self.show([AG_SESSION], env)
        self.assertNotIn(file_ref("CA"), [o.get("ref") for o in plain])
        self.assertFalse([o for o in plain if o["type"] == "record"])
        objects, cov = self.show([AG_SESSION, "--links"], env)
        sessions = {o["ref"]: o for o in objects if o["type"] == "session"}
        self.assertIn(file_ref("CA"), sessions)
        self.assertEqual(sessions[file_ref("CA")]["linked"],
                         {"kind": "child_to_parent", "from": file_ref("AG")})
        records = [o for o in objects if o["type"] == "record"]
        self.assertEqual([o["ref"] for o in records], [ref_of("CA:11#0"), ref_of("CA:12#0")])
        self.assertEqual({o["binding"] for o in records}, {"parent_to_child"})
        self.assertEqual(self.outcome(cov), ("found", "readable_file"))
        objects, _cov = self.show([XC_ID, "--links"], env)
        self.assertIn(file_ref("XP"), [o["ref"] for o in objects if o["type"] == "session"])
        self.assertEqual([o["line"] for o in objects if o["type"] == "record"], [7, 8])
        self.assertTrue(all(o["ref"].startswith(file_ref("XP")) for o in objects
                            if o["type"] == "record"))
        # From the parent's side, the binding records are its own.
        objects, _cov = self.show([CA_ID, "--links"], env)
        self.assertEqual([o["ref"] for o in objects if o["type"] == "record"],
                         [ref_of("CA:11#0"), ref_of("CA:12#0")])
        self.assertEqual(len([o for o in objects if o["type"] == "session"]), 2)  # AG once

    def test_links_reuse_files_already_read(self):
        """Fix round 1 (minor 1): under --links a file the view already read (CA's child AG)
        is not read again."""
        env = self.env(self.home("home"))
        opened = []
        real = sw.load

        def counted(group, roots, client, facts=None, raw=False):
            opened.extend(str(entry.place.relpath) for entry in group)
            return real(group, roots, client, facts, raw=raw)
        with mock.patch.object(sw, "load", counted):
            objects = list(sw.show(CA_ID, sw.ShowOptions(links=True), env, int(time.time() * 1000)))
        self.assertEqual(sorted(opened), sorted({file_ref("CA").split(":", 1)[1],
                                                 file_ref("AG").split(":", 1)[1]}))
        self.assertEqual([o["ref"] for o in objects if o["type"] == "record"],
                         [ref_of("CA:11#0"), ref_of("CA:12#0")])


class Outcomes(ShowTest):
    def test_show_never_not_found(self):
        """SL10B: an id with no candidate and no index is unknown, and so is one with an
        index; show never answers not_found."""
        objects, cov = self.show([CF_ID], self.env(self.home("degraded")))
        self.assertEqual(objects, [])
        self.assertEqual(self.outcome(cov), ("unknown", "index_absent"))
        home = self.home("home")
        self.index(home)
        objects, cov = self.show([str(uuid.uuid4())], self.env(home))
        self.assertEqual(objects, [])
        self.assertEqual(cov["index"]["state"], "used")
        self.assertEqual(self.outcome(cov), ("unknown", "no_candidate"))

    def test_show_changed_and_absent_lines(self):
        """A line past the end is line_absent; a hash mismatch is line_changed, the
        current line still shown and marked."""
        env = self.env(self.home("home"))
        objects, cov = self.show([ref_of("CA:99")], env)
        self.assertEqual(objects, [])
        self.assertEqual(self.outcome(cov), ("unknown", "line_absent"))
        objects, cov = self.show([ref_of("CA:4#0"), "--expect-sha256", "0000"], env)
        self.assertEqual(self.outcome(cov), ("unknown", "line_changed"))
        (line,) = [o for o in objects if o.get("ref") == ref_of("CA:4#0")]
        self.assertEqual((line["line_changed"], line["expected_sha256"]), (True, "0000"))
        self.assertEqual(cov["target"]["line"]["state"], "changed")
        objects, cov = self.show([ref_of("CA:4#0"), "--expect-sha256", line["sha256"].upper()], env)
        self.assertEqual(self.outcome(cov), ("found", "readable_record"))
        self.assertFalse([o for o in objects if "line_changed" in o])

    def test_unparsed_target_line_and_missing_block(self):
        env = self.env(self.home("degraded"))
        objects, cov = self.show([ref_of("CD:2")], env)
        self.assertEqual([(o["type"], o["ref"]) for o in objects], [("unparsed", ref_of("CD:2"))])
        self.assertEqual(self.outcome(cov), ("unknown", "line_unparsed"))
        env = self.env(self.home("home"))
        objects, cov = self.show([ref_of("CA:4#7")], env)
        self.assertEqual(objects, [])
        self.assertEqual(self.outcome(cov), ("unknown", "block_absent"))

    def test_an_id_with_only_an_alias_is_alias_not_read(self):
        """Fix round 1 (minor 2): the id and its file ref give the same basis."""
        home = self.home("home")
        alias_id = "c0000000-0000-4000-8000-0000000000aa"
        link = home / ".claude" / "projects" / "-w-alpha" / f"{alias_id}.jsonl"
        link.symlink_to(home / file_ref("CA").replace("claude:", ".claude/", 1))
        for target in (alias_id, f"claude:projects/-w-alpha/{alias_id}.jsonl"):
            objects, cov = self.show([target], self.env(home))
            self.assertEqual([(o["type"], o["relation"]) for o in objects], [("session", "alias")])
            self.assertEqual(self.outcome(cov), ("unknown", "alias_not_read"), target)

    def test_only_a_trailing_line_suffix_makes_a_record_ref(self):
        """Fix round 1 (minor 5)."""
        self.assertEqual(sw.parse_target("claude:projects/-w-a/a#Lb.jsonl").kind, "file")
        self.assertEqual(sw.parse_target("file:a#L3x.jsonl").kind, "explicit")
        self.assertEqual(sw.parse_target("file:a.jsonl#L3#1"), sw.Target(
            "explicit_record", "file:a.jsonl#L3#1", path="a.jsonl", line=3, block=1))

    def test_changed_file_is_marked(self):
        """Read a candidate whose indexed prefix changed and mark the mismatch."""
        home = self.home("home")
        self.index(home)
        path = home / file_ref("CA").replace("claude:", ".claude/", 1)
        data = path.read_bytes()
        path.write_bytes(data.replace(b"Please park", b"PLEASE park", 1))
        objects, cov = self.show([CA_ID], self.env(home))
        self.assertEqual(objects[0]["state"], "changed")
        self.assertEqual(cov["files"]["changed"]["items"], [file_ref("CA")])
        self.assertEqual(self.outcome(cov), ("found", "readable_file"))

    def test_missing_own_file_without_copy_is_unknown(self):
        home = self.home("home")
        self.index(home)
        path = home / file_ref("CA").replace("claude:", ".claude/", 1)
        path.unlink()
        objects, cov = self.show([CA_ID], self.env(home))
        own = [o for o in objects if o["type"] == "session" and o["relation"] == "own"]
        self.assertEqual([o["state"] for o in own], ["missing"])
        self.assertFalse([o for o in objects if o["type"] == "turn"])
        self.assertEqual(self.outcome(cov), ("unknown", "missing_without_copy"))
        self.assertEqual(cov["files"]["missing"]["items"][0]["routes"], ["file", "replay"])


class Bounds(ShowTest):
    def test_limits_cap_the_views_units(self):
        env = self.env(self.home("home"))
        objects, cov = self.show([CA_ID, "-n", "1"], env)
        self.assertEqual([o["type"] for o in objects], ["session", "session", "turn"])
        self.assertTrue(cov["limits"]["hit"])
        objects, cov = self.show([ref_of("CA:4#0"), "--limit", "2"], env)
        self.assertEqual([o["type"] for o in objects], ["turn", "record", "record"])
        self.assertEqual(cov["limits"], {"limit": 2, "hit": True, "text_bytes": 2000,
                                         "raw_bytes": 16384})
        objects, cov = self.show([ref_of("CA:4#0"), "--no-limit", "--raw", "--raw-bytes", "10",
                                  "--text-bytes", "5"], env)
        record = next(o for o in objects if o.get("ref") == ref_of("CA:1"))
        self.assertEqual(len(record["raw"]), 10)
        self.assertTrue(record["raw_truncated"] and record["truncated"])
        self.assertEqual(len(record["text"].encode()), 5)
        self.assertIsNone(cov["limits"]["limit"])

    def test_record_ref_beyond_the_limit_is_still_shown(self):
        """Fix round 1 (Important): the limit windows the turn around the target line,
        whose records are always shown, and coverage records the cut."""
        env = self.env(self.home("home"))
        objects, cov = self.show([ref_of("CA:13"), "--limit", "2"], env)
        self.assertEqual([o.get("ref") for o in objects[1:]], [ref_of("CA:12#0"), ref_of("CA:13")])
        self.assertTrue(cov["limits"]["hit"])
        self.assertEqual(cov["target"]["turn_cut"],
                         {"records": 12, "shown": 2, "before": 10, "after": 0})
        self.assertEqual(self.outcome(cov), ("found", "readable_record"))
        objects, cov = self.show([ref_of("CA:9"), "--limit", "1", "--expect-sha256", "0000"], env)
        (line,) = objects[1:]
        self.assertEqual((line["ref"], line["line_changed"]), (ref_of("CA:9#0"), True))
        self.assertEqual(self.outcome(cov), ("unknown", "line_changed"))
        self.assertEqual(cov["target"]["turn_cut"], {"records": 12, "shown": 1, "before": 8,
                                                     "after": 3})
        # A line holding more records than the limit is still shown whole.
        objects, cov = self.show([ref_of("CA:10#1"), "-n", "1"], env)
        self.assertEqual([o["ref"] for o in objects[1:]],
                         [ref_of("CA:10#0"), ref_of("CA:10#1"), ref_of("CA:10#2")])
        objects, cov = self.show([ref_of("CA:4#0")], env)
        self.assertNotIn("turn_cut", cov["target"])

    def test_default_limit_follows_the_view(self):
        """Fix round 1 (minor 4): ShowOptions() leaves the limit to the view."""
        env = self.env(self.home("home"))
        now = int(time.time() * 1000)
        self.assertEqual(sw.ShowOptions().limit, "by_view")
        for target, view, limit in ((CA_ID, "session", 200), (CA_ID, "turn", 500),
                                    (ref_of("CA:4#0"), "session", 500)):
            cov = list(sw.show(target, sw.ShowOptions(view=view), env, now))[-1]
            self.assertEqual(cov["limits"]["limit"], limit, (target, view))
            self.assertIn("limit", cov["query"]["defaults"])

    def test_show_emits_no_private_keys(self):
        """R9: no key at any depth begins with `_`, and the run exits 0."""
        env = self.env(self.home("home"))
        for args in ([CA_ID], [CA_ID, "--turn", "--links", "--raw", "--copies"]):
            code, objects, stderr = self.cli(args, env)
            self.assertEqual(code, 0, stderr)
            self.assertTrue(objects)
            for obj in objects:
                self.assertFalse([k for k in walk_keys(obj) if k.startswith("_")], obj.get("ref"))


class Cli(ShowTest):
    def test_usage_errors(self):
        env = self.env(self.home("home"))
        for args in ([], [CA_ID, "--file", SDK], ["claude:projects/x.jsonl#L0"],
                     ["claude:projects/../../etc/passwd"], [CA_ID, "--expect-sha256", "00"],
                     [ref_of("CA:4"), "--lines", "1-2"], [CA_ID, "--lines", "5-4"],
                     [CA_ID, "--lines", "x"], [CA_ID, "--turn", "--lines", "1-2"],
                     [CA_ID, "--limit", "1", "--no-limit"], ["a/b"]):
            code, out, stderr = run_cli(["show", *args], env, self.tmp, raw=True)
            self.assertEqual((code, out), (2, ""), args)
            self.assertEqual(len(stderr.splitlines()), 2, (args, stderr))
            self.assertTrue(stderr.startswith("usage: session-logs show"), stderr)

    def test_failures_exit_1(self):
        env = self.env(self.home("home"))
        code, out, stderr = run_cli(["show", "--file", str(self.tmp / "absent.jsonl")], env,
                                    self.tmp, raw=True)
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(json.loads(stderr)["error"]["kind"], "unreadable_input")
        odd = self.tmp / "odd.jsonl"
        odd.write_text('{"foo": 1}\n')
        code, out, stderr = run_cli(["show", f"file:{odd}#L1"], env, self.tmp, raw=True)
        self.assertEqual((code, json.loads(stderr)["error"]["kind"]), (1, "unknown_format"))
        code, out, stderr = run_cli(["show", CA_ID], dict(env, XDG_STATE_HOME="rel"), self.tmp,
                                    raw=True)
        self.assertEqual((code, json.loads(stderr)["error"]["kind"]), (1, "bad_state_dir"))

    def test_pretty(self):
        env = self.env(self.home("home"))
        code, out, _stderr = run_cli(["show", CA_ID, "--pretty"], env, self.tmp, raw=True)
        self.assertEqual(code, 0)
        self.assertIn(f"session {file_ref('CA')}", out)
        self.assertIn(f"turn {ref_of('CA:1')}", out)
        self.assertRaises(ValueError, json.loads, out.splitlines()[0])
        self.assertIn("objects shown", out)
        self.assertNotIn("parsed matches", out)
        _code, out, _stderr = run_cli(["show", ref_of("CA:4#0"), "--expect-sha256", "0000",
                                       "--pretty"], env, self.tmp, raw=True)
        self.assertIn(f"{ref_of('CA:4#0')} tool_call [line_changed, expected 0000]", " ".join(out.split()))
        _code, out, _stderr = run_cli(["show", AG_SESSION, "--links", "--pretty"], env, self.tmp,
                                      raw=True)
        self.assertIn(f"{ref_of('CA:11#0')} tool_call [binding parent_to_child]", " ".join(out.split()))
        self.assertIn("linked child_to_parent", out)


if __name__ == "__main__":
    unittest.main()
