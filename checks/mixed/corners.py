# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Observe the typical converter bench with slow and fast transistor models."""
from pathlib import Path
import tomllib

from checks.common import ROOT, write_json
from checks.digital.paths.spice import Simulator
from checks.mixed import converter
from checks.mixed.measurement import logic
from examples.analog.schematic import selectors
from generators.digital.liberty.config import corner_conditions


CORNERS = ('ss', 'ff')
RECORD = converter.CONNECTIONS.with_name('corners.toml').relative_to(ROOT)


def delay_text(delay):
    return '—' if delay is None else f'{delay:.1f}'


def table(results):
    lines = ['| Input (V) | Slow code | Slow done edge | Slow delay (ps) | Slow completed | '
             'Fast code | Fast done edge | Fast delay (ps) | Fast completed |',
             '| ---: | ---: | ---: | ---: | --- | ---: | ---: | ---: | --- |']
    for slow, fast in zip(*(results[corner]['conversions'] for corner in CORNERS), strict=True):
        vin = slow['input_v']
        if vin != fast['input_v']:
            raise ValueError('Slow and fast corner inputs differ')
        cells = [f'{vin:g}']
        for row in (slow, fast):
            cells.extend(str(row[key]) if row.get(key) is not None else '—' for key in ('code', 'done_edge'))
            cells.append(delay_text(row.get('delay_ps')))
            cells.append({True: 'Yes', False: 'No', None: 'Unknown'}[row['completed']])
        lines.append('| ' + ' | '.join(cells) + ' |')
    return lines


def record_path(root=ROOT, *, release_50=False):
    return Path(root)/(RECORD.with_name('corners-v50.toml') if release_50 else RECORD)


def published_table(root=ROOT, *, release_50=False):
    return table(tomllib.loads(record_path(root, release_50=release_50).read_text()))


def record_errors(results, path=ROOT/RECORD):
    """Compare the live sweep with the published corner record."""
    try:
        record = tomllib.loads(path.read_text())
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        return [f'Could not read {path.name}: {exc}']

    errors = []
    measured_corners = results.keys() - {'held_done_low'}
    if record.keys() != measured_corners:
        errors.append(f'{path.name}: expected corners {sorted(measured_corners)}, '
                      f'found {sorted(record)}')

    def difference(location, field, measured, stored):
        errors.append(f'{path.name}: {location} {field}: measured {measured!r}, recorded {stored!r}')

    for corner in sorted(measured_corners & record.keys()):
        measured, stored = results[corner], record[corner]
        if not isinstance(stored, dict):
            errors.append(f'{path.name}: {corner} is missing its corner table')
            continue
        for field in ('temperature_c', 'supply_v'):
            value = stored.get(field)
            if type(value) not in (int, float) or value != measured[field]:
                difference(corner, field, measured[field], value)
        rows = stored.get('conversions')
        if not isinstance(rows, list) or len(rows) != len(measured['conversions']):
            errors.append(f'{path.name}: {corner} must record {len(measured["conversions"])} conversions')
            continue
        for live, saved in zip(measured['conversions'], rows, strict=True):
            location = f'{corner} VIN={live["input_v"]:g} V'
            if not isinstance(saved, dict):
                errors.append(f'{path.name}: {location} must have a conversion table')
                continue
            for field in ('input_v', 'code', 'done_edge', 'completed'):
                value = saved.get(field)
                if type(value) is not type(live[field]) or value != live[field]:
                    difference(location, field, live[field], value)
            delay = saved.get('delay_ps')
            if ((delay is not None and type(delay) not in (int, float))
                    or delay_text(delay) != delay_text(live['delay_ps'])):
                difference(location, 'delay_ps', live['delay_ps'], delay)
    return errors


def observe(trace, vin):
    """Read the pad outputs without applying the typical timing or code expectations."""
    end = converter.END_PS
    period = converter.PERIOD_PS
    start = converter.START_PS - period/4
    equality = next(iter(trace.crossings('vramp', vin, True, start, end)), None)
    trip = next(iter(trace.crossings('cmp', .5, True, start, end)), None)
    row = dict(input_v=vin, equality_ps=equality, trip_ps=trip,
               delay_ps=None if equality is None or trip is None else trip-equality,
               code=None, done_edge=None, completed=False)

    rises = trace.crossings('core_clk', .5, True, 0, end)
    if len(rises) != converter.START_EDGE + 18:
        return dict(row, note='Missing or extra buffered clock edge')
    if trace.at('done', start) > .2:
        return dict(row, note='Done pad was not low before start')
    for index, edge in enumerate(rises[converter.START_EDGE:]):
        sample = edge + .75*period
        if sample > end:
            break
        if trace.at('done', sample) < .8:
            continue
        row['done_edge'] = index
        try:
            row['code'] = sum(logic(trace.at(f'data{i}', sample)) << i for i in range(4))
        except AssertionError as exc:
            return dict(row, note=str(exc))
        return dict(row, completed=True)
    return dict(row, note='Done pad never asserted at a sample')


def sweep(work, pdk, module, native):
    design = converter.connections()
    converter.verify_supplies(design)
    models = pdk/'libs.tech/ngspice'
    directory = work/'corners'
    directory.mkdir()
    cdl, order, _ = converter.libraries(directory, pdk, module, design)
    result = work/'corner-measurements.json'

    def conversion(directory, corner, vin):
        circuit, probes, _ = converter.compose(design, order, models, vin)
        (mos, _), _ = selectors(corner)
        sim = Simulator(directory, models/mos, cdl, native, corner=corner)
        # Keep the typical supply and input waveforms in physical volts.
        sim.voltage = converter.SUPPLY_V
        try:
            trace = sim.trace('converter', circuit, probes, converter.END_PS, step=converter.STEP_PS)
        except (OSError, RuntimeError, ValueError) as exc:
            return dict(input_v=vin, code=None, done_edge=None, delay_ps=None,
                        completed=None, note=str(exc))
        return observe(trace, vin)

    results = {}
    for corner in CORNERS:
        corner_directory = directory/corner
        corner_directory.mkdir()
        _, temperature, _ = corner_conditions(corner)
        rows = []
        results[corner] = dict(temperature_c=temperature, supply_v=converter.SUPPLY_V,
                               conversions=rows)
        for vin in converter.INPUTS_V:
            rows.append(conversion(corner_directory/f'vin-{vin:g}', corner, vin))
            write_json(result, results)
    (work/'corner-measurements.md').write_text('\n'.join(table(results))+'\n')

    done = design['pins']['done']['nets']
    done['A'] = done['VSS']
    results['held_done_low'] = conversion(directory/'held-done-low', 'ss', converter.INPUTS_V[0])
    write_json(result, results)
    return results
