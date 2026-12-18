# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the hardened DRC rules and their legacy controls with KLayout."""
from collections import Counter
from decimal import Decimal
import hashlib
from pathlib import Path
import tempfile
import unittest

import klayout.db as db

from checks.drc.density_oracle import array_shapes, expected_density
from checks.drc.fixtures import case, metals, untapped_islands, validate_case, write_layout
from checks.drc.runtime import invoke, items
from checks.drc.verify import marker_center, verify
from generators.klayout.generate import generate, load_tech, render
from tools.zpdk45_drc import report_counts


LEGACY_DIGESTS = {
    (4, 0): '6ddd692bb0f06d85ab35b7f6e8d2eb578000d02687484e3bf2173f3835e5b46e',
    (4, 5): '039893caace7e4f5020410a9913e15911d4e4dea911f43222fa7cf3e8a2eb074',
    (5, 0): '26feff760d79f313c327f9ce3519ded2a23b8f974870cde5208cc69500ddd2cf',
    (5, 5): 'f9622c1d39933cc6a5f6a82f7c1eefd0b160f0cf696179ded58111fff983ed3f',
}
RULES = {'POLY.3', 'POLY.4', 'POLY.5', 'CONTACT.6', 'CONTACT.7', 'IMPLANT.2', 'WELL.2', 'WELL.3'}
PITCH_NM = 4_000


def transistor(endcap=100, drain=150):
    return [('active', 0, 100, 250 + drain, 400), ('poly', 150, 100 - endcap, 250, 500)]


def field_poly(gap):
    return [('active', 0, 100, 400, 400), ('poly', 150, 400 + gap, 250, 550 + gap)]


def well_islands(gap=None, *, polarity='n', bridge=False, floating=False, fill_gap=False):
    own, other = (('nwell', 'pwell') if polarity == 'n' else ('pwell', 'nwell'))
    implant, other_implant = (('nimplant', 'pimplant') if polarity == 'n' else ('pimplant', 'nimplant'))
    second = 400 + gap if gap is not None else 0

    def tap(x, y, implant):
        return [(layer, x - half, y - half, x + half, y + half)
                for layer, half in (('active', 65), (implant, 100), ('contact', 32.5), ('metal1', 42.5))]

    shapes = [(own, 0, 400, 400, 800), (other, 0, 0, second + 400, 400)]
    shapes += tap(200, 600, implant) + tap(200, 200, other_implant)
    if gap is not None:
        shapes.append((own, second, 400, second + 400, 800))
        if not floating:
            shapes += tap(second + 200, 600, implant)
        if bridge:
            shapes.append(('metal1', 200, 560, second + 200, 640))
        if fill_gap:
            shapes.append((other, 400, 400, second, 800))
    return shapes


