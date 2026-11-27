# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measure the public command at its area and rectangle-count boundaries."""
import json

from checks.common import write_json
from checks.fill import fixtures
from checks.fill.check import command, verify_output_hash
from generators.fill import MAX_INPUT_RECTS
from generators.fill.gds import MAX_SIDE_NM


def _reject_report_constant(value):
    raise ValueError(f'Invalid JSON constant {value}')


def _fill_shapes(report, destination, side, count, layers):
    invalid = f'Invalid fill report {report.name}'
    try:
        data = json.loads(report.read_text(encoding='utf-8'), parse_constant=_reject_report_constant)
    except (OSError, ValueError) as exc:
        raise AssertionError(f'{invalid}: could not read JSON ({exc})') from exc
    assert isinstance(data, dict), f'{invalid}: expected a JSON object'
    missing = {'output_gds_sha256', 'region_nm', 'layers'} - data.keys()
    assert not missing, f'{invalid}: missing {", ".join(sorted(missing))}'

    verify_output_hash(destination, data)
    assert data['region_nm'] == [0, 0, side, side], f'{invalid}: unexpected region_nm'
    records = data['layers']
    assert isinstance(records, list) and all(isinstance(record, dict) for record in records), (
        f'{invalid}: expected a list of layer records'
    )
    names = [record.get('layer') for record in records]
    assert all(isinstance(name, str) for name in names) and sorted(names) == sorted(layers), (
        f'{invalid}: expected exactly one record per requested layer'
    )
    try:
        input_total = sum(record['input_rectangles'] for record in records)
    except (KeyError, TypeError) as exc:
        raise AssertionError(f'{invalid}: missing or invalid input_rectangles') from exc
    assert input_total == count, f'{invalid}: expected {count} input rectangles, got {input_total}'

    shapes = {}
    for record in records:
        name = record['layer']
        shape_count = record.get('fill_shapes')
        assert type(shape_count) is int and shape_count >= 0, (
            f'{invalid}: expected a nonnegative integer fill_shapes for {name}'
        )
        shapes[name] = shape_count
    return shapes


def measure(out):
    out.mkdir(parents=True, exist_ok=True)
    summary = out/'measurements.json'
    summary.unlink(missing_ok=True)
    layers = [f'metal{n}' for n in range(1, 11)]
    rows = []
    for side, count in ((10000, 100), (50000, 1000), (MAX_SIDE_NM, MAX_INPUT_RECTS),
                        (MAX_SIDE_NM + 2.5, 0), (MAX_SIDE_NM, MAX_INPUT_RECTS + 1)):
        stem = out/f'{side}-{count}'
        source = stem.with_suffix('.gds')
        fixtures.empty(source, side, count)
        destination = stem.with_name(stem.name+'-filled.gds')
        report = stem.with_suffix('.json')
        destination.unlink(missing_ok=True)
        report.unlink(missing_ok=True)
        result, seconds = command(source, destination, report, layers)
        expected = 2 if side > MAX_SIDE_NM or count > MAX_INPUT_RECTS else 0
        assert result.returncode == expected, (
            f'Fill case {stem.name} exited {result.returncode}, expected {expected}: {result.stderr}'
        )
        row = dict(side_nm=side, area_um2=side*side/1e6, input_rectangles=count,
                   seconds=seconds, exit_code=result.returncode)
        if expected == 2:
            assert len(result.stderr.splitlines()) == 1, f'Expected one refusal line for {stem.name}'
            assert not destination.exists(), f'Refused case left filled GDS: {destination.name}'
            assert not report.exists(), f'Refused case left fill report: {report.name}'
        else:
            assert seconds < 60, f'Fill case {stem.name} reached the 60-second limit ({seconds:.3f}s)'
            assert destination.is_file(), f'Missing filled GDS: {destination.name}'
            assert destination.stat().st_size > 0, f'Empty filled GDS: {destination.name}'
            assert report.is_file(), f'Missing fill report: {report.name}'
            row['fill_shapes'] = _fill_shapes(report, destination, side, count, layers)
        rows.append(row)
    write_json(summary, dict(process_budget=6, command_processes=1, cases=rows))
    return rows
