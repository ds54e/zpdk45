#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check four-terminal wire and via resistance on saved Kelvin coupons."""
import sys
sys.dont_write_bytecode = True
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

ROOT = Path(__file__).resolve().parents[2]

from dataclasses import dataclass, replace
from itertools import combinations
import json
import math
import os
import subprocess
from tempfile import mkdtemp

from checks.common import command, main, write_json
from checks.drc import runtime as drc
from checks.pex import netlist_oracle
from generators.klayout import generate
from generators.klayout.manifest import executable
from generators.pcells.tapvia import Inputs
from generators.pex import corners, extract, layout_rc, spice_writer

METALS = ('metal1', 'metal2', 'metal3', 'metal4')
VIAS = ('via1', 'via2', 'via3')
CORNERS = ('low', 'typ', 'high')
PINS = ('FORCE_P', 'FORCE_N', 'SENSE_P', 'SENSE_N')
FORCE_CURRENT_A = 100e-6
RELATIVE_TOLERANCE = .02
VIA_RELATIVE_TOLERANCE = .02


@dataclass(frozen=True)
class Coupon:
    name: str
    layers: dict  # Layer to drawing rectangles in integer DBU.
    anchors: dict  # Port name to (layer, rectangle) in integer DBU.
    spans: tuple  # (layer, length between sense/via centres, wire width), all in DBU.

    def geometry(self, inputs):
        def nm(rect):
            return [float(coord * inputs.dbu_nm) for coord in rect]

        return dict(layers={layer: [nm(rect) for rect in rects] for layer, rects in self.layers.items()},
                    ports=[(layer, nm(rect)) for layer, rect in self.anchors.values()])


def bar(left, right, width):
    half = width // 2
    return left, -half, right, half


def sense(x, width, tap, grid):
    y = width // 2
    left, right = x - tap // 2, x + tap // 2
    return (left, y, right, y + 2 * tap), (left, y + tap - grid, right, y + tap + grid)


def terminals(layers, inputs, first, last, start, stop, width):
    """Extend the end bars to the force ports and add the two open-ended taps."""
    grid = int(inputs.grid)
    end = 4 * width
    anchors = {}
    for polarity, layer, x, direction in (('P', first, start, -1), ('N', last, stop, 1)):
        force_x = x + direction * end
        anchors['FORCE_' + polarity] = (layer, bar(force_x - grid, force_x + grid, width))
        tap, anchor = sense(x, width, int(inputs.value('width', layer)), grid)
        layers[layer].append(tap)
        anchors['SENSE_' + polarity] = (layer, anchor)
    return {name: anchors[name] for name in PINS}


def straight(inputs, layer, *, length_factor=1, width_factor=1):
    base_width = 2 * int(inputs.value('width', layer))
    width = width_factor * base_width
    length = length_factor * 100 * base_width
    reach = 4 * width + int(inputs.grid)
    layers = {layer: [bar(-reach, length + reach, width)]}
    anchors = terminals(layers, inputs, layer, layer, 0, length, width)
    return Coupon(layer, layers, anchors, ((layer, length, width),))