def coupons():
    """Each verdict lists the expected categories on the legacy and new decks."""
    clean = ()
    end, side, field = ('POLY.3',), ('POLY.4',), ('POLY.5',)
    contact, poly_contact = ('CONTACT.6',), ('CONTACT.7',)
    implant, different, same = ('IMPLANT.2',), ('WELL.2',), ('WELL.3',)
    yield 'transistor', transistor(), clean, clean
    yield 'endcap_minimum', transistor(endcap=55), clean, clean
    yield 'endcap_short', transistor(endcap=30), end, end
    yield 'endcap_flush', transistor(endcap=0), end + side, end
    yield 'endcap_inside', transistor(endcap=-50), side, end
    yield 'poly_inside_active', [('active', 0, 0, 400, 400), ('poly', 150, 100, 250, 300)], clean, end
    yield 'drain_minimum', transistor(drain=70), clean, clean
    yield 'drain_short', transistor(drain=30), side, side
    yield 'drain_flush', transistor(drain=0), end + side, side
    yield 'drain_inside', transistor(drain=-50), end, side
    yield 'active_inside_poly', [('active', 150, 100, 250, 400), ('poly', 0, 0, 400, 500)], clean, side
    yield 'field_abuts', field_poly(0), clean, field
    yield 'field_short', field_poly(25), field, field
    yield 'field_minimum', field_poly(50), clean, clean
    yield 'field_elbow', transistor() + [('poly', 225, 400, 500, 500)], clean, field

    for label, ext, legacy, hardened in (
        ('flush', 0, end + side, end), ('short', 52.5, end, end), ('minimum', 55, clean, clean),
    ):
        shapes = [('active', 0, 0, 300, 200), ('poly', 100, -100, 225, 200 + ext),
                  ('poly', 100, 150, 150, 300)]
        yield 'stepped_endcap_' + label, shapes, legacy, hardened
    for label, ext, legacy, hardened in (
        ('flush', 0, end + side, side), ('short', 67.5, side, side), ('minimum', 70, clean, clean),
    ):
        shapes = [('active', 100 - ext, 0, 350, 200), ('active', 0, 100, 250, 200),
                  ('poly', 100, -100, 200, 300)]
        yield 'stepped_drain_' + label, shapes, legacy, hardened
    for label, gap, legacy, hardened in (
        ('touch', 0, clean, field), ('short', 35, field, field), ('clear', 37.5, clean, clean),
    ):
        shapes = [('active', 0, 0, 300, 200), ('poly', 300 + gap, 200 + gap, 400 + gap, 300 + gap)]
        yield 'field_corner_' + label, shapes, legacy, hardened
    yield 'identical_gate', [(layer, 0, 0, 50, 200) for layer in ('active', 'poly')], end + side, end + side
    fingers = [('active', 0, 0, 340, 200), ('poly', 70, -55, 120, 255), ('poly', 220, -55, 270, 255)]
    yield 'straight_two_finger_gate', fingers, clean, clean
    yield 'bent_two_finger_gate', fingers + [('poly', 70, 255, 270, 305)], clean, clean

    # Keep the clipped gate fixed while varying which extensions stop inside.
    for label, active_left, active_top, poly_left, poly_top, hardened in (
        ('clean', -100, 200, 0, 300, clean),
        ('endcap', -100, 300, 0, 200, end),
        ('drain', 0, 200, -100, 300, side),
        ('both', 0, 300, -100, 200, end + side),
    ):
        shapes = [('active', active_left + 400, 0, 750, active_top),
                  ('poly', poly_left + 400, -100, 450, poly_top)]
        yield 'compound_' + label, shapes, clean, hardened
        rotated = [(layer, 400 - top, left - 400, 400 - bottom, right - 400)
                   for layer, left, bottom, right, top in shapes]
        yield 'compound_rotated_' + label, rotated, clean, hardened

    substrate_tap = [('active', 300, 150, 500, 350), ('pimplant', 200, 50, 600, 450),
                     ('contact', 367.5, 217.5, 432.5, 282.5), ('metal1', 325, 175, 475, 325)]
    tap = [('pwell', 100, -400, 2200, 1100), ('nimplant', 650, -150, 1950, 850),
           ('vtg', 1200, -100, 1600, 600), *substrate_tap]
    for label, endcap, drain in (('short', 50, 60), ('minimum', 55, 70)):
        poly_tip = [(1300, -100), (1300, 550 + endcap), (1350, 550 + endcap), (1400, 500 + endcap),
                    (1450, 550 + endcap), (1500, 550 + endcap), (1500, -100)]
        active_tip = [(1200 - drain, 0), (1200 - drain, 150), (1300 - drain, 250),
                      (1200 - drain, 350), (1200 - drain, 500), (1800, 500), (1800, 0)]
        for name, shapes, rule in (
            ('sloped_endcap', [('active', 1000, 0, 1800, 500), ('poly', poly_tip)], end),
            ('sloped_drain', [('poly', 1300, -100, 1500, 600), ('active', active_tip)], side),
        ):
            shapes = shapes + tap
            expected = rule if label == 'short' else clean
            yield f'{name}_{label}', shapes, expected, expected
            rotated = [(layer, [(1300 - y, x) for x, y in coords[0]]) if len(coords) == 1
                       else (layer, 1300 - coords[3], coords[0], 1300 - coords[1], coords[2])
                       for layer, *coords in shapes]
            yield f'{name}_rotated_{label}', rotated, expected, expected

    for name, gap, expected in (('minimum', 35, clean), ('short', 20, contact), ('touch', 0, contact)):
        cut = ('contact', 250 + gap, 200, 315 + gap, 265)
        yield 'contact_' + name, transistor() + [cut], expected, expected
    for name, gap, expected in (('minimum', 90, clean), ('short', 60, poly_contact)):
        # Extend the field poly so the cut lands entirely on poly past the gate.
        shapes = transistor() + [('poly', 150, 400, 250, 600)]
        cut = ('contact', 165, 400 + gap, 230, 465 + gap)
        yield 'poly_contact_' + name, shapes + [cut], expected, expected
    cut = ('contact', 165, 400, 230, 465)
    yield 'poly_contact_touch', transistor() + [cut], contact + poly_contact, contact + poly_contact
    for name, cut in (('partial', ('contact', 220, 200, 285, 265)),
                      ('contained', ('contact', 165, 200, 230, 265))):
        yield 'contact_' + name, transistor() + [cut], clean, contact + poly_contact

    for name, x, legacy, hardened in (
        ('inside_minimum', 210, clean, clean), ('outside_minimum', 325, clean, clean),
        ('inside_short', 225, implant, implant), ('outside_short', 310, implant, implant),
        ('straddle', 267.5, clean, implant), ('inside_touch', 235, implant, implant),
        ('outside_touch', 300, implant, implant),
    ):
        shapes = [('nimplant', 0, 0, 300, 400), ('contact', x, 150, x + 65, 215)]
        yield 'implant_' + name, shapes, legacy, hardened
    shapes = [('nimplant', 0, 0, 300, 400), ('pimplant', 300, 0, 600, 400),
              ('contact', 270, 150, 335, 215)]
    yield 'implant_internal_seam', shapes, clean, clean

    yield 'nwell_different', well_islands(180), clean, different
    yield 'nwell_different_minimum', well_islands(225), clean, clean
    yield 'nwell_bridged', well_islands(180, bridge=True), clean, clean
    yield 'nwell_bridged_minimum', well_islands(135, bridge=True), clean, clean
    yield 'nwell_bridged_short', well_islands(100, bridge=True), same, same
    yield 'nwell_bridged_filled_gap', well_islands(100, bridge=True, fill_gap=True), clean, same
    yield 'pwell_different', well_islands(180, polarity='p'), clean, different
    yield 'nwell_floating', well_islands(180, floating=True), clean, different
    yield 'opposite_abutment', well_islands(), clean, clean

    support = [('pwell', 0, -500, 2600, 1500), ('nimplant', 650, -300, 2250, 1200),
               ('vtg', 750, -200, 2150, 1100), *substrate_tap]
    strip = [(-250, -250), (250, 250), (450, 50), (-50, -450)]
    # The inward corner at (-d, d) is d times sqrt(2) from the gate's y = x edge.
    for outer, inner, d, expected in (
        ('poly', 'active', 37.5, end * 2), ('poly', 'active', 40, clean),
        ('active', 'poly', 47.5, side * 2), ('active', 'poly', 50, clean),
    ):
        tip = [(200, -400), (-135 - d, d - 65), (-70 - d, d), (-d, d),
               (-d, d + 70), (65 - d, d + 135), (400, -200)]
        shapes = [(layer, [(1400 + x, 400 + y) for x, y in points])
                  for layer, points in ((inner, strip), (outer, tip))]
        yield f'diagonal_gate_{outer}_{d}', shapes + support, expected, expected

    def landing(x, y):
        return [(layer, x - half, y - half, x + half, y + half)
                for layer, half in (('metal1', 75), ('contact', 32.5))]

    ports = landing(1050, 250) + landing(1750, 250) + landing(1400, -150)
    body = [(850, 0, 1950, 500), (1300, 500, 1500, 700), (850, 500, 1050, 700),
            (1750, 500, 1950, 700), (850, 700, 1950, 900)]
    extension_cases = []
    for tip, surrounding, rule, opposite, contacts in (
        ('poly', 'active', end, side, ports), ('active', 'poly', side, end, []),
    ):
        for height, legacy, hardened in (
            (497.5, opposite * 2, rule), (500, (end + side) * 4, rule), (502.5, (end + side) * 2, (end + side) * 2),
        ):
            shapes = [(surrounding, *box) for box in body] + [(tip, 1300, -250, 1500, height)]
            extension_cases.append((f'corner_tip_{tip}_{height}', shapes + contacts, legacy, hardened))
    device = [('active', 850, 0, 1950, 700)] + ports
    extension_cases.extend((
        ('channel_bend', device + [('poly', 1300, -250, 1450, 450), ('poly', 1300, 300, 1650, 450),
                                   ('poly', 1500, 300, 1650, 800)], clean, clean),
        ('channel_straight', device + [('poly', 1300, -250, 1450, 800)], clean, clean),
    ))
    for name, shapes, legacy, hardened in extension_cases:
        shapes = shapes + support
        yield name, shapes, legacy, hardened
        rotated = [(layer, 1500 - top, left, 1500 - bottom, right) for layer, left, bottom, right, top in shapes]
        yield name + '_rotated', rotated, legacy, hardened

    turn_support = [('pwell', 0, -500, 3000, 1600), ('nimplant', 650, -300, 2550, 1300),
                    ('vtg', 750, -200, 2450, 1200), *substrate_tap]
    for x, y in ((1000, 300), (1550, 300), (2100, 300), (1225, -150)):
        turn_support += landing(x, y)
    for turn, plate, rule in (('poly', 'active', end), ('active', 'poly', side)):
        shapes = turn_support + [(plate, 850, 0, 2250, 1000), (turn, 1150, -250, 1300, 750),
                                 (turn, 1800, -250, 1950, 750)]
        if turn == 'active':
            shapes += landing(1875, -150)
        for label, geometry, expected in (
            ('complete', shapes + [(turn, 1150, 600, 1950, 750)], clean),
            ('stubs', shapes, rule * 2),
        ):
            for angle in (0, 90, 180, 270):
                yield f'channel_u_turn_{turn}_{label}_{angle}', geometry, clean, expected
                geometry = [(layer, 2050 - top, left - 950, 2050 - bottom, right - 950)
                            for layer, left, bottom, right, top in geometry]


