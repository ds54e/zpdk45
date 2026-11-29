# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""First-round MOS-capacitor evidence, not a registered library acceptance check.

Run with the pinned tools. Output CSV curves and a JSON summary under build/.
A >10% noninverted-region disagreement returns 1 and requires a decision;
this script never changes a card, target, tolerance or generated library.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
from contextlib import ExitStack
import csv
import fcntl
import hashlib
import json
import math
import os
import re
from tempfile import NamedTemporaryFile, TemporaryDirectory
import time

from checks.mixed.execution import timed_run
from models.passive.moscap import ROOT, cards, from_cards

CORNERS = ('tt', 'ff', 'ss')
DECK_HANG_GUARD_S = 60
VERSION_HANG_GUARD_S = 60
# Project measurement settings, not a validated operating envelope.
FREQUENCY = 1e6
BIASES = tuple(i/100 for i in range(-100, 101))
AC_BIASES = (-1., -.5, -.3, 0., .25, .5, .75, 1.)
DC_VECTORS = ('v-sweep', 'v(g)', '@m.x1.m1[cgg]', '@m.x1.m1[vth]', '@m.x1.m1[cgso]', '@m.x1.m1[cgdo]')
AC_VECTORS = ('frequency', 'imag(i(Vg))')
TOLERANCE = .10  # Task's fixed stop threshold, not a model acceptance tolerance.


def geometry():
    params = json.loads((ROOT/'devices/pfet_core.json').read_text())['parameters']
    return tuple(params[key]['max']*1e-9 for key in ('W', 'L'))


def relative_error(measured, reference):
    if not all(math.isfinite(v) and v > 0 for v in (measured, reference)):
        raise ValueError('capacitances must be finite and positive')
    return abs(measured-reference)/reference


def compare(rows):
    # Threshold is reported by the actual card at Vds=Vbs=0. Also report a
    # conservative subset away from weak inversion; neither mask is tuned.
    noninverted = [r for r in rows if r['gate_v'] > -r['threshold_magnitude_v']]
    conservative = [r for r in noninverted if r['gate_v'] >= 0]
    if not noninverted or not conservative:
        raise ValueError('missing noninverted capacitance samples')
    def worst(subset):
        return max(subset, key=lambda r: r['relative_error'])
    return dict(noninverted_points=len(noninverted), worst=worst(noninverted),
                worst_at_nonnegative_gate=worst(conservative),
                exceeding_stop_threshold=sum(r['relative_error'] > TOLERANCE for r in noninverted),
                passed=all(r['relative_error'] <= TOLERANCE for r in noninverted))


def deck(corner):
    w, length = geometry()
    library = ROOT/'models/lib'/('zpdk45_mc.lib' if corner == 'tt' else 'zpdk45_corner.lib')
    lines = ['* Project-authored pMOS gate-capacitance evidence',
             f'.lib "{library}" {corner}', '.temp 27',
             '.options reltol=1e-9 abstol=1e-18 vntol=1e-12', 'Vg g 0 0 ac 1',
             f'X1 0 g 0 0 pfet_core_x w={w:.17g} l={length:.17g} nf=1 m=1',
             '.control', 'set wr_singlescale', 'set wr_vecnames', 'set numdgt=17',
             'save v(g) @m.x1.m1[cgg] @m.x1.m1[vth] @m.x1.m1[cgso] @m.x1.m1[cgdo]',
             'dc Vg -1 1 .01',
             'wrdata dc.dat v(g) @m.x1.m1[cgg] @m.x1.m1[vth] @m.x1.m1[cgso] @m.x1.m1[cgdo]']
    for i, bias in enumerate(AC_BIASES):
        lines += [f'alter Vg dc = {bias}', 'save all',
                  f'ac lin 1 {FREQUENCY:g} {FREQUENCY:g}',
                  f'wrdata ac-{i}.dat imag(i(Vg))']
    lines += ['quit', '.endc', '.end', '']
    return '\n'.join(lines)


