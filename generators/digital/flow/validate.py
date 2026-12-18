# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Strict physical connectivity and timing report readers."""
import json
import math
from pathlib import Path
import re
from . import choices

MACRO_SCRIPTS = ('floorplan', 'power_grid', 'tracks')


def _macro_file(root, name, message):
    if name.is_absolute():
        raise ValueError(message)
    try:
        path = (root / name).resolve(strict=True)
        if root in path.parents and path.is_file():
            return path
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(message) from exc
    raise ValueError(message)


def macro_plan(path, pdk):
    """Read the declaration of the two explicitly instantiated extra masters."""
    manifest_path = Path(path).resolve()
    flow_dir = manifest_path.parent
    pdk_root = Path(pdk).resolve()
    if not pdk_root.is_dir():
        raise ValueError('Expected an installed PDK directory for the macro declaration')
    plan = json.loads(manifest_path.read_text())
    ids = ('instance', 'master', 'clock_pin', 'driver', 'driver_instance', 'driver_net', 'top_clock')
    views = ('blackbox', 'lef', 'gds', 'cdl', 'liberty_min', 'liberty_max')
    if (not isinstance(plan, dict) or not set((*ids, *MACRO_SCRIPTS, *views, 'pins', 'gds_sha256',
                                               'provenance')) <= plan.keys()
            or plan['provenance'] != 'physical_route_only'):
        raise ValueError('Expected a physical_route_only macro declaration')
    for key in ids:
        if not isinstance(plan[key], str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', plan[key]):
            raise ValueError(f'Invalid macro declaration: {key}')
    if plan['instance'] == plan['driver_instance'] or plan['master'] == plan['driver']:
        raise ValueError('Macro and clock driver must be distinct')
    if not isinstance(plan['pins'], dict) or plan['pins'].get(plan['clock_pin']) != plan['driver_net']:
        raise ValueError('Macro declaration lacks its clock branch')
    for key in MACRO_SCRIPTS:
        entry = plan[key]
        message = f'Invalid or missing macro script: {key}'
        if not isinstance(entry, str) or not entry or '..' in Path(entry).parts:
            raise ValueError(message)
        plan[key] = _macro_file(flow_dir, Path(entry), message)
    for key in views:
        if (not isinstance(plan[key], list) or len(plan[key]) != 2
                or any(not isinstance(name, str) for name in plan[key])):
            raise ValueError(f'Expected macro and driver views: {key}')
        plan[key] = [_macro_file(pdk_root, Path(name), f'Invalid or missing macro view: {key}')
                     for name in plan[key]]
    digests = plan['gds_sha256']
    if (not isinstance(digests, dict) or digests.keys() != {plan['master'], plan['driver']}
            or any(not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest)
                   for digest in digests.values())):
        raise ValueError('Missing macro and driver GDS digests')
    return plan


def scalar_bits(name, signal):
    """Return Yosys bits with exact Verilog indices, in JSON bit order."""
    bits = signal['bits']
    offset = signal.get('offset', 0)
    if len(bits) == 1 and not offset and not signal.get('upto'):
        return {name: bits[0]}
    indices = list(range(offset, offset + len(bits)))
    if signal.get('upto'):
        indices.reverse()
    return {f'{name}[{index}]': bit for index, bit in zip(indices, bits)}


def cell_bits(cell, modules):
    return {scalar: bit for pin, bits in cell['connections'].items()
            for scalar, bit in scalar_bits(pin, dict(modules[cell['type']]['ports'][pin],
                                                       bits=bits)).items()}


def macro_synthesis(synth, top, plan):
    modules = synth['modules']
    module = modules[top]
    for name, master in ((plan['instance'], plan['master']),
                         (plan['driver_instance'], plan['driver'])):
        matches = {n for n, cell in module['cells'].items() if cell['type'] == master}
        if matches != {name} or int(modules[master]['attributes'].get('blackbox', '0'), 2) != 1:
            raise ValueError(f'Expected exactly one black-boxed {master} at {top}/{name}')
    nets = {scalar: bit for name, net in module['netnames'].items()
            for scalar, bit in scalar_bits(name, net).items()}
    for name, mapping in ((plan['instance'], plan['pins']),
                          (plan['driver_instance'], {'A': plan['top_clock'], 'Y': plan['driver_net']})):
        if any(not isinstance(net, str) or net not in nets for net in mapping.values()):
            raise ValueError(f'Missing intended synthesis nets for {top}/{name}')
        expected = {pin: nets[net] for pin, net in mapping.items()}
        if len(set(expected.values())) != len(expected) or cell_bits(module['cells'][name], modules) != expected:
            raise ValueError(f'Synthesized pin binding differs at {top}/{name}')


