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
    if data_nets & (clock_nets|{'VDD','VSS'}):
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
    expected_ports = set()
    for name,port in module['ports'].items():
        bits = port['bits']
        # Yosys orders bits from the right bound of the Verilog range.
        if port.get('upto'):
            bits = bits[::-1]
        for index, bit in enumerate(bits, start=port.get('offset', 0)):
            public = name if len(bits) == 1 else f'{name}[{index}]'
            expected_ports.add(public)
            if public in data_drivers and port['direction'] != 'output':
                raise ValueError('Data buffer drives a top-level input')
            bind(bit,buffer_root(public,data_drivers))
    # Supply terminals are emitted by the platform.
    if {p[0] for p in ports} != expected_ports|{'VDD','VSS'}:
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
    if text.splitlines().count('TIMING_COMPLETE') != 1 or re.search(r'\[ERROR|^Error:|\[WARNING',text,re.M):
        raise ValueError('Incomplete or diagnostic timing report')
    result = {}
    for label,mode in (('setup','max'),('hold','min')):
        found = re.findall(r'^SUMMARY '+mode+r'\nworst slack '+mode+r' ([-+\d.eE]+)\ntns '+mode+r' ([-+\d.eE]+)$',text,re.M)
        if len(found)!=1 or not all(math.isfinite(float(v)) for v in found[0]):
            raise ValueError('Missing finite timing summary')
        result[label+'_slack_ns'],result[label+'_tns_ns'] = map(float,found[0])
    for name, unit in (('slew', 'ps'), ('capacitance', 'ff')):
        begin,end = 'LIMIT_'+name.upper()+'_BEGIN','LIMIT_'+name.upper()+'_END'
        if text.splitlines().count(begin)!=1 or text.splitlines().count(end)!=1:
            raise ValueError('Missing limit report')
        section = text.split(begin+'\n')[1].split(end+'\n')[0]
        rows = re.findall(r'^\s*\S+\s+[-+\d.eE]+\s+([-+\d.eE]+)\s+[-+\d.eE]+'
                          r'\s+\((MET|VIOLATED)\)\s*$', section, re.M)
        values = [float(value) for value, _ in rows]
        if (len(rows) != section.count('(MET)') + section.count('(VIOLATED)')
                or any(not math.isfinite(value) or value < 0 for value in values)):
            raise ValueError(f'Malformed {name} check row')
        result[name+'_violations'] = sum(status == 'VIOLATED' for _, status in rows)
        result[f'max_{name}_{unit}'] = max(values) * 1000 if values else None
    return result


def timing_met(result, *, electrical=True):
    zero = ['setup_tns_ns', 'hold_tns_ns']
    if electrical:
        zero.extend(('slew_violations', 'capacitance_violations'))
    return all(result[k] >= 0 for k in ('setup_slack_ns', 'hold_slack_ns')) and all(
        result[k] == 0 for k in zero)
