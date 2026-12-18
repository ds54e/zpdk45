# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run the six-bit SAR and SRAM write-disturb challenges from the source tree."""
import argparse
from hashlib import sha256
import json
from math import fsum, isfinite, pi
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

from checks.common import ROOT, single_thread_env
from env.lock import load_lock
from generators.klayout.manifest import executable
from tools._receipt_io import canonical, read_file, receipt_directory, stage_output, write_private_file

RECEIPT = 'f0_challenge_receipt.json'
PATHWAYS = 'PSW'
MASKS = range(1 << len(PATHWAYS))
# Project values for this predictive bench. One LSB is referred to a 1 V span.
LSB = 1 / 64
VIN = 0.594
VREF = 0.25
AC_HZ = 1e6
FIRST_DATA_NS = 88.8
ROW_PERIOD_NS = 3
FIRST_TRIAL_NS = 91
LATCH_DELAY_NS = .876
LATCH_EDGE_NS = .004
LATCH_WIDTH_NS = .020
MSB_SAMPLE_NS = FIRST_TRIAL_NS + LATCH_DELAY_NS + LATCH_WIDTH_NS + 2 * LATCH_EDGE_NS
READOUT_NS = 115
KELVIN_OPEN_OHM = '1t'
KELVIN_SHORT_OHM = .05
FAULTS = {
    'dnwell_removed': {'riso': 400},
    'kelvin_return_shorted': {'rbridge': KELVIN_SHORT_OHM},
    'cdac_bottom_plate_inverted': {'plate': 1},
    'pdn_decap_halved': {'cdec': '75p'},
    'high_return_resistance': {'rret': 12},
}


def sram():
    """A four-column, eight-word array with shared bitlines and 6T cells."""
    lines = ["""
Varray array 0 1
Vwrite array avdd 0
.subckt cell q qb bl blb wl vdd
Mpu q qb vdd vdd pfet_core l=50n w=180n
Mpd q qb 0 0 nfet_core l=50n w=360n
Mpub qb q vdd vdd pfet_core l=50n w=180n
Mpdb qb q 0 0 nfet_core l=50n w=360n
Max q wl bl 0 nfet_core l=50n w=270n
Maxb qb wl blb 0 nfet_core l=50n w=270n
.ends cell
.subckt bitline line data vdd
Mpullup line data vdd vdd pfet_core l=50n w=1u
Mpulldown line data 0 0 nfet_core l=50n w=800n
Cline line 0 25f
.ends bitline
* Sense the write current. Remove DC leakage before driving any coupling path.
Hcurrent raw 0 Vwrite 20
Cwrite raw burst 10p
Rwrite burst 0 1k
"""]
    for bit in range(4):
        # Complementary data alternate between 0101 and 1010 on successive rows.
        edges = [(0, bit % 2)]
        for row in range(8):
            start = FIRST_DATA_NS + ROW_PERIOD_NS * row
            data = (row + bit + 1) % 2
            edges.extend(((start, 1 - data), (start + .12, data)))
        data_pwl = ' '.join(f'{ns:g}n {data}' for ns, data in edges)
        lines.extend((
            f'Vdata{bit} d{bit} 0 PWL({data_pwl})',
            f'Bdata{bit} db{bit} 0 V=1-v(d{bit})',
            f'Xbl{bit} bl{bit} db{bit} avdd bitline',
            f'Xblb{bit} blb{bit} d{bit} avdd bitline',
        ))
    measures = []
    for row in range(8):
        select = FIRST_DATA_NS + ROW_PERIOD_NS * row + .35
        lines.append(f'Vrow{row} wl{row} 0 PULSE(0 1 {select:g}n 80p 80p 1.5n 200n)')
        for bit in range(4):
            q, qb = f'q{row}_{bit}', f'qb{row}_{bit}'
            initial = (row + bit) % 2
            lines.extend((
                f'Xmem{row}_{bit} {q} {qb} bl{bit} blb{bit} wl{row} avdd cell',
                f'.nodeset v({q})={initial} v({qb})={1 - initial}',
            ))
            measures.extend((f'meas tran pre{row}_{bit} find v({q}) at=87n',
                             f'meas tran post{row}_{bit} find v({q}) at={READOUT_NS}n'))
    return lines, measures


