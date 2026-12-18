# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Power tables on verified timing views. OpenSTA's energy unit is pJ."""
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
import math
import re

from generators.digital.liberty.parse import numbers, parse
from generators.digital.stdcells import generate
from generators.klayout.release import kit_version
from ..inventory import Event, GRID, condition

J_PER_TABLE_UNIT = 1e-12
W_PER_LEAKAGE_UNIT = 1e-9
J_PER_FEMTOJOULE = 1e-15

INPUT = 'power_input'
OUTPUT = 'power_output'
EDGES = ('rise', 'fall')
VARIABLES = {
    INPUT: ('input_transition_time',),
    OUTPUT: ('input_transition_time', 'total_output_net_capacitance'),
}


@dataclass(frozen=True)
class Table:
    owner: str
    related: str
    when: str
    slews_ps: tuple
    loads_ff: tuple
    values_j: dict

    @property
    def template(self):
        return OUTPUT if self.loads_ff else INPUT


def power_points(tables):
    for table in tables:
        if table.values_j.keys() != set(EDGES):
            raise ValueError(f'{table.owner}: incomplete internal_power edge inventory')
        loads = table.loads_ff or (None,)
        for edge in EDGES:
            for slew, row in zip(table.slews_ps, table.values_j[edge], strict=True):
                for load, value in zip(loads, row, strict=True):
                    yield (table.owner, table.related, table.when, edge, slew, load), value


def verify_energy(name, point, value):
    if not math.isfinite(value) or value < -J_PER_FEMTOJOULE:
        pin, related, when, edge, slew, load = point
        raise ValueError(f'{name}: invalid internal_power at pin={pin}, related_pin={related!r}, '
                         f'when={when!r}, edge={edge}, slew_ps={slew}, load_ff={load}, '
                         f'value_fj={value / J_PER_FEMTOJOULE!r}')


def verify_identical_netlist_power_parity(tables_a, tables_b, *, name_a, name_b, max_abs_diff_j=0.1e-15):
    """Compare complete power grids for two cells with the same netlist."""
    if not math.isfinite(max_abs_diff_j) or max_abs_diff_j < 0:
        raise ValueError('Invalid internal_power parity tolerance')

    def indexed(tables, name):
        result = {}
        for point, value in power_points(tables):
            if point in result:
                raise ValueError(f'{name}: duplicate internal_power grid point {point}')
            result[point] = value
        return result

    left, right = indexed(tables_a, name_a), indexed(tables_b, name_b)
    pair = f'{name_a}/{name_b}'
    if left.keys() != right.keys():
        missing = next(point for points, other in ((left, right), (right, left))
                       for point in points if point not in other)
        raise ValueError(f'{pair}: internal_power parity grid mismatch at {missing}')
    for point, value in left.items():
        difference = abs(value - right[point])
        if not math.isfinite(difference) or difference > max_abs_diff_j:
            raise ValueError(f'{pair}: internal_power parity at {point} differs by {difference/J_PER_FEMTOJOULE:g} fJ '
                             f'(limit {max_abs_diff_j/J_PER_FEMTOJOULE:g} fJ)')


@lru_cache(maxsize=None)
def normalized_standard_cdl(name):
    """Compare the port list and device lines independently of the cell name."""
    lines = generate.cdl(generate.build(name)).splitlines()
    return tuple(lines[1].split()[2:]), tuple(lines[2:-1])


def verify_power_cells(cells):
    identical = defaultdict(list)
    for name, (tables, _) in cells.items():
        for point, value in power_points(tables):
            verify_energy(name, point, value)
        if name in (*generate.ALL_NAMES, generate.SRAM_CLOCK_PROTOTYPE):
            peers = identical[normalized_standard_cdl(name)]
            for peer, peer_tables in peers:
                verify_identical_netlist_power_parity(peer_tables, tables, name_a=peer, name_b=name)
            peers.append((name, tables))


