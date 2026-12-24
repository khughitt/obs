"""Terminal color policy and the entity styles pretty output paints with.

Roles follow tasks' pretty output: bold headings, dim chrome, and each project's
identity RGB as tasks JSON reports it. Callers pad and wrap plain text first and
paint last, so styling never changes visible width.
"""

from dataclasses import dataclass, field
from functools import cache
import math
from pathlib import Path
import tomllib

HEADING = '1'
_PALETTE_PATH = Path(__file__).resolve().parents[3] / "tools" / "palette.toml"


def _load_palette(path):
    with path.open("rb") as stream:
        palette = tomllib.load(stream)
    if type(palette["version"]) is not int or palette["version"] != 1:
        raise ValueError(f"{path}: unsupported HQ palette version {palette['version']!r}")
    return palette


_PALETTE = _load_palette(_PALETTE_PATH)
_HARNESSES = {name: entry for key, entry in _PALETTE["harness"].items()
              for name in (key, *entry["aliases"])}
_MODELS = _PALETTE["model"]
_FAMILIES = {entry["family"]: key for key, entry in _MODELS.items()}
_VENDORS = {entry["prefix"]: (key, entry) for key, entry in _PALETTE["vendor"].items()}
CHROME = _PALETTE["role"]["muted"]["sgr"]


def harness_rgbs():
    """The same harness and alias colours used by the terminal and dashboard."""
    return {name: entry["rgb"] for name, entry in _HARNESSES.items()}


def _model_identity(raw):
    prefix, *tokens = (raw or "").lower().split("-")
    if prefix in _VENDORS:
        for token in tokens:
            key = f"{prefix}-{token}"
            if key in _MODELS:
                return key, "family"
        return _VENDORS[prefix][0], "vendor"
    if prefix in _FAMILIES:
        return _FAMILIES[prefix], "family"
    return "", "none"


# Continuous scale in OKLCH: HQ's muted role has no colour, so the scale starts at a gray
# with the same 3:1 contrast on dark and light backgrounds as the palette's colours.
_HEAT = ((0.0, (0.60, 0.0, _PALETTE["role"]["caution"]["oklch"][2])),
         (0.75, tuple(_PALETTE["role"]["caution"]["oklch"])),
         (1.0, tuple(_PALETTE["role"]["alert"]["oklch"])))
# kitty text sizing, as `tasks projects` draws names: twice normal size at most, and
# log-spaced fractions of that below it.
PROJECT_ROWS = 2
_PROJECT_SIZES = ((3, 5), (2, 3), (3, 4), (5, 6), (1, 1))


def _oklch_rgb(lightness, chroma, hue):
    a, b = chroma * math.cos(math.radians(hue)), chroma * math.sin(math.radians(hue))
    l, m, s = ((lightness + x * a + y * b) ** 3 for x, y in (
        (0.3963377774, 0.2158037573), (-0.1055613458, -0.0638541728), (-0.0894841775, -1.2914855480)))
    linear = (4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s,
              -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s,
              -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s)
    clipped = (min(1.0, max(0.0, value)) for value in linear)
    return tuple(round(255 * (12.92 * v if v <= 0.0031308 else 1.055 * v ** (1 / 2.4) - 0.055))
                 for v in clipped)


@cache
def _xterm(rgb):
    """The nearest color in the fixed part of the 256-color palette."""
    levels = (0, 95, 135, 175, 215, 255)
    cube = {16 + 36 * r + 6 * g + b: (levels[r], levels[g], levels[b])
            for r in range(6) for g in range(6) for b in range(6)}
    grays = {232 + i: (8 + 10 * i,) * 3 for i in range(24)}
    return min((cube | grays).items(), key=lambda entry: math.dist(entry[1], rgb))[0]


def text_sizing(env, stream, *, enabled):
    """Whether names may use kitty text sizing. `auto` needs color on a kitty terminal
    outside tmux, as in tasks."""
    choice = env.get("OBS_TEXT_SIZING", "auto")
    if choice not in ("auto", "always", "never"):
        raise ValueError(f"OBS_TEXT_SIZING must be 'auto', 'always' or 'never', not {choice!r}")
    if choice == "auto":
        return enabled and stream.isatty() and env.get("TERM") == "xterm-kitty" and not env.get("TMUX")
    return enabled and choice == "always"


