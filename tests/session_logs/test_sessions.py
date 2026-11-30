from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest

from obs.session_logs import _place as sp
from support.hq_homes import hq_path
from support.session_logs_harness import read_place, read_places
from obs.session_logs import _sessions as ss
from support.session_logs_harness import CAPTURES, FIXTURES, PATHS, build_index, materialize, ref_of
from obs.session_logs._lines import Place, ref

CA_ID = "c0000000-0000-4000-8000-00000000000a"
AG = "agent-a0000000000000b01"
XP_ID = "01900000-0000-7000-8000-0000000000a1"
XC_ID = "01900000-0000-7000-8000-0000000000c1"
XG_ID = "01900000-0000-7000-8000-0000000000c2"
A_ID = "c0000000-0000-4000-8000-0000000000a1"
B_ID = "c0000000-0000-4000-8000-0000000000b1"
SEGMENT_A = "01900000-0000-7000-8000-0000000000a7"
SEGMENT_B = "01900000-0000-7000-8000-0000000000a8"


def under_home(short):
    return PATHS[short].split("/", 1)[1]


def file_ref(short):
    """A fixture's file ref (no line), as a session object spells it."""
    return ref_of(f"{short}:1")[:-len("#L1")]


def fixture_place(short, home=None):
    """A fixture's Place, under a materialized home when given, else the vendored copy."""
    fixture, dot, under = PATHS[short].split("/", 2)
    name = dot[1:]
    base = Path(home) if home is not None else FIXTURES / fixture
    harness = "codex" if name.startswith("codex") else "claude-code"
    store = "archived" if under.startswith("archived_sessions/") else "live"
    return Place(harness, name, "work" if name.endswith("-work") else "personal", store, under,
                 base / dot / under)


def read_file(place):
    return read_place(place)


def link_set(obj):
    return {(link["kind"], link["target"], link["basis"], link["ref"]) for link in obj["links"]}


# -- inline Claude files ---------------------------------------------------------------------


# -- fixtures with an index -----------------------------------------------------------------

class HomeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = materialize("home", self.tmp)
        self.state = self.tmp / "state"
        self.roots = sp.roots({"HOME": str(self.home), "PATH": hq_path()})
        self.now = int(time.time() * 1000)

    def index(self):
        build_index(self, self.home, self.state, self.now)
        return self.facts()

    def facts(self):
        return sp.read_index(self.state / "obs", self.now, self.roots, [])

    def no_index(self):
        return sp.read_index(self.tmp / "none" / "obs", self.now, self.roots, [])

    def candidate(self, session, facts, relation="own"):
        found = [c for c in sp.candidates(session, self.roots, facts) if c.relation == relation]
        self.assertEqual(len(found), 1, found)
        return found[0]

    def session(self, session, facts, relation="own"):
        candidate = self.candidate(session, facts, relation)
        return ss.session_object(read_file(candidate.place), candidate, facts, self.roots)

    def place(self, short):
        return sp.place_of(self.home / under_home(short), self.roots)


