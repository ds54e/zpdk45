# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Qualification card of the twelve high-threshold standard cells.

Layout: the vth markers clear PRJ.VTH.1, PRJ.VTH.2 and PRJ.VTH.3 in the project DRC
while the cells abut standard-threshold neighbours, and LVS recognises the guarded
nfet_hvt_x and pfet_hvt_x devices. Electrical: ngspice at tt, ss and ff measures the
mean off-state supply current and the propagation delay of every cell and its
standard-threshold twin. The high-threshold cell must leak less and be slower at
every corner.

Model binding: the high-threshold cells are simulated with the bare nfet_hvt and
pfet_hvt cards of models/fit/v21_temp/zpdk45_hvt.lib, which has a tt section only.
Supply voltage and temperature of every corner come from tech/pvt.json (tt 1.0 V and
27 C, ss 0.9 V and 125 C, ff 1.1 V and -40 C), and the card's own temperature
parameters act at those temperatures. The ss and ff sections are derived, not
published: the tt cards run with the global threshold shifts of the standard-threshold
ss and ff corners of models/lib/zpdk45_corner.lib applied as delvto instance
parameters. The standard-threshold twins use the shipped zpdk45_mc.lib (tt) and
zpdk45_corner.lib (ss, ff) at the same supply and temperature. The guarded
nfet_hvt_x and pfet_hvt_x subcircuits carry their own cards and serve LVS only.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from itertools import product
import json
from math import isfinite
from pathlib import Path
import re
import tempfile

from checks.common import job_budget, single_thread_env
from checks.evidence_schema import validate_receipt
from generators.digital.liberty.config import contracts, corner_cdl
from generators.digital.stdcells import hvt_library as hvt
from generators.digital.stdcells.gds import write_gds
from generators.digital.stdcells.generate import abut, build, cdl
from generators.klayout import generate
from generators.klayout.manifest import executable
from generators.pcells.tapvia import ROOT
from tools.zpdk45_drc import report_counts, run_tool

CONSUMER_GATE = 'v50-digital-hvt-stdcells'
LIMIT_IDS = ['limit.high-threshold-transistors', 'limit.standard-cells-and-technology-lef',
             'limit.leakage-currents']
CORNERS = ('tt', 'ss', 'ff')
# Each leakage vector is held long enough for series-stack nodes to settle (the slowest tail is a few ns
# for the high-threshold cells) and averaged over the last fifth of the hold, so it is a steady-state value.
HOLD, EDGE, LOAD_FF = 200e-9, 50e-12, 2
STEP = {'leak': 20e-12, 'delay': 2e-12}
LIB = ROOT/'models/lib'
TOOL_SECONDS = 600
HVT_MODEL = ROOT/'models/fit/v21_temp/zpdk45_hvt.lib'
COLUMNS = ('ioff_a_svt', 'ioff_a_hvt', 'tpd_s_svt', 'tpd_s_hvt')


def _run(argv, cwd, seconds=TOOL_SECONDS):
    """Run a tool; at the deadline the whole process tree is stopped and reaped."""
    env = single_thread_env(extra={'QT_QPA_PLATFORM': 'offscreen'})
    return run_tool(argv, timeout=seconds, cwd=cwd, env=env, capture_output=True, text=True)


def conditions():
    """Supply voltage, temperature and standard-threshold delvto shifts of each corner."""
    pvt = json.loads((ROOT/'tech/pvt.json').read_text())['corners']
    library = (LIB/'zpdk45_corner.lib').read_text()
    found = {}
    for name in CORNERS:
        shifts = {'n': 0.0, 'p': 0.0}
        if name != 'tt':
            body = re.search(rf'(?ms)^\.lib {name}\n(.*?)^\.endl {name}\n', library)[1]
            for polarity in shifts:
                shifts[polarity] = float(re.search(
                    rf'M1 d g s b zpdk45_{polarity}fet_core .*?delvto=(\S+)', body)[1])
        found[name] = dict(vdd=float(pvt[name]['core_v']), temp_c=float(pvt[name]['temperature_c']['nom']),
                           delvto_n=shifts['n'], delvto_p=shifts['p'])
    return found


