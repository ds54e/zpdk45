"""Liberty mutations, cross-corner comparisons and trial libraries."""
import re
import math
from itertools import product

from generators.digital.liberty import writer
from generators.digital.liberty.config import GRIDS
from generators.digital.liberty.parse import parse
from generators.digital.stdcells.generate import topology


CELL_BLOCK = re.compile(r'^  cell \((\w+)\) \{\n.*?^  \}\n', re.M | re.S)
TEMPLATE = re.compile(r'^  lu_table_template \((delay|constraint)\) \{.*?^  \}\n', re.M | re.S)


def trial_library(shipped, pilot, corner, names):
    """Keep both template sets and replace exactly the selected cell blocks."""
    writer.read_library(shipped, corner)
    writer.read_library(pilot, corner, names=names, grid=GRIDS['pilot'])
    pilot_templates = list(TEMPLATE.finditer(pilot))
    if [m[1] for m in pilot_templates] != ['delay', 'constraint']:
        raise ValueError('Missing trial timing templates')
    new_templates = ''.join(m[0].replace(f'({m[1]})', f'(pilot_{m[1]})', 1)
                            for m in pilot_templates)
    cells = {m[1]: re.sub(r'(?m)^(        \w+ )\((delay|constraint)\) \{',
                         r'\1(pilot_\2) {', m[0]) for m in CELL_BLOCK.finditer(pilot)}
    if cells.keys() != set(names):
        raise ValueError('Trial cell inventory differs')
    insertion = next(CELL_BLOCK.finditer(shipped)).start()
    trial = shipped[:insertion] + new_templates + CELL_BLOCK.sub(
        lambda m: cells.get(m[1], m[0]), shipped[insertion:])
    expected = {key: value for key, value in writer.read_values(shipped).items()
                if key[0] not in cells}
    expected.update(writer.read_values(pilot))
    if writer.read_values(trial) != expected:
        raise ValueError('Trial timing values differ from their input libraries')
    return trial


def switch_function(name, state):
    """Independent connected-component solution of the cell's switch circuit.

    Only the generated topology is shared with the producer. Rebuild conducting
    components on each iteration so internal inverter nodes can settle too.
    """
    _, devices = topology(name)
    fixed = dict(state, VDD=1, VSS=0)
    known = fixed.copy()
    for _ in range(len(devices) + 1):
        components = []
        for _, polarity, drain, gate, source in devices:
            if known.get(gate) != (1 if polarity == 'n' else 0):
                continue
            joined = {drain, source}
            for component in components[:]:
                if component & joined:
                    joined |= component
                    components.remove(component)
            components.append(joined)
        resolved = fixed.copy()
        for component in components:
            rails = {fixed[node] for node in component if node in fixed}
            if len(rails) > 1:
                raise ValueError('Independent switch circuit is shorted')
            if rails:
                resolved.update(dict.fromkeys(component, next(iter(rails))))
        if resolved == known:
            if 'Y' not in resolved:
                raise ValueError('Independent switch output is undriven')
            return resolved['Y']
        known = resolved
    raise ValueError('Independent switch circuit did not settle')


def sensitizing_states(lib):
    """Require every sensitizing side vector and its switch-derived sense."""
    count = 0
    for cell in lib.children('cell'):
        name, = cell.args
        ports, _ = topology(name)
        if 'Y' not in ports or not ports[:-3]:
            continue
        inputs = ports[:-3]
        output, = [p for p in cell.children('pin') if p.args == ('Y',)]
        expected = set()
        for source in inputs:
            sides = [p for p in inputs if p != source]
            for bits in product((0, 1), repeat=len(sides)):
                state = dict(zip(sides, bits))
                before = switch_function(name, dict(state, **{source: 0}))
                after = switch_function(name, dict(state, **{source: 1}))
                if before != after:
                    sense = 'positive_unate' if after > before else 'negative_unate'
                    expected.add((source, tuple(sorted(state.items())), sense))
        actual = []
        for arc in output.children('timing'):
            if arc.attrs['timing_type'] != 'combinational':
                raise ValueError('Unexpected combinational timing type')
            terms = arc.attrs.get('when', '').split(' & ')
            state = {}
            for term in filter(None, terms):
                if not re.fullmatch(r'!?[A-Za-z_][A-Za-z_0-9]*', term) or term.lstrip('!') in state:
                    raise ValueError('Invalid independent side-input condition')
                state[term.lstrip('!')] = int(not term.startswith('!'))
            actual.append((arc.attrs['related_pin'], tuple(sorted(state.items())), arc.attrs.get('timing_sense')))
        if len(actual) != len(expected) or set(actual) != expected:
            raise ValueError('Incomplete or extra sensitizing states or senses: ' + name)
        count += len(expected)
    return count


