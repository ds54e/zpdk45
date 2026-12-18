# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Live DRC controls for abutting masks, body contacts and well potentials."""
import hashlib
from pathlib import Path
import tempfile
import unittest

import klayout.db as db

from checks.drc.fixtures import case, write_layout
from checks.drc.runtime import invoke, items
from checks.drc.verify import marker_center, verify
from generators.klayout.generate import generate, load_tech, render
from tests.test_drc_overlap_and_well_netter import LEGACY_DIGESTS


def contact(x, y):
    return [('contact', x - 32.5, y - 32.5, x + 32.5, y + 32.5),
            ('metal1', x - 50, y - 50, x + 50, y + 50)]


def tap_pair(polarity, gap, bridge):
    """Separate metal straps connect each tap to its own field-poly landing."""
    left, right = 250, 750 + gap
    shapes = []
    for x in (left, right):
        shapes += [(polarity + 'well', x - 250, 0, x + 250, 650),
                   (polarity + 'implant', x - 125, 50, x + 125, 300),
                   ('active', x - 75, 100, x + 75, 250),
                   ('metal1', x - 50, 175, x + 50, 475),
                   *contact(x, 175), *contact(x, 475)]
    if bridge == 'open':
        shapes += [('poly', x - 75, 400, x + 75, 550) for x in (left, right)]
    else:
        shapes.append(('poly', left - 75, 400, right + 75, 550))
        if bridge == 'polyres':
            shapes.append(('polyres', 475, 300, 525 + gap, 650))
        if bridge == 'gate':
            shapes.append(('active', 500, 300, 500 + gap, 650))
    return shapes


