#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Repeat both nominal DC searches and compare their receipts with raw traces."""
from collections import Counter
from decimal import Decimal, InvalidOperation
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from checks.common import ROOT, CheckFailure, main
from models.fit.thkox import inputs, nominal, records

BIAS_PRECISION = Decimal('1e-12')  # The nominal replay's DC bias precision in volts.
ROUNDOFF = 1e-12


def replay_directory(polarity, stdout):
    reported = Path(stdout.strip())
    directory = ROOT / reported
    if (reported.is_absolute() or directory.parent != inputs.run_parent(polarity)
            or not directory.name.startswith('replay-') or directory.resolve() != directory
            or not directory.is_dir()):
        raise ValueError(f'{polarity}MOS: child did not report a local replay directory for this polarity')
    return directory


def artifact(path, label):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f'{label}: expected a local file')
    try:
        return path.read_bytes()
    except OSError as exc:
        raise ValueError(f'{label}: cannot read file ({exc.strerror})') from exc


def read_receipt(polarity, directory):
    label = f'{polarity}MOS replay.yaml'
    data = artifact(directory / 'replay.yaml', label)
    try:
        receipt = records.decode(data)
    except ValueError as exc:
        raise ValueError(f'{label}: invalid receipt ({exc})') from exc
    if not isinstance(receipt, dict) or receipt.get('polarity') != polarity:
        raise ValueError(f'{label}: wrong polarity')
    return receipt


def ordered_observations(polarity, receipt, field, expected):
    label = f'{polarity}MOS replay.yaml {field}'
    if field not in receipt:
        raise ValueError(f'{label}: missing row list')
    rows = receipt[field]
    if not isinstance(rows, list):
        raise ValueError(f'{label}: expected a list of row observations, found {type(rows).__name__}')
    ids = []
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ValueError(f'{label} entry {index}: expected an observation object, found {type(row).__name__}')
        if 'id' not in row:
            raise ValueError(f'{label} entry {index}: missing ID')
        row_id = row['id']
        if not isinstance(row_id, str):
            raise ValueError(f'{label} entry {index}: expected a string ID, found {row_id!r}')
        ids.append(row_id)
    if ids != expected:
        counts = Counter(ids)
        problems = []
        for kind, affected in (
                ('missing', [row_id for row_id in expected if row_id not in counts]),
                ('duplicate', [row_id for row_id, count in counts.items() if count > 1]),
                ('unexpected', [row_id for row_id in counts if row_id not in expected])):
            if affected:
                problems.append(f'{kind} IDs ' + ', '.join(affected))
        if not problems:
            problems.append('out-of-order IDs ' + ', '.join(ids) + '; expected ' + ', '.join(expected))
        raise ValueError(f'{label}: ' + '; '.join(problems))
    for row in rows:
        if 'passed' not in row:
            raise ValueError(f"{label} {row['id']}: missing passed flag")
        if type(row['passed']) is not bool:
            raise ValueError(f"{label} {row['id']}: expected a boolean passed flag, found {row['passed']!r}")
    return rows


def validate_receipt_rows(polarity, receipt, expected):
    rows = ordered_observations(polarity, receipt, 'rows', expected)
    shifted = ordered_observations(polarity, receipt, 'shifted_rows', expected)
    label = f'{polarity}MOS replay.yaml'
    failed = [row['id'] for row in rows if not row['passed']]
    if failed:
        raise ValueError(f'{label} rows: failed nominal IDs ' + ', '.join(failed))
    if all(row['passed'] for row in shifted[1:3]):
        raise ValueError(f'{label} shifted_rows: expected a failed threshold among ' + ', '.join(expected[1:3]))
    flag = 'missing_crossing_rejected'
    if flag not in receipt:
        raise ValueError(f'{label} {flag}: missing flag')
    if receipt[flag] is not True:
        raise ValueError(f'{label} {flag}: expected boolean true, found {receipt[flag]!r}')


