"""Read the revision a review covered through collection and outcome reconciliation."""
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from obs.collect import pipeline
from obs.index import db
from obs.outcomes import derive, report
from obs.work import join
from support.places_fixture import fixed


TASK = "demo-000001"
AT = "2026-12-12T00:30:00+02:00"
TREE = {"tree": "1" * 40, "secondary": [
    {"repository": "other:code", "tree": "2" * 40, "commit": "3" * 40}],
    "attachments": [{"name": "proof.txt", "sha256": "a" * 64}]}
FILE = {"repository": "demo:records", "path": "demo/docs/plan.md", "blob": "4" * 40,
        "commit": "5" * 40, "repo": "records", "sha256": "b" * 64}
RELAY = {"source": "handoff", "commit": "6" * 40}
NOTE = "review: impl round 1 — verdict: accept; findings: none; reviewer: codex"


def pair(kind="impl", n=1, relay=False):
    ref = TREE if kind == "impl" else FILE
    record = dict(schema=1, kind="review-record", task=TASK, round=n, input_sha256="c" * 64,
                  artifact=dict(kind=kind, ref=ref), verdict="accept", summary="OK", findings=[],
                  prior=[], consequences=[], limits=[], reviewer=dict(harness="codex", label="codex"),
                  recorded=dict(mode="self", at=AT, recorder=dict(harness="codex", source="test", binding="call")))
    if relay:
        record["recorded"].update(mode="relayed", relay=RELAY)
        record["reviewer"] = dict(harness="none", label="none", limit="relayed")
    marker = dict(schema=1, kind="round-reservation", task=TASK, round=n, artifact_kind=kind,
                  writer=dict(command="review", input_sha256=record["input_sha256"]),
                  artifact=ref if kind == "impl" else {k: ref[k] for k in ("repository", "path", "blob")})
    return record, marker


class Revisions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = {"PATH": os.environ["PATH"], "HOME": tmp.name, "XDG_CONFIG_HOME": tmp.name,
                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
        self.records = self.root
        self.files = self.root / "tasks" / "files" / TASK
        self.files.mkdir(parents=True)
        self.md = self.root / "tasks" / (TASK + ".md")
        self.md.with_name(".config.toml").write_text('prefix = "demo"\n')
        self.conn = db.open_index(self.root / "state")
        self.addCleanup(self.conn.close)
        self.record = self.files / "review-impl-1.json"
        self.marker = self.files / "round-impl-1.json"
        self.notes(NOTE)
        self.write(*pair())

    def notes(self, *lines, archive=None, count=1):
        def section(notes):
            return "## Notes\n\n" + "".join(f"- 2026-12-12T00:00:00Z (main): {n}\n" for n in notes)
        descriptor = ""
        if archive:
            data = section([archive]).encode()
            digest = hashlib.sha256(data).hexdigest()
            self.segment = self.files / f"notes-{digest}.notes"
            self.segment.write_bytes(data)
            lines = (*lines, f"attached: {self.segment.name} ({len(data)} bytes)")
            descriptor = f'note_archives: ["v1:{digest}:{count}"]\n'
        self.md.write_text(f"---\nformat: 3\nid: {TASK}\ntitle: Review\nstatus: todo\npriority: 2\ndepends: []\ntags: []\n"
                           "created: 2026-12-12T00:00:00Z\nupdated: 2026-12-12T00:00:00Z\n"
                           f"{descriptor}---\n\nBody\n\n" + section(lines))

    def write(self, record, marker):
        address = f"{marker['artifact_kind']}-{marker['round']}.json"
        (self.files / ("review-" + address)).write_text(json.dumps(record))
        (self.files / ("round-" + address)).write_text(json.dumps(marker))

    def collect(self):
        counts = Counter()
        copies = [(self.root, join.epoch_ms("2026-12-12T00:00:00Z"), {})]
        pipeline._index_record(self.conn, self.env, 1, TASK, copies, self.root,
                               {self.root: self.records}, set(), False, counts, {})
        return counts

    def revisions(self):
        self.collect()
        return [json.loads(row[0]).get("revision", {"status": "unknown"}) for row in self.conn.execute(
            "SELECT detail FROM task_events WHERE kind='review' ORDER BY note_index")]

