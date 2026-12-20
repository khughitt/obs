"""`session-logs show --skeleton`: one step per input, assistant text and tool call, each
call with its wall time and exit, each turn with its span and the index's token totals;
injected context only with --injected. Replayed against the vendored fixtures."""
from support.session_logs_harness import ref_of, run_cli
from session_logs.test_show import ShowTest

CM_ID = "c0000000-0000-4000-8000-000000000021"
CV_ID = "c0000000-0000-4000-8000-000000000024"
XC_ID = "01900000-0000-7000-8000-0000000000c1"


class Skeleton(ShowTest):
    def indexed(self, name):
        home = self.home(name)
        self.index(home)
        return self.env(home)

    def turns(self, objects):
        """The turn objects, each with the steps that follow it."""
        out = []
        for obj in objects:
            if obj["type"] == "turn":
                out.append((obj, []))
            else:
                self.assertEqual(obj["type"], "step")
                out[-1][1].append(obj)
        return out

    def test_steps_are_inputs_assistant_text_and_calls_with_time_and_exit(self):
        """CM's first turn: the prompt, the reply text (not the thinking block), and the
        call with its result's time less its own and the record's and index's exit."""
        objects, cov = self.show([CM_ID, "--skeleton"], self.indexed("turns"))
        turn, steps = self.turns(objects)[0]
        self.assertEqual(turn["turn"], ref_of("CM:1"))
        self.assertEqual([(s["ref"], s["role"]) for s in steps], [
            (ref_of("CM:1"), "human"), (ref_of("CM:2#0"), "assistant"),
            (ref_of("CM:3#0"), "tool_call"), (ref_of("CM:6#0"), "assistant")])
        call = steps[2]
        self.assertEqual((call["tool"], call["text"], call["result"]),
                         ("Bash", "ls fixtures | wc -l", ref_of("CM:4#0")))
        self.assertEqual((call["duration_ms"], call["duration_basis"]), (1000, "record_times"))
        self.assertEqual(call["exit"], {"status": "ok", "basis": ["record", "index_call"]})
        self.assertEqual(turn["span"], {"start": "2026-10-12T09:00:00.000Z",
                                        "end": "2026-10-12T09:00:11.000Z", "wall_ms": 11000})
        self.assertEqual(turn["calls"], {"count": 1, "error": 0, "interrupted": 0,
                                         "no_result": 0, "unknown": 0})
        self.assertEqual(turn["tokens"], {
            "state": "indexed", "basis": "index_responses_in_span", "responses": 2,
            "uncached": 20, "cached": 200, "cache_write": 0, "output": 40, "thinking": 0,
            "context_peak": 110})
        self.assertEqual(cov["target"]["view"], "skeleton")
        self.assertEqual(cov["skeleton"], {"injected": False, "steps": cov["skeleton"]["steps"],
                                           "files": {"indexed": 1},
                                           "index_errors": {"count": 0, "items": []}})
        self.assertEqual(cov["matches"]["parsed"], len(objects))
        self.assertEqual(cov["limits"]["limit"], 200)

    def test_injected_context_only_on_request(self):
        """CM's stop-hook feedback (L24) and local command output (L10) are injected."""
        env = self.indexed("turns")
        plain, _cov = self.show([CM_ID, "--skeleton"], env)
        self.assertNotIn("injected", {o.get("role") for o in plain})
        full, cov = self.show([CM_ID, "--skeleton", "--injected"], env)
        injected = [o["ref"] for o in full if o.get("role") == "injected"]
        self.assertIn(ref_of("CM:24"), injected)
        self.assertIn(ref_of("CM:10"), injected)
        self.assertTrue(cov["skeleton"]["injected"])

    def test_call_without_result_and_failing_calls(self):
        """A call the file holds no result for is `no_result` with no wall time; CV's
        failing calls are errors."""
        env = self.indexed("turns")
        objects, _cov = self.show([CM_ID, "--skeleton"], env)
        last, steps = self.turns(objects)[-1]
        self.assertEqual(steps[-1]["exit"], {"status": "no_result", "basis": []})
        self.assertIsNone(steps[-1]["duration_ms"])
        self.assertEqual(last["calls"]["no_result"], 1)
        objects, _cov = self.show([CV_ID, "--skeleton"], env)
        turn, steps = self.turns(objects)[0]
        self.assertEqual([s["exit"]["status"] for s in steps if s["role"] == "tool_call"],
                         ["error"] * 3)
        self.assertEqual(turn["calls"]["error"], 3)

    def test_codex_exit_codes_come_from_the_index(self):
        """XC's exec call records no error flag; its command's exit code is indexed."""
        objects, _cov = self.show([XC_ID, "--skeleton"], self.indexed("home"))
        call = next(o for o in objects if o.get("role") == "tool_call")
        self.assertEqual(call["exit"], {"status": "ok", "basis": ["index_call", "index_commands"],
                                        "codes": [0]})

    def test_without_an_index_tokens_and_index_exits_are_absent(self):
        objects, cov = self.show([CM_ID, "--skeleton"], self.env(self.home("turns")))
        turn, steps = self.turns(objects)[0]
        self.assertEqual(turn["tokens"], {"state": "not_indexed"})
        self.assertEqual(steps[2]["exit"], {"status": "ok", "basis": ["record"]})
        self.assertEqual(cov["skeleton"]["files"], {"not_indexed": 1})

    def test_limit_counts_turns(self):
        objects, cov = self.show([CM_ID, "--skeleton", "-n", "1"], self.indexed("turns"))
        self.assertEqual(len(self.turns(objects)), 1)
        self.assertTrue(cov["limits"]["hit"])

    def test_pretty_prints_a_header_and_one_line_per_step(self):
        code, out, err = run_cli(["show", CM_ID, "--skeleton", "--pretty"],
                                 {**self.indexed("turns"), "COLUMNS": "160"}, self.tmp, raw=True)
        self.assertEqual(code, 0, err)
        lines = out.splitlines()
        self.assertEqual(lines[0], f"turn {ref_of('CM:1')} completed (marker:turn_duration)")
        self.assertEqual(lines[1], "  2026-10-12 09:00:00 +11.0s; 1 call; 2 responses, in 20+200 "
                                   "cached+0 written, out 40 (thinking 0), context peak 110")
        self.assertIn("  09:00:00 L1      human: Count the fixture files in the gamma workspace.",
                      lines)
        self.assertIn("  09:00:05 L3      Bash 1.0s ok  ls fixtures | wc -l", lines)
        self.assertIn("  09:12:05 L65     Bash - no result  just archive-fixtures", lines)

    def test_usage_errors(self):
        env = self.env(self.home("turns"))
        for args in ([CM_ID, "--injected"], [CM_ID, "--skeleton", "--turn"],
                     [ref_of("CM:3#0"), "--skeleton"]):
            code, _out, err = self.cli(args, env)
            self.assertEqual(code, 2, args)
            self.assertIn("usage: session-logs show", err)


if __name__ == "__main__":
    import unittest
    unittest.main()
