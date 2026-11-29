#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Replay the assembled example's SRAM controller and digital pad connections."""
import json
from pathlib import Path
import re
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from checks.common import ROOT, main, write_json
from checks.digital.simulation import clock_samples, rising_samples
from checks.mixed.execution import timed_command
from generators.io.cells import SPECS
from generators.io.frame import SUPPLIES
from generators.io.logic import LOGIC_PORTS
from generators.klayout.manifest import executable
from generators.sram.contract import load_contract
from generators.sram.verilog import write
from generators.top.description import bind, pad_ports

EXAMPLE = ROOT / 'examples/sram/assembled'
DRIVE_PORTS = ('CLK_IN', 'RESET_IN')
READBACK_PORTS = ('DATA_1', 'DATA_0')  # MSB first, as named at the die boundary.
READBACK = '/'.join(READBACK_PORTS)
INPUT_ROLES = ('select', 'write_enable', 'word_address', 'write_data')
YOSYS_HANG_GUARD_S = 60

# Project values for this exercise of the example controller. The expected
# columns are select, write enable, address, write data, and settled readback.
# WE and operands are unspecified during reset, as is DIN during reads.
EXPECTED_EDGES = (
    ('0', None, None, None, '00'),   # Reset leaves SRAM deselected.
    ('1', '1', '00', '01', '00'),
    ('1', '1', '01', '10', '00'),
    ('1', '1', '10', '11', '00'),
    ('1', '1', '11', '00', '00'),
    ('1', '0', '00', None, '00'),  # First read request, no capture yet.
    ('1', '0', '01', None, '01'),
    ('1', '0', '10', None, '10'),
    ('1', '0', '11', None, '11'),
    ('1', '1', '00', '01', '00'),  # Capture row 3 on the first write edge.
    ('1', '1', '01', '10', '00'),  # Hold without another pending read.
)


def controller_interface(source):
    """Read the example's ANSI port declarations in Verilog bit order."""
    header = re.search(r'\bmodule\s+(\w+)\s*\(([^)]*)\);', source)
    assert header, 'Missing controller module header'
    ports = {}
    for declaration in header[2].split(','):
        port = re.fullmatch(r'\s*(?:input|output)\s+(?:wire|reg)\s+'
                            r'(?:\[(\d+):(\d+)\]\s+)?(\w+)\s*', declaration)
        assert port, f'Invalid controller port declaration {declaration!r}'
        high, low, name = port.groups()
        assert name not in ports, f'Duplicate controller port {name}'
        if high is None:
            ports[name] = (name,)
        else:
            assert int(high) >= int(low), f'Expected descending controller port {name}'
            ports[name] = tuple(f'{name}[{i}]' for i in range(int(high), int(low) - 1, -1))
    return header[1], ports


def pads_for_ports(chip):
    plates = pad_ports(chip['pads'])
    return {plates[f'{pad["instance"]}.{SPECS[pad["cell"]][2]}']: pad for pad in chip['pads']}


def logic_endpoint(pad):
    pin, = (pin for pin in LOGIC_PORTS[pad['cell']] if pin != SPECS[pad['cell']][2])
    return f'{pad["instance"]}.{pin}'


def pad_terminals(cell):
    plate = SPECS[cell][2]
    logic = LOGIC_PORTS.get(cell, (plate,) if plate not in SUPPLIES else ())
    return (*SUPPLIES, *logic)