def table(path, vectors, count):
    lines = path.read_text().splitlines()
    if not lines or tuple(lines[0].split()) != vectors:
        raise ValueError('unexpected simulator table columns in '+path.name)
    result = [list(map(float, line.split())) for line in lines[1:]]
    if (len(result) != count or any(len(row) != len(vectors) or
            not all(math.isfinite(v) for v in row) for row in result)):
        raise ValueError('malformed or incomplete simulator table')
    return result


def csv_file(path, rows):
    with path.open('w', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def run(out):
    return _publish(out, _measure)


def _publish(out, generate):
    """Validate the full attempt before replacing its own output files."""
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=f'.{out.name}-attempt-', dir=out.parent) as directory:
        work = Path(directory)
        try:
            result = generate(work)
        except Exception as exc:
            receipts = sorted(work.rglob('*.execution.json'))
            if receipts:
                try:
                    with NamedTemporaryFile(mode='w', prefix=f'.{out.name}-timings-', suffix='.jsonl',
                                            dir=out.parent, delete=False) as log:
                        for receipt in receipts:
                            log.write(json.dumps(json.loads(receipt.read_text()))+'\n')
                    exc.add_note(f'Execution timings: {log.name}')
                except (OSError, ValueError) as error:
                    exc.add_note(f'Could not save execution timings: {error}')
            raise
        out.mkdir(exist_ok=True)
        directory_fd = os.open(out, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(directory_fd, fcntl.LOCK_EX)
            _replace_evidence_files(out, work)
        finally:
            os.close(directory_fd)
    return result


def _replace_evidence_files(out, work):
    paths = sorted((path.relative_to(work) for path in work.rglob('*') if path.is_file()),
                   key=lambda path: (path.name.endswith('summary.json'), -len(path.parts), path))
    missing_dirs = set()
    backups = {}
    backup_dir = work/'.previous'
    for path in paths:
        target = out/path
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise ValueError(f'Invalid evidence file destination: {target}')
        for parent in target.parents:
            if parent == out:
                break
            if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
                raise ValueError(f'Invalid evidence directory destination: {parent}')
            if not parent.exists():
                missing_dirs.add(parent)
        if target.exists():
            backup = backup_dir/path
            backup.parent.mkdir(parents=True, exist_ok=True)
            backup.hardlink_to(target)
            backups[path] = backup

    # Keep the old files until every replacement succeeds. Undo new files
    # and directories too, leaving user files and their directories in place.
    with ExitStack() as rollback:
        for parent in sorted(missing_dirs, key=lambda path: (len(path.parts), path)):
            parent.mkdir()
            rollback.callback(parent.rmdir)
        for path in paths:
            target = out/path
            (work/path).replace(target)
            if path in backups:
                rollback.callback(backups[path].replace, target)
            else:
                rollback.callback(target.unlink)
        rollback.pop_all()


def _measure(out):
    start = time.monotonic()
    out.mkdir(parents=True, exist_ok=True)
    executable = os.environ.get('NGSPICE') or str(Path(os.environ['TOOLS_PREFIX'])/'bin/ngspice')
    version = timed_run([executable, '-n', '--version'], out/'ngspice-version.log',
                        mode='version', tool='ngspice', timeout=VERSION_HANG_GUARD_S,
                        capture_output=True, text=True, check=True).stdout
    if not re.search(r'ngspice[-\s]+44\.2\b', version, re.I):
        raise ValueError('requires pinned ngspice 44.2')
    cap = from_cards()
    physical = from_cards(physical_oxide=True)
    area = math.prod(geometry())
    summaries, all_rows = {}, []
    for corner in CORNERS:
        work = out/corner
        work.mkdir(exist_ok=True)
        (work/'bench.cir').write_text(deck(corner))
        proc = timed_run([executable, '-n', '-b', 'bench.cir'], work/'ngspice.log',
                         case=corner, mode='varactor-evidence', tool='ngspice', cwd=work,
                         capture_output=True, text=True, timeout=DECK_HANG_GUARD_S)
        log = proc.stdout+'\n'+proc.stderr
        (work/'ngspice.log').write_text(log)
        if proc.returncode or re.search(r'(?im)^\s*(error|fatal)|no such|unknown parameter|not converg', log):
            raise ValueError('native pMOS measurement failed: '+corner)
        dc = table(work/'dc.dat', DC_VECTORS, len(BIASES))
        rows = []
        for expected, (axis, voltage, cgg, threshold, cgso, cgdo) in zip(BIASES, dc):
            if max(abs(axis-expected), abs(voltage-expected)) > 1e-10:
                raise ValueError('unexpected DC voltage grid')
            point = cap.point(voltage)
            prediction = point['capacitance_f_m2']
            rows.append(dict(corner=corner, gate_v=voltage,
                pmos_cgg_f_m2=cgg/area, poisson_nplus_f_m2=prediction,
                poisson_physical_oxide_f_m2=physical.point(voltage)['capacitance_f_m2'],
                relative_error=relative_error(cgg/area, prediction),
                threshold_magnitude_v=abs(threshold),
                pmos_edge_capacitance_f_m2=(cgso+cgdo)/area,
                surface_potential_v=point['surface_potential_v'],
                charge_c_m2=point['gate_charge_c_m2']))
        ac_rows = []
        for i, bias in enumerate(AC_BIASES):
            frequency, current = table(work/f'ac-{i}.dat', AC_VECTORS, 1)[0]
            if frequency != FREQUENCY:
                raise ValueError('unexpected AC frequency')
            measured = -current/(2*math.pi*frequency)/area
            row = rows[round((bias+1)*100)]
            expected = row['pmos_cgg_f_m2']+row['pmos_edge_capacitance_f_m2']
            error = relative_error(measured, expected)
            if error > 1e-6:  # Project numerical cross-check, not physical agreement.
                raise ValueError('AC does not reproduce intrinsic plus edge capacitance')
            ac_rows.append(dict(gate_v=bias, ac_total_f_m2=measured,
                                dc_plus_edges_f_m2=expected, relative_error=error))
        csv_file(work/'ac.csv', ac_rows)
        summaries[corner] = compare(rows)
        summaries[corner]['pmos_inversion_threshold_v'] = -rows[100]['threshold_magnitude_v']
        summaries[corner]['ac_crosscheck_max_relative'] = max(r['relative_error'] for r in ac_rows)
        summaries[corner]['at_positive_one_volt'] = rows[-1]
        all_rows += rows
    csv_file(out/'curves.csv', all_rows)
    # Negative controls of the evidence's numerical and physical invariants.
    wrong_sign_detected = False
    try:
        relative_error(-1., 1.)
    except ValueError:
        wrong_sign_detected = True
    from dataclasses import replace
    doubled = replace(cap, cox_f_m2=cap.cox_f_m2/2)
    oxide_doubled_detected = relative_error(doubled.point(100)['capacitance_f_m2'], cap.cox_f_m2) > TOLERANCE
    good_limit = cap.point(100)['capacitance_f_m2']/cap.cox_f_m2
    if not (wrong_sign_detected and oxide_doubled_detected and good_limit > .99):
        raise ValueError('oxide limit or deliberate-failure control failed')
    inputs = cards()
    result = dict(status='pass' if all(r['passed'] for r in summaries.values()) else 'stop: disagreement exceeds 10%',
        temperature_c=27, frequency_hz=FREQUENCY, area_m2=area,
        relative_error_denominator='one-dimensional n+ gate solution', tolerance=TOLERANCE,
        comparison_limit='Raw equal terminal bias; pMOS gate work function is not the n+ gate work function. No horizontal alignment or fitting.',
        flatband_nplus_project_v=cap.flatband_v, doping_m3=cap.doping_m3,
        electrical_cox_f_m2=cap.cox_f_m2, physical_cox_f_m2=physical.cox_f_m2,
        oxide_limit_at_100v_ratio=good_limit,
        oxide_limit_note='Mathematical asymptote only, outside any proposed operating voltage range.',
        controls=dict(wrong_capacitance_sign_detected=wrong_sign_detected,
                      doubled_oxide_detected=oxide_doubled_detected), corners=summaries,
        inputs=inputs, library_sha256={name: hashlib.sha256((ROOT/'models/lib'/name).read_bytes()).hexdigest()
            for name in ('zpdk45.lib', 'zpdk45_mc.lib', 'zpdk45_corner.lib')},
        wall_seconds=round(time.monotonic()-start, 3))
    (out/'summary.json').write_text(json.dumps(result, indent=2, allow_nan=False)+'\n')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, default=ROOT/'build/varactor-evidence')
    parser.add_argument('--aligned', action='store_true',
                        help='run the four project-selected p+ gate alignments')
    args = parser.parse_args()
    result = run_aligned(args.out.resolve()) if args.aligned else run(args.out.resolve())
    print(result['status'])
    print('Evidence seconds:', result['wall_seconds'])
    return 0 if result['status'] == 'pass' else 1