def macro_clock(cells, pins, plan, ports=()):
    instance, driver, clock = (plan[key] for key in ('instance', 'driver_instance', 'clock_pin'))
    if cells.get(instance) != plan['master'] or cells.get(driver) != plan['driver']:
        raise ValueError('Routed macro or clock driver master differs')
    net = pins[instance][clock]
    endpoints = {(name, pin) for name, mapping in pins.items() for pin, wire in mapping.items()
                 if wire == net}
    if (endpoints != {(instance, clock), (driver, 'Y')} or net == pins[driver]['A']
            or any(port[0] == net for port in ports)):
        raise ValueError('SRAM clock requires the dedicated driver and exactly one sink')
    return net


def installed_libraries(pdk):
    """Liberty release of an installed kit, selected exactly as the synthesis stage selects it."""
    from generators.digital.library import LIBERTY_PATH, read
    from . import kit_select
    profile = kit_select.installed_profile(pdk)
    if profile is not None and profile['profile'] == kit_select.EULER_V2:
        return kit_select.euler_libraries(profile)
    return read(profile['views']['liberty'] if profile else Path(pdk)/LIBERTY_PATH)


def boolean_function(text):
    """Parse a Liberty Boolean expression into (variables, truth table).

    Supports `!` and postfix `'` (not), `^`, `&` / `*` / adjacency (and), `|` / `+` (or),
    parentheses and the constants 0 and 1, with Liberty precedence not > xor > and > or.
    The truth table is a tuple of outputs over every assignment of the sorted variables, so
    spelling, redundant parentheses and operand order do not matter.
    """
    tokens = re.findall(r"[A-Za-z_][A-Za-z0-9_]*|[01]|\S", text)
    position = 0
    names = set()

    def peek():
        return tokens[position] if position < len(tokens) else None

    def take():
        nonlocal position
        if position == len(tokens):
            raise ValueError('Unexpected end of Boolean function')
        position += 1
        return tokens[position-1]

    def operand_start():
        token = peek()
        return token is not None and (token in ('(', '!') or re.fullmatch(r'[A-Za-z_]\w*|[01]', token))

    def primary():
        token = take()
        if token == '(':
            node = disjunction()
            if take() != ')':
                raise ValueError('Unbalanced Boolean function')
        elif token in ('0', '1'):
            node = ('const', int(token))
        elif re.fullmatch(r'[A-Za-z_]\w*', token):
            names.add(token)
            node = ('var', token)
        else:
            raise ValueError(f'Invalid Boolean function token {token}')
        while peek() == "'":
            take()
            node = ('not', node)
        return node

    def unary():
        if peek() == '!':
            take()
            return ('not', unary())
        return primary()

    def exclusive():
        node = unary()
        while peek() == '^':
            take()
            node = ('xor', node, unary())
        return node

    def conjunction():
        node = exclusive()
        while peek() in ('&', '*') or operand_start():
            if peek() in ('&', '*'):
                take()
            node = ('and', node, exclusive())
        return node

    def disjunction():
        node = conjunction()
        while peek() in ('|', '+'):
            take()
            node = ('or', node, conjunction())
        return node

    tree = disjunction()
    if position != len(tokens):
        raise ValueError('Trailing Boolean function text')
    return tuple(sorted(names)), tree


def evaluate_function(tree, values):
    kind = tree[0]
    if kind == 'const':
        return tree[1]
    if kind == 'var':
        return values[tree[1]]
    if kind == 'not':
        return 1 - evaluate_function(tree[1], values)
    left, right = (evaluate_function(node, values) for node in tree[1:])
    return {'and': left & right, 'or': left | right, 'xor': left ^ right}[kind]


def same_function(first, second, inputs):
    """True when two Liberty expressions are the same Boolean function of the input pins."""
    (first_names, first_tree), (second_names, second_tree) = boolean_function(first), boolean_function(second)
    names = sorted(set(first_names) | set(second_names))
    if not set(names) <= set(inputs) or len(names) > 16:
        return False
    for code in range(1 << len(names)):
        values = {name: (code >> index) & 1 for index, name in enumerate(names)}
        if evaluate_function(first_tree, values) != evaluate_function(second_tree, values):
            return False
    return True


