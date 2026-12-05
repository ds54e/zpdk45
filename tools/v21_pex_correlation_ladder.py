#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare live wire coupons and verify the shipped hierarchical RC boundaries."""
import argparse
import ast
from collections import Counter
from hashlib import sha256
from inspect import getsource
from itertools import product
import json
import math
import os
from pathlib import Path
import sys
import tempfile
from textwrap import dedent

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

from generators.digital.rcx import geometry, routed, spef
from generators.pex import closed_form, corners, layout_ports
from generators.pex.rules import load_stack, number, positive, validate_stack


ROOT = Path(__file__).resolve().parents[1]
METALS = tuple(f'metal{n}' for n in range(1, 7))
VIAS = tuple(f'via{n}' for n in range(1, 6))
WIDTHS = (1, 2, 4)
SPACINGS = (1, 2, 5, None)
CORNERS = {'min': 'low', 'typ': 'typ', 'max': 'high'}
COMPONENTS = ('C_gnd', 'C_c', 'C_total')
RESOLUTION = 24
REFINED_RESOLUTION = 48
EXTENT = 32
MESH_LIMIT_PCT = 1.0

STD_RUN = 'generators/digital/liberty/run.py'
STD_CDL = 'generators/digital/stdcells/generate.py'
STD_WRITER = 'generators/digital/liberty/writer.py'
ROUTED = 'generators/digital/rcx/routed.py'
ROUTE_GEOMETRY = 'generators/digital/rcx/geometry.py'
SPEF = 'generators/digital/rcx/spef.py'
LAYOUT_RC = 'generators/pex/layout_rc.py'
LAYOUT_PORTS = 'generators/pex/layout_ports.py'
SPICE_WRITER = 'generators/pex/spice_writer.py'
SRAM_PIECES = 'generators/sram/timing/pieces.py'
SRAM_LOADS = 'generators/sram/core/loads.py'
SRAM_LAYOUT = 'generators/sram/core/layout.py'
SRAM_LIBERTY = 'generators/sram/timing/liberty.py'
SRAM_HANDOFF = 'checks/sram/core/check.py'
OWNERSHIP_SOURCES = (STD_RUN, STD_CDL, STD_WRITER, ROUTED, ROUTE_GEOMETRY, SPEF, LAYOUT_RC, LAYOUT_PORTS,
                     SPICE_WRITER, SRAM_PIECES, SRAM_LOADS, SRAM_LAYOUT, SRAM_LIBERTY, SRAM_HANDOFF, 'tech/layers.json')


def _geometry_ladder():
    stack = load_stack(ROOT / 'tech/stack.json')
    validate_stack(stack)
    rules = json.loads((ROOT / 'tech/rules.json').read_text())['rules']
    for n, layer in enumerate(METALS, 1):
        indices = [i for i, row in enumerate(stack['rows']) if row.get('layer') == layer]
        if len(indices) != 1 or indices[0] < 2:
            raise ValueError(f'{layer}: expected a conductor above a dielectric and a plane')
        wire, = indices
        plane, dielectric, conductor = stack['rows'][wire - 2:wire + 1]
        height = number(conductor['bottom_nm'], layer) - number(plane['top_nm'], plane['layer'])
        if height != number(dielectric['thickness_nm'], dielectric['name']):
            raise ValueError(f'{layer}: plane gap differs from dielectric thickness')
        minima = []
        for suffix, kind in ((1, 'width'), (2, 'space')):
            rule_id = f'METAL{n}.{suffix}'
            matches = [r for r in rules if r['id'] == rule_id]
            if len(matches) != 1 or (matches[0]['kind'], matches[0]['unit'], matches[0]['layers']) != (
                    kind, 'nm', [layer]):
                raise ValueError(f'{rule_id}: missing, duplicate or incompatible rule')
            minima.append(positive(matches[0]['value'], rule_id))
        minimum_width, minimum_spacing = minima
        for width, spacing in product(WIDTHS, SPACINGS):
            yield (layer, width, spacing), {
                'plane': plane['layer'], 'dielectric': dielectric['name'],
                'width_nm': width * minimum_width,
                'spacing_nm': None if spacing is None else spacing * minimum_spacing,
                'thickness_nm': number(conductor['thickness_nm'], layer),
                'height_nm': height, 'eps_r': number(dielectric['eps_r'], dielectric['name']),
            }


def _ff_per_um(ground, mutual, total):
    return dict(zip(COMPONENTS, (float(x) * 1e9 for x in (ground, mutual, total)), strict=True))


def _fvm_capacitance(section, resolution):
    from generators.pex.field_solver import wire_section

    solved = wire_section(section['width_nm'], section['thickness_nm'], section['height_nm'],
                          section['eps_r'], section['spacing_nm'], resolution=resolution, extent=EXTENT)
    wire = solved.terminals.index('wire0')
    ground = solved.terminals.index('ground')
    matrix = solved.matrix_F_per_m
    mutual = 0.0 if section['spacing_nm'] is None else -matrix[wire, solved.terminals.index('wire1')]
    return _ff_per_um(-matrix[wire, ground], mutual, matrix[wire, wire])


