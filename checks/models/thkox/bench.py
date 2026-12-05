# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measure the installed four-terminal device on the frozen settled DC slices."""
from decimal import Decimal
import math
import subprocess

from checks.common import single_thread_env
from checks.mixed.execution import timed_run
from checks.models.grid.readers import convergence
from checks.models.thkox import criteria
from checks.models.junction.layout import measure as measure_junctions
from models.fit.thkox.library import LIBRARY

TERMINALS = 'dgsb'
CHARGES = ['q' + t for t in TERMINALS]
CAPACITANCES = ['c' + a + b for a in TERMINALS for b in TERMINALS] + ['capbd', 'capbs']
DYNAMIC = [f'@m.xdut.m1[{key}]' for key in CHARGES + CAPACITANCES]
VOLTAGES = [f'v({pin})' for pin in TERMINALS] + ['v(vddio)', 'v(celsius)']
BRANCHES = [f'i(v{pin})' for pin in TERMINALS]
GEOMETRY = ['w', 'l', 'nf', 'm', 'as', 'ad', 'ps', 'pd']
DECK_HANG_GUARD_S = 60


def sweeps(contract):
    bench = contract['bench']
    slices = bench['slices']
    gate, drain = map(criteria.number, (slices['output_VGS_V'], slices['transfer_VDS_V']))
    step = criteria.number(bench['sweep_step_magnitude_V']).copy_sign(gate)
    axis = [step * i for i in range(int(gate / step) + 1)]
    yield 'transfer', [f'dc vg 0 {gate} {step}'], [(g, drain) for g in axis]
    yield 'output', [f'alter vg {gate}', f'dc vd 0 {gate} {step}'], [(gate, d) for d in axis]
    for label, g in zip(('core', 'off'), slices['probe_VGS_V'], strict=True):
        d = slices['probe_VDS_V']
        yield label, [f'alter vd {d}', f'alter vg {g}', 'op'], [(criteria.number(g), criteria.number(d))]


def circuit(contract, width, length, libraries):
    return [*(f'.lib "{path}" tt' for path in libraries),
            f"Xdut d g s b {contract['spice_wrapper']} w={width}n l={length}n nf=1 m=1"]


def deck(contract, devices, oxide):
    bench = contract['bench']
    rail = '0' if contract['layout']['source_and_body_net'] == 'ground' else 'vddio'
    lines = ['Installed thick-oxide DC bench', *devices,
             '.options reltol=1e-7 abstol=1e-18 vntol=1e-9',
             f".temp {bench['temperature_C']}", 'Btemp celsius 0 v=temper',
             f"Vrail vddio 0 {bench['supply_V']}", f"Vd d {rail} {bench['slices']['transfer_VDS_V']}",
             f'Vg g {rail} 0', f'Vs s {rail} 0', f'Vb b {rail} 0',
             '.control', 'set wr_singlescale', 'set wr_vecnames', 'set numdgt=17',
             'save all ' + ' '.join(DYNAMIC)]
    vectors = ' '.join(VOLTAGES + BRANCHES + DYNAMIC)
    for label, commands, _ in sweeps(contract):
        lines.extend([*commands, f'wrdata {label}.dat {vectors}'])
    # Subtract at simulator precision before converting the SI thickness to nm.
    # This distinguishes a real model change from a decimal parser's SI roundoff.
    model = '@xdut:' + contract['spice_model']
    lines += [f"let dtox = {model}[toxe] - {oxide['value']}e-9",
              f"let deps = {model}[epsrox] - {oxide['condition']['EPSROX']}",
              'wrdata geometry.dat ' + ' '.join(f'@m.xdut.m1[{key}]' for key in GEOMETRY)
              + ' dtox deps', 'quit', '.endc', '.end']
    return '\n'.join(lines) + '\n'


def _require_unloaded_elements(text):
    """Check each element card in the kit's single-DUT unloaded fixture."""
    expected = {'xdut', 'vrail', 'btemp', *('v' + pin for pin in TERMINALS)}
    seen = set()
    # Skip the title, blank lines and comments in both parts of the deck.
    cards = (fields for line in text.splitlines()[1:]
             if (fields := line.split(maxsplit=1)) and not fields[0].startswith('*'))
    for card, *_ in cards:
        name = card.lower()
        if name == '.control':
            break
        if name in {'.lib', '.options', '.temp'}:
            continue
        if name not in expected:
            raise ValueError(f'unexpected unloaded bench element {card}')
        if name in seen:
            raise ValueError(f'duplicate unloaded bench element {card}')
        seen.add(name)
    if missing := expected - seen:
        raise ValueError(f'missing unloaded bench element(s): {", ".join(sorted(missing))}')

    for card, *arguments in cards:
        if card.lower() == '.endc':
            if arguments:
                raise ValueError(f'unexpected unloaded bench card {card}')
            break
    else:
        raise ValueError('missing unloaded bench .endc')

    ended = False
    for card, *arguments in cards:
        if ended or card.lower() != '.end' or arguments:
            raise ValueError(f'unexpected unloaded bench card {card}')
        ended = True
    if not ended:
        raise ValueError('missing unloaded bench .end')


def terminal_nets(text, contract):
    """Follow the four terminals in the actual deck through the zero-volt ammeters."""
    cards = {w[0].lower(): w for line in text.splitlines() if (w := line.split())}
    device = cards.get('xdut', [])
    if len(device) < 6 or device[5] != contract['spice_wrapper'] or 'mdut' in cards:
        raise ValueError('requires the guarded X device')
    if device[1:5] != list(TERMINALS):
        raise ValueError('expected the four ordered metered terminals')
    result = {}
    for pin in TERMINALS:
        meter = cards['v' + pin]
        if meter[1] != pin:
            raise ValueError('unexpected terminal voltage source')
        if pin in 'sb':
            if Decimal(meter[3]) != 0:
                raise ValueError('requires zero-volt source and body ammeters')
            net = {'0': 'ground', 'vddio': 'VDDIO'}.get(meter[2], meter[2])
        else:
            net = pin
        result[pin.upper()] = net
    return result