def payload(piece, spec, *, selected=None):
    guarded = (kit_version() if selected is None else selected) >= (6, 0)
    name = piece.get('header', {}).get('cell', '<unknown cell>')
    points = defaultdict(lambda: defaultdict(lambda: defaultdict(dict)))
    control_samples = defaultdict(dict)
    for row in piece['events']:
        event = Event(**{**row['event'], 'before': tuple(map(tuple, row['event']['before']))})
        owner, related = (spec['output'], event.pin) if event.switching else (event.pin, '')
        point = (row['slew_ps'], row['load_ff'] if event.switching else None)
        if guarded and not math.isfinite(row['internal_j']):
            when = table_condition(event, spec, reset_data=guarded)
            verify_energy(name, (owner, related, when, event.table_edge, *point), row['internal_j'])
        if event.kind in ('clock_input', 'gate_input'):
            before = dict(event.before)
            grid = control_samples[event.before, event.q0]
            if row['slew_ps'] in grid:
                raise ValueError('Duplicate clock or gate energy point')
            grid[row['slew_ps']] = row['internal_j']
            reset_clock = guarded and event.kind == 'clock_input' and before.get('RN') == 0
            if not reset_clock:
                if before[active_data_pin(spec, before)] != event.q0:
                    continue
        key = (owner, related, table_condition(event, spec, reset_data=guarded))
        variants = points[key][event.table_edge]
        if variants and event not in variants and not (
                average_stored_states(event, spec) or scan_clock(event, spec)):
            raise ValueError('Overlapping energy table conditions')
        grid = variants[event]
        if point in grid:
            raise ValueError('Duplicate energy table point')
        grid[point] = row['internal_j']
    result = []
    for (owner, related, when), edges in points.items():
        grids = [set(grid) for variants in edges.values() for grid in variants.values()]
        common = set.intersection(*grids)
        adjustments = {event: control_adjustments(event, spec, control_samples)
                       for variants in edges.values() for event in variants}
        for corrections in adjustments.values():
            for _, samples in corrections:
                common = {(slew, load) for slew, load in common if slew in samples}
        # Pilot anchors can differ by direction. Publish only the shared
        # measured grid for a paired table and keep all samples in the piece.
        slews, loads = table_axes(common)
        if (not common or any(not rectangular(grid) for grid in grids)
                or not rectangular(common)
                or (piece['header']['mode'] == 'production' and any(grid != common for grid in grids))):
            raise ValueError('Incomplete power rectangle or mismatched edge axes')
        # OpenSTA 3.1.0 averages the two directions in each output group.
        # Keep both measured directions together wherever both are reachable.
        rows = {edge: tuple(tuple(mean_energy(edges.get(edge, {}), adjustments, (x, y)) for y in loads)
                            for x in slews) for edge in EDGES}
        result.append(Table(owner, related, when, slews, loads if related else (), rows))
    if guarded:
        for point, value in power_points(result):
            verify_energy(name, point, value)
    leakage = []
    for row in piece['leakage']:
        inputs = dict(row['state'])
        # The inputs fix Q while reset is asserted or the latch is transparent.
        if 'sequential' in spec and inputs.get('RN', 1) and not inputs.get('G', 0):
            inputs[spec['output']] = row['q']
        leakage.append((condition(inputs.items()), row['leakage_w']))
    if len({when for when, _ in leakage}) != len(leakage):
        raise ValueError('Overlapping leakage conditions')
    return tuple(result), tuple(leakage)


def average_stored_states(event, spec):
    return spec.get('sequential') == 'ff' and event.kind == 'data_input'


def scan_clock(event, spec):
    return event.kind in ('clock_input', 'clock_output') and 'scan' in spec


def active_data_pin(spec, before):
    if scan := spec.get('scan'):
        low, high, select = scan
        return high if before[select] else low
    return 'D'


def control_adjustments(event, spec, samples):
    capture = event.kind in ('clock_output', 'gate_output')
    if not capture and not average_stored_states(event, spec):
        return ()
    before = dict(event.before)
    data = active_data_pin(spec, before)
    if capture:
        # The reader also charges the clock or gate input on a capture.
        # Subtract the rising baseline for the stored state before capture.
        before[data] = event.q0
        return ((-1, samples[tuple(before.items()), event.q0]),)
    clock = spec['clock'].split()[1]
    if event.pin == data and before[clock] and before.get('RN', 1):
        # A high-phase data edge can prepare a clock-fall mismatch. Assign
        # the excess from that fall to the active data edge that creates it.
        stored = int(event.edge == 'fall')
        before[data] = stored
        match = samples[tuple(before.items()), stored]
        before[data] = 1-stored
        mismatch = samples[tuple(before.items()), stored]
        return ((1, mismatch), (-1, match))
    return ()


