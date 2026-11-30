import unittest

from obs.evidence import call_targets as ct
from obs.harness.index import _candidate

EMPTY = {"parsed": True, "tasks": [], "paths": [], "prefixes": []}


class Shell(unittest.TestCase):
    def test_segment_directory_follows_cd(self):
        got = ct.shell("cd ../ops && ./bin/capture list", "/w/relay")
        self.assertEqual(got, {"parsed": True, "tasks": [], "paths": ["/w/ops", "/w/ops/bin/capture"], "prefixes": []})

    def test_cd_target_is_a_candidate_with_a_bare_executable(self):
        self.assertEqual(ct.shell("cd ../ops && capture list", "/w/relay")["paths"], ["/w/ops"])

    def test_words_without_slash_are_never_paths(self):
        self.assertEqual(ct.shell("capture list AGENTS.md", "/w/relay")["paths"], [])

    def test_task_ids_and_project_option(self):
        got = ct.shell("tasks show ops-1a2b3c; tasks list --project lore", "/w/relay")
        self.assertEqual((got["tasks"], got["prefixes"]), (["ops-1a2b3c"], ["lore"]))

    def test_project_option_with_equals(self):
        self.assertEqual(ct.shell("tasks list --project=lore", "/w/relay")["prefixes"], ["lore"])

    def test_task_id_must_fully_match(self):
        self.assertEqual(ct.shell("echo xops-1a2b3cz", "/w/relay")["tasks"], [])

    def test_key_value_and_home_paths(self):
        got = ct.shell("tool --out=/w/ops/x.json ~/notes/a.md", "/w/relay")
        self.assertEqual(got["paths"], ["/w/ops/x.json", "~/notes/a.md"])

    def test_relative_after_unreadable_cd_is_unknown(self):
        self.assertFalse(ct.shell("cd $X && ./bin/capture", "/w/relay")["parsed"])
        self.assertFalse(ct.shell("cd ~ && ./bin/capture", "/w/relay")["parsed"])

    def test_relative_without_a_directory_is_unknown(self):
        self.assertFalse(ct.shell("./bin/capture", None)["parsed"])
        self.assertEqual(ct.shell("/w/ops/bin/capture", None)["paths"], ["/w/ops/bin/capture"])

    def test_prose_with_a_slash_is_skipped(self):
        got = ct.shell('git commit -m "fix the docs/a.md parser and/or more"', None)
        self.assertEqual(got, EMPTY)

    def test_urls_are_skipped(self):
        self.assertEqual(ct.shell("curl https://x.io/a", "/w/relay"), EMPTY)

    def test_other_user_home_is_unknown(self):
        self.assertFalse(ct.shell("cat ~bob/x", "/w/relay")["parsed"])

    def test_home_paths_normalize_below_the_anchor(self):
        self.assertEqual(ct.shell("cat ~/a/../b", "/w/relay")["paths"], ["~/b"])
        self.assertFalse(ct.shell("cat ~/../x", "/w/relay")["parsed"])

    def test_expansion_words_are_not_candidates(self):
        self.assertEqual(ct.shell("cat /w/ops/*.toml", "/w/relay"), EMPTY)

    def test_unparseable_command_is_unknown(self):
        self.assertFalse(ct.shell(None, "/w/relay")["parsed"])


class Tools(unittest.TestCase):
    def test_claude_file_tools(self):
        for kind in ('file_read', 'file_edit'):
            self.assertEqual(_candidate({'kind': kind, 'paths': ['/w/ops/a'],
                                         'paths_complete': True}, '/w/relay')['paths'], ['/w/ops/a'])

    def test_relative_file_tool_path_joins_cwd(self):
        # HQ supplies resolved lexical paths; OBS must use that fact unchanged.
        got = _candidate({'kind': 'file_read', 'paths': ['/w/ops/a'], 'paths_complete': True}, '/w/relay')
        self.assertEqual(got['paths'], ['/w/ops/a'])
        self.assertFalse(_candidate({'kind': 'file_read', 'paths': [], 'paths_complete': False}, None)['parsed'])

    def test_pathless_glob_is_parsed_and_empty_but_pathless_read_is_unknown(self):
        self.assertEqual(_candidate({'kind': 'file_read', 'paths': [], 'paths_complete': True}, '/w/relay'), EMPTY)
        self.assertFalse(_candidate({'kind': 'file_read', 'paths': [], 'paths_complete': False}, '/w/relay')['parsed'])

    def test_pathless_glob_as_json_string(self):
        # String decoding is the producer's boundary; the consumer receives the same empty fact.
        self.assertEqual(_candidate({'kind': 'file_read', 'paths': [], 'paths_complete': True}, '/w/relay'), EMPTY)

    def test_claude_bash(self):
        got = _candidate({'kind': 'shell', 'command': 'cat /w/ops/x', 'paths': [], 'paths_complete': True}, '/w/relay')
        self.assertEqual(got['paths'], ['/w/ops/x'])

    def test_dispatch_names_task_ids(self):
        self.assertEqual(_candidate({'kind': 'dispatch', 'prompt': 'Work on relay-0f389a',
                                    'paths': [], 'paths_complete': True}, None)['tasks'], ['relay-0f389a'])

    def test_inert_tools_are_parsed_and_empty(self):
        self.assertEqual(_candidate({'kind': 'other', 'paths': [], 'paths_complete': True}, None), EMPTY)

    def test_unknown_paths_are_unparsed(self):
        got = _candidate({'kind': 'other', 'paths': [], 'paths_complete': False}, '/w/relay')
        self.assertFalse(got['parsed'])

    def test_shell_uses_each_supplied_workdir(self):
        call = {'kind': 'shell', 'commands': [{'command': './bin/capture list', 'cwd': '/w/ops'}],
                'paths': [], 'paths_complete': True}
        self.assertEqual(_candidate(call, '/w/relay')['paths'], ['/w/ops/bin/capture'])

    def test_patch_paths_keep_the_producers_resolution(self):
        call = {'kind': 'file_edit', 'commands': [], 'paths': ['/w/ops/b.py', '/w/relay/docs/a.md'],
                'paths_complete': True}
        self.assertEqual(_candidate(call, '/w/relay')['paths'], call['paths'])
        call['paths_complete'] = False
        self.assertFalse(_candidate(call, None)['parsed'])

    def test_an_unreadable_script_command_is_unknown(self):
        call = {'kind': 'script', 'commands': [{'command': 'cat /w/ops/x', 'cwd': '/w/relay'},
                                                {'command': None, 'cwd': '/w/relay'}],
                'paths': [], 'paths_complete': True}
        self.assertFalse(_candidate(call, '/w/relay')['parsed'])

    def test_exec_with_one_unreadable_operation_is_unknown(self):
        parts = [ct.shell("cat /w/ops/x", "/w/relay"), ct.shell(None, "/w/relay")]
        self.assertFalse(ct.merge(parts)["parsed"])


if __name__ == "__main__":
    unittest.main()
