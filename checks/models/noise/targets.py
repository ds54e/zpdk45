# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measure the existing long-device targets at their prescribed biases."""
import math

from models.fit.measure import af_extract, threshold
from models.fit.scoring import assess, targets
from .equations import Case, PROBE_OHM, psd
from .fixture import check_scale, execute, operating_point, sweep, table


def target_spectrum(exe, directory, library, case, plan):
    command, grid = plan
    execute(exe, directory, 'target', library, case, [
        f'noise v(out) vg {command}', 'setplot noise1', 'wrdata target.dat onoise_spectrum'])
    rows = table(directory/'target.dat', ('frequency', 'onoise_spectrum'), len(grid))
    sid = []
    for (hz, amplitude), expected in zip(rows, grid, strict=True):
        check_scale(hz, expected)
        sid.append(psd(amplitude, PROBE_OHM))
    if min(sid) <= 0:
        raise ValueError('nonpositive target spectrum')
    return sid


def extract(exe, directory, library, polarity, *, exponent_only=False):
    import numpy as np

    prefix = polarity.upper() + '-L-'
    def device(vgs, vds):
        return Case('target', polarity, 1000, vgs, vds, 27)

    values = {}
    if not exponent_only:
        case = device(0, 0.05)
        execute(exe, directory, 'threshold', library, case, [
            f'dc vg 0 {case.sign} {case.sign * 0.005}', 'wrdata threshold.dat i(vs)'])
        dc = table(directory/'threshold.dat', ('v-sweep', 'i(vs)'), 201)
        for i, (v, _) in enumerate(dc):
            check_scale(v, case.sign*i*0.005)
        vt = threshold([abs(v) for v, _ in dc], [abs(amps) for _, amps in dc], 1e-7)
        x, y = [], []
        for i, od in enumerate(np.arange(0.1, min(0.6, 1-vt) + 1e-9, 0.05)):
            case = device(vt + od, vt + od)
            work = directory/f'bias-{i}'
            sid, = target_spectrum(exe, work, library, case, sweep('lin', 1, 10, 10))
            op = operating_point(exe, work, library, case)
            x.append(abs(op['terminal_id']) / op['terminal_gm'])
            y.append(math.sqrt(sid) / op['terminal_gm'])
        if len(x) < 3:
            raise ValueError('insufficient L-10 bias points')
        slope, intercept = np.polyfit(x, y, 1)
        if not math.isfinite(intercept) or intercept <= 0 or not math.isfinite(slope):
            raise ValueError('invalid L-10 regression')
        values[prefix+'10'] = dict(S_fb=float(intercept**2), omega=float(slope/intercept))

    plan = sweep('dec', 10, 1, 5e4)
    sid = target_spectrum(exe, directory/'exponent', library, device(1, 1), plan)
    exponent = af_extract(plan[1], sid)
    if not math.isfinite(exponent):
        raise ValueError('invalid L-11 exponent')
    values[prefix+'11'] = exponent
    specs = {r['id']: r for r in targets(polarity)}
    return [assess(specs[key], values) for key in values]