def table_condition(event, spec, *, reset_data=False):
    if event.kind == 'gate_input':
        return condition([(spec['output'], event.q0)])
    if event.kind == 'clock_input':
        before = dict(event.before)
        data = set(spec['scan'][:2]) if 'scan' in spec else {'D'}
        if reset_data and before.get('RN') == 0:
            data.remove(active_data_pin(spec, before))
        sides = [(pin, bit) for pin, bit in event.before if pin not in data | {event.pin}]
        if before.get('RN', 1):
            sides.append((spec['output'], event.q0))
        return condition(sides)
    if 'sequential' not in spec or (not event.switching and not average_stored_states(event, spec)):
        return event.condition(spec)
    excluded = {event.pin}
    if event.kind in ('clock_output', 'gate_output'):
        if scan_clock(event, spec):
            # The scan select is retained. The inactive data pin does not
            # participate in capture, so average its two measured levels.
            excluded.update(spec['scan'][:2])
        else:
            excluded.add('D')
    # The output direction encodes the capture, with mode and other fixed
    # inputs retained. Data pin energy on an edge-triggered cell is averaged
    # over reachable stored states at the same side inputs and input edge.
    return condition((pin, bit) for pin, bit in event.before if pin not in excluded)


def table_axes(points):
    return tuple(sorted({x for x, _ in points})), tuple(sorted({y for _, y in points}))


def rectangular(points):
    slews, loads = table_axes(points)
    return len(points) == len(slews)*len(loads)


def mean_energy(variants, adjustments, point):
    return math.fsum(
        math.fsum([grid[point], *(sign*samples[point[0]] for sign, samples in adjustments[event])])
        for event, grid in variants.items())/len(variants) if variants else 0.


def fmt(value):
    if not math.isfinite(value):
        raise ValueError('Nonfinite power value')
    return format(value, '.16g')


def vector(values, format_value=fmt):
    return '"' + ', '.join(map(format_value, values)) + '"'


def axes(lines, basis, order, indent, slews, loads):
    for i, var in enumerate(order, 1):
        lines.append(f'{indent}variable_{i} : {var};')
    for i, entries in enumerate((slews, loads)[:basis], 1):
        lines.append(f'{indent}index_{i} ({vector((x/1000 for x in entries), str)});')


def templates(grid=GRID):
    lines = []
    for name, order in VARIABLES.items():
        lines.append(f'  power_lut_template ({name}) {{')
        axes(lines, len(order), order, '    ', grid.slews_ps, grid.loads_ff)
        lines.append('  }')
    return '\n'.join(lines)+'\n'


def render_table(table):
    lines = ['      internal_power () {']
    if table.related:
        lines.append(f'        related_pin : "{table.related}";')
    if table.when:
        lines.append(f'        when : "{table.when}";')
    for edge in EDGES:
        lines.append(f'        {edge}_power ({table.template}) {{')
        axes(lines, len(VARIABLES[table.template]), (), '          ', table.slews_ps, table.loads_ff)
        rows = table.values_j[edge]
        if not table.related:
            rows = [tuple(row[0] for row in rows)]
        values = ', '.join(vector(x/J_PER_TABLE_UNIT for x in row) for row in rows)
        lines.extend((f'          values ({values});', '        }'))
    return '\n'.join((*lines, '      }'))+'\n'


def render_leakage(when, value):
    lines = ['    leakage_power () {', f'      value : {fmt(value/W_PER_LEAKAGE_UNIT)};']
    if when:
        lines.append(f'      when : "{when}";')
    return '\n'.join((*lines, '    }'))+'\n'


