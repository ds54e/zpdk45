# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Audit live BSIM4 noise and Gummel symmetry or summarize collected S4 data.

Each S4 JSON file contains a case, or a nonempty "rows" array of cases
with optional common fields at the top level. A case has family, corner,
temperature_C, fdt (gds_s and sid_a2_hz), noise ([frequency_Hz, flicker
PSD in A²/Hz] pairs), and gummel ([vx_V, signed channel current in A]
pairs). Other fields, including gm/Id data, can accompany the cases.
"""

import argparse
from itertools import pairwise
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python

require_python()

from checks.common import ROOT, single_thread_env
from checks.models.noise.fixture import check_scale, sweep, table
from env.lock import load_lock
from generators.klayout.manifest import executable
from tools._receipt_io import canonical, trusted_parent, write_private_file
from tools.shard_plan import parse_json
from tools.release_closure import open_directory, open_entry, output_lock, safe_path


BOLTZMANN = 1.380649e-23
TEMPERATURES = (-40, 27, 125)
MODEL_LIBRARIES = ROOT / 'models/lib'
FIXTURES = {'core': (MODEL_LIBRARIES / 'zpdk45.lib', 100),
            'hvt': (MODEL_LIBRARIES / 'zpdk45_hvt.lib', 100),
            'thkox': (MODEL_LIBRARIES / 'zpdk45_thkox.lib', 180)}
FAMILIES = tuple(f'{polarity}fet_{option}' for option in FIXTURES for polarity in ('n', 'p'))
FDT_LIMIT = 0.01
ODD_LIMIT = 1e-9
# Relative resolution of the one-sided slopes for the project fixture.
C1_LIMIT = 1e-4
S4_FILE_COUNT = 120


class GateFailure(ValueError):
    """A well-formed measurement outside the physical limit."""

    def __init__(self, gate, measurements):
        super().__init__(f'{gate} gate failed')
        self.measurements = measurements


def _number(value):
    try:
        if type(value) in (float, int) and math.isfinite(value):
            return float(value)
    except OverflowError:
        pass
    raise ValueError('Expected a finite real number')


def _pairs(samples, label):
    if not isinstance(samples, (list, tuple)) or any(
        not isinstance(row, (list, tuple)) or len(row) != 2 for row in samples
    ):
        raise ValueError(f'{label} requires coordinate and value pairs')
    return [(_number(x), _number(y)) for x, y in samples]


def verify_fdt(temp_c, gds_s, sid_a2_hz):
    """Compare measured white channel PSD with 4 kBT times small-signal gds."""
    kelvin = _number(temp_c) + 273.15
    gds_s, sid_a2_hz = _number(gds_s), _number(sid_a2_hz)
    expected = 4 * BOLTZMANN * kelvin * gds_s
    if kelvin <= 0 or gds_s <= 0 or sid_a2_hz < 0 or expected <= 0:
        raise ValueError('Invalid FDT temperature, conductance or PSD')
    delta = _number(sid_a2_hz / _number(expected) - 1)
    metrics = dict(gds_s=gds_s, sid_a2_hz=sid_a2_hz, expected_sid_a2_hz=expected,
                   delta_percent=_number(100 * delta))
    if not expected * (1 - FDT_LIMIT) <= sid_a2_hz <= expected * (1 + FDT_LIMIT):
        raise GateFailure('FDT', metrics)
    return metrics


def verify_flicker(samples):
    points = _pairs(samples, 'Flicker spectrum')
    if (len(points) != 46 or not math.isclose(points[0][0], 1, rel_tol=1e-9)
            or not math.isclose(points[-1][0], 1e10, rel_tol=1e-9)
            or any(f1 >= f2 for (f1, _), (f2, _) in pairwise(points))):
        raise ValueError('Flicker requires 46 increasing frequencies from 1 Hz to 10 GHz')
    if any(psd < 0 for _, psd in points):
        raise ValueError('Negative flicker PSD')
    metrics = dict(points=len(points), min_psd_a2_hz=min(psd for _, psd in points))
    if metrics['min_psd_a2_hz'] == 0:
        raise GateFailure('flicker positivity', metrics)
    slopes = [(math.log(y1) - math.log(y2)) / math.log1p((f2 - f1) / f1)
              for (f1, y1), (f2, y2) in pairwise(points)]
    metrics.update(min_decay_exponent=min(slopes), max_decay_exponent=max(slopes))
    if any(y1 <= y2 for (_, y1), (_, y2) in pairwise(points)):
        raise GateFailure('flicker slope', metrics)
    return metrics


def _odd_residual(currents):
    maximum = 0.0
    for plus, minus in currents:
        scale = max(abs(plus), abs(minus), 1e-15)
        total = plus + minus
        residual = abs(total) / scale if math.isfinite(total) else abs(plus / scale + minus / scale)
        maximum = max(maximum, residual)
    return maximum


def verify_gummel(samples):
    """Test independent signed channel currents and the two limits of dId/dvx."""
    points = sorted(_pairs(samples, 'Gummel sweep'))
    zero = len(points) // 2
    if (len(points) < 5 or len(points) % 2 == 0 or points[zero][0] != 0
            or any(x1 >= x2 for (x1, _), (x2, _) in pairwise(points))):
        raise ValueError('Gummel sweep requires zero and at least two distinct pairs')
    origin = points[zero][1]
    pairs = list(zip(reversed(points[:zero]), points[zero + 1:], strict=True))
    if any(not math.isclose(-low[0], high[0], rel_tol=1e-9) for low, high in pairs):
        raise ValueError('Gummel sweep voltages must pair about zero')
    odd = max(_odd_residual((low[1], high[1]) for low, high in pairs),
              _odd_residual([(origin, origin)]))

    # One-sided differences at two resolutions. Their stability also detects
    # an odd curve whose derivative diverges or oscillates around zero.
    slopes = [_number((current - origin) / vx)
              for pair in pairs[:2] for vx, current in pair]
    left, right = slopes[:2]
    g0 = left / 2 + right / 2
    scale = max(max(map(abs, slopes)), 1e-15)
    c1 = max(slopes) / scale - min(slopes) / scale
    metrics = dict(odd_residual=odd, c1_relative_error=c1, step_v=pairs[0][1][0],
                   left_slope_a_per_v=left, right_slope_a_per_v=right,
                   samples=len(points))
    if odd > ODD_LIMIT:
        raise GateFailure('Gummel odd symmetry', metrics)
    if g0 <= 0:
        raise GateFailure('Gummel conductance', metrics)
    if c1 > C1_LIMIT:
        raise GateFailure('Gummel C1', metrics)
    return metrics


def _audit_case(case):
    if not isinstance(case, dict):
        raise ValueError('A case must be a JSON object')
    try:
        family, corner, temp = case['family'], case['corner'], _number(case['temperature_C'])
        if family not in FAMILIES or not isinstance(corner, str) or not corner.strip():
            raise ValueError('Invalid family or corner')
        fdt = case['fdt']
        gates = (
            ('fdt', verify_fdt, (temp, fdt['gds_s'], fdt['sid_a2_hz'])),
            ('flicker', verify_flicker, (case['noise'],)),
            ('gummel', verify_gummel, (case['gummel'],)),
        )
    except (KeyError, TypeError) as error:
        raise ValueError(f'Missing or malformed case fields: {error}') from error
    result = dict(family=family, corner=corner, temperature_C=temp, violations=[])
    for key, check, args in gates:
        try:
            result[key] = check(*args)
        except GateFailure as error:
            result[key] = error.measurements
            result['violations'].append(str(error))
    return result


def _report(cases, **metadata):
    cases.sort(key=lambda case: (case['family'], case['corner'], case['temperature_C']))
    return dict(schema_version=1, passed=not any(case['violations'] for case in cases),
                cases=cases, **metadata)


def aggregate_s4(directory, *, output=None):
    """Validate all capture files before returning a deterministically ordered receipt."""
    root = safe_path(directory)
    out = None if output is None else safe_path(output)
    if not root.is_dir():
        raise ValueError('S4 input must be a directory')
    paths = sorted(path for path in root.rglob('*.json') if path != out)
    cases, seen = [], set()
    for path in paths:
        name = path.relative_to(root).as_posix()
        try:
            with open_directory(path.parent) as parent:
                with open_entry(parent, path.name, directory=False) as fd:
                    with open(fd, 'rb', closefd=False) as stream:
                        document = parse_json(stream.read())
            if isinstance(document, dict) and 'rows' in document:
                rows = document.pop('rows')
                if (not isinstance(rows, list) or not rows
                        or any(not isinstance(row, dict) for row in rows)):
                    raise ValueError('Expected a nonempty rows array of case objects')
                rows = [document | row for row in rows]
            else:
                rows = [document]
            for row in rows:
                case = _audit_case(row)
                key = (case['family'], case['corner'], case['temperature_C'])
                if key in seen:
                    raise ValueError(f'Duplicate S4 case {key}')
                seen.add(key)
                cases.append(dict(case, source=name))
        except (ValueError, OSError) as error:
            raise ValueError(f'{name}: {error}') from error
    if len(paths) != S4_FILE_COUNT:
        raise ValueError(f'Expected {S4_FILE_COUNT} S4 files, found {len(paths)}')
    if {case['family'] for case in cases} != set(FAMILIES):
        raise ValueError('S4 cube is missing MOS families')
    return _report(cases, file_count=len(paths))


def _run_spice(args, work):
    result = subprocess.run([executable('ngspice'), '-n', '-Dno_spinit', *args], cwd=work,
                            capture_output=True, text=True, timeout=30,
                            env=single_thread_env(extra={'LC_ALL': 'C'}))
    output = result.stdout + result.stderr
    if result.returncode or re.search(r'(?im)\berror\b|\bfatal\b|aborted|unknown parameter', output):
        raise ValueError(f'ngspice failed in {work.name}: {output[-1800:]}')
    return output


def _cap_limits(near, far, columns):
    """Extrapolate the physical terminal capacitances to each side of zero."""
    limits = {}
    for column, name in enumerate(columns):
        left = 2 * near[0][column] - far[0][column]
        right = 2 * near[1][column] - far[1][column]
        limits[name] = dict(left_f=left, right_f=right, step_f=right - left)
    return limits


def _live_case(work, family, temp):
    polarity, option = family.split('_')
    sign = 1 if polarity == 'nfet' else -1
    gate = sign * (1.8 if option == 'thkox' else 1.0)
    library, length = FIXTURES[option]
    device = 'm.xdut.m1' if option == 'thkox' else 'm1'
    instance = (f'Xdut d g s 0 {family}_x' if option == 'thkox' else f'M1 d g s 0 {family}')
    current, gds, cgs, cgd = (f'@{device}[{key}]' for key in ('id', 'gds', 'cgs', 'cgd'))
    thermal, flicker = f'onoise.{device}.id', f'onoise.{device}.1overf'
    frequency = 1e6
    # A nine-step-per-decade sweep sampled at every other point gives 46
    # logarithmically spaced points including both endpoints.
    noise_command, grid = sweep('dec', 9, 1, 1e10)
    step = 2**-19
    dc_columns = f'{current} {cgs} {cgd} i(vd) v(s)'
    (work / 'bench.cir').write_text(f"""ZPDK45 channel noise and symmetric drain/source bias