class LinkTest(HomeTest):
    def test_links_and_non_links(self):
        facts = self.index()
        ca = self.session(CA_ID, facts)
        self.assertEqual(link_set(ca), {
            ("parent_to_child", AG, "native_metadata", ref_of("CA:12")),
            ("parent_to_child", AG, "path", file_ref("AG")),
        })
        launch = [link for link in ca["links"] if link["basis"] == "native_metadata"][0]
        self.assertEqual(launch["call"], {"id": "toolu_fx_agent", "ref": ref_of("CA:11#0")})

        xc = self.session(XC_ID, facts)
        self.assertEqual(link_set(xc), {
            ("child_to_parent", XP_ID, "native_metadata", ref_of("XC:1")),
            ("child_to_parent", XP_ID, "index", None),
        })

        xp = self.session(XP_ID, facts)
        self.assertEqual(xp["links"], [{
            "kind": "dispatch_binding", "target": XC_ID, "basis": "native_metadata",
            "ref": ref_of("XP:8"), "call": {"id": "call_fx_spawn", "ref": ref_of("XP:7")}}])

        xg = self.session(XG_ID, facts)
        self.assertEqual(link_set(xg), {
            ("child_to_parent", XC_ID, "native_metadata", ref_of("XG:1")),
            ("child_to_parent", XC_ID, "index", None),
        })

        ag = self.session(AG, facts)
        self.assertEqual(link_set(ag), {
            ("child_to_parent", CA_ID, "path", file_ref("AG")),
            ("child_to_parent", CA_ID, "index", None),
        })
        by_path = [link for link in ag["links"] if link["basis"] == "path"][0]
        self.assertEqual(by_path["call"], {"id": "toolu_fx_agent", "ref": None})

        # Never a link: parentUuid, a turn's parent_turn_id, an inherited Codex session_id.
        targets = {link["target"] for obj in (ca, xc, xp, xg, ag) for link in obj["links"]}
        self.assertTrue(targets <= {AG, XP_ID, XC_ID, CA_ID}, targets)
        self.assertNotIn(XP_ID, {link["target"] for link in xg["links"]})
        self.assertEqual(read_file(self.place("XW")).links, [])

    def test_index_disagreement_keeps_both(self):
        self.index()
        conn = sqlite3.connect(self.state / "obs" / "index.sqlite")
        try:
            conn.execute("UPDATE sessions SET parent_session = ? WHERE session_id = ?",
                         ("01900000-0000-7000-8000-0000000000ee", XC_ID))
            conn.commit()
        finally:
            conn.close()
        xc = self.session(XC_ID, self.facts())
        self.assertEqual(link_set(xc), {
            ("child_to_parent", XP_ID, "native_metadata", ref_of("XC:1")),
            ("child_to_parent", "01900000-0000-7000-8000-0000000000ee", "index", None),
        })

    def test_without_index_only_native_links(self):
        xc = self.session(XC_ID, self.no_index())
        self.assertEqual(link_set(xc), {("child_to_parent", XP_ID, "native_metadata",
                                         ref_of("XC:1"))})
        self.assertEqual(xc["index"], {"state": "absent", "file_id": None, "current": False})

    def test_meta_json_is_optional(self):
        (self.home / under_home("AG")).with_suffix(".meta.json").unlink()
        ag = self.session(AG, self.no_index())
        self.assertEqual(len(ag["links"]), 1)
        self.assertNotIn("call", ag["links"][0])
        self.assertNotIn("sonnet", {m["value"] for m in ag["models"]})


