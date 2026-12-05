# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run additional cell qualification with the installed GDS, LEF and CDL."""
from dataclasses import replace
from itertools import product
import math
import re
from unittest.mock import patch

from checks.cells.fixtures import moved_pin
from checks.cells.views import check_views
from checks.common import ROOT, guarded_spice_command, write_json
from env.check_tools import guarded_run
from .drive import compare
from .routing import route
from .scan import scan_storage
from generators.digital.stdcells.architecture import load
from generators.digital.stdcells.candidate_topology import SCAN_CELL
from generators.digital.stdcells import generate
from generators.digital.stdcells.generate import abut, build, cdl, topology
from generators.digital.stdcells.gds import write_gds
from generators.klayout.generate import load_tech
from generators.klayout.manifest import executable
from generators.pcells.tapvia import Inputs
from tools.zpdk45_drc import report_counts

# Independent of the transistor connections. Voltages are in V at TT, 1 V.
FUNCTIONS = {
    'NOR4_X2': lambda a, b, c, d: not (a or b or c or d),
    'INV_X8': lambda a: not a,
    'BUF_X8': lambda a: a,
    'NAND2_X4': lambda a, b: not (a and b),
    'NOR2_X4': lambda a, b: not (a or b),
    'NAND2B_X1': lambda a, b: not (not a and b),
    'NOR2B_X1': lambda a, b: not (not a or b),
    'AOI31_X1': lambda a1, a2, a3, b: not ((a1 and a2 and a3) or b),
    'OAI31_X1': lambda a1, a2, a3, b: not ((a1 or a2 or a3) and b),
    'OAI221_X1': lambda a1, a2, b1, b2, c: not ((a1 or a2) and (b1 or b2) and c),
    'AOI221_X1': lambda a1, a2, b1, b2, c: not ((a1 and a2) or (b1 and b2) or c),
}
RAIL_MARGIN = 0.05
TERMINAL_FAULTS = {
    'NOR4_X2': ('N3F1', 'source', 'X2'),
    'DFFR_X2': ('S1NF1', 'drain', 'SB'),
    'DFF_X2': ('S1NF1', 'drain', 'SB'),
    'DFF_X4': ('S1NF3', 'drain', 'SB'),
    'INV_X8': ('INF7', 'source', 'A'),
    'BUF_X8': ('B1NF7', 'source', 'AB'),
    'NAND2_X4': ('P1F3', 'source', 'NX'),
    'NOR2_X4': ('N1F3', 'source', 'PX'),
    'NAND2B_X1': ('PB', 'drain', 'X0_1'),
    'NOR2B_X1': ('PB', 'source', 'VDD'),
    'AOI31_X1': ('PA3', 'drain', 'Y'),
    'OAI31_X1': ('PA3', 'source', 'Z1'),
    'OAI221_X1': ('NB2', 'drain', 'Y'),
    'AOI221_X1': ('NB2', 'drain', 'Z2'),
    SCAN_CELL: ('SCAN1P', 'drain', 'VDD'),
}


def truth_table(name):
    pins = topology(name)[0][:-3]
    return {bits: int(FUNCTIONS[name](*bits)) for bits in product((0, 1), repeat=len(pins))}


def levels_agree(table, voltages):
    return bool(table) and voltages.keys() == table.keys() and all(
        math.isfinite(voltages[bits]) and abs(voltages[bits] - level) <= RAIL_MARGIN
        for bits, level in table.items())


def wrong_table(table):
    faulty = table.copy()
    first = next(iter(faulty))
    faulty[first] = 1 - faulty[first]
    return faulty


# The longest candidate logic DC probe took 0.020 s.
LOGIC_HANG_SECONDS = 60
# Candidate DRC and LVS, including deliberate faults, took up to 4.2672 s.
LAYOUT_HANG_SECONDS = 20


def simulate(name, views, work):
    table = truth_table(name)
    model = ROOT/'build/pdk/libs.tech/ngspice/zpdk45.lib'
    # One independently wired copy per vector, solved in a single DC analysis.
    lines = ['* TT static logic levels', f'.lib "{model}" tt', '.temp 27',
             f'.include "{views/(name+".cdl")}"', 'Vsupply vdd 0 1']
    probes = []
    for i, bits in enumerate(table):
        inputs = ' '.join('vdd' if b else '0' for b in bits)
        lines.append(f'X{i} {inputs} y{i} vdd 0 {name}')
        probes.append(f'v(y{i})')
    lines += ['.control', 'set wr_singlescale', 'set wr_vecnames', 'set numdgt=17',
              'op', 'wrdata levels.dat '+' '.join(probes), 'quit', '.endc', '.end', '']
    (work/'logic.cir').write_text('\n'.join(lines))
    path = work/'levels.dat'
    result = guarded_spice_command([executable('ngspice'), '-n', '-b', 'logic.cir'], work/'ngspice.log',
                                   cwd=work, operation=f'{name} candidate logic', timeout=LOGIC_HANG_SECONDS,
                                   fresh=(path,))
    assert not re.search(r'error|fatal|aborted', result.stdout+result.stderr, re.I), 'DC analysis failed'
    header, row = path.read_text().splitlines()
    assert header.split()[1:] == probes, 'Unexpected ngspice output vectors'
    voltages = dict(zip(table, map(float, row.split()[1:]), strict=True))
    assert levels_agree(table, voltages), 'Incorrect output voltage'
    assert not levels_agree(wrong_table(table), voltages), 'Wrong table escaped'
    return [dict(inputs=bits, expected=table[bits], volts=v) for bits, v in voltages.items()]