class ActiveImplantWellTests(unittest.TestCase):
    def check_layouts(self, rules, cases):
        # Keep rows farther apart than two tap radii so reach cannot leak between cases.
        pitch_um = 50
        doc = dict(load_tech(), kit_version=(6, 0))
        layout = db.Layout()
        unit = doc['layers.json']['database_unit_nm']['value']
        layout.dbu = unit / 1000
        layers = {row['name']: layout.layer(row['gds_layer'], row['purposes']['drawing'])
                  for row in doc['layers.json']['layers']}
        top = layout.create_cell('TOP')
        for index, (_, shapes, _) in enumerate(cases):
            offset = index * pitch_um * 1000
            for name, x1, y1, x2, y2 in shapes:
                box = db.Box(*(round(v / unit) for v in (x1, y1 + offset, x2, y2 + offset)))
                top.shapes(layers[name]).insert(box)
        found = [set() for _ in cases]
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            path, report = out / 'cases.gds', out / 'cases.lyrdb'
            layout.write(str(path))
            deck = generate(out, doc=doc) / 'drc/zpdk45.drc'
            self.assertEqual(invoke(deck, path, report)['version'], '0.30.7')
            for marker in items(report):
                if marker['rule'] in rules:
                    _, y = marker_center(marker)
                    index = round(y / pitch_um)
                    self.assertIn(index, range(len(cases)))
                    found[index].add(marker['rule'])
        for (label, _, expected), observed in zip(cases, found):
            with self.subTest(case=label):
                self.assertEqual(observed, expected)

    def test_abutting_wells(self):
        wells = [('pwell', -500, -200, 0, 400), ('nwell', 0, -200, 500, 400)]
        both = {'ACTIVE.3', 'ACTIVE.4'}
        self.check_layouts(both, [
            ('near', wells + [('active', 10, 0, 210, 200)], {'ACTIVE.3'}),
            ('limit', wells + [('active', 55, 0, 255, 200)], set()),
            ('straddling', wells + [('active', -100, 0, 100, 200)], both),
            ('merged', wells + [('active', -100, 0, 0, 200), ('active', 0, 0, 100, 200)], both),
            ('outside', [('active', 0, 0, 200, 200)], both),
        ])

    def test_gate_and_source_implants(self):
        mos = [('pwell', -500, -300, 500, 500), ('active', -300, 0, 300, 200),
               ('poly', 0, -100, 100, 300), ('vtg', -150, -150, 250, 350)]
        both = {'IMPLANT.1', 'PRJ.IMPLANT.1'}
        cases = []
        for edge, expected in ((0, both), (-65, {'IMPLANT.1'}), (-70, set())):
            implants = [('pimplant', -400, -100, edge, 300), ('nimplant', edge, -100, 400, 300)]
            cases.append((f'butted at {edge}', mos + implants + contact(-200, 100), expected))
        cases += [
            ('gate slit', mos + [('nimplant', -400, -100, 45, 300),
                                 ('nimplant', 55, -100, 400, 300)], {'IMPLANT.1'}),
            ('split gate', mos + [('pimplant', -400, -100, 50, 300),
                                  ('nimplant', 50, -100, 400, 300)], {'IMPLANT.1'}),
            ('uncovered source', mos + [('nimplant', -100, -100, 400, 300)], {'PRJ.IMPLANT.1'}),
        ]
        self.check_layouts(both, cases)

    def test_only_contacted_taps_count(self):
        both = {'PRJ.WELL.TAP.1', 'PRJ.WELL.TAP.2'}
        cases = []
        for well, channel in (('p', 'n'), ('n', 'p')):
            mos = [(well + 'well', -26500, -300, 800, 500),
                   ('active', 0, 0, 500, 200), ('poly', 200, -100, 300, 300),
                   ('vtg', 100, -100, 400, 300), (channel + 'implant', -100, -100, 600, 300)]
            # The remote tap's right edge is 25.885 um from the nearest diffusion.
            mos += [('active', -26000, 0, -25885, 200), (well + 'implant', -26050, -50, -25835, 250)]
            near = [('active', -1200, 0, -1085, 200), (well + 'implant', -1250, -50, -1035, 250)]
            remote = mos + contact(-25942.5, 100)
            cases += [(well + ' floating', mos + near, both),
                      (well + ' remote', remote + near, {'PRJ.WELL.TAP.1'}),
                      (well + ' near', remote + near + contact(-1142.5, 100), set())]
            # The near tap ends at (-1085, 200). On shared active, the cut
            # lands wholly in the opposite implant, even at the common edge.
            butted = remote + [('active', -1200, 0, -850, 300),
                               (well + 'implant', -1250, -50, -1085, 200),
                               (channel + 'implant', -1085, -50, -800, 350),
                               (channel + 'implant', -1250, 200, -1085, 350)]
            for label, y in (('edge', 100), ('corner', 232.5)):
                cut = contact(-1052.5, y)
                cases.append((well + ' ' + label, mos + near + cut, both))
                cases.append((well + ' butted ' + label, butted + cut, {'PRJ.WELL.TAP.1'}))
        self.check_layouts(both, cases)

    def test_tap_distance_and_island_controls(self):
        doc = dict(load_tech(), kit_version=(6, 0))
        rules = {r['id']: r for r in doc['rules.json']['rules']}
        reach, island = 'PRJ.WELL.TAP.1', 'PRJ.WELL.TAP.2'
        variants = ((reach, (None, 'N2', 'N4', 'N5')), (island, (None, 'N2', 'MULTI')))
        cases = [case(rules[rule], bad=True, doc=doc, variant=label)
                 for rule, labels in variants for label in labels]
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            layout, report = out / 'taps.gds', out / 'taps.lyrdb'
            locations = write_layout(cases, layout, doc)
            deck = generate(out, doc=doc) / 'drc/zpdk45.drc'
            invoke(deck, layout, report)
            observed = verify(items(report), locations)
            for sample in cases:
                self.assertEqual(observed[sample['case_id']], [sample['rule']])

            # A missing contact would still fail with 10% more reach on the same layout.
            rules[reach]['value'] = rules[reach]['value'] * 11 // 10
            deck = generate(out, doc=doc) / 'drc/zpdk45.drc'
            invoke(deck, layout, report)
            # Only the three separate-island fixtures may still have markers.
            verify(items(report), [loc for loc in locations if loc['rule'] == island])

    def test_well_potential_through_plain_field_poly(self):
        cases = []
        for polarity in ('n', 'p'):
            for gap, bridge, expected in ((150, 'plain', set()), (130, 'plain', {'WELL.3'}),
                                          (150, 'open', {'WELL.2'}), (150, 'polyres', {'WELL.2'}),
                                          (150, 'gate', {'WELL.2'})):
                cases.append(((polarity, gap, bridge), tap_pair(polarity, gap, bridge), expected))
        self.check_layouts({'WELL.2', 'WELL.3'}, cases)

    def test_pre_6_decks(self):
        doc = load_tech()
        for version in ((4, 0), (4, 5), (5, 0), (5, 5)):
            with self.subTest(version=version):
                deck = render(dict(doc, kit_version=version))['drc/zpdk45.drc']
                self.assertEqual(hashlib.sha256(deck.encode()).hexdigest(), LEGACY_DIGESTS[version])
                for term in ('contacted_ntap', 'contacted_ptap', 'field_poly - polyres',
                             '(active & nwell).sized(', 'nimplant.enclosing((gate & nimplant)'):
                    self.assertNotIn(term, deck)