def sar():
    """Bootstrapped track/hold, split-plate parasitics and six latched trials."""
    lines = [f"""
.subckt mom top bottom shield params: c=100f
Cmain top bottom {{c}}
Ctop top shield {{.02*c}}
Cbottom bottom shield {{.08*c}}
.ends mom

.subckt sar burst params: p=0 s=0 w=0 riso=4k rret=6 rbridge={KELVIN_OPEN_OHM} cdec=150p plate=0
Vrail ideal 0 1
Rfeed ideal vdd 1
Rreturn ret 0 {{rret}}
* Replay the SRAM write current into a separate noisy digital return.
Gnoisy 0 noisy_ret burst 0 {{p/20}}
Rnoisy noisy_ret 0 24
Rbridge ret noisy_ret {{rbridge}}
Cdec vdd ret {{cdec}}
* Masks change only the drive gains of the three coupling paths.
Gshared vdd ret burst 0 {{p/20}}
Eiso excite 0 burst 0 {{s}}
Riso excite well {{riso}}
Rwell well 0 1k
Esub sub 0 well 0 1
Ewire wire 0 burst 0 {{-w}}
Cwire hold wire 20f

Vin input 0 PWL(0 .31 2n .31 6n {VIN})
Vtrack track 0 PULSE(0 1 1n 50p 50p 84n 200n)
Bboot gate 0 V=v(track)*(1+v(input))
Mhold hold gate input 0 nfet_core l=50n w=400n
Rhold hold 0 1T
Iself 0 hold DC 0 AC 1
Xdummy hold vdd sub mom
Bsample sample 0 V=v(hold)-v(input)
Bboost boost 0 V=v(gate)-v(input)-1
Bmargin margin 0 V=v(hold,ret)-{VREF}
Bcmp cmp 0 V=.5+.5*tanh(1e4*v(margin))
Bdroop droop 0 V=1-v(vdd,ret)
"""]
    for bit in reversed(range(6)):
        start = FIRST_TRIAL_NS + 4 * (5 - bit)
        # Keep the trial asserted while the comparator is latched. The planted
        # bottom-plate fault connects the MSB driver to the inverted substrate transient.
        plate_error = '-plate*v(sub)' if bit == 5 else ''
        lines.extend((
            f'Vtrial{bit} tr{bit} 0 PULSE(0 1 {start}n 20p 20p 1.2n 200n)',
            f'Vlat{bit} lat{bit} 0 PULSE(0 1 {start + LATCH_DELAY_NS:g}n '
            f'{LATCH_EDGE_NS:g}n {LATCH_EDGE_NS:g}n {LATCH_WIDTH_NS:g}n 200n)',
            f'Bstore{bit} cmp b{bit} I=v(cmp,b{bit})*v(lat{bit})/10',
            f'Cbit{bit} b{bit} 0 10f',
            f'Rbit{bit} b{bit} 0 1T',
            f'Bplate{bit} bp{bit} 0 V=v(vdd)-(v(tr{bit})+(1-v(tr{bit}))*(v(b{bit})>.5 ? 1 : 0))'
            f'*v(vdd,ret){plate_error}',
            f'Xmom{bit} hold bp{bit} sub mom c={100 * (1 << bit)}f',
        ))
    return [*lines, '.ends sar']


def deck():
    """Instantiate all masks and faults against exactly the same live writes."""
    lines, measures = sram()
    lines.extend(sar())
    dc_vectors, ac_vectors = [], []
    for index, parameters in enumerate(({}, *FAULTS.values())):
        for mask in MASKS:
            case = f'c{index}_{mask}'
            switches = {name.lower(): (mask >> bit) & 1 for bit, name in enumerate(PATHWAYS)}
            params = ' '.join(f'{name}={value}' for name, value in (switches | parameters).items())
            lines.append(f'X{case} burst sar {params}')
            node = f'x{case}'
            dc_vectors.extend(f'v({node}.{name})' for name in ('hold', 'vdd', 'ret', 'sub', 'wire'))
            ac_vectors.append(f'let cap_{case}=imag(1/v({node}.hold))/{2 * pi * AC_HZ:.17g}')
            for name, reading in (
                ('sample', f'find v({node}.sample) at=85.3n'),
                ('boostmin', f'min v({node}.boost) from=1.1n to=85n'),
                ('boostmax', f'max v({node}.boost) from=1.1n to=85n'),
                ('msb', f'find v({node}.margin) at={MSB_SAMPLE_NS:g}n'),
                ('droop', f'max v({node}.droop) from={FIRST_DATA_NS}n to={READOUT_NS}n'),
                *((f'bit{bit}', f'find v({node}.b{bit}) at={READOUT_NS}n') for bit in range(6)),
            ):
                measures.append(f'meas tran {case}_{name} {reading}')

    return '\n'.join((
        'F0 six-bit SAR and 8x4 SRAM write-disturb',
        '.lib "zpdk45.lib" tt',
        '.options method=gear reltol=1e-4 vntol=1e-7 abstol=1e-12',
        *lines,
        '.control',
        'set wr_singlescale',
        'set numdgt=17',
        'op', 'wrdata dc.dat ' + ' '.join(dc_vectors),
        f'ac lin 1 {AC_HZ:g} {AC_HZ:g}', *ac_vectors,
        'wrdata ac.dat ' + ' '.join(line.split('=')[0].removeprefix('let ') for line in ac_vectors),
        'tran .08n 116n 0 .08n', *measures,
        'set wr_vecnames', 'setscale pre0_0',
        'wrdata transient.dat ' + ' '.join(line.split()[2] for line in measures),
        'quit', '.endc', '.end', '',
    ))


