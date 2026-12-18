"""Liberty mutations, cross-corner comparisons and trial libraries."""
import re
import math
from collections import deque
from itertools import product

from generators.digital.liberty import writer
from generators.digital.liberty.config import GRIDS
from generators.digital.liberty.parse import LEX, parse, unquote
from generators.digital.stdcells.generate import topology


# Trial inputs are checked against the writer's canonical bytes before slicing.
CELL_BLOCK = re.compile(r'^  cell \((\w+)\) \{\n.*?^  \}\n', re.M | re.S)
TEMPLATE = re.compile(r'^  lu_table_template \((delay|constraint)\) \{.*?^  \}\n', re.M | re.S)
_EULER_V2_ONLY = ('FA_X1', 'SDFFR_X1')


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


def _cell_topology(name):
    """Return ordered ports, output pins and switch devices for either catalog."""
    if name in _EULER_V2_ONLY:
        from generators.digital.stdcells.euler_v2 import source_cell

        source = source_cell(name)
        devices = [(fet.identity, fet.polarity, fet.right, fet.gate, fet.left)
                   for fet in source.fets]
        return source.ports, source.outputs, devices
    # Legacy cells place their single output immediately before the supply pins.
    ports, devices = topology(name)
    return ports, ports[-3:-2], devices


def switch_function(name, state, output='Y'):
    """Independent connected-component solution of the cell's switch circuit.

    Only the generated topology is shared with the producer. Rebuild conducting
    components on each iteration so internal inverter nodes can settle too.
    """
    _, outputs, devices = _cell_topology(name)
    if output not in outputs:
        raise ValueError(f'Unknown switch output {output} on {name}')
    return _switch_output(devices, state, output)


def _switch_output(devices, state, output):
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
            if output not in resolved:
                raise ValueError('Independent switch output is undriven')
            return resolved[output]
        known = resolved
    raise ValueError('Independent switch circuit did not settle')


def sensitizing_states(lib):
    """Require every sensitizing side vector and its switch-derived sense."""
    count = 0
    for cell in lib.children('cell'):
        name, = cell.args
        ports, outputs, devices = _cell_topology(name)
        inputs = ports[:-(len(outputs) + 2)]
        if name in _EULER_V2_ONLY:
            if 'Q' in outputs or not inputs:
                continue
        else:
            if 'Y' not in ports or not ports[:-3]:
                continue
        for output in outputs:
            pin, = (p for p in cell.children('pin') if p.args == (output,))
            count += _check_sensitizing_states(name, pin, inputs, devices)
    return count


def _check_sensitizing_states(name, pin, inputs, devices):
    output, = pin.args
    expected = set()
    for source in inputs:
        sides = [p for p in inputs if p != source]
        for bits in product((0, 1), repeat=len(sides)):
            state = dict(zip(sides, bits))
            before = _switch_output(devices, dict(state, **{source: 0}), output)
            after = _switch_output(devices, dict(state, **{source: 1}), output)
            if before != after:
                sense = 'positive_unate' if after > before else 'negative_unate'
                expected.add((source, tuple(sorted(state.items())), sense))
    actual = []
    for arc in pin.children('timing'):
        if arc.attrs.get('timing_type') != 'combinational':
            raise ValueError('Unexpected combinational timing type')
        terms = arc.attrs['when'].split(' & ') if 'when' in arc.attrs else ()
        state = {}
        for term in terms:
            if not re.fullmatch(r'!?[A-Za-z_][A-Za-z_0-9]*', term) or term.lstrip('!') in state:
                raise ValueError('Invalid independent side-input condition')
            state[term.lstrip('!')] = int(not term.startswith('!'))
        actual.append((arc.attrs.get('related_pin'), tuple(sorted(state.items())), arc.attrs.get('timing_sense')))
    if len(actual) != len(expected) or set(actual) != expected:
        raise ValueError(f'Incomplete or extra sensitizing states or senses: {name}/{output}')
    return len(expected)


