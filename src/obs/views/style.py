"""Terminal color policy and the entity styles pretty output paints with.

Roles follow tasks' pretty output: bold headings, dim chrome, and each project's
identity RGB as tasks JSON reports it. Callers pad and wrap plain text first and
paint last, so styling never changes visible width.
"""

from dataclasses import dataclass, field

HEADING = '1'
CHROME = '2'
CAUTION = '33'
# hq 6d032770, tools/hq_cli/color.py; shared-role adoption is owned by obs-9521de.
HARNESS_COLORS = {'claude-code':((217,126,56),166),
                  'codex':((75,153,215),32),'agy':((67,148,88),65)}


def resolve_color(choice: str | None, env: dict) -> str:
    """Explicit always or never wins. Nonempty NO_COLOR suppresses auto and OBS_COLOR.
    A supplied OBS_COLOR is validated even when something outranks it."""
    configured = env.get('OBS_COLOR')
    if configured is not None and configured not in ('auto','always','never'):
        raise ValueError(f"OBS_COLOR must be 'auto', 'always' or 'never', not {configured!r}")
    if choice in ('always', 'never'):
        return choice
    if env.get('NO_COLOR'):
        return 'never'
    return choice or configured or 'never'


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

    def harness(self, name: str) -> str | None:
        if name not in HARNESS_COLORS:
            return None
        return self._color(*HARNESS_COLORS[name])

    def project(self, prefix: str) -> str | None:
        if prefix not in self.projects:
            return None
        hex_color,index = self.projects[prefix]
        return self._color(_rgb(hex_color),index)


PLAIN = Painter()
