#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compile banked SRAM with rail-scaled selection and replay its access probes."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

import argparse
import math
import os
import re
import subprocess
from tempfile import TemporaryDirectory

from examples.sram.bit import bench, measure
from generators.digital.stdcells.generate import build, cdl
from generators.klayout.manifest import executable
from generators.sram import v45_sram_kib as legacy
from generators.sram.v45_sram_kib import (
    BANKS, DC, FAULTS, MODEL, ROWS, STOP_PS, TRAN, SampleFile,
    digest, driver, instance, ladder, pitches, single_thread_env, storage, transient_drivers,
)
from tools._receipt_io import read_file, receipt_directory, stage_output, write_private_file
from tools.strict_io import canonical_json, parse_strict_json, safe_path

ROOT = Path(__file__).resolve().parents[2]
# Project probe points (supply in V, enable in V, bank address as a fraction of supply).
# The second probe holds the supply steady to check bank selection on both sides
# of the address boundary without a concurrent change in cell bias.
PROBE_BIASES = {
    '64x16': ((1.1, .8, 0), (.8, 1, 0), (.45, .45, 0), (.45, .225, 0)),
    '128x64': ((.45, 0, .5), (.45, .45, .5), (.45, .45, 0)),
}


def row_driver(row, taps):
    compare = ['(v(a%d,vss)%s0.5*v(vdd,vss))' % (i, '>' if row >> i & 1 else '<') for i in range(6)]
    select = '(v(bank,vss)>0.5*v(vdd,vss))*' + '*'.join(compare)
    drive = f'v(vdd,vss)*(1-(v(en,vss)>0.5*v(vdd,vss))*{select})'
    return [f'Brow{row} drive{row} vss V={drive}',
            f'Xdriver{row} drive{row} wl{row} vdd vss {driver(len(taps))}',
            instance(f'wl{row}', [f'wl{row}', *taps, 'vss'], 'wl_line')]


def bank_select(banks, bank):
    select = 'v(vdd,vss)*(v(en,vss)>0.5*v(vdd,vss))'
    if banks == 2:
        op = '>=' if bank else '<'
        select += f'*(v(a6,vss){op}0.5*v(vdd,vss))'
    return f'Bselect{bank} bank{bank} vss V={select}'


def mux_controls():
    return ['Bmux mux vss V=v(bank,vss)/max(v(vdd,vss),1e-6)',
            'Bpark park vss V=1-v(mux,vss)']


def column_line(line, port, taps):
    return [f'S{line} {port} near_{line} mux vss bank_mux',
            f'Spark_{line} near_{line} vdd park vss bank_mux',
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
             '.subckt sram_bank bank ' + ' '.join(common), *mux_controls()]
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
             f'Vbank bank bank{banks-1} 0', *mux_controls(), *row_driver(ROWS-1, taps)]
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
    lines = ['.subckt idle_column vdd vss bank', *mux_controls()]
    for line in ('bl', 'blb'):
        lines.extend(column_line(line, 'vdd', [f'{line}_{r}' for r in range(ROWS)]))
    for r in range(ROWS):
        lines.append(f'Xidle{r} bl_{r} blb_{r} vss vdd vss q{r} qb{r} SRAM_BIT')
    lines.extend(['.ends idle_column', 'Vstandby idle 0 1', 'Xidle idle 0 0 idle_column'])
    for r in range(ROWS):
        lines.append(f'.nodeset v(xidle.q{r})=0 v(xidle.qb{r})=1')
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
        # Hold precharge on the isolated sense inputs. The project probe
        # assigns 1 fF to each input.
        lines.extend(['Csense_bl bl 0 1f', 'Csense_blb blb 0 1f'])
        lines.extend(transient_drivers(bit, fault, [('bl', 'blb')]))
        lines.append(f'.nodeset v(q)={1-bit} v(qb)={bit}')
        analysis, vectors, name = f'tran 1p {STOP_PS}p 0 1p', TRAN, f'bit{bit}'
    # The probe uses node 0 as the core reference for the shared row/column instances.
    lines.extend(['Vref vss 0 0', '.control', 'set klu', 'set wr_vecnames', 'set wr_singlescale',
                  'set numdgt=15', 'save ' + ' '.join(vectors), analysis,
                  f'wrdata {name}.dat ' + ' '.join(vectors), 'quit', '.endc', '.end', ''])
    return '\n'.join(lines)


def compiled_vectors(size):
    return ('i(vsupply)', *(f'v(xdut.{node})' for bank in range(BANKS[size][0])
                            for node in (f'bank{bank}', f'xbank{bank}.drive63', f'xbank{bank}.near_bl0')))