def execute(executable, directory, text):
    directory.mkdir()
    (directory / 'bench.cir').write_text(text)
    proc = timed_run([str(executable), '-n', '-Dno_spinit', '-b', 'bench.cir'],
                     directory/'ngspice.log', case=directory.name, mode='thick-oxide', tool='ngspice',
                     cwd=directory, capture_output=True, text=True, timeout=DECK_HANG_GUARD_S, env=single_thread_env())
    log = proc.stdout + proc.stderr
    (directory / 'ngspice.log').write_text(log)
    if proc.returncode < 0:
        raise subprocess.CalledProcessError(proc.returncode, proc.args, proc.stdout, proc.stderr)
    return proc.returncode, log


def data(directory, label, vectors, points):
    path = directory / (label + '.dat')
    if not path.exists():
        raise ValueError(f'{label}: missing observation')
    lines = path.read_text().splitlines()
    if not lines or lines[0].split()[1:] != vectors or len(lines) != points + 1:
        raise ValueError(f'{label}: missing points or vectors (expected {points} points)')
    for index, line in enumerate(lines[1:]):
        values = list(map(float, line.split()))
        if len(values) != len(vectors) + 1 or not all(map(math.isfinite, values)):
            raise ValueError(f'{label}[{index}]: missing or nonfinite observation')
        yield values[1:]


def operating_point(contract, nets, values):
    # The DC stepper accumulates binary increments. Keep 12 decimal places
    # on terminal voltages, well below the spacing of the requested samples.
    volts = {pin.upper(): Decimal(str(round(v, 12))) for pin, v in zip(TERMINALS, values[:4], strict=True)}
    supply, temperature = values[4:6]
    criteria.validate_bias(contract, nets, volts, supply=supply, temperature=temperature,
                           mode=contract['bench']['mode'])
    return volts['G'] - volts['S'], volts['D'] - volts['S']


def measure(executable, directory, contract, text, width, length, oxide):
    _require_unloaded_elements(text)
    nets = terminal_nets(text, contract)
    code, log = execute(executable, directory, text)
    analyses = [label for label, _, _ in sweeps(contract)] + ['geometry']
    present = [label for label in analyses if (directory / (label + '.dat')).is_file()]
    check = convergence(code, log, present, required=analyses)
    if check['verdict'] != 'PASS':
        raise ValueError(f'{directory.name}: ngspice failed or missing output, see ngspice.log')
    by_analysis, probes = {}, {}
    vectors = VOLTAGES + BRANCHES + DYNAMIC
    for label, _, points in sweeps(contract):
        observed = by_analysis[label] = {}
        for (gate, drain), values in zip(points, data(directory, label, vectors, len(points)), strict=True):
            try:
                actual = operating_point(contract, nets, values)
            except ValueError as exc:
                raise ValueError(f'{label} VGS={gate} VDS={drain}, measured D/G/S/B={values[:4]}: {exc}') from exc
            supply = values[4]
            if actual != (gate, drain):
                raise ValueError(f'{label}: expected {(gate, drain)}, measured {actual}')
            signed = {f'I{pin.upper()}_A': -amps for pin, amps in zip(TERMINALS, values[6:10], strict=True)}
            observed[float(gate), float(drain)] = signed['ID_A']
            if label in ('off', 'core'):
                probes[label] = dict(VGS_V=float(gate), VDS_V=float(drain), **signed)

    names = [f'@m.xdut.m1[{key}]' for key in GEOMETRY] + ['dtox', 'deps']
    values, = data(directory, 'geometry', names, 1)
    geometry = dict(zip(GEOMETRY, values[:len(GEOMETRY)], strict=True))
    expected = dict(w=width*1e-9, l=length*1e-9, nf=1, m=1)
    # Both single-finger junctions use the project's drawn diffusion geometry.
    totals = measure_junctions(contract['polarity'][0] + 'fet_core', width, 1, length=length)['totals']
    for pin, group in totals.items():
        expected['a' + pin.lower()] = group['area_um2'] * 1e-12
        expected['p' + pin.lower()] = (group['gate_um'] + group['isolation_um']) * 1e-6
    for k, wanted in expected.items():
        if not math.isclose(geometry[k], wanted, rel_tol=1e-12, abs_tol=0):
            raise ValueError(f'{k}: measured {geometry[k]}, expected {wanted}')
    settings = dict(supply_V=supply, TOXE_nm=Decimal(str(oxide['value'])) + Decimal(str(values[-2]))*10**9,
                    EPSROX=Decimal(str(oxide['condition']['EPSROX'])) + Decimal(str(values[-1])))
    transfer, output = by_analysis['transfer'], by_analysis['output']
    slices = contract['bench']['slices']
    shared = (float(slices['output_VGS_V']), float(slices['transfer_VDS_V']))
    endpoint = dict(VGS_V=shared[0], VDS_V=shared[1],
                    transfer_ID_A=transfer[shared], output_ID_A=output[shared])
    # The frozen coordinate-based criteria use the shared point only for the
    # transfer sweep. The output rows read other points from the output sweep.
    currents = output | transfer | by_analysis['core'] | by_analysis['off']
    return currents, settings, dict(geometry=geometry, probes=probes, sweep_endpoint=endpoint)


def libraries(libdir):
    return [libdir / name for name in ('zpdk45_mc.lib', 'zpdk45_hvt_x.lib', LIBRARY)]
