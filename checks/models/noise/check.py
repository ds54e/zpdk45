#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify the shipped core MOS noise spectra against the active BSIM4 equations."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

import csv
from dataclasses import asdict
import math
import os
import re
from tempfile import TemporaryDirectory, mkdtemp
import time

from checks.common import ROOT, main, write_json
from checks.mixed.execution import timed_run
from checks.models.noise import fixture, verify_source
from checks.models.noise.equations import (
    BOLTZMANN, COMPONENT_RTOL, CORNER_RTOL, PROBE_OHM, canonical_cards,
    cases, measured_corner, psd, reference,
)
from checks.models.noise.targets import extract
from checks.models.noise.report import page
from models.corner.loader import tt_section

LIBRARY = ROOT/'models/lib/zpdk45_mc.lib'
VERSION_HANG_GUARD_S = 60
QUANTITIES = ('flicker', 'channel', 'shot', 'floor', 'sid', 'sgate')
CONTROLS = {'kf': ('n', {'flicker_1hz', 'sid', 'corner', 'N-L-10'}),
            'ef': ('p', {'slope', 'corner', 'P-L-11'}),
            'ntnoi': ('np', {'channel', 'floor'})}


def relative(actual, expected):
    if not all(math.isfinite(v) and v >= 0 for v in (actual, expected)):
        raise ValueError('invalid PSD or coefficient')
    if expected == 0:
        if actual != 0:
            raise ValueError('nonzero result for a zero reference')
        return 0.0
    return actual / expected - 1


def measure(exe, directory, library, case, card):
    started = time.monotonic()
    op = fixture.operating_point(exe, directory, library, case)
    ref = reference(case, card, op)
    rf = (4e9, 6e9) if case.role != 'tail' else (8e9, 12e9)
    sweeps = [fixture.sweep('dec', 20, 1, 1e8), fixture.sweep('lin', 5, *rf),
              fixture.sweep('dec', 20, ref.corner/10, ref.corner*1000)]
    samples = fixture.acquire(exe, directory, library, case, sweeps)
    ratios = {}
    rows = []
    failures = set()
    worst = {}
    def compare(name, actual, expected, rtol=COMPONENT_RTOL):
        error = relative(actual, expected)
        worst[name] = max(worst.get(name, 0), abs(error))
        if abs(error) > rtol:
            failures.add(name)
        return error

    thermal_gm = 4 * BOLTZMANN * (273.15 + case.temp_c) * op['gm']
    for hz, gain, out, gate, fl, ch, sh in samples:
        flicker, channel, shot = (psd(amp, PROBE_OHM) for amp in (fl, ch, sh))
        floor = channel + shot
        if min(flicker, channel, floor, out, gate) <= 0:
            raise ValueError('nonpositive active spectrum')
        ratios[hz] = flicker / floor
        sid = ref.flicker_1hz / hz**ref.ef + ref.floor
        measured_sid = psd(out, PROBE_OHM)
        measured_sgate = psd(gate)
        # The fixture identities also hold in mutated models. Inconsistent units
        # or source inventories invalidate a simulation before judging the control.
        if not math.isclose(measured_sid, flicker + floor, rel_tol=1e-9):
            raise ValueError('output PSD differs from the sum of drain sources')
        if not math.isclose(measured_sgate * gain**2, measured_sid, rel_tol=1e-9):
            raise ValueError('input and output spectra disagree with the measured transfer')
        actual = (flicker, channel, shot, floor, measured_sid, measured_sgate)
        expected = (ref.flicker_1hz / hz**ref.ef, ref.channel, ref.shot, ref.floor, sid, sid/gain**2)
        record = dict(hz=hz, Ydg_magnitude_S=gain)
        for key, value, wanted in zip(QUANTITIES, actual, expected, strict=True):
            record[key] = value
            record[key+'_ref'] = wanted
            record[key+'_relative_error'] = compare(key, value, wanted)
        record.update(sid_over_gm2=measured_sid/op['terminal_gm']**2,
                      gamma=floor/thermal_gm, gamma_ref=ref.floor/thermal_gm)
        rows.append(record)

    low, decade = rows[0], rows[20]  # 1 and 10 Hz on the fixed sweep.
    slope = math.log10(low['flicker']/decade['flicker'])
    corner = measured_corner(ratios.items())
    compare('terminal_gm', low['Ydg_magnitude_S'], op['terminal_gm'])
    compare('slope', slope, ref.ef)
    compare('flicker_1hz', low['flicker'], ref.flicker_1hz)
    compare('corner', corner, ref.corner, CORNER_RTOL)
    for row in rows:
        row.update(flicker_1hz=low['flicker'], flicker_1hz_ref=ref.flicker_1hz,
                   fc_Hz=corner, fc_ref_Hz=ref.corner)
    with (directory/'points.csv').open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    summary = dict(case=dict(asdict(case), width_um=case.width_um), op=op, reference=asdict(ref), fc_Hz=corner,
                   fc_ref_Hz=ref.corner, flicker_1hz=low['flicker'],
                   floor=low['floor'], gamma=low['gamma'], slope=slope, points=len(rows),
                   worst_relative_error=worst, failures=sorted(failures),
                   wall_seconds=round(time.monotonic()-started, 4))
    for label, frequency in [('offset', 1e3), ('carrier', sum(rf)/2)]:
        row = next(row for row in rows if row['hz'] == frequency)
        summary[label] = {key: row[key] for key in ('hz', 'sid', 'sgate', 'sid_over_gm2')}
    write_json(directory/'summary.json', summary)
    return summary