def via_chain(inputs):
    grid = int(inputs.grid)
    cuts = [int(inputs.value('cut_size', via)) for via in VIAS]
    enclosures = [max(inputs.value('enclosure_two_opposite_sides', layer, via)
                      for layer in (lower, upper))
                  for lower, via, upper in zip(METALS[:-1], VIAS, METALS[1:])]
    minimum = max(*(inputs.value('width', layer) for layer in METALS),
                  *(size + 2 * margin for size, margin in zip(cuts, enclosures)))
    # Full enclosure and even-grid widths keep cut, wire and tap centres aligned.
    width = math.ceil(minimum / (2 * grid)) * 2 * grid
    length = 50 * width
    stop = len(METALS) * length
    reach = 4 * width + grid
    landings = [size // 2 + int(margin) + grid for size, margin in zip(cuts, enclosures)]
    limits = [reach, *landings, reach]
    layers = {layer: [bar(i * length - limits[i], (i + 1) * length + limits[i + 1], width)]
              for i, layer in enumerate(METALS)}
    for i, (via, size) in enumerate(zip(VIAS, cuts), 1):
        x = i * length
        layers[via] = [bar(x - size // 2, x + size // 2, size)]
    anchors = terminals(layers, inputs, METALS[0], METALS[-1], 0, stop, width)
    return Coupon('via_chain', layers, anchors, tuple((layer, length, width) for layer in METALS))


def analytical_parts(coupon, rows, corner):
    """Return (wire_ohm, via_ohm, access_ohm) from rules and corner multipliers."""
    sheet_factor = float(corner.metal_sheet_r_multiplier)
    via_factor = float(corner.via_r_per_cut_multiplier)
    wire = math.fsum(rows[layer]['sheet_res_ohm_sq']['value'] * length / width
                     for layer, length, width in coupon.spans) * sheet_factor
    cuts = math.fsum(rows[via]['res_per_cut_ohm']['value'] * len(coupon.layers.get(via, ()))
                     for via in VIAS) * via_factor
    access = math.fsum(4 * rows[coupon.anchors[pin][0]]['sheet_res_ohm_sq']['value']
                       for pin in PINS[:2]) * sheet_factor
    return wire, cuts, access


def analytical(coupon, rows, corner):
    """Sum wire squares and per-cut rules independently of mesh resistivity."""
    wire, cuts, _ = analytical_parts(coupon, rows, corner)
    return wire + cuts


def write_schematic(coupon, rows, typical, path):
    access = [4 * rows[coupon.anchors[pin][0]]['sheet_res_ohm_sq']['value'] for pin in PINS[:2]]
    path.write_text('\n'.join(('* Ideal Kelvin reference at the typical corner',
                               f'.SUBCKT PEX {" ".join(PINS)}',
                               f'RACCESSP FORCE_P SENSE_P {access[0]:.17g}',
                               f'RSENSE SENSE_P SENSE_N {analytical(coupon, rows, typical):.17g}',
                               f'RACCESSN SENSE_N FORCE_N {access[1]:.17g}', '.ENDS PEX', '')))


def coupon_technology(tech, corner):
    scaled = layout_rc.scaled_technology(tech, corner)
    layers = scaled['layers']
    # The saved-layout MOS flow scales metal1–metal3 and via1–via2.
    for name, factor in (('metal4', corner.metal_sheet_r_multiplier), ('via3', corner.via_r_per_cut_multiplier)):
        if name not in layers:
            row = tech['layers'][name]
            layers[name] = {**row, 'resistance': row['resistance'] * float(factor)}
    return {**scaled, 'layers': {name: layers[name] for name in (*METALS, *VIAS)}}


def round_trip(coupon, inputs, tech, gds):
    import pya

    geometry = coupon.geometry(inputs)
    extract.write_gds(geometry, gds, tech)
    # Suppress the writer's timestamps so the same geometry gives identical GDS bytes.
    layout = pya.Layout()
    layout.read(str(gds))
    options = pya.SaveLayoutOptions()
    options.gds2_write_timestamps = False
    layout.write(str(gds), options)
    saved = extract.read_gds(gds, tech)
    drawn = extract.regions(geometry, tech)
    if saved.keys() != drawn.keys() or any(not (saved[layer] ^ drawn[layer]).is_empty() for layer in drawn):
        raise AssertionError(f'{coupon.name}: GDS round-trip changed the geometry')
    write_json(gds.with_suffix('.ports.json'), dict(dbu_nm=tech['dbu_nm'], anchors=coupon.anchors))
    return saved


def extracted_deck(geo, coupon, tech, *, collapsed=False):
    import pya

    unique = {}
    anchors = {}
    for name in PINS:
        layer, rect = coupon.anchors[name]
        port = unique.setdefault((layer, rect), spice_writer.Port(name, name, layer, rect))
        anchors[name] = port.key
    ports = list(unique.values())
    if not collapsed:
        for a, b in combinations(ports, 2):
            if a.layer == b.layer and (pya.Box(*a.rect) & pya.Box(*b.rect)).area() > 0:
                raise AssertionError(f'{coupon.name}: overlapping anchors {a.key} and {b.key}')
        if len(ports) != len(PINS):
            raise AssertionError(f'{coupon.name}: coincident anchors')

    edges, nodes = spice_writer.native_network(geo, ports, tech)
    if len(set(nodes.values())) != len(ports):
        raise AssertionError(f'{coupon.name}: native extraction shorted distinct anchors')
    names = {node: name for name, node in nodes.items()}
    for a, b, _ in edges:
        names.setdefault(a, f'n{a}')
        names.setdefault(b, f'n{b}')
    resistors = '\n'.join(f'R{i} {names[a]} {names[b]} {value:.17g}' for i, (a, b, value) in enumerate(edges))
    pairwise = {}
    for a, b in combinations(nodes, 2):
        value = netlist_oracle.resistance(resistors, a, b)
        if not math.isfinite(value) or value <= 0:
            raise AssertionError(f'{coupon.name}: {a} to {b} requires finite positive resistance')
        pairwise[f'{a}-{b}'] = value
    aliases = [f'Vtap{i} {name} {anchor} 0' for i, (name, anchor) in enumerate(anchors.items()) if name != anchor]
    deck = '\n'.join(('* Native Kelvin resistive mesh', f'.subckt PEX {" ".join(PINS)}',
                      resistors, *aliases, '.ends PEX', ''))
    return deck, pairwise


def native_run(work, kit):
    """Write, reload and extract each coupon in the pinned KLayout application."""
    import pya

    version = extract.application_version(pya.Application.instance().version())
    inputs = Inputs(kit)
    table = json.loads((kit/'libs.tech/pex/rules.json').read_text())
    rows = {row['layer']: row for row in table['rows']}
    nominal = extract.technology(table)
    selected = {name: layout_rc.selected_corner(kit, name) for name in CORNERS}
    technology = {name: coupon_technology(nominal, corner) for name, corner in selected.items()}
    bars = [straight(inputs, layer) for layer in METALS]
    chain = via_chain(inputs)
    length = replace(straight(inputs, METALS[0], length_factor=2), name='double_length')
    width = replace(straight(inputs, METALS[0], width_factor=2), name='double_width')
    base = bars[0]
    collapse = replace(base, name='collapsed_sense', anchors={
        **base.anchors, 'SENSE_P': base.anchors['FORCE_P'], 'SENSE_N': base.anchors['FORCE_N']})
    missing = replace(chain, name='missing_via', layers={k: v for k, v in chain.layers.items() if k != 'via2'})

    coupons = {}
    for coupon in (*bars, chain, length, width, collapse, missing):
        geo = round_trip(coupon, inputs, nominal, work/f'{coupon.name}.gds')
        if coupon is missing:
            try:
                extracted_deck(geo, coupon, technology['typ'])
            except extract.OpenCircuit as exc:
                refusal = str(exc)
            else:
                raise AssertionError('missing via2 did not open the native network')
            continue
        write_schematic(coupon, rows, selected['typ'], work/f'{coupon.name}.cdl')
        measurements = {}
        selectors = CORNERS if coupon in (*bars, chain) else ('typ',)
        for selector in selectors:
            deck, pairs = extracted_deck(geo, coupon, technology[selector], collapsed=coupon is collapse)
            name = f'{coupon.name}-{selector}.spice'
            (work/name).write_text(deck)
            wire, via, access = analytical_parts(coupon, rows, selected[selector])
            measurements[selector] = dict(deck=name, pairwise_ohm=pairs,
                                          wire_analytic_ohm=wire, via_analytic_ohm=via,
                                          access_analytic_ohm=access, analytic_ohm=wire + via)
        coupons[coupon.name] = measurements
        if coupon is chain:
            low = technology['low']
            unscaled = {**low, 'layers': {**low['layers'], 'via1': nominal['layers']['via1']}}
            deck, pairs = extracted_deck(geo, coupon, unscaled)
            name = 'unscaled_via1_low.spice'
            (work/name).write_text(deck)
            coupons['unscaled_via1_low'] = {'low': dict(measurements['low'], deck=name, pairwise_ohm=pairs)}
    write_json(work/'native.json', dict(klayout=version, coupons=coupons, missing_via=refusal))


def simulate(executable_ngspice, work, deck):
    from checks.examples.conditions import probe

    circuit = deck.with_suffix('.cir')
    data = deck.with_suffix('.dat')
    circuit.write_text('\n'.join(('* Kelvin DC operating point', f'.include "{deck.name}"',
                                  f'Iforce 0 force_p DC {FORCE_CURRENT_A:g}',
                                  'Xcoupon force_p 0 sense_p sense_n PEX',
                                  f'.temp {corners.REFERENCE_TEMPERATURE_C}', '.control',
                                  'op', 'set numdgt=17', 'set wr_singlescale', 'set wr_vecnames',
                                  'let force_p_v = v(force_p)', 'setscale force_p_v',
                                  f'wrdata {data.name} v(sense_p) v(sense_n)',
                                  'quit', '.endc', '.end', '')))
    result = subprocess.run([executable_ngspice, '-n', '-Dno_spinit', '-b', circuit.name], cwd=work,
                            env={**os.environ, 'OMP_THREAD_LIMIT': '1', 'OMP_NUM_THREADS': '1', 'LC_ALL': 'C'},
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    log = result.stdout + '\n' + result.stderr
    deck.with_suffix('.log').write_text(log)
    probe.require_success(result.returncode, log)
    force_p, sense_p, sense_n = probe.read_operating_point(
        data.read_text(), ('force_p_v', 'v(sense_p)', 'v(sense_n)'))
    r4 = (sense_p - sense_n) / FORCE_CURRENT_A
    r2 = force_p / FORCE_CURRENT_A
    return dict(r_4t_ohm=r4, r_2t_ohm=r2, r_end_access_ohm=r2 - r4)


def compare(actual, expected, label, tolerance=RELATIVE_TOLERANCE):
    if not math.isclose(actual, expected, rel_tol=0, abs_tol=tolerance * abs(expected)):
        raise AssertionError(f'{label}: got {actual:.12g}, expected {expected:.12g} within {tolerance:.1%}')


def require_kelvin(row, label):
    if not math.isfinite(row['r_2t_ohm']) or not row['r_2t_ohm'] > row['r_4t_ohm'] > 0:
        raise AssertionError(f'{label}: requires R_2t > R_4t > 0')
    compare(row['r_4t_ohm'], row['analytic_ohm'], label, RELATIVE_TOLERANCE)
    compare(row['r_end_access_ohm'], row['access_analytic_ohm'], f'{label} end access', RELATIVE_TOLERANCE)
    if row['via_analytic_ohm'] > 0:
        measured_via = row['r_4t_ohm'] - row['wire_analytic_ohm']
        if 'measured_via_ohm' in row and not math.isclose(
                row['measured_via_ohm'], measured_via, rel_tol=0, abs_tol=1e-12):
            raise AssertionError(f'{label} via residual: reported value disagrees with R_4t - wire')
        if not math.isfinite(measured_via) or measured_via <= 0:
            raise AssertionError(f'{label} via residual: requires R_4t - wire > 0')
        compare(measured_via, row['via_analytic_ohm'], f'{label} via residual', VIA_RELATIVE_TOLERANCE)


def require_monotonic(rows, label):
    low, typ, high = (rows[selector]['r_4t_ohm'] for selector in CORNERS)
    if not low < typ < high:
        raise AssertionError(f'{label}: requires low < typ < high')
    low, typ, high = (rows[selector]['r_end_access_ohm'] for selector in CORNERS)
    if not low < typ < high:
        raise AssertionError(f'{label} end access: requires low < typ < high')
    if rows['typ']['via_analytic_ohm'] > 0:
        low, typ, high = (rows[selector]['r_4t_ohm'] - rows[selector]['wire_analytic_ohm'] for selector in CORNERS)
        if not low < typ < high:
            raise AssertionError(f'{label} via residual: requires low < typ < high')


def controls(coupons, refusal):
    base = coupons['metal1']['typ']
    length, width, collapsed = (coupons[name]['typ'] for name in ('double_length', 'double_width', 'collapsed_sense'))
    require_kelvin(length, 'double length')
    require_kelvin(width, 'double width')
    compare(length['r_4t_ohm'], 2 * base['r_4t_ohm'], 'double-length sense resistance')
    compare(length['r_end_access_ohm'], base['r_end_access_ohm'], 'double-length access resistance', 1e-9)
    compare(width['r_4t_ohm'], base['r_4t_ohm'] / 2, 'double-width sense resistance')
    if not collapsed['r_2t_ohm'] == collapsed['r_4t_ohm'] > 0:
        raise AssertionError('collapsed sense ports must measure the positive two-terminal resistance')
    compare(collapsed['r_2t_ohm'], base['r_2t_ohm'], 'collapsed-sense force resistance', 1e-9)
    try:
        require_kelvin(collapsed, 'collapsed sense')
    except AssertionError as exc:
        collapsed['refusal'] = str(exc)
    else:
        raise AssertionError('the Kelvin check accepted collapsed sense ports')
    unscaled = coupons['unscaled_via1_low']['low']
    compare(unscaled['r_4t_ohm'], unscaled['analytic_ohm'], 'unscaled via1 total check', RELATIVE_TOLERANCE)
    try:
        require_kelvin(unscaled, 'unscaled via1 low')
    except AssertionError as exc:
        if 'via residual' not in str(exc):
            raise
        unscaled['refusal'] = str(exc)
    else:
        raise AssertionError('the Kelvin check accepted an unscaled via1 at low')
    return dict(double_length=length, double_width=width, collapsed_sense=collapsed,
                missing_via={'refusal': refusal}, unscaled_via1_low=unscaled)


def check_drc_report(report, deck, doc):
    from tools.zpdk45_drc import report_complete, report_counts

    report_complete(report, deck, doc)
    markers, warnings = report_counts(report, doc)
    errors = markers.keys() - warnings
    if errors:
        raise AssertionError(f'{report.stem}: DRC violations {sorted(errors)}')
    return dict(markers)


def run(work, kit=ROOT/'build/pdk'):
    from checks.examples.conditions import probe

    work = Path(mkdtemp(prefix='kelvin-', dir=work)).resolve()
    macro = work/'extract.py'
    macro.write_text(f'''from pathlib import Path
import sys
sys.dont_write_bytecode = True
sys.path.insert(0, {str(ROOT)!r})
from checks.pex.kelvin import native_run
native_run(Path({str(work)!r}), Path({str(kit.resolve())!r}))
''')
    command([executable('klayout'), '-b', '-r', macro], work/'extraction.log', timeout=60)
    native = json.loads((work/'native.json').read_text())

    deck = generate.generate(work)/'drc/zpdk45.drc'
    drc_warnings = {}
    doc = generate.load_tech()
    for gds in sorted(work.glob('*.gds')):
        report = gds.with_suffix('.lyrdb')
        drc.invoke(deck, gds, report)
        markers = check_drc_report(report, deck, doc)
        if markers:
            drc_warnings[gds.stem] = markers

    ngspice, version = probe.pinned_ngspice()
    coupons = native['coupons']
    for rows in coupons.values():
        for row in rows.values():
            row.update(simulate(ngspice, work, work/row.pop('deck')))
            if row['via_analytic_ohm'] > 0:
                row['measured_via_ohm'] = row['r_4t_ohm'] - row['wire_analytic_ohm']

    measured = {name: coupons[name] for name in (*METALS, 'via_chain')}
    for name, rows in measured.items():
        for selector, row in rows.items():
            require_kelvin(row, f'{name} {selector}')
        require_monotonic(rows, name)
    negative = controls(coupons, native['missing_via'])
    return dict(counts={'coupons': len(measured), 'corners': len(CORNERS),
                        'operating points': sum(map(len, measured.values())), 'negative controls': len(negative)},
                tool_versions={'klayout': native['klayout'], 'ngspice': version},
                measurements=measured, controls=negative, drc_warnings=drc_warnings)


if __name__ == '__main__':
    raise SystemExit(main('pex/kelvin', run))
