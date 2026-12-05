"""Assemble and validate one clock-driver view beside the shipped library."""
import re

from checks.liberty.sram_clock_grid import validate_replay
from checks.liberty.sram_clock_load import EDGES
from generators.digital.liberty import writer
from generators.digital.liberty.parse import parse
from generators.digital.stdcells.generate import SRAM_CLOCK_PROTOTYPE

DELAY_TEMPLATE = 'sram_clock_driver_delay'
TIMING_TABLES = {f'cell_{edge}' for edge in EDGES} | {f'{edge}_transition' for edge in EDGES}


def _timing(lib):
    cell, = lib.children('cell')
    output, = (pin for pin in cell.children('pin') if pin.args == ('Y',))
    arc, = output.children('timing')
    return cell, output, arc


def validate_rating(text):
    lib = parse(text)
    cell, output, arc = _timing(lib)
    master, = cell.args
    if (lib.attrs['capacitive_load_unit'] != ('1', 'pf') or lib.attrs['time_unit'] != '1ns'
            or arc.attrs.get('related_pin') != 'A' or arc.attrs.get('timing_sense') != 'positive_unate'):
        raise ValueError(f'{master}/Y: invalid clock-driver Liberty contract')
    template = writer.table_templates(lib)[DELAY_TEMPLATE]
    if {table.name for table in arc.groups} != TIMING_TABLES or len(arc.groups) != len(TIMING_TABLES):
        raise ValueError(f'{master}/Y: missing or duplicate edge timing tables')
    rating_ff = float(output.attrs['max_capacitance'])*1000
    for table in arc.groups:
        if table.args != (DELAY_TEMPLATE,):
            raise ValueError(f'{master}/Y {table.name}: missing clock-driver load template')
        _, loads = writer.table_axes(template, table.attrs)
        if rating_ff != loads[-1]:
            raise ValueError(f'{master}/Y {table.name}: {rating_ff:g} fF rating differs '
                             f'from {loads[-1]:g} fF measured endpoint')
    writer.read_values(text)
    return rating_ff


def render_view(piece, view):
    if view not in ('min', 'max') or piece['master'] != SRAM_CLOCK_PROTOTYPE:
        raise ValueError('Unknown clock prototype or Liberty view')
    validate_replay(piece)
    # The candidate has the BUF_X4 topology. Reuse its canonical writer
    # contract and round-trip, then give the separate master and its template
    # unique names. All timing and power rows come from the candidate decks.
    alias = 'BUF_X4'
    loads = piece['loads_ff']
    rounded = {load: float(format(load/1000, writer.PRECISION))*1000 for load in loads}
    rows = [dict(row, cell=alias, y=rounded[row['y']] if row['kind'] in TIMING_TABLES else row['y'])
            for row in piece['values']]
    data = dict(schema=1, corner=piece['corner'], cells={alias: piece['spec']},
                slews_ps=piece['slews_ps'], loads_ff=list(rounded.values()), values=rows)
    suffix = f'__sram_clock__{view}'
    base = writer.emit(data, library_suffix=suffix)
    writer.round_trip(data, base, library_suffix=suffix)
    text = base.replace(f'cell ({alias})', f'cell ({SRAM_CLOCK_PROTOTYPE})')
    text = text.replace('(delay) {', f'({DELAY_TEMPLATE}) {{')
    # Preserve the exact design-load sample on the published template axis.
    delay_start = text.index(f'lu_table_template ({DELAY_TEMPLATE})')
    delay_end = text.index('\n  }', delay_start)
    axis = ', '.join(format(load/1000, '.17g') for load in loads)
    delay = re.sub(r'index_2 \("[^"]+"\);', f'index_2 ("{axis}");', text[delay_start:delay_end])
    text = text[:delay_start] + delay + text[delay_end:]
    validate_rating(text)
    return text


def truncate_load_column(text):
    """Remove the final load from the candidate template and all four tables."""
    def drop(row):
        return row.rsplit(', ', 1)[0]

    start = text.index(f'lu_table_template ({DELAY_TEMPLATE})')
    end = text.index('\n  }', start)
    template = re.sub(r'(index_2 \(")([^"]+)("\);)', lambda match:
                      match[1] + drop(match[2]) + match[3], text[start:end])
    text = text[:start] + template + text[end:]
    return re.sub(r'(values \()(.+)(\);)', lambda match:
                  match[1] + re.sub(r'"([^"]+)"', lambda row: f'"{drop(row[1])}"', match[2])
                  + match[3], text)
