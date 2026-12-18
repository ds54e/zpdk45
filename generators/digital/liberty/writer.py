"""Measured bench records to Liberty, with exact nine-digit parse-back."""
import math
from .config import Grid, contracts, corner_conditions, corner_key, power_plan, CONSTRAINT_TIMINGS
from .parse import parse, numbers

PRECISION = '.9g'
FIELDS = ('cell', 'source', 'target', 'timing', 'kind', 'x', 'y', 'when')


def arcs(spec):
    return [dict(a, target=spec['output'], timing='combinational', edges=['rise', 'fall'])
            for a in spec['arcs']] + spec['measurements']


def expected_keys(specs, slews, loads):
    result = set()
    for name, spec in specs.items():
        for arc in arcs(spec):
            constraint = arc['timing'] in CONSTRAINT_TIMINGS
            for edge in arc['edges']:
                for kind in ([edge+'_constraint'] if constraint else ['cell_'+edge, edge+'_transition']):
                    for x in slews:
                        for y in (slews if constraint else loads):
                            result.add((name, arc['source'], arc['target'], arc['timing'], kind, x, y, arc['when']))
    for case in power_plan(specs):
        for edge in case['edges']:
            kind = edge+'_capacitance' if case['quantity'] == 'capacitance' else 'leakage_power'
            result.add((case['cell'], case['source'], case['target'], case['timing'], kind,
                        case['x'], case['y'], case['when']))
    return result


def validated(data):
    if set(data) != {'schema', 'corner', 'cells', 'slews_ps', 'loads_ff', 'values'} or data['schema'] != 1:
        raise ValueError('Invalid bench result schema')
    corner_conditions(data['corner'])
    if data['corner'] != corner_key(data['corner']) or data['cells'] != contracts(tuple(data['cells'])):
        raise ValueError('Bench cell contract differs from generated topology')
    for axis in (data['slews_ps'], data['loads_ff']):
        if (not axis or any(type(v) not in (int, float) or not math.isfinite(v) or v <= 0 for v in axis)
                or list(axis) != sorted(set(axis))):
            raise ValueError('Nonpositive, duplicate or unordered grid')
    expected = expected_keys(data['cells'], data['slews_ps'], data['loads_ff'])
    values = {}
    for row in data['values']:
        if set(row) != {*FIELDS, 'value'}:
            raise ValueError('Invalid bench record')
        key, value = tuple(row[f] for f in FIELDS), row['value']
        if (key in values or key not in expected or any(type(row[f]) not in (int, float) for f in ('x','y'))
                or type(value) not in (int, float)
                or not math.isfinite(value) or
                (('transition' in key[4] or 'capacitance' in key[4] or key[4] == 'leakage_power') and value <= 0)):
            raise ValueError('Duplicate, extra or nonphysical measured value')
        values[key] = value
    if set(values) != expected:
        raise ValueError('Missing measured values')
    return values


