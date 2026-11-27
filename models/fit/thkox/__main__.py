# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Probe, fit or replay one thick-oxide BSIM4 model on its frozen nominal DC rows."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from models.fit.thkox import inputs


def refit(polarity):
    """Only the comparator may open published vectors. The fit child starts clean."""
    cmd = [sys.executable, '-B', '-m', 'models.fit.thkox', '--mode', 'fit', '--polarity', polarity]
    result = subprocess.run(cmd, cwd=inputs.ROOT, capture_output=True, text=True)
    if result.returncode:
        reason = result.stderr.strip().splitlines()
        raise SystemExit(reason[-1] if reason else f'{polarity}MOS fit exited {result.returncode}')
    run = inputs.ROOT / result.stdout.strip()
    if run.parent != inputs.run_parent(polarity) or not run.name.startswith('fit-'):
        raise ValueError('unexpected thick-oxide refit directory')
    return run / 'fit.yaml'


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _run():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--polarity', required=True, choices=('n', 'p'))
    parser.add_argument('--mode', choices=('defaults', 'inventory', 'fit', 'replay'), default='defaults')
    args = parser.parse_args()
    polarity, mode = args.polarity, args.mode
    if mode == 'inventory':
        from models.fit.thkox.records import encode, manifest
        print(encode(manifest(polarity, inputs.inventory(polarity))), end='')
        return
    prefix = os.environ.get('TOOLS_PREFIX')
    if not prefix:
        parser.error('TOOLS_PREFIX is required for the pinned ngspice runtime')

    clock = time.monotonic()
    paths = list(inputs.declared(polarity))
    log = Path('models/fit/log/thkox') / polarity
    inventory_path = log / 'inputs.yaml'
    if mode != 'defaults':
        paths.append(inventory_path)
    if mode == 'replay':
        fresh = refit(polarity)
        saved = log / 'fit.yaml'
        paths.extend((fresh, saved))
    output = inputs.new_run(polarity, mode)
    executable = (Path(prefix) / 'bin/ngspice').resolve()
    from models.fit.hvt.inputs import guard_repository
    guard_repository(paths, output, executable)
    hashes = inputs.inventory(polarity)
    from models.fit.thkox import records
    if mode != 'defaults':
        inventory_data = (inputs.ROOT / inventory_path).read_bytes()
        records.validate_manifest(records.decode(inventory_data), polarity, hashes)
        hashes[str(inventory_path)] = hashlib.sha256(inventory_data).hexdigest()
    lock = json.loads((inputs.ROOT / 'env/tools.lock.json').read_bytes())
    versions = {item['name']: item['version'] for item in lock['inputs']}
    if '.'.join(map(str, sys.version_info[:2])) != versions['python']:
        parser.error(f"pinned Python {versions['python']} required")

    from models.fit.thkox.spice import Simulator
    from models.fit.thkox import nominal
    sim = Simulator(output, executable)
    version = sim.version()
    banner = re.search(r'\bngspice[-\s]+(\d+(?:\.\d+)+)\b', version, re.I)
    if not banner or banner[1] != versions['ngspice']:
        raise ValueError(f"ngspice {versions['ngspice']} required by tool lock")
    defaults, trace = sim.defaults(polarity, deck_path=output / 'default.cir')
    (output / 'showmod.log').write_text(trace)
    nominal.check_model(trace, polarity)
    if not {'toxe', 'toxp', 'toxm', 'epsrox', 'vth0'} <= defaults.keys() or not all(
            map(math.isfinite, defaults.values())):
        raise ValueError('incomplete or nonfinite BSIM4 defaults')

    command = f'"$TOOLS_PREFIX/bin/python" -B -m models.fit.thkox --mode {mode} --polarity {polarity}'
    record = dict(option='thkox', mode=mode, polarity=polarity, command=command,
                  model=inputs.contract(polarity)['spice_model'], inputs_sha256=hashes, urls=[],
                  python=sys.version.split()[0], ngspice=version if mode == 'defaults' else banner[1],
                  ngspice_sha256=digest(executable), defaults=defaults,
                  fixed_row=nominal.target(polarity)[0]['id'], fixed_inputs=nominal.fixed_inputs(polarity))
    if mode == 'defaults':
        resolved, measurements = nominal.measure(sim, polarity)
        record.update(resolved_oxide={key: resolved[key] for key in ('toxe', 'epsrox')},
                      measurements=[dict(id=row, W_nm=w, L_nm=l, value=value)
                                    for (row, w, l), value in measurements.items()],
                      **nominal.score(polarity, resolved, measurements))
        (output / 'defaults.json').write_text(json.dumps(record, indent=2, allow_nan=False) + '\n')
    elif mode == 'fit':
        from models.fit.thkox import search
        record['ngspice_commands'] = ['ngspice -n -Dno_spinit --version',
                                      'ngspice -n -Dno_spinit -b bench.cir']
        record.update(search.fit(sim, polarity, defaults))
        vector = record['selected_vector']
        record['rows'] = [] if vector is None else records.rows(sim, polarity, vector)
        record['wall_seconds'] = round(time.monotonic()-clock, 6)
        records.document(output / 'fit.yaml', **record)
        if vector is None:
            raise ValueError(f'{polarity}MOS has no completed finite start; see {output.relative_to(inputs.ROOT)}')
        records.require_pass(record['rows'])
    else:
        published = records.decode((inputs.ROOT / saved).read_bytes())
        repeated = records.decode(fresh.read_bytes())
        records.compare_fit(published, repeated, polarity)
        for key in ('model', 'defaults', 'fixed_inputs', 'inputs_sha256', 'ngspice'):
            if record[key] != repeated[key]:
                raise ValueError(f'{polarity}MOS independent probe differs in {key}')
        vector = published['selected_vector']
        measured = records.rows(sim, polarity, vector)
        records.require_pass(measured)
        if published['rows'] != measured:
            raise ValueError(f'{polarity}MOS independent measurements differ: {measured}')
        controls = records.controls(sim, polarity, vector, output)
        records.document(output / 'replay.yaml', command=command, polarity=polarity, urls=[],
                         inputs_sha256={**hashes, str(saved): digest(inputs.ROOT / saved)},
                         refit_record=str(fresh.relative_to(inputs.ROOT)), refit_record_sha256=digest(fresh), ngspice=banner[1], rows=measured,
                         selected_start=published['selected_start'], selected_vector=vector,
                         wall_seconds=round(time.monotonic()-clock, 6), **controls)
    print(output.relative_to(inputs.ROOT))


def main():
    # The shared audit guard stays installed for the process. Relabel its
    # refusals here so the diagnostic identifies the fit that was requested.
    try:
        _run()
    except PermissionError as exc:
        prefix = 'unlisted HVT fit input or output: '
        if not str(exc).startswith(prefix):
            raise
        raise PermissionError('unlisted thick-oxide fit input or output: ' + str(exc)[len(prefix):]) from None
    except ValueError as exc:
        if str(exc) != 'symlink in HVT input list':
            raise
        raise ValueError('symlink in thick-oxide input list') from None


if __name__ == '__main__':
    main()
