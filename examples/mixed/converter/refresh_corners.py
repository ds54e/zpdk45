# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Refresh the converter corner record and README from a mixed check result."""
import argparse
import json
from math import isfinite
from pathlib import Path

from env.python_requirement import require_python
require_python()

from checks.common import ROOT
from checks.mixed import converter
from checks.mixed.corners import CORNERS, record_path, table
from generators.digital.library import EULER_FIRST
from generators.digital.liberty.config import corner_conditions
from generators.klayout.release import kit_version, read, version


def refresh(mixed_result, root=ROOT):
    result = read(mixed_result)
    if result.get('name') != 'mixed' or 'corners' not in result.get('measurements', {}):
        raise ValueError('Expected a mixed check result with corner measurements')
    selected = kit_version(root/'tech')
    if selected not in ((4, 5), EULER_FIRST):
        raise ValueError(f'Unsupported destination kit release {selected}')
    release_50 = selected == EULER_FIRST
    record = record_path(root, release_50=release_50)
    measurements = result['measurements']
    tagged = False
    for metadata in (result, measurements):
        for field in ('kit_version', 'release', 'record'):
            if field not in metadata:
                continue
            value = metadata[field]
            if field == 'record':
                if not (isinstance(value, str) and Path(value).name == record.name):
                    raise ValueError(f'Mixed result record {value!r} does not match {record.name}')
                tagged = True
                continue
            if version(value) != selected:
                raise ValueError(f'Mixed result {field} {value!r} does not match {record.name}')
            tagged = True
    if not tagged:
        raise ValueError('Mixed result is missing a kit release version')
    results = measurements['corners']
    ngspice_version = result['tool_versions']['ngspice']
    edge_count = (converter.END_PS - converter.START_PS) // converter.PERIOD_PS
    completed_limits = (('code', converter.TIMEOUT_CODE), ('done_edge', edge_count - 1))
    lines = Path(__file__).read_text().splitlines()[:2]
    lines.extend(('', f'# Pre-layout simulations with ngspice {ngspice_version}. Delays are in picoseconds.', ''))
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
                delay = row.get('delay_ps')
                # The delay is trip minus equalization time, so the recorded fast corner is legitimately negative.
                if delay is not None and not (type(delay) in (int, float) and isfinite(delay)):
                    raise ValueError(f'{location} has invalid delay_ps: expected a finite number, got {delay!r}')
            else:
                for field in ('code', 'done_edge', 'delay_ps'):
                    if row.get(field) is not None:
                        raise ValueError(f'{location} did not complete but reports {field} {row[field]!r}')
            fields = [f'{key} = {json.dumps(row[key], allow_nan=False)}'
                      for key in ('input_v', 'code', 'done_edge', 'delay_ps', 'completed')
                      if row.get(key) is not None]
            lines.append('    { ' + ', '.join(fields) + ' },')
        lines.extend((']', ''))

    if release_50:
        record.write_text('\n'.join(lines))
        return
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
