# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Qualify mixed typical selection and its use with spiral selectors."""
from copy import deepcopy
from pathlib import Path
import re

import numpy as np

from checks.models.hvt import criteria
from checks.models.hvt.nominal import LibrarySimulator
from checks.schematic.oracle import active_lines, check_netlist, device_expected
from generators.klayout import release
from generators.symbols import generate as symbols, schematic
from models.fit.hvt import library, nominal
from models.fit.measure import CURRENT_FLOOR_A, threshold

SPIRAL_LIBRARY = 'zpdk45_inductor.lib'


def mixed_case():
    records = []
    for group, length in [('S', 50), ('L', 1000)]:
        for p in 'np':
            for family in ('core', 'hvt'):
                device = f'{p}fet_{family}'
                tag = f'{group}_{device}'.lower()
                records.append(dict(contract=device, symbol=device + '.sym', name='X' + tag,
                                    flavor='X', group=group, polarity=p, threshold=family,
                                    values=dict(W=1000, L=length, NF=1, M=1),
                                    nets=dict(D='d'+tag, G='g'+tag, S='s'+tag, B='bulk')))
    return dict(library=symbols.MIXED_LIBRARIES[0], section='tt',
                selector=symbols.MIXED_SYMBOL, instances=records)


def stimulus(case):
    lines = ['.temp 27', '.options reltol=1e-7 abstol=1e-18 vntol=1e-9',
             'Vbulk bulk 0 0', 'Vgate gate 0 0', 'Vdrain drain 0 1',
             'Epg pg bulk gate bulk -1', 'Epd pd bulk drain bulk -1']
    vectors = []
    for r in case['instances']:
        tag = r['name'][1:]
        for pin, positive, negative in [('S', 'bulk', 'bulk'), ('D', 'drain', 'pd'),
                                        ('G', 'gate', 'pg')]:
            node = positive if r['polarity'] == 'n' else negative
            probe = pin.lower() + tag
            lines.append(f'V{probe} {r["nets"][pin]} {node} 0')
            vectors.append(f'i(v{probe})')
    lines += ['.control', 'set wr_singlescale', 'set wr_vecnames', 'set numdgt=17']
    for label, drain in [('linear', .05), ('saturated', 1)]:
        lines += [f'alter Vdrain {drain}', 'dc Vgate 0 1 .005',
                  f'wrdata {label}.dat v(gate) v(drain) ' + ' '.join(vectors)]
    return lines + ['quit', '.endc']


def paired_measurements(sim, text, case):
    traces = sim.execute(text, ['linear.dat', 'saturated.dat'])
    result = {'n': {'hvt': {}, 'core': {}}, 'p': {'hvt': {}, 'core': {}}}
    for mode, vds, row in [('linear', .05, '01'), ('saturated', 1, '02')]:
        data = traces[mode+'.dat']
        if (data.shape != (201, 3 + 3*len(case['instances']))
                or not np.allclose(data[:, 1], np.arange(201)*.005, rtol=0, atol=1e-12)
                or not np.allclose(data[:, 2], vds, rtol=0, atol=1e-12)):
            raise ValueError(f'{mode}: incomplete mixed Vt bias sweep')
        for i, record in enumerate(case['instances']):
            p = record['polarity']
            values = result[p][record['threshold']]
            base = p.upper()+'-'+record['group']+'-'
            source, drain, gate = data[:, 3+3*i:6+3*i].T
            dims = record['values']
            level = 100e-9 * dims['W'] / dims['L']
            values[base+row] = threshold(data[:, 1], abs(source), level)
            if mode == 'saturated':
                values[base+'03'] = float(abs(drain[-1])*1e6)
                values[base+'04'] = dict(Is_A=float(source[0]), Id_A=float(drain[0]),
                                         Ig_A=float(gate[0]), floor_A=CURRENT_FLOOR_A)
    return result