def emit(data, *, parsed_capacitances=None, _legacy_arc_senses=False, library_suffix='',
         min_pulse_widths=None):
    """Write measured data with optional per-cell high and low limits in ps."""
    values = validated(data)
    if min_pulse_widths is not None:
        clocked = {name for name, spec in data['cells'].items() if 'clock' in spec}
        if (not isinstance(min_pulse_widths, dict) or min_pulse_widths.keys() != clocked
                or any(not isinstance(widths, dict) or widths.keys() != {'high', 'low'} or any(
                    type(v) not in (int, float) or not math.isfinite(v) or v <= 0 for v in widths.values())
                    for widths in min_pulse_widths.values())):
            raise ValueError('Invalid clock pulse width limits in ps')
    voltage, temperature, identity = corner_conditions(data['corner'])
    corner = data['corner']
    slews, loads = data['slews_ps'], data['loads_ff']
    def num(v): return format(v, PRECISION)
    def axis(xs): return ', '.join(num(x/1000) for x in xs)
    lines = ['/* Predictive pre-layout project simulations; internal power is not characterized. */',
        f'library (zpdk45_std__{identity}{library_suffix}) {{', '  delay_model : table_lookup;',
        '  time_unit : "1ns";', '  voltage_unit : "1V";', '  current_unit : "1mA";',
        '  pulling_resistance_unit : "1kohm";', '  capacitive_load_unit (1, pf);',
        '  leakage_power_unit : "1nW";', '  nom_process : 1;',
        f'  nom_voltage : {voltage:g};', f'  nom_temperature : {temperature};',
        f'  default_operating_conditions : {corner};',
        f'  default_max_transition : {num(max(slews)/1000)};',
        f'  operating_conditions ({corner}) {{ process : 1; voltage : {voltage:g}; temperature : {temperature}; }}']
    for direction in ('rise', 'fall'):
        for attr, pct in [('input_threshold', 50), ('output_threshold', 50),
                          ('slew_lower_threshold', 20), ('slew_upper_threshold', 80)]:
            lines.append(f'  {attr}_pct_{direction} : {pct};')
    for template, variables, ys in (
        ('delay', ('input_net_transition', 'total_output_net_capacitance'), loads),
        ('constraint', ('constrained_pin_transition', 'related_pin_transition'), slews)):
        lines += [f'  lu_table_template ({template}) {{',
                  f'    variable_1 : {variables[0]};', f'    variable_2 : {variables[1]};',
                  f'    index_1 ("{axis(slews)}");', f'    index_2 ("{axis(ys)}");', '  }']
    for name, spec in data['cells'].items():
        legacy_nonunate = set()
        if _legacy_arc_senses:
            # The previous publication used the whole pin's sense for every group.
            legacy_nonunate = {pin for pin in spec['inputs'] if len({
                a['sense'] for a in spec['arcs'] if a['source'] == pin}) > 1}
        lines += [f'  cell ({name}) {{', f'    area : {num(spec["area_um2"])};']
        for supply, kind in [('VDD', 'power'), ('VSS', 'ground')]:
            lines.append(f'    pg_pin ({supply}) {{ pg_type : primary_{kind}; voltage_name : "{supply}"; }}')
        if spec.get('sequential') == 'latch':
            lines.append('    latch (IQ, IQN) { data_in : "D"; enable : "G"; }')
        elif spec.get('sequential') == 'ff':
            clear = f' clear : "{spec["clear"]}";' if 'clear' in spec else ''
            next_state = spec['state'].removeprefix('IQ = ')
            clock = spec['clock'].removeprefix('posedge ')
            lines.append(f'    ff (IQ, IQN) {{ clocked_on : "{clock}"; next_state : "{next_state}";'+clear+' }')
        for key in sorted(k for k in values if k[0] == name and k[4] == 'leakage_power'):
            lines += ['    leakage_power () {', f'      value : {num(values[key])};']
            if key[7]: lines.append(f'      when : "{key[7]}";')
            lines.append('    }')
        for pin in spec['inputs'] + ([spec['output']] if spec['output'] else []):
            output = pin == spec['output']
            lines += [f'    pin ({pin}) {{', '      direction : '+('output;' if output else 'input;')]
            if output:
                lines.append(f'      function : "{spec["function"]}";')
                if arcs(spec): lines.append(f'      max_capacitance : {num(max(loads)/1000)};')
            else:
                caps = [values[(name, pin, pin, 'capacitance', e+'_capacitance', 40, 4, '')] for e in ('rise', 'fall')]
                for attr, value in zip(('capacitance', 'rise_capacitance', 'fall_capacitance'),
                                       ((parsed_capacitances or {}).get((name, pin), sum(caps)/2), *caps)):
                    lines.append(f'      {attr} : {num(value)};')
                if spec.get('clock', '').split()[-1:] == [pin]:
                    lines.append('      clock : true;')
                    if min_pulse_widths is not None:
                        for phase in ('high', 'low'):
                            width_ns = num(min_pulse_widths[name][phase]/1000)
                            lines.append(f'      min_pulse_width_{phase} : {width_ns};')
            for arc in arcs(spec):
                if arc['target'] != pin: continue
                timing = arc['timing']; constraint = timing in CONSTRAINT_TIMINGS
                lines += ['      timing () {', f'        related_pin : "{arc["source"]}";',
                          f'        timing_type : {timing};']
                if arc['when']: lines.append(f'        when : "{arc["when"]}";')
                if not constraint:
                    sense = 'non_unate' if arc['source'] in legacy_nonunate else arc['sense']
                    lines.append(f'        timing_sense : {sense};')
                for edge in arc['edges']:
                    for kind in ([edge+'_constraint'] if constraint else ['cell_'+edge, edge+'_transition']):
                        rows = []
                        for x in slews:
                            rows.append('"'+', '.join(num(values[(name, arc['source'], pin, timing, kind, x, y, arc['when'])])
                                for y in (slews if constraint else loads))+'"')
                        lines += [f'        {kind} ({"constraint" if constraint else "delay"}) {{',
                                  '          values ('+', '.join(rows)+');', '        }']
                lines.append('      }')
            lines.append('    }')
        lines.append('  }')
    return '\n'.join([*lines, '}', ''])


def table_templates(lib):
    templates = {}
    for group in lib.children('lu_table_template'):
        name, = group.args
        if name in templates:
            raise ValueError('Duplicate Liberty table template')
        templates[name] = group
    return templates


def table_axes(template, overrides=None):
    attrs = template.attrs | (overrides or {})
    axes = tuple(tuple(v*1000 for v in numbers(attrs[index])) for index in ('index_1', 'index_2'))
    for axis in axes:
        if not all(math.isfinite(v) and v > 0 for v in axis) or tuple(sorted(set(axis))) != axis:
            raise ValueError('Nonpositive, duplicate or unordered Liberty axis')
    return axes


