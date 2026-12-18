#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare drawn junctions with native zero-bias source and drain capacitance."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from itertools import zip_longest
import json
import math
import os
import re
import subprocess

ROOT = Path(__file__).resolve().parents[3]
from checks.common import main, write_json, single_thread_env
from checks.mixed.execution import timed_run
from checks.models.junction.layout import measure
from generators.klayout import release
from models.fit.junction_geometry import dimensions, instance_terms
from models.fit.run import parse_library

WIDTHS = (90, 100, 112.5, 115, 117.5, 200, 1000, 5000, 20000)
FINGERS = (1, 2, 3, 4, 8, 64)
ALLOWANCE = .01  # Project relative allowance; not simulator rounding.
ROUNDING = 1e-8  # Project absolute rounding for recorded relative shortfalls.
FACTS = Path(__file__).with_name('facts.json')
COEFFICIENTS = ('cjs', 'cjd', 'cjsws', 'cjswd', 'cjswgs', 'cjswgd')
AC_FREQUENCY_HZ = 1_000_000
AC_VECTORS = ('imag(i(vs0))', 'imag(i(vd0))', 'imag(i(vs1))', 'imag(i(vd1))')
VERSION_HANG_GUARD_S = 60


def expected(row, card):
    return {t: v['area_um2']*card['cj'+t.lower()]*1e3
            + v['isolation_um']*card['cjsw'+t.lower()]*1e9
            + v['gate_um']*card['cjswg'+t.lower()]*1e9
            for t,v in row['totals'].items()}


def error(actual, reference):
    if actual.keys() != {'S', 'D'} or reference.keys() != {'S', 'D'}:
        raise ValueError('missing terminal')
    if not all(math.isfinite(v) and v > 0 for v in [*actual.values(), *reference.values()]):
        raise ValueError('invalid capacitance')
    return {t: 1-actual[t]/reference[t] for t in ('S', 'D')}


def agrees(actual, reference, *, allowance=ALLOWANCE):
    return max(abs(v) for v in error(actual, reference).values()) <= allowance


def agrees_zero(actual, reference):
    """Use the same relative allowance, requiring exact equality for zero references."""
    if actual.keys() != {'S', 'D'} or reference.keys() != {'S', 'D'}:
        raise ValueError('missing terminal')
    if not all(math.isfinite(v) and v >= 0 for v in [*actual.values(), *reference.values()]):
        raise ValueError('invalid capacitance')
    return all(actual[t] == 0 if reference[t] == 0 else
               abs(1-actual[t]/reference[t]) <= ALLOWANCE for t in ('S', 'D'))


def variant(text, *, zero=False, old=False, distance=False, ignored=False, zero_select=False):
    if zero:
        for key in COEFFICIENTS:
            text = re.sub(r'(?m)^(\+ '+key+r'=)\S+', r'\g<1>0', text)
    if old:
        text = re.sub(r'(?m)^\+ (?:dmcg|dmci)=.*\n', '', text)
        for nf in ('nf_count', 'nf'):
            text = text.replace(' '+instance_terms(nf=nf, optional=True), '')
            text = text.replace(' '+instance_terms(nf=nf), '')
    if distance:
        text = re.sub(r'(?m)^(\+ dmcg=)(\S+)', lambda m:m[1]+format(float(m[2])*1.1,'.17g'), text)
    if ignored or zero_select:
        for nf in ('nf_count', 'nf'):
            terms = instance_terms(nf=nf, optional=True)
            replacement = instance_terms(nf=nf) if ignored else terms.replace(' < 0 ?', ' <= 0 ?')
            text = text.replace(terms, replacement)
    return text


def assert_distances(text):
    """Every full transistor card must carry both generated distances."""
    blocks = re.findall(r'(?im)^\.model\s+\S+\s+[np]mos\s*\(([^)]*)\)', text)
    assert blocks, 'missing transistor cards'
    wanted = dimensions()
    for block in blocks:
        for key in ('dmcg', 'dmci'):
            values = re.findall(r'(?m)^\+ '+key+r'=(\S+)$', block)
            assert len(values) == 1 and float(values[0]) == float(wanted[key]), key+' distance differs'


def distance_matches(text):
    try:
        assert_distances(text)
    except AssertionError:
        return False
    return True


