# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measure the F0 counterfactual die and seal its predictive receipts."""
from env.python_requirement import require_python

require_python()

import argparse
from contextlib import contextmanager, suppress
from fractions import Fraction
from hashlib import sha256
from itertools import product
import json
from math import factorial, fsum, isclose
import os
from pathlib import Path
import random
import re
import stat
import subprocess
import sys
import tempfile
from time import monotonic

from checks.common import BUILD, ROOT, guarded_spice_command, single_thread_env
from env.check_tools import guarded_run
from env.lock import load_lock
from generators.klayout.manifest import executable
from models.fit import assume

CORNERS = ('tt', 'ss', 'ff', 'sf', 'fs', 'ff_125c')
SCHEDULES = ('active', 'quiet_schedule')
SAMPLE_NS = {'active': 18.02, 'quiet_schedule': 14.02}
STEP_NS = .005
TRACK_NS = {'active': 16.25, 'quiet_schedule': 12.25}
CLOCK_BANKS = 8
CLOCK_COPIES = 60
SRAM_BANKS = 4
SRAM_GROUPS = 2
SRAM_COPIES = 64
SAMPLING_COPIES = 6
PATHWAYS = 'PSW'
MASKS = tuple(''.join(bits) for bits in product('01', repeat=3))
CDAC_BITS = 4
CDAC_REFERENCE_SWING_V = .5
MOM_SHIELD_FRACTION = .01
LSB_V = CDAC_REFERENCE_SWING_V / (1 << CDAC_BITS)
LIMITS = {'diagonal_dc_v': 1e-9, 'diagonal_relative_self_cap': 1e-9,
          'shapley_residual_v': 1e-12, 'hold_error_lsb': .002,
          'quiet_recovery_ratio_min_exclusive': 0.0}
NGSPICE_VERSION = '44.2'
RECEIPT_SCHEMA_VERSION = 2
DOCUMENTS = ('causal_receipt.json', 'assumption_sensitivity.json', 'ecf_and_limits.json',
             'parasitic_ownership_ledger.json')
SEAL = 'sha256.json'
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

# Project values for the on-die decoupling branch and wire coupling band.
DECAP_F = 50e-12
DECAP_ESR_OHM = 1.5
F0_PROFILE = {'parameters': {
    'wire_coupling_f': {'low': .20e-15, 'nominal': .30e-15, 'high': .45e-15},
}}


class ParasiticOwnershipLedger:
    """Track physical edges by identity across the subcircuits that stamp them."""

    def __init__(self):
        self.edges = {}

    def add(self, name, owner, terminals, value):
        key = name.lower()
        if key in self.edges:
            raise ValueError(f'Double-counted parasitic edge {name}')
        self.edges[key] = {'owner': owner, 'terminals': list(terminals), 'value_si': value}
        first, second = terminals
        return f'{name} {first} {second} {value:.17g}'

    def report(self):
        return {'double_counted_edges': 0, 'edges': self.edges}


def shapley(values):
    """Return exact three-player Shapley values and their conservation residual."""
    if not isinstance(values, dict) or values.keys() != set(MASKS) or not all(map(assume.finite_number, values.values())):
        raise ValueError('Expected one finite metric for each of the eight masks')
    # Check conservation before rounding the shares for the JSON report.
    exact = {mask: Fraction(value) for mask, value in values.items()}
    count = len(PATHWAYS)
    attribution = {}
    for index, pathway in enumerate(PATHWAYS):
        contributions = []
        for mask in MASKS:
            if mask[index] == '0':
                with_path = mask[:index] + '1' + mask[index+1:]
                others = mask.count('1')
                weight = Fraction(factorial(others)*factorial(count-others-1), factorial(count))
                contributions.append(weight*(exact[with_path] - exact[mask]))
        attribution[pathway] = sum(contributions)
    endpoint = exact['111'] - exact['000']
    residual = abs(sum(attribution.values()) - endpoint)
    rounded = {path: float(value) for path, value in attribution.items()}
    if residual or abs(fsum(rounded.values()) - float(endpoint)) > LIMITS['shapley_residual_v']:
        raise ValueError('Shapley conservation failed')
    return rounded, float(residual)


