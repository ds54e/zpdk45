# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Native coupon and writer checks, loaded only by the KLayout application."""
from copy import deepcopy
import gc
from itertools import combinations
import json
import math
from pathlib import Path

import pya
from checks.pex.layout_rc.check import native_port_measurement
from checks.pex.netlist_oracle import check_capacitors, elements, resistance, shorted
from checks.pex.expectations import assess
from checks.pex.native_checks import run as native_checks
from examples.analog.layout import build as layouts
from examples.analog.sim import netlist
from generators.klayout import netlist_ref
from generators.pex import extract as ex, spice_writer as writer
from generators.pex.rules import compare_coupon


def measure(coupon, geometry, regions, tech, stack):
    if coupon['kind'] == 'plate_capacitance':
        lower, upper = (coupon['geometry'][key] for key in ('lower', 'upper'))
        shields = [region for layer, region in regions.items()
                   if tech['layers'][layer]['type'] == 'conductor'
                   and tech['layers'][lower]['id'] < tech['layers'][layer]['id'] < tech['layers'][upper]['id']]
        return ex.plate_capacitance_regions(regions[lower], regions[upper], shields,
                                           ex.plate_coefficient(stack, lower, upper, tech)), {}
    ports = [(layer, ex.polygon(rect, tech)) for layer, rect in geometry['ports']]
    total = ex.net_resistance(regions, ports, tech)
    straps = []
    for strap in geometry['straps']:
        layer = strap['layer']
        landing = regions[layer] & pya.Region(ex.polygon(strap['rect'], tech))
        value = ex.net_resistance({layer: landing},
            [(layer, ex.polygon(rect, tech)) for rect in strap['ports']], tech)
        straps.append(value)
    return total - sum(straps), dict(total_ohm=total, strap_ohm=straps)