def prepare(work):
    for tag in ('normal', 'old', 'distance', 'ignored', 'zero-select'):
        directory = work/tag
        directory.mkdir(exist_ok=True)
        for name in ('zpdk45.lib', 'zpdk45_mc.lib', 'zpdk45_corner.lib'):
            text = (ROOT/'models/lib'/name).read_text()
            (directory/name).write_text(variant(text, old=tag=='old', distance=tag=='distance',
                                                ignored=tag=='ignored', zero_select=tag=='zero-select'))


class ACColumnMismatch(ValueError):
    """The vector names or their order differ from the probe deck."""


def read_ac_table(table, path):
    lines = [line.split() for line in table.splitlines() if line.strip()]
    expected = ('frequency', *AC_VECTORS)
    header = lines[0] if lines else []
    for column, (wanted, actual) in enumerate(zip_longest(expected, header), start=1):
        if actual != wanted:
            raise ACColumnMismatch(f'{path}: header column {column}, expected {wanted!r}, got {actual!r}')
    if len(lines) != 2:
        raise ValueError(f'{path}: expected 1 AC sample row, got {len(lines) - 1}')
    fields = lines[1]
    if len(fields) != len(expected):
        raise ValueError(f'{path}: expected {len(expected)} fields in AC sample, got {len(fields)}')

    values = []
    for label, field in zip(expected, fields, strict=True):
        try:
            value = float(field)
        except ValueError as exc:
            raise ValueError(f'{path}: invalid numeric value for {label}: {field!r}') from exc
        if not math.isfinite(value):
            raise ValueError(f'{path}: nonfinite value for {label}: {field!r}')
        values.append(value)
    frequency, *currents = values
    if frequency != AC_FREQUENCY_HZ:
        raise ValueError(f'{path}: expected frequency {AC_FREQUENCY_HZ} Hz, got {frequency!r} Hz')
    return currents


def probe_folder(work, row, form, tag='normal', section='tt', multiplier=1, explicit=None):
    polarity = row['device'][0]
    folder = work/f'{polarity}-{row["w_nm"]}-{row["nf"]}-{form}-{tag}-{section}-m{multiplier}'
    if explicit is not None:
        folder = folder.with_name(folder.name+'-'+ '-'.join(f'{k}{v:g}' for k,v in explicit.items()))
    return folder


def sample(executable, work, row, form, tag='normal', section='tt', multiplier=1,
           explicit=None):
    library = 'zpdk45.lib' if form != 'checked' else ('zpdk45_mc.lib' if section=='tt' or section.endswith('_mc') else 'zpdk45_corner.lib')
    folder = probe_folder(work, row, form, tag, section, multiplier, explicit)
    folder.mkdir(exist_ok=True)
    lines = ['* Project zero-bias junction measurement', '.options wnflag=1', '.temp 27']
    for index in range(2):
        # Local wrapper/model names must be unique in a single comparison deck.
        # Build the coefficient-zero reference here; no unused control library
        # directories or separately maintained variants are needed.
        text = variant((work/tag/library).read_text(), zero=index==1)
        text = text.split('.lib '+section+'\n')[1].split('.endl '+section)[0]
        if section.endswith('_mc'):
            from checks.models.libraries import neutralize_random
            text = neutralize_random(text)
        text = re.sub(r'\b([np]fet_core)(?=[.\s])', lambda m:m[1]+str(index), text)
        text = text.replace('_x', '_x'+str(index)).replace('zpdk45_', 'zpdk45_'+str(index)+'_')
        lines.append(text)
        name = row['device']+('_x'+str(index) if form=='checked' else str(index))
        terms = ''
        if explicit is not None:
            terms = ' '.join(f'{k}={v:.17g}' for k,v in explicit.items())
        if form == 'explicit':
            # Use deliberately non-layout geometry to prove explicit override wins.
            terms = 'as=2e-12 ad=3e-12 ps=8e-6 pd=10e-6'
        lines += [f'Vs{index} s{index} 0 0', f'Vd{index} d{index} 0 0',
                  f'{"X" if form=="checked" else "M"}{index} d{index} 0 s{index} b {name} '
                  f'w={row["w_nm"]*row["nf"]*1e-9:.17g} l=50n nf={row["nf"]} m={multiplier} {terms}']
    lines += ['Vb b 0 DC 0 AC 1', '.control', 'set wr_singlescale', 'set wr_vecnames',
              'set numdgt=17', f'ac lin 1 {AC_FREQUENCY_HZ} {AC_FREQUENCY_HZ}',
              'wrdata ac.dat '+' '.join(AC_VECTORS), 'quit', '.endc', '.end', '']
    (folder/'probe.cir').write_text('\n'.join(lines))
    path = folder/'ac.dat'
    path.unlink(missing_ok=True)
    run = subprocess.run([str(executable), '-n', '-b', 'probe.cir'], cwd=folder,
                         capture_output=True, text=True, env=single_thread_env())
    log = run.stdout+run.stderr
    (folder/'ngspice.log').write_text(log)
    if run.returncode or re.search(r'error|fatal|unknown|aborted', log, re.I):
        raise ValueError('junction simulation failed; see '+folder.name)
    vs0, vd0, vs1, vd1 = read_ac_table(path.read_text(), path)
    angular_frequency = 2*math.pi*AC_FREQUENCY_HZ
    return {'S': (vs0-vs1)/angular_frequency*1e15, 'D': (vd0-vd1)/angular_frequency*1e15}


