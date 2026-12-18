# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Close ranked Wave A training cards against the live BSIM4 physics benches."""
from env.python_requirement import require_python

require_python()

import argparse
from collections import defaultdict
from dataclasses import replace
import math
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from models.fit import v40_candidate_bridge as bridge, v40_lib_builder as b, v40_targets as targets
from models.fit import v40_train_driver as trainer
from tools._receipt_io import read_file, stage_output, write_private_file
from tools.release_closure import open_directory
from tools.strict_io import parse_strict_json, require_int, safe_path

OVERLAP = (('cgso', 'cgdo'), ('cgsl', 'cgdl'), ('ckappas', 'ckappad'))
JUNCTION = (('cjs', 'cjd'), ('cjsws', 'cjswd'), ('cjswgs', 'cjswgd'))
DEFAULTS = 'a0 ados delta k3 lpe0 ndep noff nsub ua vbm w0 xt cf clc cle ntnoi u0'.split()


def prepare(raw, label):
    record = parse_strict_json(raw, label)
    try:
        rank, data = bridge.convert(record, raw=raw)
    except bridge.UnsupportedOffset as exc:
        raise b.Rejected('nonzero short_delvto cannot be represented in native binning') from exc
    for source in (record, record['candidate_parameters']):
        b.require(b.numeric(source.get('short_delvto', 0)), 'nonnumeric or nonzero short_delvto')
    b.require(data['bin_mode'] == 'single' or data['family'].endswith('_thkox'), 'expected thick-oxide bins')
    return rank, data


def rejected(skip_invalid, origin, reason):
    if not skip_invalid:
        raise reason
    print(b.canonical(dict(**origin, reason=str(reason))).decode(), file=sys.stderr)


def collect(inputs, skip_invalid=False):
    groups = defaultdict(list)
    paths, seen = set(), set()
    for path in map(Path, inputs):
        targets.reject_excluded_path(path.absolute())
        paths.add(safe_path(path))
    for path in sorted(paths):
        with open_directory(path) as directory:
            info = os.fstat(directory)
            identity = (info.st_dev, info.st_ino)
            if identity in seen:
                continue
            seen.add(identity)
            for entry in sorted(os.scandir(directory), key=lambda e: e.name):
                name = entry.name
                b.require(not entry.is_symlink(), f'Symlink in receipt directory: {name}')
                targets.reject_excluded_path(Path(name))
                if name.lower().endswith('.json'):
                    raw = read_file(directory, name, limit=sys.maxsize - 1)
                    origin = dict(file=str(path / name), source_receipt_sha256=b.digest(raw))
                    try:
                        rank, data = prepare(raw, name)
                    except b.Rejected as exc:
                        rejected(skip_invalid, origin, exc)
                        groups.setdefault(parse_strict_json(raw, name)['family'], [])
                    else:
                        groups[data['family']].append((rank, data | origin))
    b.require(groups, 'no training receipts')
    return groups


def declare(sim, card, model):
    p = model.params
    p.update(b.library_bin(card, model), tnoimod=0)
    if 'vth0' in p:
        p.pop('vfb', None)
    p.setdefault('pigcd', 1)
    overlaps = [pair for pair in OVERLAP if pair == OVERLAP[0] or any(key in p for key in pair)]
    defaults = DEFAULTS if 'vth0' in p else [*DEFAULTS, 'vfb']
    names = [k for k in defaults + [key for pair in (*JUNCTION, *overlaps) for key in pair] if k not in p]
    queries = [f'@dut[{k}]' for k in names]
    if queries:
        output = sim.bench(card, p, model.bench_length, ['op', *(f'print {q}' for q in queries)])
        p.update(zip(names, b.measure(output, queries).values(), strict=True))
    for source, drain in JUNCTION:
        p[source] = p[drain]
    mean = {}
    for source, drain in overlaps:
        if p[source] != p[drain]:
            mean[source] = mean[drain] = (p[source] + p[drain]) / 2
            p[source] = p[drain]
    return mean


def check_multi_bias_seam(sim, card):
    jumps = []
    biases = ((.3, card.vdd), (.5, card.vdd), (.7, card.vdd), (1, card.vdd), (.7, .05), (1, .05))
    for fraction, drain in biases:
        commands = [*b.at_bias(card.sign * fraction * card.vdd, card.sign * drain), 'op', 'print i(vd)']
        currents = []
        for model in card.bins:
            output = sim.bench(card, model.params, b.L_SPLIT, commands)
            current = -card.sign * b.measure(output, ['i(vd)'])['i(vd)']
            b.require(current > 0, 'bin-seam seam requires positive drain currents')
            currents.append(current)
        jumps.append(b.relative_error(*currents, 1e-30))
    worst = max(jumps)
    b.require(worst <= 1e-3, f'multi-bias bin-seam seam failed: relative current jump {worst:g}')
    return worst


def calibrate(sim, card, model):
    p = model.params
    commands = b.at_bias(card.sign * 0.7 * card.vdd, 0)
    for pin in 'gds':
        commands.extend(b.capacitance_drive(pin, pin)[0])
    output = sim.bench(card, p, model.bench_length, commands)
    smallest = min(b.measure(output, ('cgg', 'cdd', 'css')).values())
    if smallest <= 0:
        p['cf'] = max(p['cf'], 1e-12) + (1e-18 - smallest) / 1e-6
    residual = b.fdt(sim, card, model)
    # The port noise includes contributions independent of ntnoi, including
    # gate tunneling shot noise. Only scale the channel thermal contribution.
    background = b.fdt(sim, card, replace(model, params=p | {'ntnoi': 0}))
    b.require(background < 0 and residual > background and p['ntnoi'] > 0,
              'FDT calibration requires positive channel thermal noise and a reachable target')
    p['ntnoi'] *= -background / (residual - background)