# Only these release geometries may refuse, and only on the indicated public validity check.
EXPECTED_REFUSALS = {
    (layer, width, spacing): ('pair_mutual', 'w_over_h' if width == 4 else 's_over_h')
    for layer, width, spacing in product(('metal1', 'metal4'), WIDTHS, SPACINGS[:-1])
    if width == 4 or spacing == 5
} | {(layer, width, 1): ('pair_total', 's_over_h') for layer, width in product(('metal5', 'metal6'), WIDTHS)}


def _closed_form_capacitance(key, section):
    width, thickness, height, spacing, eps_r = (
        section[name] for name in ('width_nm', 'thickness_nm', 'height_nm', 'spacing_nm', 'eps_r'))
    args = width, thickness, height
    expected = EXPECTED_REFUSALS.get(key)
    try:
        cap = (closed_form.single_wire(*args, eps_r) if spacing is None
               else closed_form.parallel_pair(*args, spacing, eps_r))
    except ValueError as exc:
        if expected is not None:
            expression, ratio = expected
            try:
                closed_form.validate_geometry(expression, *args, spacing)
            except ValueError as validity:
                if str(exc) == str(validity) and str(exc).startswith(f'{expression}.{ratio}: requires '):
                    return None, str(exc)
        raise ValueError(f'{key}: unexpected closed-form refusal: {exc}') from exc
    if expected is not None:
        raise ValueError(f'{key}: expected closed-form refusal was not raised')
    total, mutual = cap['total_F_per_m'], cap['lateral_F_per_m']
    return _ff_per_um(total - mutual, mutual, total), None


def _check_components(values, spacing):
    for name in COMPONENTS:
        value = values[name]
        if name == 'C_c' and spacing is None:
            if value != 0:
                raise ValueError('isolated coupling must be zero')
        else:
            positive(value, name)


def _scale_corners(values, scales, spacing):
    rows = {corner: {name: value * scale for name, value in values.items()}
            for corner, scale in scales.items()}
    for row in rows.values():
        _check_components(row, spacing)
    for name in COMPONENTS:
        low, typ, high = (row[name] for row in rows.values())
        if (name != 'C_c' or spacing is not None) and not low < typ < high:
            raise ValueError(f'{name}: capacitance corners must increase min < typ < max')
    return rows


def _check_sequences(rows, method, corner):
    def sequence(keys, component):
        caps = [rows[key]['corners'][corner][method] for key in keys]
        return None if any(cap is None for cap in caps) else [cap[component] for cap in caps]

    widths = spacings = 0
    for layer, spacing in product(METALS, SPACINGS):
        values = sequence(((layer, width, spacing) for width in WIDTHS), 'C_total')
        if values is not None:
            if not values[0] < values[1] < values[2]:
                raise ValueError(f'{method}/{corner}/{layer}/{spacing}: C_total must increase with width')
            widths += 1
    for layer, width in product(METALS, WIDTHS):
        values = sequence(((layer, width, spacing) for spacing in SPACINGS), 'C_c')
        if values is not None:
            if not values[0] > values[1] > values[2] > values[3] == 0:
                raise ValueError(f'{method}/{corner}/{layer}/{width}: C_c must decrease with spacing to zero')
            spacings += 1
    return {'width': widths, 'spacing': spacings,
            'incomplete_width': len(METALS) * len(SPACINGS) - widths,
            'incomplete_spacing': len(METALS) * len(WIDTHS) - spacings}


def _component_errors(key, corner, reference, closed, report_warn_pct, hard_fail_pct):
    errors = {}
    for name in COMPONENTS:
        if reference[name] == 0:  # Both isolated mutual terms were checked for exact zero.
            errors[name] = None
            continue
        signed = (closed[name] - reference[name]) / reference[name]
        absolute = abs(signed)
        if absolute * 100 > hard_fail_pct:
            raise ValueError(f'{key}/{corner}/{name}: error {signed * 100:+.6f}% exceeds {hard_fail_pct:g}%')
        errors[name] = {'signed_relative': signed, 'abs_relative': absolute, 'warn': absolute * 100 > report_warn_pct}
    return errors


def _summarize_errors(layer_rows, corner):
    errors = [row['corners'][corner]['relative_errors'] for row in layer_rows if row['status'] == 'compared']
    result = {}
    for name in COMPONENTS:
        samples = [terms[name] for terms in errors if terms[name] is not None]
        result[name] = {
            'comparisons': len(samples),
            'max_abs_pct': 100 * max(sample['abs_relative'] for sample in samples),
            'mean_signed_pct': 100 * math.fsum(sample['signed_relative'] for sample in samples) / len(samples),
            'warnings': sum(sample['warn'] for sample in samples),
        }
    return result


def _rung_counts(rows):
    counts = Counter(row['status'] for row in rows)
    return {status: counts[status] for status in ('compared', 'domain_refused')}