def sample_hvt(executable, work, direct, checked):
    """Read BSIM4 junction capacitances in farads at zero bias and 27 C."""
    work.mkdir(parents=True, exist_ok=True)
    lines = ['* HVT zero-bias junction measurement', f'.lib "{direct.resolve()}" tt',
             f'.lib "{checked.resolve()}" tt', '.temp 27', 'Vzero z 0 0']
    vectors = {}
    for polarity in 'np':
        name = polarity+'fet_hvt'
        lines += [f'm{polarity} z z z z {name} w=1u l=50n',
                  f'x{polarity} z z z z {name}_x w=1u l=50n']
        for model, device in ((name, f'm{polarity}'), (name+'_x', f'm.x{polarity}.m1')):
            vectors[model] = {terminal: f'@{device}[capb{terminal.lower()}]' for terminal in ('D', 'S')}
    probes = ' '.join(vector for terminals in vectors.values() for vector in terminals.values())
    lines += ['.control', 'set numdgt=17', 'op', 'print '+probes, 'quit', '.endc', '.end', '']
    (work/'probe.cir').write_text('\n'.join(lines), encoding='ascii')
    log = work/'ngspice.log'
    run = timed_run([executable, '-n', '-Dno_spinit', '-b', 'probe.cir'], log, mode='op',
                    timeout=60, cwd=work, capture_output=True, text=True, env=single_thread_env())
    log.write_text(run.stdout+run.stderr)
    values = dict(re.findall(r'(?m)^(@\S+) = (\S+)$', run.stdout))
    if (run.returncode or re.search(r'error|fatal|unknown|aborted', run.stdout+run.stderr, re.I)
            or values.keys() != set(probes.split())):
        raise ValueError('HVT junction simulation failed; see '+work.name+'/ngspice.log')
    return {model: {terminal: float(values[vector]) for terminal, vector in terminals.items()}
            for model, terminals in vectors.items()}


def hvt_cases(executable, work, kit_version):
    from models.fit.hvt import library

    work.mkdir(parents=True, exist_ok=True)
    text = library.render(ROOT, kit_version=kit_version)[library.DIRECT]
    assert_distances(text)
    direct = work/library.DIRECT
    direct.write_text(text, encoding='ascii')
    shipped = ROOT/'models/lib'
    legacy = shipped/library.DIRECT
    checked = shipped/library.GUARDED
    projected = sample_hvt(executable, work/'projected', direct, checked)
    old = sample_hvt(executable, work/'legacy', legacy, checked)
    controls = {'hvt-missing-distances': not distance_matches(legacy.read_text())}
    for name in ('nfet_hvt', 'pfet_hvt'):
        reference = projected[name+'_x']
        assert agrees(projected[name], reference, allowance=1e-6), name+' junction capacitance differs'
        controls[name+'-legacy-capacitance'] = not agrees(old[name], reference, allowance=1e-6)
    write_json(work/'measurements.json', dict(projected=projected, legacy=old))
    return controls