class ClosedSimulator(trainer.BinarySimulator):
    """Use trainer measurement circuits with the published native model parameters."""
    def __init__(self, card, work):
        super().__init__(card.family, 'single', work)
        self.models = ''.join(b.model_block(f'candidate.{i}', card.mos_type, model.params)
                              for i, model in enumerate(card.bins, 1))

    def circuit(self, polarity, parameters, *args, **kwargs):
        lines = super().circuit(polarity, {}, *args, **kwargs)
        lines[1] = self.models
        lines[2] += ' wnflag=1'
        return lines

    def deck(self, parameters, temp):
        lines = super().deck({}, temp)
        lines[1] = self.models
        return lines


def rescore_training(card, work):
    rows = targets.load_training_targets(card.family).rows
    sim = ClosedSimulator(card, work)
    try:
        sim.version()
        scores, _, _ = trainer.evaluate(sim, card.bins[0].params, rows, len(trainer.STAGES) - 1)
    except (trainer.MeasurementError, KeyError) as exc:
        raise b.Rejected(f'{card.family}: training measurement failed: {exc}') from exc
    expected = {row['id'] for row in rows}
    if card.family.endswith('_core'):
        expected.difference_update(f'{card.family[0].upper()}-M-{i:02d}' for i in range(3, 9))
    b.require(expected and scores.keys() == expected,
              f'{card.family}: incomplete nominal training coverage: {sorted(expected ^ scores.keys())}')
    b.require(all(math.isfinite(x) and x != trainer.MISSING for s in scores.values() for x in (s.relative, s.objective)),
              'failed or nonfinite training measurement')
    return dict(target_passed=sum(s.passed for s in scores.values()), target_total=len(rows),
                max_rel_err=max(s.relative for s in scores.values()), evaluated_rows=len(scores),
                unmeasured_mismatch_rows=len(rows) - len(scores),
                training_score_source='post_closure_live_training_rescore')


def close_card(sim, card, data, work):
    means = [declare(sim, card, model) for model in card.bins]
    mean_bins = tuple(replace(m, params=m.params | mean) for m, mean in zip(card.bins, means, strict=True))
    variants = (card, replace(card, bins=mean_bins)) if any(means) else (card,)
    choices = []
    for variant in variants:
        for model in variant.bins:
            calibrate(sim, variant, model)
        score = rescore_training(variant, work)
        params = [m.params for m in variant.bins]
        native = params[0] if len(params) == 1 else dict(l_split_m=b.L_SPLIT, bin_short=params[0], bin_long=params[1])
        sha = b.digest(b.canonical(native))
        rank = (-score['target_passed'] / score['target_total'], score['max_rel_err'], sha, card.seed)
        choices.append((rank, variant, data | score | dict(params=native, card_sha256=sha)))
    rank, variant, result = min(choices, key=lambda item: item[0])
    if len(variant.bins) == 2:
        result['multi_bias_seam_max_rel_jump'] = check_multi_bias_seam(sim, variant)
    result.update(pre_closure_target_passed=card.target_passed, pre_closure_max_rel_err=card.max_rel_err,
                  holdout_touched=False)
    return rank, result


def close(receipt_dirs, out, *, top_k=1, build_handoff=None, skip_invalid=False):
    require_int(top_k, 'top_k', minimum=1)
    targets.reject_excluded_path(Path(out).absolute())
    out = bridge.new_output(out)
    if build_handoff is not None:
        targets.reject_excluded_path(Path(build_handoff).absolute())
        build_handoff = bridge.new_output(build_handoff)
        b.require(out != build_handoff, 'candidate and handoff directories must differ')
    groups = collect(receipt_dirs, skip_invalid)
    b.require(build_handoff is None or groups.keys() == b.FAMILIES.keys(), 'handoff requires all six families')
    with stage_output(out) as stage, TemporaryDirectory(dir=stage.resolve()) as work:
        sim = b.Ngspice(work)
        for family, entries in sorted(groups.items()):
            closed = []
            for index, (_, data) in enumerate(entries):
                origin = dict(file=data.pop('file'), source_receipt_sha256=data['source_receipt_sha256'])
                path = Path(work) / f'{family}-{index}.json'
                write_private_file(path, b.canonical(data))
                try:
                    rank, result = close_card(sim, b.load_candidate(path), data, work)
                except b.Rejected as exc:
                    rejected(skip_invalid, origin, exc)
                else:
                    closed.append(((*rank, origin['source_receipt_sha256']), result, origin))
            count = 0
            for index, (_, data, origin) in enumerate(sorted(closed, key=lambda item: item[0])):
                path = Path(work) / f'closed-{family}-{index}.json'
                write_private_file(path, b.canonical(data))
                try:
                    limits, _ = b.verify_candidate(sim, b.load_candidate(path))
                    b.require(all(abs(m['fdt_residual']) <= 0.002 for m in limits['bins']), 'FDT calibration failed')
                except b.Rejected as exc:
                    rejected(skip_invalid, origin, exc)
                    continue
                count += 1
                write_private_file(stage / f'{family}-{count:03d}.json', b.canonical(data))
                if count == top_k:
                    break
            b.require(count, f'{family}: no valid closed card')
    if build_handoff is not None:
        b.package(out, build_handoff)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('receipt_dirs', nargs='+', type=Path)
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--top-k', type=int, default=1)
    parser.add_argument('--skip-invalid', action='store_true')
    parser.add_argument('--build-handoff', type=Path)
    try:
        close(**vars(parser.parse_args(argv)))
    except (ValueError, OSError, ArithmeticError, RecursionError, subprocess.TimeoutExpired) as exc:
        parser.exit(2, f'{parser.prog}: {exc}\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
