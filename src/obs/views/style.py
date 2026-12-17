"""Terminal color policy and the entity styles pretty output paints with.

Roles follow tasks' pretty output: bold headings, dim chrome, and each project's
identity RGB as tasks JSON reports it. Callers pad and wrap plain text first and
paint last, so styling never changes visible width.
"""

from dataclasses import dataclass, field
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

    def project(self, prefix: str) -> str | None:
        if prefix not in self.projects:
            return None
        hex_color,index = self.projects[prefix]
        return self._color(_rgb(hex_color),index)


PLAIN = Painter()
