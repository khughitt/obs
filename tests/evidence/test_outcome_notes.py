import unittest

from obs.evidence.outcome_notes import (canonical_severity, is_arm_override_attempt, parse_arm_override, parse_concerns,
                                        parse_dispositions, parse_doc_review, parse_document_closeout,
                                        parse_review, parse_tools, review_coverage, review_deferral)


class Review(unittest.TestCase):
    def test_severity(self):
        for expected, labels in {
            "critical": (" CRITICAL ", "High", "P0", "p1"),
            "important": ("iMportant", "Medium", "moderate", "P2", "must-fix"),
            "minor": ("minor", "Low", "P3"),
            "unknown": ("p4", "condition", "minor issue", "hıgh", "muſt-fix", "MUST FIX"),
        }.items():
            for label in labels:
                self.assertEqual(canonical_severity(label), expected)

    def test_full_review_note(self):
        self.assertEqual(
            parse_review("review: plan round 2 — verdict: revise; findings: P1 1, P2 3; reviewer: codex/gpt-5.5"),
            {"artifact": "plan", "round": 2, "verdict": "revise",
             "findings": {"P1": 1, "P2": 3}, "reviewer": "codex/gpt-5.5"})

    def test_acceptance_without_findings(self):
        self.assertEqual(parse_review("review: spec round 1 — verdict: accept; findings: none; reviewer: human"),
                         {"artifact": "spec", "round": 1, "verdict": "accept", "findings": {},
                          "reviewer": "human"})

    def test_acceptance_with_remaining_findings(self):
        self.assertEqual(parse_review(
            "review: impl round 3 — verdict: accept; findings: P3 1; reviewer: codex/gpt-5.5")["findings"],
            {"P3": 1})

    def test_malformed_notes_are_none(self):
        for text in ("review: plan round 0 — verdict: revise; findings: none; reviewer: human",
                     "review: design round 1 — verdict: revise; findings: none; reviewer: human",
                     "review: plan round 1 — verdict: maybe; findings: none; reviewer: human",
                     "review: plan round 1 — verdict: revise; findings: P1, P2 3; reviewer: human",
                     "review: plan round 1 — verdict: revise; findings: P1 1, P1 2; reviewer: human",
                     "review: plan round 1 — verdict: revise; findings: none"):
            self.assertIsNone(parse_review(text), text)


class Concerns(unittest.TestCase):
    def test_concerns_note(self):
        self.assertEqual(parse_concerns("concerns: relay-6e9410 defect — probe tests assume Linux"),
                         {"concerns": "relay-6e9410", "kind": "defect"})

    def test_malformed(self):
        for text in ("concerns: relay-6e9410 bug — x", "concerns: relay-6e9410 defect",
                     "concerns: nope defect — x"):
            self.assertIsNone(parse_concerns(text), text)


class Tools(unittest.TestCase):
    def test_parse_tools_valid_none_and_malformed(self):
        self.assertEqual(parse_tools("tools: jq, rg"), {"names": ["jq", "rg"]})
        self.assertEqual(parse_tools("tools: rg,jq , rg, python3.12, g++, x_y-z"),
                         {"names": ["g++", "jq", "python3.12", "rg", "x_y-z"]})
        self.assertEqual(parse_tools("tools: none"), {"names": []})
        for text in ("tools: jq;rm", "tools:", "tools: jq,", "tools: jq, , rg", "tools: none, jq",
                     "tools: -rf", "tools: a b"):
            self.assertEqual(parse_tools(text), {"malformed": True}, text)
        for text in ("toolsjq", "tool: jq", "uses tools: jq", "review: spec round 1"):
            self.assertIsNone(parse_tools(text), text)


class Dispositions(unittest.TestCase):
    def test_counts_by_severity_and_disposition(self):
        detail = ("tree:" + "a" * 40 + " — checks: just gate passed; review: important addressed retry "
                  "loop, minor deferred rename, minor addressed typo; reviewer: codex/gpt-5.5")
        self.assertEqual(parse_dispositions(detail),
                         {"important_addressed": 1, "important_deferred": 0,
                          "minor_addressed": 1, "minor_deferred": 1})

    def test_review_none_is_all_zero(self):
        self.assertEqual(parse_dispositions("tree:" + "a" * 40 + " — checks: ok; review: none; reviewer: none"),
                         {"important_addressed": 0, "important_deferred": 0,
                          "minor_addressed": 0, "minor_deferred": 0})

    def test_unparsable_is_none(self):
        self.assertIsNone(parse_dispositions("tree:" + "a" * 40 + " — free text"))
        self.assertIsNone(parse_dispositions(
            "tree:" + "a" * 40 + " — checks: ok; review: important addressedness x; reviewer: none"))