class SessionObjectTest(HomeTest):
    def test_session_models_by_basis(self):
        facts = self.no_index()
        ag = self.session(AG, facts)
        self.assertIn({"value": "claude-model-b", "basis": "runtime", "ref": ref_of("AG:2")},
                      ag["models"])
        meta_ref = file_ref("AG")[:-len(".jsonl")] + ".meta.json"
        self.assertIn({"value": "sonnet", "basis": "requested", "ref": meta_ref}, ag["models"])
        self.assertNotIn(("sonnet", "runtime"), {(m["value"], m["basis"]) for m in ag["models"]})

        ca = self.session(CA_ID, facts)
        self.assertIn({"value": "sonnet", "basis": "requested", "ref": ref_of("CA:11#0")},
                      ca["models"])
        self.assertIn({"value": "claude-model-b", "basis": "resolved", "ref": ref_of("CA:12")},
                      ca["models"])
        bases = {(m["value"], m["basis"]) for m in ca["models"]}
        self.assertNotIn(("claude-model-b", "runtime"), bases)
        self.assertNotIn(("sonnet", "runtime"), bases)

        xc = self.session(XC_ID, facts)
        self.assertEqual({(m["value"], m["basis"], m["ref"]) for m in xc["models"]}, {
            ("codex-model-b", "runtime", ref_of("XC:3")),
            ("codex-model-a", "creation", ref_of("XC:1")),
        })

    def test_session_object_fields(self):
        facts = self.index()
        ca = self.session(CA_ID, facts)
        self.assertEqual(list(ca)[:12], [
            "type", "ref", "harness", "home", "profile", "store", "session", "identity_basis",
            "relation", "state", "cwd", "entrypoint"])
        self.assertEqual((ca["type"], ca["ref"], ca["home"], ca["profile"], ca["store"]),
                         ("session", file_ref("CA"), "claude", "personal", "live"))
        self.assertEqual((ca["session"], ca["identity_basis"], ca["relation"], ca["state"]),
                         (CA_ID, "file_name", "own", "readable"))
        self.assertNotIn("agent", ca)
        self.assertEqual((ca["cwd"], ca["entrypoint"], ca["lines"]), ("/w/alpha", "cli", 19))
        self.assertTrue(ca["first_at"] <= ca["last_at"])
        self.assertEqual(ca["index"]["state"], "used")
        self.assertIsInstance(ca["index"]["file_id"], int)
        self.assertTrue(ca["index"]["current"])
        self.assertNotIn("divergent", ca)
        json.dumps(ca)  # plain JSON values only

        ag = self.session(AG, facts)
        self.assertEqual((ag["session"], ag["agent"], ag["identity_basis"]),
                         (AG, "a0000000000000b01", "agent_id"))
        child = self.session(CA_ID, facts, relation="child")
        self.assertEqual((child["session"], child["relation"]), (AG, "child"))

        xc = self.session(XC_ID, facts)
        self.assertEqual((xc["identity_basis"], xc["entrypoint"], xc["lines"]),
                         ("session_meta", "codex-tui", 8))

        # An appended line puts the file past the indexed span.
        with open(self.home / under_home("XC"), "ab") as handle:
            handle.write(b'{"type":"world_state","payload":{}}\n')
        self.assertFalse(self.session(XC_ID, facts)["index"]["current"])

    def test_missing_file_object_comes_from_the_index(self):
        facts = self.index()
        (self.home / under_home("XC")).unlink()
        facts = self.facts()
        candidate = self.candidate(XC_ID, facts)
        self.assertEqual(candidate.state, "missing")
        xc = ss.session_object(None, candidate, facts, self.roots)
        self.assertEqual(xc["state"], "missing")
        self.assertEqual(xc["cwd"], "/w/alpha")
        self.assertEqual(xc["first_at"], "2026-10-08T10:00:11.000Z")
        self.assertIsNone(xc["lines"])
        self.assertEqual(xc["models"], [])
        self.assertEqual(link_set(xc), {("child_to_parent", XP_ID, "index", None)})
        self.assertEqual(xc["index"]["file_id"], candidate.file_id)
        self.assertIsNone(xc["index"]["current"])  # a gone file cannot be measured

    def test_current_is_unknown_for_a_missing_or_unreadable_state(self):
        facts = self.index()
        candidate = self.candidate(XC_ID, facts)
        read = read_file(candidate.place)
        self.assertTrue(ss.session_object(read, candidate, facts, self.roots)["index"]["current"])
        for state in ("missing", "unreadable"):
            obj = ss.session_object(read, replace(candidate, state=state), facts, self.roots)
            self.assertIsNone(obj["index"]["current"], state)

    def test_read_path_is_home_relative_under_a_root(self):
        facts = self.index()
        live = self.home / under_home("XW")
        conn = sqlite3.connect(self.state / "obs" / "index.sqlite")
        try:
            conn.execute("UPDATE files SET read_path = ? WHERE path = ?",
                         (str(self.home / ".codex/archived_sessions" / live.name), str(live)))
            conn.commit()
        finally:
            conn.close()
        facts = self.facts()
        candidate = self.candidate("01900000-0000-7000-8000-0000000000b1", facts)
        obj = ss.session_object(read_file(candidate.place), candidate, facts, self.roots)
        self.assertEqual(obj["read_path"], f"codex:archived_sessions/{live.name}")
        conn = sqlite3.connect(self.state / "obs" / "index.sqlite")
        try:
            conn.execute("UPDATE files SET read_path = ? WHERE path = ?", ("/elsewhere/x.jsonl",
                                                                          str(live)))
            conn.commit()
        finally:
            conn.close()
        facts = self.facts()
        candidate = self.candidate("01900000-0000-7000-8000-0000000000b1", facts)
        obj = ss.session_object(read_file(candidate.place), candidate, facts, self.roots)
        self.assertEqual(obj["read_path"], "/elsewhere/x.jsonl")


if __name__ == "__main__":
    unittest.main()