def swap_labels(cell):
    ports = topology(cell.name)[0]
    first = ports[0]
    # An output/input exchange also works for a single-input cell.
    other = ports[-4] if cell.name in generate.GROUPED_GATES else ports[-3]
    swaps = {first: other, other: first}
    return replace(cell, labels=tuple((l, dt, swaps.get(n, n), x, y)
                                      for l, dt, n, x, y in cell.labels))


def rewire_terminal(cell):
    """Lay out a one-terminal mutation with the original label and pin geometry."""
    identity, terminal, net = TERMINAL_FAULTS[cell.name]
    index = {'drain': 2, 'source': 4}[terminal]
    ports, rows = topology(cell.name)
    rewired = [r[:index] + (net,) + r[index+1:] if r[0] == identity else r for r in rows]
    assert sum(before != after for before, after in zip(rows, rewired)) == 1, identity
    with patch.object(generate, 'topology', return_value=(ports, rewired)):
        faulty = build(cell.name)
    assert sorted(faulty.labels) == sorted(cell.labels), 'Rewire moved layout labels'
    assert faulty.pins == cell.pins, 'Rewire moved layout pins'
    return faulty


def narrow_parallel_group(netlist):
    """Change total W while preserving parallel grouping and the finger count."""
    lines = netlist.splitlines()
    fingers = [line.split() for line in lines if line.startswith('M')]
    terminals = next(row[1:6] for row in fingers if row[0].endswith('F1'))
    positions = [i for i, line in enumerate(lines) if line.startswith('M')
                 and line.split()[1:6] == terminals]
    assert len(positions) >= 2
    for i in positions:
        assert ' W=200n ' in lines[i]
        lines[i] = lines[i].replace(' W=200n ', ' W=150n ')
    return '\n'.join(lines)+'\n'


def check_abstract(gds, lef, reference, cell, work):
    check_views(gds, lef, reference, cell)
    pin = topology(cell.name)[0][0]
    faulty = moved_pin(lef, pin)
    (work/'moved-pin.lef').write_text(faulty)
    try:
        check_views(gds, faulty, reference, cell)
    except AssertionError as error:
        if str(error) != f'{cell.name}.{pin} geometry mismatch':
            raise
    else:
        raise AssertionError('Moved LEF pin escaped')


def row(cell, mirrored=False, reverse_candidate=False, *, neighbor=None, right_tap=True,
        right_logic=None):
    # Logic touches both candidate boundaries. Taps terminate the well island.
    tap = build('TAPCELL_X1')
    cells = [(tap, False), (build('INV_X1'), False), (cell, reverse_candidate)]
    if neighbor is not None:
        # The reflected copy faces the candidate's near-edge output on the same track.
        cells.append((cell, neighbor == 'reversed'))
    cells.append((build('NAND2_X1') if right_logic is None else right_logic, False))
    if right_tap:
        cells.append((tap, False))
    x = 0
    shapes, pins, labels = [], [], []
    for master, reversed_x in cells:
        def at_x(px):
            return x + (master.width-px if reversed_x else px)

        def move(r):
            left, right = sorted((at_x(r.x1), at_x(r.x2)))
            return replace(r, x1=left, x2=right,
                           y1=master.height-r.y2 if mirrored else r.y1,
                           y2=master.height-r.y1 if mirrored else r.y2)
        shapes.extend(map(move, master.rectangles))
        pins.extend(map(move, master.pins))
        labels.extend((l, dt, n, at_x(px), master.height-py if mirrored else py)
                      for l, dt, n, px, py in master.labels)
        x += master.width
    return replace(cell, name='ROW_'+cell.name, width=x, rectangles=tuple(shapes),
                   pins=tuple(pins), labels=tuple(labels), devices=(), junctions=(), drain_contacts=())


