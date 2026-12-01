# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the spiral DC response to independent changes in its stack and wire corner."""
import ast
from collections import defaultdict
from dataclasses import replace
from decimal import Decimal
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import unittest
from unittest.mock import patch

from generators.klayout import release
from tests.release_support import NEWER_NUMBER, OLDER_NUMBER

ROOT = release.ROOT
# Checking file ownership also scans device contracts. The marker owns the
# spiral component and can establish selection from technology alone.
MARKER = next(row for row in release.read(ROOT / 'tech/layers.json')['layers']
              if row['name'] == 'inductor')
SPIRAL_SELECTED = release.reached(MARKER['release'], release.kit_version())

if SPIRAL_SELECTED:
    from checks.models.inductor import check
    from checks.models.inductor.check import (FIELD_ELBOW, HELD_OUT_ABS, RC_SECTIONS, R_REL, WIDE_COIL,
                                              WIDE_EXPECTED, WIDE_FIELD_EXPECTED, WIDE_NAME,
                                              adjusted_layout, compare_corner, mutate_rc_section)
    from examples.inductor.tank.design import COIL
    from generators.pcells.inductor import ind_spiral
    from generators.pcells.tapvia import Inputs as LayoutInputs
    from generators.pex import corners
    from generators.pex.generate import install_spiral_rc
    from generators.symbols.generate import library_interfaces
    from models.passive.generate import Inputs, SPIRAL_RC, render_inductor, render_spiral_rc, render_spiral_rc_section
    from models.passive.inductor import ELBOW_EXCESS, resistance


def metal_squares(runs, pin):
    """Trim square end caps to recover run lengths and centreline junctions."""
    width = pin.x2 - pin.x1
    assert width == pin.y2 - pin.y1 > 0, f'Expected a square pin: {pin}'
    half = width / 2
    pin_centre = pin.x1 + half, pin.y1 + half
    ends = defaultdict(list)
    length = 0
    for run in runs:
        dx, dy = run.x2 - run.x1, run.y2 - run.y1
        assert min(dx, dy) == width < max(dx, dy), f'Expected a square-ended run: {run}'
        axis = 'x' if dx > dy else 'y'
        ends[run.x1 + half, run.y1 + half].append(axis)
        ends[run.x2 - half, run.y2 - half].append(axis)
        length += max(dx, dy) - width
    assert len(ends.get(pin_centre, ())) == 1, f'Expected a run ending at {pin}'
    return length / width, ends


def mask_terms(root, geometry, turns):
    """Count the sheet squares, elbow correction and parallel drawing cuts."""
    layers = LayoutInputs(root).layers

    def tag(layer, purpose):
        spec = layers[layer]
        return spec['gds_layer'], spec['purposes'][purpose]

    def drawing(layer):
        return [r for r in geometry.rectangles if (r.layer, r.datatype) == tag(layer, 'drawing')]

    def terminal(name, layer):
        pin, = geometry.terminals[name]
        assert pin in geometry.rectangles and (pin.layer, pin.datatype) == tag(layer, 'pin'), name
        return pin

    winding = drawing('metal10')
    underpass = drawing('metal9')
    cuts = drawing('via9')
    assert len(winding) == 4 * turns and len(underpass) == 1 and cuts, (
        f'{turns} turns: {len(winding)} metal10 runs, {len(underpass)} metal9 runs, {len(cuts)} via9 cuts')
    winding_squares, winding_ends = metal_squares(winding, terminal('A', 'metal10'))
    underpass_squares, underpass_ends = metal_squares(underpass, terminal('B', 'metal9'))
    elbows = sum(len(axes) == 2 and axes[0] != axes[1] for axes in winding_ends.values())
    assert elbows == len(winding) - 1, f'{turns} turns: expected a right-angle elbow at each winding join'
    assert len(winding_ends.keys() & underpass_ends.keys()) == 1, (
        f'{turns} turns: expected a common winding and underpass endpoint')
    return dict(metal9=underpass_squares, metal10=winding_squares, elbows=elbows, cuts=len(cuts))


def mask_ohms(data, geometry, turns):
    terms = mask_terms(data.root, geometry, turns)
    via, = (row['name'] for row in data.stack.values() if row.get('via_layer') == 'via9')
    sheet = {layer: data.quantity(layer, 'sheet_res_ohm_sq') for layer in ('metal9', 'metal10')}
    return dict(metal9=terms['metal9'] * sheet['metal9'], metal10=terms['metal10'] * sheet['metal10'],
                elbows=terms['elbows'] * sheet['metal10'], via9=data.quantity(via, 'via_res_ohm') / terms['cuts'])


def predicted(terms, sheet, via, bend):
    return sheet * (terms['metal10'] + bend * terms['elbows'] + terms['metal9']) + via * terms['via9']


