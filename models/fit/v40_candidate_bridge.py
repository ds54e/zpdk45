# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Select training receipts and convert their fitted cards for the library builder."""
from env.python_requirement import require_python

require_python()

import argparse
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from functools import cache
import os
from pathlib import Path
import re
import subprocess
import sys

from generators.pcells.thkox import contracts as thick_contracts
from models.fit import config, v40_lib_builder as builder
from models.fit.v40_targets import reject_excluded_path
from tools._receipt_io import read_file, stage_output, write_private_file
from tools.release_closure import open_directory
from tools.strict_io import parse_strict_json, require_int, safe_path


# Fixed BSIM4.8 values whose explicit declaration preserves the trainer card.
CONTINUOUS_DEFAULTS = dict(ados=1, delta=0.01, k3=80, nigc=1, noff=1, ntox=1, toxref=3e-9, w0=2.5e-6)


class UnsupportedOffset(ValueError):
    """The trainer used an instance correction unavailable in a model card."""


JSON_NUMBER = re.compile(r'-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?')


def check_offset(value, *, token=False):
    """Accept a zero offset; token=True allows number spellings from number_tokens(raw)."""
    if type(value) not in ((int, str) if token else (int, float)):
        raise ValueError('nonnumeric or nonzero short_delvto: expected a JSON number')
    if type(value) is str:
        # The significand decides zero, so an exponent beyond Decimal's range cannot change the verdict.
        if JSON_NUMBER.fullmatch(value) is None:
            raise ValueError('nonnumeric or nonzero short_delvto: expected a JSON number')
        if set(re.split('[eE]', value)[0]) <= set('-0.'):
            return
        raise UnsupportedOffset('short_delvto must be a finite numeric zero for a model-card handoff')
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise ValueError('nonnumeric or nonzero short_delvto: expected a JSON number') from None
    if not number.is_finite():
        raise ValueError('nonnumeric or nonzero short_delvto: expected a finite JSON number')
    if not number.is_zero():
        raise UnsupportedOffset('short_delvto must be a finite numeric zero for a model-card handoff')


@cache
def geometry(family):
    if family.endswith('_thkox'):
        parameters = thick_contracts(config.ROOT)[family]['parameters']
        return config._spice_range(parameters)
    option = 'hvt' if family.endswith('_hvt') else 'svt'
    return config.model_spec(family[0], option)[1]


def target_counts(record):
    count = record.get('training_target_pass_count')
    if not isinstance(count, str) or not re.fullmatch(r'[0-9]+/[0-9]+', count):
        raise ValueError('expected training_target_pass_count as passed/total')
    passed, total = map(int, count.split('/'))
    if total == 0 or passed > total:
        raise ValueError('invalid training_target_pass_count')
    for key, expected in [('training_targets_passed', passed), ('training_targets_total', total)]:
        if key in record and require_int(record[key], key) != expected:
            raise ValueError(f'{key} disagrees with training_target_pass_count')
    return passed, total


