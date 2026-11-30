import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from obs.environment import _config as config


class EnvironmentConfigTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "home"
        self.home.mkdir()

    def env_with(self, text=None):
        config_home = self.root / "config"
        if text is not None:
            (config_home / "ops").mkdir(parents=True, exist_ok=True)
            (config_home / "ops" / "obs.toml").write_text(text)
        return {"XDG_CONFIG_HOME": str(config_home), "HOME": str(self.home)}

    def test_missing_table_is_not_configured(self):
        with self.assertRaises(config.NotConfigured):
            config.load(self.env_with())
        with self.assertRaises(config.NotConfigured):
            config.load(self.env_with("[spend]\nk_codex = 3\n"))

    def test_unknown_key_and_relative_dir_rejected(self):
        base = 'bin_dirs = ["/b"]\nskill_dirs = ["/s"]\nsystem_dirs = ["/usr/bin"]\n'
        cases = {
            "unknown key": ("[environment]\n" + base + "bogus = 1\n", "bogus"),
            "relative dir": ('[environment]\nbin_dirs = ["rel/bin"]\nskill_dirs = []\nsystem_dirs = []\n',
                             "absolute"),
            "user tilde": ('[environment]\nbin_dirs = ["~other/bin"]\nskill_dirs = []\nsystem_dirs = []\n',
                           "absolute"),
            "relative runtime": ("[environment]\n" + base + '[environment.runtimes]\nrelay = "lib/relay"\n',
                                 "absolute"),
            "datetime runtime": ("[environment]\n" + base + "[environment.runtimes]\nrelay = 2026-11-26T00:00:00Z\n",
                                 "string"),
            "wrong type": ('[environment]\nbin_dirs = "/b"\nskill_dirs = []\nsystem_dirs = []\n', "list"),
            "missing key": ('[environment]\nbin_dirs = ["/b"]\n', "skill_dirs"),
            "not a table": ("environment = 1\n", "table"),
        }
        for case, (text, message) in cases.items():
            with self.subTest(case=case), self.assertRaisesRegex(ValueError, message):
                config.load(self.env_with(text))

    def test_table_expands_home_and_hashes_its_canonical_json(self):
        text = ('[environment]\nbin_dirs = ["~/.local/bin", "/opt/bin"]\nskill_dirs = ["~/.agents/skills"]\n'
                'system_dirs = ["/usr/bin"]\n[environment.runtimes]\nrelay = "~/lib/relay"\n')
        loaded = config.load(self.env_with(text))
        self.assertEqual(loaded.bin_dirs, (self.home / ".local/bin", Path("/opt/bin")))
        self.assertEqual(loaded.skill_dirs, (self.home / ".agents/skills",))
        self.assertEqual(loaded.system_dirs, (Path("/usr/bin"),))
        self.assertEqual(loaded.runtimes, {"relay": self.home / "lib/relay"})
        table = {"bin_dirs": ["~/.local/bin", "/opt/bin"], "skill_dirs": ["~/.agents/skills"],
                 "system_dirs": ["/usr/bin"], "runtimes": {"relay": "~/lib/relay"}}
        canonical = json.dumps(table, sort_keys=True, separators=(",", ":")).encode()
        self.assertEqual(loaded.sha256, hashlib.sha256(canonical).hexdigest())

    def test_home_fallback_reads_the_spend_file(self):
        (self.home / ".config" / "ops").mkdir(parents=True)
        (self.home / ".config" / "ops" / "obs.toml").write_text(
            '[environment]\nbin_dirs = ["/b"]\nskill_dirs = []\nsystem_dirs = []\n')
        self.assertEqual(config.load({"HOME": str(self.home)}).bin_dirs, (Path("/b"),))
        with self.assertRaisesRegex(ValueError, "neither XDG_CONFIG_HOME nor HOME"):
            config.load({})


if __name__ == "__main__":
    unittest.main()