def compiled_deck(size):
    """Bias the entire compiled macro with a partially discharged first bitline."""
    banks, bits = BANKS[size]
    biases = PROBE_BIASES[size]
    lines = ['ZPDK45 compiled SRAM bank probe', '.lib "model.lib" tt', '.include array.spice',
             '.temp 27', '.options tnom=27', 'Vcase bias_case 0 0', 'Vsupply supply vdd 0',
             'Bbit bl0 0 V=0.5*v(vdd)']
    for node, values in zip(('supply', 'en', 'a6'), zip(*biases)):
        table = ','.join(f'{i},{value:g}' for i, value in enumerate(values))
        scale = '*v(vdd)' if node == 'a6' else ''
        lines.append(f'B{node} {node} 0 V=pwl(v(bias_case),{table}){scale}')
    address = ['vdd'] * 6 + (['a6'] if banks == 2 else [])
    ports = ['bl0', *(['vdd'] * (2 * bits - 1))]
    lines.append(instance('dut', ['en', *address, *ports, 'vdd', '0'], f'sram_{size}'))
    if banks == 1:
        # Initialize the cells for the high-supply current measurement.
        lines.extend(f'.nodeset v(xdut.xbank0.q{row}_{bit})={biases[0][0]} '
                     f'v(xdut.xbank0.qb{row}_{bit})=0'
                     for row in range(ROWS) for bit in range(bits))
    vectors = ' '.join(compiled_vectors(size))
    lines.extend(['.control', 'set klu', 'set wr_vecnames', 'set wr_singlescale', 'set numdgt=15',
                  f'save {vectors}', f'dc Vcase 0 {len(biases)-1} 1', f'wrdata array.dat {vectors}',
                  'quit', '.endc', '.end', ''])
    return '\n'.join(lines)


def inputs(kind, size, fault):
    files = {'array.spice': array(size, fault).encode(), 'model.lib': MODEL.read_bytes()}
    if kind == 'simulate':
        for name, bit in (('bit0', 0), ('bit1', 1), ('dc', None)):
            files[name + '.cir'] = deck(size, fault, bit).encode()
        files['array.cir'] = compiled_deck(size).encode()
    return files


def check_compiled(size, raw):
    vectors = compiled_vectors(size)
    biases = PROBE_BIASES[size]
    last = len(biases) - 1
    axis, data = measure.load_samples(SampleFile('array.dat', raw), 'v-sweep', vectors, 0, last)
    if axis != tuple(range(last + 1)):
        raise ValueError('Incomplete compiled SRAM bias sweep')
    banks, _ = BANKS[size]
    for i, (vdd, en, address) in enumerate(biases):
        if abs(data['i(vsupply)'][i]) >= .005:  # Project check for crowbar current.
            raise ValueError(f'Excess supply current in compiled SRAM at Vdd={vdd:g} V, en={en:g} V')
        for bank in range(banks):
            active = en > .5*vdd and (banks == 1 or bank == int(address >= .5))
            bank_v, drive, bitline = (data[key][i] for key in vectors[1+3*bank:4+3*bank])
            if not (math.isclose(bank_v, vdd if active else 0, abs_tol=1e-6)
                    and math.isclose(drive, 0 if active else vdd, abs_tol=1e-6)):
                raise ValueError(f'Incorrect compiled SRAM bank or row selection at bias point {i}')
            # Allow the finite on-resistance of the bitline switch under cell load.
            if not math.isclose(bitline, .5*vdd if active else vdd, abs_tol=.01*vdd):
                raise ValueError(f'Incorrect compiled SRAM bitline connection at bias point {i}')


def trace_names(files):
    return tuple(name.removesuffix('.cir') + '.dat' for name in files if name.endswith('.cir'))


def run_spice(work):
    traces = legacy.run_spice(work)
    spice = executable('ngspice')
    run = subprocess.run([spice, '-n', '-Dno_spinit', '-b', 'array.cir'], cwd=work,
                         env=single_thread_env(), capture_output=True, text=True, timeout=300, check=True)
    log = run.stdout + run.stderr
    if re.search(r'(?im)^\s*(error|fatal|doanalyses|.*simulation\(s\) aborted)\b', log):
        raise ValueError(f'ngspice failed in array: {log[-1000:]}')
    path = work / 'array.dat'
    path.chmod(0o600)
    traces[path.name] = path.read_bytes()
    return traces


def static_noise_margin(vin, left, right):
    """Keep signed peaks on the bit bench's unscaled diagonals until both lobes close."""
    ul, vl = zip(*((x - y, x + y) for x, y in zip(vin, left)))
    ur, vr = zip(*((y - x, x + y) for x, y in reversed(list(zip(vin, right)))))
    if any(a >= b for u in (ul, ur) for a, b in zip(u, u[1:])):
        raise ValueError('VTC folds along the square diagonal')
    lo, hi = max(ul[0], ur[0]), min(ul[-1], ur[-1])
    lobes, previous, peak = [], 0.0, None
    for u in sorted({x for x in (*ul, *ur) if lo <= x <= hi}):
        gap = measure.interpolate(ul, vl, u) - measure.interpolate(ur, vr, u)
        if gap == 0 or previous * gap < 0:
            if peak:
                lobes.append(peak)
            peak = 0.0
        if peak is not None and abs(gap) > abs(peak):
            peak = gap
        previous = gap
    if len(lobes) == 2 and lobes[0] * lobes[1] < 0:
        return tuple(abs(p) / 2 for p in lobes)
    return 0.0, 0.0