def overlay(text, cells, *, grid=GRID, selected=None):
    """Keep the timing and capacitance byte sequences from the verified base."""
    if (kit_version() if selected is None else selected) >= (6, 0):
        verify_power_cells(cells)

    def add_power(match):
        name, body = match[1], match[0]
        if name not in cells:
            return body
        tables, leakage = cells[name]
        body = re.sub(r'(?ms)^    leakage_power \(\) \{\n.*?^    \}\n', '', body)
        body = re.sub(r'(?m)^    cell_leakage_power : [^;]+;\n', '', body)
        body = body.replace('\n', '\n'+''.join(render_leakage(*row) for row in leakage), 1)
        groups = defaultdict(list)
        for table in tables:
            groups[table.owner].append(render_table(table))
        for pin, blocks in groups.items():
            marker = f'    pin ({pin}) {{\n'
            if body.count(marker) != 1:
                raise ValueError(f'Cannot attach power tables to {name}/{pin}')
            body = body.replace(marker, marker+''.join(blocks), 1)
        return body

    if 'internal_power (' in text or 'power_lut_template (' in text:
        raise ValueError('Timing base already has internal power')
    candidate, count = re.subn(r'(?ms)^  cell \((\w+)\) \{\n.*?^  \}\n', add_power, text)
    if count == 0 or not set(cells) <= set(re.findall(r'(?m)^  cell \((\w+)\)', text)):
        raise ValueError('Missing power cell in timing base')
    candidate = candidate.replace(
        '/* Predictive pre-layout project simulations; internal power is not characterized. */',
        '/* Predictive pre-layout project simulations. This view includes measured cell power. */', 1)
    first = candidate.index('  cell (')
    return candidate[:first]+templates(grid)+candidate[first:]


def parse_axis(group, index):
    attr = group.attrs.get(f'index_{index}')
    if not isinstance(attr, tuple) or len(attr) != 1:
        raise ValueError('Missing power axis')
    values = tuple(n*1000 for n in numbers(attr[0]))
    if any(x <= 0 for x in values) or tuple(sorted(set(values))) != values:
        raise ValueError('Invalid power axis order')
    return values


def read(text, names, *, grid=GRID, selected=None):
    guarded = (kit_version() if selected is None else selected) >= (6, 0)
    root = parse(text)
    if any(root.attrs.get(k) != value for k, value in {
        'time_unit': '1ns', 'voltage_unit': '1V', 'capacitive_load_unit': ('1', 'pf'),
        'leakage_power_unit': '1nW',
    }.items()):
        raise ValueError('Unexpected power library units')
    found = root.children('power_lut_template')
    if [g.args for g in found] != [(name,) for name in VARIABLES]:
        raise ValueError('Wrong power template inventory')
    for group in found:
        order = VARIABLES[group.args[0]]
        if group.groups or len(group.attrs) != 2*len(order) or any(
                group.attrs.get(f'variable_{i}') != var for i, var in enumerate(order, 1)):
            raise ValueError('Wrong power template axis variables')
        axes_ = (grid.slews_ps, grid.loads_ff)[:len(order)]
        if tuple(parse_axis(group, i) for i in range(1, len(order)+1)) != axes_:
            raise ValueError('Wrong power template axes')

    result = {}
    for cell in root.children('cell'):
        if cell.args[0] not in names:
            if any(pin.children('internal_power') for pin in cell.children('pin')):
                raise ValueError('Unexpected internal-power cell')
            continue
        ordered_tables = []
        seen_power = set()
        for pin in cell.children('pin'):
            for group in pin.children('internal_power'):
                related = group.attrs.get('related_pin', '')
                when = group.attrs.get('when', '')
                template = OUTPUT if related else INPUT
                if (pin.args[0], related, when) in seen_power:
                    raise ValueError('Duplicate internal-power group')
                seen_power.add((pin.args[0], related, when))
                if (group.args or set(group.attrs)-{'related_pin', 'when'}
                        or (pin.attrs.get('direction') == 'output') != bool(related)
                        or [child.name for child in group.groups] != [e+'_power' for e in EDGES]):
                    raise ValueError('Invalid internal-power group structure')
                physical_axes = []
                values = {}
                for edge, child in zip(EDGES, group.groups, strict=True):
                    order = VARIABLES[template]
                    if child.args != (template,) or child.groups or set(child.attrs) != {
                        'values', *(f'index_{i}' for i in range(1, len(order)+1))
                    }:
                        raise ValueError('Invalid power table structure')
                    slews = parse_axis(child, 1)
                    loads = parse_axis(child, 2) if related else ()
                    if not set(slews) <= set(grid.slews_ps) or not set(loads) <= set(grid.loads_ff):
                        raise ValueError('Unexpected power table axes')
                    physical_axes.append((slews, loads))
                    cols = child.attrs['values']
                    if not isinstance(cols, tuple):
                        raise ValueError('Wrong power table values')
                    # Preserve the physical coordinates of nonfinite values for the guard.
                    cols = tuple(tuple(n*J_PER_TABLE_UNIT for n in (
                        map(float, row.split(',')) if guarded else numbers(row))) for row in cols)
                    expected = (len(slews), len(loads)) if related else (1, len(slews))
                    if len(cols) != expected[0] or any(len(row) != expected[1] for row in cols):
                        raise ValueError('Wrong power table dimensions')
                    values[edge] = cols if related else tuple((n,) for n in cols[0])
                if physical_axes[0] != physical_axes[1]:
                    raise ValueError('Power edge axes differ')
                ordered_tables.append(Table(pin.args[0], related, when, *physical_axes[0], values))
        leakage = []
        seen_when = set()
        for group in cell.children('leakage_power'):
            if (group.args or group.groups or 'value' not in group.attrs
                    or set(group.attrs)-{'value', 'when'}):
                raise ValueError('Invalid state leakage group')
            value, = numbers(group.attrs['value'])
            when = group.attrs.get('when', '')
            if when in seen_when:
                raise ValueError('Duplicate state leakage group')
            seen_when.add(when)
            leakage.append((when, value*W_PER_LEAKAGE_UNIT))
        name, = cell.args
        if name in result:
            raise ValueError('Duplicate power cell')
        result[name] = (tuple(ordered_tables), tuple(leakage))
    if result.keys() != set(names):
        raise ValueError('Missing power cell')
    if guarded:
        verify_power_cells(result)
    return result


