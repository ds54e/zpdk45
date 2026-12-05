# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Native pin, topology and DC fixtures for the directional IO candidates."""
from dataclasses import replace
import re
import tempfile

from checks.common import CheckFailure, write_json
from checks.io import shifter_dc as dc
from checks.models.thkox import bench
from checks.schematic.check import Native
from generators.io.catalog import BANKS, Bank
from generators.io.shifters import CIRCUITS, Device, device_line, install, inverter, render
from generators.klayout import netlist_ref
from generators.symbols.generate import all_contracts
from generators.symbols.schematic import HEADER, label_symbol

PORTS = ('VSSC', 'VDDC', 'VSSIO', 'VDDIO', 'A', 'Y')
# Independent schematic wiring and SPICE oracle. Each rail and signal has a
# distinct label, including the returns, so any pin permutation is visible.
FIXTURE_PINS = ((-30, 45), (-30, -45), (30, 45), (30, -45), (-80, 0), (80, 0))
EXPECTED_INSTANCES = (
    'Xlift quartz ember juniper garnet wren finch IO_UP',
    'Xlower thyme coral spruce topaz tern lark IO_DOWN',
)


def schematic_fixture():
    lines = [HEADER.rstrip()]
    for index, instance in enumerate(EXPECTED_INSTANCES):
        name, *nets, target = instance.split()
        origin = 220 * index
        lines.append(f'C {{{target}.sym}} {origin} 0 0 0 {{name={name}}}')
        for pin, ((x, y), net) in enumerate(zip(FIXTURE_PINS, nets, strict=True)):
            lines.append(f'C {{shifter_port.sym}} {origin+x} {y} 0 0 {{name=p{index}_{pin} lab={net}}}')
    return '\n'.join((*lines, ''))


def check_pin_order(text):
    actual = [line.split() for line in text.splitlines() if re.match(r'^\s*x', line, re.I)]
    expected = [line.lower().split() for line in EXPECTED_INSTANCES]
    if [[word.lower() for word in instance] for instance in actual] != expected:
        raise ValueError(f'Xschem instance target or pin order differs: {actual}')


def reference(text, circuit):
    spec, ignored = netlist_ref.parse(text, circuit.name)
    subckt, = (line.split() for line in text.splitlines() if line.startswith('.subckt '))
    if tuple(subckt[2:]) != PORTS or ignored:
        raise ValueError(f'{circuit.name}: reference port order or selectors differ')
    return spec


def views(native, circuit):
    library = native.pdk/'libs.ref/zpdk45_shifters'
    spice = (library/'spice'/f'{circuit.name}.spice').read_text()
    cdl = (library/'cdl'/f'{circuit.name}.cdl').read_text()
    if reference(spice, circuit) != reference(cdl, circuit):
        raise ValueError(f'{circuit.name}: guarded circuit and CDL disagree')
    return spice


def expect_refusal(check, diagnostic):
    try:
        check()
    except ValueError as exc:
        if diagnostic in str(exc):
            return str(exc)
        raise
    raise AssertionError(f'Missing control refusal: {diagnostic}')


def replace_once(text, expected, fault):
    if text.count(expected) != 1:
        raise ValueError(f'Expected one control target: {expected}')
    return text.replace(expected, fault)


def device_domains(text, circuit):
    devices = reference(text, circuit)['devices']
    dc.check_domains(devices, circuit.domains)
    return devices


def symbol_control(native, path):
    symbol = native.symbol_dir/'IO_UP.sym'
    original = symbol.read_text()
    lines = original.splitlines(keepends=True)
    a, = (i for i, line in enumerate(lines) if line.startswith('B 5 ') and '{name=A ' in line)
    y, = (i for i, line in enumerate(lines) if line.startswith('B 5 ') and '{name=Y ' in line)
    lines[a], lines[y] = lines[y], lines[a]
    try:
        symbol.write_text(''.join(lines))
        fault = native.netlist_file(path, 'swapped-symbol-pins')
        return expect_refusal(lambda: check_pin_order(fault), 'pin order differs')
    finally:
        symbol.write_text(original)


