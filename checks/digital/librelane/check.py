#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Qualify the digital examples with the pinned LibreLane flow."""
from contextlib import nullcontext
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from time import monotonic

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from checks.common import CheckFailure, ROOT, job_budget, main, write_json
from generators.digital.librelane.install import LIBRELANE_VERSION, install, verified_wheels, wheel_directory
from generators.klayout.manifest import executable

EXAMPLES = ('counter4', 'divider', 'ramp_ctrl', 'fracn')


def qualify(work, top):
    from checks.digital.librelane.handoffs import verify_handoffs
    from generators.digital.librelane.flow import load_flow, start_flow
    from generators.digital.flow import choices

    example = ROOT/'examples/digital'/top
    kit = ROOT/'build/pdk'
    measurements = {}
    monitor = nullcontext()
    if top == 'fracn':
        import resource
        from checks.digital.fracn.qualification import ProcessMemory

        inherited = resource.getrlimit(resource.RLIMIT_AS)
        limit = min(cap for cap in (choices.FRACN_ADDRESS_SPACE_BYTES, *inherited)
                    if cap != resource.RLIM_INFINITY)
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
        monitor = ProcessMemory()
    with monitor as memory:
        flow = load_flow(example/'librelane.yaml', kit)
        if top == 'counter4':
            from tests.librelane_steps import check_design_command, check_refusals
            check_refusals(flow.config)
            check_design_command(example/'librelane.yaml', kit)
        started = monotonic()
        state = start_flow(flow, work/'flow')
        measurements['flow_wall_seconds'] = round(monotonic()-started, 3)
        counts = verify_handoffs(work, kit, example, flow, state, measurements)
    if memory is not None:
        measurements.update(memory.measurements())
        resident_limit = choices.FRACN_PEAK_RSS_LIMIT_BYTES
        assert measurements['peak_process_rss_kib'] * 1024 <= resident_limit, (
            f'A check process exceeded {resident_limit / 10**9:g} GB of resident memory')
    write_json(work/'observations.json', dict(counts=counts, measurements=measurements))


def run(out):
    for tool in ('python', 'yosys', 'openroad', 'klayout', 'netgen'):
        if not os.access(executable(tool), os.X_OK):
            raise FileNotFoundError('Missing prefix program: '+tool)
    work = Path(tempfile.mkdtemp(prefix='run-', dir=out))
    selected = os.environ.get('ZPDK45_LIBRELANE_PYTHON')
    wheels = wheel_directory()
    env = {**os.environ, 'PATH': str(Path(executable('openroad')).parent)+os.pathsep+os.environ['PATH'],
           'TOOLS_PREFIX': str(Path(executable('openroad')).parents[1]),
           'HOME': str(work), 'TMPDIR': str(work), 'QT_QPA_PLATFORM': 'offscreen',
           'OMP_NUM_THREADS': str(job_budget()), 'PYTHONDONTWRITEBYTECODE': '1'}
    counts, measurements, errors = {}, {}, []
    versions = {'LibreLane': LIBRELANE_VERSION}
    with tempfile.TemporaryDirectory(prefix='tools-', dir=work) as tools:
        if selected:
            verified_wheels(wheels)
            python = Path(selected).absolute()
        else:
            python = install(Path(tools)/'venv', wheels)
        for top in EXAMPLES:
            example = work/top
            example.mkdir()
            log_path = example/'qualification.log'
            started = monotonic()
            with log_path.open('w') as log:
                result = subprocess.run([python, __file__, '--qualify', example, top],
                                        env=env, cwd=example, stdout=log, stderr=subprocess.STDOUT)
            seconds = round(monotonic()-started, 3)
            measurements[top] = {'qualification_wall_seconds': seconds}
            if result.returncode != 0:
                errors.append(f'LibreLane {top} failed. See {log_path.relative_to(ROOT)}')
                continue
            observations = json.loads((example/'observations.json').read_text())
            numbers = observations['counts']
            measurements[top].update(observations['measurements'])
            counts[top] = dict(seconds=seconds, taps=numbers['taps'], matched_mos=numbers['matched_mos'],
                               detected_faults=numbers['negative_controls'])
    if errors:
        raise CheckFailure(errors, counts, versions, measurements=measurements)
    return dict(counts=counts, tool_versions=versions, measurements=measurements)


if __name__ == '__main__':
    if sys.argv[1:2] == ['--qualify']:
        qualify(Path(sys.argv[2]), sys.argv[3])
    else:
        raise SystemExit(main('digital/librelane', run))