def cell_contracts(libraries):
    """Pin directions, supply pins and output functions of every installed cell, from the kit's Liberty.

    `libraries` is an installed release (see `installed_libraries`) or its Liberty directory;
    the release record names the typical view. Boolean functions do not depend on the
    characterization corner, so that one view states the contract.
    """
    from generators.digital.liberty import parse
    from generators.digital.library import read
    if not hasattr(libraries, 'path'):
        libraries = read(libraries)
    contracts = {}
    for cell in parse.parse(libraries.path('tt').read_text()).children('cell'):
        pins = {pin.args[0]: pin.attrs.get('direction') for pin in cell.children('pin')}
        functions = {pin.args[0]: re.sub(r'\s+', ' ', pin.attrs['function']).strip()
                     for pin in cell.children('pin') if 'function' in pin.attrs}
        supplies = {pin.args[0]: pin.attrs.get('pg_type') for pin in cell.children('pg_pin')}
        sequential = bool(cell.children('ff') or cell.children('latch'))
        contracts[cell.args[0]] = dict(pins=pins, supplies=supplies, functions=functions,
                                      sequential=sequential)
    if not contracts:
        raise ValueError('Installed Liberty declares no cells for the cell function contract')
    return contracts


def resize_defect(contracts, expected, observed, physical_pins, synthesized_pins=None):
    """Return why `observed` is no drive-strength equivalent of `expected`, or None.

    `synthesized_pins` maps each signal pin the synthesized instance connects to its declared
    direction; `connectivity` always supplies it, and it must equal the library pin set.
    `physical_pins` must carry every signal pin and every supply pin the library declares.
    """
    if not contracts:
        return 'no library function contract'
    for master in (expected, observed):
        if master not in contracts:
            return f'unknown master {master}'
    family = [re.fullmatch(r'(.+)_X\d+', master) for master in (expected, observed)]
    if not all(family) or family[0][1] != family[1][1]:
        return 'not drive-strength variants of one cell family'
    old, new = contracts[expected], contracts[observed]
    outputs = {pin for pin, direction in old['pins'].items() if direction == 'output'}
    if old['sequential'] or new['sequential'] or not outputs:
        return 'only combinational cells can be resized'
    if old['pins'] != new['pins']:
        return 'pin set or pin directions differ'
    if old['supplies'] != new['supplies'] or not new['supplies']:
        return 'supply pin set or types differ'
    inputs = {pin for pin in old['pins'] if pin not in outputs}
    try:
        equivalent = set(old['functions']) == outputs == set(new['functions']) and all(
            same_function(old['functions'][pin], new['functions'][pin], inputs) for pin in outputs)
    except ValueError:
        equivalent = False
    if not equivalent:
        return 'Boolean function differs'
    required = set(new['pins']) | set(new['supplies'])
    if set(physical_pins) != required:
        missing = sorted(required - set(physical_pins))
        return ('physical pins differ from the library pin set' +
                (' (missing ' + ', '.join(missing) + ')' if missing else ''))
    if synthesized_pins is not None and synthesized_pins != old['pins']:
        return 'synthesized pin connections or directions differ from the library pin set'
    return None