.lib "../{library.name}" tt
.temp {temp}
.options reltol=1e-10 abstol=1e-20 vntol=1e-14
Vd d 0 0 AC 1
Vcm cm 0 0
Es s cm d cm -1
Vg g 0 {gate:g}
Hprobe out 0 Vd -1
{instance} w=1u l={length}n
.control
set wr_vecnames
set wr_singlescale
set numdgt=17
set sqrnoise
save all {current} {gds} {cgs} {cgd}
op
wrdata op.dat {gds} v(s)
noise v(out) vd lin 1 {frequency:g} {frequency:g} 1
setplot noise1
wrdata white.dat {thermal}
dc vd {-2*step:.17g} {2*step:.17g} {step:.17g}
wrdata near.dat {dc_columns}
dc vd {-2**-6:.17g} {2**-6:.17g} {2**-10:.17g}
wrdata wide.dat {dc_columns}
alter Vcm {sign*0.25}
alter Vd {sign*0.5}
noise v(out) vd {noise_command} 1
setplot noise2
wrdata flicker.dat {flicker}
quit
.endc
.end
""", encoding='ascii')
    _run_spice(['-b', 'bench.cir'], work)
    (vd, gds_s, vs), = table(work / 'op.dat', ('d', gds, 'v(s)'), 1)
    check_scale(vd - vs, 0)
    (white_hz, sid), = table(work / 'white.dat', ('frequency', thermal), 1)
    check_scale(white_hz, frequency)
    noise = table(work / 'flicker.dat', ('frequency', flicker), len(grid))
    for expected, (actual, _) in zip(grid, noise, strict=True):
        check_scale(actual, expected)

    columns = ('v-sweep', *dc_columns.split())
    near = table(work / 'near.dat', columns, 5)
    wide = table(work / 'wide.dat', columns, 33)
    gummel, terminal, caps = {}, {}, {}
    for vx, ids, cgs_f, cgd_f, branch, vs in wide + near:
        check_scale(vs, -vx)
        # BSIM reports Ids and capacitance in its forward/reverse internal
        # orientation. Restore the physical terminal labels at reverse bias.
        gummel[vx] = -ids if vx < 0 else ids
        terminal[vx] = -branch
        caps[vx] = (cgd_f, cgs_f) if sign * vx < 0 else (cgs_f, cgd_f)

    case = dict(family=family, corner='tt', temperature_C=temp,
                fdt=dict(gds_s=gds_s, sid_a2_hz=sid),
                noise=noise[::2], gummel=list(gummel.items()))
    result = _audit_case(case)
    result['fixture'] = dict(width_nm=1000, length_nm=length, gate_v=gate,
                             fdt_frequency_hz=frequency, flicker_vds_v=sign * 0.5)
    result['model_form_limits'] = {
        'zero_vds_fdt_delta_percent': result['fdt']['delta_percent'],
        'bsim4_8_zero_vds_intrinsic_capacitances': _cap_limits(
            (caps[-step], caps[step]), (caps[-2 * step], caps[2 * step]), ('cgs', 'cgd')),
        'drain_terminal_including_leakage': dict(
            zero_bias_a=terminal[0],
            odd_residual=_odd_residual((terminal[-x], terminal[x]) for x in terminal if x > 0)),
    }
    return result


def audit_live(families=FAMILIES):
    """Measure the shipped TT models with the tool version in the lock."""
    version = next(pin['version'] for pin in load_lock() if pin['name'] == 'ngspice')
    with TemporaryDirectory(prefix='noise-gummel-') as directory:
        work = Path(directory)
        banner = _run_spice(['--version'], work)
        if not re.search(rf'\bngspice-{re.escape(version)}(?![\w.])', banner):
            raise ValueError(f'Expected pinned ngspice-{version}')
        for library, _ in FIXTURES.values():
            shutil.copyfile(library, work / library.name)
        cases = []
        for family in families:
            for temp in TEMPERATURES:
                bench = work / f'{family}_{temp}'
                bench.mkdir()
                cases.append(_live_case(bench, family, temp))
    return _report(cases, simulator=f'ngspice-{version}', omp_thread_limit=1)


def _publish(path, raw):
    path = safe_path(path)
    with open_directory(path.parent) as parent, output_lock(parent):
        trusted_parent(parent)
        fd_path = Path(f'/proc/self/fd/{parent}')
        with TemporaryDirectory(dir=fd_path, prefix='.noise-gummel-') as directory:
            stage = Path(directory)
            write_private_file(stage / 'receipt.json', raw)
            with open_entry(parent, stage.name, directory=True) as staged:
                if safe_path(path) != path or not os.path.samestat(path.parent.stat(), os.fstat(parent)):
                    raise ValueError('Output path changed during publication')
                trusted_parent(parent)
                os.replace('receipt.json', path.name, src_dir_fd=staged, dst_dir_fd=parent)
        os.fsync(parent)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--family', choices=FAMILIES, action='append', help='live family, repeatable')
    mode.add_argument('--s4-dir', type=Path, help='directory containing collected S4 JSON')
    parser.add_argument('--out', type=Path, help='write a private JSON receipt')
    args = parser.parse_args(argv)
    try:
        if args.s4_dir is not None:
            if args.out is None:
                parser.error('--s4-dir requires --out (for example s4_audit_summary.json)')
            report = aggregate_s4(args.s4_dir, output=args.out)
        else:
            report = audit_live(args.family or FAMILIES)
        raw = canonical(report)
        if args.out is None:
            sys.stdout.buffer.write(raw)
        else:
            _publish(args.out, raw)
        return 0 if report['passed'] else 1
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(2, f'{parser.prog}: {error}\n')


if __name__ == '__main__':
    raise SystemExit(main())