def run_aligned(out):
    return _publish(out, _measure_aligned)


def _measure_aligned(out):
    from models.passive.moscap_alignment import NI_27_M3, align, candidate, monotone_error_bound
    start = time.monotonic()
    raw = _measure(out/'unshifted')
    with (out/'unshifted/curves.csv').open() as handle:
        rows = [{key: value if key == 'corner' else float(value)
                 for key, value in row.items()} for row in csv.DictReader(handle)]
    summaries, curves, monotone_bounds = [], [], {}
    for oxide in ('toxe', 'toxp'):
        for doping in ('ndep', 'k1'):
            cap = candidate(oxide, doping)
            for corner in CORNERS:
                measured = [r for r in rows if r['corner'] == corner]
                noninverted = [r for r in measured if r['gate_v'] > -r['threshold_magnitude_v']]
                monotone_bounds[corner] = monotone_error_bound(noninverted)
                aligned, result = align(cap, noninverted)
                result.update(oxide=oxide, doping=doping, corner=corner,
                              passed=result['worst_relative_error'] <= TOLERANCE)
                summaries.append(result)
                for row in measured:
                    point = aligned.point(row['gate_v'])
                    prediction = point['capacitance_f_m2']
                    curves.append(dict(oxide=oxide, doping=doping, corner=corner,
                        gate_v=row['gate_v'], pmos_cgg_f_m2=row['pmos_cgg_f_m2'],
                        poisson_pplus_f_m2=prediction,
                        relative_error=relative_error(row['pmos_cgg_f_m2'], prediction),
                        noninverted=row['gate_v'] > -row['threshold_magnitude_v'],
                        poisson_inversion_clamped=point['inversion_clamped'],
                        surface_potential_v=point['surface_potential_v'],
                        gate_drop_v=point['gate_drop_v']))
    passing = [dict(oxide=oxide, doping=doping) for oxide in ('toxe', 'toxp')
               for doping in ('ndep', 'k1') if all(r['passed'] for r in summaries
                   if r['oxide'] == oxide and r['doping'] == doping)]
    csv_file(out/'aligned-summary.csv', summaries)
    csv_file(out/'aligned-curves.csv', curves)
    result = dict(status='pass' if passing else 'stop: no aligned combination meets 10%',
        tolerance=TOLERANCE, passing_combinations=passing, comparisons=summaries,
        alignment='Minimax relative error; one free Vfb per combination and corner; all other inputs fixed.',
        relative_error_denominator='one-dimensional p+ gate solution',
        noninverted_mask='Vg greater than negative ngspice operating-point threshold magnitude, unchanged.',
        project_values=dict(intrinsic_density_at_27c_m3=NI_27_M3),
        monotone_curve_error_lower_bounds=monotone_bounds,
        physics='Boltzmann n-well Poisson; uniform p+ poly depletion for Qg<0; ideal poly accumulation; equilibrium HF clamp at psi=-2*phiF.',
        inputs=raw['inputs'], library_sha256=raw['library_sha256'],
        source_sha256={name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest()
            for name in ('models/passive/moscap.py', 'models/passive/moscap_alignment.py',
                         'models/passive/varactor_evidence.py')},
        native_measurement_seconds=raw['wall_seconds'],
        wall_seconds=round(time.monotonic()-start, 3))
    (out/'aligned-summary.json').write_text(json.dumps(result, indent=2, allow_nan=False)+'\n')
    return result


if __name__ == '__main__':
    raise SystemExit(main())