def sequential_timing_groups(lib):
    """Derive exact sequential arc sets from cell kinds, without producer contracts."""
    count = 0
    for cell in lib.children('cell'):
        name, = cell.args
        ports, _ = topology(name)
        if 'Q' not in ports:
            continue
        cell_kind = name.split('_X')[0]
        if cell_kind not in ('DFF', 'DFFR', 'DLH', 'SDFF'):
            raise ValueError('Unknown independent sequential cell kind: ' + name)
        latch = cell_kind == 'DLH'
        clock = 'G' if latch else 'CLK'
        state_kind = 'latch' if latch else 'ff'
        state = {'data_in': 'D', 'enable': 'G'} if latch else {'clocked_on': clock, 'next_state': 'D'}
        if cell_kind == 'SDFF':
            state['next_state'] = '(!SE & D) | (SE & SI)'
        if cell_kind == 'DFFR':
            state['clear'] = '!RN'
        groups = [group for group in cell.groups if group.name in ('ff', 'latch')]
        if [(g.name, g.args, g.attrs) for g in groups] != [(state_kind, ('IQ', 'IQN'), state)]:
            raise ValueError('Incorrect sequential state description: ' + name)
        expected = set()
        def require(target, source, timing, edges=('rise', 'fall'), sense='non_unate', when=''):
            constraint = timing.split('_')[0] in ('setup', 'hold', 'recovery', 'removal')
            tables = tuple(sorted(edge + '_constraint' for edge in edges)) if constraint else tuple(sorted(
                table for edge in edges for table in ('cell_' + edge, edge + '_transition')))
            expected.add((target, source, timing, when, None if constraint else sense, tables))
        if cell_kind == 'SDFF':
            for condition in ('!SE', 'SE'):
                require('Q', clock, 'rising_edge', when=condition)
        else:
            require('Q', clock, 'rising_edge')
        if latch:
            require('Q', 'D', 'combinational', sense='positive_unate')
        for axis in ('setup', 'hold'):
            timing = axis + ('_falling' if latch else '_rising')
            if cell_kind == 'SDFF':
                for pin, condition in (('D', '!SE'), ('SI', 'SE'),
                                       ('SE', '!D & SI'), ('SE', 'D & !SI')):
                    require(pin, clock, timing, when=condition)
            else:
                require('D', clock, timing)
        if cell_kind == 'DFFR':
            require('Q', 'RN', 'clear', ('fall',), 'positive_unate')
            for axis in ('recovery', 'removal'):
                require('RN', clock, axis + '_rising', ('rise',))
        actual = [(pin.args[0], arc.attrs.get('related_pin'), arc.attrs.get('timing_type'),
                   arc.attrs.get('when', ''), arc.attrs.get('timing_sense'),
                   tuple(sorted(g.name for g in arc.groups)))
                  for pin in cell.children('pin') for arc in pin.children('timing')]
        if len(actual) != len(expected) or set(actual) != expected:
            raise ValueError('Incomplete or extra sequential timing groups: ' + name)
        count += len(expected)
    return count


def terminal_order(cell, netlist):
    name, = cell.args
    signals = [pin.args[0] for pin in cell.children('pin')]
    supplies = [pin.args[0] for pin in cell.children('pg_pin')]
    statements = '\n'.join(line for line in netlist.splitlines()
                           if line.strip() and not line.lstrip().startswith('*'))
    logical_lines = re.sub(r'\n[ \t]*\+[ \t]*', ' ', statements)
    headers = re.findall(r'(?mi)^[ \t]*\.subckt[ \t]+'+re.escape(name)+r'[ \t]+([^\n]+)$', logical_lines)
    if len(headers) != 1 or headers[0].split() != signals + supplies:
        raise ValueError('Independent netlist terminal order mismatch: ' + name)