def sequential_timing_groups(lib):
    """Derive exact sequential arc sets from cell kinds, without producer contracts."""
    count = 0
    for cell in lib.children('cell'):
        name, = cell.args
        ports, outputs, _ = _cell_topology(name)
        if name in _EULER_V2_ONLY:
            if 'Q' not in outputs:
                continue
        else:
            if 'Q' not in ports:
                continue
        cell_kind = name.split('_X')[0]
        if cell_kind not in ('DFF', 'DFFR', 'DLH', 'SDFF', 'SDFFR'):
            raise ValueError('Unknown independent sequential cell kind: ' + name)
        latch = cell_kind == 'DLH'
        scan = cell_kind in ('SDFF', 'SDFFR')
        reset = cell_kind in ('DFFR', 'SDFFR')
        reset_condition = ' & RN' if reset else ''
        clock = 'G' if latch else 'CLK'
        state_kind = 'latch' if latch else 'ff'
        state = {'data_in': 'D', 'enable': 'G'} if latch else {'clocked_on': clock, 'next_state': 'D'}
        if scan:
            state['next_state'] = '(!SE & D) | (SE & SI)'
        if reset:
            state['clear'] = '!RN'
        groups = [group for group in cell.groups if group.name in ('ff', 'latch')]
        if [(g.name, g.args, g.attrs) for g in groups] != [(state_kind, ('IQ', 'IQN'), state)]:
            raise ValueError('Incorrect sequential state description: ' + name)
        expected = set()
        def require(target, source, timing, edges=('rise', 'fall'), sense='non_unate', when=None):
            constraint = timing.split('_')[0] in ('setup', 'hold', 'recovery', 'removal')
            tables = tuple(sorted(edge + '_constraint' for edge in edges)) if constraint else tuple(sorted(
                table for edge in edges for table in ('cell_' + edge, edge + '_transition')))
            expected.add((target, source, timing, when, None if constraint else sense, tables))
        if scan:
            for condition in ('!SE', 'SE'):
                require('Q', clock, 'rising_edge', when=condition + reset_condition)
        else:
            require('Q', clock, 'rising_edge')
        if latch:
            require('Q', 'D', 'combinational', sense='positive_unate')
        for axis in ('setup', 'hold'):
            timing = axis + ('_falling' if latch else '_rising')
            if scan:
                for pin, condition in (('D', '!SE'), ('SI', 'SE'),
                                       ('SE', '!D & SI'), ('SE', 'D & !SI')):
                    require(pin, clock, timing, when=condition + reset_condition)
            else:
                require('D', clock, timing)
        if reset:
            require('Q', 'RN', 'clear', ('fall',), 'positive_unate')
            for axis in ('recovery', 'removal'):
                require('RN', clock, axis + '_rising', ('rise',))
        actual = [(pin.args[0], arc.attrs.get('related_pin'), arc.attrs.get('timing_type'),
                   arc.attrs.get('when'), arc.attrs.get('timing_sense'),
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


def _validated_scan_cells(lib):
    scan = [cell for cell in lib.children('cell') if cell.args == ('SDFF_X1',)]
    cells = lib.children('cell')
    name = 'SDFFR_X1'
    matching = [cell for cell in cells if cell.args == (name,)]
    candidates = [('SDFF_X1', scan)]
    if matching:
        candidates.append((name, matching))
    scans = []
    tests = set()
    for name, matching in candidates:
        if len(matching) != 1 or len(matching[0].children('test_cell')) != 1:
            raise ValueError(f'Expected one {name} test cell')
        cell, = matching
        test, = cell.children('test_cell')
        _check_scan_test_cell(name, test)
        scans.append(cell)
        tests.add(id(test))

    pending = [lib]
    while pending:
        group = pending.pop()
        if group.name == 'test_cell' and id(group) not in tests:
            raise ValueError('Unexpected Liberty test cell group')
        pending.extend(group.groups)
    return scans


def _check_scan_test_cell(name, test):
    pins = {
        ('D',): {'direction': 'input'},
        ('SI',): {'direction': 'input', 'signal_type': 'test_scan_in'},
        ('SE',): {'direction': 'input', 'signal_type': 'test_scan_enable'},
        ('CLK',): {'direction': 'input', 'clock': 'true'},
        ('Q',): {'direction': 'output', 'function': 'IQ', 'signal_type': 'test_scan_out'},
    }
    state = {'clocked_on': 'CLK', 'next_state': 'D'}
    if name == 'SDFFR_X1':
        pins[('RN',)] = {'direction': 'input'}
        state['clear'] = '!RN'
    storage = [(g.name, g.args, g.attrs) for g in test.groups if g.name != 'pin']
    actual_pins = test.children('pin')
    if (test.args or test.attrs or any(group.groups for group in test.groups)
            or storage != [('ff', ('IQ', 'IQN'), state)]
            or len(actual_pins) != len(pins)
            or {pin.args: pin.attrs for pin in actual_pins} != pins):
        raise ValueError(f'Incorrect {name} test cell description')


def scan_test_cell(lib):
    """Validate all scan test groups and return SDFF_X1."""
    return _validated_scan_cells(lib)[0]


def _check_sdff_signal_pins(signal_pins):
    pins = [(pin.args, pin.attrs.get('direction')) for pin in signal_pins]
    if pins != [((pin,), 'input') for pin in ('D', 'SI', 'SE', 'CLK')] + [(('Q',), 'output')]:
        raise ValueError('Incorrect SDFF_X1 signal pin inventory')


def scan_structure(lib, netlist):
    for scan in _validated_scan_cells(lib):
        name, = scan.args
        ports, _, _ = _cell_topology(name)
        pins = scan.children('pin')
        if name == 'SDFF_X1':
            _check_sdff_signal_pins(pins)
        else:
            expected = [((pin,), 'input') for pin in ports[:-3]] + [(('Q',), 'output')]
            if [(pin.args, pin.attrs.get('direction')) for pin in pins] != expected:
                raise ValueError(f'Incorrect {name} signal pin inventory')
        clock, output = pins[ports.index('CLK')], pins[-1]
        if clock.attrs.get('clock') != 'true' or output.attrs.get('function') != 'IQ':
            raise ValueError(f'Incorrect {name} clock or output function')
        if [pin.args for pin in scan.children('pg_pin')] != [('VDD',), ('VSS',)]:
            raise ValueError(f'Incorrect {name} supply pin inventory')
        terminal_order(scan, netlist)
    return sequential_timing_groups(lib)


def _tokens(text, start, end):
    return (token for token in LEX.finditer(text, start, end)
            if not token[0].startswith(('/*', '//', '\\')))


def _group_spans(text, group, arg, depth):
    """Yield the header, body and closing offsets of matching Liberty groups."""
    header = [group, '(', arg, ')'] if arg else [group, '(', ')']
    recent = deque(maxlen=len(header))
    level = 0
    start = None
    for token in _tokens(text, 0, len(text)):
        if token[0] == '{':
            if level == depth:
                parts = [part[0] for part in recent]
                if arg and len(parts) == len(header):
                    parts[2] = unquote(parts[2])
                if parts == header:
                    start, body = recent[0].start(), token.end()
            level += 1
        elif token[0] == '}':
            level -= 1
            if level == depth and start is not None:
                yield start, body, token.end()
                start = None
        recent.append(token)
    if level:
        raise ValueError('Unbalanced Liberty group braces')


def _group_lines(text, start, end):
    line = text.rfind('\n', 0, start) + 1
    if text[line:start].strip():
        return start, end
    return line, end + int(text.startswith('\n', end))


def change_cell(text, name, change):
    matches = list(_group_spans(text, 'cell', name, depth=1))
    if len(matches) != 1:
        raise ValueError('Expected one Liberty control cell: ' + name)
    (start, _, end), = matches
    start, end = _group_lines(text, start, end)
    cell = text[start:end]
    updated = change(cell)
    if updated == cell:
        raise ValueError('Missing Liberty control target: ' + name)
    return text[:start] + updated + text[end:]


def change_condition(text, name, pin, timing, old, new):
    condition = re.compile(r'timing_type\s*:\s*' + re.escape(timing)
                           + r'\s*;\s*when\s*:\s*("' + re.escape(old) + r'")\s*;')

    def change(cell):
        span = next(_group_spans(cell, 'pin', pin, depth=1), None)
        if span is None:
            return cell
        start, _, end = span
        target = cell[start:end]
        for _, body, stop in _group_spans(target, 'timing', '', depth=1):
            for token in _tokens(target, body, stop):
                match = condition.match(target, token.start(), stop)
                if match:
                    first, last = match.span(1)
                    return cell[:start + first] + '"' + new + '"' + cell[start + last:]
        return cell

    return change_cell(text, name, change)


def remove_timing_group(text, name, source, *, condition=None):
    """Remove the first matching timing group from the named cell."""
    pattern = r'\s*related_pin : "' + re.escape(source) + '";'
    if condition is not None:
        # Shipped delay and constraint arcs place `when` on either side of `timing_type`.
        pattern += r'\s*(?:timing_type : \w+;\s*)?when : "' + re.escape(condition) + '";'
    related = re.compile(pattern)

    def change(cell):
        for start, body, end in _group_spans(cell, 'timing', '', depth=2):
            if related.match(cell, body, end):
                start, end = _group_lines(cell, start, end)
                return cell[:start] + cell[end:]
        raise ValueError('Missing timing-group control input')

    return change_cell(text, name, change)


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
