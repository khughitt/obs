import tempfile
from pathlib import Path
import unittest

from obs.spend import config


class SpendConfigTests(unittest.TestCase):
    def temp_dir(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        return Path(temp.name)

    def env_with(self, text=None):
        home = self.temp_dir()
        if text is not None:
            (home / "ops").mkdir()
            (home / "ops" / "obs.toml").write_text(text)
        return {"XDG_CONFIG_HOME": str(home)}

    def test_defaults_when_no_file(self):
        self.assertEqual(config.spend_config(self.env_with()), config.DEFAULTS)
        self.assertEqual(config.spend_config(self.env_with("[dashboard]\nx = 1\n")), config.DEFAULTS)

    def test_home_fallback(self):
        home = self.temp_dir()
        (home / ".config" / "ops").mkdir(parents=True)
        (home / ".config" / "ops" / "obs.toml").write_text("[spend]\nk_codex = 3\n")
        self.assertEqual(config.spend_config({"HOME": str(home)})["k_codex"], 3)

    def test_override_and_type_error(self):
        self.assertEqual(config.spend_config(self.env_with("[spend]\nk_codex = 3\n"))["k_codex"], 3)
        self.assertEqual(config.spend_config(self.env_with("[spend]\nk_claude_code = 2.5\n"))["k_claude_code"], 2.5)
        with self.assertRaises(ValueError):
            config.spend_config(self.env_with('[spend]\nk_codex = "x"\n'))
        with self.assertRaises(ValueError):
            config.spend_config(self.env_with("[spend]\nmin_trees = 1.5\n"))
        with self.assertRaises(ValueError):
            config.spend_config(self.env_with("[spend]\nmin_trees = true\n"))
        with self.assertRaises(ValueError):
            config.spend_config(self.env_with("spend = 1\n"))

    def test_non_positive_or_non_finite_value_rejected(self):
        for key, value in (("k_codex", "-1.0"), ("cycle_seconds", "0.0"), ("close_ratio", "nan"),
                           ("k_claude_code", "inf"), ("min_trees", "0"), ("starve_cycles", "-3")):
            with self.subTest(key=key, value=value):
                with self.assertRaisesRegex(ValueError, rf"spend\.{key} must be positive and finite"):
                    config.spend_config(self.env_with(f"[spend]\n{key} = {value}\n"))

    def test_no_config_home_raises(self):
        with self.assertRaisesRegex(ValueError, "neither XDG_CONFIG_HOME nor HOME"):
            config.spend_config({})

    def test_unknown_key_rejected(self):
        with self.assertRaises(ValueError):
            config.spend_config(self.env_with("[spend]\nbogus = 1\n"))

    def test_timer_defaults_match_unit(self):
        self.assertEqual(config.DEFAULTS["timer_interval_s"], 120)
        self.assertEqual(config.DEFAULTS["timer_accuracy_s"], 15)

    def test_listed_defaults(self):
        d = config.DEFAULTS
        self.assertEqual((d["window_hours"], d["stale_ms"], d["codex_s_per_mb"], d["claude_s_per_mb"]),
                         (72, 600_000, 0.155, 0.38))
        self.assertEqual(d["slice_bytes"], 8_388_608)

    def test_amendment_1_defaults(self):
        d = config.DEFAULTS
        self.assertEqual((d["window_hours"], d["info_window_hours"], d["k_claude_code"], d["k_codex"]),
                         (72, 24, 5.0, 3.5))
        self.assertNotIn("k", d)

    def test_k_key_is_unknown(self):
        with self.assertRaisesRegex(ValueError, r"\bk\b"):
            config.spend_config(self.env_with("[spend]\nk = 2.0\n"))

    def test_harness_k(self):
        self.assertEqual(config.harness_k(config.DEFAULTS, "claude-code"), 5.0)
        self.assertEqual(config.harness_k(config.DEFAULTS, "codex"), 3.5)
        with self.assertRaisesRegex(ValueError, "agy"):
            config.harness_k(config.DEFAULTS, "agy")


if __name__ == "__main__":
    unittest.main()
