"""Unstyled terminal text blocks, laid out before per-line decoration."""

import math
import re
from collections.abc import Callable
from dataclasses import dataclass

from obs.views.table import display_width, wrap_display

SPARK = '▁▂▃▄▅▆▇█'


def wrap(text: str, width: int) -> list[str]:
    return list(wrap_display(text.translate(str.maketrans('\t\n\r', '   ')), width)) or ['']


def visible(text: str) -> int:
    return display_width(re.sub(r'\x1b\[[0-9;]*m', '', text))


@dataclass(frozen=True)
class Rule:
    label: str | None = None


def panel(title: str | None, body: list[str | Rule], width: int, *,
          footer: str | None = None, chrome: Callable[[str], str] = lambda s: s) -> list[str]:
    content_width = max(1, width - 4)

    def fits(label):
        return label is not None and visible(label) <= width - 6

    def border(left, right, label=None):
        if fits(label):
            return chrome(left+'─ ') + label + chrome(' '+'─'*(width-visible(label)-5)+right)
        return chrome(left+'─'*max(0, width-2)+right)

    def content(line):
        padding = content_width - visible(line)
        return chrome('│ ') + line + (chrome(' '*padding+' │') if padding >= 0 else '')

    lines = [border('╭', '╮', title)]
    if title is not None and not fits(title):
        lines.extend(content(line) for line in wrap(title, content_width))
    for item in body:
        if isinstance(item, Rule):
            lines.append(border('├', '┤', item.label))
            if item.label is not None and not fits(item.label):
                lines.extend(content(line) for line in wrap(item.label, content_width))
        else:
            lines.append(content(item))
    lines.append(border('╰', '╯', footer))
    if footer is not None and not fits(footer):
        lines.extend(wrap(footer, width))
    return lines


def spark(values: list[float | None], height: int) -> list[str]:
    maximum = max((v for v in values if v is not None),default=0)
    rows = ['']*height
    for value in values:
        level = math.ceil(value/maximum*8*height) if value else 0
        for row in range(height):
            filled = min(8,max(0,level-8*(height-row-1)))
            glyph = SPARK[filled-1] if filled else ' '
            if row==height-1 and not level:
                glyph = '×' if value is None else '·'
            rows[row] += glyph
    return rows