def hvt_netlist(name, corner, cell=None):
    """Simulation netlist of the high-threshold cell built for LVS (`cell`, by default `hvt.build_hvt(name)`).

    Nets, devices, dimensions and junction geometry come from that cell; each device is bound to the bare
    hvt card of the named model library with the corner shifts as delvto.
    """
    cond = conditions()[corner]
    cell = hvt.build_hvt(name) if cell is None else cell
    base = hvt.base_name(name)
    text = cdl(replace(cell, name=base))
    lines, count = [], 0
    for line in text.splitlines():
        match = re.match(r'(M\S+(?: \S+){4} )([np])fet_hvt(\s.*)?$', line)
        if match:
            line = f'{match[1]}{match[2]}fet_hvt{match[3] or ""} delvto={cond["delvto_" + match[2]]:.6g}'
            count += 1
        lines.append(line)
    if count != len(cell.devices):
        raise ValueError(f'{name}: unbound transistor in the simulation netlist')
    return '\n'.join(lines).replace(f' {base} ', f' {name} ').replace(f'.ends {base}', f'.ends {name}') + '\n'


def model_line(vt, corner):
    if vt == 'hvt':
        return f'.lib "{HVT_MODEL}" tt'
    return f'.lib "{LIB/"zpdk45_mc.lib"}" tt' if corner == 'tt' else f'.lib "{LIB/"zpdk45_corner.lib"}" {corner}'


def _pwl(events, vdd, initial=0):
    points, level = [(0, initial)], initial
    for time, value in events:
        if value != level:
            points += [point for point in ((time, level), (time+EDGE, value)) if point != points[-1]]
            level = value
    return 'PWL(' + ' '.join(f'{t:.6g} {v*vdd:.6g}' for t, v in points) + ')'


def leakage_vectors(spec):
    pins = spec['inputs']
    if 'sequential' in spec:  # Store both data values with the clock low and high.
        return [dict(D=data, CLK=clk) for data, clk in ((0, 0), (1, 0), (1, 1), (0, 1))]
    return [dict(zip(pins, bits)) for bits in product((0, 1), repeat=len(pins))]