class Deferral(unittest.TestCase):
    # flows flow/gate-notes.md, "A deferred review": a planned step child's verified gate
    # whose review is deferred to its parent's whole-branch review.
    DEFERRED = ("tree:" + "a" * 40 + " — checks: just test-one tests 12 passed; "
                "review: deferred to flows-0a0b0c; reviewer: none")

    def test_names_the_task_the_review_is_deferred_to(self):
        self.assertEqual(review_deferral(self.DEFERRED), "flows-0a0b0c")

    def test_a_deferral_is_neither_dispositions_nor_a_review_without_findings(self):
        self.assertIsNone(parse_dispositions(self.DEFERRED))
        for detail in ("tree:" + "a" * 40 + " — checks: ok; review: none; reviewer: none",
                       "tree:" + "a" * 40 + " — checks: ok; review: minor deferred flows-0a0b0c x; reviewer: codex",
                       "tree:" + "a" * 40 + " — checks: ok; review: deferred to the parent; reviewer: none",
                       "tree:" + "a" * 40, None):
            self.assertIsNone(review_deferral(detail), detail)


# Every "covered review" line of flows flow/gate-notes.jsonl at
# e4cc07aa4e454471fd5e88b9ba1a4bf5e808d8eb, in order, without its `gate: verified ` head, and
# whether flows reads it as coverage. The rest are malformed there.
COVERAGE_CORPUS = [
    (f"tree:{'a' * 40} — checks: just test-one bin 12 passed; review: covered by fl-0a0b0c impl 2 sha256:{'b' * 64}; reviewer: none", True),
    (f"tree:{'a' * 40} - checks: x; review: covered by fl-0a0b0c impl 2 sha256:{'b' * 64}; reviewer: none", True),
    (f"tree:{'a' * 40} checks: x; review: covered by fl-0a0b0c impl 2 sha256:{'b' * 64}; reviewer: none", True),
    (f"tree:{'a' * 40} — reviewer: none; review: covered by fl-0a0b0c impl 2 sha256:{'b' * 64}; checks: x", True),
    (f"— checks: x; review: covered by fl-0a0b0c impl 2 sha256:{'b' * 64}; reviewer: none", False),
    (f"checks: ran tree:{'a' * 40}; review: covered by fl-0a0b0c impl 2 sha256:{'b' * 64}; reviewer: none", False),
    (f"— tree:{'a' * 40} checks: x; review: covered by fl-0a0b0c impl 2 sha256:{'b' * 64}; reviewer: none", False),
    (f"landed tree:{'a' * 40} — checks: x; review: covered by fl-0a0b0c impl 2 sha256:{'b' * 64}; reviewer: none", False),
    (f"tree:{'a' * 40} — checks: x; review: covered by  fl-0a0b0c impl 2 sha256:{'b' * 64}; reviewer: none", False),
    (f"tree:{'a' * 40} — checks: x; review: covered by fl-0a0b0c impl  2 sha256:{'b' * 64}; reviewer: none", False),
    (f"tree:{'a' * 40} — checks: x; review: covered by fl-0a0b0c impl 2 sha256:{'B' * 64}; reviewer: none", False),
    (f"tree:{'a' * 40} — checks: x; review: covered by fl-0a0b0c impl 2 sha256:{'b' * 63}; reviewer: none", False),
    (f"tree:{'a' * 40} — checks: x; review: covered by fl-0a0b0c impl 0 sha256:{'b' * 64}; reviewer: none", False),
    (f"tree:{'a' * 40} — checks: x; review: covered by fl-0a0b0c impl 01 sha256:{'b' * 64}; reviewer: none", False),
    (f"tree:{'a' * 40} — checks: x; review: covered by fl-0a0b0c plan 2 sha256:{'b' * 64}; reviewer: none", False),
    (f"tree:{'a' * 40} — checks: x; review: covered by f-0a0b0c impl 2 sha256:{'b' * 64}; reviewer: none", False),
    (f"tree:{'a' * 40} — checks: x; review: covered by abcdefghi-0a0b0c impl 2 sha256:{'b' * 64}; reviewer: none", False),
    (f"tree:{'a' * 40} — checks: x; review: covered by fl-0a0b0c impl 2 sha256:{'b' * 64}, minor addressed typo; reviewer: none", False),
    (f"tree:{'a' * 40} — checks: x; review: covered by; reviewer: none", False),
    (f"tree:{'a' * 40} — checks: x; review: covered by fl-0a0b0c impl 2 sha256:{'b' * 64}; reviewer: none; review: none", False),
    (f"tree:{'a' * 40} — checks: x; review: covered by fl-0a0b0c impl 2 sha256:{'b' * 64}", False),
    (f"tree:{'a' * 40} — checks: x; review: covered by fl-0a0b0c impl 2 sha256:{'b' * 64}; reviewer: codex/gpt-6.1-sol", False),
    (f"tree:{'a' * 40} — checks: x; review: covered by fl-0a0b0c impl 2 sha256:{'b' * 64}; reviewer: none session:codex:abc", False),
]


