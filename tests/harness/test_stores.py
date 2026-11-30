"""Normalized discovery selection and mirror filtering in obs.harness.stores."""
from pathlib import Path
import unittest

from obs import decoder
from obs.harness import stores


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