def scan_test_cell(lib):
    """Check every test-cell group against the independent scan pin contract."""
    scan = [cell for cell in lib.children('cell') if cell.args == ('SDFF_X1',)]
    if len(scan) != 1 or len(scan[0].children('test_cell')) != 1:
        raise ValueError('Expected one SDFF_X1 test cell')
    test, = scan[0].children('test_cell')
    pending = [lib]
    while pending:
        group = pending.pop()
        if group.name == 'test_cell' and group is not test:
            raise ValueError('Unexpected Liberty test cell group')
        pending.extend(group.groups)

    pins = {
        ('D',): {'direction': 'input'},
        ('SI',): {'direction': 'input', 'signal_type': 'test_scan_in'},
        ('SE',): {'direction': 'input', 'signal_type': 'test_scan_enable'},
        ('CLK',): {'direction': 'input', 'clock': 'true'},
        ('Q',): {'direction': 'output', 'function': 'IQ', 'signal_type': 'test_scan_out'},
    }
    state = {'clocked_on': 'CLK', 'next_state': 'D'}
    storage = [(g.name, g.args, g.attrs) for g in test.groups if g.name != 'pin']
    actual_pins = test.children('pin')
    if (test.args or test.attrs or any(group.groups for group in test.groups)
            or storage != [('ff', ('IQ', 'IQN'), state)]
            or len(actual_pins) != len(pins)
            or {pin.args: pin.attrs for pin in actual_pins} != pins):
        raise ValueError('Incorrect SDFF_X1 test cell description')
    return scan[0]


def scan_structure(lib, netlist):
    scan = scan_test_cell(lib)
    pins = [(pin.args, pin.attrs.get('direction')) for pin in scan.children('pin')]
    if pins != [((pin,), 'input') for pin in ('D', 'SI', 'SE', 'CLK')] + [(('Q',), 'output')]:
        raise ValueError('Incorrect SDFF_X1 signal pin inventory')
    clock, output = scan.children('pin')[-2:]
    if clock.attrs.get('clock') != 'true' or output.attrs.get('function') != 'IQ':
        raise ValueError('Incorrect SDFF_X1 clock or output function')
    if [pin.args for pin in scan.children('pg_pin')] != [('VDD',), ('VSS',)]:
        raise ValueError('Incorrect SDFF_X1 supply pin inventory')
    terminal_order(scan, netlist)
    return sequential_timing_groups(lib)


def change_cell(text, name, change):
    cell, = (m for m in CELL_BLOCK.finditer(text) if m[1] == name)
    updated = change(cell[0])
    if updated == cell[0]:
        raise ValueError('Missing Liberty control target: ' + name)
    return text[:cell.start()] + updated + text[cell.end():]


def change_condition(text, name, pin, timing, old, new):
    def change(cell):
        pattern = rf'(    pin \({pin}\) \{{.*?)(?=^    \}})'
        match = re.search(pattern, cell, re.M | re.S)
        condition = '        timing_type : '+timing+';\n        when : "'+old+'";'
        updated = match[0].replace(condition, condition.replace('"'+old+'"', '"'+new+'"'), 1)
        return cell[:match.start()] + updated + cell[match.end():]
    return change_cell(text, name, change)


def remove_timing_group(text, name, source, *, condition=None):
    cell = text.index('  cell (' + name + ')')
    pattern = r'      timing \(\) \{\s*related_pin : "' + re.escape(source) + '";'
    if condition is not None:
        pattern += r'\s*timing_type : \w+;\s*when : "' + re.escape(condition) + '";'
    match = re.search(pattern, text[cell:])
    if match is None:
        raise ValueError('Missing timing-group control input')
    start = cell + match.start()
    depth = 0
    for end in range(text.index('{', start), len(text)):
        depth += (text[end] == '{') - (text[end] == '}')
        if depth == 0:
            return text[:start] + text[end+2:]
    raise ValueError('Unterminated timing group')


def remove_conditional_arc(text):
    """Remove a complete B arc from the multi-state AOI21 pin."""
    return remove_timing_group(text, 'AOI21_X1', 'B')