def table_key(table):
    return table.owner, table.related, table.when


def canonical(cells):
    return {name: (tuple(render_table(t) for t in sorted(tables, key=table_key)),
                   tuple(render_leakage(*row) for row in sorted(leakage, key=lambda row: row[0])))
            for name, (tables, leakage) in cells.items()}


def wire_rounding(value, unit):
    """Compare exactly to the value representable by the serialized number."""
    return float(fmt(value/unit))*unit


def verify(text, expected, *, grid=GRID, selected=None):
    actual = read(text, expected, grid=grid, selected=selected)
    for name, (expected_tables, leakage) in expected.items():
        observed_tables, observed_leakage = actual[name]
        want = sorted(expected_tables, key=table_key)
        got = sorted(observed_tables, key=table_key)
        if len({table_key(t) for t in want}) != len(want) or len({row[0] for row in leakage}) != len(leakage):
            raise ValueError(f'{name}: duplicate expected power group')
        if len(want) != len(got):
            raise ValueError(f'{name}: internal-power group count mismatch')
        for target, observed in zip(want, got, strict=True):
            if (target.owner, target.related, target.when) != (
                    observed.owner, observed.related, observed.when):
                raise ValueError(f'{name}: internal-power conditions mismatch')
            expected_values = {
                edge: tuple(tuple(wire_rounding(value, J_PER_TABLE_UNIT) for value in row)
                            for row in rows) for edge, rows in target.values_j.items()
            }
            if ((observed.slews_ps, observed.loads_ff) != (target.slews_ps, target.loads_ff)
                    or observed.values_j != expected_values):
                raise ValueError(f'{name}/{target.owner} when {target.when}: internal-power lookup mismatch')
        if tuple((when, wire_rounding(value, W_PER_LEAKAGE_UNIT))
                 for when, value in sorted(leakage, key=lambda row: row[0])
                 ) != tuple(sorted(observed_leakage, key=lambda row: row[0])):
            raise ValueError(f'{name}: state leakage mismatch')
    return actual
