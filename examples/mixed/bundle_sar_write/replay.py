# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Simulate the extracted coupon using the installed predictive device libraries."""

from env.python_requirement import require_python

require_python()

import argparse
from hashlib import sha256
from itertools import product
import json
from pathlib import Path
import re
from statistics import median
import subprocess
import sys

MASKS = tuple(''.join(bits) for bits in product('01', repeat=3))
SWING, COMMON, FRAME = .44, .47, 22
# Fixture voltages, impedances, timing and bank size are project values.
MODELS = (('zpdk45_mc.lib', 'tt'), ('zpdk45_passive.lib', 'typ'))
STEP = .025
# Project relative tolerance for the excess step, allowing for omitted
# comparator-gate and reset junction capacitance on the floating nodes.
PREDICTION_REL_TOL = 0.20
NUMBER = r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?'
BOOTSTRAP = '''
.subckt bootstrap_drive vin track gate
Bboost drive 0 v=v(track)*(1+v(vin))
Rgatedrive drive gate 20
.ends bootstrap_drive
'''
BOOTSTRAP_ELEMENTS = {tuple(line.lower().split()) for line in BOOTSTRAP.splitlines()[2:4]}
BOOTSTRAP_HEADER = BOOTSTRAP.splitlines()[1].split()[1:]
CONTROL_COMMANDS = ('set', 'op', 'print', 'tran', 'ac', 'let', 'linearize', 'meas', 'quit')
SUBCIRCUIT_ELEMENTS = 'rcldmqjx'  # Passive, device and instance cards; no sources or coupled elements.
BRANCH_REFERENCE = re.compile(r'(?<!\w)(?:[vi]\s*\(|(?:time|temper|hertz)(?!\w))', re.I)
SAFE_DIRECTIVES = {
    '.model', '.subckt', '.ends', '.control', '.endc', '.end', '.param', '.options',
    '.temp', '.ic', '.nodeset', '.save', '.tran', '.op', '.ac', '.meas', '.global',
    '.if', '.endif',  # Installed model parameter guards.
}
BEHAVIORAL_BOUNDARIES = {
    'bootstrap_drive': 'Ideal sample-gate boost from the track phase and input, with a 20 ohm gate resistor.',
    'sar_control_logic': 'Independent voltage sources supply preset codes and clock phases.',
    'hold_and_bias': 'Ideal 150 fF comparator hold capacitor, 100 Gohm hold leak and 10 Gohm DAC node bias resistors.',
    'sources_and_returns': 'Ideal Vref, supply, common-mode and input sources, with an 8 ohm package '
                           'resistor and a 2 ohm Kelvin resistor.',
    'write_stimulus': 'One-way replay draws the simulated 64-cell equivalent SRAM supply current from the '
                      'converter Vref, injects 5% of the ground current into the substrate, and drives '
                      'the write wire with the simulated storage-node voltage change.',
    'substrate_and_guard': 'Drawn poly resistors represent the substrate and guard return. The guard-removal '
                           'response is dominated by deleting the 500 nm poly shunt resistor.',
    'noise_and_variation': 'Single typical corner, noiseless and zero mismatch. The 10 uV detection floor is '
                           'for noiseless simulation and is below the 349 uV rms kT/C noise estimate.',
    'charge_prediction': 'The checkout charge prediction omits comparator-gate and reset-switch junction '
                         'capacitance on the two floating nodes, accounting for about 8.0% nominal step '
                         'disagreement. The project requires the same sign and an error at most '
                         f'{PREDICTION_REL_TOL:.0%} of the absolute prediction.',
}


class BoundaryError(ValueError):
    """The netlist would exceed the declared idealized circuitry."""