def validate_diagonals(rows):
    """Check native F0 diagonals and the DC/capacitance-only SAR write diagonals."""
    if rows.keys() != set(MASKS):
        raise ValueError('Expected a measured diagonal for every mask')
    dc_values, capacitances, *conductance_columns = zip(*rows.values(), strict=True)
    for mask, (dc, capacitance, *_) in rows.items():
        if not assume.finite_number(dc) or not assume.finite_number(capacitance) or capacitance <= 0:
            raise ValueError(f'Invalid diagonal on mask {mask}')
    dc_delta = max(dc_values) - min(dc_values)
    cap_delta = (max(capacitances) - min(capacitances))/rows['111'][1]
    relative_limit = LIMITS['diagonal_relative_self_cap']
    if dc_delta > LIMITS['diagonal_dc_v'] or cap_delta > relative_limit:
        raise ValueError('Mask diagonal invariance failed')
    summary = {'max_dc_delta_v': dc_delta, 'max_relative_self_cap_delta': cap_delta,
               'masks': {mask: {'dc_v': dc, 'self_cap_f': cap} for mask, (dc, cap, *_) in rows.items()}}
    if conductance_columns:
        conductances, = conductance_columns
        if any(not assume.finite_number(g) or g <= 0 for g in conductances):
            raise ValueError('Mask diagonal invariance failed')
        conductance_delta = (max(conductances) - min(conductances))/rows['111'][2]
        if conductance_delta > relative_limit:
            raise ValueError('Mask diagonal invariance failed')
        summary['max_relative_conductance_delta'] = conductance_delta
        for mask, g in zip(rows, conductances, strict=True):
            summary['masks'][mask]['self_conductance_s'] = g
    return summary


def validate_guard(guarded, unguarded):
    if abs(unguarded['S']) <= abs(guarded['S']):
        raise ValueError('Removing the substrate guard failed to increase substrate coupling')
    if any(abs(unguarded[path] - guarded[path]) > LIMITS['shapley_residual_v'] for path in 'PW'):
        raise ValueError('Removing the substrate guard changed another pathway')


def model_for(corner):
    section = 'ff' if corner == 'ff_125c' else corner
    name = 'zpdk45.lib' if section == 'tt' else 'zpdk45_corner.lib'
    return ROOT/'models/lib'/name, section, 125 if corner == 'ff_125c' else 27


def mos(section, name, kind, nodes, width_nm, copies=1):
    if section == 'tt':
        model = f'{kind}fet_core'
        prefix = 'M'
    else:
        model = f'{kind}fet_core_x'
        prefix = 'X'
    return f'{prefix}{name} {nodes} {model} w={width_nm}n l=50n m={copies}'


def pwl(name, points, reference='0'):
    times_and_values = ' '.join(f'{ns:.9g}n {value:.9g}' for ns, value in points)
    return f'V{name} {name} {reference} PWL({times_and_values})'


def front_end(section, code, vin):
    # The precharged flying capacitor lifts the sampling nMOS gate with Vin.
    # The hold capacitor, switch sizes and MOM capacitances are project values.
    lines = [
        pwl('vin', [(0, vin), (6.55, vin), (6.7, vin+.02), (8.3, vin+.02),
                    (8.5, vin), (16.55, vin), (16.7, vin+.02)]),
        'Vtrack track 0 PULSE(0 1 .15n 20p 20p 6.26n 10n)',
        f'.ic v(held)={vin-.001:.17g}',
        'Rcdac_init cdac cm 100g',
        'Rgate_leak gate 0 100g',
        'Bholdclk holdclk 0 v=1-v(track)',
        'Vavdd avdd 0 1',
        'Xcharge boot_top avdd holdclk 0 f0switch',
        'Xground boot_bottom 0 holdclk 0 f0switch',
        'Xlift boot_bottom vin track 0 f0switch',
        'Xgate boot_top gate track 0 f0switch',
        'Xoff gate 0 holdclk 0 f0switch',
        'Cbootstrap boot_top boot_bottom 500f',
        'Rbootstrap boot_top boot_bottom 1t',
        mos(section, 'sampling', 'n', 'held gate vin 0', 360, SAMPLING_COPIES),
        'Chold held 0 8p',
        # A project-value capacitor from the rising hold clock offsets
        # feedthrough from the falling sampling gate.
        'Cfeedthrough_comp held holdclk 0.8f',
        # Nonoverlapping, finite-slew bootstrap switches.
        '.subckt f0switch p n ctl ref',
        'Gswitch p n value={v(p,n)*(1e-14+2*max(0,(v(ctl,ref)-0.65)/0.35)^2)}',
        '.ends f0switch',
        # The shield is a third terminal with plate-to-shield capacitance.
        '.subckt mom top bottom shield c=5f',
        'Cplates top bottom {c}',
        f'Ctop top shield {{c*{MOM_SHIELD_FRACTION}}}',
        f'Cbottom bottom shield {{c*{MOM_SHIELD_FRACTION}}}',
        '.ends mom',
        'Vcm cm 0 0.25',
        'Xreset cdac cm track 0 f0switch',
        'Xdummy cdac 0 0 mom',
    ]
    for bit in range(CDAC_BITS):
        voltage = CDAC_REFERENCE_SWING_V if code & (1 << bit) else 0.
        lines.extend([
            f'Vdac{bit} bit{bit} 0 PULSE(0 {voltage} 6.65n 10p 10p 3.32n 10n)',
            f'Xbit{bit} cdac bit{bit} 0 mom c={5*(1 << bit)}f',
        ])
    return lines