def connectivity(synth, top, cells, pins, ports, tap, design_buffers=(), clock_repair=(),
                 *, macro=None, intended=None, contracts=None):
    module = synth['modules'][top]
    before = module['cells']
    original = set(before)
    added = set(cells)-original
    if original-set(cells):
        raise ValueError('Synthesis instances changed: missing ' + ', '.join(
            f'{name} (expected master {before[name]["type"]})' for name in sorted(original-set(cells))))
    for name in sorted(original):
        expected, observed = before[name]['type'], cells[name]
        if expected == observed:
            continue
        # Electrical repair may only swap in a same-function, same-pin drive-strength variant.
        directions = before[name].get('port_directions', {})
        synthesized = {pin: directions.get(pin) for pin in before[name]['connections']}
        reason = resize_defect(contracts, expected, observed, pins.get(name, {}), synthesized)
        if reason:
            raise ValueError(f'Synthesis instances changed: {name} expected master {expected}, '
                             f'observed {observed} ({reason})')
    clock_repair = set(clock_repair)
    design_buffers = set(design_buffers)
    repair_buffers = {n for n in added
                      if cells[n] in (choices.WIRE_BUFFERS if n in design_buffers | clock_repair
                                      else choices.HOLD_BUFFERS)}
    if (design_buffers | clock_repair) - repair_buffers or design_buffers & clock_repair:
        offenders = sorted(((design_buffers | clock_repair) - repair_buffers) | (design_buffers & clock_repair))
        raise ValueError('Unexpected wire repair cells: ' + ', '.join(
            f'{name} (observed master {cells.get(name, "absent")})' for name in offenders))
    clocks = {n for n in added if cells[n] in choices.CLOCK_BUFFERS} | clock_repair
    buffers = repair_buffers - clock_repair
    holds = buffers - design_buffers
    taps = {n for n in added if cells[n] == tap}
    if added - (clocks|buffers|taps):
        raise ValueError('Unexpected physical cells: ' + ', '.join(
            f'{name} (observed master {cells[name]})' for name in sorted(added - (clocks|buffers|taps))))
    if not clocks or added != clocks|buffers|taps or len(taps) != len(cells)-len(taps)-(macro is not None):
        raise ValueError('Unexpected physical cells or missing taps')
    if macro:
        macro_clock(cells, pins, macro, ports)

    def buffer_nets(names):
        drivers = {pins[name]['Y']:name for name in names}
        if len(drivers) != len(names):
            raise ValueError('Multiple buffer drivers')
        return drivers, drivers.keys() | {pins[name]['A'] for name in names}

    clock_drivers, clock_nets = buffer_nets(clocks)
    data_drivers, data_nets = buffer_nets(buffers)
    supply_ports = {'VDD', 'VSS'}
    if data_nets & (clock_nets|supply_ports):
        raise ValueError('Data buffer on a clock or supply net')

    used = set()
    synthesized_terminals = []

    def buffer_root(net, drivers):
        path = set()
        while net in drivers:
            name = drivers[net]
            if name in path:
                raise ValueError('Buffer cycle')
            path.add(name)
            net = pins[name]['A']
        used.update(path)
        return net
    mapped = {}
    def bind(bit,net):
        if not isinstance(bit,int):
            raise ValueError('Unmapped constant in synthesis')
        if bit in mapped and mapped[bit] != net:
            raise ValueError('Synthesized connectivity changed')
        mapped[bit] = net

    # Each platform supply terminal can have one box per power strap.
    layout_ports = set()
    for name, _, _ in ports:
        if name not in supply_ports and name in layout_ports:
            raise ValueError(f'Duplicate layout port name: {name}')
        layout_ports.add(name)
    expected_ports = set()
    for name,port in module['ports'].items():
        bits = port['bits']
        offset = port.get('offset', 0)
        # Yosys orders bits from the right bound of the Verilog range.
        if port.get('upto'):
            bits = bits[::-1]
        for index, bit in enumerate(bits, start=offset):
            indexed = f'{name}[{index}]'
            # Yosys JSON omits the range for both scalars and [0:0] ports.
            if len(bits) > 1 or offset or (name not in layout_ports and indexed in layout_ports):
                public = indexed
            else:
                public = name
            if public in expected_ports:
                raise ValueError('Public ports changed')
            expected_ports.add(public)
            if public in data_drivers and port['direction'] != 'output':
                raise ValueError('Data buffer drives a top-level input')
            bind(bit,buffer_root(public,data_drivers))
    if layout_ports != expected_ports | supply_ports:
        raise ValueError('Public ports changed')
    for name,cell in before.items():
        if macro and name == macro['instance']:
            bits_by_pin = cell_bits(cell, synth['modules'])
        else:
            bits_by_pin = {}
            for pin, bits in cell['connections'].items():
                if len(bits) != 1:
                    raise ValueError('Non-scalar cell pin')
                bits_by_pin[pin] = bits[0]
        for pin,bit in bits_by_pin.items():
            net = pins[name][pin]
            branch = net if net in clock_drivers or net in data_drivers else None
            clock_input = ((pin == 'CLK' and (not macro or name != macro['instance']))
                           or (macro and name == macro['driver_instance'] and pin == 'A'))
            if clock_input:
                if net not in clock_drivers:
                    if not macro or name != macro['driver_instance'] or net != macro['top_clock']:
                        raise ValueError('Unbuffered clock endpoint')
                net = buffer_root(net,clock_drivers)
            elif net in data_drivers:
                if cell['port_directions'][pin.split('[', 1)[0]] != 'input':
                    raise ValueError('Data buffer and synthesized output drive the same net')
                net = buffer_root(net,data_drivers)
            bind(bit,net)
            synthesized_terminals.append((name, pin, bit, branch))
    if len(set(mapped.values())) != len(mapped) or used != clocks|buffers:
        raise ValueError('Shorted signals or unused physical buffers')
    for name,connections in pins.items():
        for pin,net in connections.items():
            if pin in supply_ports and net != pin:
                raise ValueError(f'Supply pin {name}/{pin} connects to {net}, expected {pin}')
            if net in clock_nets and not ((name in clocks and pin in ('A','Y')) or
                                         (name in original and pin=='CLK') or
                                         (macro and name == macro['driver_instance'] and pin == 'A')):
                raise ValueError('Clock buffer on a data path')
    if intended is not None:
        # The synthesized bits fix the circuit. Only the branch assignments
        # of proven non-inverting inserted buffers come from the physical flow.
        for name in cells:
            if any(pins[name].get(net) != net for net in supply_ports):
                raise ValueError(f'Incorrect supply binding on {name}')
            intended[name] = {net: net for net in supply_ports}
        for name, pin, bit, branch in synthesized_terminals:
            intended[name][pin] = branch if branch is not None else mapped[bit]
        for name in clocks | buffers:
            intended[name].update({pin: pins[name][pin] for pin in ('A', 'Y')})
    result = dict(clock_buffers=len(clocks),taps=len(taps))
    if holds:
        result['hold_buffers'] = len(holds)
    if design_buffers:
        result['electrical_buffers'] = len(design_buffers)
    return result