def _mesh_refinement(sections, reference):
    results = {}
    for layer in ('metal1', 'metal4'):
        key = (layer, 1, 1)
        fine = _fvm_capacitance(sections[key], REFINED_RESOLUTION)
        _check_components(fine, key[2])
        changes = {name: 100 * abs(reference[key][name] - fine[name]) / fine[name] for name in COMPONENTS}
        if max(changes.values()) > MESH_LIMIT_PCT:
            raise ValueError(f'{layer}: mesh refinement exceeds {MESH_LIMIT_PCT:g}%: {changes}')
        results[layer] = {'width_factor': 1, 'spacing_factor': 1, 'refined_fF_per_um': fine,
                          'change_pct': changes, 'max_change_pct': max(changes.values())}
    return results


def run_correlation_ladder(*, report_warn_pct=5.0, hard_fail_pct=15.0):
    """Solve each geometry at typical and use the shipped extraction corner factors."""
    if (any(type(limit) not in (int, float) or not math.isfinite(limit)
            for limit in (report_warn_pct, hard_fail_pct)) or not 0 <= report_warn_pct <= hard_fail_pct):
        raise ValueError('expected finite limits with 0 <= report_warn_pct <= hard_fail_pct')
    corner_path = ROOT / 'tech' / corners.FILENAME
    approved = corners.parse_corners(corner_path.read_bytes(), corner_path.relative_to(ROOT))
    scales = {label: float(approved[selector].interconnect_c_multiplier) for label, selector in CORNERS.items()}

    sections = dict(_geometry_ladder())
    reference = {key: _fvm_capacitance(section, RESOLUTION) for key, section in sections.items()}
    rows = {}
    for key, section in sections.items():
        layer, width, spacing = key
        calculated, diagnostic = _closed_form_capacitance(key, section)
        fvm = _scale_corners(reference[key], scales, spacing)
        cf = None if diagnostic is not None else _scale_corners(calculated, scales, spacing)
        rows[key] = dict(layer=layer, width_factor=width, spacing_factor=spacing, geometry=section,
                         status='domain_refused' if diagnostic is not None else 'compared', diagnostic=diagnostic,
                         corners={corner: {'fvm': fvm[corner], 'closed_form': None if cf is None else cf[corner],
                                           'relative_errors': None} for corner in CORNERS})

    sequences = {method: {corner: _check_sequences(rows, method, corner) for corner in CORNERS}
                 for method in ('fvm', 'closed_form')}
    for key, row in rows.items():
        if row['status'] == 'compared':
            for corner, values in row['corners'].items():
                values['relative_errors'] = _component_errors(
                    key, corner, values['fvm'], values['closed_form'], report_warn_pct, hard_fail_pct)

    mesh = _mesh_refinement(sections, reference)
    layers = {}
    for layer in METALS:
        rungs = [row for key, row in rows.items() if key[0] == layer]
        layers[layer] = {'rungs': rungs, 'counts': _rung_counts(rungs),
                         'error_envelopes': {corner: _summarize_errors(rungs, corner) for corner in CORNERS}}
    counts = _rung_counts(rows.values())
    return {
        'capacitance_unit': 'fF/um', 'corner_scales': scales, 'layers': layers, 'geometry_count': len(rows),
        'counts': counts, 'report_warn_pct': report_warn_pct, 'hard_fail_pct': hard_fail_pct,
        'reference_model': 'Homogeneous dielectric above the immediate lower conductor used as the ground plane.',
        'relative_error_convention': '(closed_form - fvm) / fvm; null for exact zero isolated coupling',
        'monotonicity': {'sequences': sequences, 'corners': {'fvm': len(rows), 'closed_form': counts['compared']}},
        'mesh_refinement': {'resolution': RESOLUTION, 'refined_resolution': REFINED_RESOLUTION,
                            'extent': EXTENT, 'limit_pct': MESH_LIMIT_PCT, 'layers': mesh},
    }