class Coverage(unittest.TestCase):
    # flows flow/gate-notes.md, "A covered review": a consumer project's verified gate relying
    # on the combined review its primary task holds.
    COVERED = COVERAGE_CORPUS[0][0]

    def test_names_the_review_the_gate_relies_on(self):
        self.assertEqual(review_coverage(self.COVERED), {"task": "fl-0a0b0c", "round": 2, "sha256": "b" * 64})

    def test_reads_exactly_what_flows_reads(self):
        for detail, covered in COVERAGE_CORPUS:
            with self.subTest(detail=detail):
                self.assertEqual(review_coverage(detail) is not None, covered)
                self.assertIsNone(parse_dispositions(detail))
                self.assertIsNone(review_deferral(detail))

    def test_no_other_verdict_is_coverage(self):
        tree = "tree:" + "a" * 40
        for detail in (tree + " — checks: ok; review: none; reviewer: none",
                       tree + " — checks: ok; review: minor addressed covered by x; reviewer: codex",
                       Deferral.DEFERRED, tree, "", "  ", None):
            with self.subTest(detail=detail):
                self.assertIsNone(review_coverage(detail))

    def test_a_detail_flows_reads_as_free_text_is_not_coverage(self):
        # flows parses a verdict only from a detail holding `review:` itself.
        detail = self.COVERED.replace("review:", "review :")
        self.assertIsNone(review_coverage(detail))
        self.assertIsNone(review_deferral(Deferral.DEFERRED.replace("review:", "review :")))

    def test_a_round_too_long_to_read_is_not_coverage(self):
        self.assertIsNone(review_coverage(self.COVERED.replace("impl 2", "impl " + "9" * 5000)))