def aggressor(section, seed):
    # Each m represents identical devices sharing the same drive and state.
    # Eight buffered clock cohorts and four independently written 6T SRAM cohorts.
    jitter = random.Random(seed).uniform(-.006, .006)
    lines = ['Vdig vdd digv 0', 'Vdig_supply vdd 0 1', 'Vret digg 0 0']
    for bank in range(CLOCK_BANKS):
        offset = bank*.012 + jitter
        points = [(0, 0)]
        for start in (6.9, 17.97):
            t = start + offset
            points.extend([(t, 0), (t+.014, 1), (t+.18, 1), (t+.196, 0)])
        lines.append(pwl(f'clk{bank}', points, 'digg'))
        for stage, gate in enumerate((f'clk{bank}', f'dig{bank}_0')):
            drain = f'dig{bank}_{stage}'
            lines.extend([
                mos(section, f'dn{bank}_{stage}', 'n', f'{drain} {gate} digg digg', 180, CLOCK_COPIES),
                mos(section, f'dp{bank}_{stage}', 'p', f'{drain} {gate} digv digv', 360, CLOCK_COPIES),
                f'Cload{bank}_{stage} {drain} digg 120f',
            ])
    for bank in range(SRAM_BANKS):
        q, qb, bl, blb, wl = (f'{stem}{bank}' for stem in ('q', 'qb', 'bl', 'blb', 'wl'))
        bit = (seed + bank) % 2
        for line, value in ((bl, bit), (blb, 1-bit)):
            # digv is held at 1 V. Shifting the levels preserves the BL/BLB
            # waveforms and charges their supply current to Vdig.
            lines.append(pwl(line, [(0, value-1), (.55, value-1), (.57, 0)], 'digv'))
        lines.append(pwl(wl, [(0, 1), (.4, 1), (.42, 0), (6.87, 0), (6.89, 1),
                              (7.05, 1), (7.07, 0), (17.94, 0), (17.96, 1),
                              (18.12, 1), (18.14, 0)], 'digg'))
        for suffix, node, other, bitline in (('q', q, qb, bl), ('qb', qb, q, blb)):
            for group in range(SRAM_GROUPS):
                copies = f'{bank}{suffix}{group}'
                lines.extend([
                    mos(section, f'sn{copies}', 'n', f'{node} {other} digg digg', 180, SRAM_COPIES),
                    mos(section, f'sp{copies}', 'p', f'{node} {other} digv digv', 180, SRAM_COPIES),
                    mos(section, f'sa{copies}', 'n', f'{node} {wl} {bitline} digg', 90, SRAM_COPIES),
                ])
    return lines


def transfer(tag, profile, ledger, guard):
    """Replay live aggressor currents into one-way package and substrate models."""
    stamp = ledger.add
    lines = [
        # Positive load current sinks into the replay network: pkg is
        # V(local_vdd) - 1 V = -Z*I(Vdig), negative during droop.
        f'Fpkg{tag} pkg{tag} 0 Vdig 1',
        stamp(f'Rpkg{tag}', 'package', (f'pkg{tag}', f'ind{tag}'), profile['package_r_ohm']),
        stamp(f'Lpkg{tag}', 'package', (f'ind{tag}', '0'), profile['package_l_h']),
        stamp(f'Cpkg{tag}', 'package', (f'pkg{tag}', '0'), profile['package_c_f']),
        stamp(f'Rdecap{tag}', 'on_die_decap', (f'pkg{tag}', f'decap{tag}'), DECAP_ESR_OHM),
        stamp(f'Cdecap{tag}', 'on_die_decap', (f'decap{tag}', '0'), DECAP_F),
        f'Fsub{tag} 0 sub{tag} Vret 0.05',
        stamp(f'Rsub{tag}', 'substrate', (f'sub{tag}', '0'), profile['substrate_r_ohm']),
        stamp(f'Csub{tag}', 'substrate', (f'sub{tag}', '0'), 200e-15),
    ]
    if guard:
        lines.append(stamp(f'Rguard{tag}', 'guard_ring', (f'sub{tag}', '0'), 2.0))
    return lines


