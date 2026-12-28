"""Shared report primitives. Use plain single-line text until the final paint step."""
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from functools import cache
import math
from pathlib import Path
import re
import tomllib
import unicodedata

__all__ = [
    "Colour", "Match", "Palette", "PaletteError", "Role", "beside_scaled", "clip",
    "color_depth", "display_groups", "display_width", "foreground", "load_palette",
    "oklab", "oklch_rgb", "paint", "scaled_name", "text_sizing", "xterm_index",
]

RGB = tuple[int, int, int]

# wcwidth 0.9.6, table_vs16.py, VS16_NARROW_TO_WIDE["9.0.0"].
# The licence notices for this table and the HQ code are at the end of this file.
_VS16_RANGES = (
    (0x0023, 0x0023), (0x002A, 0x002A), (0x0030, 0x0039), (0x00A9, 0x00A9),
    (0x00AE, 0x00AE), (0x203C, 0x203C), (0x2049, 0x2049), (0x2122, 0x2122),
    (0x2139, 0x2139), (0x2194, 0x2199), (0x21A9, 0x21AA), (0x2328, 0x2328),
    (0x23CF, 0x23CF), (0x23ED, 0x23EF), (0x23F1, 0x23F2), (0x23F8, 0x23FA),
    (0x24C2, 0x24C2), (0x25AA, 0x25AB), (0x25B6, 0x25B6), (0x25C0, 0x25C0),
    (0x25FB, 0x25FC), (0x2600, 0x2604), (0x260E, 0x260E), (0x2611, 0x2611),
    (0x2618, 0x2618), (0x261D, 0x261D), (0x2620, 0x2620), (0x2622, 0x2623),
    (0x2626, 0x2626), (0x262A, 0x262A), (0x262E, 0x262F), (0x2638, 0x263A),
    (0x2640, 0x2640), (0x2642, 0x2642), (0x265F, 0x2660), (0x2663, 0x2663),
    (0x2665, 0x2666), (0x2668, 0x2668), (0x267B, 0x267B), (0x267E, 0x267E),
    (0x2692, 0x2692), (0x2694, 0x2697), (0x2699, 0x2699), (0x269B, 0x269C),
    (0x26A0, 0x26A0), (0x26A7, 0x26A7), (0x26B0, 0x26B1), (0x26C8, 0x26C8),
    (0x26CF, 0x26CF), (0x26D1, 0x26D1), (0x26D3, 0x26D3), (0x26E9, 0x26E9),
    (0x26F0, 0x26F1), (0x26F4, 0x26F4), (0x26F7, 0x26F9), (0x2702, 0x2702),
    (0x2708, 0x2709), (0x270C, 0x270D), (0x270F, 0x270F), (0x2712, 0x2712),
    (0x2714, 0x2714), (0x2716, 0x2716), (0x271D, 0x271D), (0x2721, 0x2721),
    (0x2733, 0x2734), (0x2744, 0x2744), (0x2747, 0x2747), (0x2763, 0x2764),
    (0x27A1, 0x27A1), (0x2934, 0x2935), (0x2B05, 0x2B07), (0x1F170, 0x1F171),
    (0x1F17E, 0x1F17F), (0x1F321, 0x1F321), (0x1F324, 0x1F32C), (0x1F336, 0x1F336),
    (0x1F37D, 0x1F37D), (0x1F396, 0x1F397), (0x1F399, 0x1F39B), (0x1F39E, 0x1F39F),
    (0x1F3CB, 0x1F3CE), (0x1F3D4, 0x1F3DF), (0x1F3F3, 0x1F3F3), (0x1F3F5, 0x1F3F5),
    (0x1F3F7, 0x1F3F7), (0x1F43F, 0x1F43F), (0x1F441, 0x1F441), (0x1F4FD, 0x1F4FD),
    (0x1F549, 0x1F54A), (0x1F56F, 0x1F570), (0x1F573, 0x1F579), (0x1F587, 0x1F587),
    (0x1F58A, 0x1F58D), (0x1F590, 0x1F590), (0x1F5A5, 0x1F5A5), (0x1F5A8, 0x1F5A8),
    (0x1F5B1, 0x1F5B2), (0x1F5BC, 0x1F5BC), (0x1F5C2, 0x1F5C4), (0x1F5D1, 0x1F5D3),
    (0x1F5DC, 0x1F5DE), (0x1F5E1, 0x1F5E1), (0x1F5E3, 0x1F5E3), (0x1F5E8, 0x1F5E8),
    (0x1F5EF, 0x1F5EF), (0x1F5F3, 0x1F5F3), (0x1F5FA, 0x1F5FA), (0x1F6CB, 0x1F6CB),
    (0x1F6CD, 0x1F6CF), (0x1F6E0, 0x1F6E5), (0x1F6E9, 0x1F6E9), (0x1F6F0, 0x1F6F0),
    (0x1F6F3, 0x1F6F3),
)
_VS16 = frozenset(chr(c) for start, end in _VS16_RANGES for c in range(start, end + 1))
_BARE_WIDE = frozenset(map(chr, (0x261D, 0x26F9, 0x270C, 0x270D, 0x1F3CB, 0x1F3CC, 0x1F574, 0x1F575, 0x1F590)))
_SGR = re.compile(r"\x1b\[[0-9;:]*m")