    def test_collection_to_outcomes(self):
        self.write(*pair("spec"))
        self.write(*pair("impl", 2, relay=True))
        self.notes(NOTE, NOTE.replace("impl", "spec"), NOTE.replace("impl", "plan"),
                   NOTE.replace("1", "2").replace("codex", "none"),
                   "gate: verified tree:" + "7" * 40 + " — later")
        tree, doc, old, relay = self.revisions()
        self.assertEqual(tree["ref"], TREE)
        self.assertEqual(tree["source"], {"name": self.record.name,
                                         "sha256": hashlib.sha256(self.record.read_bytes()).hexdigest()})
        self.assertEqual(tree["at"], "2026-12-11T22:30:00+00:00")
        self.assertEqual(doc["ref"], FILE)
        self.assertEqual(old, {"status": "unknown"})
        self.assertEqual((relay["mode"], relay["relay"], relay["ref"]), ("relayed", RELAY, TREE))
        derive.derive(self.conn, fixed({"demo": str(self.root)}), 2)
        found = report.review_revisions(self.conn, TASK)
        self.assertEqual(found["counts"], {"bound": 3, "unknown": 1, "conflict": 0})
        self.assertEqual([r["revision"] for r in found["rounds"]], [tree, doc, old, relay])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM outcome_rounds WHERE verdict='accept'").fetchone(), (4,))

    def test_disappearance_and_return(self):
        self.collect()
        derive.derive(self.conn, fixed({"demo": str(self.root)}), 2)
        self.assertEqual(db.mark_tasks_missing(self.conn, set(), 3), 1)
        self.assertEqual(report.review_revisions(self.conn, TASK)["counts"]["unknown"], 1)
        self.assertEqual(self.collect(), {"unchanged": 1})
        self.assertEqual(db.mark_tasks_missing(self.conn, {TASK}, 4), 0)
        self.assertEqual(report.review_revisions(self.conn, TASK)["counts"]["bound"], 1)

    def test_cached_note_only_rivals(self):
        self.record.unlink()
        self.marker.unlink()
        self.notes(NOTE, NOTE.replace("accept", "accept with fixes"))
        self.collect()
        updated = join.epoch_ms("2026-12-12T00:00:00Z")
        old = hashlib.sha256(f"{self.root}\0{updated}\0".encode() + hashlib.sha256(self.md.read_bytes()).digest())
        self.conn.execute("UPDATE task_records SET copies = ?", (old.hexdigest(),))
        self.conn.execute("UPDATE task_events SET detail = json_remove(detail, '$.revision') WHERE kind = 'review'")
        self.assertEqual(self.revisions(), [{"status": "conflict"}])
        self.assertEqual(self.collect(), {"unchanged": 1})

    def test_numeric_prefix(self):
        self.write(*pair(n=12))
        rival = NOTE.replace("accept", "accept with fixes")
        self.notes(NOTE.replace("1", "12"), rival.replace("1", "1２"), rival.replace("1", "9" * 5000))
        self.assertEqual(self.revisions(), [{"status": "conflict"}])

    def test_partial_history_conflicts(self):
        self.collect()
        derive.derive(self.conn, fixed({"demo": str(self.root)}), 2)
        rival = NOTE.replace("accept", "revise")
        for inline, segment, damage, expected in [
                ([NOTE], rival, "count", "conflict"),
                ([NOTE], "unrelated", "count", "unknown"),
                ([NOTE, rival], "unrelated", "missing", "conflict"),
                ([NOTE], rival, "altered", "unknown")]:
            with self.subTest(damage=damage, expected=expected):
                self.notes(*inline, archive=segment, count=2 if damage == "count" else 1)
                if damage == "missing":
                    self.segment.unlink()
                elif damage == "altered":
                    self.segment.write_bytes(self.segment.read_bytes() + b"\n")
                with self.assertRaises(subprocess.CalledProcessError):
                    self.collect()
                self.assertEqual(report.review_revisions(self.conn, TASK)["counts"][expected], 1)
                self.assertEqual(self.conn.execute("SELECT verdict FROM outcome_rounds").fetchall(), [("accept",)])
        self.notes(NOTE)
        self.assertEqual(self.revisions()[0]["status"], "bound")

    def test_conflicting_address_in_alternate_spacing(self):
        self.notes(NOTE, NOTE.replace("round 1", "round  1"))
        self.assertEqual(self.revisions(), [{"status": "conflict"}] * 2)