def read_metrics(work):
    dc = list(map(float, (work/'dc.dat').read_text().split()))[1:]
    caps = list(map(float, (work/'ac.dat').read_text().split()))[1:]
    names, values = (work/'transient.dat').read_text().splitlines()
    measurements = dict(zip(names.split()[1:], map(float, values.split()[1:]), strict=True))
    cases = len(MASKS) * (1 + len(FAULTS))
    if len(dc) != 5 * cases or len(caps) != cases or not all(map(isfinite, (*dc, *caps, *measurements.values()))):
        raise ValueError('Missing or nonfinite simulator measurements')
    for row in range(8):
        for bit in range(4):
            initial = (row + bit) % 2
            if (abs(measurements[f'pre{row}_{bit}'] - initial) > .05 or
                    abs(measurements[f'post{row}_{bit}'] - (1 - initial)) > .05):
                raise ValueError(f'SRAM write did not flip row {row}, column {bit}')
    suites = {}
    for index, fault in enumerate(('nominal', *FAULTS)):
        masks = suites[fault] = {}
        for mask in MASKS:
            offset = index * len(MASKS) + mask
            read = {name: measurements[f'c{index}_{mask}_{name}']
                    for name in ('sample', 'boostmin', 'boostmax', 'msb', 'droop',
                                 *(f'bit{bit}' for bit in range(6)))}
            masks[mask] = {
                'dc_v': dc[5 * offset:5 * (offset + 1)], 'self_cap_f': caps[offset],
                'sampling_error_lsb': abs(read['sample']) / LSB,
                'vgs_error_v': max(abs(read['boostmin']), abs(read['boostmax'])),
                'msb_margin_lsb': read['msb'] / LSB, 'peak_droop_v': read['droop'],
                'code': sum((read[f'bit{bit}'] > .5) << bit for bit in range(6)),
            }
    return suites


def diagonal(masks):
    """Compare every measured AC/DC diagonal across the eight masks."""
    capacitances = [row['self_cap_f'] for row in masks.values()]
    if min(capacitances) <= 0:
        raise ValueError('Invalid uncoupled self-capacitance')
    dc_error = max(max(node) - min(node)
                   for node in zip(*(row['dc_v'] for row in masks.values()), strict=True))
    cap_error = max(capacitances) / min(capacitances) - 1
    if dc_error > 1e-9 or cap_error > 1e-9:
        raise ValueError(f'Diagonal invariance failed: {dc_error:g} V DC, {cap_error:g} relative capacitance')
    return {'dc_error_v': dc_error, 'self_cap_relative_error': cap_error}


def subset_of(subset, mask):
    return subset & mask == subset


def attribute(values):
    """Möbius-invert the MSB margins and allocate each interaction equally."""
    dividends = {}
    for mask in MASKS:
        dividends[mask] = values[mask] - fsum(
            amount for subset, amount in dividends.items() if subset_of(subset, mask))
    phi = {name: fsum(dividends[mask] / mask.bit_count() for mask in MASKS if mask & (1 << bit))
           for bit, name in enumerate(PATHWAYS)}
    residual = max(
        abs(fsum(phi.values()) - (values[7] - values[0])),
        *(abs(fsum(amount for subset, amount in dividends.items() if subset_of(subset, mask))
              - values[mask]) for mask in MASKS),
    )
    if residual > 1e-12:
        raise ValueError(f'Möbius/Shapley conservation failed: {residual:g} LSB')
    return phi, dividends, residual


def mask_label(mask):
    return ''.join(str((mask >> bit) & 1) for bit in range(len(PATHWAYS)))


def summarize(masks):
    invariance = diagonal(masks)
    sample = max(row['sampling_error_lsb'] for row in masks.values())
    vgs = max(row['vgs_error_v'] for row in masks.values())
    if sample >= .002 or vgs >= .002 * LSB:
        raise AssertionError(f'Bootstrap sampling error: {sample:g} LSB, Vgs error {vgs:g} V')
    expected = int((VIN - VREF) / LSB)
    if masks[0]['code'] != expected:
        raise AssertionError(f'Uncoupled SAR code {masks[0]["code"]} disagrees with expected code {expected}')
    margins = {mask: row['msb_margin_lsb'] for mask, row in masks.items()}
    phi, dividends, residual = attribute(margins)
    return {
        'masks': {mask_label(mask): row for mask, row in masks.items()},
        'diagonal': invariance, 'phi_lsb': phi,
        'mobius_lsb': {mask_label(mask): value for mask, value in dividends.items()},
        'conservation_residual_lsb': residual, 'max_sampling_error_lsb': sample, 'max_vgs_error_v': vgs,
        'msb_error_lsb': abs(margins[7] - margins[0]), 'peak_droop_v': masks[7]['peak_droop_v'],
    }


