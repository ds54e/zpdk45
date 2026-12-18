#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Native standard-cell DRC, command LVS and persisted-view agreement."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import importlib.metadata
import json
import os
import re
import subprocess
from env.check_tools import guarded_run, rejected_output_notes
from env.lock import load_lock
from checks.common import ROOT, main, CheckFailure, write_json, job_budget
from generators.digital.flow.kit_select import uses_euler
from generators.digital.library import EULER_NAMES
from generators.klayout import release
from generators.digital.stdcells.generate import ALL_NAMES, abut, build, negative, topology
from generators.digital.stdcells.gds import write_gds
from generators.klayout import generate
from generators.klayout.manifest import executable, validate_manifest, check_python, check_version
from tools.zpdk45_drc import report_counts, report_complete
from tools.zpdk45_lvs import lvs_message
from checks.cells.candidates.routing import route
from checks.cells.fixtures import row, swapped_input, three_fingers, moved_pin
from checks.cells.oracle import check_lef
from checks.cells.views import check_views
from checks.cells.verilog import run as check_verilog
from checks.cells import euler


# OpenROAD version startup took 0.039 s.
OPENROAD_VERSION_HANG_SECONDS = 60
# The slowest per-cell DRC or LVS command took 2.699 s with two processes.
CELL_LAYOUT_HANG_SECONDS = 60


def lvs_count_key(cell):
    """Rail-only matching proves no transistor connectivity or parameters."""
    return 'LVS_cells_with_devices_matched' if cell.devices else 'LVS_rail_only_cells_matched'


def count_completed(counts, record, cells):
    """Count successful clean fixtures separately from deliberate faults."""
    if record['control']:
        counts['controls_detected'] += 1
    elif record['kind']=='lvs':
        key = lvs_count_key(cells[record['identity']])
        counts[key] += 1
    elif record['identity'].startswith('ROW_'):
        counts['rows_DRC_clean'] += 1
    else:
        counts['DRC_clean'] += 1
    if not record['control']:
        counts['density_warnings'] += record['density_warnings']


def execute_layout(job, out, deck, doc):
    kind, identity, master, layout, netlist, control = job
    report = out/(identity+('.lyrdb' if kind=='drc' else '.lvsdb'))
    argv = [executable('python'),ROOT/'tools'/('zpdk45_'+kind+'.py'),
            '--layout',layout,'--report',report]
    if kind == 'lvs':
        argv += ['--netlist',netlist,'--cell',master]
    result = guarded_run(argv, operation=f'{identity} cell {kind.upper()}', capture_output=True, text=True,
                         timeout=CELL_LAYOUT_HANG_SECONDS, fresh=(report,), expected_exit=int(control),
                         env={**os.environ,'QT_QPA_PLATFORM':'offscreen'})
    (out/(identity+'-'+kind+'.log')).write_text(result.stdout+'\n'+result.stderr)
    try:
        return validate_layout(job, report, deck, doc, result.returncode, result.stdout)
    except RuntimeError as error:
        # Preserve the single-case helper's check failure contract.
        raise AssertionError(str(error)) from error


def validate_layout(job, report, deck, doc, returncode, stdout):
    kind, identity, _, _, _, control = job
    if returncode != int(control):
        raise RuntimeError('. '.join((
            f'{identity}: unexpected {kind} exit', *rejected_output_notes(report, relative_to=ROOT))))
    if not report.is_file() or not report.stat().st_size:
        raise RuntimeError(f'{identity}: missing report')
    warnings = 0
    if kind == 'drc':
        report_complete(report,deck,doc)
        markers, density = report_counts(report,doc)
        violations = {k:v for k,v in markers.items() if v and k not in density}
        if set(violations) != ({'POLY.2'} if control else set()):
            raise RuntimeError(f'{identity}: unexpected DRC violations {violations}')
        warnings = sum(v for k,v in markers.items() if k in density)
    else:
        expected = 'LVS: mismatch' if control else 'LVS: match'
        if expected not in stdout:
            raise RuntimeError(f'{identity}: missing LVS result')
    return dict(kind=kind, identity=identity, control=control, density_warnings=warnings)


def layout_batches(jobs, budget):
    for kind in ('drc', 'lvs'):
        selected = sorted((job for job in jobs if job[0] == kind), key=lambda job: job[1])
        slots = min(budget, len(selected))
        for index in range(slots):
            yield kind, index, selected[index::slots]