def _member(text: str, start: int) -> tuple[int, int, bool]:
    """End offset, cells and join eligibility for one base and its modifiers.

    Pair regional indicators before handling joins. VS15 narrows the whole
    symbol join set, including wide bases outside the VS16 table.
    """
    base = text[start]
    end = start + 1
    if "\U0001f1e6" <= base <= "\U0001f1ff":
        if end < len(text) and "\U0001f1e6" <= text[end] <= "\U0001f1ff":
            end += 1
        cells, symbol = 2, False
    else:
        wide = unicodedata.east_asian_width(base) in ("W", "F")
        symbol = (not base.isascii() and base in _VS16 or "\U0001f000" <= base <= "\U0001faff"
                  or wide and "\u2300" <= base <= "\u2bff")
        cells = 2 if wide or base in _BARE_WIDE else 1
        if unicodedata.category(base) in ("Mn", "Me", "Cf"):
            cells = 0
    while end < len(text):
        char = text[end]
        if char == "\ufe0e" and symbol:
            cells = 1
        elif char == "\ufe0f" and base in _VS16:
            cells = 2
        elif (unicodedata.category(char) not in ("Mn", "Me", "Cf")
              and not (symbol and "\U0001f3fb" <= char <= "\U0001f3ff")):
            break
        end += 1
        if char == "\u200d":
            break
    return end, cells, symbol


def display_groups(text: str) -> Iterator[tuple[str, int]]:
    """Yield intact groups and cell counts. Kitty keeps the first member's width
    in symbol joins, even when a later member is wider. This is a terminal
    approximation, not full Unicode grapheme segmentation.
    """
    start = 0
    while start < len(text):
        end, cells, symbol = _member(text, start)
        while symbol and end < len(text) and text[end - 1] == "\u200d":
            after, _, eligible = _member(text, end)
            if not eligible:
                break
            end = after
        yield text[start:end], cells
        start = end


def display_width(text: str) -> int:
    """Measure one line, ignoring SGR decoration."""
    return sum(cells for _, cells in display_groups(_SGR.sub("", text)))


def clip(text: str, limit: int) -> str:
    """Clip plain text, reserving a cell for the ellipsis only on overflow."""
    if limit <= 0:
        return ""
    used = cut = 0
    for group, cells in display_groups(text):
        used += cells
        if used > limit:
            return text[:cut] + "…"
        if used < limit:
            cut += len(group)
    return text


def color_depth(flag: str | None, setting: str | None, default: str, *,
                isatty: bool, env: Mapping[str, str]) -> str | None:
    """Resolve the stream's SGR depth from explicit inputs, without reading the host."""
    choice = flag if flag is not None else setting if setting is not None else default
    if choice not in ("always", "auto", "never"):
        raise ValueError(f"invalid color mode {choice!r}; expected 'auto', 'always', or 'never'")
    if choice == "never" or (choice == "auto" and not isatty) or (flag != "always" and env.get("NO_COLOR")):
        return None
    return "truecolor" if env.get("COLORTERM") in ("truecolor", "24bit") else "256"


def foreground(depth: str | None, rgb: RGB, index: int | None = None) -> str:
    """SGR parameters for a supplied RGB and optional authoritative xterm slot."""
    if depth is None:
        return ""
    if depth == "truecolor":
        return "38;2;{};{};{}".format(*rgb)
    if depth != "256":
        raise ValueError(f"unknown color depth {depth!r}")
    return f"38;5;{index if index is not None else xterm_index(rgb)}"


def paint(text: str, depth: str | None, *params: str) -> str:
    sgr = ";".join(p for p in params if p)
    return f"\033[{sgr}m{text}\033[0m" if depth and text and sgr else text