def coupon_checks(out):
    table, stack = ex.load_inputs()
    tech = ex.technology(table)
    coupons = json.loads((ex.ROOT/'generators/pex/coupons.json').read_text())['coupons']
    rows, geometries = [], {}
    for coupon in coupons:
        row = {key: coupon[key] for key in ('id', 'kind', 'unit')}
        row.update(measured=None, error=None)
        if coupon['status'] == 'EVALUABLE':
            try:
                geometry = ex.coupon_geometry(coupon, tech)
                path = out/(coupon['id']+'.gds')
                ex.write_gds(geometry, path, tech)
                regions = ex.read_gds(path, tech)
                gc.collect()  # The layout has gone; regions must own their polygons.
                generated = ex.regions(geometry, tech)
                assert set(generated) == set(regions)
                assert all((regions[n] ^ generated[n]).is_empty() for n in regions)
                row['measured'], row['details'] = measure(coupon, geometry, regions, tech, stack)
                geometries[coupon['id']] = (geometry, regions)
            except Exception as exc:
                row['error'] = type(exc).__name__ + ': ' + str(exc)
        row.update(compare_coupon(coupon, row['measured'], row['unit']))
        rows.append(row)
    controls = {}
    by_id = {c['id']: c for c in coupons}
    expected = json.loads((ex.ROOT/'checks/pex/expected.json').read_text())
    for layer in ('metal1', 'metal3'):
        coupon = by_id['wire_'+layer]
        base = next(row for row in rows if row['id'] == coupon['id'])
        geometry, regions = geometries[coupon['id']]
        altered = deepcopy(table)
        next(r for r in altered['rows'] if r['layer'] == layer)['sheet_res_ohm_sq']['value'] *= 1.10
        try:
            ex.check_consistency(altered, stack)
        except ValueError:
            stale_rejected = True
        else:
            stale_rejected = False
        changed, _ = measure(coupon, geometry, regions, ex.technology(altered), stack)
        observation = {**base, 'measured': changed, **compare_coupon(coupon, changed, 'ohm')}
        changed_rows = [observation if row['id'] == coupon['id'] else row for row in rows]
        errors, _ = assess(coupons, changed_rows, expected)
        name = 'sheet_resistance_plus_10_percent'+('' if layer == 'metal1' else '_'+layer)
        controls[name] = dict(
            detected=stale_rejected and math.isclose(changed/base['measured'], 1.10, rel_tol=1e-9)
                     and coupon['id']+': recorded measurement changed' in errors,
            baseline=base['measured'], measured=changed, stale_table_rejected=stale_rejected,
            observation=observation)
    coupon = by_id['wire_metal1']
    base = next(row for row in rows if row['id'] == coupon['id'])
    # Removing one body square cancels the known end-port error. The unchanged
    # analytic coupon becomes PASS, which the expected-outcome check must reject.
    shortened = deepcopy(coupon)
    shortened['geometry']['length_nm'] -= shortened['geometry']['width_nm']
    geometry = ex.coupon_geometry(shortened, tech)
    path = out/'one_square_removed.gds'
    ex.write_gds(geometry, path, tech)
    changed, _ = measure(coupon, geometry, ex.read_gds(path, tech), tech, stack)
    changed_row = {**base, 'measured': changed, **compare_coupon(coupon, changed, 'ohm')}
    controls['one_square_removed'] = dict(detected=base['verdict'] == 'FAIL' and changed_row['verdict'] == 'PASS',
                                        observation=changed_row)
    coupon = by_id['chain_via1']
    geometry, regions = geometries[coupon['id']]
    broken = {**regions, 'via1': regions['via1'] - pya.Region(ex.polygon(geometry['layers']['via1'][10], tech))}
    try:
        measure(coupon, geometry, broken, tech, stack)
    except ex.OpenCircuit:
        controls['removed_via_cut'] = dict(detected=True)
    else:
        controls['removed_via_cut'] = dict(detected=False)
    coupon = by_id['area_metal2_metal4']
    geometry, regions = geometries[coupon['id']]
    length, width = (coupon['geometry'][key] for key in ('length_nm', 'width_nm'))
    shielded = {**regions, 'metal3': pya.Region(ex.polygon([0, 0, length/2, width], tech))}
    original, _ = measure(coupon, geometry, regions, tech, stack)
    changed, _ = measure(coupon, geometry, shielded, tech, stack)
    controls['half_overlap_shield'] = dict(detected=math.isclose(changed/original, .5, rel_tol=.005)
        and compare_coupon(coupon, changed, 'F')['verdict'] == 'FAIL', measured=changed)
    return rows, controls


def writer_check(name, out, extended):
    design = layouts.load(name)
    destination = out/(name+'.area-only.spice')
    audit = writer.write(design, out/(name+'.gds'), destination, area_only=True)
    text = destination.read_text()
    writer.write(design, out/(name+'.gds'), out/(name+'.repeat.spice'), area_only=True)
    assert destination.read_bytes() == (out/(name+'.repeat.spice')).read_bytes()
    actual, ignored = netlist_ref.parse(shorted(text, design['nets']), netlist.circuit_name(name))
    expected, _ = netlist_ref.parse(netlist.render(design), netlist.circuit_name(name))
    assert not ignored and actual == expected, 'Device connections changed after shorting parasitics'
    terminals = [p for p in audit['ports'] if not p.key.startswith('pin.')]
    assert len(terminals) == 4*len(design['devices'])
    ports_by_net = {}
    for port in audit['ports']:
        ports_by_net.setdefault(port.net, []).append(port)
    measurements_by_net = {net: native_port_measurement(audit['nets'][net], ports, audit['tech'])
                           for net, ports in ports_by_net.items()}

    def measure_pair(first, second):
        native = measurements_by_net[first.net](first.key, second.key)
        written = resistance(text, audit['aliases'][first.key], audit['aliases'][second.key])
        assert math.isfinite(native) and native >= 0
        assert math.isclose(written, native, rel_tol=1e-9, abs_tol=0), (
            f'{name} {first.key} to {second.key}: {written:.17g} differs from {native:.17g}')
        return dict(terminal=second.key, native_ohm=native, written_ohm=written)

    pins = {p.net: p for p in audit['ports'] if p.key.startswith('pin.')}
    measurements = [measure_pair(pins[port.net], port) for port in terminals]
    pairs = [dict(measure_pair(first, second), source=first.key)
             for first, second in combinations(terminals, 2) if first.net == second.net]
    tech = audit['tech']
    _, stack = ex.load_inputs()
    layers = sorted((n for n, v in tech['layers'].items() if v['type'] == 'conductor'),
                    key=lambda n: tech['layers'][n]['id'])
    caps, empty = [], pya.Region()
    for a in sorted(design['nets']):
        for b in sorted(design['nets']):
            if a == b:
                continue
            for i, lower in enumerate(layers):
                for j in range(i+1, len(layers)):
                    upper = layers[j]
                    overlap = audit['nets'][a].get(lower, empty) & audit['nets'][b].get(upper, empty)
                    shield = pya.Region()
                    for geo in audit['nets'].values():
                        for middle in layers[i+1:j]:
                            shield |= geo.get(middle, empty)
                    area_um2 = (overlap-shield).area() * (tech['dbu_nm']/1000)**2
                    value = area_um2 * ex.plate_coefficient(stack, lower, upper, tech)['f_per_um2']
                    if value > 0:
                        caps.append((a, b, value))
    check_capacitors(text, caps)
    assert elements(text, 'R')
    new_text=(out/(name+'.spice')).read_text()
    # The area oracle above remains unchanged; live field comparisons qualify
    # new geometry independently, and this checks serialization/net endpoints.
    check_capacitors(new_text,[(r['a'],r['b'],r['farads']) for r in extended['caps']])
    assert elements(new_text,'R')==elements(text,'R')
    return dict(name=name, terminal_resistances=measurements, terminal_pair_resistances=pairs,
                resistors=len(elements(text, 'R')), area_capacitors=len(caps),
                capacitors=len(extended['caps']),field=extended['capacitance_report']), audit