def execute_layout_batch(kind, index, jobs, out, deck, doc):
    """Supervise each batch process and retain its reports."""
    manifest = out/f'{kind}-batch-{index}.json'
    summary = out/f'{kind}-batch-{index}-summary.json'
    suffix = '.lyrdb' if kind == 'drc' else '.lvsdb'
    entries = []
    for _, identity, master, layout, netlist, _ in jobs:
        entry = dict(id=identity, layout=str(layout), report=str(out/(identity+suffix)))
        if kind == 'lvs':
            entry.update(netlist=str(netlist), cell=master)
        entries.append(entry)
    write_json(manifest, entries)
    reports = [Path(entry['report']) for entry in entries]
    # The watchdog can keep rejected outputs, but must never restore old reports.
    for report in reports:
        report.unlink(missing_ok=True)
    operation = f'{kind.upper()} cell batch {index}'
    statuses = ('clean', 'violation', 'error') if kind == 'drc' else ('match', 'mismatch', 'error')
    outcomes = {}

    def read_summary(result):
        (out/f'{kind}-batch-{index}.log').write_text(result.stdout+'\n'+result.stderr)
        if not summary.is_file():
            raise RuntimeError(f'{operation}: missing fresh summary')
        rows = json.loads(summary.read_text())
        if not isinstance(rows, list) or len(rows) != len(entries):
            raise RuntimeError(f'{operation}: incomplete summary')
        for entry, row in zip(entries, rows, strict=True):
            if (not isinstance(row, dict) or set(row) != {'id', 'status', 'returncode', 'report', 'error'}
                    or row['id'] != entry['id'] or row['report'] != entry['report']):
                raise RuntimeError(f'{operation}: wrong entry')
            code = row['returncode']
            if type(code) is not int or not 0 <= code <= 2 or row['status'] != statuses[code]:
                raise RuntimeError(f'{operation}: invalid entry outcome')
            error = row['error']
            if not (isinstance(error, str) and error if code == 2 else error is None):
                raise RuntimeError(f'{operation}: invalid error')
            outcomes[row['id']] = row
        if result.returncode != max(row['returncode'] for row in rows):
            raise RuntimeError(f'{operation}: unexpected batch exit')

    argv = [executable('python'), ROOT/'tools'/f'zpdk45_{kind}.py', '--batch', manifest, '--summary', summary]
    guarded_run(argv, operation=operation, capture_output=True, text=True, validate=read_summary,
                timeout=max(CELL_LAYOUT_HANG_SECONDS, len(jobs)*CELL_LAYOUT_HANG_SECONDS),
                fresh=(summary, *reports), expected_exit=None, require_outputs=False,
                env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen', 'OMP_NUM_THREADS': '1'})
    records = []
    for job, report in zip(jobs, reports, strict=True):
        identity = job[1]
        row = outcomes[identity]
        try:
            message = row['error'] or (lvs_message(row['status']) if kind == 'lvs' else row['status'])
            (out/f'{identity}-{kind}.log').write_text(message+'\n')
            if row['error'] is not None:
                raise RuntimeError(f'{identity}: {row["error"]}')
            records.append(validate_layout(job, report, deck, doc, row['returncode'], message))
        except Exception as exc:
            records.append(dict(kind=kind, identity=identity, error=str(exc) or type(exc).__name__))
    return records


def run(out):
    manifest = validate_manifest()
    check_python(manifest)
    version = importlib.metadata.version('klayout')
    check_version(version, manifest['tools']['klayout']['version'])
    pins = next(pin for pin in load_lock() if pin['name'] == 'openroad')
    road = guarded_run([executable('openroad'), '-version'], operation='OpenROAD version probe',
                       text=True, capture_output=True, check=True,
                       timeout=OPENROAD_VERSION_HANG_SECONDS).stdout.strip()
    check_version(road, pins['components']['openroad']['version'])
    versions = {'klayout': version, 'openroad': road}
    # The selected release names the expected cells; an installed tree cannot lower them.
    compact = uses_euler(release.kit_version())
    names = EULER_NAMES if compact else ALL_NAMES
    view_check = euler.check_views if compact else check_views
    counts = dict(cells=len(names), DRC_clean=0, rows_DRC_clean=0,
                  LVS_cells_with_devices_matched=0, LVS_rail_only_cells_matched=0,
                  views_matched=0, controls_detected=0, density_warnings=0)
    errors = []
    library = ROOT/'build/pdk/libs.ref/zpdk45_std'
    try:
        verilog_counts, versions['yosys'] = check_verilog(out/'verilog', library, compact=compact)
        counts.update(verilog_counts)
    except (AssertionError, ValueError, subprocess.TimeoutExpired) as exc:
        errors.append(str(exc) or type(exc).__name__)
    cells = euler.expected_cells() if compact else {name:build(name) for name in ALL_NAMES}
    def abutted(cell):
        return euler.join((cell, cells['TAPCELL_X1']), cell.name) if compact else abut(cell)
    (euler.check_lef if compact else check_lef)((library/'lef/zpdk45_std.lef').read_text(), tuple(cells.values()))
    for name, cell in cells.items():
        view_check(library/'gds'/(name+'.gds'), (library/'lef'/(name+'.lef')).read_text(),
                   (library/'cdl'/(name+'.cdl')).read_text(), cell)
        counts['views_matched'] += 1
        write_gds(abutted(cell) if name != 'TAPCELL_X1' else cell, out/(name+'.gds'))
    inv = (library/'lef/INV_X1.lef').read_text()
    tiehi = (library/'lef/TIEHI.lef').read_text()
    mux = (library/'lef/MUX2_X1.lef').read_text()
    gate_pins = (r'(?m)(^  PIN (?:A|S)\n    DIRECTION INPUT ;\n    USE SIGNAL ;\n'
                 r'    ANTENNAGATEAREA )(\S+)')
    first, second = (match[2] for match in re.finditer(gate_pins, mux))
    swapped_areas = {first: second, second: first}
    swapped = re.sub(gate_pins, lambda m: m[1]+swapped_areas[m[2]], mux)
    false_diffusion = tiehi.replace('    USE SIGNAL ;\n', '    USE SIGNAL ;\n    ANTENNADIFFAREA 0.01 ;\n')
    for name, master, original, broken, reason in (
        ('site-symmetry', 'INV_X1', inv, inv.replace('  SYMMETRY Y ;\n', '  SYMMETRY X ;\n', 1),
         'SITE zpdk45_core SYMMETRY mismatch'),
        ('moved-pin', 'INV_X1', inv, moved_pin(inv), 'geometry mismatch'),
        ('missing-gate-area', 'INV_X1', inv,
         re.sub(r'^    ANTENNAGATEAREA .*\n', '', inv, flags=re.M), 'ANTENNAGATEAREA mismatch'),
        ('halved-diffusion-area', 'INV_X1', inv, re.sub(r'(?<=ANTENNADIFFAREA )\S+',
            lambda m: str(Decimal(m[0])/2), inv), 'ANTENNADIFFAREA mismatch'),
        ('tie-high-diffusion-area', 'TIEHI', tiehi, false_diffusion, 'TIEHI.Y ANTENNADIFFAREA mismatch'),
        ('swapped-gate-areas', 'MUX2_X1', mux, swapped, 'ANTENNAGATEAREA mismatch'),
        *(euler.abstract_faults(inv) if compact else ()),
    ):
        if broken == original:
            raise RuntimeError('LEF control did not change bytes: '+name)
        (out/(name+'.lef')).write_text(broken)
        try:
            view_check(library/'gds'/(master+'.gds'), broken,
                       (library/'cdl'/(master+'.cdl')).read_text(), cells[master])
        except AssertionError as exc:
            if reason not in str(exc):
                errors.append(f'Unexpected LEF control failure for {name}: {exc}')
                continue
            counts['controls_detected'] += 1
        else:
            errors.append('LEF control escaped: '+name)
    dff_cdl = (library/'cdl/DFF_X1.cdl').read_text()
    swapped_clock_data, changed = re.subn(r'^\.subckt DFF_X1 D CLK ', '.subckt DFF_X1 CLK D ',
                                         dff_cdl, count=1, flags=re.M)
    if changed != 1:
        raise RuntimeError('CDL control did not find the DFF_X1 declaration')
    (out/'swapped-clock-data.cdl').write_text(swapped_clock_data)
    try:
        view_check(library/'gds/DFF_X1.gds', (library/'lef/DFF_X1.lef').read_text(),
                   swapped_clock_data, cells['DFF_X1'])
    except AssertionError as exc:
        if str(exc).startswith('DFF_X1 CDL terminal order mismatch ('):
            counts['controls_detected'] += 1
        else:
            errors.append(f'Unexpected DFF_X1 CDL control failure ({exc})')
    else:
        errors.append('DFF_X1 CDL control escaped')
    jobs = []
    for name in names:
        jobs.append(('drc',name,name,out/(name+'.gds'),None,False))
        jobs.append(('lvs',name,name,out/(name+'.gds'),library/'cdl'/(name+'.cdl'),False))
    for cell in euler.rows(cells) if compact else map(row, ('normal','mirrored')):
        path = out/(cell.name+'.gds')
        write_gds(cell,path)
        jobs.append(('drc',cell.name,cell.name,path,None,False))
    if compact:
        controls = [('missing-via',euler.missing_via(abutted(cells['NAND2_X1'])),'NAND2_X1')]
        faults = euler.netlist_faults(library/'cdl')
    else:
        controls = [('missing-drain',negative(abut(cells['NAND2_X1']),'missing_drain'),'NAND2_X1'),
                    ('finger-count',three_fingers(),'INV_X4')]
        faults = (('swapped-input','AOI211_X1',swapped_input()),)
    for identity, cell, master in controls:
        path = out/(identity+'.gds');write_gds(cell,path)
        jobs.append(('lvs',identity,master,path,library/'cdl'/(master+'.cdl'),True))
    for identity, master, text in faults:
        netlist = out/(identity+'.cdl');netlist.write_text(text)
        jobs.append(('lvs',identity,master,out/(master+'.gds'),netlist,True))
    # DRC must also demonstrate failure on this library, not only clean runs.
    broken = out/'poly-spacing.gds'
    write_gds(negative(abutted(cells['NAND2_X1']),'poly_spacing'),broken)
    jobs.append(('drc','poly-spacing','NAND2_X1',broken,None,True))
    doc = generate.load_tech()
    deck = ROOT/'build/pdk/libs.tech/klayout/drc/zpdk45.drc'

    # Keep errors local to each job or batch and count only completed checks.
    def attempt(batch):
        kind, index, worker_jobs = batch
        try:
            return execute_layout_batch(kind, index, worker_jobs, out, deck, doc)
        except Exception as exc:
            return [dict(kind=kind, identity=job[1], error=str(exc) or type(exc).__name__) for job in worker_jobs]
    budget = job_budget()
    with ThreadPoolExecutor(max_workers=budget) as pool:
        completed = {(record['kind'], record['identity']): record
                     for batch in pool.map(attempt, layout_batches(jobs, budget)) for record in batch}
    records = [completed[kind, identity] for kind, identity, *_ in jobs]
    for record in records:
        if 'error' in record:
            errors.append(record['error'])
        else:
            count_completed(counts, record, cells)
    write_json(out/'cases.json',records)
    with ThreadPoolExecutor(max_workers=job_budget()) as pool:
        routed = [name for name in names if len(euler.ports(name) if compact else topology(name)[0]) > 2]
        results = dict(zip(routed, pool.map(lambda name: route(
            name, out/'pin-access'/name, signals=euler.signal_pins(name) if compact else None), routed),
            strict=True))
    write_json(out/'pin-access.json', results)
    counts.update(routed_cell_fixtures=len(results),
                  routed_cell_pins=sum(len(result['pins']) for result in results.values()),
                  disconnected_route_controls=len(results))
    from checks.cells.junction import run as junction_check
    counts.update(junction_check(cells,library/'cdl',out/'junction',folded=compact))
    versions['ngspice'] = '44.2'
    if errors:
        raise CheckFailure(errors,counts,versions)
    return dict(counts=counts,tool_versions=versions,
                limits=['Cell native geometry checks use default widths and length; '
                        'sequential logic is checked at switch level only. '
                        'Routing uses individual cells and their inverter neighbours. '
                        'Verilog simulation checks logic without timing or power behavior.'])


if __name__=='__main__':
    raise SystemExit(main('cells',run))
