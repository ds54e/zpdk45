# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Read the pinned BSIM4 defaults for one nominal high-threshold device."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
import hashlib
import json
import os
import tempfile

from models.fit.hvt import inputs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--polarity', required=True, choices=('n', 'p'))
    parser.add_argument('--checkpoint', metavar='PATH', help='refused for a default-only run')
    args = parser.parse_args()
    if args.checkpoint is not None:
        parser.error('a fresh HVT default deck cannot take a checkpoint')
    prefix = os.environ.get('TOOLS_PREFIX')
    if not prefix:
        parser.error('TOOLS_PREFIX is required for the pinned ngspice runtime')

    p = args.polarity
    parent = inputs.ROOT / 'build/model-fit/hvt' / p
    if parent.resolve() != parent:
        parser.error('HVT output directory must be inside the build tree')
    parent.mkdir(parents=True, exist_ok=True)
    output = Path(tempfile.mkdtemp(dir=parent, prefix='defaults-'))
    paths = inputs.current_paths(inputs.declared(p))
    executable = (Path(prefix) / 'bin/ngspice').resolve()
    inputs.guard_repository(paths, output, executable)
    hashes = inputs.inventory(paths, p)
    lock = json.loads((inputs.ROOT / 'env/tools.lock.json').read_text())
    python_version = next(item['version'] for item in lock['inputs'] if item['name'] == 'python')
    if '.'.join(map(str, sys.version_info[:2])) != python_version:
        parser.error(f'pinned Python {python_version} required')
    from models.fit.hvt.nominal import target
    from models.fit.config import model_spec
    from models.fit.spice import Simulator

    spec = target(p)
    simulator = Simulator(option='hvt', execution_log=output / 'executions.jsonl', scratch=output)
    simulator.executable = str(executable)
    version = simulator.version()
    values, trace = simulator.defaults(p, deck_path=output / 'default.cir')
    if not {'toxe', 'toxp', 'epsrox', 'vth0'} <= values.keys():
        raise ValueError('incomplete BSIM4 default table')
    (output / 'showmod.log').write_text(trace)
    record = dict(option='hvt', polarity=p, model=model_spec(p, 'hvt')[0], mode='defaults',
                  nominal_rows=[r['id'] for r in spec['nominal']], inputs_sha256=hashes,
                  python=sys.version.split()[0], ngspice=version,
                  ngspice_sha256=hashlib.sha256(executable.read_bytes()).hexdigest(),
                  defaults=values)
    (output / 'defaults.json').write_text(json.dumps(record, indent=2, allow_nan=False) + '\n')
    print(output.relative_to(inputs.ROOT))


if __name__ == '__main__':
    main()