def victim(tag, mask, transfer_tag, profile, ledger):
    # Switch the far-plate drive between a buffered source and AC ground.
    # The victim sees the same shunt conductance and capacitance in every mask.
    node = f'victim{tag}'
    stamp = ledger.add
    lines = [stamp(f'Rvictim{tag}', 'victim', (node, '0'), 2e3),
             stamp(f'Cvictim{tag}', 'victim', (node, '0'), 40e-15)]
    for name, bit, source, cap in zip(
            PATHWAYS, mask, (f'pkg{transfer_tag}', f'sub{transfer_tag}', 'dig0_1'),
            (3e-15, 3e-15, profile['wire_coupling_f']), strict=True):
        plate = f'plate{name}{tag}'
        lines.extend([
            f'E{name}{tag} {plate} 0 {source if bit == "1" else "0"} 0 1',
            stamp(f'C{name}{tag}', name, (node, plate), cap),
        ])
    return lines


def comparator(section, tag):
    return [
        # The buffer prevents reverse charge sharing with the floating CDAC.
        f'Ebuf{tag} dac{tag} 0 cdac 0 1',
        f'Ecmp{tag} plus{tag} held victim{tag} 0 1',
        mos(section, f'cmp1{tag}', 'n', f'mirror{tag} plus{tag} tail{tag} 0', 360),
        mos(section, f'cmp2{tag}', 'n', f'out{tag} dac{tag} tail{tag} 0', 360),
        mos(section, f'cmp3{tag}', 'p', f'mirror{tag} mirror{tag} avdd avdd', 360),
        mos(section, f'cmp4{tag}', 'p', f'out{tag} mirror{tag} avdd avdd', 360),
        mos(section, f'cmp5{tag}', 'n', f'tail{tag} bias 0 0', 180),
        f'Ccmp{tag} out{tag} 0 2f',
    ]


