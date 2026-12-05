# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Old/new DC comparison with native junction-current removal controls.

The historical sensitivity and corner receipts retain their original identity.
This sweep checks the effect of adding diffusion geometry at their operating
points, without rewriting those historical measurements as new measurements.
"""
from itertools import zip_longest
import json
import math
from pathlib import Path
import re
import subprocess

from models.fit.config import model
from models.fit.run import parse_library
from models.corner.loader import amplitudes, offsets, CORNERS
from checks.common import write_json, single_thread_env

ROOT = Path(__file__).resolve().parents[3]
JUNCTION_CURRENTS = ('jss','jsd','jsws','jswd','jswgs','jswgd')
SWEEP_START, SWEEP_STOP, SWEEP_STEP = 0, 1.1, .005
SWEEP_SAMPLES = round((SWEEP_STOP - SWEEP_START) / SWEEP_STEP) + 1
BIAS_TOLERANCE_V = 1e-10  # Absolute coordinate allowance used by the model-grid reader.


def cases(root=ROOT):
    receipt = json.loads((root/'models/mc/native-sensitivity.json').read_text())
    shifts = offsets(amplitudes(root))
    result = []
    for c in ('tt', *CORNERS):
        for p in 'np':
            sign = CORNERS.get(c,(0,0))['np'.index(p)]
            shift = float(shifts[p])*sign*(1 if p=='n' else -1)
            for length,widths in receipt['widths_nm'].items():
                for width in widths:
                    for dv,mu in ((0,1), *[(s*.001,1) for s in (-2,-1,1,2)],
                                  *[(0,math.exp(s*.01)) for s in (-2,-1,1,2)]):
                        for vd in ((.05,1) if c=='tt' else (.05,)):
                            result.append(dict(corner=c,polarity=p,width_nm=width,length_nm=int(length),
                                               delvto=shift+dv,mulu0=mu,vd=vd))
    for p in 'np':
        for dv in (-.03,0,.03):
            for vd in (.05,1):
                result.append(dict(corner='calibration',polarity=p,width_nm=1000,length_nm=200,
                                   delvto=dv,mulu0=1,vd=vd))
    return result


def read_table(path, vectors):
    lines = path.read_text().splitlines()
    header = lines[0].split() if lines else []
    expected_header = ['v-sweep', *vectors]
    for column, (expected, actual) in enumerate(zip_longest(expected_header, header), start=1):
        if actual != expected:
            raise ValueError(f'{path}: header column {column}, expected {expected!r}, got {actual!r}')
    if len(lines) - 1 != SWEEP_SAMPLES:
        raise ValueError(f'{path}: expected {SWEEP_SAMPLES} bias rows, got {len(lines) - 1}')

    data = []
    for index, line in enumerate(lines[1:]):
        bias = SWEEP_START + index * SWEEP_STEP
        fields = line.split()
        if len(fields) != len(expected_header):
            raise ValueError(f'{path}: bias {bias:g} V, expected {len(expected_header)} columns, got {len(fields)}')
        try:
            row = list(map(float, fields))
        except ValueError as error:
            raise ValueError(f'{path}: invalid numeric value at expected bias {bias:g} V') from error
        axis = row[0]
        if not math.isfinite(axis):
            raise ValueError(f'{path}: nonfinite bias {axis:g} V, expected {bias:g} V')
        if abs(axis - bias) > BIAS_TOLERANCE_V:
            raise ValueError(f'{path}: expected bias {bias:g} V, got {axis!r} V')
        data.append(row)
    return data


def verify_table_controls(path, vectors):
    lines = path.read_text().splitlines()
    swapped = lines.copy()
    header = swapped[0].split()
    header[1], header[2] = header[2], header[1]
    swapped[0] = ' '.join(header)

    repeated = lines.copy()
    middle = len(lines) // 2
    previous_bias = lines[middle - 1].split(maxsplit=1)[0]
    currents = lines[middle].split(maxsplit=1)[1]
    repeated[middle] = f'{previous_bias} {currents}'

    for name, control in (('dc-swapped-labels.dat', swapped), ('dc-repeated-bias.dat', repeated)):
        copy_path = path.with_name(name)
        copy_path.write_text('\n'.join(control) + '\n')
        try:
            read_table(copy_path, vectors)
        except ValueError:
            continue
        raise ValueError(f'{copy_path}: DC table control was accepted')


def run(executable, work):
    work.mkdir(exist_ok=True)
    cards = parse_library((ROOT/'models/lib/zpdk45.lib').read_text())
    variants = {}
    for p,card in cards.items():
        for tag in ('old','new','oldzero','newzero'):
            value = dict(card)
            if tag.startswith('old'):
                for key in ('dmcg','dmci'): value.pop(key)
            if tag.endswith('zero'):
                value.update(dict.fromkeys(JUNCTION_CURRENTS,0))
            variants[p+tag] = model(p,value,binned=False).replace(p+'fet_core',p+tag)
    planned = cases()
    rows = []
    for start in range(0,len(planned),24):
        batch = planned[start:start+24]
        directory = work/str(start)
        directory.mkdir(exist_ok=True)
        lines = ['* Project DC junction isolation comparison', '.options wnflag=1 reltol=1e-9 abstol=1e-18 vntol=1e-12',
                 '.temp 27', *variants.values(), 'Vgate gate 0 0']
        vectors = []
        for i,case in enumerate(batch):
            p = case['polarity'];sign = 1 if p=='n' else -1
            for tag in ('old','new','oldzero','newzero'):
                suffix = str(i)+tag
                lines += [f'Eg{suffix} g{suffix} 0 gate 0 {sign}',
                          f'Vd{suffix} d{suffix} 0 {sign*case["vd"]}',
                          f'Vs{suffix} s{suffix} 0 0',f'Vb{suffix} b{suffix} 0 0',
                          f'M{suffix} d{suffix} g{suffix} s{suffix} b{suffix} {p+tag} '
                          f'w={case["width_nm"]}n l={case["length_nm"]}n nf=1 '
                          f'delvto={case["delvto"]:.17g} mulu0={case["mulu0"]:.17g}']
                vectors += [f'i({v}{suffix})' for v in ('vd','eg','vs','vb')]
        lines += ['.control','set wr_singlescale','set wr_vecnames','set numdgt=17',
                  f'dc Vgate {SWEEP_START} {SWEEP_STOP} {SWEEP_STEP}',
                  'wrdata dc.dat '+' '.join(vectors),'quit','.endc','.end','']
        (directory/'probe.cir').write_text('\n'.join(lines))
        path = directory/'dc.dat'
        path.unlink(missing_ok=True)
        result = subprocess.run([str(executable), '-n', '-b', 'probe.cir'], cwd=directory,
                                capture_output=True, text=True, env=single_thread_env())
        log = result.stdout+result.stderr
        (directory/'ngspice.log').write_text(log)
        if result.returncode or re.search(r'error|fatal|unknown|aborted',log,re.I):
            raise ValueError('DC comparison simulation failed')
        data = read_table(path, vectors)
        if start == 0:
            verify_table_controls(path, vectors)
        for i,case in enumerate(batch):
            largest = 0.; largest_residual = 0.; changed = 0
            terminal_max = dict.fromkeys(('D','G','S','B'),0.)
            for line in data:
                values = line[1+16*i:1+16*(i+1)]
                old,new,oldzero,newzero = [values[j:j+4] for j in (0,4,8,12)]
                for k in range(4):
                    delta = new[k]-old[k]
                    residual = newzero[k]-oldzero[k]
                    if not all(math.isfinite(v) for v in (delta,residual)):
                        raise ValueError('nonfinite DC current')
                    # Floating subtraction only: 64 representable steps, not a
                    # relaxed electrical target or an absolute current allowance.
                    rounding = 64*max(math.ulp(oldzero[k]),math.ulp(newzero[k]))
                    if abs(residual)>rounding:
                        raise ValueError('DC difference remains with junction currents removed')
                    terminal_max[('D','G','S','B')[k]] = max(terminal_max[('D','G','S','B')[k]],abs(delta))
                    largest = max(largest,abs(delta));largest_residual=max(largest_residual,abs(residual))
                    changed += int(delta!=0)
            rows.append(dict(**case,maximum_difference_a=largest,
                             maximum_without_junctions_a=largest_residual,changed_samples=changed,
                             maximum_difference_by_terminal_a=terminal_max))
    write_json(work/'comparison.json',dict(cases=len(rows),scalar_comparisons=len(rows)*SWEEP_SAMPLES*4,
               maximum_difference_a=max(r['maximum_difference_a'] for r in rows),
               maximum_without_junctions_a=max(r['maximum_without_junctions_a'] for r in rows),rows=rows))
    return len(rows)