def mutation_plan(text):
    """Select the mutations required by the unmodified library."""
    cells = {cell.args[0] for cell in parse(text).children('cell')}

    def swap(source, first, second):
        return source.replace(first, '__swap__', 1).replace(second, first, 1).replace('__swap__', second, 1)

    def ten_percent(source):
        table = re.search(r'\bcell_rise\s*\([^)]*\)\s*\{\s*values\s*\("([^,\"]+)', source)
        if table is None: raise ValueError('No delay entry for mutation')
        start, stop = table.span(1)
        value = float(table[1])
        if value == 0: raise ValueError('Zero entry cannot be changed by ten percent')
        return source[:start]+format(value*1.1, '.9g')+source[stop:]

    def change_function(source):
        function = re.search(r'function : "([^"]+)"', source)
        if function is None: raise ValueError('No function')
        start, stop = function.span(1)
        return source[:start]+'0'+source[stop:]

    def unordered_index(source):
        index = re.search(r'index_1 \("([^"]+)"\)', source)
        tokens = index[1].split(', ')
        tokens[:2] = tokens[1::-1]
        start, stop = index.span(1)
        return source[:start]+', '.join(tokens)+source[stop:]

    plan = dict(rise_fall=lambda source: swap(source, 'cell_rise', 'cell_fall'),
                ten_percent=ten_percent, function=change_function, unordered_index=unordered_index)
    if 'setup_rising' in text:
        plan['setup_hold'] = lambda source: swap(source, 'setup_rising', 'hold_rising')
    if 'AOI21_X1' in cells:
        plan['conditional_arc'] = remove_conditional_arc
    elif 'NOR4_X1' in cells:
        plan['conditional_arc'] = lambda source: remove_timing_group(source, 'NOR4_X1', 'A')
    if 'DLH_X1' in cells:
        plan['sequential_arc'] = lambda source: remove_timing_group(source, 'DLH_X1', 'D')
    elif 'DFFR_X1' in cells:
        plan['sequential_arc'] = lambda source: remove_timing_group(source, 'DFFR_X1', 'CLK')
    if 'DFFR_X2' in cells:
        plan['double_drive_removal'] = lambda source: change_cell(source, 'DFFR_X2', lambda cell:
            cell.replace('timing_type : removal_rising;', 'timing_type : removal_falling;', 1))
    if 'SDFF_X1' in cells:
        plan['scan_next_state'] = lambda source: change_cell(source, 'SDFF_X1', lambda cell:
            cell.replace('next_state : "(!SE & D) | (SE & SI)";', 'next_state : "D";', 1))
        for pin, timing, old, new in (('Q', 'rising_edge', 'SE', '!SE'),
                                      ('D', 'setup_rising', '!SE', 'SE'),
                                      ('SI', 'hold_rising', 'SE', '!SE'),
                                      ('SE', 'hold_rising', '!D & SI', 'D & !SI')):
            label = 'scan_clock_mode' if pin == 'Q' else 'scan_constraint_'+pin
            plan[label] = lambda source, p=pin, t=timing, a=old, b=new: change_condition(
                source, 'SDFF_X1', p, t, a, b)
    return plan


def mutations(text, *, plan=None):
    if plan is None:
        plan = mutation_plan(text)
    return {name: mutate(text) for name, mutate in plan.items()}


def ordering(values):
    checked, exceptions = {'delay': 0, 'leakage': 0}, []
    leakage = []
    for key in sorted(values['tt']):
        if key[4] not in ('cell_rise', 'cell_fall', 'leakage_power'): continue
        kind = 'leakage' if key[4] == 'leakage_power' else 'delay'
        checked[kind] += 1
        slow, typical, fast = [values[c][key] for c in ('ss', 'tt', 'ff')]
        row = dict(key=list(key), ss=slow, tt=typical, ff=fast)
        good = all(math.isfinite(v) for v in (slow, typical, fast))
        good = good and (slow >= typical >= fast if kind == 'delay' else min(slow, typical, fast) > 0)
        if kind == 'leakage': leakage.append(row)
        if not good: exceptions.append(row)
    slow_count = sum(r['ss'] > r['tt'] for r in leakage)
    fast_count = sum(r['ff'] > r['tt'] for r in leakage)
    # Preserve each minority state once, even if both comparisons select it.
    minority = [r for r in leakage if
                ((r['ss'] > r['tt']) != (slow_count > len(leakage)/2)) or
                ((r['ff'] > r['tt']) != (fast_count > len(leakage)/2))]
    return dict(checked=checked, exceptions=exceptions,
                leakage_slow_above_typical=slow_count,
                leakage_fast_above_typical=fast_count, leakage_minority_states=minority)