def write_deck(work, corner, seed, bands, *, guard=True, broken_mask=False, masks=MASKS):
    if not masks or len(set(masks)) != len(masks) or set(masks) - set(MASKS):
        raise ValueError('Expected a nonempty selection of distinct F0 masks')
    if broken_mask and '000' not in masks:
        raise ValueError('The diagonal negative control requires mask 000')
    model, section, temperature = model_for(corner)
    model_bytes = model.read_bytes()
    # Copy the exact model bytes into the work directory so ngspice reads the
    # bytes bound by the fingerprint. This also keeps paths out of the deck.
    (work/model.name).write_bytes(model_bytes)
    code = random.Random(seed).randint(4, 11)
    vin = .25 + LSB_V*code/(1 + MOM_SHIELD_FRACTION) + (.025 if seed % 2 else -.025)
    lines = ['ZPDK45 predictive F0 counterfactual die', f'.lib "{model.name}" {section}',
             f'.temp {temperature}', '.options method=gear reltol=1e-5 abstol=1e-12 vntol=1e-7',
             *front_end(section, code, vin), *aggressor(section, seed),
             'Vbias bias 0 .50', 'Vbias_n bias_n 0 .65', 'Vbias_p bias_p 0 .35',
             'Vmonn monn 0 .50', 'Vmonp monp avdd -.50',
             mos(section, 'monn', 'n', 'monn bias_n 0 0', 180),
             mos(section, 'monp', 'p', 'monp bias_p avdd avdd', 180)]
    ledger = ParasiticOwnershipLedger()
    nominal = {name: band['nominal'] for name, band in bands.items()}
    lines += transfer('nom', nominal, ledger, guard)
    for mask in masks:
        lines += victim(mask, mask, 'nom', nominal, ledger) + comparator(section, mask)
        lines.append(f'Iac{mask} 0 victim{mask} dc 0 ac 1')
    if broken_mask:
        lines.append('Ibroken 0 victim000 dc 1u')
    # Guard controls share the transient grid and aggressor with the primary
    # masks so path comparisons can use a tight numerical tolerance.
    control_tags = ()
    if guard:
        lines += transfer('control', nominal, ledger, guard=False)
        control_tags = tuple(f'g{mask}' for mask in MASKS)
        for tag, mask in zip(control_tags, MASKS, strict=True):
            lines += victim(tag, mask, 'control', nominal, ledger)
    points = list(assume.factorial_points(bands))
    for index, (_, point) in enumerate(points):
        tag = f'a{index}'
        lines += transfer(tag, point, ledger, guard) + victim(tag, '111', tag, point, ledger)
    vectors = [f'v(victim{tag})' for tag in (*masks, *(f'a{i}' for i in range(len(points))),
                                           *control_tags)]
    lines += ['.control', 'set klu', 'set numdgt=17', 'set wr_singlescale', 'op',
              'wrdata dc.dat ' + ' '.join(vectors[:len(masks)]) + ' i(vmonn) i(vmonp)',
              'ac lin 1 1meg 1meg']
    for mask in masks:
        lines.append(f'let cap{mask} = imag(1/v(victim{mask}))/(2*pi*1e6)')
        lines.append(f'let g{mask} = real(1/v(victim{mask}))')
    lines += ['wrdata ac.dat ' + ' '.join(f'{kind}{mask}' for kind in ('cap', 'g') for mask in masks),
              f'tran {STEP_NS}n 18.2n 0 {STEP_NS}n']
    lines.extend(f'let sram{i} = v(q{i})-v(qb{i})' for i in range(SRAM_BANKS))
    lines.append('let track_vgs = v(gate)-v(vin)')
    variables = [*vectors, 'v(held)', 'v(cdac)', *(f'v(out{mask})' for mask in masks),
                 *(f'sram{i}' for i in range(SRAM_BANKS))]
    lines.append('linearize ' + ' '.join([*variables, 'track_vgs']))

    for schedule, ns in SAMPLE_NS.items():
        sample_index = round(ns/STEP_NS)
        names = [f'm{i}' for i in range(len(variables))]
        lines.extend(f'let {name} = {var}[{sample_index}]'
                     for name, var in zip(names, variables, strict=True))
        lines.append(f'let sample_time = time[{sample_index}]')
        lines.append(f'let boot_vgs = track_vgs[{round(TRACK_NS[schedule]/STEP_NS)}]')
        lines.extend(['setscale sample_time', f'wrdata {schedule}.dat boot_vgs ' + ' '.join(names)])
    lines += ['quit', '.endc', '.end']
    deck = ('\n'.join(lines)+'\n').encode('ascii')
    (work/'f0.cir').write_bytes(deck)
    modeled_transistors = (CLOCK_BANKS*4*CLOCK_COPIES + SRAM_BANKS*6*SRAM_COPIES*SRAM_GROUPS
                           + SAMPLING_COPIES + len(masks)*5)
    return ledger.report(), points, {
        'model': model.name, 'model_sha256': sha256(model_bytes).hexdigest(),
        'deck_sha256': sha256(deck).hexdigest(), 'section': section, 'temperature_c': temperature,
        'supply_v': 1., 'cdac_code': code, 'input_v': vin, 'modeled_transistors': modeled_transistors,
        'cdac_bits': CDAC_BITS, 'cdac_reference_swing_v': CDAC_REFERENCE_SWING_V, 'cdac_lsb_v': LSB_V,
    }


def spice_version(tool):
    pin = next(row['version'] for row in load_lock() if row['name'] == 'ngspice')
    result = guarded_run([tool, '--version'], operation='ngspice version', timeout=5,
                         capture_output=True, text=True, env=single_thread_env())
    match = re.search(r'\bngspice-([\d.]+)\b', result.stdout + result.stderr)
    if not match or match[1] != pin or pin != NGSPICE_VERSION:
        raise ValueError(f'F0 requires pinned ngspice-{NGSPICE_VERSION}')
    return pin


def read_vector(work, name, count, *, include_scale=False):
    values = tuple(map(float, (work/f'{name}.dat').read_text(encoding='ascii').split()))
    if len(values) != count + 1:
        raise ValueError(f'Unexpected vector size for {name}')
    if not all(map(assume.finite_number, values)):
        raise ValueError(f'Nonfinite ngspice vector for {name}')
    return values if include_scale else values[1:]


