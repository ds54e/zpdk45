# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Launch a clean default-start refit, then compare in a separate guarded process."""
import argparse
import fcntl
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from time import monotonic

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
from env.python_requirement import require_python
require_python()

from models.fit.hvt.inputs import check_versions
from models.fit.thkox.ac13 import inputs, records

MODULE = 'models.fit.thkox.ac13.replay'


def reproducible_inventory(inventory):
    fields = inventory.copy()
    fields.pop('ngspice_sha256')
    fields['python'] = fields['python'].split('.')[:2]
    return fields


def comparison_runtime(inventory, sim):
    version = check_versions(sim.version())
    if version != inventory['ngspice']:
        raise ValueError('recorded simulator version differs from the tool lock')
    if tuple(map(int, inventory['python'].split('.')[:2])) != sys.version_info[:2]:
        raise ValueError('comparison requires the recorded Python major and minor version')
    return dict(ngspice_sha256=sha256(sim.executable.read_bytes()).hexdigest(), python=sys.version.split()[0])


def fit_directory(polarity, reported):
    path = Path(reported)
    directory = inputs.ROOT / path
    if (path.is_absolute() or directory.resolve() != directory or directory.parent != inputs.ROOT / inputs.RUN_ROOT
            or not directory.name.startswith(f'fit-{polarity}-') or not directory.is_dir()):
        raise ValueError('expected a local fit directory for this polarity')
    return directory