def read_grid(lib):
    """Read the library's delay and constraint axes in ps and fF."""
    templates = table_templates(lib)
    slews, loads = table_axes(templates['delay'])
    if table_axes(templates['constraint']) != (slews, slews):
        raise ValueError('Constraint axes differ from the delay slew axis')
    return Grid(slews, loads)


def read_values(text):
    """Read all scalar and table measurements without consulting bench records."""
    return _read_values(parse(text))


def _read_values(lib):
    templates = table_templates(lib)
    values = {}
    def add(key, value):
        value = float(value)
        if key in values or not math.isfinite(value): raise ValueError('Duplicate/nonfinite Liberty measurement')
        values[key] = value
    for cell in lib.children('cell'):
        name, = cell.args
        for leak in cell.children('leakage_power'):
            add((name, '', '', 'leakage', 'leakage_power', 0, 0, leak.attrs.get('when', '')), leak.attrs['value'])
        for pin in cell.children('pin'):
            target, = pin.args
            for edge in ('rise', 'fall'):
                kind = edge+'_capacitance'
                if kind in pin.attrs: add((name, target, target, 'capacitance', kind, 40, 4, ''), pin.attrs[kind])
            for arc in pin.children('timing'):
                for table in arc.groups:
                    template = templates[table.args[0]]
                    xs, ys = table_axes(template, table.attrs)
                    rows = table.attrs['values']
                    if len(rows) != len(xs): raise ValueError('Wrong row count')
                    for x, row in zip(xs, rows):
                        tokens = numbers(row)
                        if len(tokens) != len(ys): raise ValueError('Wrong column count')
                        for y, value in zip(ys, tokens):
                            add((name, arc.attrs['related_pin'], target, arc.attrs['timing_type'],
                                table.name, x, y, arc.attrs.get('when', '')), value)
    return values


def round_trip(data, text, *, library_suffix=''):
    """Check every group, attribute and index as well as every rounded value.

    Parsing removes layout/comments, but preserves group multiplicity: extra
    pins, arcs, templates or attributes cannot disappear into a dictionary.
    """
    expected = {k: float(format(v, PRECISION)) for k, v in validated(data).items()}
    if read_values(text) != expected:
        raise ValueError('Measured values differ after Liberty round trip')
    if parse(text) != parse(emit(data, library_suffix=library_suffix)):
        raise ValueError('Liberty structure, function, units, indices or conditions differ')
    return len(expected)


def read_library(text, corner, *, names=None, grid=None, library_suffix=''):
    """Reconstruct measurements and require canonical bytes and current topology.

    The average capacitance was rounded independently of its two edge values.
    Preserve that parsed scalar after checking their nine-digit rounding intervals.
    """
    data, averages = _read_library(text, corner, names, grid)
    if emit(data, parsed_capacitances=averages, library_suffix=library_suffix) != text:
        raise ValueError('Liberty bytes, structure or inventory differ after parse/write')
    return data


def reemit_arc_senses(text, corner, *, names=None, grid=None):
    """Re-emit a previous publication with only the conditional senses fixed."""
    data, averages = _read_library(text, corner, names, grid)
    if emit(data, parsed_capacitances=averages, _legacy_arc_senses=True) != text:
        raise ValueError('Source differs from the previous Liberty writer')
    return emit(data, parsed_capacitances=averages)


def _read_library(text, corner, names, grid):
    lib = parse(text)
    parsed_grid = read_grid(lib)
    if grid is not None and parsed_grid != grid:
        raise ValueError('Liberty axes differ from the recorded grid')
    values = _read_values(lib)
    data = dict(schema=1, corner=corner, cells=contracts() if names is None else contracts(tuple(names)),
                slews_ps=list(parsed_grid.slews_ps), loads_ff=list(parsed_grid.loads_ff),
                values=[dict(zip(FIELDS, key), value=value) for key, value in values.items()])
    validated(data)
    averages = {}
    def rounding_radius(value):
        return .5 * 10 ** (math.floor(math.log10(abs(value))) - 8)
    for cell in lib.children('cell'):
        for pin in cell.children('pin'):
            if pin.attrs.get('direction') != 'input': continue
            rise, fall, average = [float(pin.attrs[k]) for k in
                                  ('rise_capacitance', 'fall_capacitance', 'capacitance')]
            if not math.isfinite(average) or average <= 0:
                raise ValueError('Nonphysical average capacitance')
            bound = (rounding_radius(rise)+rounding_radius(fall))/2 + rounding_radius(average)
            if abs(average-(rise+fall)/2) > bound * (1+1e-6):
                raise ValueError('Average capacitance differs from edge capacitances')
            averages[(cell.args[0], pin.args[0])] = average
    return data, averages
