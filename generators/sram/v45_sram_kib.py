#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compile a banked SRAM core and measure its nominal far-corner access path.

The core exposes address, row enable and bidirectional differential data lines.
The transient probe drives every cell on the last wordline. Neighboring columns
use buffered copies of the far column's loaded bitline voltages at the last row.
Timing runs from row enable to the peripheral sense differential or cell flip.
Off-path supplies, address decoding and the precharge/write switches are idealized.
"""
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

import argparse
from dataclasses import dataclass
from decimal import Decimal
from functools import cache
from hashlib import sha256
import math
import os
import re
import subprocess

from checks.common import single_thread_env
from checks.sram.core.bench import edge_time
from examples.sram.bit import bench, measure
from examples.sram.column.circuit import line_load
from examples.sram.tile.layout import Site
from generators.digital.rcx.generate import layer_capacitance
from generators.digital.stdcells.generate import build, cdl
from generators.klayout.manifest import executable
from generators.pcells.tapvia import Inputs
from generators.pex.rules import build_rule_table, load_stack, wire_resistance
from generators.sram.core.schematic import storage_and_column
from models.fit.junction_geometry import dimensions
from tools.strict_io import canonical_json, parse_strict_json, safe_path
from tools._receipt_io import read_file, receipt_directory, stage_output, write_private_file

ROOT = Path(__file__).resolve().parents[2]
BANKS = {'64x16': (1, 16), '128x64': (2, 64)}
ROWS = 64
FAULTS = ('none', 'wl_rc_10x', 'write_driver_weakened')
MODEL = ROOT / 'models/lib/zpdk45.lib'
# Project stimulus: 300 ps selected, 10 ps edges, read judged at the bit bench deadline.
WRITE = (200, 500)
READ = (800, 1100)
STOP_PS = 1200
TRAN = ('v(q)', 'v(qb)', 'v(bl)', 'v(blb)', 'v(wfar)')
DC = ('v(q)', 'v(qb)', 'i(vstandby)', 'i(vrowidle)', 'v(xidle.q63)', 'v(xidle.qb63)')


def digest(raw):
    return sha256(raw).hexdigest()


@cache
def storage():
    """Use the shipped SRAM_BIT and its drawn isolated junction areas."""
    lines = storage_and_column()
    cell = lines[:lines.index('.ends SRAM_BIT') + 1]
    dims = dimensions()
    for i, card in enumerate(cell[1:-1], 1):
        size = dict(field.split('=') for field in card.split()[6:])
        if size['nf'] != '1' or size['m'] != '1':
            raise ValueError('Expected single-finger storage devices')
        width = Decimal(size['w'].removesuffix('n')) * Decimal('1e-9')
        extra = max(dims['lobe'] - width, 0)
        area = dims['end'] * width + dims['lobe'] * extra
        perimeter = 2 * (width + dims['end'] + extra)
        cell[i] += f' as={area} ad={area} ps={perimeter} pd={perimeter}'
    return cell


@cache
def pitches():
    tech = Inputs()
    site = Site(tech)
    table = build_rule_table(load_stack())
    layer = 'metal3'  # Horizontal strap over the site's two access gates.
    metal = next(row for row in table['rows'] if row.get('layer') == layer)
    width = float(tech.value('width', layer) * tech.dbu_nm)
    pitch = float(site.width * tech.dbu_nm) / 1000
    wl = (pitch, 0, wire_resistance(table, layer, 1000, width), 1000 * layer_capacitance(metal, width))
    bl = line_load()
    return wl, (bl.row_pitch_um, bl.end_um, bl.ohm_per_um, bl.ff_per_um)


def ladder(name, count, geometry, fault):
    pitch, extension, ohms_um, ff_um = geometry
    if name == 'wl' and fault == 'wl_rc_10x':
        # Tenfold distributed RC time constant at fixed sheet resistance.
        ff_um *= 10
    taps = [f't{i}' for i in range(count)]
    nodes = ['pin', *taps, 'end']
    lines = [f'.subckt {name}_line pin ' + ' '.join(taps) + ' vss']
    edge = extension + pitch / 2
    for i, length in enumerate([edge, *([pitch] * (count - 1)), edge]):
        a, b = nodes[i:i+2]
        half = ff_um * length / 2
        lines.extend([f'R{i} {a} {b} {length * ohms_um:.12g}',
                      f'C{i}a {a} vss {half:.12g}f', f'C{i}b {b} vss {half:.12g}f'])
    return [*lines, f'.ends {name}_line']


def instance(name, pins, master):
    return ' '.join([f'X{name}', *pins, master])


def driver(bits):
    # Project sizing: one unit of wordline drive per 16 columns.
    return f'INV_X{bits // 16}'


def row_driver(row, taps):
    compare = ['(v(a%d,vss)%s0.5*v(vdd,vss))' % (i, '>' if row >> i & 1 else '<') for i in range(6)]
    return [f'Brow{row} drive{row} vss V=v(vdd,vss)-v(en,vss)*(v(bank,vss)>0.5*v(vdd,vss))*' + '*'.join(compare),
            f'Xdriver{row} drive{row} wl{row} vdd vss {driver(len(taps))}',
            instance(f'wl{row}', [f'wl{row}', *taps, 'vss'], 'wl_line')]


def bank_select(banks, bank):
    if banks == 1:
        return f'Bselect{bank} bank{bank} vss V=v(vdd,vss)'
    op = '>' if bank else '<'
    return f'Bselect{bank} bank{bank} vss V=v(vdd,vss)*(v(a6,vss){op}0.5*v(vdd,vss))'


def column_line(line, port, taps):
    return [f'S{line} {port} near_{line} bank vss bank_mux',
            f'Spark_{line} near_{line} vdd vdd bank bank_mux',
            instance(line, [f'near_{line}', *taps, 'vss'], 'bl_line')]


def array(size, fault='none'):
    if size not in BANKS or fault not in FAULTS:
        raise ValueError('Unsupported SRAM size or fault')
    banks, bits = BANKS[size]
    wl, bl = pitches()
    address = [f'a{i}' for i in range(6)]
    ports = [f'{line}{b}' for b in range(bits) for line in ('bl', 'blb')]
    common = ['en', *address, *ports, 'vdd', 'vss']
    lines = ['* ZPDK45 nominal SRAM core. Load the tt section of the bundled model.lib.', *storage(), cdl(build(driver(bits))),
             *ladder('wl', bits, wl, fault), *ladder('bl', ROWS, bl, fault),
             '.model bank_mux SW(Ron=1 Roff=1e15 Vt=0.5)',
             '.subckt sram_bank bank ' + ' '.join(common)]
    for row in range(ROWS):
        taps = [f'w{row}_{b}' for b in range(bits)]
        lines.extend(row_driver(row, taps))
        for b, tap in enumerate(taps):
            suffix = f'{row}_{b}'
            lines.append(f'Xcell{suffix} bl{b}_{row} blb{b}_{row} {tap} vdd vss q{suffix} qb{suffix} SRAM_BIT')
    for port in ports:
        lines.extend(column_line(port, port, [f'{port}_{r}' for r in range(ROWS)]))
    extra = ['a6'] if banks == 2 else []
    lines.extend(['.ends sram_bank', f'.subckt sram_{size} ' + ' '.join(['en', *address, *extra, *ports, 'vdd', 'vss'])])
    for k in range(banks):
        lines.extend([bank_select(banks, k), instance(f'bank{k}', [f'bank{k}', *common], 'sram_bank')])
    return '\n'.join([*lines, f'.ends sram_{size}', ''])


def critical_path(size, bit, dc):
    """Keep every connected access load, with opposite data down the sensed column."""
    banks, bits = BANKS[size]
    taps = [f'w{b}' for b in range(bits-1)] + ['wfar']
    # Set the farthest logical address, using the same selectors as the full core.
    lines = [*(f'Va{i} a{i} 0 1' for i in range(6 + (banks == 2))), bank_select(banks, banks-1),
             f'Vbank bank bank{banks-1} 0', *row_driver(ROWS-1, taps)]
    for line in ('bl', 'blb'):
        lines.extend(column_line(line, line, [f'{line}_{r}' for r in range(ROWS)]))
    # All selected cells see the same data stimulus. Buffer the far column's
    # waveform so its bitline pair still supplies exactly one selected cell.
    side_pair = 'vdd vdd'
    if not dc:
        lines.extend(f'Eside_{line} side_{line} 0 {line}_{ROWS-1} 0 1' for line in ('bl', 'blb'))
        side_pair = 'side_bl side_blb'
    for c, tap in enumerate(taps[:-1]):
        lines.extend([f'Xside{c} {side_pair} {tap} vdd 0 h{c} hb{c} SRAM_BIT',
                      f'.nodeset v(h{c})={1-bit} v(hb{c})={bit}'])
    for r in range(ROWS-1):
        lines.extend([f'Xoff{r} bl_{r} blb_{r} 0 vdd 0 o{r} ob{r} SRAM_BIT',
                      f'.nodeset v(o{r})={1-bit} v(ob{r})={bit}'])
    cell = 'open_bit' if dc else 'SRAM_BIT'
    pins = ['bl_63', 'blb_63', 'wfar', 'vdd', '0', 'q', 'qb']
    lines.append(instance('far', pins + (['vin'] if dc else []), cell))
    return lines


def standby_column():
    """One exact DC column replica. All columns have the same standby biases."""
    lines = ['.subckt idle_column vdd vss bank']
    for line in ('bl', 'blb'):
        lines.extend(column_line(line, 'vdd', [f'{line}_{r}' for r in range(ROWS)]))
    for r in range(ROWS):
        lines.append(f'Xidle{r} bl_{r} blb_{r} vss vdd vss q{r} qb{r} SRAM_BIT')
    lines.extend(['.ends idle_column', 'Vstandby idle 0 1', 'Xidle idle 0 idle idle_column'])
    for r in range(ROWS):
        lines.append(f'.nodeset v(xidle.q{r})=0 v(xidle.qb{r})=1')
    return lines


def transient_drivers(bit, fault, pairs):
    ron = 1e6 if fault == 'write_driver_weakened' else 1
    lines = [f'Ven en 0 {bench.pulse((WRITE, READ), 1)}',
             f'Vwrite wr 0 {bench.pulse((WRITE,), 1)}',
             'Vpre pre 0 PWL(0 1 190p 1 195p 0 550p 0 560p 1 780p 1 790p 0)',
             '.model precharge SW(Ron=1 Roff=1e15 Vt=.5)',
             f'.model write_driver SW(Ron={ron:g} Roff=1e15 Vt=.5)']
    for bl, blb in pairs:
        low, high = (bl, blb) if bit == 0 else (blb, bl)
        lines.extend([f'Spre_{bl} {bl} vdd pre 0 precharge', f'Spre_{blb} {blb} vdd pre 0 precharge',
                      f'Slo_{low} {low} 0 wr 0 write_driver', f'Shi_{high} {high} vdd wr 0 write_driver'])
    return lines


def deck(size, fault, bit=None):
    dc = bit is None
    lines = ['ZPDK45 far-corner SRAM probe', '.lib "model.lib" tt', '.include array.spice',
             '.temp 27', '.options tnom=27', 'Vdd vdd 0 1',
             *critical_path(size, 0 if dc else bit, dc)]
    if dc:
        # Open the two feedback gates only. Both access devices remain on the far taps.
        lines.append('.subckt open_bit bl blb wl vdd vss q qb vin')
        for card in storage()[1:-1]:
            fields = card.split()
            if fields[2] in ('Q', 'QB'):
                fields[2] = 'vin'
            lines.append(' '.join(fields))
        lines.extend(['.ends open_bit', 'Ven en 0 1', 'Vbl bl vdd 0', 'Vblb blb vdd 0', 'Vin vin 0 0',
                      *standby_column(), 'Vrowidle rowidle 0 1',
                      f'Xrowidle rowidle parked rowidle 0 {driver(BANKS[size][1])}'])
        analysis, vectors, name = f'dc Vin 0 1 {bench.DC_STEP_V:g}', DC, 'dc'
    else:
        lines.extend(transient_drivers(bit, fault, [('bl', 'blb')]))
        lines.append(f'.nodeset v(q)={1-bit} v(qb)={bit}')
        analysis, vectors, name = f'tran 1p {STOP_PS}p 0 1p', TRAN, f'bit{bit}'
    # The probe uses node 0 as the core reference for the shared row/column instances.
    lines.extend(['Vref vss 0 0', '.control', 'set klu', 'set wr_vecnames', 'set wr_singlescale',
                  'set numdgt=15', 'save ' + ' '.join(vectors), analysis,
                  f'wrdata {name}.dat ' + ' '.join(vectors), 'quit', '.endc', '.end', ''])
    return '\n'.join(lines)


def inputs(kind, size, fault):
    files = {'array.spice': array(size, fault).encode(), 'model.lib': MODEL.read_bytes()}
    if kind == 'simulate':
        for name, bit in (('bit0', 0), ('bit1', 1), ('dc', None)):
            files[name + '.cir'] = deck(size, fault, bit).encode()
    return files


@dataclass(frozen=True)
class SampleFile:
    """Immutable snapshot for the shipped wrdata reader and the receipt hash."""
    name: str
    raw: bytes

    def read_text(self):
        return self.raw.decode('ascii')


def timing(raw, bit):
    axis, volts = measure.load_samples(SampleFile(f'bit{bit}.dat', raw), 'time', TRAN, 0, STOP_PS * 1e-12)
    times = [t * 1e12 for t in axis]
    if any(b-a > 1.000001 for a, b in zip(times, times[1:])):
        raise ValueError('Transient did not resolve the 1 ps probe step')
    q, qb, bl, blb, wl = (volts[key] for key in TRAN)
    polarity = 2 * bit - 1
    storage_diff = [polarity * (a-b) for a, b in zip(q, qb)]
    read_diff = [polarity * (a-b) for a, b in zip(bl, blb)]

    def delay(wave, level, start, deadline, label):
        axis = [start, *(t for t in times if start < t < deadline), deadline]
        values = measure.window(times, wave, start, deadline)
        crossing = edge_time(axis, values, level, True)
        if crossing is None or min(v for t, v in zip(axis, values) if t >= crossing) < level:
            raise ValueError(f'{label} failed for bit {bit} by {deadline-start:g} ps')
        return crossing - start

    def state(at):
        return measure.stored_bit(*(measure.interpolate(times, v, at) for v in (q, qb)), 1)

    if state(WRITE[0]-10) != 1-bit:
        raise ValueError('Write did not start in the opposite state')
    deadline = READ[0] + bench.SENSE_DELAY_PS
    wordline = delay(wl, .5, READ[0], deadline, 'far wordline')
    written = delay(storage_diff, 0, *WRITE, 'write crossing')
    if state(READ[0]-10) != bit or state(STOP_PS) != bit:
        raise ValueError('Written state lost on hold or read')
    if min(measure.window(times, storage_diff, READ[0]-10, STOP_PS)) <= 0:
        raise ValueError('Read disturbed the stored bit')
    before = READ[0] - 10
    if (min(measure.interpolate(times, line, before) for line in (bl, blb)) < .8
            or abs(measure.interpolate(times, read_diff, before)) >= bench.LIMITS_V['read_delta']):
        raise ValueError('Bitlines did not precharge before the read')
    access = delay(read_diff, bench.LIMITS_V['read_delta'], READ[0], deadline, 'read differential')
    return dict(t_aa_ps=access, t_write_ps=written, t_wl_ps=wordline)


def observations(size, traces):
    polarities = [timing(traces[f'bit{bit}.dat'], bit) for bit in (0, 1)]
    axis, volts = measure.load_samples(SampleFile('dc.dat', traces['dc.dat']), 'v-sweep', DC, 0, 1)
    if len(axis) != 1001 or any(abs(v - i * bench.DC_STEP_V) > 1e-9 for i, v in enumerate(axis)):
        raise ValueError('Incomplete read SNM sweep')
    snm = min(measure.static_noise_margin(axis, volts['v(q)'], volts['v(qb)']))
    banks, bits = BANKS[size]
    if measure.stored_bit(volts['v(xidle.q63)'][0], volts['v(xidle.qb63)'][0], 1) != 0:
        raise ValueError('Standby column did not retain its initialized state')
    leakage = -banks * 1e6 * (bits * volts['i(vstandby)'][0] + ROWS * volts['i(vrowidle)'][0])
    if snm < bench.LIMITS_V['read_snm'] or not math.isfinite(leakage) or leakage <= 0:
        raise ValueError('Invalid read SNM or standby leakage')
    return dict(rsnm_mv=snm * 1000, i_leak_ua=leakage,
                **{key: max(p[key] for p in polarities) for key in polarities[0]})


def run_spice(work):
    spice = executable('ngspice')
    env = single_thread_env()
    version = subprocess.run([spice, '--version'], env=env, capture_output=True, text=True, timeout=10, check=True)
    if not re.search(r'\bngspice-44\.2\s', version.stdout):
        raise ValueError('Expected ngspice-44.2')
    traces = {}
    for name in ('bit0', 'bit1', 'dc'):
        run = subprocess.run([spice, '-n', '-Dno_spinit', '-b', name+'.cir'], cwd=work, env=env,
                             capture_output=True, text=True, timeout=120, check=True)
        log = run.stdout + run.stderr
        if re.search(r'(?im)^\s*(error|fatal|doanalyses|.*simulation\(s\) aborted)\b', log):
            raise ValueError(f'ngspice failed in {name}: {log[-1000:]}')
        path = work / (name+'.dat')
        traces[path.name] = path.read_bytes()
        path.chmod(0o600)
        if name != 'dc':
            timing(traces[path.name], int(name[-1]))  # Stop on the first failed access.
    return traces


def receipt(kind, size, fault, files, traces):
    if fault != 'none':
        raise ValueError('A mandatory fault cannot produce a success receipt')
    hashes = {name: digest(raw) for name, raw in files.items()}
    dependencies = {p: digest((ROOT/p).read_bytes()) for p in
                    ('tech/stack.json', 'tech/rules.json', 'tech/layers.json', 'generators/sram/v45_sram_kib.py',
                     'examples/sram/bit/measure.py', 'examples/sram/bit/bench.py', 'checks/sram/core/bench.py')}
    banks, bits = BANKS[size]
    record = dict(schema=1, kind=kind, size=size, fault=fault, banks=banks, rows_per_bank=ROWS,
                  bits_per_word=bits, input_digest=digest(canonical_json([hashes, dependencies])), files=hashes)
    if kind == 'simulate':
        record.update(metrics=observations(size, traces), simulator='ngspice-44.2', omp_thread_limit=1,
                      traces={name: digest(raw) for name, raw in traces.items()})
    return dict(record, receipt_sha256=digest(canonical_json(record)))


def publish(kind, size, fault, out):
    out = safe_path(out, allow_missing=True)
    if kind not in ('compile', 'simulate') or (kind == 'compile' and fault != 'none'):
        raise ValueError('Fault controls are simulation experiments')
    with stage_output(out) as stage:
        if os.path.lexists(stage.parent / out.name):
            raise FileExistsError(f'Output already exists: {out.name}')
        files = inputs(kind, size, fault)
        for name, raw in files.items():
            write_private_file(stage / name, raw)
        traces = run_spice(stage) if kind == 'simulate' else {}
        record = receipt(kind, size, fault, files, traces)
        write_private_file(stage/'receipt.json', canonical_json(record))
    return record


def verify(path):
    with receipt_directory(safe_path(path)) as fd:
        raw = read_file(fd, 'receipt.json', limit=16384, private=True)
        record = parse_strict_json(raw, 'receipt')
        if not isinstance(record, dict) or record.get('kind') not in ('compile', 'simulate'):
            raise ValueError('Invalid receipt kind')
        kind, size, fault = record['kind'], record.get('size'), record.get('fault')
        if not isinstance(size, str) or size not in BANKS or fault != 'none':
            raise ValueError('Invalid receipt configuration')
        files = inputs(kind, size, fault)
        trace_names = ('bit0.dat', 'bit1.dat', 'dc.dat') if kind == 'simulate' else ()
        if set(os.listdir(fd)) != {'receipt.json', *files, *trace_names}:
            raise ValueError('Unexpected bundle inventory')
        for name, expected in files.items():
            if read_file(fd, name, limit=len(expected), private=True) != expected:
                raise ValueError(f'Input differs from compiler: {name}')
        traces = {name: read_file(fd, name, limit=2**20, private=True) for name in trace_names}
        if canonical_json(receipt(kind, size, fault, files, traces)) != raw:
            raise ValueError('Receipt differs from sealed inputs or measured traces')
    return record


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='kind', required=True)
    for kind in ('compile', 'simulate'):
        cmd = commands.add_parser(kind)
        cmd.add_argument('--size', choices=BANKS, default='128x64')
        cmd.add_argument('--out', required=True, type=Path, help='new bundle in an existing directory')
        if kind == 'simulate':
            cmd.add_argument('--fault', choices=FAULTS, default='none')
    commands.add_parser('verify').add_argument('--input', required=True, type=Path, help='bundle to check')
    args = parser.parse_args(argv)
    try:
        if args.kind == 'verify':
            record = verify(args.input)
        else:
            record = publish(args.kind, args.size, getattr(args, 'fault', 'none'), args.out)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        parser.exit(1, f'{error}\n')
    print(canonical_json(record).decode(), end='')


if __name__ == '__main__':
    main()