class DocReview(unittest.TestCase):
    # Shapes from lore's curate-docs skill (section 5) and the first records ops's
    # doc-review generator produced; the texts below are shortened real notes.
    def test_review_note_v2_names_rubric_commit_and_unresolved(self):
        text = ("curate-docs: rubric v2; commit bfea33f0; mechanical: ops-docs 2, ops-check 0: tools/ops-docs absent; "
                "covered: README.md (1-133), AGENTS.md (1-98); excluded: docs/specs/: decision records; keep: 7, 10; "
                "proposed: AGENTS.md: delete restatement, README.md: XDG_CONFIG_DIR -> XDG_CONFIG_HOME; "
                "decision: niri-ipc/: declare subsystem; unresolved: 6")
        self.assertEqual(parse_doc_review(text), {"form": "review", "rubric": "v2", "commit": "bfea33f0",
                                                  "unresolved": 6, "findings": []})

    def test_review_note_with_dirty_commit(self):
        parsed = parse_doc_review("curate-docs: rubric v2; commit 7deccc9 dirty: none covered; covered: README.md; unresolved: 0")
        self.assertEqual((parsed["commit"], parsed["unresolved"]), ("7deccc9", 0))

    def test_review_note_v1_backfill_points_findings_at_owner_tasks(self):
        text = ("curate-docs: rubric v1; commit e0123f6; covered: README.md, AGENTS.md; excluded: tasks/: task records; "
                "not judged: criteria 10–11 were not evaluated; "
                "stale: README.md and AGENTS.md: gate descriptions, restated global rules -> mind6-a30b25; "
                "docs/guide/cli.md: setup/benchmark paths -> mind6-68f22c; unresolved: 10")
        self.assertEqual(parse_doc_review(text)["findings"], [
            {"text": "README.md and AGENTS.md: gate descriptions, restated global rules", "owner": "mind6-a30b25"},
            {"text": "docs/guide/cli.md: setup/benchmark paths", "owner": "mind6-68f22c"}])

    def test_a_later_rubric_review_note_points_at_nothing(self):
        # Only the pilot backfills (v1) carry pointers in the review note; a v2 pass names
        # owners in its resolution note, so an arrow to a task id in its text is prose.
        text = ("curate-docs: rubric v2; commit 7deccc9; proposed: a.md: no owner, b.md: rename obs-old -> obs-abc123; "
                "unresolved: 1")
        self.assertEqual(parse_doc_review(text)["findings"], [])

    def test_resolution_note_lists_findings_with_owner_and_action(self):
        text = ("curate-docs: resolution; mechanical tools/ops-docs and identity.toml absent: complete guide adoption "
                "-> material-ecfad5 (reused); docs/materials/README.md: correct backdrop-blur plan path "
                "-> material-4498c6 (filed); decision: 5 awaiting the human")
        self.assertEqual(parse_doc_review(text), {"form": "resolution", "decisions": 5, "findings": [
            {"text": "mechanical tools/ops-docs and identity.toml absent: complete guide adoption",
             "owner": "material-ecfad5", "action": "reused"},
            {"text": "docs/materials/README.md: correct backdrop-blur plan path",
             "owner": "material-4498c6", "action": "filed"}]})

    def test_resolution_without_decisions(self):
        self.assertEqual(parse_doc_review("curate-docs: resolution; README.md: fix -> ops-cab28b (filed)"),
                         {"form": "resolution", "decisions": None,
                          "findings": [{"text": "README.md: fix", "owner": "ops-cab28b", "action": "filed"}]})

    def test_confirmation_note_names_its_review_and_commit(self):
        self.assertEqual(parse_doc_review("curate-docs: dots-245e25 at f68131c confirms: AGENTS.md:3-4 repeats a rule"),
                         {"form": "confirmation", "review": "dots-245e25", "commit": "f68131c"})

    def test_ruling_note_counts_its_items_by_disposition(self):
        text = ("curate-docs: ruling dots-245e25 at f68131c0; README.md: move the setup steps -> dots-aaaaaa (filed); "
                "AGENTS.md: split the layout section -> declined; docs/a.md: keep both forms -> dots-bbbbbb (reused); "
                "docs/b.md: the timer is optional -> answered; docs/c.md: drop the table -> declined")
        self.assertEqual(parse_doc_review(text), {
            "form": "ruling", "review": "dots-245e25", "commit": "f68131c0",
            "tasked": 2, "declined": 2, "answered": 1,
            "findings": [
                {"text": "README.md: move the setup steps", "owner": "dots-aaaaaa", "action": "filed"},
                {"text": "docs/a.md: keep both forms", "owner": "dots-bbbbbb", "action": "reused"}]})

    def test_ruling_note_of_one_kind(self):
        head = "curate-docs: ruling dots-245e25 at f68131c; "
        for item, counts in (("a.md: x -> dots-aaaaaa (filed)", (1, 0, 0)), ("a.md: x -> declined", (0, 1, 0)),
                             ("a.md: x -> answered", (0, 0, 1))):
            with self.subTest(item=item):
                parsed = parse_doc_review(head + item)
                self.assertEqual((parsed["tasked"], parsed["declined"], parsed["answered"]), counts)
                self.assertEqual(len(parsed["findings"]), counts[0])

    def test_malformed_ruling_notes_are_none(self):
        head = "curate-docs: ruling dots-245e25 at f68131c"
        for text in (
            head,                                                       # no items
            head + ";",
            head + "; ",
            head + "; a.md: x -> declined;",                            # a trailing separator
            head + "; a.md: x",                                         # no disposition
            head + "; a.md: x -> dots-aaaaaa",                          # no action
            head + "; a.md: x -> rejected",                             # unknown disposition
            head + "; a.md: x -> declined for now",
            head + "; -> declined",                                     # no text
            head + ";   -> declined",
            head + ";   -> dots-aaaaaa (filed)",
            head + "; a.md: old -> new -> declined",                    # an arrow inside the text
            head + "; a.md: old -> new -> answered",
            head + "; a.md: old -> new -> dots-aaaaaa (filed)",
            head + "; a.md: x -> dots-aaaaaa (filed), b.md: y -> dots-bbbbbb (filed)",
            head + "; a.md: x -> declined, b.md: y -> answered",
            head + "; decision: 1 awaiting the human",                  # a resolution item
            "curate-docs: ruling dots-245e25; a.md: x -> declined",     # no commit
            "curate-docs: ruling dots-245e25 at f68131; a.md: x -> declined",      # six digits
            "curate-docs: ruling dots-245e25 at F68131C; a.md: x -> declined",
            f"curate-docs: ruling dots-245e25 at {'a' * 41}; a.md: x -> declined",
            "curate-docs: ruling dots at f68131c; a.md: x -> declined",            # no task id
            "curate-docs: resolution; a.md: x -> declined",             # a ruling item in a resolution
        ):
            with self.subTest(text=text):
                self.assertIsNone(parse_doc_review(text))

    def test_malformed_notes_are_none(self):
        for text in (
            "curate-docs: rubric v2; covered: README.md; unresolved: 3",          # no commit
            "curate-docs: rubric v2; commit 7deccc9; covered: README.md",         # no unresolved
            "curate-docs: rubric; commit 7deccc9; unresolved: 1",                 # no version
            "curate-docs: rubric v1; commit e0123f6; stale: x -> mind6-a30b25 and more; unresolved: 1",
            "curate-docs: resolution; README.md: fix -> ops-cab28b",              # no action
            "curate-docs: resolution; README.md: fix",                            # no owner
            "curate-docs: resolution; decision: some awaiting the human",
            "curate-docs: resolution; decision: 1 awaiting the human; decision: 2 awaiting the human",
            # two findings joined by a comma would merge and lose an owner
            "curate-docs: resolution; a.md: x -> ops-111111 (filed), b.md: y -> ops-222222 (filed)",
            "curate-docs: rubric v1; commit e0123f6; stale: a.md: x -> mind6-a30b25, b.md: y -> mind6-68f22c; unresolved: 2",
            "curate-docs: rubric v1; commit e0123f6; decision: a.md: x -> ops-abc123; unresolved: 0",
            "curate-docs: rubric v1; commit e0123f6; stale: a.md: x -> ops-abc1234; unresolved: 1",  # id typo
            "curate-docs: resolution",
            "curate-docs: a pass never claims the review task",
            "review: impl round 1 — verdict: accept; findings: none; reviewer: human",
        ):
            self.assertIsNone(parse_doc_review(text), text)