def _ownership_rows():
    rows = []

    def owned(scope, layer, physical_scope, terms, owner, module, exclusion):
        rows.append(dict(scope=scope, layer=layer, physical_scope=physical_scope, parasitics=list(terms),
                         status='owned', owner=owner, module=module, exclusion=exclusion))

    def gap(scope, layer, physical_scope, terms, reason, deferred_to):
        rows.append(dict(scope=scope, layer=layer, physical_scope=physical_scope, parasitics=list(terms),
                         status='unmodeled_gap', owner=None, reason=reason, deferred_to=deferred_to))

    wire_rc = ('wire_resistance', 'wire_capacitance')
    cut_rc = ('cut_resistance', 'cut_capacitance')
    junction = ('junction_capacitance',)
    pin_cap = ('input_pin_capacitance',)

    owned('cell_internal_diffusion', 'active', 'stdcell_master', junction, 'stdcell_liberty', STD_RUN,
          'Drawn junction geometry in transistor CDL. Standalone wire RC and external route RC are excluded.')
    for layer in ('poly', 'contact', 'metal1'):
        gap('cell_internal_poly_m1', layer, 'stdcell_master', cut_rc if layer == 'contact' else wire_rc,
            f'{STD_RUN} characterizes cdl(build(name)). {STD_CDL} emits transistor junction geometry '
            'with no extracted intra-cell poly, contact or metal1 wire RC.',
            'post-layout standard-cell characterization')

    for layer in (*METALS, *VIAS):
        is_metal = layer in METALS
        route_scope = 'inter_cell_routed_m1_m6' if is_metal else 'inter_cell_via1_via5'
        # Upper-layer signal routes are admitted only when routing around a macro.
        route_modes = ('Standard and macro signal/clock routes.' if layer in (*METALS[:3], *VIAS[:2])
                       else 'Macro signal/clock routes only.')
        owned(route_scope, layer, 'outside_master', wire_rc if is_metal else ('cut_resistance',),
              'digital_rcx_spef', ROUTED,
              f'{route_modes} Intra-master RC, Liberty pin capacitance, power/ground networks and '
              'one-terminal stubs are excluded. Pin landings attach to route nodes.')
        if not is_metal:
            gap('inter_cell_via_capacitance', layer, 'outside_master', ('cut_capacitance',),
                f'{ROUTED} uses conductor shapes for field capacitance. Via cuts contribute resistance only.',
                'future via capacitance extraction')

    owned('sram_cell_internal_diffusion', 'active', 'sram_master', junction, 'sram_liberty', SRAM_PIECES,
          'Drawn junctions are in the loaded transistor deck, outside wire capacitance. External route is excluded.')
    for layer in ('poly', 'contact', *METALS, *VIAS):
        wire = layer in ('poly', *METALS)
        terms = ('wire_resistance', 'wire_ground_capacitance') if wire else ('cut_resistance',)
        if layer in (*METALS[4:], *VIAS[3:]):
            gap('sram_cell_internal_wire', layer, 'sram_master',
                (*terms, 'wire_coupling_capacitance') if wire else terms,
                f'{SRAM_LOADS} native_loads admits poly, contact, metal1–metal4 and via1–via3.',
                'future SRAM routed-core characterization')
            continue
        limits = {
            'poly': 'The intrinsic channel plate stays with the transistor.',
            'contact': 'Only contacts touching poly contribute resistance. Contact capacitance is excluded.',
        }.get(layer, '' if wire else 'Via cuts contribute resistance only.')
        owned('sram_cell_internal_wire', layer, 'sram_master', terms, 'sram_liberty', SRAM_LOADS,
              'Resistance is extracted only on nets with multiple connection points. '
              'Supply nets are equipotential and external routes are excluded.'
              + (f' {limits}' if limits else ''))
        scope = 'sram_single_connection_point_wire' if wire else 'sram_single_connection_point_cut'
        gap(scope, layer, 'sram_master_single_connection_point', terms[:1],
            f'{SRAM_LOADS} native_loads emits no resistor for signal nets with one connection point, '
            'including bitcell storage nodes and nets internal to standard cells.',
            'future SRAM characterization of single-connection-point nets')
        if wire:
            gap('sram_inter_wire_coupling', layer, 'sram_master', ('wire_coupling_capacitance',),
                f'{SRAM_LOADS} uses isolated area and exposed perimeter for ground-only wire capacitance. '
                'The loaded deck connects each wire capacitor to VSS.',
                'future SRAM coupled-wire extraction')

    for layer in ('contact', *VIAS):
        gap('sram_via_capacitance', layer, 'sram_master', ('cut_capacitance',),
            f'{SRAM_LOADS} computes wire capacitance on poly and metal1–metal4 only. '
            'Contact and via cut capacitance is excluded.',
            'future SRAM cut capacitance extraction')

    for layer, physical_scope, owner, module in (
        ('metal1', 'stdcell_master', 'stdcell_liberty', STD_RUN),
        ('metal4', 'sram_master', 'sram_liberty', SRAM_PIECES),
    ):
        owned('pin_interface_cap', layer, physical_scope, pin_cap, owner, module,
              'Layer identifies the signal-pin landing. Liberty owns the characterized input load at the pin. '
              'Contributions included in that characterization are counted once through the Liberty view. '
              'Routed SPEF declares PIN_CAP NONE. External wire RC is separate from the pin load.')

    for layer in ('poly', 'contact', *METALS, *VIAS):
        terms = wire_rc if layer in ('poly', *METALS) else ('cut_resistance',)
        if layer in (*METALS[3:], *VIAS[2:]):
            gap('analog_macro_layout_rc', layer, 'flat_guarded_mos', terms,
                f'{LAYOUT_RC} uses {LAYOUT_PORTS}, whose flat mask contract admits metal1–metal3 and via1–via2.',
                'future multilayer flat-layout extraction')
        elif layer == 'contact':
            gap('analog_macro_layout_rc', layer, 'flat_guarded_mos', cut_rc,
                f'{LAYOUT_PORTS} accepts contact as a device mask. {LAYOUT_RC} limits cut R to via1–via2 '
                f'and {SPICE_WRITER} uses contacts to associate poly with named nets.',
                'future flat-layout terminal extraction')
        else:
            if layer == 'poly':
                terms = ('wire_capacitance',)
                gap('analog_macro_poly_resistance', layer, 'flat_guarded_mos', ('wire_resistance',),
                    f'{LAYOUT_RC} limits sheet resistance to {LAYOUT_PORTS}.METALS. '
                    f'{SPICE_WRITER} attaches poly for field capacitance.',
                    'future flat-layout terminal extraction')
            owned('analog_macro_layout_rc', layer, 'flat_guarded_mos', terms, 'analog_layout_rc', LAYOUT_RC,
                  'Flat guarded-MOS layouts only. Device capacitance stays with the guarded device model. '
                  'Poly enters field capacitance through verified contact connectivity.')
    for layer in VIAS:
        gap('analog_macro_via_capacitance', layer, 'flat_guarded_mos', ('cut_capacitance',),
            f'{LAYOUT_RC} uses conductor shapes for field capacitance. Via cuts have no capacitance.',
            'future via capacitance extraction')
    return rows


