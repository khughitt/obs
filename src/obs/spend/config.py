"""The `[spend]` table of `ops/obs.toml`."""

from collections.abc import Mapping
import math
import tomllib

from obs import state

# The timer values equal the obs-spend.timer unit's OnUnitActiveSec and AccuracySec.
DEFAULTS = {"k_claude_code": 5.0, "k_codex": 3.5, "window_hours": 72, "info_window_hours": 24, "history_days": 30,
            "min_trees": 200, "close_ratio": 0.8, "cycle_seconds": 20.0,
            "publish_reserve_seconds": 4.0, "slice_bytes": 8_388_608, "starve_cycles": 3,
            "stale_ms": 600_000, "baseline_max_age_days": 7, "timer_interval_s": 120,
            "timer_accuracy_s": 15, "admit_factor": 2.0, "codex_s_per_mb": 0.155,
            "claude_s_per_mb": 0.38}
FLOATS = {key for key, value in DEFAULTS.items() if isinstance(value, float)}


def _typed(key, value):
    if isinstance(value, bool):
        return False
    if key in FLOATS:
        return isinstance(value, (int, float))
    return isinstance(value, int)


def spend_config(env: Mapping[str, str]) -> dict:
    """DEFAULTS with the `[spend]` overrides from `$XDG_CONFIG_HOME/ops/obs.toml` (else
    `~/.config/ops/obs.toml`); an unknown key, a wrong type, a value that is not positive and
    finite, or an environment with neither variable raises ValueError."""
    path = state.config_file(env)
    table = tomllib.loads(path.read_text()).get("spend", {}) if path.is_file() else {}
    if not isinstance(table, dict):
        raise ValueError("spend must be a table")
    unknown = sorted(set(table) - set(DEFAULTS))
    if unknown:
        raise ValueError(f"unknown spend keys: {', '.join(unknown)}")
    out = dict(DEFAULTS)
    for key, value in table.items():
        if not _typed(key, value):
            raise ValueError(f"spend.{key} must be a {'number' if key in FLOATS else 'integer'}")
        if not (math.isfinite(value) and value > 0):
            raise ValueError(f"spend.{key} must be positive and finite, not {value!r}")
        out[key] = float(value) if key in FLOATS else value
    return out


def harness_k(cfg: dict, harness: str) -> float:
    """The trip multiple K of `harness`; a harness without one raises ValueError."""
    if harness == "claude-code":
        return cfg["k_claude_code"]
    if harness == "codex":
        return cfg["k_codex"]
    raise ValueError(f"no K for harness {harness!r}")