def readback(time_ps, nodes, supply, write, read_pulse, sense_delay, *, min_sense_v=1e-3):
    if not math.isfinite(min_sense_v) or min_sense_v <= 0:
        raise ValueError('min_sense_v must be finite and positive')
    q, qb, bl, blb = (nodes[key] for key in bench.TRANSIENT_VECTORS)
    before, sense = read_pulse[0] - 5, read_pulse[0] + sense_delay
    prior = measure.stored_bit(*(measure.interpolate(time_ps, v, write[0] - 5) for v in (q, qb)), supply)
    held = list(zip(*(measure.window(time_ps, v, write[1] + 100, before) for v in (q, qb))))
    read = list(zip(*(measure.window(time_ps, v, before, read_pulse[1] + 100) for v in (q, qb))))
    written = measure.stored_bit(*held[0], supply)
    held_bit = measure.stored_bit(*held[-1], supply)
    end_bit = measure.stored_bit(*read[-1], supply)
    separation = None if held_bit is None else min(a - b if held_bit else b - a for a, b in read)
    sensed = measure.interpolate(time_ps, bl, sense) - measure.interpolate(time_ps, blb, sense)
    return dict(prior_bit=prior, written_bit=written, held_bit=held_bit, post_read_bit=end_bit,
                hold_retained=written is not None and all(measure.stored_bit(*p, supply) == written for p in held),
                sensed_bit=int(sensed > 0) if abs(sensed) >= min_sense_v else None, bl_minus_blb_v=sensed,
                read_retained=separation is not None and end_bit == held_bit and separation > 0,
                min_read_node_separation_v=separation)


def observations(size, traces):
    axis, volts = measure.load_samples(SampleFile('dc.dat', traces['dc.dat']), 'v-sweep', DC, 0, 1)
    if min(static_noise_margin(axis, volts['v(q)'], volts['v(qb)'])) < bench.LIMITS_V['read_snm']:
        raise ValueError('Invalid read SNM')
    for bit in (0, 1):
        name = f'bit{bit}.dat'
        times, nodes = measure.load_samples(SampleFile(name, traces[name]), 'time', TRAN, 0, STOP_PS * 1e-12)
        result = readback([t * 1e12 for t in times], nodes, 1, legacy.WRITE, legacy.READ, bench.SENSE_DELAY_PS)
        if errors := measure.functional_errors(bit, result):
            raise ValueError(', '.join(errors))
    return legacy.observations(size, traces)


def receipt(kind, size, fault, files, traces):
    if fault != 'none':
        raise ValueError('A mandatory fault cannot produce a success receipt')
    hashes = {name: digest(raw) for name, raw in files.items()}
    dependencies = {p: digest((ROOT/p).read_bytes()) for p in
                    ('tech/stack.json', 'tech/rules.json', 'tech/layers.json',
                     'examples/sram/bit/measure.py', 'examples/sram/bit/bench.py', 'checks/sram/core/bench.py')}
    for location in (__file__, legacy.__file__):
        source = Path(location).resolve()
        dependencies[source.relative_to(ROOT).as_posix()] = digest(source.read_bytes())
    banks, bits = BANKS[size]
    record = dict(schema=1, kind=kind, size=size, fault=fault, banks=banks, rows_per_bank=ROWS,
                  bits_per_word=bits, input_digest=digest(canonical_json([hashes, dependencies])), files=hashes)
    if kind == 'simulate':
        check_compiled(size, traces['array.dat'])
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
        names = trace_names(files)
        if set(os.listdir(fd)) != {'receipt.json', *files, *names}:
            raise ValueError('Unexpected bundle inventory')
        for name, expected in files.items():
            if read_file(fd, name, limit=len(expected), private=True) != expected:
                raise ValueError(f'Input differs from compiler: {name}')
        traces = {name: read_file(fd, name, limit=2**20, private=True) for name in names}
        if canonical_json(receipt(kind, size, fault, files, traces)) != raw:
            raise ValueError('Receipt differs from sealed inputs or measured traces')
        if kind == 'simulate':
            with TemporaryDirectory(prefix='sram-replay-') as scratch:
                work = Path(scratch)
                for name, content in files.items():
                    write_private_file(work / name, content)
                if run_spice(work) != traces:
                    raise ValueError('Measured traces differ from live replay')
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