PARASITIC_OWNERSHIP = tuple(_ownership_rows())


def _checked_source(function, *expressions):
    """Check executable statements in a live imported function or method."""
    location = f'{function.__module__.replace(".", "/")}.py: {function.__qualname__}'
    try:
        source = ast.parse(dedent(getsource(function)))
    except (OSError, TypeError, SyntaxError) as exc:
        raise ValueError(f'{location}: cannot inspect ownership contract') from exc
    code = {ast.unparse(node) for node in ast.walk(source)}
    for expr in expressions:
        if ast.unparse(ast.parse(expr).body[0]) not in code:
            raise ValueError(f'{location}: changed ownership contract: {expr}')


def _check_routed_contract():
    standard = {*METALS[:3], *VIAS[:2]}
    macro = {*METALS, *VIAS}
    if (geometry.SIGNAL_LAYERS != standard or geometry.MACRO_SIGNAL_LAYERS & (macro | {'poly', 'contact'}) != macro
            or geometry.SUPPLY_LAYERS != standard | {'metal4', 'via3'}):
        raise ValueError(f'{ROUTE_GEOMETRY}: changed routed layer sets')
    _checked_source(geometry.route_regions,
                    'MACRO_SIGNAL_LAYERS if macro_route else SIGNAL_LAYERS',
                    'SUPPLY_LAYERS if net.kind == "pg" else signal_layers',
                    'list(net.masks)', 'mask_regions(records, db)')
    _checked_source(routed.get_geometry, 'geometry.route_regions(route, tech, db, macro_route=bool(macro))')
    _checked_source(routed._run, "'intra-master resistance, capacitance and unexposed shielding'",
                    "{n for n, net in inventory.nets.items() if net.kind != 'pg' and len(net.terminals) > 1}",
                    "spice_writer.region_request(regions, db.Region(), 0, tech, 'VSS', pdk, SECTION_LIMIT)",
                    'solve_resistance(pdk, corner.selector, work, {n: regions[n] for n in pins}, pins, vertices)',
                    'wire.assemble(inventory, resistance, request, field, corner, tech["dbu_nm"])',
                    'serialize(network, inventory, release=True)')
    terminal = (spef.Terminal('IN', 'I'), spef.Terminal('gate/A', 'I', 'INV_X1'))
    inventory = spef.Inventory('top', {'input': spef.LogicalNet('signal', terminal)})
    route = spef.RoutedNet('signal', nodes={1: spef.Point(0, 0, 'metal1'), 2: spef.Point(100, 0, 'metal1')},
                           landings={'IN': 1, 'gate/A': 2}, resistors=(spef.Resistor(1, 2, 10),),
                           ground=(spef.Ground(1, 1e-15),))
    network = spef.Network(spef.SCHEMA, 'top', 1000, spef.Provenance('synthetic', 'test', 'typ', 'fixture'),
                           {'input': route})
    pin_caps = [line for line in spef.serialize(network, inventory).splitlines() if line.startswith('*DESIGN_FLOW')]
    if pin_caps != ['*DESIGN_FLOW "PIN_CAP NONE"']:
        raise ValueError(f'{SPEF}: PIN_CAP NONE ownership contract changed')
    return geometry.MACRO_SIGNAL_LAYERS & macro


