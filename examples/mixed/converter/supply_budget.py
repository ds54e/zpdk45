# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Use measured rail currents and path resistances for the die and its documentation."""
import hashlib
import json
import math
from pathlib import Path
import tomllib

from env.python_requirement import require_python
require_python()

from checks.mixed import converter
from generators.io import resistance
from generators.io.views import LIBRARY
from generators.klayout.release import kit_version

RECORD = converter.CONNECTIONS.with_name('currents.toml')
RECORD_BINDINGS = RECORD.with_name('current_record.json')
RAILS = ('VDD', 'VSS')
IO_PROBES = {f'io.{rail}' for rail in RAILS}
SUPPLY_DROP_BUDGET_MV = 6.25
CONTROLLER_PEAK_MV = 50.0


def read_record(path=RECORD):
    if path.name == 'currents-v50.toml' and kit_version() >= (6, 0):
        path = path.with_name('currents-v60.toml')
    record = tomllib.loads(path.read_text())
    if path.resolve() == RECORD and 'comparator_bias' not in record['input_hashes']:
        # The shipped sweep predates these input bindings. A regenerated TOML
        # already carries them, so its digest can be checked directly.
        verify_record_digest(record)
        bindings = json.loads(RECORD_BINDINGS.read_text())
        record.update(input_hashes=bindings['input_hashes'], values_sha256=bindings['values_sha256'])
    return record


def measurement_netlists(work, pdk):
    return dict(routed_cdl=work/'flow/routed.cdl', comparator_cdl=work/'comparator.cdl',
                io_cdl=pdk/'libs.ref'/LIBRARY/'cdl'/f'{LIBRARY}.cdl')


def measurement_hashes(netlists):
    deck = Path(converter.__file__)
    models = netlists['io_cdl'].parents[3]/'libs.tech/ngspice'
    sources = dict(**netlists, converter_deck=deck, connections=converter.CONNECTIONS,
                   measurement_code=RECORD.with_name('measure_currents.py'),
                   supply_budget=Path(__file__), wire_loads=deck.with_name('wire_loads.py'),
                   pad_resistance=deck.with_name('pad_resistance.py'),
                   io_resistance=Path(resistance.__file__), analog_benches=Path(converter.benches.__file__))
    sources.update((f'model_{name}', models/name) for name, _ in converter.selectors(converter.CORNER))
    hashes = {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in sources.items()}
    bias = converter.benches.sampled('bias_a', 1e-6, 'u')
    return {**hashes, 'comparator_bias': hashlib.sha256(bias.encode('ascii')).hexdigest()}