def resolve_color(choice: str | None, env: dict, *, default: str = "never") -> str:
    """Explicit always or never wins. Nonempty NO_COLOR suppresses auto and OBS_COLOR.
    A supplied OBS_COLOR is validated even when something outranks it."""
    configured = env.get('OBS_COLOR')
    if configured is not None and configured not in ('auto','always','never'):
        raise ValueError(f"OBS_COLOR must be 'auto', 'always' or 'never', not {configured!r}")
    if choice in ('always', 'never'):
        return choice
    if env.get('NO_COLOR'):
        return 'never'
    return choice or configured or default


def color_enabled(stream, mode: str) -> bool:
    if mode=='auto':
        return stream.isatty()
    return {'always':True,'never':False}[mode]


def truecolor(env: dict) -> bool:
    return env.get('COLORTERM') in ('truecolor','24bit')


def paint(text: str, sgr: str | None, enabled: bool) -> str:
    return f'\x1b[{sgr}m{text}\x1b[0m' if enabled and sgr and text else text


def _rgb(hex_color: str) -> tuple[int, int, int]:
    return int(hex_color[1:3],16),int(hex_color[3:5],16),int(hex_color[5:7],16)


@dataclass(frozen=True)
class Painter:
    """`projects` maps a prefix to its tasks identity color and xterm-256 index."""
    enabled: bool = False
    truecolor: bool = False
    projects: dict = field(default_factory=dict)
    sizing: bool = False

    def paint(self, text: str, sgr: str | None) -> str:
        return paint(text,sgr,self.enabled)

    def _color(self, rgb, index) -> str:
        return '38;2;{};{};{}'.format(*rgb) if self.truecolor else f'38;5;{index}'

    def _palette_color(self, entry):
        return self._color(_rgb(entry["rgb"]), entry["xterm"])

    def harness(self, name: str) -> str | None:
        entry = _HARNESSES.get(name)
        return self._palette_color(entry) if entry else None

    def model(self, raw: str | None) -> str | None:
        key, kind = _model_identity(raw)
        if kind == "none":
            return None
        return self._palette_color(_PALETTE["model" if kind == "family" else "vendor"][key])

    def role(self, name: str) -> str:
        entry = _PALETTE["role"][name]
        return ";".join(filter(None, (entry["sgr"], self._palette_color(entry) if "rgb" in entry else None)))

    def heat(self, fraction: float) -> str:
        """Gray through caution to alert as `fraction` goes from 0 to 1."""
        for (low, start), (high, end) in zip(_HEAT, _HEAT[1:]):
            if fraction <= high:
                break
        along = min(1.0, (fraction - low) / (high - low))
        rgb = _oklch_rgb(*(a + (b - a) * along for a, b in zip(start, end)))
        return self._color(rgb, None if self.truecolor else _xterm(rgb))

    def sized_project(self, prefix: str, total: int, largest: int) -> tuple[str, int]:
        """A name scaled by its share of the largest total on a log scale, and its cells."""
        along = math.log1p(total) / math.log1p(largest) if largest else 1
        top, bottom = _PROJECT_SIZES[min(int(along * len(_PROJECT_SIZES)), len(_PROJECT_SIZES) - 1)]
        sgr = self.project(prefix)
        if top == bottom:
            return self.paint(f"\x1b]66;s={PROJECT_ROWS};{prefix}\x07", sgr), PROJECT_ROWS * len(prefix)
        # kitty limits a run's explicit width to seven scaled cells.
        length = 7 * bottom // top
        text, cells = "", 0
        for start in range(0, len(prefix), length):
            run = prefix[start:start + length]
            width = math.ceil(len(run) * top / bottom)
            text += f"\x1b]66;s={PROJECT_ROWS}:n={top}:d={bottom}:w={width}:v=1;{run}\x07"
            cells += PROJECT_ROWS * width
        return self.paint(text, sgr), cells

    def project(self, prefix: str) -> str | None:
        if prefix not in self.projects:
            return None
        hex_color,index = self.projects[prefix]
        return self._color(_rgb(hex_color),index)


PLAIN = Painter()