def _check_layout_contract():
    from generators.pcells.tapvia import Inputs
    from generators.pex import layout_rc, spice_writer

    metals, vias = METALS[:3], VIAS[:2]
    admitted = {*metals, *vias, 'poly', 'contact'}
    if set(layout_ports.METALS) != set(metals) or set(layout_ports.VIAS) != set(vias):
        raise ValueError(f'{LAYOUT_PORTS}: changed flat-layout wire/cut layer sets')
    inputs = Inputs(ROOT)
    for layer in (*METALS, *VIAS, 'poly', 'contact'):
        entry = inputs.layers[layer]
        mask = entry['gds_layer'], entry['purposes']['drawing']
        try:
            actual = layout_ports.decode_layer(inputs, *mask)
        except layout_ports.LayoutPortError:
            actual = None
        if actual != ((layer, 'drawing') if layer in admitted else None):
            raise ValueError(f'{LAYOUT_PORTS}: changed drawing mask admission for {layer}')
    flat_tech = {'layers': {layer: {'type': 'via' if layer in VIAS else 'conductor', 'resistance': 1}
                            for layer in (*METALS, *VIAS, 'poly', 'contact')}}
    nominal = corners.Corner('typ', 1, 1, 1, 1)
    resistance_layers = set(layout_rc.scaled_technology(flat_tech, nominal)['layers'])
    if resistance_layers != {*metals, *vias}:
        raise ValueError(f'{LAYOUT_RC}: changed flat-layout resistance boundary')
    _checked_source(layout_rc.run, 'layout_ports.read_layout_ports(*saved.values(), report=folder / "match.lvsdb", '
                    'root=kit, application=app, timeout=timeout)')
    _checked_source(layout_ports._read_gds, 'len(tops) != 1 or not tops[0].is_leaf()',
                    'decode_layer(inputs, info.layer, info.datatype)')
    _checked_source(layout_ports.parse_schematic, 'words[5].lower() not in guarded')
    _checked_source(layout_rc.write_layout_rc, "'guarded device models'",
                    'spice_writer.native_network(regions, ports[name], tech)',
                    'spice_writer.field_capacitances(nets, tech, bindings["substrate"], ROOT, rectangles, '
                    'job["section_limit"], job["section_store"])')
    _checked_source(spice_writer.read_layout, 'purpose == "drawing" and name in tech["layers"]')
    _checked_source(spice_writer.field_capacitances,
                    'field_request(nets, tech, substrate, root, rectangles, section_limit, wire_model)')
    _checked_source(spice_writer.field_request, 'field_geometry(nets, rectangles, tech, root)',
                    'region_request(nets, active, poly_count, tech, substrate, root, section_limit, wire_model)')
    _checked_source(spice_writer.field_geometry, 'region & regions["contact"]',
                    "connected[owners[0]].setdefault('poly', pya.Region()).insert(polygon)")
    _checked_source(spice_writer.region_request,
                    "if layer != 'poly' and tech['layers'][layer]['type'] != 'conductor': continue")
    return resistance_layers


def _check_liberty_contract():
    from generators.digital.liberty import config, run, writer
    from generators.digital.stdcells import generate

    _checked_source(run.Simulator.__init__,
                    "(directory / (name + '.cdl')).write_text(corner_cdl(cdl(build(name)), corner))")
    _checked_source(writer.emit, "('capacitance', 'rise_capacitance', 'fall_capacitance')")
    _checked_source(run.build, "i.rectangle('metal1', box)")
    for name in config.FINAL_CELLS:
        cell = run.build(name)
        lines = run.cdl(cell).splitlines()
        if run.cdl is not generate.cdl:
            lines.extend(generate.cdl(cell).splitlines())
        for line in lines:
            if line and not line.startswith(('*', '.subckt ', '.ends ')):
                if not line.startswith('M') or not {'AS', 'AD', 'PS', 'PD'} <= {
                    term.split('=')[0] for term in line.split() if '=' in term
                }:
                    raise ValueError(f'{STD_CDL}: {name} is no longer a transistor-only CDL with drawn junctions')


def _check_sram_contract():
    from checks.sram.core import check
    from generators.sram.core import layout, loads
    from generators.sram.timing import liberty, pieces

    _checked_source(check.run, 'loads.cap_coefficients(core)', "networks = extract_loads(work, 'nominal', request)",
                    'circuit.loaded(networks)',
                    "(work / 'loaded.spice').write_text(loaded)")
    _checked_source(pieces.qualified_inputs,
                    "(files['loaded.spice'], files['core.gds'], manifest_bytes, model, grid, tool)",
                    'Inputs(*args)', 'MemberInputs(*args, numbering=numbering)')
    _checked_source(layout.Core.finish_trunks, "self.labels[net] = ('metal4', x, low)",
                    '-self.pitch if net in self.contract.terminals else min(ys)')
    _checked_source(liberty._emit_pin, 'record.input_capacitance[pin]')
    sram_native = ('poly', 'contact', 'metal1', 'via1', 'metal2', 'via2', 'metal3', 'via3', 'metal4')
    _checked_source(loads.native_loads,
                    "{n: database.layer_by_name('conducting_poly' if n == 'poly' else n) for n in " +
                    repr(sram_native) + '}',
                    "geo['contact'].interacting(geo.get('poly', pya.Region()))",
                    "if net in ('VDD', 'VSS'): continue",
                    'if len(points) == 1: edges, ids = [], {net: 0}\n'
                    'else:\n'
                    '    try: edges, ids = native_network(geo, list(ports.values()), tech)\n'
                    '    except ValueError as exc: raise ValueError(f"{net}: {exc}") from exc',
                    'capacitance_tiles(geo[layer], active, layer, coeff, request["pitch"])',
                    'weights[key] += ff', 'caps[ids[key]] += value',
                    'result[net] = dict(edges=edges, ports={key: ids[key] for key in points}, '
                    'caps_ff=sorted(caps.items()))')
    wire_cap_layers = ('poly', *METALS[:4])
    _checked_source(loads.cap_coefficients,
                    f"zip({wire_cap_layers!r}, ('substrate', 'poly', 'metal1', 'metal2', 'metal3'))",
                    "coefficients(env, [width], **SETTINGS)['total'][0]")
    _checked_source(loads.capacitance_tiles, "region - active if layer == 'poly' else region",
                    'ff = area * coeff[0] + edge * coeff[1]')
    _checked_source(loads.Circuit.add_devices, 'diffusion(model, int(values["W"][:-1]), int(values["L"][:-1]))')
    circuit = loads.Circuit.__new__(loads.Circuit)
    circuit.master, circuit.terminals, circuit.cards = 'probe', ('first', 'second', 'VSS'), []
    circuit.points = {'first': {'first': ('metal1', 0, 0)},
                      'second': {'second': ('metal1', 0, 0), 'tap': ('metal1', 1, 0)}}
    networks = {'first': dict(ports={'first': 0}, edges=[], caps_ff=[(0, 1)]),
                'second': dict(ports={'second': 0, 'tap': 1}, edges=[(0, 1, 10)], caps_ff=[(1, 2)])}
    deck, _ = circuit.loaded(networks)
    wire_caps = [line.split()[1:] for line in deck.splitlines() if line[:1].lower() == 'c']
    if wire_caps != [['first', 'VSS', '1f'], ['rc1_1', 'VSS', '2f']]:
        raise ValueError(f'{SRAM_LOADS}: ground-only wire capacitance contract changed')
    wire_resistors = [line.split()[1:] for line in deck.splitlines() if line[:1].lower() == 'r']
    if wire_resistors != [['second', 'rc1_1', '10']]:
        raise ValueError(f'{SRAM_LOADS}: loaded wire resistance contract changed')
    return set(sram_native), set(wire_cap_layers)


