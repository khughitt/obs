"""Registry-backed discovery selection and mirror filtering in obs.harness.stores."""
import json
from pathlib import Path
import tempfile
import unittest

from obs import decoder
from obs.harness import stores


class DeclaredStoresTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name)
        self.env = {"PATH": str(self.home), "HOME": str(self.home)}

    def registry(self, payload):
        command = self.home / "hq"
        command.write_text("#!/usr/bin/python3\nimport sys\n"
                           "assert sys.argv[1:] == ['homes', '--json']\n"
                           f"print({json.dumps(payload)!r})\n")
        command.chmod(0o755)

    def test_default_roots_follow_the_hq_registry(self):
        home = self.home / "operator"
        archive = home / "records/old"
        live = home / "records/current"
        self.registry({"schema": 1, "homes": {"analysis": {
            "harness": "codex", "profile": "work", "path": str(home),
            "stores": {"live": str(live), "archived": str(archive)},
        }}})
        self.assertEqual(stores.store_roots(self.env, harnesses=("codex",)),
                         {"codex": [live, archive]})

    def test_bad_registry_schema_fails_without_discovering_defaults(self):
        self.registry({"schema": 2, "homes": {}})
        with self.assertRaisesRegex(decoder.DecoderError, "hq homes.*schema"):
            stores.store_roots(self.env, harnesses=("codex",))


class DiscoveredFilesTests(unittest.TestCase):
    def test_mirror_is_excluded_and_full_source_is_selected_once(self):
        full = {'object': 'file', 'harness': 'agy', 'state': 'listed', 'path': '/brain/S/full', 'copy': None}
        mirror = {**full, 'path': '/brain/S/mirror', 'copy': {
            'label': 'truncated_mirror', 'basis': 'convention', 'full': full['path']}}
        self.assertEqual(list(stores.discovered_files([full, mirror])), [Path('/brain/S/full')])

    def test_incomplete_root_or_file_listing_raises_decoder_error(self):
        bad_root = {'object': 'root', 'harness': 'agy', 'path': '/brain', 'state': 'searched', 'errors': 1}
        bad_file = {'object': 'file', 'harness': 'agy', 'path': '/brain/S/full', 'state': 'error', 'copy': None}
        for row in (bad_root, bad_file):
            with self.subTest(row=row), self.assertRaises(decoder.DecoderError):
                stores.discovered_files([row])


class RegistryTests(unittest.TestCase):
    def test_every_public_harness_is_indexed_labelled_and_overridable(self):
        self.assertEqual(stores.HARNESSES, ("claude-code", "codex", "agy", "pi"))
        self.assertEqual(set(stores.LABELS), set(stores.HARNESSES))
        self.assertEqual(set(stores.OVERRIDES), set(stores.HARNESSES))

    def test_every_harness_is_readable_or_names_the_task_that_adds_its_reader(self):
        self.assertFalse(set(stores.READER_HARNESSES) & set(stores.READER_PENDING))
        self.assertEqual(set(stores.READER_HARNESSES) | set(stores.READER_PENDING), set(stores.HARNESSES))
        self.assertEqual(stores.READER_PENDING, {"agy": "obs-b09712", "pi": "obs-cf54d7"})