def deck(name, spec, kind, vt, corner, work):
    """One ngspice deck of the transistor-level cell at the supply and temperature of the corner."""
    cell = name + (hvt.SUFFIX if vt == 'hvt' else '')
    cond = conditions()[corner]
    vdd, half = cond['vdd'], cond['vdd']/2
    netlist = f'{cell}.{corner}.sim.cdl' if vt == 'hvt' else f'{cell}.cdl'
    pins = [*spec['inputs'], spec['output'], 'VDD', 'VSS']
    out = spec['output']
    waves, measures = {p: [] for p in spec['inputs']}, []
    if kind == 'leak':
        vectors = leakage_vectors(spec)
        for k, vector in enumerate(vectors):
            start = k*HOLD
            window = f'from={(k+.8)*HOLD:.6g} to={(k+1)*HOLD:.6g}'
            if 'sequential' in spec:
                # Set D before the rising edge and hold it through the final CLK level.
                waves['D'].append((start+1e-9, vector['D']))
                waves['CLK'] += [(start, 0), (start+2e-9, 1), (start+4e-9, 0), (start+6e-9, vector['CLK'])]
                measures.append(f'.meas tran q{k} avg v({out}) {window}')
            else:
                for pin, value in vector.items():
                    waves[pin].append((start, value))
            measures.append(f'.meas tran il{k} avg i(VDD) {window}')
        stop = len(vectors)*HOLD
    elif 'sequential' in spec:
        for t, pin, value in ((1, 'CLK', 1), (3, 'CLK', 0), (3.5, 'D', 1), (5, 'CLK', 1), (7, 'CLK', 0),
                              (7.5, 'D', 0), (9, 'CLK', 1), (11, 'CLK', 0)):
            waves[pin].append((t*1e-9, value))
        for label, start, edge in (('rise', 4, 'rise'), ('fall', 8, 'fall')):
            measures.append(f'.meas tran d{label} trig v(CLK) val={half:.6g} rise=1 td={start}n '
                            f'targ v({out}) val={half:.6g} {edge}=1 td={start}n')
        stop = 12e-9
    else:
        arc = spec['arcs'][0]
        for pin, value in arc['side'].items():
            waves[pin].append((0, value))
        waves[arc['source']] += [(1e-9, 1), (3e-9, 0)]
        same, flip = ('rise', 'fall') if arc['positive'] else ('fall', 'rise')
        measures += [f'.meas tran drise trig v({arc["source"]}) val={half:.6g} rise=1 targ v({out}) val={half:.6g} {same}=1',
                     f'.meas tran dfall trig v({arc["source"]}) val={half:.6g} fall=1 targ v({out}) val={half:.6g} {flip}=1']
        stop = 5e-9
    lines = ['High-threshold standard-cell card', f'.include "{(Path(work)/netlist).as_posix()}"',
             model_line(vt, corner), f'VDD VDD 0 {vdd}', 'VSS VSS 0 0.0', f'.temp {cond["temp_c"]:.6g}',
             '.options tnom=27',
             '.options reltol=1e-4 abstol=1e-15 gmin=1e-15 chgtol=1e-18']
    lines += [f'V{p} {p} 0 {_pwl(w, vdd)}' for p, w in waves.items()]
    lines += [f'Xdut {" ".join(pins)} {cell}', f'Cload {out} 0 {LOAD_FF}f',
              f'.tran {STEP[kind]:.6g} {stop:.6g} 0 {STEP[kind]:.6g}', *measures, '.end', '']
    return '\n'.join(lines)


def measure(name, spec, vt, corner, work):
    """Mean off-state supply current in A and mean propagation delay in s."""
    values = {}
    for kind in ('leak', 'delay'):
        path = Path(work)/f'{name}-{vt}-{corner}-{kind}.sp'
        path.write_text(deck(name, spec, kind, vt, corner, work))
        run = _run([executable('ngspice'), '-n', '-Dno_spinit', '-b', path.name], work, 120)
        found = dict(re.findall(r'(?m)^(\w+)\s*=\s*(\S+)', run.stdout))
        if run.returncode or re.search(r'(?im)^\s*(?:error|fatal)\b', run.stdout + run.stderr):
            raise ValueError(f'{path.name}: ngspice failed')
        if kind == 'leak':
            vectors = leakage_vectors(spec)
            if 'sequential' in spec:
                vdd = conditions()[corner]['vdd']
                for k, vector in enumerate(vectors):
                    target = vector['D']
                    raw = found.get(f'q{k}', 'failed')
                    if raw == 'failed':
                        raise ValueError(f'{path.name}: missing settled Q measurement q{k}')
                    q = float(raw)
                    latched = q > 0.9*vdd if target else q < 0.1*vdd
                    if not isfinite(q) or not latched:
                        raise ValueError(f'{path.name}: q{k}={q:g} V, expected Q={target} with CLK={vector["CLK"]}')
            currents = [-float(v) for k, v in found.items() if re.fullmatch(r'il\d+', k)]
            if len(currents) != len(vectors):
                raise ValueError(f'{path.name}: missing leakage measurement')
            values['ioff_a'] = sum(currents)/len(currents)
        else:
            delays = [float(found[k]) for k in ('drise', 'dfall') if k in found and found[k] != 'failed']
            if len(delays) != 2:
                raise ValueError(f'{path.name}: missing delay measurement')
            values['tpd_s'] = sum(delays)/2
    return values


