"""Cohort tables with aligned readings and inline comparisons."""

from obs.dashboard import _terminal
from obs.dashboard.health_view import COMPACTION_COLUMNS
from obs.views import style as terminal_style

ARROWS = {'high':'↑','low':'↓','far_high':'↑↑','far_low':'↓↓'}
ROLES = {'high':'caution','low':'caution','far_high':'alert','far_low':'alert','dim':'muted'}

def _tokens(value):
    if value>=1000000:
        return f'{value/1000000:.1f}M'
    if value>=1000:
        return f'{value/1000:.0f}k'
    return f'{value:g}'


def _active(value):
    if value>=3600:
        return f'{value/3600:.1f}h'
    return f'{value/60:.0f}m' if round(value)>=60 else f'{value:.0f}s'


def format_value(value, name):
    if value is None:
        return '–'
    if name=='tokens':
        return _tokens(value)
    if name=='active':
        return _active(value)
    if name in ('tool_err','blocked_share'):
        return f'{value*100:.1f}%'
    if name in ('interr',*COMPACTION_COLUMNS):
        return f'{value*100:.0f}%'
    if name=='hook_ms':
        return f'{value:.0f} ms'
    return f'{value:g}'


def delta(cell, name):
    value,normal = cell['value'],cell['normal']
    if value is None or normal is None or cell['n']<5:
        return ''
    difference = value-normal
    magnitude = abs(difference)
    if name in ('tool_err','blocked_share','interr',*COMPACTION_COLUMNS):
        precision = 1 if name in ('tool_err','blocked_share') else 0
        number = f'{magnitude*100:.{precision}f}'
        text = number+'pp'
        if difference and float(number)==0:
            text = '<'+('0.1' if precision else '1')+'pp'
    elif name=='turns':
        text = f'{magnitude:.1f}'.removesuffix('.0')
        if difference and text=='0':
            text = '<0.1'
    else:
        text = format_value(magnitude,name)
        if difference and name=='hook_ms' and text=='0 ms':
            text = '<1 ms'
        if difference and name=='active' and text=='0s':
            text = '<1s'
    return ('+' if difference>0 else '−' if difference<0 else '')+text


ZERO_SAMPLES = {True:'no samples',False:'not recorded',None:'coverage unknown'}


def _notes(cells, n, recorded):
    if not n:
        return ZERO_SAMPLES[recorded]
    notes = ['low n'] if n<10 else []
    observed = [cell for cell in cells if cell['value'] is not None]
    missing = sum(cell['normal'] is None for cell in observed)
    if missing:
        notes.append('no normal' if missing==len(observed) else 'partial')
    return '; '.join(notes)


def table(rows: list[dict], names: list[str], headings: list[str], width: int,
          color: bool, painter: terminal_style.Painter, *, hooks: bool = False) -> list[str]:
    records = []
    for row in rows:
        cells = [row[name] if hooks else row['cells'][name] for name in names]
        n = cells[0]['n'] if hooks else row['sessions']
        recorded = row['recorded'] if hooks else True
        identity = [row['harness']] if hooks else [row['harness'],
                    (row['model'] or 'unknown').removeprefix('claude-')]
        readings = []
        for cell, name in zip(cells, names):
            state = 'dim' if n < 10 and cell['value'] is not None else cell['state']
            comparison = delta(cell, name)
            readings.append((format_value(cell['value'], name), ARROWS.get(state, ''),
                             painter.role(ROLES[state]) if state in ROLES else None,
                             f'({comparison})' if comparison else ''))
        records.append((identity, n, '–' if recorded is False else str(n), readings,
                        _notes(cells, n, recorded)))

    titles = ['harness'] if hooks else ['harness', 'model']
    identity_widths = [max([len(title)]+[_terminal.visible(r[0][i]) for r in records])
                       for i, title in enumerate(titles)]
    count_width = max([1]+[len(r[2]) for r in records])
    value_widths = [max((len(r[3][i][0]) for r in records), default=0) for i in range(len(names))]
    slots = [max((len(r[3][i][1]) for r in records), default=0) for i in range(len(names))]
    comparisons = [max((len(r[3][i][3]) for r in records), default=0) for i in range(len(names))]
    widths = [max(len(title), v+s+(1+d if d else 0))
              for title, v, s, d in zip(headings, value_widths, slots, comparisons)]
    metric_header = '  '.join(title.ljust(w) for title, w in zip(headings, widths))
    header = '  '.join([*(t.ljust(w) for t, w in zip(titles, identity_widths)),
                        'n'.rjust(count_width), metric_header, 'notes'])
    plain_rows = ['  '.join([*(t + ' ' * (w - _terminal.visible(t)) for t, w in zip(r[0], identity_widths)),
                             r[2].rjust(count_width), ' '*len(metric_header), r[4]]).rstrip()
                  for r in records]
    # Include full metric widths even when the final row has no notes.
    one_line = max([len(header)]+[_terminal.visible(line) for line in plain_rows]) <= width
    metric_columns = _terminal.visible(metric_header) + 4 <= width
    lines = [header.rstrip()] if one_line else [('    '+metric_header).rstrip()] if metric_columns else []
    for identity, n, count, readings, notes in records:
        metrics = []
        for (value, arrow, sgr, comparison), v, slot, w, d in zip(readings, value_widths, slots, widths, comparisons):
            rendered = ' '*(v-len(value)) + terminal_style.paint(value+arrow, sgr, color)
            rendered += ' '*(slot-len(arrow))
            if d:
                rendered += ' '+terminal_style.paint(comparison, '2' if n < 10 else None, color)
                rendered += ' '*(d-len(comparison))
            rendered += ' '*(w-v-slot-(1+d if d else 0))
            metrics.append(rendered)
        metric_line = '  '.join(metrics)
        styles = [painter.harness(identity[0])]
        if not hooks:
            styles.append(painter.model(identity[1]))
        if one_line:
            labels = [terminal_style.paint(text, sgr, color) + ' '*(size-_terminal.visible(text))
                      for text, sgr, size in zip(identity, styles, identity_widths)]
            lines.append('  '.join([*labels, count.rjust(count_width), metric_line, notes]).rstrip())
            continue

        label = ' · '.join([*identity, count+(' samples' if hooks else ' sessions')]
                           + ([notes] if notes else []))
        spans = []
        start = 0
        for text, sgr in zip(identity, styles):
            spans.append((start, start + len(text), sgr))
            start += len(text) + len(' · ')
        offset = 0
        for line in _terminal.wrap(label, width):
            start = label.index(line, offset)
            offset = start + len(line)
            parts = []
            at = 0
            for left, right, sgr in spans:
                begin, end = max(left-start, at), min(right-start, len(line))
                if begin < end:
                    parts.extend((line[at:begin], terminal_style.paint(line[begin:end], sgr, color)))
                    at = end
            lines.append(''.join(parts) + line[at:])
        if metric_columns:
            lines.append(('    '+metric_line).rstrip())
        else:
            for title, (value, arrow, sgr, comparison) in zip(headings, readings):
                reading = terminal_style.paint(value+arrow, sgr, color)
                if comparison:
                    reading += ' '+terminal_style.paint(comparison, '2' if n < 10 else None, color)
                if 6 + len(title) + _terminal.visible(reading) <= width:
                    lines.append(f'    {title}: {reading}')
                else:
                    lines.extend('    '+part for part in _terminal.wrap(title+':', max(1, width-4)))
                    lines.append('    '+reading)
    return lines