def receipt_controls(polarity, receipt, expected, counts, diagnostics):
    label = f'{polarity}MOS replay.yaml'
    oxide_id = expected[0]
    failed_threshold = next(row for row in receipt['shifted_rows'][1:3] if not row['passed'])
    threshold_id = failed_threshold['id']
    missing = ', '.join(row_id for row_id in expected if row_id != threshold_id)
    duplicate = dict(receipt, rows=[*receipt['rows'], dict(receipt['rows'][0], passed=False)])
    incomplete = dict(receipt, shifted_rows=[failed_threshold])
    errors, refusals = [], []
    for control, damaged, reason, count in (
            (f'{oxide_id} duplicate nominal row', duplicate, f'{label} rows: duplicate IDs {oxide_id}',
             'rejected_duplicate_nominal_rows'),
            (f'{threshold_id} incomplete shifted list', incomplete, f'{label} shifted_rows: missing IDs {missing}',
             'rejected_incomplete_shifted_lists')):
        try:
            validate_receipt_rows(polarity, damaged, expected)
        except ValueError as exc:
            if str(exc) == reason:
                refusals.append((control, reason, count))
            else:
                errors.append(f'{label} {control} control refused for the wrong reason: {exc}')
        else:
            errors.append(f'{label} {control} control escaped the receipt check')
    validate_receipt_rows(polarity, receipt, expected)
    for control, reason, count in refusals:
        counts[count] += 1
        diagnostics[control] = reason
    return errors


def selected_point(polarity, directory, receipt):
    vector = receipt.get('selected_vector')
    label = f'{polarity}MOS replay.yaml selected_vector'
    if not isinstance(vector, dict) or vector.keys() != set(nominal.FREE) or not all(
            type(value) in (int, float) and math.isfinite(value) for value in vector.values()):
        raise ValueError(f'{label}: expected the four finite fit parameters')
    deck = nominal._nominal_deck(polarity, {key: vector[key] for key in nominal.FREE}).encode()
    matches = []
    for point in sorted(directory.glob('point-*')):
        if point.is_symlink() or not point.is_dir():
            raise ValueError(f'{polarity}MOS {point.name}: expected a local point directory')
        if artifact(point / 'bench.cir', f'{polarity}MOS {point.name}/bench.cir') == deck:
            matches.append(point)
    if len(matches) != 1:
        raise ValueError(f'{label}: expected one matching nominal deck, found {len(matches)}')
    return matches[0]


def trace_samples(polarity, path, gates, drain, *, sweep=False):
    label = f'{polarity}MOS {path.name}'
    try:
        lines = artifact(path, label).decode('ascii').splitlines()
    except UnicodeDecodeError as exc:
        raise ValueError(f'{label}: non-ASCII data at byte {exc.start}') from exc
    if len(lines) != len(gates):
        raise ValueError(f'{label}: expected {len(gates)} samples, found {len(lines)}')
    samples = []
    for i, (line, expected_gate) in enumerate(zip(lines, gates), 1):
        columns = line.split()
        if len(columns) != 5:
            raise ValueError(f'{label} sample {i}: expected five columns, found {len(columns)}')
        values = []
        for name, field in zip(('scale', 'VGS', 'VDS', 'short ID', 'long ID'), columns):
            try:
                value = Decimal(field)
            except InvalidOperation as exc:
                raise ValueError(f'{label} sample {i}: invalid {name} {field!r}') from exc
            if not value.is_finite() or not math.isfinite(value):
                raise ValueError(f'{label} sample {i}: nonfinite {name} {field!r}')
            values.append(value)
        scale, gate, vd, short, long = values
        biases = [('VGS', gate, expected_gate), ('VDS', vd, drain)]
        # A DC sweep uses the swept source as its scale. The op scale is a node voltage.
        if sweep:
            biases.append(('scale', scale, expected_gate))
        for name, value, expected in biases:
            if abs(value - expected) > BIAS_PRECISION:
                raise ValueError(f'{label} sample {i}: {name} {value} V, expected {expected} V')
        samples.append((gate, short, long))
    return samples