def _live_ownership_contract():
    """Translate the verified extraction boundaries into mandatory matrix entries."""
    routed_layers = _check_routed_contract()
    flat_resistance = _check_layout_contract()
    _check_liberty_contract()
    sram_resistance, sram_cap = _check_sram_contract()
    metals, vias = set(METALS), set(VIAS)
    wire_layers = metals | {'poly'}
    cut_layers = vias | {'contact'}
    wire_rc = ('wire_resistance', 'wire_capacitance')
    cut_rc = ('cut_resistance', 'cut_capacitance')
    junction = ('junction_capacitance',)
    pin_cap = ('input_pin_capacitance',)
    sram_wire_rc = ('wire_resistance', 'wire_ground_capacitance')
    expected = {}

    def require(scope, physical, layers, terms, owner=None, module=None):
        for layer in layers:
            expected[scope, layer] = (physical, set(terms), owner, module)

    require('cell_internal_diffusion', 'stdcell_master', ('active',), junction, 'stdcell_liberty', STD_RUN)
    require('cell_internal_poly_m1', 'stdcell_master', ('poly', 'metal1'), wire_rc)
    require('cell_internal_poly_m1', 'stdcell_master', ('contact',), cut_rc)
    require('pin_interface_cap', 'stdcell_master', ('metal1',), pin_cap, 'stdcell_liberty', STD_RUN)
    require('pin_interface_cap', 'sram_master', ('metal4',), pin_cap, 'sram_liberty', SRAM_PIECES)

    require('inter_cell_routed_m1_m6', 'outside_master', routed_layers & metals, wire_rc, 'digital_rcx_spef', ROUTED)
    require('inter_cell_via1_via5', 'outside_master', routed_layers & vias, cut_rc[:1], 'digital_rcx_spef', ROUTED)
    require('inter_cell_via_capacitance', 'outside_master', vias, cut_rc[1:])

    require('sram_cell_internal_diffusion', 'sram_master', ('active',), junction, 'sram_liberty', SRAM_PIECES)
    require('sram_cell_internal_wire', 'sram_master', sram_resistance & sram_cap, sram_wire_rc,
            'sram_liberty', SRAM_LOADS)
    require('sram_cell_internal_wire', 'sram_master', sram_resistance & cut_layers, cut_rc[:1],
            'sram_liberty', SRAM_LOADS)
    require('sram_cell_internal_wire', 'sram_master', wire_layers - sram_resistance,
            (*sram_wire_rc, 'wire_coupling_capacitance'))
    require('sram_cell_internal_wire', 'sram_master', cut_layers - sram_resistance, cut_rc[:1])
    require('sram_single_connection_point_wire', 'sram_master_single_connection_point',
            sram_resistance & wire_layers, wire_rc[:1])
    require('sram_single_connection_point_cut', 'sram_master_single_connection_point',
            sram_resistance & cut_layers, cut_rc[:1])
    require('sram_inter_wire_coupling', 'sram_master', sram_cap, ('wire_coupling_capacitance',))
    require('sram_via_capacitance', 'sram_master', cut_layers - sram_cap, cut_rc[1:])

    require('analog_macro_layout_rc', 'flat_guarded_mos', flat_resistance & metals, wire_rc,
            'analog_layout_rc', LAYOUT_RC)
    require('analog_macro_layout_rc', 'flat_guarded_mos', flat_resistance & vias, cut_rc[:1],
            'analog_layout_rc', LAYOUT_RC)
    require('analog_macro_layout_rc', 'flat_guarded_mos', ('poly',), wire_rc[1:], 'analog_layout_rc', LAYOUT_RC)
    require('analog_macro_layout_rc', 'flat_guarded_mos', metals - flat_resistance, wire_rc)
    require('analog_macro_layout_rc', 'flat_guarded_mos', vias - flat_resistance, cut_rc[:1])
    require('analog_macro_layout_rc', 'flat_guarded_mos', ('contact',), cut_rc)
    require('analog_macro_poly_resistance', 'flat_guarded_mos', ('poly',), wire_rc[:1])
    require('analog_macro_via_capacitance', 'flat_guarded_mos', vias, cut_rc[1:])
    return expected