# Colour conversions, palette validation and OSC 66 sizing adapted from HQ
# tools/hq_cli/color.py and tools/palette at 1d891027.
def oklch_rgb(lightness: float, chroma: float, hue: float) -> RGB:
    a = chroma * math.cos(math.radians(hue))
    b = chroma * math.sin(math.radians(hue))
    l_ = (lightness + 0.3963377774 * a + 0.2158037573 * b) ** 3
    m_ = (lightness - 0.1055613458 * a - 0.0638541728 * b) ** 3
    s_ = (lightness - 0.0894841775 * a - 1.2914855480 * b) ** 3
    linear = (4.0767416621 * l_ - 3.3077115913 * m_ + 0.2309699292 * s_,
              -1.2684380046 * l_ + 2.6097574011 * m_ - 0.3413193965 * s_,
              -0.0041960863 * l_ - 0.7034186147 * m_ + 1.7076147010 * s_)
    r, g, b = (round(255 * _encode(min(1.0, max(0.0, c)))) for c in linear)
    return r, g, b


def _encode(linear: float) -> float:
    return 12.92 * linear if linear <= 0.0031308 else 1.055 * linear ** (1 / 2.4) - 0.055


def _decode(channel: int) -> float:
    c = channel / 255
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def oklab(rgb: RGB) -> tuple[float, float, float]:
    r, g, b = (_decode(c) for c in rgb)
    l_ = (0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b) ** (1 / 3)
    m_ = (0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b) ** (1 / 3)
    s_ = (0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b) ** (1 / 3)
    return (0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_,
            1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_,
            0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_)


# xterm-256 entries that keep 3:1 contrast on both a dark (#1e1e1e) and a white background:
# their relative luminance lies between those two limits.
LEGIBLE_LUMINANCE = (3 * (_decode(0x1e) + 0.05) - 0.05,
                    1.05 / 3 - 0.05)