def trace_threshold(polarity, row, samples, column):
    condition = row['condition']
    width, (length,) = condition['W_nm'], condition['L_nm']
    criterion = Decimal(str(condition['criterion_A_per_W_L'])) * width / length
    label = f"{polarity}MOS {row['id']} transfer.dat"
    currents = [sample[column] for sample in samples]
    magnitudes = [abs(current) for current in currents]
    crossing = next((i for i, current in enumerate(magnitudes) if current >= criterion), None)
    if crossing is None:
        raise ValueError(f'{label}: no criterion crossing through sample {len(samples)} '
                         f'({currents[-1]} A)')
    for i in range(crossing, len(samples)):
        if i > crossing and magnitudes[i] <= criterion:
            raise ValueError(f'{label} sample {i + 1}: repeated or falling criterion crossing ({currents[i]} A)')
        if (currents[i] > 0) != (condition['VDS_V'] > 0):
            raise ValueError(f'{label} sample {i + 1}: wrong drain-current sign ({currents[i]} A)')
    upper = magnitudes[crossing]
    upper_gate = samples[crossing][0]
    if upper == criterion:
        return upper_gate
    if crossing == 0:
        raise ValueError(f'{label} sample 1: sweep starts above the criterion ({currents[0]} A)')
    lower = magnitudes[crossing - 1]
    if lower == 0:
        raise ValueError(f'{label} sample {crossing}: zero current at the logarithmic bracket')
    lower_gate = samples[crossing - 1][0]
    lower_log = lower.ln()
    fraction = (criterion.ln() - lower_log) / (upper.ln() - lower_log)
    return lower_gate + fraction * (upper_gate - lower_gate)


def compare_replay(polarity, directory, receipt, rows):
    """Return the selected point, successful differences and row-specific value mismatches."""
    observations = receipt.get('rows')
    if not isinstance(observations, list):
        raise ValueError(f'{polarity}MOS replay.yaml rows: expected a list of row observations')
    point = selected_point(polarity, directory, receipt)
    sweep, drive = rows[0]['condition'], rows[2]['condition']
    start, stop = (Decimal(str(value)) for value in sweep['VGS_sweep_V'])
    step = Decimal(str(sweep['gate_step_magnitude_V'])).copy_sign(stop - start)
    gates = [start + i * step for i in range(int((stop - start) / step) + 1)]
    transfer = trace_samples(polarity, point / 'transfer.dat', gates, Decimal(str(sweep['VDS_V'])), sweep=True)
    (_, short, long), = trace_samples(polarity, point / 'drive.dat', [Decimal(str(drive['VGS_V']))],
                                      Decimal(str(drive['VDS_V'])))
    raw = [trace_threshold(polarity, row, transfer, column) for column, row in enumerate(rows[:2], 1)]
    raw.extend(current * 10**6 / (Decimal(row['condition']['W_nm']) / 1000)
               for row, current in zip(rows[2:], (short, long)))

    differences, mismatches = {}, {}
    for row, value in zip(rows, raw):
        row_id, unit, condition = row['id'], row['unit'], row['condition']
        label = f'{polarity}MOS {row_id}'
        matching = [obs for obs in observations if isinstance(obs, dict) and obs.get('id') == row_id]
        if len(matching) != 1:
            raise ValueError(f'{label}: expected one receipt observation, found {len(matching)}')
        obs = matching[0]
        for key, expected in (('W_nm', condition['W_nm']), ('L_nm', condition['L_nm'][0]), ('unit', unit)):
            if obs.get(key) != expected:
                raise ValueError(f'{label}: receipt {key} {obs.get(key)!r}, expected {expected!r}')
        reported = obs.get('observed')
        if type(reported) not in (int, float) or not math.isfinite(reported):
            raise ValueError(f'{label}: invalid receipt observation {reported!r} {unit}')
        derived = float(value)
        if not math.isclose(derived, reported, abs_tol=ROUNDOFF, rel_tol=ROUNDOFF):
            trace = 'transfer.dat' if unit == 'V' else 'drive.dat'
            mismatches[row_id] = (f"{label} {trace}: {row['quantity']} raw {derived:.17g} {unit}, "
                                  f'receipt {reported:.17g} {unit}')
        else:
            differences[row_id] = abs(derived - reported)
    return point, differences, mismatches


