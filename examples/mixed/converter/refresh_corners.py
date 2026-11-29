# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Refresh the converter corner record and README from a mixed check result."""
import argparse
import json
from pathlib import Path

from env.python_requirement import require_python
require_python()

from checks.common import ROOT
from checks.mixed import converter
from checks.mixed.corners import CORNERS, RECORD, table
from generators.digital.liberty.config import corner_conditions


def refresh(mixed_result, root=ROOT):
    result = json.loads(mixed_result.read_text())
    if result.get('name') != 'mixed' or 'corners' not in result.get('measurements', {}):
        raise ValueError('Expected a mixed check result with corner measurements')
    results = result['measurements']['corners']
    version = result['tool_versions']['ngspice']
    edge_count = (converter.END_PS - converter.START_PS) // converter.PERIOD_PS
    completed_limits = (('code', converter.TIMEOUT_CODE), ('done_edge', edge_count - 1))
    lines = Path(__file__).read_text().splitlines()[:2]
    lines.extend(('', f'# Pre-layout simulations with ngspice {version}. Delays are in picoseconds.', ''))
    for corner in CORNERS:
        sweep = results[corner]
        _, temperature, _ = corner_conditions(corner)
        for field, expected in (('temperature_c', temperature), ('supply_v', converter.SUPPLY_V)):
            value = sweep.get(field)
            if type(value) not in (int, float) or value != expected:
                raise ValueError(f'{corner} has invalid {field}: expected {expected!r}, got {value!r}')
        rows = sweep['conversions']
        if tuple(row['input_v'] for row in rows) != converter.INPUTS_V:
            raise ValueError(f'{corner} sweep must contain all converter inputs in order')
        lines.extend((f'[{corner}]', f'temperature_c = {sweep["temperature_c"]}',
                      f'supply_v = {sweep["supply_v"]}', 'conversions = ['))
        for row in rows:
            location = f'{corner} VIN={row["input_v"]:g} V'
            completed = row['completed']
            if type(completed) is not bool:
                raise ValueError(f'{location} has no completion reading')
            if completed:
                for field, limit in completed_limits:
                    value = row.get(field)
                    if type(value) is not int or not 0 <= value <= limit:
                        raise ValueError(f'{location} has invalid {field}: '
                                         f'expected an integer from 0 to {limit}, got {value!r}')
            fields = [f'{key} = {json.dumps(row[key], allow_nan=False)}'
                      for key in ('input_v', 'code', 'done_edge', 'delay_ps', 'completed')
                      if row.get(key) is not None]
            lines.append('    { ' + ', '.join(fields) + ' },')
        lines.extend((']', ''))

    record = root/RECORD
    readme = record.with_name('README.md')
    head, start, body = readme.read_text().partition('<!-- corner table -->\n')
    _, end, tail = body.partition('<!-- end corner table -->')
    if not start or not end:
        raise ValueError('Could not find the corner table markers in the converter README')
    updated_readme = head + start + '\n'.join(table(results)) + '\n' + end + tail
    record.write_text('\n'.join(lines))
    readme.write_text(updated_readme)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mixed_result', type=Path, help='JSON written by the mixed check --out option')
    args = parser.parse_args()
    try:
        refresh(args.mixed_result)
    except (KeyError, OSError, ValueError) as exc:
        parser.error(str(exc))