    def test_invalid_reservation_and_missing_note(self):
        self.marker.write_text("[]")
        self.assertEqual(self.revisions(), [{"status": "unknown"}])
        self.write(*pair())
        self.notes("only a reservation and record")
        self.assertEqual(self.revisions(), [])

    def test_records_via_registered_alias(self):
        self.records = self.root / "alias"
        self.records.symlink_to(self.root, target_is_directory=True)
        self.assertEqual(self.revisions()[0]["ref"], TREE)

    def test_refresh(self):
        self.record.unlink()
        self.marker.unlink()
        self.assertEqual(self.revisions(), [{"status": "unknown"}])
        self.write(*pair())
        self.assertEqual(self.revisions()[0]["status"], "bound")
        self.assertEqual(self.collect(), {"unchanged": 1})
        self.record.write_text(self.record.read_text().replace("self", "oops"))
        self.assertEqual(self.revisions(), [{"status": "unknown"}])
        self.write(*pair())
        self.assertEqual(self.revisions()[0]["status"], "bound")
        self.marker.unlink()
        self.assertEqual(self.revisions(), [{"status": "unknown"}])
        self.write(*pair())
        self.record.unlink()
        self.assertEqual(self.revisions(), [{"status": "unknown"}])

    def test_omissions_and_conflicts(self):
        record, marker = pair()
        for change in [dict(task="demo-000002"), dict(artifact_kind="plan"), dict(round=2),
                       dict(artifact=dict(TREE, tree="8" * 40)), dict(artifact={"tree": TREE["tree"]}),
                       dict(writer=dict(command="review", input_sha256="d" * 64))]:
            with self.subTest(change=change):
                self.marker.write_text(json.dumps(dict(marker, **change)))
                self.assertEqual(self.revisions(), [{"status": "conflict"}])
        self.write(record, marker)
        for change in [dict(task="demo-000002"), dict(round=2), dict(verdict="revise"),
                       dict(reviewer=dict(harness="other", label="other"))]:
            with self.subTest(change=change):
                self.record.write_text(json.dumps(dict(record, **change)))
                self.assertEqual(self.revisions(), [{"status": "conflict"}])
        self.write(record, marker)
        self.notes(NOTE, NOTE.replace("accept", "accept with fixes"))
        self.assertEqual(self.revisions(), [{"status": "conflict"}])
        self.notes(NOTE, NOTE)
        self.assertEqual(self.revisions(), [{"status": "conflict"}] * 2)
        derive.derive(self.conn, fixed({"demo": str(self.root)}), 2)
        self.assertEqual(report.review_revisions(self.conn, TASK)["counts"]["conflict"], 1)

    def test_archived_notes(self):
        self.notes("later", archive=NOTE)
        self.assertEqual(self.revisions()[0]["status"], "bound")
        derive.derive(self.conn, fixed({"demo": str(self.root)}), 2)
        data = self.segment.read_bytes()
        for damaged in (None, data + b"\n"):
            self.segment.unlink(missing_ok=True)
            if damaged:
                self.segment.write_bytes(damaged)
            with self.assertRaises(subprocess.CalledProcessError):
                self.collect()
            self.assertEqual(report.review_revisions(self.conn, TASK)["counts"]["unknown"], 1)
            self.segment.write_bytes(data)
            self.assertEqual(self.revisions()[0]["status"], "bound")
        self.notes(NOTE, archive=NOTE, count=2)
        with self.assertRaises(subprocess.CalledProcessError):
            self.collect()
        self.notes(NOTE, archive=NOTE.replace("accept", "revise"))
        self.assertEqual(self.revisions(), [{"status": "conflict"}] * 2)
        self.notes(NOTE)
        self.assertEqual(self.revisions()[0]["status"], "bound")