def comparison_controls(work, polarity, directory, point, rows, counts, diagnostics):
    copies = Path(tempfile.mkdtemp(prefix=f'{polarity}-trace-controls-', dir=work))
    errors = []
    for kind, row in (('drive', rows[2]), ('threshold', rows[0])):
        copy = copies / kind
        copied_point = copy / point.name
        copied_point.mkdir(parents=True)
        for name in ('bench.cir', 'transfer.dat', 'drive.dat'):
            shutil.copyfile(point / name, copied_point / name)
        shutil.copyfile(directory / 'replay.yaml', copy / 'replay.yaml')

        receipt = read_receipt(polarity, copy)
        row_id = row['id']
        observation = next(obs for obs in receipt['rows'] if obs['id'] == row_id)
        good = observation['observed']
        band = row['tolerance']
        far = max((band['min'], band['max']), key=lambda edge: abs(edge - good))
        changed = (good + far) / 2  # Stay inside the passing band.
        if kind == 'drive':
            path = copied_point / 'drive.dat'
            sample = path.read_text()
            short = list(re.finditer(r'\S+', sample))[3]
            amps = changed * row['condition']['W_nm'] / 1e9
            path.write_text(sample[:short.start()] + f'{amps:.17g}' + sample[short.end():])
        else:
            observation['observed'] = changed
            records.document(copy / 'replay.yaml', **receipt)

        _, _, mismatches = compare_replay(polarity, copy, read_receipt(polarity, copy), rows)
        if mismatches.keys() == {row_id}:
            counts[f'detected_{kind}_edits'] += 1
            diagnostics[row_id] = mismatches[row_id]
        elif not mismatches:
            errors.append(f'{polarity}MOS {row_id}: {kind} control escaped the raw-to-receipt comparison')
        else:
            errors.append(f'{polarity}MOS {row_id}: {kind} control also mismatched '
                          + ', '.join(mismatches.values()))
    if not errors:
        shutil.rmtree(copies)
    return errors


def run(work):
    prefix = Path(os.environ.get('TOOLS_PREFIX', ROOT / 'build/tools')).resolve()
    if not (prefix / 'bin/ngspice').is_file():
        raise FileNotFoundError('missing prefix program: ngspice')
    counts = dict(reproduced_fits=0, nominal_rows=0, detected_threshold_shifts=0,
                  rejected_missing_crossings=0, raw_comparisons=0,
                  rejected_duplicate_nominal_rows=0, rejected_incomplete_shifted_lists=0,
                  detected_drive_edits=0, detected_threshold_edits=0)
    worst, diagnostics = {}, {}
    measurements = dict(worst_absolute_difference=worst, control_diagnostics=diagnostics)
    errors, versions = [], {}
    for polarity in ('n', 'p'):
        cmd = [sys.executable, '-B', '-m', 'models.fit.thkox', '--mode', 'replay', '--polarity', polarity]
        proc = subprocess.run(cmd, cwd=ROOT, env={**os.environ, 'TOOLS_PREFIX': str(prefix)},
                              capture_output=True, text=True)
        (work / f'{polarity}.log').write_text(proc.stdout + proc.stderr)
        if proc.returncode:
            lines = proc.stderr.strip().splitlines()
            reason = lines[-1] if lines else ''
            # Unexpected tool or interpreter diagnostics can include host paths.
            if not reason or re.search(r'(?<![\w./-])/', reason):
                reason = f'{polarity}MOS replay exited {proc.returncode} (see build/checks/models/thkox/{polarity}.log)'
            errors.append(reason)
            continue
        try:
            directory = replay_directory(polarity, proc.stdout)
            receipt = read_receipt(polarity, directory)
        except (OSError, ValueError) as exc:
            errors.append(str(exc))
            continue
        versions['ngspice'] = receipt['ngspice']
        targets = nominal.target(polarity)
        expected = [row['id'] for row in targets]
        dc_rows = targets[1:]
        point = None
        try:
            point, differences, mismatches = compare_replay(polarity, directory, receipt, dc_rows)
        except (OSError, ValueError) as exc:
            errors.append(str(exc))
        else:
            for row in dc_rows:
                if row['id'] in differences:
                    quantity = row['quantity']
                    worst[quantity] = max(worst.get(quantity, 0), differences[row['id']])
            counts['raw_comparisons'] += len(differences)
            errors.extend(mismatches.values())
        try:
            validate_receipt_rows(polarity, receipt, expected)
        except ValueError as exc:
            errors.append(str(exc))
            continue
        if point is None:
            continue
        counts['reproduced_fits'] += 1
        counts['nominal_rows'] += len(receipt['rows'])
        counts['detected_threshold_shifts'] += 1
        counts['rejected_missing_crossings'] += 1
        if not mismatches:
            try:
                errors.extend(receipt_controls(polarity, receipt, expected, counts, diagnostics))
            except ValueError as exc:
                errors.append(str(exc))
            try:
                errors.extend(comparison_controls(work, polarity, directory, point, dc_rows, counts, diagnostics))
            except (OSError, ValueError) as exc:
                errors.append(str(exc))
    if errors:
        raise CheckFailure(errors, counts, versions, measurements=measurements)
    return dict(counts=counts, tool_versions=versions, measurements=measurements)


if __name__ == '__main__':
    raise SystemExit(main('models/thkox', run))