def check_boundaries(deck):
    """Track SPICE scopes and check the elements in the declared boundaries."""
    if any(ord(c) < 32 and c not in '\n\t' for c in deck):
        raise BoundaryError('unsupported control character in netlist')
    active, seen, control, ended, boot = None, set(), False, False, []
    for raw in deck.split('\n')[1:]:  # SPICE title line
        line = raw.strip().lower()
        # ngspice executes *# lines as commands.
        if line.startswith(('+', '*#', '#')):
            raise BoundaryError('unsupported continuation or comment form')
        if not line or line.startswith('*'):
            continue
        tag, *words = line.split()
        if ended or (tag.startswith('.') and tag not in SAFE_DIRECTIVES):
            raise BoundaryError(f'unscanned netlist input {tag}')
        if tag == '.ends':
            if not active or words not in ([], [active]):
                raise BoundaryError('invalid subcircuit close')
            if active == 'bootstrap_drive' and sorted(boot) != sorted(BOOTSTRAP_ELEMENTS):
                raise BoundaryError('bootstrap_drive must contain each declared element exactly once')
            active = None
        elif active == 'bootstrap_drive':
            if (tag, *words) not in BOOTSTRAP_ELEMENTS:
                raise BoundaryError(f'unauthorized element {tag} in {active}')
            boot.append((tag, *words))
        elif active == 'sar_control_logic':
            if tag[0] != 'v' or BRANCH_REFERENCE.search(line):
                raise BoundaryError(f'unauthorized element {tag} in {active}')
        elif tag == '.subckt':
            if active or control or not words or words[0] in seen:
                raise BoundaryError('invalid subcircuit declaration')
            if BRANCH_REFERENCE.search(line.partition('=')[2]):
                raise BoundaryError(f'ideal element {tag} outside a declared boundary')
            if words[0] == 'bootstrap_drive' and words != BOOTSTRAP_HEADER:
                raise BoundaryError('bootstrap_drive must declare ports vin track gate in order')
            active = words[0]
            seen.add(active)
        elif tag == '.control':
            if active or control:
                raise BoundaryError('invalid control block')
            control = True
        elif tag == '.endc':
            if not control:
                raise BoundaryError('invalid control close')
            control = False
        elif tag == '.end':
            ended = True
        elif control:
            if tag not in CONTROL_COMMANDS or any(c in line for c in ';`$<>'):
                raise BoundaryError(f'unscanned simulator command {tag}')
        elif active:
            if (tag[0] != '.' and tag[0] not in SUBCIRCUIT_ELEMENTS) or BRANCH_REFERENCE.search(line):
                raise BoundaryError(f'ideal element {tag} inside subcircuit {active}')
        elif (tag[0] != '.' and tag[0] in 'asbegfhntwkopuy') or BRANCH_REFERENCE.search(line):
            raise BoundaryError(f'ideal element {tag} outside a declared boundary')
    if active or control or not ended:
        raise BoundaryError('incomplete netlist')


def libraries(directory):
    sections, names = [], {}
    for name, section in MODELS:
        path = directory/name
        data = path.read_bytes()
        names[name] = sha256(data).hexdigest()
        _, start, rest = data.decode('ascii').partition(f'.lib {section}\n')
        body, end, _ = rest.partition(f'.endl {section}\n')
        if not (start and end):
            raise ValueError(f'{path}: missing or incomplete SPICE library section {section}')
        # Model parameter continuations belong to the preceding card in this section.
        cards = []
        for line in map(str.strip, body.splitlines()):
            if not line or line.startswith('*'):
                continue
            if line.startswith('+'):
                if not cards:
                    raise ValueError(f'{path}: model continuation without a preceding card')
                cards[-1] += ' ' + line[1:].lstrip()
            else:
                cards.append(line)
        sections.extend(cards)
    return '\n'.join(sections), names


def spice(tool, lib, circuit, commands):
    deck = '\n'.join(('ZPDK45 extracted SAR write coupon', lib,
                      '.options method=gear reltol=1e-5 abstol=1e-13 chgtol=1e-17',
                      circuit, '.control', 'set klu', 'set numdgt=17', 'set measdgt=17',
                      'set width=180', *commands, 'quit', '.endc', '.end', ''))
    check_boundaries(deck)
    try:
        run = subprocess.run([tool, '-b', '-n'], input=deck, text=True, capture_output=True, timeout=180)
    except subprocess.TimeoutExpired as exc:
        raise ValueError('ngspice timed out while measuring the coupon') from exc
    if run.returncode or re.search(r'(?im)^\s*(error|fatal)\b|failed|timestep too small', run.stderr):
        raise ValueError(f'ngspice failed: {run.stderr.strip()[:500]}')
    return run.stdout