def timing(text):
    if re.search(r'\[ERROR|^Error:|\[WARNING', text, re.M):
        raise ValueError('Incomplete or diagnostic timing report')
    markers = ('LIMIT_SLEW_BEGIN', 'LIMIT_SLEW_END', 'LIMIT_CAPACITANCE_BEGIN',
               'LIMIT_CAPACITANCE_END', 'TIMING_COMPLETE')
    lines = text.splitlines()
    marker_lines = [(index, line) for index, line in enumerate(lines) if line in markers]
    found_markers = [line for _, line in marker_lines]
    for marker in markers:
        count = found_markers.count(marker)
        if count == 0:
            raise ValueError(f'Missing timing report marker {marker}')
        if count > 1:
            raise ValueError(f'Duplicate timing report marker {marker}')
    for found, expected in zip(found_markers, markers):
        if found != expected:
            raise ValueError(f'Out-of-order timing report marker {found}, expected {expected}')
    slew_begin, slew_end, cap_begin, cap_end, _ = (index for index, _ in marker_lines)

    summary_positions = {}
    for mode in ('max', 'min'):
        marker = f'SUMMARY {mode}'
        positions = [index for index, line in enumerate(lines) if line == marker]
        if not positions:
            raise ValueError(f'Missing timing summary {marker}')
        if len(positions) > 1:
            raise ValueError(f'Duplicate timing summary {marker}')
        index = positions[0]
        if index >= slew_begin:
            raise ValueError(f'Out-of-order timing summary {marker}, expected before LIMIT_SLEW_BEGIN')
        summary_positions[mode] = index
    if summary_positions['max'] > summary_positions['min']:
        raise ValueError('Out-of-order timing summary SUMMARY min, expected SUMMARY max first')

    number = r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?'
    result = {}
    for label, mode in (('setup', 'max'), ('hold', 'min')):
        index = summary_positions[mode]
        readings = re.fullmatch(rf'worst slack {mode} ({number})\ntns {mode} ({number})',
                                '\n'.join(lines[index + 1:index + 3]))
        values = tuple(map(float, readings.groups())) if readings else ()
        if not values or not all(map(math.isfinite, values)):
            raise ValueError('Missing finite timing summary')
        result[f'{label}_slack_ns'], result[f'{label}_tns_ns'] = values
    pin_row = re.compile(rf'\s*(\S+)\s+{number}\s+({number})\s+{number}(?=\s|$)')
    for name, unit, begin, end in (('slew', 'ps', slew_begin, slew_end),
                                   ('capacitance', 'ff', cap_begin, cap_end)):
        values = []
        violations = 0
        for line in lines[begin + 1:end]:
            row = pin_row.match(line)
            if row is None:
                if '(MET)' in line or '(VIOLATED)' in line:
                    raise ValueError(f'Malformed {name} check row')
                continue
            pin, actual = row.groups()
            verdict = line[row.end():].strip()
            if verdict not in ('(MET)', '(VIOLATED)'):
                raise ValueError(f'Malformed {name} check row for pin {pin} (expected one terminal verdict)')
            value = float(actual)
            if not math.isfinite(value) or value < 0:
                raise ValueError(f'Malformed {name} check row for pin {pin}')
            values.append(value)
            violations += verdict == '(VIOLATED)'
        result[name+'_violations'] = violations
        result[f'max_{name}_{unit}'] = max(values) * 1000 if values else None
    return result


def timing_met(result, *, electrical=True):
    zero = ['setup_tns_ns', 'hold_tns_ns']
    if electrical:
        zero.extend(('slew_violations', 'capacitance_violations'))
    return all(result[k] >= 0 for k in ('setup_slack_ns', 'hold_slack_ns')) and all(
        result[k] == 0 for k in zero)