class ArmOverride(unittest.TestCase):
    def test_valid_separators_trials_and_multiline_reason(self):
        for sep in ("—", "–", "--", "-"):
            with self.subTest(sep=sep):
                self.assertEqual(
                    parse_arm_override(f"arm: flow-default {sep} override: note-only impl round 1"),
                    {"trial": "flow-default", "reason": "note-only impl round 1"})
        self.assertEqual(
            parse_arm_override("  arm: flow-trial-1 — override: line 1\nline 2  "),
            {"trial": "flow-trial-1", "reason": "line 1\nline 2"})

    def test_non_overrides_and_malformed_attempts(self):
        for text in ("arm: flow-trial-1 — unit obs-123456 — flow on",
                     "arm: flow-trial-1 — moved to unit obs-123456 — flow off",
                     "parked (waiting on user): record arm: flow-default — override: x",
                     "review: impl round 1 — verdict: accept; findings: none; reviewer: human"):
            self.assertIsNone(parse_arm_override(text), text)
            self.assertFalse(is_arm_override_attempt(text), text)
        for bad in ("arm: flow-default — override:", "arm: flow-default — override:   ",
                    "arm: flow-default override: missing dash"):
            self.assertIsNone(parse_arm_override(bad), bad)
            self.assertTrue(is_arm_override_attempt(bad), bad)


class DocumentCloseout(unittest.TestCase):
    REV = "a" * 40

    def test_valid_document_closeout(self):
        text = f"closeout: document docs/specs/2026-12-14-design.md — revision: {self.REV}"
        self.assertEqual(parse_document_closeout(text),
                         {"reference": "docs/specs/2026-12-14-design.md", "revision": self.REV})

    def test_malformed_and_unrelated_notes(self):
        for text in (
            f"closeout: document docs/specs/design.md — revision: {'a' * 39}",
            f"closeout: document docs/specs/design.md — revision: {'A' * 40}",
            f"closeout: document docs/specs/design.md - revision: {self.REV}",
            "closeout: document",
            "closeout: unrelated prose about closing",
        ):
            self.assertIsNone(parse_document_closeout(text), text)