def _xterm_rgb(index: int) -> RGB:
    if index >= 232:
        return (8 + 10 * (index - 232),) * 3
    levels = (0, 95, 135, 175, 215, 255)
    index -= 16
    return levels[index // 36], levels[index // 6 % 6], levels[index % 6]


@cache
def _legible_xterm() -> dict[int, tuple[float, float, float]]:
    low, high = LEGIBLE_LUMINANCE
    return {index: oklab(_xterm_rgb(index)) for index in range(16, 256)
            if low <= sum(w * _decode(c) for w, c in zip((0.2126, 0.7152, 0.0722), _xterm_rgb(index))) <= high}


def xterm_index(rgb: RGB) -> int:
    """Nearest eligible slot in OKLab. Ascending iteration breaks ties by index."""
    target = oklab(rgb)
    slots = _legible_xterm()
    return min(slots, key=lambda i: sum((a - b) ** 2 for a, b in zip(slots[i], target)))


VERSION = 1
MATCHES = ("family", "vendor", "none")


class PaletteError(ValueError):
    """palette.toml breaks its contract."""


@dataclass(frozen=True)
class Colour:
    rgb: tuple[int, int, int]
    xterm: int
    oklch: tuple[float, float, float]


@dataclass(frozen=True)
class Role:
    colour: Colour | None   # None for an SGR-only role
    sgr: str
    meaning: str


@dataclass(frozen=True)
class Match:
    """How a raw model id resolved: a family key, a vendor name, or nothing."""
    key: str | None
    how: str                # one of MATCHES
    colour: Colour | None


@dataclass(frozen=True)
class Palette:
    harnesses: dict[str, Colour]
    aliases: dict[str, str]                 # alias -> harness name
    vendors: dict[str, tuple[str, Colour]]  # prefix -> (vendor name, fallback colour)
    families: dict[str, str]                # family token -> model key
    models: dict[str, Colour]               # model key -> colour
    roles: dict[str, Role]
    cases: tuple[tuple[str, str, str], ...]  # (raw, expect, match)

    def harness(self, name: str) -> Colour | None:
        return self.harnesses.get(self.aliases.get(name, name))

    def model(self, raw: str | None) -> Match:
        """First token naming a vendor prefix selects the vendor, and the first later token
        naming one of its families selects the family; an id that starts with a family
        token (a renderer that stripped the vendor) selects that family."""
        tokens = (raw or "").lower().split("-")
        if tokens[0] in self.vendors:
            vendor, fallback = self.vendors[tokens[0]]
            for token in tokens[1:]:
                key = f"{tokens[0]}-{token}"
                if key in self.models:
                    return Match(key, "family", self.models[key])
            return Match(vendor, "vendor", fallback)
        if tokens[0] in self.families:
            key = self.families[tokens[0]]
            return Match(key, "family", self.models[key])
        return Match(None, "none", None)

    def role(self, name: str, depth: str | None) -> tuple[str, ...]:
        """Return style parameters, retaining SGR-only roles such as muted."""
        role = self.roles[name]
        params = (role.sgr,) if role.sgr else ()
        if role.colour and depth:
            params += (foreground(depth, role.colour.rgb, role.colour.xterm),)
        return params


def load_palette(path: Path) -> Palette:
    try:
        with path.open("rb") as stream:
            data = tomllib.load(stream)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise PaletteError(f"{path}: {error}") from None
    _keys(data, "palette", required={"version", "harness", "vendor", "model", "role", "case"})
    if type(data["version"]) is not int or data["version"] != VERSION:
        raise PaletteError(f"version {data['version']!r} is not {VERSION}")
    for section in ("harness", "vendor", "model", "role"):
        if not isinstance(data[section], dict):
            raise PaletteError(f"{section} is not a table")
    if not isinstance(data["case"], list):
        raise PaletteError("case is not an array of tables")
    harnesses, aliases = {}, {}
    for name, entry in data["harness"].items():
        _keys(entry, f"harness.{name}", required={"aliases", "rgb", "xterm", "oklch"})
        harnesses[name] = _colour(entry, f"harness.{name}")
        for alias in _strings(entry["aliases"], f"harness.{name}.aliases"):
            if alias in aliases or alias in data["harness"]:
                raise PaletteError(f"harness alias {alias!r} is not unique")
            aliases[alias] = name
    vendors, names = {}, {}
    for name, entry in data["vendor"].items():
        _keys(entry, f"vendor.{name}", required={"prefix", "rgb", "xterm", "oklch"})
        prefix = _token(entry["prefix"], f"vendor.{name}.prefix")
        if prefix in vendors:
            raise PaletteError(f"vendor prefix {prefix!r} is not unique")
        vendors[prefix] = (name, _colour(entry, f"vendor.{name}"))
        names[name] = prefix
    families, models = {}, {}
    for key, entry in data["model"].items():
        _keys(entry, f"model.{key}", required={"vendor", "family", "rgb", "xterm", "oklch"})
        if _string(entry["vendor"], f"model.{key}.vendor") not in names:
            raise PaletteError(f"model.{key}: unknown vendor {entry['vendor']!r}")
        family = _token(entry["family"], f"model.{key}.family")
        if key != f"{names[entry['vendor']]}-{family}":
            raise PaletteError(f"model.{key}: key is not {names[entry['vendor']]}-{family}")
        if family in families or family in vendors:
            raise PaletteError(f"model family {family!r} is not unique")
        families[family] = key
        models[key] = _colour(entry, f"model.{key}")
    roles = {}
    for name, entry in data["role"].items():
        if not isinstance(entry, dict):
            raise PaletteError(f"role.{name} is not a table")
        colour_keys = {"rgb", "xterm", "oklch"}
        has_colour = bool(colour_keys & entry.keys())
        _keys(entry, f"role.{name}", required={"sgr", "meaning"} | (colour_keys if has_colour else set()))
        sgr = _string(entry["sgr"], f"role.{name}.sgr")
        if not re.fullmatch(r"([0-9]+(;[0-9]+)*)?", sgr) or not (has_colour or sgr):
            raise PaletteError(f"role.{name}: sgr {entry['sgr']!r} is not SGR parameters")
        roles[name] = Role(_colour(entry, f"role.{name}") if has_colour else None, sgr,
                           _string(entry["meaning"], f"role.{name}.meaning"))
    cases = []
    for index, entry in enumerate(data["case"]):
        _keys(entry, f"case[{index}]", required={"raw", "expect", "match"})
        raw, expect, how = _strings([entry["raw"], entry["expect"], entry["match"]], f"case[{index}]")
        if how not in MATCHES:
            raise PaletteError(f"case[{index}]: match {how!r} is not one of {MATCHES}")
        cases.append((raw, expect, how))
    return Palette(harnesses, aliases, vendors, families, models, roles, tuple(cases))


def _keys(entry: object, where: str, required: set[str]) -> None:
    if not isinstance(entry, dict):
        raise PaletteError(f"{where} is not a table")
    if missing := required - entry.keys():
        raise PaletteError(f"{where}: missing {sorted(missing)}")
    if extra := entry.keys() - required:
        raise PaletteError(f"{where}: unknown {sorted(extra)}")


def _strings(values: object, where: str) -> list[str]:
    if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
        raise PaletteError(f"{where} is not a list of strings")
    return values


def _string(value: object, where: str) -> str:
    if not isinstance(value, str):
        raise PaletteError(f"{where}: {value!r} is not a string")
    return value


def _token(value: object, where: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9.]+", value):
        raise PaletteError(f"{where}: {value!r} is not a lowercase token without '-'")
    return value


def _colour(entry: dict, where: str) -> Colour:
    rgb, xterm, oklch = entry["rgb"], entry["xterm"], entry["oklch"]
    if not isinstance(rgb, str) or not re.fullmatch(r"#[0-9a-f]{6}", rgb):
        raise PaletteError(f"{where}: rgb {rgb!r} is not #rrggbb")
    if type(xterm) is not int or not 16 <= xterm <= 255:
        raise PaletteError(f"{where}: xterm {xterm!r} is not an integer in 16..255")
    if (not isinstance(oklch, list) or len(oklch) != 3
            or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in oklch)):
        raise PaletteError(f"{where}: oklch {oklch!r} is not [lightness, chroma, hue]")
    return Colour((int(rgb[1:3], 16), int(rgb[3:5], 16), int(rgb[5:7], 16)), xterm,
                  (float(oklch[0]), float(oklch[1]), float(oklch[2])))