def writer_controls(out, baseline):
    controls = {}
    design = layouts.load('inv')
    def reject(label, mutate):
        layout = pya.Layout()
        layout.read(str(out/'inv.gds'))
        mutate(layout)
        path, destination = out/(label+'.gds'), out/(label+'.spice')
        layout.write(str(path))
        try:
            writer.write(design, path, destination)
        except ValueError:
            return dict(detected=not destination.exists())
        return dict(detected=False)
    def remove_cut(layout):
        port = next(p for p in baseline['ports'] if p.key == 'MP.D')
        shapes = layout.top_cell().shapes(layout.layer(*baseline['tech']['layers']['via1']['gds']))
        candidates = [s for s in shapes.each() if s.is_box()
                      and not (pya.Region(s.box) & baseline['nets']['OUT']['via1']).is_empty()]
        min(candidates, key=lambda s: abs(s.box.center().x-(port.rect[0]+port.rect[2])/2)).delete()
    def remove_label(layout):
        layer = next(k for k, v in writer.layer_mapping().items() if v == ('metal2', 'label'))
        for shape in layout.top_cell().shapes(layout.layer(*layer)).each():
            if shape.is_text() and shape.text.string == 'OUT':
                shape.delete()
                return
        raise ValueError('Missing control label')
    def unknown(layout):
        assert (999, 0) not in writer.layer_mapping()
        layout.top_cell().shapes(layout.layer(999, 0)).insert(pya.Box(0, 0, 200, 200))
    for label, mutate in [('writer_removed_cut', remove_cut), ('writer_missing_label', remove_label),
                           ('writer_unknown_layer', unknown)]:
        controls[label] = reject(label, mutate)
    table, _ = ex.load_inputs()
    altered = deepcopy(table)
    next(r for r in altered['rows'] if r['layer'] == 'metal2')['sheet_res_ohm_sq']['value'] *= 2
    destination = out/'writer_changed_sheet.spice'
    changed = writer.write(design, out/'inv.gds', destination, tech=ex.technology(altered), area_only=True)
    def pair(text, audit):
        return resistance(text, audit['aliases']['pin.OUT'], audit['aliases']['MP.D'])
    ratio = pair(destination.read_text(), changed)/pair((out/'inv.spice').read_text(), baseline)
    controls['writer_sheet_resistance'] = dict(detected=1 < ratio <= 2, ratio=ratio)
    return controls


