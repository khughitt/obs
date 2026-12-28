"""The plain table every report's rows render as."""

import ops_terminal as terminal

from obs.views import style

# Columns whose view rounds them to fewer than the table's two decimals.
DECIMALS = {'days_overdue': 1, 'days_unresolved': 1}


def wrap_display(text, width):
    """Break plain text on spaces, or split a long label between display groups. Each part
    holds at least one group, even one wider than `width`."""
    text = text.rstrip()
    while text:
        used = 0
        end = 0
        for group, cells in terminal.display_groups(text):
            if end and used + cells > width:
                break
            used += cells
            end += len(group)
        if end == len(text):
            yield text
            return
        if not text[end].isspace():
            space = text.rfind(" ", 0, end)
            if space > 0 and text[:space].strip():
                end = space
        yield text[:end].rstrip()
        text = text[end:].lstrip()


def wrap_lines(lines, width):
    for line in lines:
        if terminal.display_width(line) <= width:
            yield line
            continue
        indent = line[:len(line) - len(line.lstrip())]
        current = indent
        for word in line.split():
            if current.strip():
                next_line = f"{current} {word}"
                if terminal.display_width(next_line) <= width:
                    current = next_line
                else:
                    yield current
                    current = "    " + word
            else:
                current += word
        yield current


def table(rows, *, painter=None, cell_style=None, width=None, format_cell=None):
    """Rows of one shape as aligned columns: numbers right, text left, None as `-`.

    An enabled `painter` dims the header row and `-` cells and paints each other
    cell with `cell_style(key, row)`; padding stays outside the escapes, so the
    unstyled bytes are unchanged."""
    if not rows:
        return ''
    keys = [key for key in rows[0] if not isinstance(rows[0][key], (list, dict))]
    def value(key, item):
        if item is None:
            return '-'
        if format_cell is not None and (formatted := format_cell(key, item)) is not None:
            return formatted
        return f'{item:.{DECIMALS.get(key, 2)}f}' if isinstance(item, float) else str(item)

    cells = [[value(key, row[key]) for key in keys] for row in rows]
    widths = [max(terminal.display_width(key), *(terminal.display_width(row[i]) for row in cells)) for i, key in enumerate(keys)]
    # A column is numeric when any row holds a number there, so its empty cells align too.
    numeric = {key for key in keys if any(isinstance(row[key], (int, float)) for row in rows)}
    enabled = painter is not None and painter.depth is not None

    def decoration(key, row):
        if not enabled:
            return None
        return style.CHROME if row[key] is None else cell_style(key, row) if cell_style else None

    def cell(text, size, right, sgr):
        pad = " " * max(0, size - terminal.display_width(text))
        painted = painter.paint(text, sgr) if enabled else text
        return pad + painted if right else painted + pad

    if width is not None and sum(widths) + 2 * (len(widths) - 1) > width:
        lines = []
        for row, values in zip(rows, cells):
            if lines:
                lines.append("")
            identity = values[0]
            lines.extend(cell(part, 0, False, decoration(keys[0], row))
                         for part in wrap_display(identity, width))
            for key, value in zip(keys[1:], values[1:]):
                label = f"{key}:"
                sgr = decoration(key, row)
                if terminal.display_width(label) + terminal.display_width(value) + 3 <= width:
                    lines.append(f"  {label} " + cell(value, 0, False, sgr))
                else:
                    lines.extend("  " + part for part in wrap_display(label, max(1, width - 2)))
                    parts = [value] if key in numeric else wrap_display(value, max(1, width - 4))
                    lines.extend("    " + cell(part, 0, False, sgr) for part in parts)
        return '\n'.join(lines)

    lines = ['  '.join(cell(key, size, False, style.CHROME) for key, size in zip(keys, widths)).rstrip()]
    for row, values in zip(rows, cells):
        lines.append('  '.join(
            cell(value, size, key in numeric, decoration(key, row))
            for key, value, size in zip(keys, values, widths)).rstrip())
    return '\n'.join(lines)