def pwl(name, positive, negative, points):
    return f'{name} {positive} {negative} PWL(' + ' '.join(
        f'{ns:.9g}n {value:.12g}' for ns, value in points) + ')'


def write_trace(tool, lib):
    """Measure a 64-cell equivalent 6T bank writing the opposite stored bit."""
    lines = ['Vpower dvdd 0 1', 'Vground dvss 0 0',
             pwl('Vbl', 'bl', 'dvss', [(0, 0), (11.4, 0), (11.5, 1)]),
             pwl('Vblb', 'blb', 'dvss', [(0, 1), (11.4, 1), (11.5, 0)]),
             pwl('Vwl', 'wl', 'dvss', [(0, 1), (3, 1), (3.1, 0), (11.8, 0),
                                       (11.9, 1), (15, 1), (15.1, 0)])]
    for node, opposite, bitline in (('q', 'qb', 'bl'), ('qb', 'q', 'blb')):
        lines += [f'Xn{node} {node} {opposite} dvss dvss nfet_core_x w=180n l=50n m=64',
                  f'Xp{node} {node} {opposite} dvdd dvdd pfet_core_x w=180n l=50n m=64',
                  f'Xa{node} {node} wl {bitline} dvss nfet_core_x w=90n l=50n m=64']
    vectors = 'i(vpower) i(vground) v(q)'
    stdout = spice(tool, lib, '\n'.join(lines),
                   [f'tran {STEP}n {FRAME}n 0 {STEP}n', 'linearize '+vectors, 'print time '+vectors])
    rows = [tuple(map(float, match)) for match in
            re.findall(rf'^\s*\d+\s+({NUMBER})\s+({NUMBER})\s+({NUMBER})\s+({NUMBER})\s*$', stdout, re.M)]
    if len(rows) < 800 or not (rows[200][3] < .1 and rows[-2][3] > .9):
        raise ValueError('6T bank did not complete the two writes')
    return [(t*1e9, -ip+rows[400][1], ig-rows[400][2], q-rows[400][3])
            for t, ip, ig, q in rows if t >= 10e-9]