def compare(polarity, values):
    target = nominal.target(polarity)
    paired = criteria.compare_pair(target, values['hvt'], values['core'])
    for key, row in paired.items():
        if key.endswith('-L-04-ratio'):
            hvt, svt = row['hvt'], row['svt']
            base = key.removesuffix('-ratio')
            absolute, = (r for r in target['nominal'] if r['id'] == base)
            upper = absolute['acceptance']['max'] * absolute['condition']['W_um'] * 1e-9
            if max(abs(hvt['Is_A']), hvt['floor_A']) > upper:
                raise ValueError(f'{base}: HVT exceeds absolute off-current ceiling')
            resolved = all(abs(r['Is_A']) > r['floor_A'] for r in (hvt, svt))
            if resolved and abs(hvt['Is_A']) >= abs(svt['Is_A']):
                raise ValueError(f'{key}: resolved HVT source leakage must be lower')
            status = 'reported' if resolved else 'resolution_limited'
            if row['status'] != status or (row['value'] is None) == resolved:
                raise ValueError(f'{key}: inconsistent leakage resolution or ratio')
            continue
        if row['status'] != 'pass':
            raise ValueError(f"{polarity}fet_hvt_x: {key} {row['status']} ({row['value']})")
    return paired


def checked_wrappers(text, case):
    actual = {}
    for line in active_lines(text):
        words = line.split()
        if words[0].lower().startswith('x'):
            actual[words[0]] = words[5]
    wrappers = {}
    for record in case['instances']:
        instance = record['name']
        expected = device_expected(record).split()[5]
        loaded = actual.get(instance)
        if loaded != expected:
            raise ValueError(f'{instance}: expected {expected}, got {loaded}')
        if record['threshold'] == 'hvt':
            wrappers[record['polarity']] = loaded
    return wrappers


def controls(native, sim, case, command, text):
    changed_case = deepcopy(case)
    substituted = next(r for r in changed_case['instances'] if r['contract'] == 'nfet_hvt')
    substituted['symbol'] = 'nfet_core.sym'
    wrong = native.netlist(changed_case, 'mixed-wrong-device', command)
    try:
        checked_wrappers(wrong, case)
    except ValueError as exc:
        if 'expected nfet_hvt_x, got nfet_core_x' not in str(exc):
            raise
        identity = str(exc)
    else:
        raise ValueError('SVT substitution passed netlist identity check')
    try:
        compare('n', paired_measurements(sim, wrong, case)['n'])
    except ValueError as exc:
        if 'nfet_hvt_x: N-S-01-shift fail' not in str(exc):
            raise
        electrical = str(exc)
    else:
        raise ValueError('SVT substitution passed HVT comparison')

    path = native.library_dir / library.GUARDED
    original = path.read_text()
    changed, count = re.subn(r'(?ms)^\.subckt pfet_hvt_x .*?^\.ends pfet_hvt_x\n', '', original)
    if count != 1:
        raise ValueError('expected one HVT pMOS wrapper')
    try:
        path.write_text(changed)
        failed, diagnostic = sim.execute(text, allow_error=True)
        if not failed or not re.search(r'unknown subckt:[^\n]*\bpfet_hvt_x\b', diagnostic, re.I):
            raise ValueError('missing pfet_hvt_x did not produce its named refusal: '+diagnostic)
    finally:
        path.write_text(original)

    rejected = []
    for lib, sections in symbols.discover().items():
        for section, info in sections.items():
            if info.get('threshold') != 'svt' or section == 'tt':
                continue
            selector = f'model_selector_{Path(lib).stem}_{section}.sym'
            invalid = native.netlist(dict(case, selector=selector), 'mixed-'+section, command)
            failed, diagnostic = sim.execute(invalid, allow_error=True)
            cause = f'unsupported mixed Vt section {lib} {section}'
            if not failed or cause.lower() not in diagnostic.lower():
                raise ValueError(f'missing refusal for {lib} {section}: '+diagnostic)
            rejected.append(section)
    duplicate = f'C {{{symbols.MIXED_SYMBOL}}} 500 400 0 0 {{name=SECOND_SELECTOR}}\n'
    conflict = native.netlist(case, 'mixed-conflict', extra=duplicate)
    native.selector_conflict(conflict, 'mixed-conflict', 'transistor')
    return dict(wrong_device=identity, substitution=electrical, missing='pfet_hvt_x',
                unsupported=rejected, duplicate_mixed_selector='conflict')


