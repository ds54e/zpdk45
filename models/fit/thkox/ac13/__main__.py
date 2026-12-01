# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run guarded thick-oxide AC defaults, diagnostics or a bounded fit."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from time import monotonic

from env.python_requirement import require_python
require_python()

from . import inputs

MODES = ('defaults', 'inventory', 'fit', 'identity', 'probes')


def document(output, name, data):
    content = (json.dumps(data, indent=2, sort_keys=True, allow_nan=False) + '\n').encode()
    (output / (name + '.json')).write_bytes(content)
    return sha256(content).hexdigest()


def child(args, output, executable):
    # This is the actual measurement process. Authenticate inputs before any
    # import from the check package, with the inherited guard already active.
    inputs.guard(args.polarity, output, executable)
    started = monotonic()
    rows, dc, generator_calls = inputs.load(args.polarity)
    hashes = inputs.inventory(args.polarity)
    from . import bench, search

    lock = {entry['name']: entry['version'] for entry in search.read_json(inputs.LOCK)['inputs']}
    if '.'.join(map(str, sys.version_info[:2])) != lock['python']:
        raise ValueError(f"Python {lock['python']} required by the tool lock")
    sim = bench.Simulator(output, executable)
    banner = sim.version()
    match = re.search(r'^\s*\*\*\s*ngspice-([\d.]+)\s*:', banner, re.M)
    if not match or match[1] != lock['ngspice']:
        raise ValueError(f"ngspice {lock['ngspice']} required by the tool lock")
    by_key = search.points(args.polarity, rows)
    config = search.method()
    inventory = search.inventory(rows, dc, by_key)
    if (inventory['fit_rows'], inventory['center_rows'], inventory['unique_decks'], len(inventory['reverse_biases_V'])) != (
            480, config['cache']['fit_rows_per_frequency'], config['cache']['unique_biases'][args.polarity], 7):
        raise ValueError('fit row, bias cache or reverse voltage inventory differs from the method')
    if config['frequency_Hz'] != {'inner': bench.CENTER, 'verification': list(bench.FREQUENCIES)}:
        raise ValueError('method frequencies differ from the bench')
    inventory.update(polarity=args.polarity, release='1.3', inputs_sha256=hashes, urls=[],
                     ngspice=match[1], ngspice_sha256=sha256(executable.read_bytes()).hexdigest(),
                     python=sys.version.split()[0], python_executable=sys.executable,
                     method_sha256=hashes[inputs.METHOD], ac_manifest_sha256=inputs.MANIFEST_SHA256,
                     command=sys.orig_argv, target_generator_calls=generator_calls)
    inventory_hash = document(output, 'inventory', inventory)
    if args.mode == 'inventory':
        return
    fixed = dc[0]
    oxide = dict(toxe=float(fixed['value']) * 1e-9, epsrox=float(fixed['condition']['EPSROX']))
    first = next(iter(by_key.values()))
    objectives, defaults = [], {}
    for capmod in config['capmod']:
        resolved = bench.defaults(sim, args.polarity, first, oxide, capmod)
        lo, hi = config['stages']['S']['coordinates']['cgso_cgdo']['bounds']
        if (resolved['cgso'] != resolved['cgdo'] or not lo < resolved['cgso'] < hi
                or not (lo < config['measured_overlap_default_F_per_m'] < hi)
                or abs(resolved['cgso'] - config['measured_overlap_default_F_per_m']) > 5e-14):
            raise ValueError('read-back overlap differs from the method or falls outside the interior')
        if resolved['voffcv'] != 0:
            raise ValueError('read-back voffcv differs from the zero default')
        defaults[capmod] = resolved
        objectives.append(search.Objective(sim, args.polarity, oxide, resolved, capmod, by_key, rows, dc, config))

    report = dict(mode=args.mode, polarity=args.polarity, inventory_sha256=inventory_hash,
                  defaults=defaults, target_generator_calls=generator_calls)
    if args.mode == 'fit':
        if args.smoke_cap is None:
            report.update(search.full_fit(objectives, config, output))
        else:
            report.update(search.smoke(objectives, config, args.smoke_cap))
    elif args.mode == 'defaults':
        report['nominal_1_2_dc'] = bench.measure_dc(sim, args.polarity, first.body_V, dict(oxide, tnom=27),
                                                  dc, drawn=False)
        report['evaluations'] = []
        for obj in objectives:
            inner = obj.evaluate({}, 'final', (bench.CENTER,))
            full = obj.evaluate({}, 'final', bench.FREQUENCIES)
            search.frequency_agreement(inner, full)
            report['evaluations'].append(full)
    else:
        report['identities'] = []
        for obj in objectives:
            card = search.model(oxide, obj.defaults, obj.capmod, {})
            report['identities'].append(dict(capmod=obj.capmod, **search.identities(
                sim, args.polarity, obj.defaults, card, first)))
            if args.mode == 'probes':
                document(output, f'charge-capmod-{obj.capmod}', search.charge_sweep(sim, args.polarity, card, first))
                document(output, f'sensitivity-capmod-{obj.capmod}', search.sensitivities(obj, config))
    if generator_calls:
        raise ValueError('the disabled target generator was called')
    report.update(seconds=monotonic()-started, simulator_calls=sim.invocations)
    document(output, args.mode, report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--polarity', required=True, choices=('n', 'p'))
    parser.add_argument('--mode', default='defaults', choices=MODES)
    parser.add_argument('--smoke-cap', choices=(2, 3), type=int)
    parser.add_argument('--child', nargs=2, metavar=('OUTPUT', 'EXECUTABLE'), help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if args.child:
            output, executable = map(Path, args.child)
            expected = inputs.ROOT / inputs.RUN_ROOT
            if (output.resolve() != output or output.parent != expected or not output.is_dir()
                    or not output.name.startswith(f'{args.mode}-{args.polarity}-')
                    or next(output.iterdir(), None) is not None):
                raise ValueError('AC fit child requires a fresh local run directory')
            child(args, output, executable)
            print(output.relative_to(inputs.ROOT))
            return 0

        prefix = os.environ.get('TOOLS_PREFIX')
        if not prefix:
            raise ValueError('TOOLS_PREFIX is required for the pinned ngspice runtime')
        executable = (Path(prefix) / 'bin/ngspice').resolve(strict=True)
        output = inputs.new_run(args.mode, args.polarity)
        cmd = [sys.executable, '-B', '-E', '-S', '-m', 'models.fit.thkox.ac13', '--mode', args.mode,
               '--polarity', args.polarity, *(['--smoke-cap', str(args.smoke_cap)] if args.smoke_cap else []),
               '--child', str(output), str(executable)]
        proc = subprocess.run(cmd, cwd=inputs.ROOT, capture_output=True, text=True)
        (output / 'child.log').write_text(proc.stderr)
        document(output, 'launcher', dict(argv=sys.orig_argv, child_argv=cmd, exit_code=proc.returncode))
        if proc.returncode:
            print(proc.stderr.strip(), file=sys.stderr)
            return proc.returncode
        print(proc.stdout.strip())
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f'ac13: {inputs.diagnostic(exc)}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
