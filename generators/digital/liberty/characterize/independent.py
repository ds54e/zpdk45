# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent native sampling and interpolation for final-grid DC tables."""
from concurrent.futures import ThreadPoolExecutor
from itertools import product
from math import isfinite
from pathlib import Path
import random
import re
import shutil

from checks.common import write_json
from checks.liberty.check import (case_from_liberty, compare_value, comparison_summary,
                                 expression_value, kind, measure_key as existing_measure, sample_keys)
from checks.liberty.interpolation import bilinear, distribution, interior_points
from checks.liberty.oracle import Oracle, checked_netlist, crossing, interpolate
from generators.digital.stdcells.generate import build, cdl
from generators.klayout.release import kit_version

from .. import record, writer
from ..config import CORNERS, ROOT, corner_conditions
from ..parse import parse


class ScanOracle(Oracle):
    """Measure scan capture with the independent waveform reader and search."""

    def capture(self, name, inputs, output, signals, load, observed, label, **options):
        if {'SI', 'SE', 'RN'} <= set(inputs):
            signals = {'SI': '0', 'SE': '0', **signals}
        return super().capture(name, inputs, output, signals, load, observed, label, **options)

    def timing(self, name, spec, arc, edge, slew, load, clock, label, setup=512, hold=512):
        if arc['measurement'] in ('clear', 'recovery', 'removal'):
            return super().timing(name, spec, arc, edge, slew, load, clock, label, setup, hold)
        side = {token.lstrip('!'): int(not token.startswith('!'))
                for token in arc['when'].split(' & ')}
        pin = arc['target']
        if arc['measurement'] == 'clock':
            pin = 'SI' if side['SE'] else 'D'
        data_edge = edge == 'rise'
        output_rising = data_edge != (pin == 'SE' and side['D'] == 1)
        signals = {p: str(side.get(p, 0)*self.voltage) for p in spec['inputs'] if p != 'CLK'}
        signals[pin] = self.pulse(data_edge, setup, hold, slew)
        signals['CLK'] = self.wave(0, [(500, 1), (1000, 0), (2000, 1)], clock)
        wave = self.capture(name, spec['inputs'], 'Q', signals, load, 'CLK', label)
        voltage = self.voltage
        before, after, late = (interpolate(wave, 2, t)/voltage for t in (1.2e-9, 4e-9, 4.9e-9))
        if ((before > .2 or after < .8 if output_rising else before < .8 or after > .2)
                or abs(late-after) > .02):
            return None
        low, high = (.2, .8) if output_rising else (.8, .2)
        try:
            clk = crossing(wave, 1, .5*voltage, True, 1.3e-9)
            start, mid, end = (crossing(wave, 2, level*voltage, output_rising, 1.3e-9)
                               for level in (low, .5, high))
        except ValueError:
            return None
        return dict(delay=(mid-clk)*1e9, transition=(end-start)*1e9)


def scan_cap_side(cell_pins, pin):
    pins = set(cell_pins)
    if not {'SI', 'SE'} <= pins or pin not in {'SI', 'SE'}:
        return {}
    side = {'SE' if pin == 'SI' else 'SI': 1}
    if 'RN' in pins:
        side['RN'] = 1
    return side


def verify_scan_si_capacitance(parsed):
    for cell in parsed.children('cell'):
        pins = {pin.args[0]: pin for pin in cell.children('pin') if pin.attrs.get('direction') == 'input'}
        if {'SI', 'SE', 'D'} <= pins.keys():
            si, data = (float(pins[pin].attrs.get('capacitance', 'nan')) for pin in ('SI', 'D'))
            if not (isfinite(si) and isfinite(data) and data > 0 and si >= 0.5 * data):
                raise ValueError(f'{cell.args[0]}: SI capacitance {si:g} must be at least half of D ({data:g})')


def measure_key(out, corner, parsed, key, binary, index):
    name, pin = key[:2]
    scan_cell = name in ('SDFF_X1', 'SDFFR_X1')
    if not scan_cell and (key[3] != 'capacitance' or pin not in {'SI', 'SE'}):
        return existing_measure(out, corner, parsed, key, binary, index)
    spec, case, edge = case_from_liberty(parsed, key)
    side = scan_cap_side(spec['inputs'], pin)
    if not scan_cell and not side:
        return existing_measure(out, corner, parsed, key, binary, index)

    from generators.digital.stdcells import euler_v2

    voltage, temperature, _ = corner_conditions(corner)
    folder = out/corner/f'sample-{index:04}'
    if name in euler_v2.NEW_CELLS:
        placement = euler_v2.place(name)
        netlist = euler_v2.cdl_text(name, placement.columns, placement.centers)
    else:
        netlist = cdl(build(name))
    if name != 'SDFF_X1':
        header = re.search(r'(?mi)^\.subckt\s+\S+\s+(.+)$', netlist)
        if header is None or header[1].split() != [*spec['inputs'], spec['output'], 'VDD', 'VSS']:
            raise ValueError(f'Independent netlist terminal order mismatch: {name}')
    folder.mkdir(parents=True, exist_ok=True)
    (folder/(name+'.cdl')).write_text(checked_netlist(netlist))
    for filename in record.MODELS:
        shutil.copyfile(ROOT/'models/lib'/filename, folder/filename)
    oracle = ScanOracle(folder, binary, voltage, temperature,
                        'zpdk45_mc.lib' if corner == 'tt' else 'zpdk45_corner.lib', corner)
    if key[3] == 'leakage':
        cell, = [c for c in parsed.children('cell') if c.args == (name,)]
        ff, = cell.children('ff')
        if case['state'].get('RN') != 0:
            case['expected_output'] = expression_value(ff.attrs['next_state'], case['state'])
        return oracle.scalar(case, spec, edge, 'scalar')
    if key[3] == 'capacitance':
        if name == 'SDFFR_X1' and pin == 'RN' and edge == 'fall' and kit_version() >= (6, 0):
            side = {'D': 1, 'SE': 0}
        spec['arcs'] = [dict(source=pin, side=side)]
        return oracle.scalar(case, spec, edge, 'scalar')
    case['when'] = key[-1]
    if kind(key) in ('setup', 'hold', 'recovery', 'removal'):
        return oracle.constraint(name, spec, case, edge, key[5], key[6], 'constraint')
    timing = oracle.timing(name, spec, case, edge, key[5], key[6], key[5], 'timing')
    if timing is None:
        raise ValueError('Independent scan capture is nonfunctional')
    return timing[kind(key)]