def section_dc(lines, parameters):
    """Evaluate only the rendered DC arithmetic for the requested turn branch."""
    rdc, = (line for line in lines if line.startswith('.param _rdc='))
    turns = parameters['N']
    expression, = re.findall(rf'\(p_n=={turns}\)\?\((.*?)\):', rdc)
    matches = [match for line in lines if (match := re.fullmatch(r'\.param (rc_\w+)=(\S+)', line))]
    values = {match[1]: float(match[2]) for match in matches}
    assert len(matches) == 3, matches
    assert values.keys() == {'rc_sheet', 'rc_via', 'rc_elbow'}, values
    values.update(d=parameters['DOUT']/1000, w=parameters['W']/1000, s=parameters['S']/1000, max=max)
    tree = ast.parse(expression, mode='eval')
    allowed = (ast.Expression, ast.Load, ast.BinOp, ast.UnaryOp, ast.Constant, ast.Name, ast.Call,
               ast.Add, ast.Sub, ast.UAdd, ast.USub, ast.Mult, ast.Div)
    assert all(isinstance(node, allowed) and (not isinstance(node, ast.Name) or node.id in values)
               for node in ast.walk(tree)), expression
    return eval(compile(tree, '<rendered spiral DC>', 'eval'), {'__builtins__': {}}, values)


def section_lines(card, section):
    _, start, tail = card.partition(f'.lib {section}\n')
    body, end, _ = tail.partition(f'.endl {section}\n')
    assert start and end, section
    return body.splitlines()


def stack_probes(nominal, folder):
    """Yield each private input root with its actual stack increment."""
    via_row, = (row['name'] for row in nominal.stack.values()
                if row['type'] == 'dielectric' and row.get('via_layer') == 'via9')
    for layer, row, field, increment in (
            ('metal9', 'metal9', 'sheet_res_ohm_sq', 0.01),
            ('metal10', 'metal10', 'sheet_res_ohm_sq', 0.01),
            ('via9', via_row, 'via_res_ohm', 0.25)):
        root = folder / layer
        for directory in ('devices', 'tech'):
            shutil.copytree(nominal.root / directory, root / directory)
        library = Path('models/lib/zpdk45.lib')
        (root / library).parent.mkdir(parents=True)
        shutil.copyfile(nominal.root / library, root / library)

        path = root / 'tech/stack.json'
        stack = json.loads(path.read_text())
        edited, = (entry for entry in stack['rows'] if entry['name'] == row)
        edited[field]['value'] += increment
        path.write_text(json.dumps(stack, indent=2) + '\n')
        data = Inputs(root)
        yield layer, data, data.quantity(row, field) - nominal.quantity(row, field)


def disagreements(expected, observed):
    return {layer: f'expected {target:.12g} Ω, observed {observed[layer]:.12g} Ω'
            for layer, target in expected.items()
            if not abs(observed[layer] / target - 1) <= R_REL}