def verify_ownership_matrix(matrix=PARASITIC_OWNERSHIP):
    """Refuse duplicate physical claims, omitted entries and unsupported owners."""
    actual = {}
    claimed = {}
    for row in matrix:
        if not isinstance(row, dict):
            raise ValueError('ownership entry must be an object')
        scope, layer, physical = (row.get(field) for field in ('scope', 'layer', 'physical_scope'))
        terms = row.get('parasitics')
        if (not all(isinstance(value, str) and value for value in (scope, layer, physical))
                or not isinstance(terms, list) or not terms
                or not all(isinstance(term, str) and term for term in terms)):
            raise ValueError('ownership entry requires a scope, layer, physical scope and parasitics')
        key = scope, layer
        if key in actual:
            raise ValueError(f'double-counting or duplicate status for {key}')
        actual[key] = row
        if row.get('status') == 'owned':
            module = row.get('module')
            if not isinstance(module, str) or not module:
                raise ValueError(f'{key}: expected one owner module path')
            path = (ROOT / module).resolve()
            if Path(module).is_absolute() or not path.is_relative_to(ROOT) or not path.is_file():
                raise ValueError(f'{key}: missing owner module {module}')
            for term in terms:
                claim = physical, layer, term
                if claim in claimed:
                    raise ValueError(f'double-counting {claim} in {claimed[claim]} and {scope}')
                claimed[claim] = scope
    expected = _live_ownership_contract()
    if missing := expected.keys() - actual.keys():
        raise ValueError(f'missing required ownership entries: {sorted(missing)}')
    if extra := actual.keys() - expected.keys():
        raise ValueError(f'unrecognized ownership entries: {sorted(extra)}')
    for key, row in actual.items():
        physical, terms, owner, module = expected[key]
        status = 'owned' if owner else 'unmodeled_gap'
        notes = ('exclusion',) if owner else ('reason', 'deferred_to')
        fields = {'scope', 'layer', 'physical_scope', 'parasitics', 'status', 'owner', *notes}
        if owner:
            fields.add('module')
        if (row.keys() != fields or row['status'] != status or row['physical_scope'] != physical
                or set(row['parasitics']) != terms or len(row['parasitics']) != len(terms)
                or row['owner'] != owner or row.get('module') != module
                or any(not isinstance(row[note], str) or not row[note].strip() for note in notes)):
            raise ValueError(f'{key}: ownership entry contradicts the shipped coverage or exclusion contract')

    counts = dict(Counter(row['status'] for row in actual.values()))
    return {'status': 'pass', 'counts': counts, 'double_counting': 0, 'entries': list(actual.values())}


def _write_report(path, report):
    data = json.dumps(report, indent=2, allow_nan=False) + '\n'
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete_on_close=False) as stream:
        os.fchmod(stream.fileno(), 0o644)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
        stream.close()
        os.replace(stream.name, path)
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--out', required=True, type=Path, help='report output directory')
    parser.add_argument('--report-warn-pct', default=5.0, type=float)
    parser.add_argument('--hard-fail-pct', default=15.0, type=float)
    opts = parser.parse_args(argv)
    try:
        ownership = verify_ownership_matrix()
        ladder = run_correlation_ladder(report_warn_pct=opts.report_warn_pct, hard_fail_pct=opts.hard_fail_pct)
        sources = (*OWNERSHIP_SOURCES, 'tech/rules.json', 'tech/stack.json', f'tech/{corners.FILENAME}',
                   'generators/pex/closed_form.py', 'generators/pex/field_solver.py', 'generators/pex/rules.py',
                   'generators/pex/corners.py', closed_form.SOURCE_PATH.relative_to(ROOT).as_posix(),
                   Path(__file__).resolve().relative_to(ROOT).as_posix())
        hashes = {name: sha256((ROOT / name).read_bytes()).hexdigest() for name in sorted(sources)}
        report = {'schema_version': 1, 'status': 'pass', 'source_hashes': hashes, **ladder, 'ownership': ownership}
        _write_report(opts.out / 'correlation-report.json', report)
    except (OSError, ValueError) as exc:
        print(f'v21_pex_correlation_ladder: {exc}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
