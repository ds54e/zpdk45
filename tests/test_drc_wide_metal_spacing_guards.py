# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Live DRC controls for wide-metal spacing beside branches, jogs and steps."""
import hashlib
from pathlib import Path
import tempfile
import unittest

import klayout.db as db

from checks.drc.runtime import invoke, items
from checks.drc.verify import marker_center, verify
from generators.klayout.generate import audit, generate, load_tech, render
from tests.test_drc_overlap_and_well_netter import LEGACY_DIGESTS

PITCH_UM = 50
M16 = 'METAL1.6'
M19 = 'METAL1.9'

W6 = (0, 0, 272.5, 400)
N6 = (342.5, 0, 407.5, 400)
WB = (0, 0, 272.5, 500)
NB = (540, 0, 605, 500)
W9 = (0, 0, 1502.5, 5000)
N9 = (2502.5, 0, 2567.5, 5000)
NB9 = (2950, 0, 3015, 6000)


def metal(*boxes):
    return [('metal1', *box) for box in boxes]


class WideMetalSpacingTests(unittest.TestCase):
    def count(self, cases):
        """Return the number of markers of each wide-spacing rule in every case."""
        doc = dict(load_tech(), kit_version=(6, 0))
        layout = db.Layout()
        unit = doc['layers.json']['database_unit_nm']['value']
        layout.dbu = unit / 1000
        layers = {row['name']: layout.layer(row['gds_layer'], row['purposes']['drawing'])
                  for row in doc['layers.json']['layers']}
        top = layout.create_cell('TOP')
        for index, (_, shapes) in enumerate(cases):
            for name, x1, y1, x2, y2 in shapes:
                offset = index * PITCH_UM * 1000
                top.shapes(layers[name]).insert(db.Box(*(round(v / unit) for v in (x1, y1 + offset, x2, y2 + offset))))
        found = [{} for _ in cases]
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            path, report = out / 'cases.gds', out / 'cases.lyrdb'
            layout.write(str(path))
            deck = generate(out, doc=doc) / 'drc/zpdk45.drc'
            self.assertEqual(invoke(deck, path, report)['version'], '0.30.7')
            for marker in items(report):
                if marker['rule'] in (M16, M19):
                    _, y = marker_center(marker)
                    index = round(y / PITCH_UM)
                    self.assertIn(index, range(len(cases)))
                    found[index][marker['rule']] = found[index].get(marker['rule'], 0) + 1
        return found

    def check(self, cases):
        for (label, _, rule, violates), seen in zip(cases, self.count([(a, b) for a, b, _, _ in cases])):
            with self.subTest(case=label):
                self.assertEqual(bool(seen.get(rule)), violates, seen)
                self.assertEqual(set(seen) - {rule}, set(), seen)

    def test_narrow_branch_keeps_the_wide_edge(self):
        base6, base9 = metal(W6, N6), metal(W9, N9)
        self.check([
            ('a0 plain', base6, M16, True),
            ('a1 tee on the far side', base6 + metal((-1000, 167.5, 0, 232.5)), M16, True),
            ('a2 plain', base9, M19, True),
            ('a3 stub below', base9 + metal((0, -2000, 65, 0)), M19, True),
            ('L corner at the top', base6 + metal((0, 400, 65, 1000), (0, 935, 600, 1000)), M16, True),
            ('stub on the facing side', base6 + metal((272.5, 167.5, 342.5 - 0.5, 232.5)), M16, True),
        ])

    def test_fragmented_run_is_summed(self):
        base, big = metal(WB, NB), metal((0, 0, 1600, 6000), NB9)
        self.check([
            ('b0 plain', base, M16, True),
            ('b1 landing pad', base + metal((505, 182.5, 540, 317.5)), M16, True),
            ('b2 plain', big, M19, True),
            ('b3 width step', metal((0, 0, 1600, 3000), (0, 3000, 1550, 6000), NB9), M19, True),
            ('2.5 nm jog', metal(W6, (342.5, 0, 407.5, 200), (340, 200, 405, 400)), M16, True),
            # Each half is 280 nm long, below the 300 nm limit, and still holds a 270.5 nm square.
            ('2.5 nm jog in the wide wire',
             metal((0, 0, 272.5, 280), (2.5, 280, 275, 560), (342.5, 0, 407.5, 560)), M16, True),
        ])

    def test_strict_boundaries_and_separate_neighbours(self):
        self.check([
            ('width equals limit', metal((0, 0, 270, 500), (535, 0, 600, 500)), M16, False),
            ('width above limit', metal((0, 0, 270.5, 500), (535.5, 0, 600.5, 500)), M16, True),
            ('run equals limit', metal((0, 0, 272.5, 300), (540, 0, 605, 300)), M16, False),
            ('run above limit', metal((0, 0, 272.5, 300.5), (540, 0, 605, 300.5)), M16, True),
            ('gap equals limit', metal(WB, (542.5, 0, 607.5, 500)), M16, False),
            ('gap below limit', metal(WB, (542, 0, 607, 500)), M16, True),
            ('neighbour beside the narrow stub only',
             metal((0, 0, 272.5, 400), (0, -500, 65, 0), (165, -500, 230, -100)), M16, False),
            ('short neighbours on opposite sides',
             metal(W6, (342.5, 100, 407.5, 300), (-135, 100, -70, 300)), M16, False),
            ('two short neighbours on one side',
             metal(W6, (342.5, 0, 407.5, 150), (342.5, 250, 407.5, 400)), M16, False),
            ('two neighbours total above the limit on one side, one polygon',
             metal(W6, (342.5, 0, 407.5, 400), (342.5, 400, 407.5, 450)), M16, True),
        ])

    def test_same_polygon_checks_individual_runs_without_summing_short_fragments(self):
        def flip(boxes):
            return metal(*((y1, x1, y2, x2) for x1, y1, x2, y2 in boxes))

        fingers = [(0, 0, 272.5, 400), (342.5, 0, 615, 400)]
        bridge = (0, -100, 615, 0)
        u_return = [(0, 0, 272.5, 400), (342.5, 0, 407.5, 400), (0, -100, 407.5, 0)]
        tee = [(0, 0, 272.5, 1000), (342.5, 0, 407.5, 1000), (272.5, 450, 342.5, 515)]
        # Two 200 nm halves of a 2.5 nm jog: each is below the 300 nm run limit.
        jog = [W6, (342.5, 0, 407.5, 200), (340, 200, 405, 400)]
        joined_jog = jog + [(0, -100, 407.5, 0)]
        shapes = {
            'two fingers on separate polygons': (fingers, 2),
            'two 400 nm fingers joined by a bridge': (fingers + [bridge], 2),
            'straight 400 nm U return': (u_return, 1),
            'tee touching the second leg': (tee, 2),
            'jog halves on a separate polygon': (jog, 2),
            'jog halves joined by a bridge': (joined_jog, 0),
        }
        cases = [(label + suffix, flip(boxes) if suffix else metal(*boxes), want)
                 for label, (boxes, want) in shapes.items() for suffix in ('', ', rotated')]
        for (label, drawing, want), seen in zip(cases, self.count([(a, b) for a, b, _ in cases])):
            with self.subTest(case=label):
                self.assertEqual(seen.get(M16, 0), want, seen)

    def test_inductor_underspaced_wide_metal_gives_eight_markers(self):
        from checks.pcells.inductor import _layout, _wide_space_faults, samples
        from generators.pcells.tapvia import Inputs
        doc = dict(load_tech(), kit_version=(6, 0))
        inputs = Inputs()
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            deck = generate(out, doc=doc) / 'drc/zpdk45.drc'
            for name, rectangles, locations in _wide_space_faults(inputs, list(samples())):
                layout = _layout(db, inputs)
                top = layout.create_cell(name)
                for r in rectangles:
                    top.shapes(layout.layer(r.layer, r.datatype)).insert(db.Box(r.x1, r.y1, r.x2, r.y2))
                path = out / (name + '.gds')
                report = path.with_suffix('.lyrdb')
                layout.write(str(path))
                invoke(deck, path, report)
                markers = [m for m in items(report) if m['rule'] == locations[0][1][0]]
                with self.subTest(case=name):
                    self.assertEqual(len(markers), 8)
                    verify(markers, [dict(rule=case, expected=list(rules),
                                          bbox_um=[x * layout.dbu for x in area])
                                     for case, rules, area in locations])

    def test_pre_6_decks_are_unchanged(self):
        doc = load_tech()
        for version in ((4, 0), (4, 5), (5, 0), (5, 5)):
            with self.subTest(version=version):
                deck = render(dict(doc, kit_version=version))['drc/zpdk45.drc']
                self.assertEqual(hashlib.sha256(deck.encode()).hexdigest(), LEGACY_DIGESTS[version])
                self.assertNotIn('wide_space_v60', deck)
                self.assertIn('.drc(width >', deck)
        six = dict(doc, kit_version=(6, 0))
        outputs = render(six)
        audit(outputs, six)
        deck = outputs['drc/zpdk45.drc']
        self.assertEqual(deck.count('def wide_space_v60'), 1)
        self.assertEqual(deck.count('def wide_space_v60(metal, '), 1)
        rules = [r for r in six['rules.json']['rules'] if r['kind'] == 'wide_space']
        self.assertEqual(len(rules), 34)
        self.assertNotIn('.drc(width >', deck)

