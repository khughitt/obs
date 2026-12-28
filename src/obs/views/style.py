"""Terminal color policy and the entity styles pretty output paints with.

Roles follow tasks' pretty output: bold headings, dim chrome, and each project's
identity RGB as tasks JSON reports it. ops's shared renderer
(vendor/ops/ops_terminal.py) reads HQ's palette and does the conversions, escape codes
and measuring. Callers pad and wrap plain text first and paint last, so styling never
changes visible width.
"""

from dataclasses import dataclass, field
from pathlib import Path

import ops_terminal as terminal

HEADING = '1'
PALETTE_PATH = Path(__file__).resolve().parents[3] / "tools" / "palette.toml"
PALETTE = terminal.load_palette(PALETTE_PATH)
CHROME = PALETTE.roles["muted"].sgr

# Continuous scale in OKLCH: HQ's muted role has no colour, so the scale starts at a gray
# with the same 3:1 contrast on dark and light backgrounds as the palette's colours.
_CAUTION, _ALERT = (PALETTE.roles[name].colour.oklch for name in ("caution", "alert"))
_HEAT = ((0.0, (0.60, 0.0, _CAUTION[2])), (0.75, _CAUTION), (1.0, _ALERT))


def harness_rgbs():
    """Every harness and alias, in the colours the terminal uses, for the dashboard page."""
    return {name: "#{:02x}{:02x}{:02x}".format(*PALETTE.harness(name).rgb)
            for name in (*PALETTE.harnesses, *PALETTE.aliases)}


def _setting(env, name):
    choice = env.get(name)
    if choice not in (None, "auto", "always", "never"):
        raise ValueError(f"{name} must be 'auto', 'always' or 'never', not {choice!r}")
    return choice


def color_depth(flag, env, stream, *, default="never"):
    """The stream's SGR depth, None for no color. A supplied OBS_COLOR is validated even
    when something outranks it."""
    return terminal.color_depth(flag, _setting(env, "OBS_COLOR"), default, isatty=stream.isatty(), env=env)


def text_sizing(env, stream, depth):
    """Whether names may use kitty text sizing under OBS_TEXT_SIZING, `auto` when unset."""
    return terminal.text_sizing(_setting(env, "OBS_TEXT_SIZING") or "auto", depth, isatty=stream.isatty(), env=env)


@dataclass(frozen=True)
class Painter:
    """Styles for one SGR depth: "truecolor", "256" or None, which paints nothing.
    `projects` maps a prefix to its tasks identity color and xterm-256 index."""
    depth: str | None = None
    projects: dict = field(default_factory=dict)
    sizing: bool = False

    def paint(self, text: str, sgr: str | None) -> str:
        return terminal.paint(text, self.depth, sgr or "")

    def _identity(self, colour) -> str | None:
        return terminal.foreground(self.depth, colour.rgb, colour.xterm) if colour else None

    def harness(self, name: str) -> str | None:
        return self._identity(PALETTE.harness(name))

    def model(self, raw: str | None) -> str | None:
        return self._identity(PALETTE.model(raw).colour)

    def role(self, name: str) -> str:
        return ";".join(PALETTE.role(name, self.depth))

    def heat(self, fraction: float) -> str:
        """Gray through caution to alert as `fraction` goes from 0 to 1."""
        for (low, start), (high, end) in zip(_HEAT, _HEAT[1:]):
            if fraction <= high:
                break
        along = min(1.0, (fraction - low) / (high - low))
        return terminal.foreground(self.depth, terminal.oklch_rgb(*(a + (b - a) * along for a, b in zip(start, end))))

    def project(self, prefix: str) -> str | None:
        if prefix not in self.projects:
            return None
        color, index = self.projects[prefix]
        return terminal.foreground(self.depth, tuple(bytes.fromhex(color[1:])), index)


PLAIN = Painter()