def write_netlists(work, names, corners=CORNERS):
    for name in names:
        base = hvt.base_name(name)
        (Path(work)/(base+'.cdl')).write_text(corner_cdl(cdl(build(base)), 'tt'))
        for corner in corners:
            (Path(work)/f'{name}.{corner}.sim.cdl').write_text(hvt_netlist(name, corner))


def characterise(work, names=hvt.NAMES, corners=CORNERS):
    """table[cell][corner] = svt and hvt currents and delays."""
    write_netlists(work, names, corners)
    specs = contracts(tuple(hvt.base_name(n) for n in names))
    jobs = [(n, hvt.base_name(n), vt, c) for n in names for c in corners for vt in ('svt', 'hvt')]
    with ThreadPoolExecutor(max_workers=job_budget()) as pool:
        results = list(pool.map(lambda j: measure(j[1], specs[j[1]], j[2], j[3], work), jobs))
    table = {n: {c: {} for c in corners} for n in names}
    for (n, _, vt, c), values in zip(jobs, results, strict=True):
        table[n][c].update({f'{key}_{vt}': value for key, value in values.items()})
    return table


def judge(table, cells=None, corners=None):
    """Failures of the monotone rule: HVT leaks less and is slower, for every cell and corner.

    With `cells` and `corners` the table must hold exactly those cells and corners, each
    with four finite measurements; without them only the rows present are judged.
    """
    failures = []
    if cells is not None and set(table) != set(cells):
        failures.append(f'Cells measured {sorted(table)} differ from the locked cells {sorted(cells)}')
    for name, by_corner in table.items():
        if corners is not None and set(by_corner) != set(corners):
            failures.append(f'{name}: corners measured {sorted(by_corner)} differ from {sorted(corners)}')
        for corner, row in by_corner.items():
            values = [row.get(key) for key in COLUMNS]
            if not all(type(v) in (int, float) and isfinite(v) for v in values):
                failures.append(f'{name} {corner}: a leakage or delay measurement is missing')
                continue
            if not 0 < row['ioff_a_hvt'] < row['ioff_a_svt']:
                failures.append(f'{name} {corner}: I_off_HVT is not below I_off_SVT')
            if not 0 < row['tpd_s_svt'] < row['tpd_s_hvt']:
                failures.append(f'{name} {corner}: t_pd_HVT is not above t_pd_SVT')
    return failures


def svt_as_hvt(table):
    """Negative control: every high-threshold entry is replaced by its standard-threshold value."""
    def swap(row):
        if all(key in row for key in ('ioff_a_svt', 'tpd_s_svt')):
            return {**row, 'ioff_a_hvt': row['ioff_a_svt'], 'tpd_s_hvt': row['tpd_s_svt']}
        return dict(row)
    return {n: {c: swap(row) for c, row in corners.items()} for n, corners in table.items()}


def layout_rows(names):
    cells = [hvt.build_hvt(n) for n in names]
    gap = hvt.rules_nm()['PRJ.VTH.2']
    # The control sits half the rule distance away; a stray marker exactly at the rule is legal.
    return {'clean': hvt.place(cells), 'gap_20nm': hvt.place(cells, fault=2*gap),
            'gap_10nm': hvt.place(cells, fault=gap)}, cells


def _batch(script, entries, work, name):
    manifest, summary = Path(work)/f'{name}.json', Path(work)/f'{name}-summary.json'
    summary.unlink(missing_ok=True)
    manifest.write_text(json.dumps(entries))
    argv = [executable('python'), ROOT/'tools'/script, '--batch', manifest.name, '--summary', summary.name]
    run = _run(argv, work)
    if not summary.is_file():
        raise ValueError(f'{script}: no summary ({run.stderr[-300:]})')
    rows = {row['id']: row for row in json.loads(summary.read_text())}
    if list(rows) != [entry['id'] for entry in entries]:
        raise ValueError(f'{script}: summary does not list every requested entry')
    return rows