def run(output, section_store=None):
    out = Path(output)
    section_store = section_store or out/'sections'
    result = dict(application=ex.application_version(pya.Application.instance().version()))
    result['native_regressions'] = native_checks(ex.technology(), out)
    result['coupons'], result['negative_controls'] = coupon_checks(out)
    # Persist coupon results even if an independent writer check raises.
    (out/'native.json').write_text(json.dumps(result, indent=2, allow_nan=False)+'\n')
    circuits, audits = [], {}
    extended = writer.write_many([(layouts.load(name), out/(name+'.gds'), out/(name+'.spice'))
                                  for name in netlist.NAMES], section_store=section_store, audit_sections=True)
    for name, audit in zip(netlist.NAMES, extended):
        row, audits[name] = writer_check(name, out, audit)
        circuits.append(row)
    from checks.common import job_budget
    keys = [audit['capacitance_report'].pop('section_keys') for audit in extended]
    result['section_store_repeatability'] = repeat_sections(out, job_budget(), section_store, keys)
    result['circuits'] = circuits
    result['negative_controls'].update(writer_controls(out, audits['inv']))
    (out/'native.json').write_text(json.dumps(result, indent=2, allow_nan=False)+'\n')


def repeat_sections(folder, jobs, shared, layout_keys):
    """Compare all extended examples cold and warm at the allocated process counts."""
    import hashlib
    import os
    from unittest.mock import patch
    from tempfile import TemporaryDirectory
    from shutil import copyfile
    from checks.pex.qualification import canonical

    folder = Path(folder)
    rows, skipped, faults = [], [], []
    # The first six inverter matrices in geometry order each affect a written
    # capacitor, as exercised by the separate perturbations below. Key digests
    # also include source identities, so their sort order cannot pick this set.
    cold = layout_keys[0][:6]
    seed = set().union(*layout_keys).difference(cold)

    def compare(batch):
        return [gds.stem for _, gds, output in batch
                if output.read_bytes() != gds.with_suffix('.spice').read_bytes()]

    for processes in (1, 2, 6):
        if processes > jobs:
            skipped.append(dict(jobs=processes, reason='exceeds the allocated process budget'))
            continue
        with TemporaryDirectory(prefix=f'sections-{processes}-', dir=folder) as directory, \
                patch.dict(os.environ, ZPDK45_JOBS=str(processes)):
            store = Path(directory)
            for key in seed:
                name = key + '.json'
                copyfile(Path(shared)/name, store/name)
            for state in ('cold', 'warm'):
                batch = [(layouts.load(name), folder/(name+'.gds'),
                          folder/f'{name}-{processes}-{state}.spice') for name in netlist.NAMES]
                audits = writer.write_many(batch, section_store=store)
                solves = sum(a['capacitance_report']['section_solves'] for a in audits)
                different = compare(batch)
                rows.append(dict(jobs=processes, state=state, section_solves=solves,
                                 identical_bytes=not different, different_netlists=different))
            if processes == 1:
                design, gds, _ = batch[0]
                for index, key in enumerate(cold):
                    entry = store/(key+'.json')
                    staging = entry.with_suffix('.fault')
                    original = entry.read_bytes()
                    data = json.loads(original)['matrix']
                    delta = 1e-10
                    data[1] = [[value * (1 + delta) for value in row] for row in data[1]]
                    staging.write_bytes(canonical(dict(key=key, matrix=data,
                        sha256=hashlib.sha256(canonical([key, data])).hexdigest())))
                    staging.replace(entry)
                    mutated = [(design, gds, folder/f'{gds.stem}-section-fault-{index}.spice')]
                    audit, = writer.write_many(mutated, section_store=store)
                    faults.append(dict(key=key, relative_change=delta,
                                       section_solves=audit['capacitance_report']['section_solves'],
                                       different_netlists=compare(mutated)))
                    staging.write_bytes(original)
                    staging.replace(entry)
    return dict(process_budget=jobs, rows=rows, skipped=skipped,
                cold_keys=cold, fault_controls=faults)
