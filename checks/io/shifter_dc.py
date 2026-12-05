# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Settled nominal operating points and terminal checks for the shifter fixtures."""
from dataclasses import replace
from itertools import combinations

from checks.models.thkox import bench, criteria
from checks.models.thkox.loaded import difference
from generators.io.catalog import BANKS, CELLS, Bank
from generators.io.shifters import device_line, inverter

FRACTIONS = (0.0, 0.2, 0.8, 1.0)
VOL, VOH = 0.10, 0.90
CURRENTS = ('vcore', 'vio', 'vcore_return', 'vio_return', 'vin')
LIBRARIES = (('zpdk45_mc.lib', 'tt'), ('zpdk45_thkox.lib', 'tt'), ('zpdk45_passive.lib', 'typ'))


def check_domains(devices, domains):
    """Check the actual D/G/S/B bindings before using the model observations."""
    for device in devices:
        model = device['device']
        nets = device['terminals']
        name = device['name']
        if model == 'res_poly':
            for pin, net in nets.items():
                if domains.get(net) != Bank.CORE:
                    raise ValueError(f'{name}.{pin}: {net} requires the core domain')
            continue
        bank = {'nfet_core': Bank.CORE, 'pfet_core': Bank.CORE,
                'nfet_thkox': Bank.IO, 'pfet_thkox': Bank.IO}[model]
        ret, supply = BANKS[bank].rails
        rail = ret if model.startswith('n') else supply
        if nets['S'] != rail or nets['B'] != rail:
            raise ValueError(f'{name}: source and body must both connect to {rail}')
        if nets['D'] == nets['S']:
            raise ValueError(f'{name}.D: requires a separate drain net')
        for pin, net in nets.items():
            admitted = (Bank.CORE, Bank.IO) if model == 'nfet_thkox' and pin in 'DG' else (bank,)
            if domains.get(net) not in admitted:
                raise ValueError(f'{name}.{pin}: {net} requires the {bank.value} domain')


def terminal_report(device, volts, contracts):
    model = device['device']
    report = dict(model=model, terminals=device['terminals'], terminal_V=volts)
    if model == 'res_poly':
        report['pair_V'] = {'VAB': difference(volts['A'], volts['B'])}
        report['outside_bias'] = {}  # The resistor contract specifies geometry.
        return report

    pairs = {f'V{a}{b}': difference(volts[a], volts[b]) for a, b in combinations('DGSB', 2)}
    # Store the conventional gate-relative forms alongside the body differences.
    pairs['VGD'] = -pairs.pop('VDG')
    report['pair_V'] = pairs
    contract = contracts[model]
    bounds = contract.get('bench')
    if bounds:
        intervals = {key: bounds[key + '_V'] for key in ('VGS', 'VDS', 'VGD')}
        intervals.update(VGB=intervals['VGS'], VDB=intervals['VDS'], VSB=(0, 0))
        sign = 1 if model.startswith('n') else -1
        rail = 'ground' if sign == 1 else 'VDDIO'
        slice_nets = device['terminals'] | {'S': rail, 'B': rail}
        try:
            rounded = {pin: round(voltage, 12) for pin, voltage in volts.items()}
            criteria.validate_bias(contract, slice_nets, rounded, supply=bounds['supply_V'],
                                   temperature=bounds['temperature_C'], mode=bounds['mode'])
        except ValueError as exc:
            report['nominal_unloaded_slice'] = str(exc)
        else:
            report['nominal_unloaded_slice'] = 'matches a declared bias slice'
    else:
        span = BANKS[Bank.CORE].nominal_supply_v
        channel = (0, span) if model.startswith('n') else (-span, 0)
        intervals = dict(VGS=channel, VGB=channel, VDS=channel, VDB=channel,
                         VGD=(-span, span), VSB=(0, 0))
    report['bias_intervals_V'] = intervals
    report['outside_bias'] = {key: pairs[key] for key, (low, high) in intervals.items()
                              if not low <= pairs[key] <= high}
    return report


def point_errors(label, point):
    errors = []
    if not point['output_meets_limit']:
        errors.append(f"{label}: output {point['output_V']:.6g} V misses the logic bound")
    for device, report in point['devices'].items():
        if report['outside_bias']:
            errors.append(f"{label}.{device}: outside terminal limits {report['outside_bias']}")
    return errors


def fixture(circuit, contracts):
    source, target = CELLS[circuit.name].banks
    load = inverter('Load', 'Y', 'LOAD_Y', target)
    devices = [dict(name=d.name, device=d.model, terminals=dict(zip('DGSB', d.nets, strict=True)))
               for d in load]
    check_domains(devices, circuit.domains | {'LOAD_Y': target})
    return source, target, [device_line(d, contracts) for d in load], devices


