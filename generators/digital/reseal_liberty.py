# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Seal frozen Liberty inputs and evaluate the two STA gates.

seal-inputs and verify take an INPUTS JSON object keyed by the six *_sha256
roles. Each entry is {"path": "file", "sha256": "64 hex digits"}. Relative
paths are relative to INPUTS. The grid JSON has seven increasing entries
in each of slews_ps and loads_ff, their maxima in max_transition_ps and
max_load_ff, and include_internal_power and include_2d_setup_hold set to
true. The output directory must exist and the seal must be a new file.

check-gates reads a JSON object containing three evidence groups.

  nominal_paths contains rows with path_id, r_wire_over_r_drv, transition_ps,
      t_sta_nominal_ps, and t_spice_sis_ps.
  derate_paths contains one row per nominal path with a matching path_id,
      t_sta_early_ps, t_sta_late_ps, and a nonempty spice_points list of
      {"t_spice_mis_ps": number} rows covering MIS and internal-history cases.
  setup_hold contains setup_bound_ps, hold_bound_ps, and a nonempty spice_points
      list of rows with setup_ps, hold_ps, and boolean spice_pass.

Width is 100 * (late - early) / SIS SPICE delay, once per derate
interval. The p95 is the nearest-rank percentile. The sequential failure
region includes the lower-left boundaries except at the exact setup/hold
corner. The STA-safe quadrant includes the upper-right boundaries and the
corner. An evaluated failure exits 1 and invalid input exits 2.
"""

import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python

require_python()

import argparse
from contextlib import suppress
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from hashlib import sha256
import json
import math
import os
import re
from statistics import median
from uuid import uuid4

from tools.single_die_closure import (
    NEW_FILE_FLAGS, canonical_json, open_directory, open_regular_file, publish,
)

MANIFEST_NAME = 'single-reseal-manifest.json'
INPUT_DIGESTS = (
    'tech_schema_sha256',
    'bsim4_six_family_sha256',
    'euler_stdcells_v2_sha256',
    'rcx_2p5d_rules_sha256',
    'variation_json_sha256',
    'grid_7x7_spec_sha256',
)
PARASITIC_OWNERSHIP = {
    'cell_internal_pex_in_liberty': True,
    'route_external_in_spef': True,
    'double_counting': False,
}
GATE1_REL_TOL = Decimal('0.02')
MAX_R_RATIO = Decimal('0.35')
MAX_TRANSITION_PS = 120


def _read_file(path):
    with open_regular_file(path) as stream:
        before = os.fstat(stream.fileno())
        raw = stream.read()
        after = os.fstat(stream.fileno())
    if (len(raw) != before.st_size
            or (before.st_mtime_ns, before.st_ctime_ns) != (after.st_mtime_ns, after.st_ctime_ns)):
        raise ValueError(f'{path}: file changed while being read')
    return raw


def _json(raw, label):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f'duplicate JSON key {key!r}')
            if key == 'holdout_touched' and value is True:
                raise ValueError('holdout_touched')
            result[key] = value
        return result

    def finite(token):
        value = Decimal(token)
        if not value.is_finite() or not math.isfinite(float(value)):
            raise ValueError(f'non-finite JSON number {token}')
        return value

    try:
        return json.loads(raw.decode('utf-8'), object_pairs_hook=unique,
                          parse_float=finite, parse_constant=finite)
    except (ValueError, ArithmeticError, RecursionError) as error:
        raise ValueError(f'{label}: {error}') from error


def _fields(value, label, *names):
    if not isinstance(value, dict):
        raise ValueError(f'{label}: expected an object')
    required = set(names)
    if value.keys() != required:
        raise ValueError(f'{label}: missing {sorted(required - value.keys())}, '
                         f'unexpected {sorted(value.keys() - required)}')


def _number(value, label, *, positive=False):
    if type(value) not in (int, float, Decimal):
        raise ValueError(f'{label}: expected a number')
    number = Decimal(str(value))
    if not number.is_finite():
        raise ValueError(f'{label}: expected a finite, representable number')
    approximate = float(number)
    if not math.isfinite(approximate) or (number and not approximate):
        raise ValueError(f'{label}: expected a finite, representable number')
    if positive and number <= 0:
        raise ValueError(f'{label}: expected a positive number')
    return number


def _grid_axis(values, label, maximum):
    if not isinstance(values, list) or len(values) != 7:
        raise ValueError(f'{label}: expected seven grid points')
    axis = [_number(value, label) for value in values]
    if axis[0] <= 0 or any(left >= right for left, right in zip(axis, axis[1:])):
        raise ValueError(f'{label}: grid points must be positive and strictly increasing')
    if axis[-1] != maximum:
        raise ValueError(f'{label}: final point must match the declared maximum')


def _check_grid(grid):
    _fields(grid, 'grid', 'slews_ps', 'loads_ff', 'max_transition_ps', 'max_load_ff',
            'include_internal_power', 'include_2d_setup_hold')
    load = _number(grid['max_load_ff'], 'max_load_ff')
    transition = _number(grid['max_transition_ps'], 'max_transition_ps')
    if load != 128 or not 0 < transition <= MAX_TRANSITION_PS:
        raise ValueError('grid requires max_load_ff = 128 and 0 < max_transition_ps <= 120')
    if grid['include_internal_power'] is not True or grid['include_2d_setup_hold'] is not True:
        raise ValueError('grid requires internal power and 2D setup/hold')
    _grid_axis(grid['slews_ps'], 'slews_ps', transition)
    _grid_axis(grid['loads_ff'], 'loads_ff', load)


def _manifest(inputs):
    inputs = Path(inputs)
    base = inputs.parent.resolve()
    if any(part.casefold() == 'holdout' for part in (*inputs.absolute().parts, *base.parts)):
        raise ValueError(f'{inputs}: holdout path refused')
    sources = _json(_read_file(inputs), inputs)
    _fields(sources, 'frozen inputs', *INPUT_DIGESTS)
    payload = {'parasitic_ownership': PARASITIC_OWNERSHIP}
    for role in INPUT_DIGESTS:
        source = sources[role]
        _fields(source, role, 'path', 'sha256')
        expected = source['sha256']
        if not isinstance(expected, str) or not re.fullmatch(r'[0-9a-fA-F]{64}', expected):
            raise ValueError(f'{role}: expected a 64-hex SHA-256 digest')
        name = source['path']
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f'{role}: expected an input file path')
        relative = Path(name)
        if relative.is_absolute() or not relative.parts or '..' in relative.parts:
            raise ValueError(f'{role}: expected a relative input path without parent traversal')
        if any('holdout' in part.casefold() for part in relative.parts):
            raise ValueError(f'{role}: holdout path refused')
        path = base / relative
        raw = _read_file(path)
        actual = sha256(raw).hexdigest()
        if actual != expected.lower():
            raise ValueError(f'{role}: SHA-256 mismatch')
        if role == 'grid_7x7_spec_sha256':
            _check_grid(_json(raw, role))
        elif (role in ('tech_schema_sha256', 'rcx_2p5d_rules_sha256', 'variation_json_sha256')
              or path.suffix.lower() == '.json'):
            _json(raw, role)
        payload[role] = actual
    return canonical_json(dict(payload, manifest_sha256=sha256(canonical_json(payload)).hexdigest()))


def seal_inputs(inputs, out_dir):
    """Validate all frozen inputs before publishing a new manifest."""
    manifest = _manifest(inputs)
    out_dir = Path(out_dir)
    with open_directory(out_dir) as parent:
        staged = f'.{MANIFEST_NAME}-{uuid4().hex}'
        fd = os.open(staged, NEW_FILE_FLAGS, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(manifest)
            publish(parent, staged, MANIFEST_NAME)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(staged, dir_fd=parent)
    return out_dir / MANIFEST_NAME


def verify(inputs, manifest):
    """Compare the supplied canonical manifest with a fresh seal of the frozen files."""
    if _read_file(manifest) != _manifest(inputs):
        raise ValueError('manifest differs from the canonical seal of the frozen inputs')


def _rows(rows, label):
    if not isinstance(rows, list) or not rows:
        raise ValueError(f'{label}: expected a nonempty list')
    return rows


def _gate1(paths, floor_ps, max_r_ratio):
    references = {}
    violations = []
    for row in _rows(paths, 'nominal_paths'):
        _fields(row, 'nominal path', 'path_id', 'r_wire_over_r_drv', 'transition_ps',
                't_sta_nominal_ps', 't_spice_sis_ps')
        path = row['path_id']
        if not isinstance(path, str) or not path.strip() or path in references:
            raise ValueError('nominal paths require unique, nonempty path_id values')
        ratio = _number(row['r_wire_over_r_drv'], 'r_wire_over_r_drv')
        transition = _number(row['transition_ps'], 'transition_ps')
        sta = _number(row['t_sta_nominal_ps'], 't_sta_nominal_ps', positive=True)
        spice = _number(row['t_spice_sis_ps'], 't_spice_sis_ps', positive=True)
        reference = Fraction(spice)
        references[path] = spice
        error = abs(Fraction(sta) - reference)
        limit = max(Fraction(GATE1_REL_TOL) * reference, floor_ps)
        checks = (
            (0 <= ratio <= max_r_ratio, 'resistance_ratio'),
            (0 <= transition <= MAX_TRANSITION_PS, 'transition'),
            (error <= limit, 'nominal_accuracy'),
        )
        violations.extend({'path_id': path, 'reason': reason} for passed, reason in checks if not passed)
    return {'passed': not violations, 'path_count': len(paths), 'violations': violations}, references


def _sequential_violations(data):
    _fields(data, 'setup_hold', 'setup_bound_ps', 'hold_bound_ps', 'spice_points')
    setup_bound = _number(data['setup_bound_ps'], 'setup_bound_ps')
    hold_bound = _number(data['hold_bound_ps'], 'hold_bound_ps')
    violations = []
    points = _rows(data['spice_points'], 'setup_hold.spice_points')
    for index, row in enumerate(points):
        _fields(row, 'setup/hold point', 'setup_ps', 'hold_ps', 'spice_pass')
        setup = _number(row['setup_ps'], 'setup_ps')
        hold = _number(row['hold_ps'], 'hold_ps')
        passed = row['spice_pass']
        if type(passed) is not bool:
            raise ValueError('spice_pass must be boolean')
        if (passed and setup <= setup_bound and hold <= hold_bound
                and (setup, hold) != (setup_bound, hold_bound)):
            violations.append({'point_index': index, 'reason': 'spice_pass_in_failure_region'})
        if not passed and setup >= setup_bound and hold >= hold_bound:
            violations.append({'point_index': index, 'reason': 'spice_failure_in_safe_quadrant'})
    return len(points), violations


def _gate2(paths, sequential, references, max_p95_width_pct):
    timing_violations = []
    widths = []
    point_count = 0
    seen = set()
    for row in _rows(paths, 'derate_paths'):
        _fields(row, 'derate path', 'path_id', 't_sta_early_ps', 't_sta_late_ps', 'spice_points')
        path = row['path_id']
        if not isinstance(path, str) or path not in references or path in seen:
            raise ValueError('derate paths require unique path_id values matching nominal paths')
        seen.add(path)
        early = _number(row['t_sta_early_ps'], 't_sta_early_ps', positive=True)
        late = _number(row['t_sta_late_ps'], 't_sta_late_ps', positive=True)
        if early > late:
            raise ValueError(f'{path}: t_sta_early_ps exceeds t_sta_late_ps')
        reference = _number(references[path], f'{path}: t_spice_sis_ps', positive=True)
        widths.append(100 * (Fraction(late) - Fraction(early)) / Fraction(reference))
        points = _rows(row['spice_points'], 'derate path spice_points')
        point_count += len(points)
        for index, point in enumerate(points):
            _fields(point, 'MIS/history point', 't_spice_mis_ps')
            spice = _number(point['t_spice_mis_ps'], 't_spice_mis_ps', positive=True)
            if not early <= spice <= late:
                timing_violations.append({'path_id': path, 'point_index': index,
                                          'reason': 'early' if spice < early else 'late'})
    if seen != references.keys():
        raise ValueError(f'derate paths missing for {sorted(references.keys() - seen)}')
    sequential_count, sequential_violations = _sequential_violations(sequential)
    false_optimism = len(timing_violations) + sum(
        row['reason'] == 'spice_failure_in_safe_quadrant' for row in sequential_violations)
    widths.sort()
    p95_width = widths[(95 * len(widths) + 99) // 100 - 1]
    cap_exceeded = max_p95_width_pct is not None and p95_width > max_p95_width_pct
    return {
        'passed': not (timing_violations or sequential_violations or cap_exceeded),
        'false_optimism_count': false_optimism,
        'interval_count': len(widths),
        'mis_history_point_count': point_count,
        'setup_hold_point_count': sequential_count,
        'median_interval_width_pct': float(median(widths)),
        'p95_interval_width_pct': float(p95_width),
        'p95_width_cap_exceeded': cap_exceeded,
        'timing_violations': timing_violations,
        'setup_hold_violations': sequential_violations,
    }


def check_gates(evidence, *, floor_ps=1.5, gate1_rel_tol=GATE1_REL_TOL,
                max_r_ratio=MAX_R_RATIO, max_p95_width_pct=None):
    """Evaluate both gates and report violations even if the other gate fails."""
    floor_ps = _number(floor_ps, 'floor_ps')
    if not 1 <= floor_ps <= 2:
        raise ValueError('floor_ps must be in [1.0, 2.0]')
    if _number(gate1_rel_tol, 'gate1_rel_tol') != GATE1_REL_TOL:
        raise ValueError('gate1_rel_tol is fixed at 0.02')
    max_r_ratio = _number(max_r_ratio, 'max_r_ratio')
    if not 0 <= max_r_ratio <= MAX_R_RATIO:
        raise ValueError('max_r_ratio must be in [0, 0.35]')
    if max_p95_width_pct is not None:
        max_p95_width_pct = _number(max_p95_width_pct, 'max_p95_width_pct')
        if max_p95_width_pct < 0:
            raise ValueError('max_p95_width_pct must be nonnegative')
    _fields(evidence, 'STA evidence', 'nominal_paths', 'derate_paths', 'setup_hold')
    gate1, references = _gate1(evidence['nominal_paths'], floor_ps, max_r_ratio)
    gate2 = _gate2(evidence['derate_paths'], evidence['setup_hold'], references, max_p95_width_pct)
    return {
        'passed': gate1['passed'] and gate2['passed'],
        'gate1': gate1,
        'gate2': gate2,
        'limits': {'floor_ps': float(floor_ps), 'gate1_rel_tol': float(GATE1_REL_TOL),
                   'max_r_ratio': float(max_r_ratio), 'max_transition_ps': MAX_TRANSITION_PS,
                   'max_p95_width_pct': None if max_p95_width_pct is None else float(max_p95_width_pct)},
    }


def _cli_decimal(token):
    try:
        return Decimal(token)
    except InvalidOperation as error:
        raise argparse.ArgumentTypeError('expected a number') from error


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    seal = commands.add_parser('seal-inputs', help='validate the frozen inputs and write their manifest')
    seal.add_argument('inputs', type=Path)
    seal.add_argument('--out-dir', type=Path, required=True, help='existing output directory')
    verifier = commands.add_parser('verify', help='verify the manifest against the frozen inputs')
    verifier.add_argument('inputs', type=Path)
    verifier.add_argument('manifest', type=Path)
    gates = commands.add_parser('check-gates', help='evaluate both STA gates')
    gates.add_argument('evidence', type=Path)
    gates.add_argument('--floor-ps', type=_cli_decimal, default=Decimal('1.5'))
    gates.add_argument('--gate1-rel-tol', type=_cli_decimal, default=GATE1_REL_TOL)
    gates.add_argument('--max-r-ratio', type=_cli_decimal, default=MAX_R_RATIO)
    gates.add_argument('--max-p95-width-pct', type=_cli_decimal)
    args = parser.parse_args(argv)
    try:
        if args.command == 'seal-inputs':
            print(seal_inputs(args.inputs, args.out_dir))
        elif args.command == 'verify':
            verify(args.inputs, args.manifest)
            print('Manifest verified')
        else:
            evidence = _json(_read_file(args.evidence), args.evidence)
            report = check_gates(evidence, floor_ps=args.floor_ps, gate1_rel_tol=args.gate1_rel_tol,
                                 max_r_ratio=args.max_r_ratio, max_p95_width_pct=args.max_p95_width_pct)
            print(canonical_json(report).decode('utf-8'), end='')
            return 0 if report['passed'] else 1
    except (ValueError, OSError, ArithmeticError) as error:
        parser.error(str(error))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