def compare_child(mode, polarity, run, output, executable):
    # Import code before restricting data access. The fitter never imports
    # comparison code, and receives neither a reference path nor a receipt.
    from checks.models.thkox import ac_replay as raw
    from models.fit.thkox.ac13 import bench, search
    receipt = inputs.ROOT / records.BASE / polarity
    paths = list(inputs.declared(polarity))
    paths.extend(str(records.BASE / polarity / (name+'.yaml')) for name in ('inputs', 'fit', 'replay'))
    if run:
        relative = run.relative_to(inputs.ROOT)
        paths.extend(str(relative / name) for name in ('chosen.json', 'chosen.sha256', 'fit.json', 'inventory.json'))
        paths.extend(str(relative / f'{s}-{t}-{m}-{i}' / name)
                     for s in 'JSL' for t in (1, 2) for m in (1, 2) for i in range(3)
                     for name in ('contender.json', 'evaluations.jsonl.gz'))
        for folder in run.glob('[0-9]*-*'):
            for path in folder.iterdir():
                if path.name in ('bench.cir', 'ngspice.log') or path.suffix == '.dat':
                    paths.append(str(path.relative_to(inputs.ROOT)))
    # Only the comparator can open this polarity's frozen holdout criteria.
    paths.append(f'{inputs.AC_ROOT}/{polarity}-holdout.json')
    # Record the repository code imported by this comparator separately from
    # the electrical inputs admitted to a fit. Runtime modules live outside the tree.
    code = set()
    for module in tuple(sys.modules.values()):
        filename = getattr(module, '__file__', None)
        if filename:
            path = Path(filename).resolve()
            if path.suffix == '.py' and path.is_relative_to(inputs.ROOT):
                code.add(str(path.relative_to(inputs.ROOT)))
    inputs.guard_repository([*paths, *code], output, executable)
    if mode == 'record':
        reservation, _ = records.read(receipt, 'fit', polarity)
        if (reservation.get('outcome') != 'comparison pending' or reservation.get('reference') != run.name
                or reservation.get('comparison') != output.name):
            raise ValueError('holdout comparison requires an unspent reservation')
    provenance = dict(code_sha256={name: records.digest((inputs.ROOT / name).read_bytes()) for name in sorted(code)},
                      command=['${PYTHON}', '-B', '-E', '-S', '-m', MODULE, '--polarity', polarity,
                               '--child', mode, '${FIT_RUN}' if run else '-', '${COMPARISON_RUN}'],
                      bsim_version='4.8', level=54, temperatures_C=dict(fit_ac=25, nominal_dc=27))

    started = monotonic()
    if mode == 'check':
        fit = records.verified(polarity)
        inventory, _ = records.read(receipt, 'inputs', polarity)
        best = None
    else:
        inventory = records.inventory(run, polarity)
        fit, best = records.fit_result(run, polarity)
        if mode == 'record' and reservation.get('chosen_sha256') != fit['chosen_sha256']:
            raise ValueError('selected vector digest differs from the pre-holdout reservation')
        if mode == 'compare':
            prior, _ = records.read(receipt, 'inputs', polarity)
            reference, fit_hash = records.read(receipt, 'fit', polarity)
            if reproducible_inventory(inventory) != reproducible_inventory(prior):
                raise ValueError('refit used different optimizer inputs')
            records.compare_fits(reference, fit)
    sim = raw.ComparisonSimulator(output, executable)
    runtime = comparison_runtime(inventory, sim)
    rows, dc = raw.frozen_rows(polarity)
    ih = records.digest(records.encode(inventory))
    fit['inputs_receipt_sha256'] = ih
    replay = records.record('replay', polarity, chosen_sha256=fit['chosen_sha256'],
                            default_start=mode == 'compare', method_sha256=inventory['method_sha256'], **runtime)
    if mode == 'compare':
        replay.update(fit_receipt_sha256=fit_hash, refit_seconds=fit['seconds'],
                      refit_evaluations=fit['evaluations'], starts_reproduced=len(fit['starts']),
                      bitwise_evaluation_data=all(a['evaluation_data_sha256'] == b['evaluation_data_sha256']
                                                  for a, b in zip(reference['starts'], fit['starts'], strict=True)))
    if fit['chosen'] is None:
        fit['holdout'] = dict(evaluations=0, passed=False, outcome='no eligible fit')
        fit['rejected_contenders'] = raw.rejected_contenders(run, fit, rows, dc)
        if mode == 'compare' and fit['rejected_contenders'] != reference['rejected_contenders']:
            raise ValueError('per-row diagnostics on a failed refit differ')
        replay['outcome'] = 'reproduced fit miss'
    else:
        if best:
            audit = raw.archived_fit(run, fit, best, rows, dc, output)
            if mode == 'record':
                fit['selected_trace'] = audit
            else:
                replay['refit_trace'] = audit
        chosen = fit['chosen']
        card = chosen['parameters']
        observations, residuals, failures, locations = raw.measured(rows, sim, polarity, card)
        ids = [raw.key_id(*key) for key in rows]
        summary = raw.from_summary(best) if best else fit['rows']['observed']
        peak_difference = raw.compare_rows(ids, observations, summary)
        if best:
            for sample in best['observations']:
                for f in bench.FREQUENCIES:
                    key = raw.key_id(25, [*sample['key'][:-1], f])
                    if not math.isclose(residuals[key][-1], sample['bias']['reach'],
                                        rel_tol=raw.ROUNDOFF, abs_tol=raw.ROUNDOFF):
                        raise ValueError(f'{key}: raw reach residual differs')
        failures.extend(raw.consistency(rows, observations, temperatures=False))
        rail = next(iter(search.points(polarity, rows).values())).body_V
        directory, trace = sim.run(bench.dc_deck(polarity, rail, card, dc), 'dc')
        bench.read_model(trace, card)
        actual_dc = raw.nominal_dc(directory, polarity, dc)
        failures.extend(raw.misses(raw.dc_diagnostics(dc, actual_dc)))
        reported_dc = best['dc'] if best else fit['dc']
        for key, value in actual_dc.items():
            if not math.isclose(value, reported_dc[key], abs_tol=raw.ROUNDOFF, rel_tol=raw.ROUNDOFF):
                raise ValueError(f'{key}: independent nominal DC result differs')
        if failures:
            raise ValueError(f'fresh fit comparison missed {len(failures)} measurements: {failures[0]}')
        if mode == 'record':
            fit['row_layout'] = raw.ROW_LAYOUT
            fit['rows'] = dict(observed=observations, signed_residuals=residuals)
            fit['dc'] = actual_dc
            fit['nominal_dc_rows'] = list(raw.dc_diagnostics(dc, actual_dc))
            load = next(iter(search.points(polarity, rows).values())).drain_load
            fit['loaded_ac_fixture'] = dict(resistance_ohm=load.resistance, capacitance_F=load.capacitance,
                                            return_DC_V=load.return_voltage)
            fit['controls'] = raw.native_controls(output, sim, polarity, rows, card, fit, observations, locations)
            # The parent reserved the reference; this is the sole held-back
            # table access. Selection bytes and their digest were checked above.
            with (output / 'holdout.started').open('x') as claim:
                claim.write(fit['chosen_sha256']+'\n')
            loaded = False
            try:
                holdout = raw.holdout_rows(polarity)
                loaded = True
                withheld, signed, missed, _ = raw.measured(holdout, sim, polarity, card)
                missed.extend(raw.consistency(rows | holdout, observations | withheld, temperatures=True))
            except (ValueError, OSError) as exc:
                fit['holdout'] = dict(evaluations=1, passed=False, outcome='comparison aborted',
                                      diagnostic=inputs.diagnostic(exc).replace(str(inputs.ROOT)+os.sep, ''))
            else:
                fit['holdout'] = dict(evaluations=1, passed=not missed, misses=missed, observed=withheld,
                                      signed_residuals=signed, outcome='miss' if missed else 'passed')
            path = f'{inputs.AC_ROOT}/{polarity}-holdout.json'
            pinned = inputs.parse_manifest((inputs.ROOT / inputs.AC_MANIFEST).read_bytes())[path]
            fit['holdout']['input_sha256' if loaded else 'expected_input_sha256'] = {path: pinned}
        else:
            if mode == 'compare':
                peak_difference = raw.compare_rows(ids, observations, reference['rows']['observed'])
                for key, value in actual_dc.items():
                    if not math.isclose(value, reference['dc'][key], rel_tol=raw.ROUNDOFF, abs_tol=raw.ROUNDOFF):
                        raise ValueError(f'{key}: nominal refit differs from reference')
                replay['known_limit_rows'] = raw.validate_coverage(reference)
            else:
                replay['known_limit_rows'] = fit['known_limit_rows']
            baseline = reference if mode == 'compare' else fit
            controls = raw.native_controls(output, sim, polarity, rows, card, baseline, observations, locations)
            replay.update(outcome='reproduced', row_count=len(ids), dc=actual_dc,
                          maximum_relative_difference=peak_difference,
                          raw_rows_sha256=records.digest(records.encode(observations)),
                          reference_rows_sha256=records.digest(records.encode(baseline['rows']['observed'])), **controls)
        replay['simulator_calls'] = sim.invocations
    if mode == 'record':
        fit['source_fit_sha256'] = records.digest((run / 'fit.json').read_bytes())
        fit['comparison'] = provenance
        fit['comparison_seconds'] = monotonic()-started
        (output / 'inputs.yaml').write_bytes(records.encode(inventory))
        (output / 'fit.yaml').write_bytes(records.encode(fit))
    else:
        replay['comparison'] = provenance
        replay['comparison_seconds'] = monotonic()-started
        (output / 'replay.yaml').write_bytes(records.encode(replay))