def convert(record, *, raw=None):
    if not isinstance(record, dict) or record.get('holdout_touched') is not False:
        raise ValueError('holdout_touched must be false')
    payload = record.copy()
    del payload['holdout_touched']
    if b'holdout' in builder.canonical(payload).lower():
        raise ValueError('holdout reference in training receipt')
    family, mode = record.get('family'), record.get('bin_mode')
    if not isinstance(family, str) or family not in builder.FAMILIES:
        raise ValueError('unknown family')
    mos, vdd = builder.FAMILIES[family]
    if mode not in ('single', 'ks3_2bin'):
        raise ValueError('unknown bin_mode')
    seam = builder.L_SPLIT if mode == 'ks3_2bin' else None
    if record.get('bin_seam_m', seam) != seam:
        raise ValueError('bin_seam_m disagrees with bin_mode')
    fitted = record.get('candidate_parameters')
    if not isinstance(fitted, dict):
        raise ValueError('expected candidate_parameters object')
    original = builder.number_tokens(raw) if raw is not None else record
    tokens = original['candidate_parameters']
    unsupported = None
    for source, spelled in ((record, False), (fitted, False), (original, raw is not None), (tokens, raw is not None)):
        try:
            check_offset(source.get('short_delvto', 0), token=spelled)
        except UnsupportedOffset as exc:
            # A schema error in any other field must abort, so defer the skippable verdict.
            unsupported = unsupported or exc
    if unsupported is not None:
        raise unsupported
    fitted = {key: value for key, value in fitted.items() if key != 'short_delvto'}

    seed = require_int(record.get('seed'), 'seed', minimum=0)
    error = record.get('max_relative_training_residual')
    if not builder.numeric(error) or error < 0:
        raise ValueError('max_relative_training_residual must be finite and non-negative')
    bounds = geometry(family)
    low, high = bounds['lmin'], bounds['lmax']
    base = CONTINUOUS_DEFAULTS | dict(level=54, version=4.8, tnom=27, capmod=2, xpart=0.5, binunit=1) | bounds
    # With gate tunnelling enabled, omitted pigcd selects bias-dependent current partition.
    if fitted.get('igcmod', 0) == 0:
        base['pigcd'] = 1

    def card(left, right):
        contract = base | dict(lmin=left, lmax=right)
        for key in ('tnom', 'binunit', 'wmin', 'wmax', 'level', 'version', 'lmin', 'lmax'):
            if key in fitted and fitted[key] != contract[key]:
                raise ValueError(f'{key} conflicts with device contract')
        params = contract | fitted
        builder.validate_bin(params, left, right, mos, tokens=tokens)
        return params

    params = card(low, high) if seam is None else dict(
        l_split_m=seam, bin_short=card(low, seam), bin_long=card(seam, high))
    sha = builder.digest(builder.canonical(params))
    passed, total = target_counts(record)
    candidate = dict(schema=builder.SCHEMA, family=family, mos_type=mos, vdd_v=vdd, seed=seed,
                     max_rel_err=error, l_range_m=[low, high], bin_mode=mode, params=params,
                     card_sha256=sha, target_passed=passed, target_total=total)
    return (-Fraction(passed, total), error, seed, mode, sha), candidate


def collect(inputs):
    groups = defaultdict(list)
    paths = set()
    for path in inputs:
        reject_excluded_path(Path(path).absolute())
        paths.add(safe_path(path))
    for path in sorted(paths):
        with open_directory(path) as directory:
            for name in sorted(os.listdir(directory)):
                if not name.endswith('.json'):
                    continue
                reject_excluded_path(Path(name))
                label = str(path / name)
                raw = read_file(directory, name, limit=sys.maxsize - 1)
                record = parse_strict_json(raw, label)
                try:
                    rank, candidate = convert(record, raw=raw)
                except UnsupportedOffset as exc:
                    print(f'{label}: refused: {exc}', file=sys.stderr)
                    continue
                except ValueError as exc:
                    raise ValueError(f'{label}: {exc}') from exc
                groups[candidate['family']].append((rank, candidate))
    if not groups:
        raise ValueError('no eligible training receipts')
    return groups


def new_output(path):
    path = safe_path(path, allow_missing=True)
    if path.exists():
        raise ValueError(f'output already exists: {path}')
    safe_path(path.parent)
    return path


def bridge(receipt_dirs, out, *, top_k=3, build_handoff=None):
    require_int(top_k, 'top_k', minimum=1)
    out = new_output(out)
    if build_handoff is not None:
        build_handoff = new_output(build_handoff)
        if build_handoff == out:
            raise ValueError('candidate and handoff directories must differ')
    groups = collect(receipt_dirs)
    with stage_output(out) as stage:
        for family, entries in sorted(groups.items()):
            ordered = sorted(entries, key=lambda entry: entry[0])
            for index, (_, candidate) in enumerate(ordered[:top_k], 1):
                name = f'{family}-{index:03d}.json'
                write_private_file(stage / name, builder.canonical(candidate))
                # The builder checks symlinks, so use the real spelling of the pinned stage.
                builder.load_candidate(out.parent / stage.name / name)
    if build_handoff is not None:
        builder.package(out, build_handoff)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('receipt_dirs', nargs='+', type=Path)
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--top-k', type=int, default=3)
    parser.add_argument('--build-handoff', type=Path)
    args = parser.parse_args(argv)
    try:
        bridge(args.receipt_dirs, args.out, top_k=args.top_k, build_handoff=args.build_handoff)
    except (ValueError, OSError, OverflowError, RecursionError, subprocess.TimeoutExpired) as exc:
        parser.exit(2, f'{parser.prog}: {exc}\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