def run_die(corner, seed, aggressor_mode, *, profile=None, guard=True, broken_mask=False):
    """Run paired schedules on all eight masks and the full assumption factorial."""
    if corner not in CORNERS or aggressor_mode not in SCHEDULES or type(seed) is not int:
        raise ValueError('Invalid F0 corner, seed or aggressor schedule')
    start = monotonic()
    digests = {}
    bands = assume.load_profile(F0_PROFILE, tech=ROOT/'tech', profile=profile, source_digests=digests)
    if bands.keys() != {'package_r_ohm', 'package_l_h', 'package_c_f', 'substrate_r_ohm', 'wire_coupling_f'}:
        raise ValueError('F0 requires the package RLC, substrate R and wire C bands')
    tool = executable('ngspice')
    version = spice_version(tool)
    raw = BUILD/'counterfactual-f0'
    raw.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix='run-', dir=raw))
    ownership, points, config = write_deck(work, corner, seed, bands, guard=guard,
                                           broken_mask=broken_mask)
    config.update(on_die_decap_f=DECAP_F, on_die_decap_esr_ohm=DECAP_ESR_OHM)
    if profile is None:
        config.update(package_profile='nominal', substrate_tap='pwell',
                      package_json_sha256=digests['package'], substrate_json_sha256=digests['substrate'])
    else:
        config['explicit_profile_sha256'] = _digest(profile)
    result = guarded_spice_command([tool, '-n', '-b', 'f0.cir'], work/'ngspice.log',
                                   timeout=60, cwd=work)
    if re.search(r'(?im)^\s*(?:error[: ]|fatal error|doanalyses:|warning:.*(?:failed|singular))',
                 result.stdout + result.stderr):
        raise ValueError(f'F0 simulation error in {work.relative_to(ROOT)}/ngspice.log')
    *dc, monitor_n, monitor_p = read_vector(work, 'dc', len(MASKS) + 2)
    ac = read_vector(work, 'ac', 2 * len(MASKS))
    caps, conductances = ac[:len(MASKS)], ac[len(MASKS):]
    diagonals = validate_diagonals(dict(zip(MASKS, zip(dc, caps, conductances, strict=True), strict=True)))

    runs, endpoint_metrics, hold_errors = {}, {}, {}
    endpoint_end = len(MASKS) + len(points)
    control_end = endpoint_end + (len(MASKS) if guard else 0)
    for schedule in SCHEDULES:
        sample_time, boot_vgs, *values = read_vector(
            work, schedule, 1 + control_end + 2 + len(MASKS) + SRAM_BANKS, include_scale=True)
        if not isclose(sample_time, SAMPLE_NS[schedule]*1e-9, abs_tol=1e-18):
            raise ValueError(f'Incorrect F0 sample time for {schedule}')
        metrics = dict(zip(MASKS, values[:len(MASKS)], strict=True))
        phi, residual = shapley(metrics)
        if guard and schedule == 'active':
            control_phi, control_residual = shapley(dict(zip(
                MASKS, values[endpoint_end:control_end], strict=True)))
            validate_guard(phi, control_phi)
        held, dac, *outputs = values[control_end:]
        sram = outputs[len(MASKS):]
        if any(value * (1 if (seed + bank) % 2 else -1) <= .1
               for bank, value in enumerate(sram)):
            raise ValueError(f'SRAM data did not survive the {schedule} access')
        hold_errors[schedule] = abs(held - config['input_v'])/config['cdac_lsb_v']
        if hold_errors[schedule] >= LIMITS['hold_error_lsb']:
            raise ValueError(f'{schedule} hold error exceeds the F0 limit')
        runs[schedule] = {'masks': metrics, 'shapley_v': phi, 'conservation_residual_v': residual,
                          'held_v': held, 'cdac_v': dac, 'sram_differential_v': sram,
                          'tracking_vgs_v': boot_vgs,
                          'comparator_output_v': dict(zip(MASKS, outputs[:len(MASKS)], strict=True))}
        endpoint_metrics[schedule] = {point: value for (point, _), value in
                                      zip(points, values[len(MASKS):endpoint_end], strict=True)}

    active, quiet = (abs(runs[s]['masks']['111'] - runs[s]['masks']['000']) for s in SCHEDULES)
    if not active > quiet:
        raise ValueError('Quiet scheduling did not recover any input-referred disturbance '
                         f'(active {active:.6g} V, quiet {quiet:.6g} V)')
    recovery = (active - quiet)/active
    responses = {point: {f'{schedule}_input_disturbance_v': endpoint_metrics[schedule][point]
                         for schedule in SCHEDULES} for point, _ in points}
    sensitivity = assume.variance_contributions(bands, responses)
    config.update(corner=corner, seed=seed, ngspice_version=version, omp_thread_limit=1,
                  dc_monitors_a={'nmos': -monitor_n, 'pmos': monitor_p}, substrate_guard=guard)
    if min(config['dc_monitors_a'].values()) <= 0:
        raise ValueError('F0 model monitor currents must be positive')
    ecf = {'configuration': config, 'configuration_sha256': _digest(config), 'limits': LIMITS,
           'diagonal_invariance': diagonals, 'hold_error_lsb': hold_errors,
           'limitations': [
               'Predictive project values. No extracted or measured coupling network.',
               'Repeated transistors with shared drive and state use SPICE multiplicity.',
               'Package and substrate models replay aggressor current without feedback.',
               'The MOM CDAC uses a lumped three-terminal capacitance model.',
               'The uncertainty budget varies only declared passive bands; BSIM4 cards are fixed.',
           ]}
    receipt = {'schema_version': RECEIPT_SCHEMA_VERSION, 'corner': corner, 'seed': seed, 'aggressor': aggressor_mode,
               'mask_order': PATHWAYS, 'metric': 'signed comparator input disturbance in volts',
               'sample_time_ns': SAMPLE_NS, 'runs': runs, 'quiet_recovery_ratio': recovery,
               'wall_seconds': monotonic() - start}
    if guard:
        receipt['substrate_guard_control'] = {'unguarded_shapley_v': control_phi,
                                              'conservation_residual_v': control_residual}
    return dict(zip(DOCUMENTS, (receipt, sensitivity, ecf, ownership), strict=True))