def bench_source(chip, controller, contract):
    controller_master, controller_ports = controller_interface(controller)
    macro_master = contract.data['master']
    blocks = {block['cell']: block['instance'] for block in chip['blocks']}
    assert len(chip['blocks']) == 2 and blocks.keys() == {controller_master, macro_master}, (
        'Expected one SRAM and one controller block')
    control, macro = blocks[controller_master], blocks[macro_master]
    terminals = {control: (*SUPPLIES, *(bit for bits in controller_ports.values() for bit in bits)),
                 macro: contract.terminals}
    rails = set()
    for pad in chip['pads']:
        instance, cell = pad['instance'], pad['cell']
        assert instance not in terminals, f'Duplicate instance {instance}'
        terminals[instance] = pad_terminals(cell)
        rails.update(f'{instance}.{rail}' for rail in SUPPLIES)
    endpoints = dict.fromkeys(f'{instance}.{pin}' for instance, pins in terminals.items() for pin in pins)
    bound = bind(chip['connections'], endpoints, rails, chip.get('open_pins', {}),
                 pad_ports(chip['pads']), top_name=chip['name'])
    pads = pads_for_ports(chip)

    def expression(instance, bits):
        nets = [bound[f'{instance}.{bit}'] for bit in bits]
        return nets[0] if len(nets) == 1 else '{' + ', '.join(nets) + '}'

    external = [*(f'input {pin}' for pin in DRIVE_PORTS), *(f'output {pin}' for pin in READBACK_PORTS)]
    internal_nets = sorted(set(bound.values()) - {*DRIVE_PORTS, *READBACK_PORTS, *SUPPLIES})
    lines = [f'module sram_assembled({", ".join(external)});']
    lines.extend(f'  wire {net};' for net in internal_nets)
    for pin in DRIVE_PORTS:
        lines.append(f'  assign {bound[logic_endpoint(pads[pin])]} = {pin};')
    for pin in READBACK_PORTS:
        lines.append(f'  assign {pin} = {bound[logic_endpoint(pads[pin])]};')
    for rail, level in (('CVDD', 1), ('CVSS', 0)):
        net = bound[f'{pads[rail]["instance"]}.{rail}']
        lines.append(f"  assign {net} = 1'b{level};")

    def instantiate(master, instance, pins):
        mappings = ', '.join(f'.{name}({net})' for name, net in pins)
        lines.append(f'  {master} {instance}({mappings});')

    instantiate(controller_master, control,
                ((name, expression(control, bits)) for name, bits in controller_ports.items()))
    macro_pins, samples = [], []
    for port in contract.data['ports_in_order']:
        name = port['name']
        net = expression(macro, contract.port_bits[name])
        if port['direction'] == 'input':
            vector = ''
            if port['width'] > 1:
                left, right = port['range']
                vector = f'[{left}:{right}] '
            lines.append(f'  wire {vector}macro_{name} = {net};')
            net = f'macro_{name}'
            if port['role'] in INPUT_ROLES:
                lines.append(f'  (* keep *) reg {vector}sampled_{name};')
                samples.append(f'    sampled_{name} <= {net};')
        macro_pins.append((name, net))
    instantiate(macro_master, macro, macro_pins)
    clock = contract.data['sample']
    assert clock['edge'] == 'rising', 'Controller replay requires a rising-edge SRAM'
    # The probe flops and SRAM see the same inputs before the controller advances.
    lines += [f'  always @(posedge macro_{clock["pin"]}) begin', *samples, '  end', 'endmodule', '']
    return '\n'.join(lines)


class TraceMismatch(AssertionError):
    def __init__(self, edge, signal, expected, observed, *, after=False):
        self.edge, self.signal = edge, signal
        self.expected, self.observed = expected, observed
        self.after = after
        when = f'Falling edge after edge {edge}' if after else f'Edge {edge}'
        super().__init__(f'{when}, {signal}: expected {expected}, observed {observed}')


def compare_trace(rows, held_words, input_pins):
    assert len(rows) == len(EXPECTED_EDGES), f'Expected {len(EXPECTED_EDGES)} rising edges, got {len(rows)}'
    assert len(held_words) == len(rows) - 1, f'Expected {len(rows) - 1} falling edges, got {len(held_words)}'
    for edge, (expected, observed) in enumerate(zip(EXPECTED_EDGES, rows, strict=True), 1):
        for signal, want, got in zip((*input_pins, READBACK), expected, observed, strict=True):
            if want is not None and got != want:
                raise TraceMismatch(edge, signal, want, got)
        if edge <= len(held_words) and held_words[edge - 1] != expected[-1]:
            raise TraceMismatch(edge, READBACK, expected[-1], held_words[edge - 1], after=True)


