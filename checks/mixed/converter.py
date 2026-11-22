# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compose the pre-layout converter using the mapped controller and installed views."""
from collections import Counter
from copy import deepcopy
import re
import tomllib
from itertools import chain

from checks.common import ROOT
from checks.digital.paths.spice import Circuit, wave
from checks.io.spice import PAD_LOAD_PF, STEP_PS
from examples.analog.schematic import selectors
from examples.analog.sim import benches
from generators.digital.flow.physical import write_cdl
from generators.digital.liberty.config import corner_conditions

CONNECTIONS = ROOT/'examples/mixed/converter/connections.toml'
OUTPUTS = ('ramp_en', 'done', 'data0', 'data1', 'data2', 'data3')
CORNER = 'tt'
SUPPLY_V, TEMPERATURE_C, _ = corner_conditions(CORNER)
PERIOD_PS = 2500
START_EDGE = 6
FIRST_PS = 500
START_PS = FIRST_PS + START_EDGE * PERIOD_PS
END_PS = START_PS + 18 * PERIOD_PS
RAMP_BASE_V = .53
SLOPE_V_NS = float(benches.comparator_slope_v_per_ns())
LO, HI = map(float, benches.COMPARATOR_RANGE_V)
TIMEOUT_REGION_V = .92  # Approximate lower end of the bench's timeout region.
TIMEOUT_CODE = 15
# The 0.8577 V point puts the comparator trip near a buffered clock edge.
INPUTS_V = (LO, .625, .70, .775, .85, .8577, .875, .91, .93, HI)


def connections():
    return tomllib.loads(CONNECTIONS.read_text())


def bypass_sampler(module):
    """Feed raw CMP directly into the second mapped comparator flip-flop."""
    cells = deepcopy(module['cells'])
    raw = module['ports']['cmp']['bits']
    inter, sync = (module['netnames'][name]['bits'] for name in ('cmp_sample', 'cmp_sync'))
    second, = [cell for cell in cells.values() if cell['connections'].get('Q') == sync]
    if not second['type'].startswith('DFF_') or second['connections']['D'] != inter or raw == inter:
        raise ValueError('Cannot identify both mapped sampling stages')
    second['connections']['D'] = raw
    return cells


def controller_cdl(directory, library, module, bypass):
    cells = bypass_sampler(module) if bypass else module['cells']
    pin_of_bit = {}
    for port, spec in module['ports'].items():
        for i, bit in enumerate(spec['bits']):
            pin_of_bit[bit] = port if len(spec['bits']) == 1 else f'{port}[{i}]'

    def name(bits):
        bit, = bits
        if type(bit) is not int:
            raise ValueError(f'Unmapped controller constant {bit}')
        return pin_of_bit.get(bit, f'bit{bit}')

    pins = {instance: {port: name(bits) for port, bits in cell['connections'].items()}
            | {'VDD': 'VDD', 'VSS': 'VSS'} for instance, cell in cells.items()}
    masters = {instance: cell['type'] for instance, cell in cells.items()}
    ports = [(port,) for port in (*pin_of_bit.values(), 'VDD', 'VSS')]
    target = directory/'controller.cdl'
    write_cdl('ramp_ctrl', masters, pins, ports, library, target)
    return target.read_text(), Counter(masters.values())


def libraries(directory, pdk, module, design, *, bypass=False):
    std = pdk/'libs.ref/zpdk45_std'
    mapped, counts = controller_cdl(directory, std, module, bypass)
    comparator = (pdk/'examples/analog/netlist/comparator.spice').read_text()
    io = (pdk/'libs.ref/zpdk45_io/cdl/zpdk45_io.cdl').read_text()
    text = '\n'.join((mapped, comparator, io))
    counts.update(pad['cell'] for pad in design['pins'].values())
    counts[design['blocks']['comparator']['cell']] += 1
    order = {}
    devices = Counter()
    for master, pins, body in re.findall(r'^\.subckt (\S+) ([^\n]+)\n(.*?)^\.ends\b',
                                         text, re.I | re.S | re.M):
        order[master] = pins.split()
        for line in body.splitlines():
            if line.startswith(('M', 'XM')):
                devices['mosfets'] += counts[master]
            elif line.startswith('XCLAMP_'):
                devices['clamp_diodes'] += counts[master]
    return text, order, dict(devices)


def top_level(design, order):
    circuit = Circuit()
    pads, blocks = design['pins'], design['blocks']
    ports = {pin: pad['nets'][pad['plate']] for pin, pad in pads.items()}
    pad_instances = ((pad['instance'], pad) for pad in pads.values())
    for name, block in chain(pad_instances, blocks.items()):
        cell, nets = block['cell'], block['nets']
        if set(order[cell]) != nets.keys():
            raise ValueError(f'{name} ports differ from installed {cell}')
        circuit.lines.append(' '.join(['X'+name, *(nets[p] for p in order[cell]), cell]))
    return circuit, ports


def verify_supplies(design):
    for supply in ('VDD', 'VSS'):
        pad = design['pins'][supply.lower()]
        if (pad['cell'] != 'IO_'+supply or pad['plate'] != supply or
                pad['nets'][supply] != supply.lower() or
                design['blocks']['controller']['nets'][supply] != pad['nets'][supply]):
            raise AssertionError(f'Controller {supply} disconnected from supply pad')


def stimulus(circuit, ports, vin):
    # The external current charges 1 pF at the comparator bench slope while
    # ramp_en is high. Arm it after reset to exclude initial unknown outputs.
    half = PERIOD_PS / 2
    edges = [(FIRST_PS + i*half, i % 2 == 0)
             for i in range(2*(START_EDGE+18))]

    circuit.voltage(ports['clk'], wave(0, edges, 60, END_PS))
    circuit.voltage(ports['rst_n'], wave(0, [(START_PS-2.5*PERIOD_PS, True)], 60, END_PS))
    circuit.voltage(ports['start'], wave(0, [(START_PS-half, True),
                                            (START_PS+half, False)], 60, END_PS))
    circuit.voltage(ports['vin'], str(vin))
    circuit.lines += [
        f"Ibias {ports['vdd']} {ports['ibias']} {benches.sampled('bias_a', 1e-6, 'u')}",
        f"Bcharge 0 elapsed I={{time < {START_PS-half:g}p ? 0 : "
        f"{SLOPE_V_NS:g}m*max(0,min(1,v({ports['ramp_en']})))}}",
        'Celapsed elapsed 0 1p', 'Rinitial elapsed 0 1G',
        f"Bramp {ports['vramp']} 0 V={{min(1,{RAMP_BASE_V}+v(elapsed))}}",
    ]
    for pin in OUTPUTS:
        circuit.cap(ports[pin], PAD_LOAD_PF * 1000)


def compose(design, order, models, vin):
    circuit, ports = top_level(design, order)
    (mos, _), (passive, section) = selectors(CORNER)
    circuit.lines.insert(0, f'.lib "{models/passive}" {section}')
    stimulus(circuit, ports, vin)
    probes = {pin: ports[pin] for pin in ('vin', 'vramp', *OUTPUTS)}
    controller = design['blocks']['controller']['nets']
    probes.update(core_input='input', core_clk='clk', cmp=design['blocks']['comparator']['nets']['CMP'],
                  controller_vdd=controller['VDD'], controller_vss=controller['VSS'])
    circuit.lines.append('.save ' + ' '.join(f'v({node})' for node in dict.fromkeys(probes.values())))
    return circuit, probes, models/mos