def ratio(before, after):
    if before == 0:
        raise AssertionError('Fault ratio needs a nonzero nominal response')
    return abs(after) / abs(before)


def detect_fault(name, nominal, result):
    target = 'S' if name in ('dnwell_removed', 'cdac_bottom_plate_inverted') else 'P'
    changes = {path: ratio(nominal['phi_lsb'][path], result['phi_lsb'][path]) for path in PATHWAYS}
    required = {'dnwell_removed': 3, 'kelvin_return_shorted': 1.5}.get(name, 1)
    if (changes[target] < required or
            changes[target] <= max(1, *(changes[path] for path in PATHWAYS if path != target))):
        raise AssertionError(f'{name}: insufficient selective {target} growth: {changes}')
    evidence = {'phi_ratios': changes}
    if name == 'cdac_bottom_plate_inverted':
        evidence['msb_error_ratio'] = ratio(nominal['msb_error_lsb'], result['msb_error_lsb'])
        if evidence['msb_error_ratio'] <= 1:
            raise AssertionError(f'{name}: MSB error did not worsen')
    if name == 'pdn_decap_halved':
        evidence['peak_droop_ratio'] = ratio(nominal['peak_droop_v'], result['peak_droop_v'])
        if evidence['peak_droop_ratio'] <= 1:
            raise AssertionError(f'{name}: peak supply droop did not worsen')
    return evidence


def challenges(work):
    started = monotonic()
    binary = executable('ngspice')
    env = single_thread_env(extra={'LC_ALL': 'C'})
    pin = next(pin['version'] for pin in load_lock(ROOT/'env/tools.lock.json') if pin['name'] == 'ngspice')
    version = subprocess.run([binary, '--version'], env=env, check=True, capture_output=True,
                             text=True, timeout=10).stdout
    if not re.search(rf'\bngspice-{re.escape(pin)}(?=\s|$)', version):
        raise ValueError(f'Expected ngspice {pin}')
    model = (ROOT/'models/lib/zpdk45.lib').read_bytes()
    (work/'zpdk45.lib').write_bytes(model)
    (work/'challenge.cir').write_text(deck(), encoding='utf-8')
    run = subprocess.run([binary, '-n', '-b', 'challenge.cir'], cwd=work, env=env,
                         text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
    failure = re.search(r'(?im)^[ \t]*(?:error[: ]|fatal|doAnalyses:)[^\n]*', run.stdout)
    if run.returncode or failure:
        raise ValueError(f'ngspice challenge failed: {failure[0] if failure else run.stdout[-1000:]}')
    try:
        cases = read_metrics(work)
    except (OSError, KeyError) as error:
        raise ValueError(f'ngspice measurements missing: {error}') from error
    nominal = summarize(cases.pop('nominal'))
    faults = {}
    for name, masks in cases.items():
        result = summarize(masks)
        faults[name] = result | detect_fault(name, nominal, result)
    return {'schema_version': 1, 'ngspice_version': pin, 'model_sha256': sha256(model).hexdigest(),
            'nominal': nominal, 'faults': faults, 'runtime_s': monotonic() - started}


def sealed(report):
    return canonical({'report': report, 'sha256': sha256(canonical(report)).hexdigest()})


def verify(path):
    with receipt_directory(path) as directory:
        raw = read_file(directory, RECEIPT, limit=128 * 1024, private=True)
    record = json.loads(raw)
    if (not isinstance(record, dict) or set(record) != {'report', 'sha256'}
            or not isinstance(record['report'], dict) or record['report'].get('schema_version') != 1
            or raw != sealed(record['report'])):
        raise ValueError('Challenge receipt seal mismatch')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest='command', required=True)
    run = commands.add_parser('run-challenges', allow_abbrev=False)
    run.add_argument('--out', required=True, type=Path, help='new receipt directory')
    check = commands.add_parser('verify', allow_abbrev=False)
    check.add_argument('--receipt', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == 'verify':
            verify(args.receipt)
        else:
            with stage_output(args.out) as stage:
                with TemporaryDirectory(prefix='simulation-', dir=stage) as directory:
                    report = challenges(Path(directory))
                write_private_file(stage/RECEIPT, sealed(report))
    except (AssertionError, OSError, ValueError, RecursionError, subprocess.SubprocessError) as error:
        print(error, file=sys.stderr)
        return 2
    return 0