def run_samples(directory, out, binary, jobs):
    """Apply the shipped comparison bounds and sample all scan constraints."""
    rows, controls = [], []
    rng = random.Random(20020)
    audit_scan = kit_version() >= (6, 0)
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        for corner in CORNERS:
            text = (directory/(corner+'.lib')).read_text()
            values, parsed = writer.read_values(text), parse(text)
            if audit_scan:
                verify_scan_si_capacitance(parsed)
            keys = set(sample_keys(values))
            scan_groups = {}
            for key in sorted(values):
                if key[0] == 'SDFF_X1' and kind(key) in ('setup', 'hold'):
                    scan_groups.setdefault((*key[:5], key[-1]), []).append(key)
            keys.update(rng.choice(group) for group in scan_groups.values())

            def compare(item):
                index, key = item
                category = kind(key)
                row = dict(corner=corner, key=list(key), kind=category, table=values[key], passed=False)
                try:
                    observed = measure_key(out, corner, parsed, key, binary, index)
                    row.update(observed=observed, **compare_value(category, values[key], observed))
                except ValueError as exc:
                    row['error'] = str(exc)
                return row

            sample = list(pool.map(compare, enumerate(sorted(keys))))
            rows.extend(sample)
            control = next((r for r in sample if r['kind'] == 'delay' and r['passed'] and r['table']), None)
            controls.append(dict(corner=corner, detected=bool(control and not compare_value(
                'delay', control['table']*1.1, control['observed'])['passed'])))
            print(f'{corner}: independent {sum(r["passed"] for r in sample)}/{len(sample)}', flush=True)
    summary = comparison_summary(rows)
    write_json(out/'independent.json', dict(summary=summary, rows=rows, controls=controls))
    if summary['entries'] != summary['passed'] or not all(c['detected'] for c in controls):
        raise ValueError('Final-grid independent comparison failed; see independent.json')
    return dict(summary, source_sha256=record.comparison_identities())


def interpolation_keys(values, grid, cells, rng, corner_index, arcs_per_corner):
    slews, loads = interior_points(grid.slews_ps), interior_points(grid.loads_ff)
    for offset in range(arcs_per_corner):
        cell = cells[(corner_index*arcs_per_corner+offset) % len(cells)]
        key = rng.choice(sorted(k for k in values if k[0] == cell and kind(k) == 'delay'
                                and k[5:7] == (grid.slews_ps[0], grid.loads_ff[0])))
        start = 2*(corner_index+offset)
        kinds = (key[4], key[4].removeprefix('cell_')+'_transition')
        for category, i, j in product(kinds, (start, start+1), (start, start+1)):
            yield (*key[:4], category, slews[i % len(slews)], loads[j % len(loads)], key[-1])


def run_interpolation(directory, out, binary, jobs, *, arcs_per_corner=12):
    """Use interior points computed from adjacent final-grid indices."""
    rng = random.Random(20022)
    first = writer.read_values((directory/'tt.lib').read_text())
    cells = sorted({k[0] for k in first if kind(k) == 'delay'})
    rng.shuffle(cells)
    rows, controls = [], []
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        for ci, corner in enumerate(CORNERS):
            text = (directory/(corner+'.lib')).read_text()
            values, parsed = writer.read_values(text), parse(text)
            grid = writer.read_grid(parsed)
            keys = list(interpolation_keys(values, grid, cells, rng, ci, arcs_per_corner))
            for point in (grid.slews_ps[0], grid.slews_ps[-1]+1):
                try:
                    bilinear(values, keys[0], point, keys[0][6], grid)
                except ValueError as exc:
                    controls.append('strictly between' in str(exc))
                else:
                    controls.append(False)

            def compare(item):
                index, key = item
                observed = measure_key(out, corner, parsed, key, binary, index)
                estimate = bilinear(values, key, key[5], key[6], grid)
                difference = abs(estimate-observed)
                return dict(corner=corner, key=list(key), kind=kind(key), simulated_ns=observed,
                            interpolated_ns=estimate, absolute_difference_ns=difference,
                            relative_difference=difference/max(abs(observed), 1e-30))

            rows.extend(pool.map(compare, enumerate(keys)))
            print(f'{corner}: final-grid interior interpolation measured', flush=True)
    summary = dict(seed=20022, **distribution(rows), failed=0, reference_view='default',
                   per_kind={k: distribution([r for r in rows if r['kind'] == k])
                             for k in ('delay', 'transition')},
                   per_corner={c: distribution([r for r in rows if r['corner'] == c]) for c in CORNERS},
                   cells=sorted({r['key'][0] for r in rows}))
    write_json(out/'interpolation.json', dict(summary=summary, rows=rows, controls=controls))
    if not all(controls):
        raise ValueError('Missed final-grid interpolation bracket control')
    return summary