def mutate(section, polarity, key, card):
    """Return a TT-only control library with one embedded model value changed."""
    pattern = rf'(?ms)^\.model zpdk45_{polarity}fet_core\.1 {polarity}mos \(\n(.*?)^\+ \)$'
    match, = re.finditer(pattern, section)
    body = match[1]
    value = card.get(key, 1)
    replacement = {'kf': 10*value, 'ef': value+0.3, 'ntnoi': 2*value}[key]
    line = f'+ {key}={replacement:.17g}\n'
    if key == 'ntnoi' and key not in card:
        if re.search(r'(?i)\bntnoi\s*=', body):
            raise ValueError('unexpected embedded NTNOI')
        body += line
    else:
        body, count = re.subn(r'(?m)^\+ '+key+r'=\S+\n', line, body)
        if count != 1:
            raise ValueError('missing or ambiguous embedded '+key)
    return section[:match.start(1)] + body + section[match.end(1):]


def require_control(key, failures):
    required = CONTROLS[key][1]
    missing = required - set(failures)
    if missing:
        raise AssertionError(f'{key} control missed {sorted(missing)}')
    # Other components must still agree. Total spectra respond to all three
    # mutations, the corner to a changed floor, and flicker PSD to KF or EF.
    allowed = required | {'sid', 'sgate', 'corner'}
    if key in ('kf', 'ef'):
        allowed.add('flicker')
    unexpected = set(failures) - allowed
    if unexpected:
        raise AssertionError(f'{key} control has unrelated failures {sorted(unexpected)}')


def run(work):
    prefix = Path(os.environ.get('TOOLS_PREFIX', ROOT/'build/tools')).resolve()
    exe = prefix/'bin/ngspice'
    version = timed_run([exe, '-n', '--version'], work/'ngspice-version.log', mode='version',
                        capture_output=True, text=True, check=True, timeout=VERSION_HANG_GUARD_S).stdout
    if not re.search(r'\bngspice-44\.2\s*:', version):
        raise RuntimeError('ngspice 44.2 required')
    cache = Path(os.environ.get('TOOLS_CACHE', ROOT/'build/cache'))
    source_record = verify_source.verify_cached(cache)
    cards = canonical_cards()
    # Unique output directory prevents an interrupted or partial deck reusing stale rows.
    directory = Path(mkdtemp(prefix='run-', dir=work))
    results = []
    matrix = list(cases())
    for i, case in enumerate(matrix):
        result = measure(exe, directory/f'case-{i:03d}', LIBRARY, case, cards[case.polarity])
        if result['failures']:
            raise AssertionError(f"{case}: {result['failures']} in case-{i:03d}/summary.json")
        results.append(result)
    targets = [row for p in 'np' for row in extract(exe, directory/f'targets-{p}', LIBRARY, p)]
    for row in targets:
        if row['verdict'] != 'PASS':
            raise AssertionError(f"{row['id']}: {row['cause']}")
    write_json(directory/'targets.json', targets)

    controls = {}
    for key, (affected, _) in CONTROLS.items():
        with TemporaryDirectory(dir=directory) as tmp:
            library = Path(tmp)/'control.lib'
            section = tt_section(LIBRARY)
            for p in affected:
                section = mutate(section, p, key, cards[p])
            library.write_text(section)
            dest = directory/('control-'+key)
            target_failures = set()
            if key in ('kf', 'ef'):
                target_rows = extract(exe, dest/'targets', library, affected, exponent_only=(key == 'ef'))
                write_json(dest/'targets.json', target_rows)
                for row in target_rows:
                    if row['verdict'] != 'PASS':
                        if row['verdict'] != 'FAIL' or 'measurement error' in row['cause']:
                            raise ValueError(f"invalid control target measurement: {row['id']}")
                        target_failures.add(row['id'])
            detected = 0
            quantities = set()
            for i, case in enumerate(matrix):
                result = measure(exe, dest/f'case-{i:03d}', library, case, cards[case.polarity])
                if case.polarity in affected:
                    failures = set(result['failures']) | target_failures
                    require_control(key, failures)
                    detected += 1
                    quantities.update(failures)
                elif result['failures']:
                    raise AssertionError(f'{key} control changed an unaffected case: {case}')
            controls[key] = dict(detected_cases=detected, unaffected_cases=len(matrix)-detected,
                                 quantities=sorted(quantities))
    write_json(directory/'controls.json', controls)
    report = page(results, targets, cards)
    destination = ROOT/'docs/mos-noise.md'
    if destination.is_file() and destination.read_text() != report:
        candidate = directory/'mos-noise.md'
        candidate.write_text(report)
        raise AssertionError(f'published noise page differs from {candidate.relative_to(ROOT)}')
    if not destination.is_file():
        destination.write_text(report)
    return dict(counts=dict(cases=len(results), spectral_points=sum(r['points'] for r in results),
                            target_rows=len(targets), detected_controls=len(controls)),
                source_record=source_record, tool_versions={'ngspice': '44.2'}, evidence=str(directory.relative_to(ROOT)))


if __name__ == '__main__':
    sys.exit(main('models/noise', run))