def explicit_cases(executable, work, cards):
    """Independent totals and gate-edge accounting in every checked section."""
    from checks.models.libraries import LIBRARIES
    values = dict(zip(('as','ad','ps','pd'), (2e-12,3e-12,8e-6,10e-6)))
    zeros = dict.fromkeys(values, 0.)
    negatives = dict(zip(values, (-2., -3., -4., -5.)))
    results, controls = [], {}
    zero_references = {}
    for library in ('zpdk45_mc.lib','zpdk45_corner.lib'):
        for section in LIBRARIES[library]:
            for p in 'np':
                for nf in (1,2,3):
                    row = measure(p+'fet_core',1000,nf)
                    gate = row['w_nm']*nf*1e-3
                    ref = {'totals': {t:dict(area_um2=values['a'+t.lower()]*1e12,
                               isolation_um=values['p'+t.lower()]*1e6-gate, gate_um=gate)
                                      for t in ('S','D')}}
                    for multiplier in (1,3):
                        wanted = {t:multiplier*v for t,v in expected(ref,cards[p]).items()}
                        actual = sample(executable,work,row,'checked',section=section,
                                        multiplier=multiplier,explicit=values)
                        results.append(dict(case='positive',section=section,polarity=p,nf=nf,m=multiplier,
                                            geometry=values,expected_ff=wanted,measured_ff=actual))
                        assert agrees(actual,wanted), 'checked explicit geometry: '+section
                        identity = (p, nf, multiplier)
                        if identity not in zero_references:
                            zero_references[identity] = sample(executable, work, row, 'direct',
                                                              multiplier=multiplier, explicit=zeros)
                        zero_reference = zero_references[identity]
                        zero_actual = sample(executable, work, row, 'checked', section=section,
                                             multiplier=multiplier, explicit=zeros)
                        assert agrees_zero(zero_actual, zero_reference), 'checked zero geometry: '+section
                        computed = {t:multiplier*v for t,v in expected(row,cards[p]).items()}
                        negative_actual = sample(executable, work, row, 'checked', section=section,
                                                 multiplier=multiplier, explicit=negatives)
                        assert agrees(negative_actual, computed), 'checked negative geometry: '+section
                        for case, geometry, reference, measured in (
                                ('zero', zeros, zero_reference, zero_actual),
                                ('negative', negatives, computed, negative_actual)):
                            results.append(dict(case=case, section=section, polarity=p, nf=nf, m=multiplier,
                                                geometry=geometry, expected_ff=reference, measured_ff=measured))
                        if nf==3 and multiplier==3:
                            bad = sample(executable,work,row,'checked','ignored',section,multiplier,values)
                            controls[p+'-'+section+'-ignored-explicit'] = not agrees(bad,wanted)
                            bad_zero = sample(executable,work,row,'checked','zero-select',section,multiplier,zeros)
                            controls[p+'-'+section+'-zero-select'] = not agrees_zero(bad_zero,zero_reference)
    write_json(work/'explicit.json', results)
    return results, controls