def mixed_spiral(native, mixed):
    """Netlist the mixed TT devices alongside a spiral in each selected section."""
    sections = symbols.discover()[SPIRAL_LIBRARY]
    includes = [f".lib {native.library_dir/name} {mixed['section']}"
                for name in symbols.MIXED_LIBRARIES]
    accepted = {}
    for spiral in schematic.cases():
        if spiral['library'] != SPIRAL_LIBRARY:
            continue
        section = spiral['section']
        coil = next(record for record in spiral['instances'] if record['contract'] == 'ind_spiral')
        case = dict(spiral, selector=mixed['selector'], instances=[*mixed['instances'], coil])
        label = 'mixed-spiral-' + section
        path = native.generated/(label+'.sch')
        path.write_text(schematic.schematic(case, native.symbol_dir,
                                            extra_selectors=[(spiral['library'], section)]))
        text = native.netlist_file(path, label)
        if not check_netlist(text, case, native.library_dir, commands=includes):
            raise ValueError(f'mixed TT with spiral {section}: device or selector mismatch')
        accepted[section] = (case, path, text)
    if set(accepted) != sections.keys():
        raise ValueError(f'mixed TT spiral coverage: expected {sorted(sections)}, got {sorted(accepted)}')

    section, other, *_ = accepted
    case, path, text = accepted[section]
    lib = f'.lib {native.library_dir/SPIRAL_LIBRARY} '
    changed = ''.join(line.replace(lib+section, lib+other) if line.strip() == lib+section else line
                      for line in text.splitlines(keepends=True))
    if check_netlist(changed, case, native.library_dir, commands=includes):
        raise ValueError('wrong spiral section passed mixed TT comparison')

    baseline = path.read_text()
    refusals = []
    for group, library_name, selected in (
            ('inductor', SPIRAL_LIBRARY, other),
            ('transistor', mixed['library'], mixed['section'])):
        selector = f'model_selector_{Path(library_name).stem}_{selected}.sym'
        label = 'mixed-spiral-conflict-' + group
        path = native.generated/(label+'.sch')
        path.write_text(baseline + f'C {{{selector}}} 1200 0 0 0 {{name=SECOND_SELECTOR}}\n')
        conflict = native.netlist_file(path, label)
        if any(line.split()[0].lower() == '.lib' for line in active_lines(conflict)):
            raise ValueError(f'{group} selector conflict emitted an active library card')
        native.selector_conflict(conflict, label, group)
        refusals.append(group)
    return dict(sections=list(accepted), wrong_section=dict(expected=section, substituted=other),
                selector_refusals=refusals)


def run(native):
    case = mixed_case()
    lines = stimulus(case)
    command = 'mixed_bias.sym'
    (native.symbol_dir/command).write_text(schematic.commands_symbol(lines))
    text = native.netlist(case, 'mixed-tt', command)
    includes = [f'.lib {native.library_dir/name} tt' for name in symbols.MIXED_LIBRARIES]
    wrappers = checked_wrappers(text, case)
    if not check_netlist(text, case, native.library_dir, commands=[includes[1], *lines]):
        raise ValueError('mixed TT device, terminal, geometry, stimulus or selector mismatch')
    result = {}
    if release.includes('models/lib/'+SPIRAL_LIBRARY):
        result['mixed_spiral'] = mixed_spiral(native, case)
    sim = LibrarySimulator(native.work, includes, wrappers=wrappers)
    values = paired_measurements(sim, text, case)
    cards = library.endpoints()
    for p in 'np':
        absolute = nominal.measure(sim, p, cards[p])
        failed = criteria.check_nominal(nominal.target(p), absolute)
        if failed:
            raise ValueError(f'{p}fet_hvt_x absolute rows: {failed}')
        result[p] = dict(absolute=absolute, matched=values[p], paired=compare(p, values[p]))
    result['negative_controls'] = controls(native, sim, case, command, text)
    return result
