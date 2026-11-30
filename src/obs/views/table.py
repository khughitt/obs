"""The plain table every report's rows render as."""

from obs.views import style

# Columns whose view rounds them to fewer than the table's two decimals.
DECIMALS = {'days_overdue': 1, 'days_unresolved': 1}


def table(rows, *, painter=None, cell_style=None):
    """Rows of one shape as aligned columns: numbers right, text left, None as `-`.

    An enabled `painter` dims the header row and `-` cells and paints each other
    cell with `cell_style(key, row)`; padding stays outside the escapes, so the
    unstyled bytes are unchanged."""
    if not rows:
        return ''
    keys = [key for key in rows[0] if not isinstance(rows[0][key], (list, dict))]
    cells = [[('-' if row[key] is None else f'{row[key]:.{DECIMALS.get(key, 2)}f}'
               if isinstance(row[key], float) else str(row[key])) for key in keys] for row in rows]
    widths = [max(len(key), *(len(row[i]) for row in cells)) for i, key in enumerate(keys)]
    # A column is numeric when any row holds a number there, so its empty cells align too.
    numeric = {key for key in keys if any(isinstance(row[key], (int, float)) for row in rows)}
    enabled = painter is not None and painter.enabled

    def cell(text, width, right, sgr):
        if not enabled:
            return text.rjust(width) if right else text.ljust(width)
        pad = ' '*(width-len(text))
        painted = painter.paint(text, sgr)
        return pad+painted if right else painted+pad

    lines = ['  '.join(cell(key, width, False, style.CHROME) for key, width in zip(keys, widths)).rstrip()]
    for row, values in zip(rows, cells):
        lines.append('  '.join(
            cell(value, width, key in numeric,
                 (style.CHROME if row[key] is None else cell_style(key, row) if cell_style else None)
                 if enabled else None)
            for key, value, width in zip(keys, values, widths)).rstrip())
    return '\n'.join(lines)