    def test_invalid_records(self):
        record, marker = pair()
        self.assertEqual(self.revisions()[0]["status"], "bound")
        for bad in [b"{", b"\xff", b"[]", b'{"schema":1,' + self.record.read_bytes()[1:],
                    json.dumps(dict(record, recorded=dict(record["recorded"], at="2026-12-11T33:00:00Z"))).encode(),
                    json.dumps(dict(record, findings=[dict(severity="critical")])).encode(),
                    json.dumps(dict(record, artifact=dict(kind="impl", ref={"tree": "x"}))).encode()]:
            with self.subTest(bad=bad[:24]):
                self.record.write_bytes(bad)
                self.assertEqual(self.revisions(), [{"status": "unknown"}])
        self.write(record, marker)
        self.marker.write_bytes(b"{")
        self.assertEqual(self.revisions(), [{"status": "unknown"}])
        self.write(record, marker)
        other = self.root / "other"
        self.record.rename(other)
        self.record.symlink_to(other)
        self.assertEqual(self.revisions(), [{"status": "unknown"}])

    def test_decision_only_refresh(self):
        record, marker = pair()
        record.update(schema=2, comparison=dict(status="unknown", reason="unsupported"),
                      findings=[dict(id="A", severity="critical", kind="defect", title="Private", body="Private")])
        self.write(record, marker)
        name = "review-impl-1-decisions-1.json"
        path = self.files / name
        label = NOTE.replace("none", "Critical 1")
        self.notes(f"attached: {name} (400 bytes)", "review decisions: impl round 1 set 1 — disposition 1; by: codex",
                   archive=label)
        decision = dict(schema=1, kind="review-decisions",
                        review=dict(task=TASK, kind="impl", round=1,
                                    record_sha256=hashlib.sha256(self.record.read_bytes()).hexdigest()),
                        events=[dict(type="disposition", finding="A", outcome="rejected", why="Private")],
                        recorded=dict(at=AT, recorder=dict(harness="codex", source="fixture", binding="none")),
                        input_sha256="d" * 64)
        path.write_text(json.dumps(decision))
        self.assertEqual(self.revisions()[0]["status"], "bound")
        derive.derive(self.conn, fixed({"demo": str(self.root)}), 2)
        revision = report.review_revisions(self.conn, TASK)
        self.assertEqual(self.collect(), {"unchanged": 1})
        self.conn.execute("UPDATE task_records SET evidence_version = 12")
        self.assertEqual(self.collect()["reread"], 1)
        self.assertEqual(self.collect(), {"unchanged": 1})

        def read():
            rows = report.review_evidence(self.conn, TASK)["rounds"]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["revision"], revision["rounds"][0]["revision"])
            self.assertNotIn("Private", json.dumps(rows))
            return rows[0]["review_evidence"]

        original = read()
        self.assertEqual(original["author"], {"status": "unknown", "reason": "incomplete"})
        self.assertEqual(original["author"], original["model_estimate"])
        finding, = original["findings"]
        self.assertEqual(finding["severity"], "critical")
        self.assertEqual(finding["disposition"]["outcome"], "rejected")
        for outcome in ("addressed", "rejected"):
            decision["events"][0]["outcome"] = outcome
            path.write_text(json.dumps(decision))
            self.assertEqual(self.collect()["reread"], 1)
            self.assertEqual(read()["findings"][0]["disposition"]["outcome"], outcome)
        path.unlink()
        self.collect()
        self.assertEqual(read()["dispositions"], "unknown")
        self.assertIsNone(read()["findings"][0]["disposition"])
        self.assertEqual(report.review_revisions(self.conn, TASK), revision)
        self.conn.execute("UPDATE task_events SET detail = json_remove(detail, '$.review_evidence')")
        self.assertEqual(read(), {"status": "unknown"})

    def test_evidence_rivals_and_missing(self):
        self.notes(NOTE, NOTE)
        self.collect()
        derive.derive(self.conn, fixed({"demo": str(self.root)}), 2)
        def status():
            return report.review_evidence(self.conn, TASK)["rounds"][0]["review_evidence"]
        self.assertEqual(status(), {"status": "conflict"})
        db.mark_tasks_missing(self.conn, set(), 3)
        self.assertEqual(status(), {"status": "unknown"})

    def test_adapter_compares_both_readers(self):
        from support.review_interop import compare
        self.collect()
        derive.derive(self.conn, fixed({"demo": str(self.root)}), 2)
        row = dict(kind="impl", round=1, revision=TREE, findings=[],
                   record_sha256=hashlib.sha256(self.record.read_bytes()).hexdigest())
        self.assertEqual(set(compare(self.conn, TASK, [row])), {("impl", 1)})
        with self.assertRaises(AssertionError):
            compare(self.conn, TASK, [dict(row, record_sha256="0"*64)])
