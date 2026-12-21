"""Evidence depends on exact set bytes, ledger order and note projections."""

import hashlib
import json
import unittest

from obs.work import _review_records


class Readings(unittest.TestCase):
    def test_set_integrity(self):
        record = dict(task="demo-000001", artifact=dict(kind="impl"), round=1,
                      findings=[dict(id="A", kind="defect", severity="minor")])
        review = dict(task=record["task"], kind="impl", round=1, record_sha256="f" * 64)
        event = dict(type="disposition", finding="A", outcome="addressed", why="fixed")
        doc = dict(schema=1, kind="review-decisions", review=review, input_sha256="c" * 64,
                   recorded=dict(at="2026-12-02T12:00:00Z",
                                 recorder=dict(binding="call", harness="codex", source="test", stamp="codex/model")),
                   events=[dict(event, outcome="rejected"), event])
        files, notes = {}, ["review"]
        for k in [1, 2]:
            name = f"review-impl-1-decisions-{k}.json"
            notes.extend([f"attached: {name} (1 bytes)",
                          f"review decisions: impl round 1 set {k} — disposition 2; by: codex/model"])
            files[name] = json.dumps(doc).encode()

        def read(data=files, texts=notes):
            return _review_records.evidence(record, "f" * 64, data, texts, 0)

        result = read()
        self.assertEqual(result["dispositions"], "readable")
        self.assertEqual(result["findings"][0]["disposition"], dict(
            outcome="addressed", source=dict(name=name, sha256=hashlib.sha256(files[name]).hexdigest(), event=1)))
        first = next(iter(files))
        for data, texts, expected in [
                ({name: files[name]}, notes, "unknown"), ({first: files[first]}, notes, "unknown"),
                (files, notes[:-1], "unknown"), (files, notes + [notes[-1]], "conflict"),
                (files, [*notes[:-1], notes[-1] + " bad"], "conflict"),
                (files, [*notes[:1], *notes[3:], *notes[1:3]], "conflict"),
                ({name: b'{"schema":1,' + files[name][1:]}, notes, "unknown"),
                ({name: files[name].replace(b"2026-12-02", b"2026-02-31")}, notes, "unknown"),
                ({name: files[name].replace(b"f" * 64, b"e" * 64)}, notes, "conflict"),
                ({name: files[name].replace(b'"A"', b'"B"')}, notes, "conflict")]:
            found = read(data, texts)
            self.assertEqual(found["dispositions"], expected)
            self.assertIsNone(found["findings"][0]["disposition"])

    def test_choice_in_force_and_recorder(self):
        from obs.work import _dispositions

        decision = dict(decider="user", options=[dict(id="A"), dict(id="B")])
        record = dict(task="demo-000001", artifact=dict(kind="impl"), round=1,
                      findings=[dict(id="N2", kind="decision", decision=decision, severity="important")])
        review = dict(task=record["task"], kind="impl", round=1, record_sha256="f" * 64)
        at = "2026-12-02T12:00:00Z"
        human = dict(words="A", at=at, session="codex:fixture")
        chosen = dict(type="decision", finding="N2", choice="A", human=human)
        changed = dict(chosen, choice="B", human=dict(human, words="B"))
        delegated = dict(type="decision", finding="N2", choice="B",
                         delegated=dict(decider="agent", grant="fixture", at=at, session="codex:fixture"))
        outcome = dict(type="disposition", finding="N2", outcome="decided", choice="A", why="chosen")
        other = dict(outcome, choice="B")

        def read(*sets, stamped=True):
            files, notes = {}, ["review"]
            recorder = dict(binding="call", harness="codex", source="fixture")
            if stamped:
                recorder["stamp"] = "codex/model"
            for k, events in enumerate(sets, 1):
                name = f"review-impl-1-decisions-{k}.json"
                doc = dict(schema=1, kind="review-decisions", review=review, input_sha256="c"*64,
                           recorded=dict(at=at, recorder=recorder), events=events)
                notes.extend([f"attached: {name} (1 bytes)", _dispositions._note(doc, k)])
                files[name] = json.dumps(doc).encode()
            return _review_records.evidence(record, "f"*64, files, notes, 0)["dispositions"]

        for sets in ([[chosen, other]], [[chosen], [other]], [[chosen], [delegated, other]],
                     [[dict(chosen, choice=" A ")]]):
            with self.subTest(sets=sets):
                self.assertEqual(read(*sets), "conflict")
        self.assertEqual(read([chosen, outcome], [changed, other]), "readable")
        self.assertEqual(read([delegated], [chosen, outcome]), "readable")
        self.assertEqual(read([chosen, outcome], stamped=False), "unknown")