def operating_point(native, circuit, text, devices, contracts, fraction, seed=None):
    source, target, load_lines, load = fixture(circuit, contracts)
    core, io = (BANKS[bank].nominal_supply_v for bank in (Bank.CORE, Bank.IO))
    drive_return, _ = BANKS[source].rails
    drive = fraction * BANKS[source].nominal_supply_v
    supply = BANKS[target].nominal_supply_v
    pins = CELLS[circuit.name].pin_order
    # Formal interface nodes keep their names in the fixture. Internal nets
    # are read inside the actual X instance, so they stay electrically private.
    def vector(net, internal):
        return f'v(xdut.{net.lower()})' if internal and net not in pins else f'v({net.lower()})'

    bindings = [(device, {pin: vector(net, internal) for pin, net in device['terminals'].items()})
                for group, internal in ((devices, True), (load, False)) for device in group]
    voltages = dict.fromkeys((*(vector(pin, False) for pin in pins),
                              *(v for _, nets in bindings for v in nets.values())))
    vectors = [*voltages, *(f'i({name})' for name in CURRENTS)]
    lines = ['Shifter nominal settled DC',
             *(f'.lib "{native.library_dir / name}" {section}' for name, section in LIBRARIES),
             text, f'Xdut {" ".join(pins)} {circuit.name}', *load_lines,
             f'Vcore VDDC VSSC {core:g}', f'Vio VDDIO VSSIO {io:g}',
             'Vcore_return VSSC 0 0', 'Vio_return VSSIO 0 0', f'Vin A {drive_return} {drive:g}',
             '.temp 27', '.options reltol=1e-7 abstol=1e-18 vntol=1e-9']
    if seed is not None:
        lines.append(f'.nodeset v(y)={seed:g} v(xdut.latch_bar)={io - seed:g}')
    lines.extend(('.control', 'set wr_singlescale', 'set wr_vecnames', 'set numdgt=17', 'op',
                  'wrdata op.dat ' + ' '.join(vectors), 'quit', '.endc', '.end', ''))
    return '\n'.join(lines), vectors, bindings, supply


def measure(native, label, circuit, text, devices, contracts, fraction, seed=None):
    deck, vectors, bindings, supply = operating_point(native, circuit, text, devices,
                                                       contracts, fraction, seed)
    directory = native.work / label
    code, log = bench.execute(native.executables['ngspice'], directory, deck)
    if bench.convergence(code, log, ['op'], required=['op'])['verdict'] != 'PASS':
        raise AssertionError(f'{label}: no settled DC solution')
    values, = bench.data(directory, 'op', vectors, 1)
    point = dict(zip(vectors, values, strict=True))
    output = point['v(y)']
    threshold = supply * (VOL if fraction <= 0.2 else VOH)
    correct = output <= threshold if fraction <= 0.2 else output >= threshold
    return dict(input_fraction=fraction, input_V=point['v(a)'], output_V=output,
                output_limit_V=threshold, output_meets_limit=correct, solver_seed_Y_V=seed,
                rail_V={rail: point[f'v({rail.lower()})'] for rail in CELLS[circuit.name].pin_order[:4]},
                branch_A={branch: point[f'i({branch})'] for branch in CURRENTS},
                devices={device['name']: terminal_report(
                    device, {pin: point[v] for pin, v in pins.items()}, contracts)
                    for device, pins in bindings})


def latch_contention(native, circuit, contracts):
    """Compare one branch's full-on currents at the nMOS transfer drain bias."""
    devices = []
    for device in circuit.devices:
        if device.nets[0] == 'Y':
            drain, gate = ('pd', 'VSSIO') if device.model.startswith('p') else ('nd', 'ng')
            devices.append(device_line(replace(device, nets=(drain, gate, *device.nets[2:])), contracts))
    n_bench = contracts['nfet_thkox']['bench']
    core = BANKS[Bank.CORE].nominal_supply_v
    supply = n_bench['supply_V']
    drain = n_bench['slices']['transfer_VDS_V']
    vectors = ['i(vnd)', 'i(vpd)']
    deck = '\n'.join((
        'Latch branch current comparison',
        f'.lib "{native.library_dir / "zpdk45_thkox.lib"}" tt', *devices,
        f'Vio VDDIO VSSIO {supply}', 'Vio_return VSSIO 0 0', f'Vng ng VSSIO {core}',
        f'Vnd nd VSSIO {drain}', f'Vpd pd VSSIO {drain}',
        f".temp {n_bench['temperature_C']}",
        '.control', 'set wr_singlescale', 'set wr_vecnames', 'set numdgt=17', 'op',
        'wrdata op.dat ' + ' '.join(vectors), 'quit', '.endc', '.end', '',
    ))
    directory = native.work/'latch-branch-currents'
    code, log = bench.execute(native.executables['ngspice'], directory, deck)
    if bench.convergence(code, log, ['op'], required=['op'])['verdict'] != 'PASS':
        raise AssertionError('Latch branch current comparison did not converge')
    (pull_down, pull_up), = bench.data(directory, 'op', vectors, 1)
    if not pull_down < 0 < pull_up:
        raise AssertionError('Latch branch currents have unexpected signs')
    return dict(drain_V=drain, n_gate_V=core, p_gate_V=0, pull_down_A=-pull_down,
                pull_up_A=pull_up, strength_ratio=-pull_down/pull_up)