def simulate(tool, lib, subckt, codes, *, mask='000', trace=(), diagonal=False, vin=None, aperture=13.8):
    """Step the applied code through real MOS drivers; sample before latch regeneration."""
    pins = subckt.splitlines()[0].split()[2:]
    phase = (('reset', 0, 4), ('track', .5, 10.7), ('track_late', .5, 12.2), ('eval', 14, 17))
    end = len(codes)*FRAME
    lines = [subckt, BOOTSTRAP, 'Xdie '+' '.join('0' if pin == 'vss' else pin for pin in pins)+' sar_cdac',
             'Xboot vin track gate bootstrap_drive', 'Xlate vin track_late gate_late bootstrap_drive',
             f'Vcm cm 0 {COMMON}', 'Vavdd avdd 0 1', f'Vref rail 0 {SWING}',
             'Rpkg rail ref 8', 'Rkel kelvin 0 2', 'Vwire wr 0 0',
             'Rdcf xdie.fine cm 10g', 'Rdcd xdie.dac cm 10g', 'Rh held 0 100g',
             'Ch held 0 150f']
    controls = ' '.join((*(node for node, _, _ in phase),
                        *(f'{side}{i}' for i in range(10) for side in ('hi', 'lo'))))
    lines += ['Xlogic '+controls+' sar_control_logic', '.subckt sar_control_logic '+controls]
    for node, start, stop in phase:
        lines.append(f'V{node} {node} 0 PULSE(0 1 {start}n .03n .03n {stop-start}n {FRAME}n)')
    for bit in range(10):
        for high, node in ((True, f'hi{bit}'), (False, f'lo{bit}')):
            points = [(0, int(not high))]
            for i, code in enumerate(codes):
                select = i*FRAME+4.5
                on = bool(code & (1 << bit))
                points += [(select, int(not high)), (select+.05, int(on == high)),
                           ((i+1)*FRAME-.2, int(on == high)), ((i+1)*FRAME-.1, int(not high))]
            lines.append(pwl('V'+node, node, '0', points))
    lines.append('.ends sar_control_logic')
    levels = vin if vin is not None else [COMMON + SWING*code/1024 for code in codes]
    lines.append(pwl('Vin', 'vin', '0', [(ns, value) for i, value in enumerate(levels)
                                        for ns in (i*FRAME, (i+1)*FRAME-.1)]))
    if trace:
        lines.remove('Vwire wr 0 0')
        drives = (('Ipkg', 'ref', '0', 0, 1.), ('Isub', '0', 'sub', 1, .05),
                  ('Vwire', 'wr', '0', 2, 1.), ('Ireturn', '0', 'wrret', 0, 1.))
        for tag, positive, negative, index, factor in drives:
            column = 2 if tag == 'Ireturn' else index+1
            points = [(0, 0), *((row[0], row[column]*factor if mask[index] == '1' else 0)
                               for row in trace)]
            lines.append(pwl(tag+'signal', positive, negative, points))
    commands = []
    if diagonal:
        lines.append('Iprobe 0 xdie.dac dc 0 ac 1')
        commands += ['op', 'let dc_v = v(xdie.dac)', 'print dc_v',
                     'ac lin 1 1meg 1meg', 'let cap_f = imag(1/v(xdie.dac))/(2*pi*1e6)', 'print cap_f']
    commands += [f'tran .05n {end}n 0 .1n', 'let decision = v(q)-v(qb)']
    for index in range(len(codes)):
        for tag, vector, ns in (('d', 'v(xdie.dac)', aperture), ('h', 'v(held)', aperture),
                                ('q', 'decision', 16.8)):
            commands.append(f'meas tran {tag}{index} find {vector} at={index*FRAME+ns}n')
        commands.append(f'print d{index} h{index} q{index}')
    out = spice(tool, lib, '\n'.join(lines), commands)
    numbers = {name: float(value) for name, value in
               re.findall(rf'^\s*((?:[dhq]\d+|dc_v|cap_f))\s*=\s*({NUMBER})', out, re.M)}
    try:
        return [tuple(numbers[f'{key}{i}'] for key in 'dhq') for i in range(len(codes))], (
            (numbers['dc_v'], numbers['cap_f']) if diagonal else None)
    except KeyError as exc:
        raise ValueError(f'ngspice output is missing the coupon measurement {exc.args[0]}') from exc


def periodic_step(samples):
    """Median carry step minus the mean of its adjacent unit steps, in V."""
    return median((c-b)-((b-a)+(d-c))/2 for a, b, c, d in zip(
        samples[0::4], samples[1::4], samples[2::4], samples[3::4], strict=True))


def step_agrees(predicted, simulated):
    return ((predicted == 0 or predicted * simulated > 0)
            and abs(simulated-predicted) <= PREDICTION_REL_TOL * abs(predicted))


def ramp_summary(metrics):
    return ('The latch resolves both polarities at a minimum sampled overdrive of '
            f'{1000*metrics["latch_min_input_overdrive_v"]:.0f} mV. '
            f'The ramp decreases at {metrics["decreasing_carry_count"]} of '
            f'{metrics["carry_count"]} 32-code carry boundaries.')


def simulate_ramp(tool, lib, subckt, codes):
    ramp, _ = simulate(tool, lib, subckt, codes)
    decisions, _ = simulate(tool, lib, subckt, [32, 32], vin=[.25, .85])
    samples = [row[0] for row in ramp]
    metrics = dict(measured_32_code_step_v=periodic_step(samples), carry_count=len(codes)//4,
                   decreasing_carry_count=sum(c < b for b, c in zip(samples[1::4], samples[2::4], strict=True)),
                   latch_min_input_overdrive_v=min(abs(held-dac) for dac, held, _ in decisions))
    return metrics, decisions[0][2] > .6 and decisions[1][2] < -.6


def masks(tool, lib, subckt, trace):
    aperture = max(trace, key=lambda row: abs(row[1])+abs(row[2]))[0]
    rows = {mask: simulate(tool, lib, subckt, [544], mask=mask, trace=trace, diagonal=True, aperture=aperture)
            for mask in MASKS}
    return ({mask: row[0][0][1] - row[0][0][0] for mask, row in rows.items()},
            {mask: row[1] for mask, row in rows.items()})

# Project detection floor for a repeatable change in the sampled differential.
DETECTION_V = 1e-5