@unittest.skipUnless(SPIRAL_SELECTED, 'The spiral inductor is outside the selected release')
class InductorResistanceLayers(unittest.TestCase):
    def workspace(self):
        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        folder = Path(subprocess.check_output(
            ['mktemp', '-d'], env={**os.environ, 'TMPDIR': str(build)}, text=True).strip())
        self.addCleanup(shutil.rmtree, folder)
        return folder

    def test_resistance_responds_to_each_layer(self):
        folder = self.workspace()
        nominal = Inputs(ROOT)
        probes = list(stack_probes(nominal, folder))
        for name, params in (('tank', COIL), ('two-turn', dict(DOUT=60000, W=2400, S=2000, N=2))):
            with self.subTest(coil=name, **params):
                geometry = ind_spiral(root=nominal.root, **params)
                terms = mask_terms(nominal.root, geometry, params['N'])
                scales = dict(metal9=terms['metal9'], metal10=terms['metal10'] + ELBOW_EXCESS * terms['elbows'],
                              via9=1/terms['cuts'])
                baseline = resistance(nominal, geometry)
                expected, observed = {}, {}
                for layer, data, increment in probes:
                    expected[layer] = scales[layer] * increment
                    observed[layer] = resistance(data, ind_spiral(root=data.root, **params)) - baseline
                self.assertEqual(disagreements(expected, observed), {})

                for edits in ({'metal9': observed['metal10'], 'metal10': observed['metal9']},
                              {'via9': 0.0}):
                    comparison = observed | edits
                    scores = disagreements(expected, comparison)
                    self.assertEqual(scores.keys(), edits.keys(), scores)
                    comparison.update(observed)
                    self.assertEqual(disagreements(expected, comparison), {})

    def test_rendered_sections_and_independent_corner_terms(self):
        data = Inputs()
        source = ROOT/'tech'/corners.FILENAME
        rows = corners.parse_corners(source.read_bytes(), source)
        card = render_spiral_rc()
        for params in (WIDE_COIL, COIL):
            geometry = ind_spiral(**params)
            terms = mask_ohms(data, geometry, params['N'])
            for section, factors in (('low', (.90, .85)), ('typ', (1., 1.)), ('high', (1.10, 1.15))):
                with self.subTest(params=params, section=section):
                    target = predicted(terms, *factors, .386)
                    rendered = section_dc(section_lines(card, section), params)
                    self.assertAlmostEqual(rendered / target, 1., delta=R_REL)
                    self.assertAlmostEqual(resistance(data, geometry, rows[section]) / target, 1., delta=R_REL)

            typ = rows['typ']
            baseline = section_dc(section_lines(card, 'typ'), params)
            sheet = terms['metal10'] + .386 * terms['elbows'] + terms['metal9']
            expected = dict(sheet=.37 * sheet, via=-.39 * terms['via9'], sign=-.772 * terms['elbows'])
            changes = dict(sheet=replace(typ, metal_sheet_r_multiplier=Decimal('1.37')),
                           via=replace(typ, via_r_per_cut_multiplier=Decimal('0.61')),
                           sign=replace(typ, metal10_elbow_excess_squares=Decimal('-0.386')))
            measured = {name: section_dc(render_spiral_rc_section(data, row), params) - baseline
                        for name, row in changes.items()}
            self.assertEqual(disagreements(expected, measured), {})

    def test_wide_geometry_separates_signed_hypotheses_and_faults(self):
        data = Inputs()
        card = render_spiral_rc()
        terms = mask_ohms(data, ind_spiral(**WIDE_COIL), WIDE_COIL['N'])
        typical = predicted(terms, 1., 1., .386)
        field = predicted(terms, 1., 1., FIELD_ELBOW)
        self.assertAlmostEqual(typical, WIDE_EXPECTED, delta=HELD_OUT_ABS)
        self.assertAlmostEqual(field, WIDE_FIELD_EXPECTED, delta=HELD_OUT_ABS)

        bounds = data.bounds('ind_spiral')['N']
        branches = int(bounds['max'] - bounds['min']) + 1
        for name, section, old, new, count, sheet, via, fault_delta in (
                ('signed-bend', 'typ', '.param rc_elbow=0.386\n', '.param rc_elbow=-0.386\n',
                 1, 1., 1., -.772 * terms['elbows']),
                ('via-corner-scale', 'low', 'rc_via*(', '(',
                 branches, .90, .85, .15 * terms['via9']),
                ('underpass-elbow', 'typ', 'rc_elbow*7)', 'rc_elbow*8)',
                 1, 1., 1., .386 * terms['elbows']/7)):
            with self.subTest(name=name, section=section):
                mutant = mutate_rc_section(card, section, old, new, count=count)
                received = section_dc(section_lines(mutant, section), WIDE_COIL)
                reference = predicted(terms, sheet, via, .386)
                label = f'{WIDE_NAME}/{name}'
                compare_corner(section, label, (received, 1.), (reference + fault_delta, 1.))
                with self.assertRaisesRegex(AssertionError, f'{section}/{label}: DC resistance mismatch'):
                    compare_corner(section, label, (received, 1.), (reference, 1.))
                restored = section_dc(section_lines(card, section), WIDE_COIL)
                compare_corner(section, WIDE_NAME, (restored, 1.), (reference, 1.))

    def test_parallel_cut_count_is_taken_from_the_drawing(self):
        spec = LayoutInputs().layers['via9']
        tag = spec['gds_layer'], spec['purposes']['drawing']

        def two_cuts(**params):
            # Synthetic mask input to exercise the denominator of the model.
            geometry = ind_spiral(**params)
            cut, = (box for box in geometry.rectangles if (box.layer, box.datatype) == tag)
            half = (cut.x2 - cut.x1) // 2
            cuts = tuple(replace(cut, x1=cut.x1 + shift, x2=cut.x2 + shift) for shift in (-half, half))
            return replace(geometry, rectangles=tuple(box for box in geometry.rectangles if box != cut) + cuts)

        data = Inputs()
        corner_path = ROOT/'tech'/corners.FILENAME
        low = corners.parse_corners(corner_path.read_bytes(), corner_path)['low']
        geometry = two_cuts(**WIDE_COIL)
        self.assertEqual(mask_terms(ROOT, geometry, WIDE_COIL['N'])['cuts'], 2)
        terms = mask_ohms(data, geometry, WIDE_COIL['N'])
        with patch('models.passive.inductor.ind_spiral', side_effect=two_cuts):
            rendered = section_dc(render_spiral_rc_section(data, low), WIDE_COIL)
        reference = predicted(terms, .90, .85, .386)
        self.assertAlmostEqual(rendered/reference, 1., delta=R_REL)
        self.assertAlmostEqual(resistance(data, geometry, low)/reference, 1., delta=R_REL)

    def test_layout_adjustment_applies_the_signed_winding_term_once(self):
        data = Inputs()
        source = ROOT/'tech'/corners.FILENAME
        low = corners.parse_corners(source.read_bytes(), source)['low']
        field = replace(low, metal10_elbow_excess_squares=Decimal('-0.44'))
        geometry = ind_spiral(**WIDE_COIL)
        squares = mask_terms(ROOT, geometry, WIDE_COIL['N'])
        terms = mask_ohms(data, geometry, WIDE_COIL['N'])
        stack = {'metal10': data.quantity('metal10', 'sheet_res_ohm_sq')}
        raw = predicted(terms, .90, .85, math.log(4) - 1)
        target = predicted(terms, .90, .85, -.44)
        adjusted = adjusted_layout(raw, squares, stack, field, target)
        self.assertEqual(adjusted['raw_native_ohm'], raw)
        self.assertAlmostEqual(adjusted['policy_adjusted_ohm']/target, 1., delta=R_REL)
        self.assertAlmostEqual(adjusted['policy_adjustment_ohm']/(target - raw), 1., delta=R_REL)
        straight = adjusted_layout(raw, dict(squares, elbows=0), stack, field, raw)
        self.assertEqual(straight['policy_adjusted_ohm'], raw)

    def test_release_installation_and_legacy_bytes(self):
        kit = self.workspace()
        nominal = ROOT/'models/lib/zpdk45_inductor.lib'
        self.assertEqual(render_inductor().encode(), nominal.read_bytes())
        owner = release.checkout_ownership()
        path = kit/SPIRAL_RC
        legacy = section_lines(nominal.read_text(), 'typ')
        legacy_guard, = (line for line in legacy if line.startswith('.param _valid='))
        for version in ('1.3', '1.4', '1.3'):
            with self.subTest(version=version):
                selected = release.version(version)
                expected = version == '1.4'
                install_spiral_rc(kit, selected=selected)
                self.assertEqual(SPIRAL_RC in owner.required_installed(selected), expected)
                self.assertEqual(path.is_file(), expected)
                if expected:
                    interface = dict(models=set(), subckts={'ind_spiral': {
                        'pins': ['a', 'b'], 'parameters': ['dout', 'w', 's', 'n']}})
                    self.assertEqual(library_interfaces(path), dict.fromkeys(RC_SECTIONS, interface))
                    self.assertEqual(path.read_text(), render_spiral_rc())
                    for section in RC_SECTIONS:
                        guard = [line for line in section_lines(path.read_text(), section)
                                 if line.startswith('.param _valid=')]
                        self.assertEqual(guard, [legacy_guard], section)

    def test_native_layout_plan_follows_spiral_rc_ownership(self):
        work = self.workspace()
        legal = [row for row in check.samples() if not row.reason]
        nominal_names = {row.name for row in legal if row.category == 'corner'}
        nominal_names.update(row.name for row in [r for r in legal if r.category == 'random'][:4])

        for selected, wire_rc in ((OLDER_NUMBER, False), (NEWER_NUMBER, True)):
            with self.subTest(selected=selected):
                def klayout(args, _log, *, cwd):
                    self.assertIn(f'spiral_wire_rc={int(wire_rc)}', args)
                    rows = json.loads((cwd/'layout-input.json').read_text())
                    self.assertEqual({row['name'] for row in rows if row['extract']}, nominal_names)
                    coils = {}
                    for row in rows:
                        data = {'mask': {}}
                        if row['extract']:
                            data['native_ohm'] = 1.
                            if wire_rc:
                                data['corner_ohm'] = dict.fromkeys(RC_SECTIONS, 1.)
                        coils[row['name']] = data
                    fixtures = {'bend': {}, 'spiral': {}} if wire_rc else {}
                    check.write_json(cwd/'layout.json', dict(klayout='test', coils=coils,
                                                            fixtures=fixtures, controls={}))

                with (patch.object(release, 'kit_version', return_value=selected),
                      patch.object(check, 'command', side_effect=klayout) as command,
                      patch.dict(os.environ, TOOLS_PREFIX=str(work))):
                    enabled = check.wire_rc_selected()
                    self.assertIs(enabled, wire_rc)
                    _, layout_rows, parameters = check.extract_layouts(work, legal, wire_rc=enabled)
                command.assert_called_once()
                self.assertEqual(len(layout_rows), 11)
                expected = {row.name for row in legal} | {WIDE_NAME} if wire_rc else nominal_names
                self.assertEqual(parameters.keys(), expected)