def controls(native, path, spice, contracts):
    up, down = (CIRCUITS[name] for name in ('IO_UP', 'IO_DOWN'))
    sense = Device('MThinDrain', 'nfet_core', ('Y', 'VSSC', 'VSSC', 'VSSC'), 90, 50)
    thin = replace_once(spice[up.name], '.ends IO_UP',
                        device_line(sense, contracts) + '\n.ends IO_UP')
    pull, = (d for d in up.devices if d.name == 'MLatchP')
    bad_body = replace(pull, nets=(*pull.nets[:3], 'VSSIO'))
    body = replace_once(spice[up.name], device_line(pull, contracts),
                        device_line(bad_body, contracts))
    findings = {
        'thin_drain': expect_refusal(lambda: device_domains(thin, up), 'MThinDrain.D: Y requires the core domain'),
        'thick_body': expect_refusal(lambda: device_domains(body, up), 'source and body must both connect to VDDIO'),
        'symbol_pin_order': symbol_control(native, path),
    }
    # The thin drain is an extra, off branch. The latch and output connection
    # remain intact. Confirm the fault would escape a truth-table-only check.
    observation = dc.measure(native, 'thin-drain', up, thin, reference(thin, up)['devices'],
                             contracts, 1)
    if not observation['output_meets_limit']:
        raise AssertionError('Thin drain control did not preserve the high output')
    findings['thin_drain'] = dict(diagnostic=findings['thin_drain'], observation=observation)

    switch = device_line(down.devices[0], contracts)
    illegal = replace_once(spice[down.name], switch, switch.replace('nf=1', 'nf=2'))
    deck, *_ = dc.operating_point(native, down, illegal,
                                  reference(spice[down.name], down)['devices'], contracts, 1)
    directory = native.work/'illegal-fingers'
    code, log = bench.execute(native.executables['ngspice'], directory, deck)
    diagnostic = 'zpdk45_refuse_thkox_nf'
    if code <= 0 or not re.search(r'\b' + diagnostic + r'\b', log) or (directory/'op.dat').exists():
        raise AssertionError(f'Illegal finger count did not trigger {diagnostic} before simulation')
    findings['finger_count'] = diagnostic

    bypass = replace(down, devices=(*inverter('BypassInput', 'A', 'SENSE', Bank.CORE),
                                    *inverter('BypassOutput', 'SENSE', 'Y', Bank.CORE)))
    buffer = render(bypass, contracts)
    diagnosis = expect_refusal(lambda: device_domains(buffer, down),
                                'MBypassInputN.G: A requires the core domain')
    observations = [dc.measure(native, f'core-bypass-{fraction:g}', down, buffer,
                               reference(buffer, down)['devices'], contracts, fraction) for fraction in (0, 1)]
    if not all(point['output_meets_limit'] for point in observations):
        raise AssertionError('Core buffer control did not preserve both logic values')
    errors = dc.point_errors('core-bypass-1', observations[-1])
    if not any(error.startswith('core-bypass-1.MBypassInputN: outside terminal limits ') for error in errors):
        raise AssertionError('Core buffer control did not trigger the input nMOS terminal limits')
    findings['core_buffer'] = dict(diagnostic=diagnosis, terminal_diagnostics=errors,
                                   observations=observations)

    swapped_gates = {'INPUT_BAR': 'INPUT_TRUE', 'INPUT_TRUE': 'INPUT_BAR'}
    inverted = replace(up, devices=tuple(
        replace(d, nets=(d.nets[0], swapped_gates[d.nets[1]], *d.nets[2:]))
        if d.model == 'nfet_thkox' else d for d in up.devices))
    wrong_output = render(inverted, contracts)
    devices = device_domains(wrong_output, up)
    findings['wrong_output'] = []
    for fraction in dc.FRACTIONS:
        label = f'wrong-output-{fraction:g}'
        point = dc.measure(native, label, up, wrong_output, devices, contracts, fraction)
        errors = dc.point_errors(label, point)
        if not any(error.endswith('misses the logic bound') for error in errors):
            raise AssertionError(f'{label}: exchanged pull-down gates did not trigger the output bound')
        findings['wrong_output'].append(dict(diagnostics=errors, observation=point))
    return findings


def run(out):
    native = Native(tempfile.mkdtemp(prefix='shifters-', dir=out))
    versions = native.preflight()
    install(native.pdk)
    (native.symbol_dir/'shifter_port.sym').write_text(label_symbol().replace('type=label', 'type=iopin'))
    contracts = all_contracts()
    fixture = native.generated/'directional-shifters.sch'
    fixture.write_text(schematic_fixture())
    check_pin_order(native.netlist_file(fixture, 'installed-symbols'))

    spice, observations, errors = {}, {}, []
    for name, circuit in CIRCUITS.items():
        spice[name] = views(native, circuit)
        devices = device_domains(spice[name], circuit)
        seeds = (0, BANKS[Bank.IO].nominal_supply_v) if name == 'IO_UP' else (None,)
        points = []
        for fraction in dc.FRACTIONS:
            for seed in seeds:
                label = f'{name}-{fraction:g}-{seed}'
                point = dc.measure(native, label, circuit, spice[name], devices, contracts, fraction, seed)
                points.append(point)
                errors.extend(dc.point_errors(label, point))
        observations[name] = points
    measurements = dict(points=observations, latch_contention=dc.latch_contention(
        native, CIRCUITS['IO_UP'], contracts))
    counts = dict(symbols_matched=len(CIRCUITS), cdl_references=len(CIRCUITS),
                  nominal_operating_points=sum(map(len, observations.values())))
    write_json(native.work/'measurements.json', measurements)
    measurements['controls'] = controls(native, fixture, spice, contracts)
    counts['controls_detected'] = len(measurements['controls'])
    write_json(native.work/'measurements.json', measurements)
    if errors:
        raise CheckFailure(errors, counts, versions, measurements=measurements)
    return versions, counts, measurements