def write_coupons(path, doc, cases):
    layout = db.Layout()
    unit = doc['layers.json']['database_unit_nm']['value']
    layout.dbu = unit / 1000
    top = layout.create_cell('COUPONS')
    layers = {layer['name']: layout.layer(layer['gds_layer'], layer['purposes']['drawing'])
              for layer in doc['layers.json']['layers']}
    for index, (_, shapes, _, _) in enumerate(cases):
        offset = index * PITCH_NM
        for layer, *geometry in shapes:
            if len(geometry) < 3:
                points = [db.Point(round((x + offset) / unit), round(y / unit)) for x, y in geometry[0]]
                shape = db.Path(points, round(geometry[1] / unit)) if len(geometry) == 2 else db.Polygon(points)
            else:
                left, bottom, right, top_y = geometry
                coords = (left + offset, bottom, right + offset, top_y)
                shape = db.Box(*(round(value / unit) for value in coords))
            top.shapes(layers[layer]).insert(shape)
    layout.write(str(path))


def coupon_markers(report, cases, *, extra_errors=frozenset()):
    counts = {name: Counter() for name, *_ in cases}
    for marker in items(report):
        rule = marker['rule']
        if rule in RULES or rule in extra_errors:
            x, _ = marker_center(marker)
            name = cases[int(x * 1000 // PITCH_NM)][0]
            if rule in RULES or name.startswith('channel_u_turn_'):
                counts[name][rule] += 1
    return counts


def located_errors(doc, cases):
    """Run one deck over the coupons and return every error with its local marker center in nm."""
    with tempfile.TemporaryDirectory() as directory:
        out = Path(directory)
        layout, report = out / 'coupons.gds', out / 'coupons.lyrdb'
        write_coupons(layout, doc, cases)
        invoke(generate(out, doc=doc) / 'drc/zpdk45.drc', layout, report)
        _, warnings = report_counts(report, doc)
        errors = {name: [] for name, *_ in cases}
        for marker in items(report):
            if marker['rule'] not in warnings:
                x, y = marker_center(marker)
                index = int(x * 1000 // PITCH_NM)
                center = (round(x * 1000 - index * PITCH_NM, 6), round(y * 1000, 6))
                errors[cases[index][0]].append((marker['rule'], center))
    return errors


def rotated_box_coupons(label, shapes, center, markers):
    """Yield the coupon and its expected markers for each quarter turn."""
    dx, dy = center[0] + center[1], center[1] - center[0]
    for angle in (0, 90, 180, 270):
        yield (f'{label}_{angle}', shapes, (), ()), markers
        shapes = [(layer, dx - y2, x1 + dy, dx - y1, x2 + dy) for layer, x1, y1, x2, y2 in shapes]
        markers = [(rule, (dx - y, x + dy)) for rule, (x, y) in markers]


class FixtureOracleTests(unittest.TestCase):
    def test_marker_owner_on_closed_tile_edges(self):
        rule = 'METAL1.1'
        owner = dict(rule=rule, case_id='bad', cell='BAD_0',
                     expected=[rule], bbox_um=(0, 0, 100, 100))
        right = dict(owner, case_id='right', cell='GOOD_1', expected=[], bbox_um=(100, 0, 200, 100))
        above = dict(owner, case_id='above', cell='GOOD_2', expected=[], bbox_um=(0, 100, 100, 200))
        for extra in ([], [dict(owner, case_id='reused', expected=[], bbox_um=(200, 0, 300, 100))]):
            locations = [owner, right, above, *extra]
            expected = {tile['case_id']: tile['expected'] for tile in locations}
            for x, y in ((100, 20), (20, 100), (100, 100)):
                with self.subTest(reused_name=bool(extra), x=x, y=y):
                    marker = dict(rule=rule, cell=owner['cell'], values=[f'point: {x},{y}'])
                    self.assertEqual(verify([marker], locations), expected)

        marker = dict(rule=rule, cell='RULE_CASES', values=['point: 100,20'])
        self.assertEqual(verify([marker], [dict(owner, expected=[]), dict(right, expected=[rule])]),
                         {'bad': [], 'right': [rule]})

    def test_colocated_control_marker_rejected_by_counts_or_regions(self):
        rule = 'METAL1.1'
        tile = dict(rule=rule, cell='BAD_0', expected=[rule], bbox_um=(0, 0, 100, 100))
        fault = dict(rule=rule, cell=tile['cell'], values=['point: 20,20'])
        control = dict(fault, values=['point: 30,30'])
        self.assertEqual(verify([fault, control], [tile]), {rule: [rule]})

        counted = dict(tile, expected_counts={rule: 1})
        verify([fault], [counted])
        with self.assertRaisesRegex(AssertionError, r'"observed": 2'):
            verify([fault, control], [counted])

        for field in ('control_boxes', 'forbidden_boxes', 'forbidden_bboxes_um'):
            with self.subTest(field=field):
                restricted = dict(counted, **{field: [(30, 30, 40, 40)]})
                verify([fault], [restricted])
                with self.assertRaisesRegex(AssertionError, r'"misplaced_markers": \[\{"cell": "BAD_0"'):
                    verify([control], [restricted])

    def test_marker_pairs_on_closed_box_boundaries(self):
        rule = 'METAL1.1'
        tile = dict(rule=rule, expected=[rule], expected_counts={rule: 1}, bbox_um=(0, 0, 100, 100))
        # Native 45 nm strip, then two injected markers spanning legal 70 nm strips.
        for start, end, lower in (('49.9975', '50.0425', True), ('49.97', '50.04', True),
                                  ('49.975', '50.045', False)):
            start, end = Decimal(start), Decimal(end)
            boundary = (start + end) / 2
            lo, hi = (float(boundary), 51) if lower else (49, float(boundary))
            outset = Decimal('-0.0025' if lower else '0.0025')
            for vertical in (False, True):
                box = (50, lo, 51, hi) if vertical else (lo, 50, hi, 51)

                def xy(x, y):
                    return f'{y},{x}' if vertical else f'{x},{y}'

                for shift in (Decimal(0), outset):
                    inside = shift == 0
                    a, b = start + shift, end + shift
                    pair = f'edge-pair: ({xy(a, 50)};{xy(a, 51)})|({xy(b, 51)};{xy(b, 50)})'
                    point = f'point: {xy(boundary + shift, 50.5)}'
                    for field in ('control_boxes', 'forbidden_boxes', 'forbidden_bboxes_um', 'target_bbox_um'):
                        target = field == 'target_bbox_um'
                        location = dict(tile, **{field: box if target else [box]})
                        for value in (point, pair):
                            marker = dict(rule=rule, cell='RULE_CASES', values=[value])
                            with self.subTest(field=field, box=box, value=value):
                                if inside != target:
                                    with self.assertRaisesRegex(AssertionError, r'"misplaced_markers": \[\{'):
                                        verify([marker], [location])
                                else:
                                    self.assertEqual(verify([marker], [location]), {rule: [rule]})

    def test_hvt_pair_on_closed_forbidden_boundary(self):
        tile = dict(rule='PRJ.VT.1', case_id='PRJ.VT.1.intrusion', cell='BAD_PRJ.VT.1.intrusion',
                    expected=['PRJ.VT.1', 'PRJ.VTH.2'], expected_counts={'PRJ.VT.1': 1},
                    bbox_um=(500, 100, 600, 200), target_bbox_um=(550, 150, 550.05, 150.09),
                    forbidden_bboxes_um=[(550.07, 100, 600, 200)])
        fault = dict(rule=tile['rule'], cell='RULE_CASES', values=['point: 550.025,150.045'])
        for value in ('point: 550.07,150.045',
                      'edge-pair: (550.0675,150;550.0675,150.09)|(550.0725,150.09;550.0725,150)'):
            marker = dict(rule='PRJ.VTH.2', cell='RULE_CASES', values=[value])
            with self.subTest(value=value), self.assertRaisesRegex(AssertionError, r'"misplaced_markers": \[\{'):
                verify([fault, marker], [tile])

    def test_marker_pairs_on_tile_boundaries(self):
        rule = 'METAL1.1'
        # The old float arithmetic rounded these midpoints down and up, respectively.
        for a, b, border in (('49.9975', '50.0425', 50.02), ('49.975', '50.045', 50.01)):
            for axis in (0, 1):
                before = [0, 0, 100, 100]
                after = before.copy()
                before[axis + 2] = after[axis] = border
                left = dict(rule=rule, case_id='before', cell='BAD_0', bbox_um=before)
                right = dict(rule=rule, case_id='after', cell='GOOD_1', bbox_um=after)
                # Multiple report values contribute to the same marker bounds.
                values = [f'edge: ({a},50;{a},51)', f'edge: ({b},51;{b},50)'] if axis == 0 else [
                    f'edge: (50,{a};51,{a})', f'edge: (51,{b};50,{b})']
                named = dict(rule=rule, cell='BAD_0', values=values)
                flat = dict(named, cell='RULE_CASES')
                with self.subTest(border=border, axis=axis, owner='named'):
                    verify([named], [dict(left, expected=[rule]), dict(right, expected=[])])
                locations = [dict(left, expected=[]), dict(right, expected=[rule])]
                with self.subTest(border=border, axis=axis, owner='half-open'):
                    verify([flat], locations)
                # Reused names still resolve by half-open ownership. An unknown
                # name at an outer border still takes the closed fallback.
                with self.subTest(border=border, axis=axis, owner='shared name'):
                    verify([named], [locations[0], dict(locations[1], cell='BAD_0')])
                with self.subTest(border=border, axis=axis, owner='outer edge'):
                    verify([flat], [dict(left, expected=[rule])])

    def test_marker_geometry_requires_finite_samples(self):
        for values in ([], ['text: missing geometry'], ['point: NaN,1'],
                       ['edge: (1,1;2,-Inf)'], ['edge: (1e999,1;2,1)']):
            with self.subTest(values=values), self.assertRaisesRegex(AssertionError, 'no readable geometric location'):
                marker_center(dict(values=values))

    def test_density_polygon_matches_equivalent_rectangle(self):
        doc = load_tech()
        shapes = [('metal1', 0, 0, 50000, 100000)]
        shapes += [(metal, 0, 0, 100000, 50000) for metal in metals(doc) if metal != 'metal1']
        polygon = ('metal1', [(50000, 0), (100000, 0), (100000, 100000), (80000, 100000)])
        rectangle = ('metal1', 65000, 0, 100000, 100000)
        dbu_nm = doc['layers.json']['database_unit_nm']['value']
        edge = int(100000 / dbu_nm)
        expected = [dict(rule='PRJ.DENSITY.2', layer='metal1', rect_dbu=(0, 0, edge, edge))]
        self.assertEqual(expected_density(shapes, doc), [])
        for sample in (dict(shapes=shapes + [rectangle]), dict(shapes=shapes, polygons=[polygon])):
            with self.subTest(polygon='polygons' in sample):
                self.assertEqual(expected_density(array_shapes([sample], columns=1, doc=doc), doc), expected)

        sample = dict(shapes=shapes, polygons=[polygon])
        translated = array_shapes([sample, sample], columns=1, doc=doc)
        self.assertEqual(translated[-1], ('metal1', [(x, y + 100000) for x, y in polygon[1]]))

    def test_polygon_wells_and_boolean_precedence(self):
        doc = load_tech()
        rule = 'PRJ.WELL.TAP.2'
        polygons = [('pwell', [(0, 0), (1000, 0), (0, 1000)]),
                    ('active', [(100, 100), (400, 100), (100, 400)])]
        sample = dict(rule=rule, bad=True, expected=[rule], entailed={}, shapes=[], polygons=polygons)
        island = dict(well='pwell', bbox_nm=[0, 0, 1000, 1000])
        self.assertEqual(untapped_islands([], doc, polygons), [island])
        validate_case(sample, doc)
        with self.assertRaisesRegex(ValueError, 'Island expectation'):
            validate_case(dict(sample, bad=False, expected=[]), doc)

        layers = doc['layers.json']
        for expression, expected in (('active OR nwell AND pwell', [island]),
                                     ('(active OR pwell) AND nwell', []),
                                     ('NOT pwell AND active', []),
                                     ('NOT (pwell AND active)', [island])):
            with self.subTest(expression=expression):
                derived = [dict(layer, expression=expression) if layer['name'] == 'sd_active' else layer
                           for layer in layers['derived']]
                alternate = {**doc, 'layers.json': dict(layers, derived=derived)}
                self.assertEqual(untapped_islands([], alternate, polygons), expected)

    def test_scaled_peers_keep_exact_odd_grid_dimensions(self):
        doc = load_tech()
        rule = next(rule for rule in doc['rules.json']['rules'] if rule['id'] == 'PRJ.THKOX.7')
        fixture = case(rule, True, doc=doc)
        shapes = [shape for shape in fixture['shapes'] if shape[0] != 'vtg']
        peer = ('vtg', 50210, 50000, 50397.5, 50187.5)
        cases = [dict(fixture, case_id=f'{rule["id"]}.{index}', shapes=shapes + [peer])
                 for index in range(2)]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'peers.gds'
            locations = write_layout(cases, path, doc)
            layout = db.Layout()
            layout.read(str(path))

        names = []
        for location in locations:
            instance, = tuple(layout.cell(location['cell']).each_inst())
            names.append(instance.cell.name)
            self.assertNotEqual(instance.cplx_trans.mag, 1)
            self.assertEqual((instance.bbox().width(), instance.bbox().height()), (375, 375))
        self.assertEqual(len(set(names)), len(locations))
        for name in names:
            self.assertRegex(name, r'^SCALED_PEER_\d+(?:_\d+)?$')


class OverlapAndWellNetterTests(unittest.TestCase):
    def test_legacy_deck_bytes(self):
        doc = load_tech()
        legacy = render(dict(doc, kit_version=(4, 5)))['drc/zpdk45.drc']
        for version, digest in LEGACY_DIGESTS.items():
            with self.subTest(version=version):
                outputs = render(dict(doc, kit_version=version))
                deck = outputs['drc/zpdk45.drc']
                self.assertEqual(hashlib.sha256(deck.encode()).hexdigest(), digest)
                title = f'report("zpdk45 v{version[0]}.{version[1]} DRC", $report)'
                self.assertEqual(deck, legacy.replace('report("zpdk45 v4.5 DRC", $report)', title))
                self.assertIn('well_netter.connect(well, ntap)', deck)
                self.assertIn('well.nets(well_netter)', deck)
                for term in ('(contact & (gate))', 'inside_part', 'interacting(implant.edges)'):
                    self.assertNotIn(term, deck)

    def test_clean_turns_without_other_coupons(self):
        doc = dict(load_tech(), kit_version=(6, 0))
        cases = [case for case in coupons() if case[0].startswith('channel_u_turn_')
                 and case[0].endswith('_complete_0')]
        self.assertEqual(len(cases), 2)
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            layout = out / 'turns.gds'
            write_coupons(layout, doc, cases)
            deck = generate(out, doc=doc) / 'drc/zpdk45.drc'
            report = out / 'turns.lyrdb'
            invoke(deck, layout, report)
            totals, warnings = report_counts(report, doc)
            self.assertEqual(totals.keys() - warnings, set())

    def test_jogged_turns_and_stub_tips(self):
        doc = dict(load_tech(), kit_version=(6, 0))
        support = [('pwell', 0, -500, 3000, 1600), ('nimplant', 650, -300, 2550, 1300),
                   ('vtg', 750, -200, 2450, 1200), ('active', 300, 150, 500, 350),
                   ('pimplant', 200, 50, 600, 450)]
        ports = [(400, 250), (1000, 300), (1550, 250), (2100, 300), (1225, -150)]
        cases = []
        for turn, plate, rule in (('poly', 'active', 'POLY.3'), ('active', 'poly', 'POLY.4')):
            landings = ports + ([(1875, -150)] if turn == 'active' else [])
            shapes = support + [(plate, 850, 0, 2250, 1000), (turn, 1150, -250, 1300, 550),
                                (turn, 1150, 400, 1550, 550), (turn, 1400, 400, 1550, 800),
                                (turn, 1800, -250, 1950, 800)]
            shapes += [(layer, x - half, y - half, x + half, y + half)
                       for x, y in landings for layer, half in (('contact', 32.5), ('metal1', 75))]
            for name, geometry, expected in (
                (turn + '_complete', shapes + [(turn, 1400, 650, 1950, 800)], ()),
                (turn + '_stubs', shapes, (rule,)),
            ):
                cases.append((name, geometry, (), expected))

        errors = located_errors(doc, cases)
        for name, _, _, expected in cases:
            with self.subTest(coupon=name):
                self.assertEqual({rule for rule, _ in errors[name]}, set(expected))
                if expected:
                    self.assertLessEqual({(1475, 800), (1875, 800)}, {center for _, center in errors[name]})

    def test_branch_ends_beside_through_channels(self):
        doc = dict(load_tech(), kit_version=(6, 0))
        support = [('pwell', 0, -500, 3000, 1600), ('nimplant', 650, -300, 2550, 1300),
                   ('vtg', 750, -200, 2450, 1200), ('active', 300, 150, 500, 350),
                   ('pimplant', 200, 50, 600, 450)]

        def landings(points):
            return [(layer, x - half, y - half, x + half, y + half)
                    for x, y in [(400, 250)] + points for layer, half in (('contact', 32.5), ('metal1', 75))]

        def quarter_turn(layer, *shape):
            if len(shape) < 3:
                return (layer, [(2050 - y, x - 950) for x, y in shape[0]], *shape[1:])
            return layer, 2050 - shape[3], shape[0] - 950, 2050 - shape[1], shape[2] - 950

        flare = [(1450, 300), (1450, 600), (1350, 700), (1350, 800),
                 (1700, 800), (1700, 700), (1600, 600), (1600, 300)]
        cases, expected = [], {}
        for turn, plate, rule, left, ports, turn_ports, leg_ports in (
            ('poly', 'active', 'POLY.3', 625, [(710, 375), (1100, 700), (1950, 700), (1200, 150)],
             [(1000, 300), (1475, 75), (2100, 300), (1225, -150)],
             [(710, 425), (1050, 750), (2000, 750), (1475, 150), (1000, 150), (2050, 150)]),
            ('active', 'poly', 'POLY.4', 700, [(775, 375), (2325, 375), (1100, 700)],
             [(1000, 300), (1475, 75), (2100, 300), (1225, -150), (1725, -150)],
             [(775, 425), (2325, 425), (1050, 750), (1225, -150), (1725, -150)]),
        ):
            through = support + [(plate, 850, 0, 2250, 1000), (turn, left, 300, 2400, 450)] + landings(ports)
            # Each branch leaves the through bar and stops inside the plate. The stems are 150 nm wide and stop
            # 200 nm or 2.5 nm inside. The wide boxes are 400 nm wide and rise 150 nm or 247.5 nm above the bar.
            # The pointed branch has no flat end, so both of its sides are reported.
            variants = [('none', through, [])]
            variants += [(f'{label}_{top}', through + [(turn, left_x, 300, right_x, top)], [(1525, top)])
                         for label, left_x, right_x, tops in (('stem', 1450, 1600, (800, 997.5)),
                                                              ('wide', 1325, 1725, (600, 697.5))) for top in tops]
            variants += [
                ('taper', through + [(turn, [(1100, 450), (1950, 450), (1600, 800), (1450, 800)])], [(1525, 800)]),
                ('flare', through + [(turn, flare)], [(1350, 750), (1525, 800), (1700, 750)]),
                ('point', through + [(turn, [(1175, 450), (1875, 450), (1525, 800)])], [(1350, 625), (1700, 625)]),
                ('stem_extended', through + [(turn, 1450, 300, 1600, 1150)], []),
            ]
            # A turn whose crossbar is as thick as the turn is wide, or thicker, has no end inside the plate.
            variants += [(f'thick_turn_{top}', support + landings(turn_ports) + [
                (plate, 850, 0, 2250, 1100), (turn, 1150, -250, 1300, 400), (turn, 1650, -250, 1800, 400),
                (turn, 1150, 200, 1800, top)], []) for top in (850, 1000)]
            partial_turn_ports = ([(950, 300), (1600, 150), (2200, 300)] if turn == 'poly'
                                  else [(1300, -150), (1900, -150)])
            for inset in (200, 202.5, 225, 250):
                variants.append((f'partial_turn_{inset}', support + landings(partial_turn_ports) + [
                    (plate, 850, 0, 2250, 1100), (turn, 1100, -250, 1500, 600),
                    (turn, 1700, -250, 2100, 600), (turn, 1100 + inset, 400, 2100 - inset, 850)], []))
            # A recess in the far wall of the bar must not hide the 400 nm wide branch above it. The recess is
            # 150 nm wide and 2.5 nm or 100 nm deep in a 300 nm bar, or 200 nm wide and 75 nm deep in a 200 nm bar,
            # or 150 nm wide and 250 nm deep in a 400 nm bar under a branch that rises 200 nm, or 250 nm as the
            # recess does.
            for label, low, high, start, stop, ceiling, tops in (
                ('shallow', 150, 450, 1450, 1600, 152.5, (850, 997.5)),
                ('deep', 150, 450, 1450, 1600, 250, (850, 997.5)), ('wide', 300, 500, 1425, 1625, 375, (900,)),
                ('low', 150, 550, 1450, 1600, 400, (750, 800)),
            ):
                bar = support + landings([(x, low / 2 if y == 150 else y) for x, y in ports]) + [
                    (plate, 850, 0, 2250, 1000), (turn, left, low, start, high), (turn, start, ceiling, stop, high),
                    (turn, stop, low, 2400, high)]
                variants += [(f'{label}_recess_none', bar, [])] + [
                    (f'{label}_recess_{top}', bar + [(turn, 1325, high - 50, 1725, top)],
                     [(1525, top)] * (top < 1000)) for top in tops + (1150,)]
            # The outer wall of a turn stays clean beside a gap: a thick crossbar that starts 50 nm inside one leg,
            # and a leg whose outer wall steps outwards by 80 nm where its inner wall steps by 50, 77.5 or 80 nm.
            for label, boxes in [
                ('stepped_thick_turn', [(1150, -250, 1300, 400), (1650, -250, 1800, 400), (1200, 200, 1800, 850)]),
            ] + [(f'stepped_leg_turn_{inner}', [(1150, -250, 1300, 750), (1650, -250, 1800, 400),
                                                (inner, 300, 1880, 750), (1150, 600, 1880, 750)])
                 for inner in (1700, 1727.5, 1730)]:
                variants.append((label, support + landings(turn_ports) + [(plate, 850, 0, 2250, 1100)]
                                 + [(turn, *box) for box in boxes], []))
            # A 350 nm wide spur on a through bar stays an end when two legs leave the far wall and reach 2.5 nm
            # under its corners, or stop at its sides. The bar and its legs alone, and the extended spur, are clean.
            # The same holds when the bar has no right arm and turns into the right leg, so that three exits remain.
            # The landing of the missing arm is then left out.
            for label, reach, top in (('none', 2.5, 0), ('900', 2.5, 900), ('aligned', 0, 900), ('1150', 2.5, 1150)):
                for name, right in (('legs', 2400), ('turn', 1800)):
                    kept = [port for port in leg_ports if port[0] < right + 300]
                    variants.append((f'spur_over_{name}_{label}', support + landings(kept) + [
                        (plate, 850, 0, 2250, 1000), (turn, left, 350, right, 500),
                        (turn, 1150, -250, 1300 + reach, 400), (turn, 1650 - reach, -250, 1800, 400)]
                        + [(turn, 1300, 450, 1650, top)] * (top > 0), [(1475, top)] * (0 < top < 1000)))
            # The right leg widens below its junction with the bar and spur.
            tall_support = [(layer, x1, y1, x2, y2 + 1000) if layer in ('pwell', 'nimplant', 'vtg')
                            else (layer, x1, y1, x2, y2) for layer, x1, y1, x2, y2 in support]
            tall_ports = ([(710, 425), (1050, 1750), (2000, 1750), (1400, 150), (1000, 150), (2050, 150)]
                          if turn == 'poly' else [(775, 425), (1050, 1750), (1225, -150), (1725, -150)])
            for landing_left in (1500, 1497.5):
                stepped = tall_support + landings(tall_ports) + [
                    (plate, 850, 0, 2250, 2000), (turn, left, 350, 1800, 500),
                    (turn, 1150, -250, 1302.5, 400), (turn, 1647.5, 200, 1800, 400),
                    (turn, landing_left, -250, 1800, 200)]
                for top in (0, 1900, 1997.5, 2150):
                    shapes = stepped + ([(turn, 1300, 450, 1650, top)] if top else [])
                    variants.append((f'spur_over_stepped_leg_{landing_left}_{top}', shapes,
                                     [(1475, top)] if 0 < top < 2000 else []))
            # A step of both walls is no end. A 150 nm bar shifts 50 nm sideways through 150 nm wide runs, and a
            # 150 nm path shifts 30, 120, 142.5 or 150 nm through 3:4 sloped runs, drawn as a polygon or as a path.
            # The outer step alone is an end.
            base = support + landings(ports) + [(plate, 850, 0, 2250, 1000)]
            step = [(turn, 1050, 450, 1850, 500)]
            variants += [
                ('jog', base + step + [(turn, left, 300, 1200, 450), (turn, 1200, 350, 1700, 450),
                                       (turn, 1700, 300, 2400, 450)], []),
                ('jog_outer_only', base + step + [(turn, left, 300, 2400, 450)], [(1450, 500)]),
                ('sloped_path', base + [(turn, [(left, 375), (1275, 375), (1435, 495), (1665, 495), (1825, 375),
                                                (2400, 375)], 150)], [])]
            variants += [(f'sloped_jog_{k}_{low}', base + [(turn, [
                (left, 450), (1250, 450), (1250 + 4 * k, 450 + 3 * k), (1850 - 4 * k, 450 + 3 * k), (1850, 450),
                (2400, 450), (2400, 300), (1800, 300), (1800 - 4 * k, low), (1300 + 4 * k, low),
                (1300, 300), (left, 300)])], [])
                         for k, low in ((10, 330), (40, 415), (47.5, 442.5), (50, 450))]
            for label, geometry, ends in variants:
                for angle in (0, 90, 180, 270):
                    name = f'{turn}_{label}_{angle}'
                    cases.append((name, geometry, (), ()))
                    expected[name] = sorted((rule, end) for end in ends)
                    geometry = [quarter_turn(*shape) for shape in geometry]
                    ends = [(2050 - y, x - 950) for x, y in ends]
        errors = located_errors(doc, cases)
        self.assertEqual(len(cases), 456)
        for name, *_ in cases:
            with self.subTest(coupon=name):
                self.assertEqual(sorted(errors[name]), expected[name])

    def test_buried_spur_and_continuous_roof(self):
        doc = dict(load_tech(), kit_version=(6, 0))
        support = [('pwell', 0, -500, 3000, 2600), ('nimplant', 650, -300, 2550, 2300),
                   ('vtg', 750, -200, 2450, 2200), ('active', 300, 150, 500, 350),
                   ('pimplant', 200, 50, 600, 450)]
        cases, expected = [], {}

        def place(label, boxes, ports, tip=None):
            shapes = support + [(plate, 850, 0, 2250, 2000)] + [(drawn, *box) for box in boxes]
            shapes += [(layer, x - half, y - half, x + half, y + half)
                       for x, y in [(400, 250)] + ports for layer, half in (('contact', 32.5), ('metal1', 75))]
            markers = [(rule, tip)] if tip else []
            for case, rotated in rotated_box_coupons(f'{drawn}_{label}', shapes, (1500, 1050), markers):
                cases.append(case)
                expected[case[0]] = rotated

        for drawn, plate, rule, left, spur_ports, turn_ports in (
            ('poly', 'active', 'POLY.3', 625,
             [(710, 425), (1050, 1750), (2000, 1750), (1400, 150), (1000, 150), (2050, 150)],
             [(950, 300), (1600, 150), (2200, 300)]),
            ('active', 'poly', 'POLY.4', 700, [(775, 425), (1050, 1750), (1225, -150), (1725, -150)],
             [(1300, -150), (1900, -150)]),
        ):
            for reach in (2.5, 72.5, 75, 77.5, 100):
                bar = [(left, 350, 1800, 500), (1150, -250, 1302.5, 400), (1650 - reach, -250, 1800, 400)]
                for top in (0, 1900, 1997.5, 2150):
                    boxes = bar + ([(1300, 450, 1650, top)] if top else [])
                    place(f'spur_{reach}_{top}', boxes, spur_ports, (1475, top) if 0 < top < 2000 else None)

            for height, insets in ((600, (200, 202.5, 225, 250, 300, 302.5)), (750, (200, 225, 227.5, 250))):
                legs = [(1100, -250, 1500, height), (1700, -250, 2100, height)]
                for inset in insets:
                    boxes = legs + [(1100 + inset, 400, 2100 - inset, 850)]
                    place(f'turn_{height}_{inset}', boxes, turn_ports)
                # The left leg turns out of the side of the plate below the gap head.
                bent = [(left, 150, 1500, 375), (1100, 150, 1500, height), legs[1], (1325, 400, 1875, 850)]
                bent_ports = ([(710, 250), (950, 525), (1600, 150), (2200, 300)] if drawn == 'poly'
                              else [(775, 250), (1900, -150)])
                place(f'bent_turn_{height}', bent, bent_ports)

        errors = located_errors(doc, cases)
        self.assertEqual(len(cases), 256)
        for name, *_ in cases:
            with self.subTest(coupon=name):
                self.assertEqual(errors[name], expected[name])

    def test_buried_spur_with_remote_arm_bend(self):
        doc = dict(load_tech(), kit_version=(6, 0))
        support = [('pwell', 0, -500, 3600, 2600), ('nimplant', 650, -300, 3300, 2300),
                   ('vtg', 750, -200, 3200, 2200), ('active', 300, 150, 500, 350),
                   ('pimplant', 200, 50, 600, 450)]
        cases, expected = [], {}
        for drawn, plate, rule, left, ports in (
            ('poly', 'active', 'POLY.3', 625,
             [(710, 275), (1850, 1750), (2800, 1750), (2200, 150), (1700, 150), (2850, 150)]),
            ('active', 'poly', 'POLY.4', 700, [(775, 275), (1850, 1750), (2025, -150), (2525, -150)]),
        ):
            base = support + [(plate, 850, 0, 3050, 2000)]
            base += [(layer, x - half, y - half, x + half, y + half)
                     for x, y in [(400, 250)] + ports for layer, half in (('contact', 32.5), ('metal1', 75))]
            base += [(drawn, 1300, 200, 1450, 500), (drawn, 1300, 350, 2600, 500),
                     (drawn, 1950, -250, 2102.5, 400), (drawn, 2447.5, -250, 2600, 400)]
            # Move only the top of the left arm across the 350 nm gap head.
            for height in (352.5, 350, 347.5):
                for top in (0, 1900, 1997.5, 2150):
                    shapes = base + [(drawn, left, 200, 1450, height)]
                    if top:
                        shapes.append((drawn, 2100, 450, 2450, top))
                    markers = [(rule, (2275, top))] if 0 < top < 2000 else []
                    label = f'{drawn}_arm_{height}_spur_{top}'
                    for case, rotated in rotated_box_coupons(label, shapes, (1800, 1050), markers):
                        cases.append(case)
                        expected[case[0]] = rotated
        errors = located_errors(doc, cases)
        self.assertEqual(len(cases), 96)
        for name, *_ in cases:
            with self.subTest(coupon=name):
                self.assertEqual(errors[name], expected[name])

    def test_buried_spur_with_direct_arm_junction(self):
        doc = dict(load_tech(), kit_version=(6, 0))
        support = [('pwell', 0, -500, 3600, 2600), ('nimplant', 650, -300, 3300, 2300),
                   ('vtg', 750, -200, 3200, 2200), ('active', 300, 150, 500, 350),
                   ('pimplant', 200, 50, 600, 450)]
        # The 800 nm tip rises only 300 nm above the bar, so it exercises the fork check.
        for heights, tops in (((347.5, 350, 352.5, 500), (0, 1900, 1997.5, 2150)),
                              ((None,), (0, 1900, 1997.5, 2150)), ((347.5, 350), (800, 900))):
            cases, expected = [], {}
            for drawn, plate, rule, left, side_port, ports in (
                ('poly', 'active', 'POLY.3', 625, (710, 275),
                 [(1850, 1750), (2800, 1750), (2200, 150), (1700, 75), (2850, 150)]),
                ('active', 'poly', 'POLY.4', 700, (775, 275),
                 [(1850, 1750), (2025, -150), (2525, -150)]),
            ):
                base = support + [(plate, 850, 0, 3050, 2000), (drawn, 1950, -250, 2102.5, 500),
                                  (drawn, 1950, 350, 2600, 500), (drawn, 2447.5, -250, 2600, 400)]
                for height in heights:
                    # The arm can share a leg below the gap head or be absent, leaving just the turn.
                    arm = [(drawn, left, 200, 2050, height)] if height is not None else []
                    landings = [(layer, x - half, y - half, x + half, y + half)
                                for x, y in [(400, 250)] + ports + ([side_port] if arm else [])
                                for layer, half in (('contact', 32.5), ('metal1', 75))]
                    for top in tops:
                        spur = [(drawn, 2100, 450, 2450, top)] if top else []
                        markers = [(rule, (2275, top))] if 0 < top < 2000 else []
                        label = f'{drawn}_direct_arm_{height}_spur_{top}'
                        for case, rotated in rotated_box_coupons(
                            label, base + arm + landings + spur, (1800, 1050), markers
                        ):
                            cases.append(case)
                            expected[case[0]] = rotated
            errors = located_errors(doc, cases)
            self.assertEqual(len(cases), 8 * len(heights) * len(tops))
            for name, *_ in cases:
                with self.subTest(coupon=name):
                    self.assertEqual(errors[name], expected[name])

    def test_buried_spur_with_widened_turn_leg(self):
        doc = dict(load_tech(), kit_version=(6, 0))
        support = [('pwell', 0, -500, 3600, 2600), ('nimplant', 650, -300, 3300, 2300),
                   ('vtg', 750, -200, 3200, 2200), ('active', 300, 150, 500, 350),
                   ('pimplant', 200, 50, 600, 450)]
        cases, expected = [], {}
        for drawn, plate, rule in (('poly', 'active', 'POLY.3'), ('active', 'poly', 'POLY.4')):
            for left in (1100, 1197.5, 1200, 1202.5, 1950):
                landing_x = 950 if left == 1100 else 1050
                ports = ([(landing_x, 1750), (2800, 1750), (2200, 150), (landing_x, 150), (2850, 150)]
                         if drawn == 'poly' else [(landing_x, 1750), (2025, -150), (2525, -150)])
                landings = [(layer, x - half, y - half, x + half, y + half)
                            for x, y in [(400, 250)] + ports for layer, half in (('contact', 32.5), ('metal1', 75))]
                base = support + landings + [(plate, 850, 0, 3050, 2000), (drawn, left, -250, 2102.5, 500),
                                             (drawn, left, 350, 2600, 500), (drawn, 2447.5, -250, 2600, 400)]
                # Vary the distant leg edge while the cut and tip stay fixed.
                for top in (None, 1897.5, 1900, 1902.5, 1997.5, 2150):
                    spur = [(drawn, 2100, 450, 2450, top)] if top is not None else []
                    markers = [(rule, (2275, top))] if top is not None and top < 2000 else []
                    label = f'{drawn}_turn_leg_{left}_spur_{top}'
                    for case, rotated in rotated_box_coupons(label, base + spur, (1800, 1050), markers):
                        cases.append(case)
                        expected[case[0]] = rotated
        errors = located_errors(doc, cases)
        self.assertEqual(len(cases), 240)
        for name, *_ in cases:
            with self.subTest(coupon=name):
                self.assertEqual(errors[name], expected[name])

    def test_live_coupons(self):
        doc = load_tech()
        cases = list(coupons())
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            layout = out / 'coupons.gds'
            write_coupons(layout, doc, cases)
            for column, version in enumerate(((5, 5), (6, 0)), start=2):
                run_doc = dict(doc, kit_version=version)
                deck = generate(out, doc=run_doc) / 'drc/zpdk45.drc'
                report = out / 'coupons.lyrdb'
                self.assertEqual(invoke(deck, layout, report)['version'], '0.30.7')
                totals, warnings = report_counts(report, run_doc)
                counts = coupon_markers(report, cases, extra_errors=totals.keys() - warnings)
                for case in cases:
                    name = case[0]
                    with self.subTest(version=version, coupon=name):
                        if name == 'identical_gate':
                            self.assertEqual(counts[name], Counter({'POLY.3': 4, 'POLY.4': 4}))
                        elif name.startswith(('diagonal_gate_', 'corner_tip_', 'channel_')):
                            self.assertEqual(counts[name], Counter(case[column]))
                        else:
                            self.assertEqual(set(counts[name]), set(case[column]), counts[name])