def text_sizing(choice: str, depth: str | None, *, isatty: bool, env: Mapping[str, str]) -> bool:
    if choice not in ("auto", "always", "never"):
        raise ValueError(f"invalid text sizing {choice!r}")
    if depth is None or choice == "never":
        return False
    return choice == "always" or (isatty and env.get("TERM") == "xterm-kitty" and not env.get("TMUX"))


# kitty text sizing (OSC 66), as `tasks projects` draws names: a block two rows tall holding
# text at up to twice the normal size, in log-spaced fractions of that.
NAME_ROWS = 2
NAME_SIZES = ((3, 5), (2, 3), (3, 4), (5, 6), (1, 1))
KITTY_RUN = 7   # kitty limits a run's explicit width to seven scaled cells


def scaled_name(name: str, total: int, largest: int) -> tuple[str, int]:
    """An ASCII project prefix scaled by its share of the largest total on a log scale,
    centred over its two rows, and the terminal cells it takes."""
    if not name.isascii() or not name.isprintable() or not 0 <= total <= largest:
        raise ValueError("expected a printable ASCII prefix and 0 <= total <= largest")
    along = math.log1p(total) / math.log1p(largest) if largest else 1
    top, bottom = NAME_SIZES[min(int(along * len(NAME_SIZES)), len(NAME_SIZES) - 1)]
    if top == bottom:
        return f"\x1b]66;s={NAME_ROWS};{name}\x07", NAME_ROWS * len(name)
    length = KITTY_RUN * bottom // top
    text, cells = "", 0
    for start in range(0, len(name), length):
        run = name[start:start + length]
        width = math.ceil(len(run) * top / bottom)
        text += f"\x1b]66;s={NAME_ROWS}:n={top}:d={bottom}:w={width}:v=2;{run}\x07"
        cells += NAME_ROWS * width
    return text, cells


def _runs(text: str) -> Iterator[tuple[str, int]]:
    """Kitty spaces wide groups unevenly and can render mixed emoji runs as boxes."""
    pending = ""
    used = 0
    for group, cells in display_groups(text):
        alone = cells == 2 or any(c >= "\U0001f000" for c in group)
        if used and (alone or used + cells > NAME_ROWS * KITTY_RUN):
            yield pending, used
            pending, used = "", 0
        pending += group
        used += cells
        if alone and used:
            yield pending, used
            pending, used = "", 0
    if used:
        yield pending, used


def beside_scaled(text: str, *, right: bool = False) -> tuple[str, int]:
    """Centre a plain label across two rows. Count the blank in each odd run."""
    if re.search(r"[\x00-\x1f\x7f-\x9f]", text):
        raise ValueError("expected plain text without terminal controls")
    drawn = []
    total = 0
    for run, cells in _runs(text):
        scaled = (cells + 1) // 2
        blank = " " * (cells % 2)
        label = blank + run if right else run + blank
        drawn.append(f"\033]66;s=2:n=1:d=2:w={scaled}:v=2;{label}\007")
        total += NAME_ROWS * scaled
    return "".join(drawn), total


# wcwidth 0.9.6
# The MIT License (MIT)
#
# Copyright (c) 2014 Jeff Quast <contact@jeffquast.com>
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
#
# Markus Kuhn -- 2007-05-26 (Unicode 5.0)
#
# Permission to use, copy, modify, and distribute this software
# for any purpose and without fee is hereby granted. The author
# disclaims all warranties with regard to this software.


# HQ
# MIT License
#
# Copyright (c) 2026 Keith Hughitt
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