def changed(measured, baseline):
    return max(abs(measured[mask]-baseline[mask]) for mask in MASKS) > DETECTION_V


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)+'\n'


def reject_constant(token):
    raise ValueError(f'non-standard JSON constant {token}')


def deck_from_fixture(cards, caps):
    stamps = [f'Cpex{i} {a} {b} {value:.17g}' for i, ((a, b), value) in enumerate(sorted(caps.items()))]
    return '\n'.join([*cards[:-1], *stamps, cards[-1]])


def replay_fixture(pdk, ngspice):
    if __package__:
        from .fixture import CASE, DIGEST
    else:
        from fixture import CASE, DIGEST

    data = json.loads(CASE, parse_constant=reject_constant)
    # Canonical encoding also rejects duplicate keys and numbers that overflow.
    if CASE != canonical(data) or sha256(CASE.encode()).hexdigest() != DIGEST:
        raise ValueError('extracted case digest mismatch')
    lib, hashes = libraries(pdk/'libs.tech/ngspice')
    if hashes != data['models_sha256']:
        raise ValueError('installed SPICE model digest mismatch')
    trace = write_trace(ngspice, lib)
    nominal = {(a, b): c for a, b, c in data['nominal']}
    caps = nominal.copy()
    baseline = data['reference_masks_v']
    for state, expected in (('nominal', 'PASS'), ('injected', 'FAIL'), ('repaired', 'PASS')):
        if state != 'nominal':
            for a, b, after in data['aggressor_delta']:
                key = (a, b)
                value = after if state == 'injected' else nominal.get(key)
                if value is None:
                    caps.pop(key)
                else:
                    caps[key] = value
        response, diagonal = masks(ngspice, lib, deck_from_fixture(data['cards'], caps), trace)
        dc, cap = zip(*diagonal.values())
        if min(cap) <= 0 or max(dc)-min(dc) > 1e-9 or (max(cap)-min(cap))/max(cap) > 1e-9:
            raise ValueError('mask diagonal invariance failed')
        verdict = 'FAIL' if changed(response, baseline) else 'PASS'
        result = dict(state=state, verdict=verdict, expected=expected, mask_differential_v=response,
                      summary=f'The simulated SRAM write response {"agrees with" if verdict == "PASS" else "differs from"} '
                              'the stored nominal mask baseline.',
                      behavioral_boundaries=BEHAVIORAL_BOUNDARIES)
        print(canonical(result), end='')
        if verdict != expected:
            return 1
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--pdk', type=Path, help='replay the bundle with the installed kit')
    mode.add_argument('--out', type=Path, help='extract and measure from a source checkout')
    mode.add_argument('--check-netlist', type=Path, help='check the SPICE behavioral boundaries')
    faults = parser.add_mutually_exclusive_group()
    faults.add_argument('--fault')
    faults.add_argument('--matrix', action='store_true')
    parser.add_argument('--ngspice')
    args = parser.parse_args(argv)
    if args.out is None and (args.fault is not None or args.matrix):
        parser.error('layout faults require --out')
    if args.pdk is None and args.ngspice is not None:
        parser.error('--ngspice requires --pdk')

    if args.check_netlist is not None:
        try:
            check_boundaries(args.check_netlist.read_text())
        except (OSError, ValueError) as error:
            print(error)
            return 2
        return 0
    if args.pdk is not None:
        try:
            return replay_fixture(args.pdk, 'ngspice' if args.ngspice is None else args.ngspice)
        except (OSError, ValueError, LookupError, ImportError, SyntaxError) as error:
            print(f'replay failed: {error}', file=sys.stderr)
            return 2

    checkout = (Path(__file__).resolve().parent/'../../..').resolve()
    if not (checkout/'checks/mixed/sar_write_card.py').is_file():
        parser.error('--out requires the source checkout')
    sys.path.insert(0, str(checkout))
    from checks.mixed.sar_write_card import FAULTS, generate_receipts

    if args.fault is not None and args.fault not in FAULTS:
        parser.error(f'unknown layout fault {args.fault!r} (choose from {", ".join(FAULTS)})')
    return generate_receipts(args.out, fault=args.fault, matrix=args.matrix)


if __name__ == '__main__':
    raise SystemExit(main())