def _canonical(document):
    return (json.dumps(document, sort_keys=True, separators=(',', ':'), allow_nan=False)
            + '\n').encode('ascii')


def _digest(document):
    return sha256(_canonical(document)).hexdigest()


def _has_keys(value, keys):
    return isinstance(value, dict) and value.keys() == set(keys)


def _matches_number(value, expected):
    return assume.finite_number(value) and isclose(value, expected, rel_tol=1e-9, abs_tol=1e-12)


def _validate_disclosures(documents):
    assume.validate_defaults(documents['assumption_sensitivity.json']['undeclared_bsim4_default_pct'])
    count = documents['parasitic_ownership_ledger.json']['double_counted_edges']
    if type(count) is not int or count != 0:
        raise ValueError('Double-counted parasitic edge')
    receipt = documents['causal_receipt.json']
    if (not isinstance(receipt, dict) or type(receipt.get('schema_version')) is not int
            or receipt['schema_version'] != RECEIPT_SCHEMA_VERSION):
        raise ValueError('Invalid F0 receipt schema_version')
    runs = receipt.get('runs')
    if receipt.get('mask_order') != PATHWAYS or not _has_keys(runs, SCHEDULES):
        raise ValueError('Invalid F0 mask order or schedule inventory')
    for schedule, run in runs.items():
        expected_phi, expected_residual = shapley(run.get('masks') if isinstance(run, dict) else None)
        phi = run.get('shapley_v')
        if not _has_keys(phi, PATHWAYS) or any(not _matches_number(phi[p], expected_phi[p]) for p in PATHWAYS):
            raise ValueError(f'{schedule}: invalid F0 shapley_v')
        if not _matches_number(run.get('conservation_residual_v'), expected_residual):
            raise ValueError(f'{schedule}: invalid F0 conservation_residual_v')
        outputs = run.get('comparator_output_v')
        if not _has_keys(outputs, MASKS) or not all(map(assume.finite_number, outputs.values())):
            raise ValueError(f'{schedule}: expected eight finite F0 comparator outputs')
    active, quiet = (abs(runs[s]['masks']['111'] - runs[s]['masks']['000']) for s in SCHEDULES)
    if not active > quiet or not _matches_number(receipt.get('quiet_recovery_ratio'), (active - quiet)/active):
        raise ValueError('Invalid F0 quiet_recovery_ratio')
    if 'substrate_guard_control' in receipt:
        guard = receipt['substrate_guard_control']
        if (not isinstance(guard, dict) or not _has_keys(guard.get('unguarded_shapley_v'), PATHWAYS)
                or not all(map(assume.finite_number, guard['unguarded_shapley_v'].values()))
                or not assume.finite_number(guard.get('conservation_residual_v'))):
            raise ValueError('Invalid F0 substrate_guard_control')
    ecf = documents['ecf_and_limits.json']
    diagonal = ecf.get('diagonal_invariance') if isinstance(ecf, dict) else None
    if not isinstance(diagonal, dict) or not _has_keys(diagonal.get('masks'), MASKS):
        raise ValueError('Expected all eight F0 diagonal invariance masks')