def check_layout(work, names=hvt.NAMES):
    """DRC rows and LVS cells; returns the receipt metrics and the verdict of each control.

    Every call works in a fresh subdirectory of `work`, so a report or summary left by an
    earlier run is never read: a batch that writes nothing fails closed.
    """
    Path(work).mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix='layout-', dir=work))
    rows, cells = layout_rows(names)
    doc = generate.load_tech()
    for key, row in rows.items():
        write_gds(row, work/f'row_{key}.gds')
    entries = [dict(id=k, layout=f'row_{k}.gds', report=f'row_{k}.lyrdb') for k in rows]
    drc = _batch('zpdk45_drc.py', entries, work, 'drc')
    violations = {}
    for key in rows:
        if drc[key]['status'] == 'error':
            raise ValueError(f'DRC {key}: {drc[key]["error"]}')
        markers, density = report_counts(work/f'row_{key}.lyrdb', doc)
        # A zero count counts only when the executed deck had the category at all.
        if any(f'<name>{rule}</name>' not in (work/f'row_{key}.lyrdb').read_text() for rule in
               ('PRJ.VTH.1', 'PRJ.VTH.2', 'PRJ.VTH.3')):
            raise ValueError('The DRC report lacks a PRJ.VTH category')
        violations[key] = {k: v for k, v in markers.items() if v and k not in density}
    lvs = []
    for cell in cells:
        write_gds(abut(cell), work/f'{cell.name}.gds')
        (work/f'{cell.name}.cdl').write_text(hvt.cdl_hvt(cell))
        lvs.append(dict(id=cell.name, layout=f'{cell.name}.gds', netlist=f'{cell.name}.cdl',
                        cell=cell.name, report=f'{cell.name}.lvsdb'))
    # A layout drawn with vth against a netlist of standard-threshold devices must not match.
    probe = cells[0]
    (work/'svt_reference.cdl').write_text(
        (work/f'{probe.name}.cdl').read_text().replace('_hvt_x', '_core_x'))
    lvs.append(dict(lvs[0], id='svt_reference', netlist='svt_reference.cdl', report='svt_reference.lvsdb'))
    status = {k: v['status'] for k, v in _batch('zpdk45_lvs.py', lvs, work, 'lvs').items()}
    return dict(violations=violations, lvs=status, gap_nm=hvt.marker_gap_nm(rows['clean']),
                widths=min(hvt.min_marker_width_nm(c) for c in cells))


def card(work=None, names=hvt.NAMES, corners=CORNERS):
    """Run the whole qualification and return a validated receipt.

    The consumer gate is earned only for the locked cells and corners, with a complete
    measurement of each and an LVS result for each; any other coverage gives FAIL.
    """
    with tempfile.TemporaryDirectory() as scratch:
        work = Path(work or scratch)
        layout = check_layout(work, names)
        table = characterise(work, names, corners)
        raw = [p.name for p in work.rglob('*.raw')]
        return qualify(layout, table, raw, names, corners)