def replay_pending(directory, fit, fit_digest):
    path = directory / 'replay.yaml'
    if not path.exists():
        pending = records.record('replay', fit['polarity'], outcome='not run', default_start=False,
                                 fit_receipt_sha256=fit_digest, chosen_sha256=fit['chosen_sha256'])
        with path.open('xb') as handle:
            handle.write(records.encode(pending))


def record_reference(polarity, reported):
    # The lock also belongs to the comparison child while it is running.
    # A retried launcher can recover completed output or restart verification
    # before the first holdout read, even if its predecessor was interrupted.
    directory = fit_directory(polarity, reported)
    lockfile = directory.parent / f'record-{polarity}.lock'
    with lockfile.open('ab') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return run(polarity, 'record', reported, lock_fd=lock.fileno())


def run(polarity, mode, reported, *, lock_fd=None):
    prefix = os.environ.get('TOOLS_PREFIX')
    if not prefix:
        raise ValueError('TOOLS_PREFIX is required for the pinned simulator')
    executable = (Path(prefix) / 'bin/ngspice').resolve(strict=True)
    receipts = inputs.ROOT / records.BASE / polarity
    if mode == 'compare':
        command = [sys.executable, '-B', '-m', 'models.fit.thkox.ac13', '--mode', 'fit', '--polarity', polarity]
        child = subprocess.run(command, cwd=inputs.ROOT, capture_output=True, text=True)
        if child.returncode:
            raise ValueError('default-start refit failed: '+child.stderr.strip())
        reported = child.stdout.strip()
    directory = fit_directory(polarity, reported) if mode != 'check' else None
    output = inputs.new_run('comparison', polarity)
    recover = False
    if mode == 'record':
        receipts.mkdir(parents=True, exist_ok=True)
        identity = records.digest((directory / 'fit.json').read_bytes())
        destination = receipts / 'fit.yaml'
        if destination.exists():
            saved, saved_digest = records.read(receipts, 'fit', polarity)
            if saved.get('source_fit_sha256') != identity:
                raise ValueError('another reference has already been reserved for this polarity')
            if saved.get('outcome') != 'comparison pending':
                replay_pending(receipts, saved, saved_digest)
                print(receipts.relative_to(inputs.ROOT))
                return 0 if saved['holdout']['passed'] else 1
            previous = directory.parent / saved['comparison']
            if (previous.parent != directory.parent or previous.resolve() != previous
                    or not previous.name.startswith(f'comparison-{polarity}-')):
                raise ValueError('invalid reserved AC comparison directory')
            if (previous / 'fit.yaml').is_file():
                ready, _ = records.read(previous, 'fit', polarity)
                _, ih = records.read(previous, 'inputs', polarity)
                if ready['source_fit_sha256'] != identity or ready['inputs_receipt_sha256'] != ih:
                    raise ValueError('interrupted comparison output differs from its reference')
                output, recover = previous, True
            elif (previous / 'holdout.started').exists():
                raise ValueError('holdout evaluation was interrupted after its first read was reserved')
        if not recover:
            pending = records.record('fit', polarity, outcome='comparison pending', reference=directory.name,
                                     comparison=output.name, source_fit_sha256=identity)
            if (directory / 'chosen.sha256').is_file():
                pending['chosen_sha256'] = (directory / 'chosen.sha256').read_text().strip()
            temp = output / 'reservation.tmp'
            temp.write_bytes(records.encode(pending))
            temp.replace(destination)
    if not recover:
        command = [sys.executable, '-B', '-E', '-S', '-m', MODULE, '--polarity', polarity,
                   '--child', mode, reported or '-', str(output.relative_to(inputs.ROOT))]
        child = subprocess.run(command, cwd=inputs.ROOT, capture_output=True, text=True,
                               pass_fds=() if lock_fd is None else (lock_fd,))
        (output / 'comparison.log').write_text(child.stdout+child.stderr)
        if child.returncode:
            raise ValueError(child.stderr.strip() or 'comparison process failed')
    if mode in ('record', 'compare'):
        names = ('inputs', 'fit') if mode == 'record' else ('replay',)
        for name in names:
            source = output / (name+'.yaml')
            raw = source.read_bytes()
            if mode == 'compare' and (receipts / source.name).exists():
                saved, _ = records.read(receipts, name, polarity)
                fresh = records.decode(raw)
                if saved['fit_receipt_sha256'] != fresh['fit_receipt_sha256']:
                    raise ValueError('replay reference fit changed')
                if saved['outcome'] not in ('not run', 'incomplete'):
                    # A repeat verifies the published replay and retains its
                    # original scheduling diagnostics.
                    for field in fresh.keys() - {'comparison_seconds', 'refit_seconds', 'ngspice_sha256', 'python'}:
                        if fresh[field] != saved[field]:
                            raise ValueError(f'repeated replay differs in {field}')
                    continue
            temp = output / (source.name+'.publish')
            temp.write_bytes(raw)
            temp.replace(receipts / source.name)
    print(output.relative_to(inputs.ROOT))
    if mode == 'record':
        fit, fit_digest = records.read(output, 'fit', polarity)
        replay_pending(receipts, fit, fit_digest)
        return 0 if fit['holdout']['passed'] else 1
    replay, _ = records.read(output, 'replay', polarity)
    return 0 if replay['outcome'] == 'reproduced' else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--polarity', required=True, choices=('n', 'p'))
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--record-fit', metavar='BUILD_RUN',
                       help='record the completed guarded fit and evaluate its held-back table once after selection')
    group.add_argument('--check', action='store_true',
                       help='check the versioned replay using fresh terminal and DC traces')
    group.add_argument('--child', nargs=3, help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if args.child:
            mode, reported, rel = args.child
            if mode not in ('record', 'compare', 'check'):
                raise ValueError('unknown comparison operation')
            out = inputs.ROOT / rel
            if (out.parent != inputs.ROOT / inputs.RUN_ROOT or out.resolve() != out
                    or not out.name.startswith(f'comparison-{args.polarity}-') or any(out.iterdir())):
                raise ValueError('comparison requires a fresh local output directory')
            directory = fit_directory(args.polarity, reported) if mode != 'check' else None
            compare_child(mode, args.polarity, directory, out,
                          (Path(os.environ['TOOLS_PREFIX'])/'bin/ngspice').resolve(strict=True))
            return 0
        if args.record_fit:
            return record_reference(args.polarity, args.record_fit)
        return run(args.polarity, 'check' if args.check else 'compare', None)
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        print(f'AC replay: {inputs.diagnostic(exc)}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