def layout_report(kind, path, work, netlist=None, *, fault=False):
    report = (work/path.name).with_suffix('.lyrdb' if kind == 'drc' else '.lvsdb')
    args = [executable('python'), ROOT/'tools'/f'zpdk45_{kind}.py',
            '--layout', path, '--report', report]
    if netlist:
        args += ['--netlist', netlist, '--cell', netlist.stem]

    def validate(result):
        (work/(path.stem+'-'+kind+'.log')).write_text(result.stdout+result.stderr)
        assert result.returncode == int(fault), f'{path.stem}: unexpected {kind} exit {result.returncode}'
        assert report.is_file() and report.stat().st_size, f'{path.stem}: no {kind} report'

    result = guarded_run(args, operation=f'{path.stem} candidate {kind.upper()}', cwd=work,
                         timeout=LAYOUT_HANG_SECONDS, capture_output=True, text=True, fresh=(report,),
                         expected_exit=int(fault), validate=validate)
    return report, result.stdout


def drc(path, work, *, expected=frozenset()):
    report, _ = layout_report('drc', path, work, fault=bool(expected))
    counts, density = report_counts(report, load_tech())
    violations = counts.keys() - density
    assert violations == expected, (path.stem, counts)
    return sum(counts[rule] for rule in density)


def lvs(path, work, netlist, *, mismatch=False):
    _, output = layout_report('lvs', path, work, netlist, fault=mismatch)
    expected = 'LVS: mismatch' if mismatch else 'LVS: match'
    assert expected in output, f'{path.stem}: missing {expected}'


def qualify(name):
    work = ROOT/'build/checks/candidates'/name
    work.mkdir(parents=True, exist_ok=True)
    summary = work/'result.json'
    summary.unlink(missing_ok=True)
    logic_output = 'Y' in topology(name)[0]
    drive_cell = name in generate.SCALED_DRIVES
    scan_cell = name == SCAN_CELL
    if not (logic_output or drive_cell or scan_cell):
        raise ValueError(f'{name}: no functional qualification defined')

    cell = build(name)
    library = ROOT/'build/pdk/libs.ref/zpdk45_std'
    views = library/'cdl'
    netlist = views/(name+'.cdl')
    gds = library/'gds'/(name+'.gds')
    lef = library/'lef'/(name+'.lef')
    check_abstract(gds, lef.read_text(), netlist.read_text(), cell, work)
    drc(gds, work, expected={'PRJ.WELL.TAP.1', 'PRJ.WELL.TAP.2'})
    warnings = {}
    tapped = abut(cell)
    fixtures = [
        ('single', tapped),
        ('row', row(cell)),
        ('mirrored', row(cell, mirrored=True)),
        ('reversed', row(cell, reverse_candidate=True)),
        ('generic', row(cell, neighbor='normal')),
        ('generic-mirrored', row(cell, mirrored=True, neighbor='normal')),
        ('generic-reversed', row(cell, neighbor='reversed')),
        ('generic-reversed-mirrored', row(cell, mirrored=True, neighbor='reversed')),
    ]
    for label, fixture in fixtures:
        path = work/(label+'.gds')
        write_gds(fixture, path)
        warnings[label] = drc(path, work)
    lvs(work/'single.gds', work, netlist)
    fault = work/'swapped.gds'
    write_gds(swap_labels(tapped), fault)
    lvs(fault, work, netlist, mismatch=True)
    rewired = rewire_terminal(cell)
    fault = work/'rewired.gds'
    write_gds(abut(rewired), fault)
    # Prove that the layout extracts as the intended one-terminal change.
    reference_dir = work/'rewired-reference'
    reference_dir.mkdir(exist_ok=True)
    altered_netlist = reference_dir/netlist.name
    altered_netlist.write_text(cdl(rewired))
    lvs(fault, reference_dir, altered_netlist)
    lvs(fault, work, netlist, mismatch=True)
    evidence = {}
    if drive_cell:
        directory = work/'wrong-width'
        directory.mkdir(exist_ok=True)
        reference = directory/netlist.name
        reference.write_text(narrow_parallel_group(netlist.read_text()))
        lvs(work/'single.gds', directory, reference, mismatch=True)
        evidence.update(drive=compare(name, views, work), wrong_total_width='detected')
    if logic_output:
        evidence.update(samples=simulate(name, views, work), wrong_table='detected')
    if scan_cell:
        fault = work/'row-missing-tap.gds'
        write_gds(row(cell, neighbor='normal', right_tap=False), fault)
        drc(fault, work, expected={'PRJ.WELL.TAP.1'})
        evidence.update(row_missing_tap='detected', scan=scan_storage(cell, work))
    routing = route(name, work)
    dbu_nm = float(Inputs().dbu_nm)
    width = cell.width * dbu_nm
    write_json(summary, dict(cell=name, sites=int(width/load()['site_pitch_nm']),
               area_um2=width*cell.height*dbu_nm/1e6, devices=len(cell.devices),
               views='match', abstract_fault='detected',
               drc_violations=0, missing_tap='detected', density_warnings=warnings,
               lvs='match', swapped_labels='mismatch', rewired_terminal='mismatch',
               rail_margin_v=RAIL_MARGIN,
               **evidence, route=routing))
    print(f'{name} passed', flush=True)