@contextmanager
def _receipt_parent(out, *, create=False):
    """Pin the receipt parent without following symlinks in any path component."""
    anchor, *parts = out.absolute().parts
    if not parts or '..' in parts:
        raise ValueError('Expected a receipt directory path without parent traversal')
    fd = os.open(anchor, DIRECTORY_FLAGS)
    try:
        for part in parts[:-1]:
            try:
                child = os.open(part, DIRECTORY_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                with suppress(FileExistsError):
                    os.mkdir(part, mode=0o755, dir_fd=fd)
                child = os.open(part, DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & stat.S_IWOTH:
            raise ValueError('Receipt parent must be caller-owned and not world-writable')
        yield fd
    finally:
        os.close(fd)


def seal(out, documents):
    """Publish a complete receipt directory in one rename."""
    if documents.keys() != set(DOCUMENTS):
        raise ValueError('Expected all four receipt documents')
    _validate_disclosures(documents)
    out = Path(out)
    with _receipt_parent(out, create=True) as parent:
        # Stage and rename relative to the same pinned parent.
        with tempfile.TemporaryDirectory(prefix='.f0-', dir=f'/proc/self/fd/{parent}') as temp:
            staging = Path(temp)/'receipt'
            staging.mkdir(mode=0o700)
            staging.chmod(0o700)
            payloads = {name: _canonical(documents[name]) for name in DOCUMENTS}
            manifest = {name: sha256(data).hexdigest() for name, data in payloads.items()}
            for name, data in (payloads | {SEAL: _canonical(manifest)}).items():
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                with os.fdopen(os.open(staging/name, flags, 0o600), 'wb') as stream:
                    os.fchmod(stream.fileno(), 0o600)
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
            with _receipt_parent(out) as current:
                if not os.path.samestat(os.fstat(parent), os.fstat(current)):
                    raise ValueError('Receipt parent changed during publication')
                os.rename(f'{Path(temp).name}/receipt', out.name,
                          src_dir_fd=parent, dst_dir_fd=parent)


def _read_receipt(directory_fd, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_uid != os.geteuid() or info.st_nlink != 1):
            raise ValueError(f'{name} must be a private regular 0600 receipt file')
        data = stream.read()
    document = assume.decode_json(data)
    if _canonical(document) != data:
        raise ValueError(f'{name} is not canonical JSON')
    return document, sha256(data).hexdigest()


def verify(out):
    out = Path(out)
    with _receipt_parent(out) as parent:
        directory_fd = os.open(out.name, DIRECTORY_FLAGS, dir_fd=parent)
        try:
            info = os.fstat(directory_fd)
            if stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.geteuid():
                raise ValueError('Receipt directory must be caller-owned with mode 0700')
            manifest, _ = _read_receipt(directory_fd, SEAL)
            if not isinstance(manifest, dict) or manifest.keys() != set(DOCUMENTS):
                raise ValueError('Incorrect receipt manifest')
            documents = {}
            for name in DOCUMENTS:
                documents[name], digest = _read_receipt(directory_fd, name)
                if digest != manifest[name]:
                    raise ValueError(f'{name} SHA-256 mismatch')
            with _receipt_parent(out) as current:
                directory = os.stat(out.name, dir_fd=current, follow_symlinks=False)
                if (not os.path.samestat(os.fstat(parent), os.fstat(current))
                        or not os.path.samestat(info, directory)):
                    raise ValueError('Receipt path changed during verification')
        finally:
            os.close(directory_fd)
    _validate_disclosures(documents)
    return documents


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    run = sub.add_parser('run', help='publish into a new or empty directory',
                         description='Measure both schedules and select the requested receipt mode.')
    run.add_argument('--corner', required=True, choices=CORNERS)
    run.add_argument('--seed', required=True, type=int)
    run.add_argument('--aggressor', required=True, choices=SCHEDULES)
    run.add_argument('--out', required=True, type=Path)
    verify_parser = sub.add_parser('verify')
    verify_parser.add_argument('--receipt', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == 'run':
            seal(args.out, run_die(args.corner, args.seed, args.aggressor))
        else:
            verify(args.receipt)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyError, TypeError, ArithmeticError) as error:
        print(f'F0: {error}', file=sys.stderr)
        return 2
    return 0