def run(work):
    executable = Path(os.environ['TOOLS_PREFIX'])/'bin/ngspice'
    banner = timed_run([executable, '--version'], work/'ngspice-version.log', mode='version',
                       capture_output=True, text=True, check=True, timeout=VERSION_HANG_GUARD_S).stdout
    found = re.search(r'ngspice-([0-9.]+)', banner)
    if found is None or found[1] != '44.2':
        raise ValueError('pinned ngspice 44.2 is required')
    version = found[1]
    for name in ('zpdk45.lib', 'zpdk45_mc.lib', 'zpdk45_corner.lib'):
        assert_distances((ROOT/'models/lib'/name).read_text())
    prepare(work)
    cards = parse_library((ROOT/'models/lib/zpdk45.lib').read_text())
    rows = []
    for polarity in 'np':
        for width in WIDTHS:
            for nf in FINGERS:
                row = measure(polarity+'fet_core', width, nf)
                row['expected_ff'] = expected(row, cards[polarity])
                row['measured_ff'] = {form:sample(executable, work, row, form) for form in ('checked','direct')}
                row['shortfall'] = {form:error(values, row['expected_ff']) for form,values in row['measured_ff'].items()}
                rows.append(row)
    write_json(work/'measurements.json', rows)
    assert all(agrees(r['measured_ff']['checked'], r['expected_ff']) for r in rows), 'checked geometry'
    threshold = float(dimensions()['lobe'])*1e9
    assert all(agrees(r['measured_ff']['direct'], r['expected_ff']) for r in rows if r['w_nm'] >= threshold), 'direct geometry'
    facts = json.loads(FACTS.read_text())
    assert facts['relative_shortfall_rounding'] == ROUNDING
    assert facts['contact_lobe_width_nm'] == threshold
    assert len(facts['rows']) == len(WIDTHS)*2
    actual = []
    for p in 'np':
        for w in WIDTHS:
            value = max(v for r in rows if r['device'][0]==p and r['w_nm']==w for v in r['shortfall']['direct'].values())
            actual.append(dict(polarity=p, width_nm=w, maximum_relative_shortfall=value))
    ratios = [dict(polarity=r['device'][0], width_nm=r['w_nm'], nf=r['nf'],
                   source_drain_ratio=r['measured_ff']['checked']['S']/r['measured_ff']['checked']['D'])
              for r in rows if r['w_nm'] == 1000 and r['nf'] == 2]
    write_json(work/'facts.json', dict(relative_shortfall_rounding=ROUNDING,
               contact_lobe_width_nm=threshold, rows=actual, two_finger_ratios=ratios))
    for a,b in zip(ratios, facts['two_finger_ratios'], strict=True):
        assert {k:v for k,v in a.items() if k != 'source_drain_ratio'} == {
            k:v for k,v in b.items() if k != 'source_drain_ratio'}
        assert abs(a['source_drain_ratio']-b['source_drain_ratio']) <= ROUNDING, 'two-finger ratio'
    for a,b in zip(actual, facts['rows']):
        assert (a['polarity'],a['width_nm']) == (b['polarity'],b['width_nm'])
        assert abs(a['maximum_relative_shortfall']-b['maximum_relative_shortfall']) <= ROUNDING, 'direct shortfall'
    path = probe_folder(work, rows[0], 'direct')/'ac.dat'
    header, data = path.read_text().split('\n', 1)
    labels = header.split()
    labels[-2], labels[-1] = labels[-1], labels[-2]
    try:
        read_ac_table(' '.join(labels)+'\n'+data, path)
    except ACColumnMismatch:
        controls = {'ac-swapped-reference-labels': True}
    else:
        controls = {'ac-swapped-reference-labels': False}
    for p in 'np':
        row = next(r for r in rows if r['device'][0]==p and r['w_nm']==1000 and r['nf']==1)
        changed = expected(measure(p+'fet_core',1000,1,lengthen=True), cards[p])
        for form in ('checked','direct'):
            controls[p+'-'+form+'-layout'] = not agrees(row['measured_ff'][form], changed)
            controls[p+'-'+form+'-old'] = not agrees(sample(executable,work,row,form,'old'), row['expected_ff'])
            if form == 'checked':
                # Use precisely the assertion exercised on the shipped libraries.
                controls[p+'-'+form+'-distance'] = all(not distance_matches(
                    (work/'distance'/name).read_text()) for name in
                    ('zpdk45_mc.lib', 'zpdk45_corner.lib'))
            else:
                controls[p+'-'+form+'-distance'] = not agrees(
                    sample(executable,work,row,form,'distance'), row['expected_ff'])
        explicit = sample(executable,work,row,'explicit')
        ref = {'totals': {t:dict(area_um2=a, isolation_um=per-1,gate_um=1)
                           for t,a,per in (('S',2,8),('D',3,10))}}
        assert agrees(explicit,expected(ref,cards[p])), 'explicit override'
        for section in ('ff','ss','fs','sf','tt_mc'):
            for w,nf in ((90,2),(1000,3)):
                extra = measure(p+'fet_core',w,nf)
                value = sample(executable,work,extra,'checked',section=section,multiplier=3)
                assert agrees(value,{t:3*v for t,v in expected(extra,cards[p]).items()}), 'corner/count geometry'
    explicit, ignored = explicit_cases(executable, work, cards)
    controls.update(ignored)
    hvt_counts = {}
    selected = release.kit_version(ROOT/'tech')
    if selected >= (6, 0):
        controls.update(hvt_cases(executable, work/'hvt', selected))
        hvt_counts['hvt_terminal_comparisons'] = 4
    write_json(work/'controls.json', controls)
    assert all(controls.values()), 'undetected control'
    from checks.models.junction import dc, cells
    cells.report(work)
    dc_cases = dc.run(executable, work/'dc')
    return dict(counts=dict(dc_cases=dc_cases, layout_cases=len(rows), terminal_comparisons=4*len(rows),
                            explicit_cases=len(explicit), explicit_terminal_comparisons=2*len(explicit),
                            negative_controls=len(controls), **hvt_counts), tool_versions=dict(ngspice=version))


if __name__ == '__main__':
    raise SystemExit(main('models/junction', run))
