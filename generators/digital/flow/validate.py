# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Strict physical connectivity and timing report readers."""
import math
import re
from . import choices


def connectivity(synth, top, cells, pins, ports, tap, design_buffers=(), clock_repair=()):
    module = synth['modules'][top]
    before = module['cells']
    original = set(before)
    added = set(cells)-original
    if original-set(cells) or any(cells[n] != c['type'] for n,c in before.items()):
        raise ValueError('Synthesis instances changed')
    clock_repair = set(clock_repair)
    design_buffers = set(design_buffers)
    repair_buffers = {n for n in added
                      if cells[n] in (choices.WIRE_BUFFERS if n in design_buffers | clock_repair
                                      else choices.HOLD_BUFFERS)}
    if (design_buffers | clock_repair) - repair_buffers or design_buffers & clock_repair:
        raise ValueError('Unexpected wire repair cells')
    clocks = {n for n in added if cells[n] in choices.CLOCK_BUFFERS} | clock_repair
    buffers = repair_buffers - clock_repair
    holds = buffers - design_buffers
    taps = {n for n in added if cells[n] == tap}
    if not clocks or added != clocks|buffers|taps or len(taps) != len(cells)-len(taps):
        raise ValueError('Unexpected physical cells or missing taps')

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
        for pin,bits in cell['connections'].items():
            if len(bits)!=1:
                raise ValueError('Non-scalar cell pin')
            net = pins[name][pin]
            if pin == 'CLK':
                if net not in clock_drivers:
                    raise ValueError('Unbuffered clock endpoint')
                net = buffer_root(net,clock_drivers)
            elif net in data_drivers:
                if cell['port_directions'][pin] != 'input':
                    raise ValueError('Data buffer and synthesized output drive the same net')
                net = buffer_root(net,data_drivers)
            bind(bits[0],net)
    if len(set(mapped.values())) != len(mapped) or used != clocks|buffers:
        raise ValueError('Shorted signals or unused physical buffers')
    for name,connections in pins.items():
        for pin,net in connections.items():
            if pin in supply_ports and net != pin:
                raise ValueError(f'Supply pin {name}/{pin} connects to {net}, expected {pin}')
            if net in clock_nets and not ((name in clocks and pin in ('A','Y')) or
                                         (name in original and pin=='CLK')):
                raise ValueError('Clock buffer on a data path')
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