def record_digest(record):
    payload = {key: value for key, value in record.items() if key != 'values_sha256'}
    data = json.dumps(payload, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def verify_record_digest(record):
    assert record.get('values_sha256') == record_digest(record), 'Current record values were edited'


def verify_current_record(record, hashes, ngspice):
    assert record['input_hashes'].keys() == hashes.keys(), 'Incomplete current record inputs'
    for name, digest in hashes.items():
        assert record['input_hashes'][name] == digest, f'Stale current record for {name}'
    verify_record_digest(record)
    assert (record['ngspice'], record['corner'], record['temperature_c'], record['duration_ps'],
            record['step_ps']) == (ngspice, converter.CORNER, converter.TEMPERATURE_C,
                                   converter.END_PS, converter.STEP_PS), 'Current measurement settings changed'


def current_bounds(record):
    """Round up the largest time-average magnitude and absolute peak on each pin."""
    rows = record['runs']
    assert [r['input_v'] for r in rows] == list(converter.INPUTS_V), 'Incomplete current sweep'
    pins = {b+'.'+r for b in converter.connections()['blocks'] for r in RAILS}
    pins.update(IO_PROBES)
    for row in rows:
        assert row['currents'].keys() == pins, 'Missing supply probe'
        for pair in row['currents'].values():
            assert 0 < pair['average_ua'] <= pair['peak_ua'] < math.inf, 'Invalid current reading'
    return {pin: tuple(math.ceil(max(r['currents'][pin][k] for r in rows))
                       for k in ('average_ua', 'peak_ua')) for pin in sorted(pins)}


def supply_drops(currents, paths, pads):
    currents = {pin: pair for pin, pair in currents.items() if pin not in IO_PROBES}
    assert paths.keys() == currents.keys(), 'Missing top supply branch'
    supplies = {}
    for pin, (avg, peak) in currents.items():
        path = paths[pin]
        rail = pin.split('.')[1]
        top_r = path['wire_ohm'] + path['via_ohm']
        avg_mv, peak_mv = (value * top_r / 1000 for value in (avg, peak))
        assert avg_mv < SUPPLY_DROP_BUDGET_MV, f'{pin} average drop {avg_mv:g} mV'
        limit = CONTROLLER_PEAK_MV if pin.startswith('controller.') else SUPPLY_DROP_BUDGET_MV
        assert peak_mv < limit, f'{pin} peak drop {peak_mv:g} mV'
        pad = pads[rail]
        rail_currents = {p.split('.')[0]: pair for p, pair in currents.items() if p.endswith('.'+rail)}
        assert pad['landing_ohm'].keys() == rail_currents.keys(), f'{rail}: missing landing resistance'
        # In a passive resistor network, a transfer resistance between two
        # contacts cannot exceed the larger of their individual resistances.
        pad_r = max(pad['landing_ohm'].values())
        pad_avg, pad_peak = (sum(values)*pad_r/1000 for values in zip(*rail_currents.values(), strict=True))
        plate_avg, plate_peak = avg_mv+pad_avg, peak_mv+pad_peak
        assert plate_avg < SUPPLY_DROP_BUDGET_MV, f'{pin} plate-to-block average drop {plate_avg:g} mV'
        assert plate_peak < limit, f'{pin} plate-to-block peak drop {plate_peak:g} mV'
        supplies[pin] = dict(**path, average_ua=avg, peak_ua=peak, average_mv=avg_mv, peak_mv=peak_mv,
                             pad_ohm=pad_r, pad_core_ohm=pad['core_ohm'], pad_rail_ohm=pad['rail_ohm'],
                             plate_average_mv=plate_avg, plate_peak_mv=plate_peak)
    return supplies


def io_pad_drops(currents, pads):
    """Bound the shared supply drop from pad-cell and block currents."""
    drops = {}
    for rail in RAILS:
        average, peak = currents['io.'+rail]
        # The rail-to-core transfer resistance is at most the plate-to-core
        # resistance: with current injected at the core, the ring rail lies
        # between the core and plate potentials. Transfer is reciprocal.
        core_r = pads[rail]['core_ohm']
        added_average_mv = average * core_r / 1000
        added_peak_mv = peak * core_r / 1000
        landing_r = max(pads[rail]['landing_ohm'].values())
        block_currents = [pair for pin, pair in currents.items()
                          if pin not in IO_PROBES and pin.endswith('.'+rail)]
        block_average, block_peak = (sum(values) for values in zip(*block_currents, strict=True))
        drops[rail] = dict(average_ua=average, peak_ua=peak,
                           added_average_mv=added_average_mv, added_peak_mv=added_peak_mv,
                           total_average_mv=added_average_mv + block_average * landing_r / 1000,
                           total_peak_mv=added_peak_mv + block_peak * landing_r / 1000)
    return drops


def recorded_currents(path=RECORD):
    """Return the verified measurement record and its rounded current bounds."""
    record = read_record(path)
    verify_record_digest(record)
    return record, current_bounds(record)


def recorded_drops(path=RECORD):
    record, currents = recorded_currents(path)
    return supply_drops(currents, record['top_paths'], record['pad_paths'])


def supply_table(rows):
    lines = ['| Block and rail | Average / peak bound (µA) | Wire + via (Ω) | Top average / peak (mV) | Plate to block average / peak (mV) |',
             '| --- | ---: | ---: | ---: | ---: |']
    for pin, r in rows.items():
        block, rail = pin.split('.')
        lines.append(f"| {block.capitalize()} {rail} | {r['average_ua']} / {r['peak_ua']} | "
                     f"{r['wire_ohm']:.3f} + {r['via_ohm']:.1f} | {r['average_mv']:.3f} / {r['peak_mv']:.3f} | "
                     f"{r['plate_average_mv']:.3f} / {r['plate_peak_mv']:.3f} |")
    return lines


def pad_lines(rows):
    def rails(key):
        return '/'.join(f'{rows["controller."+r][key]:.3f}' for r in RAILS)

    return [f'The VDD/VSS resistances from plate to the full core contact are {rails("pad_core_ohm")} Ω,',
            f'and from plate to ring rail they are {rails("pad_rail_ohm")} Ω.',
            f'The smaller route landings give shared resistance bounds of {rails("pad_ohm")} Ω.']


def plate_budget_lines():
    code_mv = (converter.SLOPE_V_NS * 1000) * (converter.PERIOD_PS / 1000)
    budget_percent = 100 * SUPPLY_DROP_BUDGET_MV / code_mv
    return ['The supply drop budgets cover the block currents and are project values.',
            'From the plate to each block, average drops and comparator peak drops stay',
            f'below {budget_percent:g}% of a code ({SUPPLY_DROP_BUDGET_MV:g} mV). '
            f'Controller peak drops stay below {CONTROLLER_PEAK_MV:g} mV.']


def supply_lines(rows):
    def rails(block, key):
        return '/'.join(f'{rows[block+"."+r][key]:.3f}' for r in RAILS)

    avg_ua, peak_ua = ('/'.join(str(rows['controller.'+r][key]) for r in RAILS)
                       for key in ('average_ua', 'peak_ua'))
    return [f'The routed controller VDD/VSS current bounds are {avg_ua} µA average and {peak_ua} µA peak.',
            f'The top wires meet the {SUPPLY_DROP_BUDGET_MV:g} mV average budget on each rail.',
            f'Comparator VDD/VSS average drops are {rails("comparator", "average_mv")} mV and peaks are',
            f'{rails("comparator", "peak_mv")} mV. Routed controller averages are {rails("controller", "average_mv")} mV',
            f'and peaks are {rails("controller", "peak_mv")} mV against a {CONTROLLER_PEAK_MV:g} mV peak limit.', '',
            *pad_lines(rows),
            f'From the plates, average drops are {rails("comparator", "plate_average_mv")} mV at the comparator',
            f'and {rails("controller", "plate_average_mv")} mV at the controller. Comparator peak drops reach {rails("comparator", "plate_peak_mv")} mV',
            f'and controller peaks reach {rails("controller", "plate_peak_mv")} mV when peak currents coincide.',
            *plate_budget_lines()]


def io_pad_lines(rows):
    def rails(key, fmt):
        return '/'.join(format(rows[rail][key], fmt) for rail in RAILS)

    return ['Across the ten inputs, the pad cells draw up to',
            f'{rails("average_ua", "d")} µA on average and {rails("peak_ua", "d")} µA at peak (VDD/VSS), '
            'rounded up to whole µA. The peaks come mostly from the output pads charging',
            f'and discharging their {converter.PAD_LOAD_PF:g} pF loads during the {converter.END_PS / 1000:g} ns run.',
            'These currents apply only to this test bench.', '',
            'For pad-cell currents, the resistance from each plate to the full core',
            'contact bounds the transfer from the ring rail. The pad cells add up to',
            f'{rails("added_average_mv", ".3f")} mV on average and {rails("added_peak_mv", ".3f")} mV at peak.',
            'For the block currents, the larger of the two route-landing resistances',
            'on each rail bounds the shared drop. Adding both contributions gives',
            f'{rails("total_average_mv", ".3f")} mV on average and {rails("total_peak_mv", ".3f")} mV if the peaks coincide.',
            'The bounds are shown to the nearest 0.001 mV.', '',
            'The comparator and controller share the path from each plate to its core',
            'contact, where their wires branch. Both see the added pad-cell drop at',
            'their supplies on top of their plate-to-block drops. The budgets',
            'above cover only the block currents. The pad-cell drops have no budget.']


def output_wire_lines(record):
    wires = record['output_wires']
    design = converter.connections()
    cmp_ff = wires[design['blocks']['comparator']['nets']['CMP']]['wire_ff']
    controller_ff = [wires[design['pins'][pin]['nets']['A']]['wire_ff'] for pin in converter.OUTPUTS]
    return ['The current sweep adds lumped top-wire loads at the block outputs.',
            f'The comparator output adds {cmp_ff:.3f} fF. The six controller outputs add',
            f'{min(controller_ff):.3f}–{max(controller_ff):.3f} fF each, before the pad buffers.']


def readme_table(rows):
    return '\n'.join([*supply_table(rows), '', *pad_lines(rows), '', *plate_budget_lines()])


if __name__ == '__main__':
    record, currents = recorded_currents()
    pads = record['pad_paths']
    blocks = supply_drops(currents, record['top_paths'], pads)
    io = io_pad_drops(currents, pads)
    readme = RECORD.with_name('README.md')
    content = readme.read_text()
    for section, generated in (('supply table', readme_table(blocks)),
                               ('io supply', '\n'.join(io_pad_lines(io)))):
        start, end = f'<!-- {section} -->\n', f'\n<!-- end {section} -->'
        before, remainder = content.split(start)
        _, after = remainder.split(end)
        content = before + start + generated + end + after
    readme.write_text(content)
