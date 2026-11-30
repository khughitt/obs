import copy
import json
import datetime
import tomllib
import tempfile
import unittest
from pathlib import Path

from obs.drift import _catalog
from obs.index import db
from support.harness_metadata import DECLARATIONS


class CatalogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = Path(tmp.name) / "obs"
        state.mkdir(mode=0o700)
        self.conn = db.open_index(state)
        self.addCleanup(self.conn.close)
        self.dir = Path(tmp.name)
        self.text = _catalog.METRICS.read_text()

    def load(self, text=None, overrides=None):
        path = self.dir / "metrics.toml"
        path.write_text(self.text if text is None else text)
        return _catalog.load(self.conn, path, overrides, declarations=DECLARATIONS)

    def test_real_catalog_loads_with_the_spec_names(self):
        loaded = self.load()
        names = {family.name for family in loaded.families}
        self.assertTrue({"sessions.questions/human_turns", "turns.effort",
                         "turns.context_tokens:median", "null_share(turns.model)",
                         "record_counts.record_kind", "field_presence",
                         "sessions.tasks_cmds/human_turns", "sessions.waits>10m/human_turns",
                         "injections.bytes/turns"} <= names)
        self.assertNotIn("null_share(turns.effort)", names)
        self.assertNotIn("null_share(sessions.superseded_by)", names)
        self.assertEqual(loaded.evaluate_from, datetime.date(2026, 8, 1))

    def test_failure_columns_are_classified(self):
        families = {family.name: family for family in self.load().families}
        for column in ("failure_mode", "failure_kind"):
            found = [f for f in families.values() if (f.table, f.column) == ("tool_calls", column)]
            self.assertEqual([(f.rule, f.baseline) for f in found], [("share", False)])
            self.assertIn("claude-code", dict(found[0].inputs))
            self.assertIn("codex", dict(found[0].inputs))
        for column in ("failure_basis", "exit_code", "first_binary", "last_binary", "command_count",
                       "empty_result"):
            self.assertNotIn(f"null_share(tool_calls.{column})", families)

    def test_every_schema_column_must_be_classified(self):
        text = self.text.replace('commits = { rule = "rate", denominator = "active_hours"',
                                 '# commits removed = { rule = "rate", denominator = "active_hours"')
        with self.assertRaisesRegex(ValueError, r"sessions\.commits is not classified"):
            self.load(text)

    def test_a_classified_column_must_exist(self):
        text = self.text.replace("[columns.turns]", 'nonesuch = { exclude = "id" }\n\n[columns.turns]')
        with self.assertRaisesRegex(ValueError, r"sessions\.nonesuch"):
            self.load(text)

    def test_inputs_must_exist_in_the_adapter(self):
        data = copy.deepcopy(DECLARATIONS)
        data['codex']['fields']['context.effort']['coverage_keys'] = ['turn_context/input:nope']
        with self.assertRaisesRegex(ValueError, "turn_context/input:nope"):
            _catalog.load(self.conn, declarations=data)

    def test_token_series_draw_on_applied_usage(self):
        loaded = self.load()
        family = loaded.family("turns.output_tokens/turns")
        self.assertEqual(family.inputs_for("codex"), ("applied:usage/input:output_tokens",))
        self.assertEqual(family.inputs_for("claude-code"), ("applied:usage/input:output_tokens",))
        data = copy.deepcopy(DECLARATIONS)
        data['codex']['fields']['response.usage.output']['coverage_keys'] = ['applied:usage/input:nope']
        with self.assertRaisesRegex(ValueError, "applied:usage/input:nope"):
            _catalog.load(self.conn, declarations=data)

    def test_entrypoint_draws_on_originator(self):
        loaded = self.load()
        family = loaded.family("sessions.entrypoint")
        self.assertEqual(family.inputs_for("codex"), ("session_meta/input:entrypoint",))
        self.assertEqual(family.inputs_for("claude-code"), ())

    def test_injection_kind_covers_every_source_of_bytes(self):
        loaded = self.load()
        family = loaded.family("injections.bytes/turns")
        self.assertEqual(family.inputs_for("codex"),
                         ("applied:text_block/input:text", "applied:base_instructions/input:text",
                          "compacted/input:history"))
        self.assertEqual(family.inputs_for("claude-code"),
                         ("applied:attachment/input:body", "user/input:content"))

    def test_value_rules_must_list_inputs(self):
        text = self.text.replace('interruptions = { rule = "rate", denominator = "human_turns", inputs = {} }',
                                 'interruptions = { rule = "rate", denominator = "human_turns" }')
        with self.assertRaisesRegex(ValueError, "interruptions lists no inputs"):
            self.load(text)

    def test_breaks_and_expects_must_name_catalog_series(self):
        good = {"break": [{"series": "turns.effort[NULL]", "harness": "codex",
                           "day": "2026-09-23", "reason": "0.156.1"}]}
        loaded = self.load(overrides=good)
        self.assertEqual(loaded.breaks[0]["day"], datetime.date(2026, 9, 23))
        with self.assertRaisesRegex(ValueError, "no.such"):
            self.load(overrides={"break": [{"series": "no.such", "harness": "codex",
                                            "day": "2026-09-23", "reason": "x"}]})
        with self.assertRaisesRegex(ValueError, "harness"):
            self.load(overrides={"expect": [{"series": "sessions.questions/human_turns",
                                             "harness": "gemini", "min": 0.01, "reason": "x"}]})

    def test_an_expect_on_a_shared_denominator_family_must_name_a_category(self):
        # A bare "turns.effort" expect would otherwise fan out to every category and
        # (other); only a category-qualified series is accepted.
        with self.assertRaisesRegex(ValueError, r"turns\.effort.*category"):
            self.load(overrides={"expect": [{"series": "turns.effort", "harness": "codex",
                                             "min": 0.01, "reason": "x"}]})
        good = {"expect": [{"series": "turns.effort[NULL]", "harness": "codex",
                            "min": 0.01, "reason": "x"}]}
        loaded = self.load(overrides=good)
        self.assertEqual(loaded.expects[0]["series"], "turns.effort[NULL]")

    def test_baseline_false_is_set_on_the_usage_families_and_defaults_true(self):
        loaded = self.load()
        self.assertFalse(loaded.family("sessions.tasks_cmds/human_turns").baseline)
        self.assertFalse(loaded.family("tool_calls.tool").baseline)
        self.assertFalse(loaded.family("skill_calls.skill").baseline)
        self.assertTrue(loaded.family("sessions.questions/human_turns").baseline)

    def test_baseline_must_be_a_boolean(self):
        text = self.text.replace(', baseline = false }', ', baseline = "nope" }', 1)
        with self.assertRaisesRegex(ValueError, "baseline must be a boolean"):
            self.load(text)

    def test_loss_direction(self):
        loaded = self.load()
        self.assertEqual(loaded.family("field_presence").loss_for("turn_context/payload.effort"), "down")
        self.assertEqual(loaded.family("null_share(turns.model)").loss_for(None), "up")
        kinds = loaded.family("record_counts.record_kind")
        self.assertEqual(kinds.loss_for("turn_context"), "down")
        self.assertEqual(kinds.loss_for(_catalog.UNRECOGNIZED), "up")
        self.assertEqual(loaded.family("turns.effort").loss_for("NULL"), "up")
        self.assertIsNone(loaded.family("turns.effort").loss_for("high"))
        self.assertIsNone(loaded.family("sessions.questions/human_turns").loss_for(None))

    def test_series_ids_round_trip(self):
        self.assertEqual(_catalog.series_id("turns.effort", "NULL"), "turns.effort[NULL]")
        self.assertEqual(_catalog.split_series("turns.effort[NULL]"), ("turns.effort", "NULL"))
        self.assertEqual(_catalog.split_series("field_presence[turn_context/input:effort]"),
                         ("field_presence", "turn_context/input:effort"))
        self.assertEqual(_catalog.split_series("sessions.questions/human_turns"),
                         ("sessions.questions/human_turns", None))

    def test_every_claude_metric_resolves_to_exact_original_inputs(self):
        oracle = json.loads((Path(__file__).parents[1] / "fixtures" / "drift-original-inputs.json").read_text())
        families = {(f.table, f.column): f for f in self.load().families if f.rule != "null_share"}
        actual = {f"{f.table}.{f.column}": {h: list(keys) for h, keys in f.inputs}
                  for f in families.values() if f.rule not in ("presence", "kind_share")}
        self.assertEqual(actual, oracle["inputs"])
        count = 0
        for metric, by_harness in oracle["inputs"].items():
            table, column = metric.split(".")
            for harness, expected in by_harness.items():
                with self.subTest(metric=metric, harness=harness):
                    self.assertEqual(families[table, column].inputs_for(harness), tuple(expected))
            count += "claude-code" in by_harness
        self.assertEqual(count, 34)

    def test_unknown_scope_and_alias_field_fail(self):
        for item in ('native.alias', {"field": "message.joined_bytes", "where": {"message.channel": "developer"}},
                     {"field": "message.joined_bytes", "where": {"native.channel": "user"}}):
            with self.subTest(item=item), self.assertRaises(ValueError):
                self.load(overrides={"columns": {**tomllib.loads(self.text)["columns"],
                    "sessions": {**tomllib.loads(self.text)["columns"]["sessions"],
                        "human_turns": {"rule": "rate", "denominator": "sessions", "inputs": {"claude-code": [item]}}}}})

    def test_provenance_rejects_undeclared_keys_and_ambiguous_scopes(self):
        path = self.dir / "checked.toml"
        path.write_text(self.text)
        for mutate in (lambda d: d["claude-code"]["fields"]["response.usage.output"].update(coverage_keys=["applied:usage/input:invented"]),
                       lambda d: d["claude-code"]["fields"]["message.joined_bytes"]["coverage_scopes"].append(
                           {"when": {"message.channel": "user"}, "coverage_keys": ["user/input:content"]})):
            data = copy.deepcopy(DECLARATIONS)
            mutate(data)
            with self.assertRaises(ValueError):
                _catalog.load(self.conn, path, declarations=data)

    def test_codex_metric_keys_equal_original_inventory(self):
        oracle = json.loads((Path(__file__).parents[1]/'fixtures/drift-original-inputs.json').read_text())['inputs']
        data = tomllib.loads(self.text)['columns']
        count = 0
        for table, columns in data.items():
            for column, entry in columns.items():
                if 'codex' not in entry.get('inputs',{}):
                    continue
                keys = list(dict.fromkeys(k for item in entry['inputs']['codex']
                    for k in _catalog._decoded_inputs(item,DECLARATIONS['codex'])))
                self.assertEqual(keys,oracle[table+'.'+column]['codex'],table+'.'+column)
                count += 1
        self.assertEqual(count,31)
