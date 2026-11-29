#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check two SRAM sites, their shared line load and periphery in ngspice."""

from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from dataclasses import asdict
import re

from checks.common import CheckFailure, main
from checks.mixed.execution import timed_run
from checks.sram.column.measure import control_detected, measure
from examples.sram.bit.bench import VERSION_HANG_GUARD_S, spice_command
from examples.sram.column.bench import FAULTS, waveforms
from examples.sram.column.circuit import line_load
from generators.digital.liberty.config import CORNERS


EXPECTED_CORNERS = {'tt', 'ss', 'ff'}
EXPECTED_CONTROLS = {'short', 'missing_precharge', 'unselected_wordline'}
# Pin the bench history independently of the stimulus and measurement loops.
EXPECTED_HISTORY = tuple((operation, row, bit)
                         for near, far in ((0, 1), (1, 0), (0, 1))
                         for operation in ('write', 'read')
                         for row, bit in ((0, near), (3, far)))


def run(work):
    spice = spice_command()
    version = timed_run([spice, '--version'], work/'ngspice-version.log', mode='version', tool='ngspice',
                        capture_output=True, text=True, check=True, timeout=VERSION_HANG_GUARD_S).stdout
    versions = {'ngspice': re.search(r'\bngspice-([\d.]+)', version)[1]}
    load = line_load()
    length = sum(load.segments_um)
    measurements = dict(line=dict(**asdict(load), length_um=length, wire_ff=length*load.ff_per_um,
                                  wire_ohm=length*load.ohm_per_um), corners={}, controls={})
    errors = []
    for corner, (vdd, temp, _) in CORNERS.items():
        operations = measure(*waveforms(work, spice, corner), vdd)
        measurements['corners'][corner] = dict(supply_v=vdd, temperature_c=temp, operations=operations)
        for i, op in enumerate(operations):
            errors.extend(f'{corner} cycle {i} row {op["row"]}: {e}' for e in op['errors'])

        history = tuple((op['operation'], op['row'], op['expected']) for op in operations)
        if len(operations) != len(EXPECTED_HISTORY):
            errors.append(f'{corner}: expected {len(EXPECTED_HISTORY)} operations, measured {len(operations)}')
        elif history != EXPECTED_HISTORY:
            errors.append(f'{corner}: incorrect write/read history')
        for row in (0, 3):
            writes = [op for op in operations if op['operation'] == 'write' and op['row'] == row]
            reversals = {(current['previous'], current['final'])
                         for prior, current in zip(writes, writes[1:])
                         if prior['final'] == current['previous']}
            if not {(0, 1), (1, 0)} <= reversals:
                errors.append(f'{corner} row {row}: missing write reversal direction')

    if measurements['corners'].keys() != EXPECTED_CORNERS:
        errors.append(f'expected corners {sorted(EXPECTED_CORNERS)}, measured {sorted(measurements["corners"])}')
    if 'tt' in measurements['corners']:
        for fault in FAULTS:
            operations = measure(*waveforms(work, spice, 'tt', fault), CORNERS['tt'][0])
            if control_detected(fault, operations):
                measurements['controls'][fault] = dict(detected=True, operations=operations)
            else:
                errors.append(f'{fault} did not produce the intended failure')
    if measurements['controls'].keys() != EXPECTED_CONTROLS:
        errors.append(f'expected controls {sorted(EXPECTED_CONTROLS)}, detected {sorted(measurements["controls"])}')

    counts = dict(corners=len(measurements['corners']),
                  reads=sum(op['operation'] == 'read' and op.get('sensed') in (0, 1)
                            for c in measurements['corners'].values()
                            for op in c['operations']),
                  negative_controls=len(measurements['controls']))
    if counts['reads'] != 18:
        errors.append(f'expected 18 readbacks, measured {counts["reads"]}')
    if errors:
        raise CheckFailure(errors, counts, versions, measurements=measurements)
    return dict(counts=counts, tool_versions=versions, measurements=measurements)


if __name__ == '__main__':
    sys.exit(main('sram/column', run))