def simulate(work, chip, controller, contract, yosys, input_pins):
    work.mkdir(parents=True, exist_ok=True)
    write_json(work / 'chip.json', chip)
    (work / 'controller.v').write_text(controller, encoding='ascii')
    (work / 'bench.v').write_text(bench_source(chip, controller, contract), encoding='ascii')
    model, _ = write(work, contract)
    clock, reset = DRIVE_PORTS
    (work / 'simulate.ys').write_text(
        f'read_verilog -noautowire controller.v {model.name} bench.v\n'
        'hierarchy -check -top sram_assembled\nproc\nflatten\nopt_clean\nmemory_map\ncheck -assert\n'
        f'sim -clock {clock} -reset {reset} -rstlen 1 -n {len(EXPECTED_EDGES)} -vcd trace.vcd\n',
        encoding='ascii')
    timed_command([yosys, '-Q', '-T', '-s', 'simulate.ys'], work/'simulate.log',
                  case=work.name, mode='assembled', cwd=work, timeout=YOSYS_HANG_GUARD_S)
    probes = tuple(f'sampled_{pin}' for pin in input_pins)
    macro_clock = f'macro_{contract.data["sample"]["pin"]}'
    wave = work / 'trace.vcd'
    rows = rising_samples(wave, macro_clock, (*probes, *READBACK_PORTS))
    falling = clock_samples(wave, macro_clock, READBACK_PORTS, level='0')
    # The first falling transition sets the starting clock level before reset
    # has been sampled. Readback is still unknown at that point.
    return [(*inputs, high + low) for *inputs, high, low in rows], [high + low for high, low in falling[1:]]


def cross_endpoints(chip, pair):
    crossed = dict(zip(pair, reversed(pair), strict=True))
    assert set(pair) <= {pin for net in chip['connections'] for pin in net['pins']}, (
        f'Cannot cross endpoints {pair}')
    return dict(chip, connections=[dict(net, pins=[crossed.get(pin, pin) for pin in net['pins']])
                                   for net in chip['connections']])


def delay_capture(source):
    declaration = 'reg read_pending;'
    enable = 'if (read_pending)'
    assert source.count(declaration) == source.count(enable) == 1, 'Cannot apply delayed capture fault'
    delayed = (declaration + '\n  reg capture_pending;\n'
               '  always @(posedge clk) capture_pending <= !reset && read_pending;')
    return source.replace(declaration, delayed).replace(enable, 'if (capture_pending)')


def run(work):
    yosys = executable('yosys')
    probe = timed_command([yosys, '-V'], work/'yosys-version.log', mode='version', timeout=YOSYS_HANG_GUARD_S)
    version = probe.stdout.strip().removeprefix('Yosys ')
    chip = json.loads((EXAMPLE / 'chip.json').read_text())
    controller = (EXAMPLE / 'controller.v').read_text()
    contract = load_contract()
    ports = {port['role']: port['name'] for port in contract.data['ports_in_order']}
    input_pins = tuple(ports[role] for role in INPUT_ROLES)
    rows, held_words = simulate(work / 'nominal', chip, controller, contract, yosys, input_pins)
    compare_trace(rows, held_words, input_pins)

    macro = next(block['instance'] for block in chip['blocks'] if block['cell'] == contract.data['master'])
    address = ports['word_address']
    address_bits = tuple(f'{macro}.{bit}' for bit in contract.port_bits[address])
    pads = pads_for_ports(chip)
    pad_inputs = tuple(logic_endpoint(pads[pin]) for pin in READBACK_PORTS)
    controls = (
        ('crossed-address', cross_endpoints(chip, address_bits), controller, (3, address, '01', '10')),
        ('crossed-readback', cross_endpoints(chip, pad_inputs), controller, (7, READBACK, '01', '10')),
        ('delayed-capture', chip, delay_capture(controller), (7, READBACK, '01', '00')),
    )
    detected = {}
    for label, fault_chip, fault_controller, first_difference in controls:
        fault_rows, fault_holds = simulate(work / label, fault_chip, fault_controller, contract, yosys, input_pins)
        try:
            compare_trace(fault_rows, fault_holds, input_pins)
        except TraceMismatch as exc:
            assert not exc.after and (exc.edge, exc.signal, exc.expected, exc.observed) == first_difference, (
                f'{label}: unexpected first difference: {exc}')
            detected[label] = str(exc)
        else:
            raise AssertionError(f'{label}: fault escaped simulation')
    write_json(work / 'observations.json', dict(contract_sha256=contract.sha256, controls=detected))
    return dict(counts=dict(clock_edges=len(rows), negative_controls=len(detected)),
                tool_versions=dict(yosys=version))


if __name__ == '__main__':
    sys.exit(main('sram/assembled', run))