def qualify(layout, table, raw, names=hvt.NAMES, corners=CORNERS):
    """Receipt from the layout and electrical results; every result is judged, none is assumed."""
    rules = hvt.rules_nm()
    failures = []
    if tuple(names) != hvt.NAMES or tuple(corners) != CORNERS:
        failures.append(f'Partial coverage: {len(names)} cells and {len(corners)} corners '
                        f'of the locked {len(hvt.NAMES)} cells and {len(CORNERS)} corners')
    failures += judge(table, hvt.NAMES, CORNERS)
    drc = layout['violations']
    for row in ('clean', 'gap_20nm'):
        if row not in drc:
            failures.append(f'DRC row {row} was not run')
        elif drc[row]:
            failures.append(f'DRC violations in the {row} row: {drc[row]}')
    lvs = layout['lvs']
    if set(lvs) != {*hvt.NAMES, 'svt_reference'}:
        failures.append(f'LVS inventory {sorted(lvs)} differs from the locked cells and the svt reference')
    failures += [f'LVS {k}: {lvs.get(k, "not run")}, expected match' for k in hvt.NAMES if lvs.get(k) != 'match']
    reference = lvs.get('svt_reference')
    if reference != 'mismatch':
        failures.append(f'LVS svt_reference: {reference}, expected mismatch')
    if layout['gap_nm'] < rules['PRJ.VTH.2'] or layout['widths'] < rules['PRJ.VTH.1']:
        failures.append('A marker is narrower or closer to svt than the project rule')
    if raw:
        failures.append('Raw waveforms were left on disk')
    swapped = 'FAIL' if any(' is not ' in f for f in judge(svt_as_hvt(table))) else 'PASS'
    close = 'FAIL' if set(drc.get('gap_10nm', {})) == {'PRJ.VTH.2'} else 'PASS'
    # A comparison that did not complete is inconclusive, not a detected fault.
    wrong_device = {'mismatch': 'FAIL', 'match': 'PASS'}.get(reference, 'INCONCLUSIVE')
    controls = [dict(control_id=k, expected='FAIL', observed=v, passed=v == 'FAIL')
                for k, v in (('svt_as_hvt', swapped), ('prj_vth_2_gap_10nm', close),
                             ('lvs_svt_reference_for_hvt_layout', wrong_device))]
    failures += [f'negative control {c["control_id"]} did not fail as required' for c in controls if not c['passed']]
    verdict = 'FAIL' if failures else 'PASS'
    rows = [r for by_corner in table.values() for r in by_corner.values()
            if all(type(r.get(k)) in (int, float) and isfinite(r[k]) and r[k] > 0 for k in COLUMNS)]
    ratios = [(r['ioff_a_svt']/r['ioff_a_hvt'], r['tpd_s_hvt']/r['tpd_s_svt']) for r in rows] or [(0.0, 0.0)]
    receipt = dict(
        schema_version=1, case_id='hvt_stdcell_card', domain='digital', verdict=verdict,
        summary=(f'{len(table)} high-threshold cells at {len(corners)} corners: '
                 + ('layout clean, LVS matched, leakage lower and delay higher everywhere.' if not failures
                    else '; '.join(failures[:5]))),
        metrics=dict(cells=len(table), corners=len({c for by_corner in table.values() for c in by_corner}),
                     min_ioff_ratio_svt_over_hvt=min(r[0] for r in ratios),
                     min_tpd_ratio_hvt_over_svt=min(r[1] for r in ratios), min_vth_to_svt_gap_nm=layout['gap_nm'],
                     min_vth_width_nm=layout['widths'], prj_vth_2_nm=rules['PRJ.VTH.2'],
                     prj_vth_1_nm=rules['PRJ.VTH.1'],
                     drc_violations_clean_rows=sum(len(drc.get(k, {})) for k in ('clean', 'gap_20nm')),
                     lvs_cells_matched=sum(lvs.get(k) == 'match' for k in hvt.NAMES), raw_waveform_files=len(raw)),
        limit_ids=LIMIT_IDS, levers=[] if verdict == 'PASS' else failures[:5], indistinguishable_candidates=[],
        next_best_probe=None, consumer_gate=CONSUMER_GATE, negative_controls=controls,
        table=table, model_file='models/fit/v21_temp/zpdk45_hvt.lib', conditions=conditions(),
        corner_note=('The high-threshold model has a tt section only. ss and ff run its tt cards at the supply and '
                     'temperature of tech/pvt.json with the standard-threshold global threshold shifts of '
                     'models/lib/zpdk45_corner.lib applied as delvto; they are derived, not published, corners.'))
    return validate_receipt(receipt)
