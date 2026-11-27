# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Effective DRC inputs, cache and independent marker coupon measurements."""
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from generators.klayout import release

from checks.drc.hvt import public_cases, rule_nm
from generators.klayout import generate
from generators.pcells.hvt_rules import load_rules
from tools.zpdk45_drc import deck


def grid_step_nm(doc):
    return rule_nm(next(rule for rule in doc['rules.json']['rules'] if rule['id'] == 'GRID.1'))


class ThresholdDeckTests(unittest.TestCase):
    def test_oxide_free_bevel_family(self):
        from collections import defaultdict
        from tests.test_thkox_drc import dbu_points, slanted_core_cases
        cases = list(slanted_core_cases())
        _, review, expected = cases[0]
        self.assertEqual(review[-1][1][3:5], dbu_points([(225, 995), (130, 1005)]))
        self.assertEqual(expected, set())
        self.assertEqual(len({name for name, _, _ in cases}), 99)
        self.assertEqual(sum(ids == {'PRJ.VT.1'} for _, _, ids in cases), 38)
        verdicts = defaultdict(set)
        for _, shapes, ids in cases:
            self.assertNotIn('thkox', {layer for layer, _ in shapes})
            verdicts[shapes[0][0]].add(frozenset(ids))
        self.assertEqual(set(verdicts), {'pwell', 'nwell'})
        for results in verdicts.values():
            self.assertEqual(results, {frozenset(), frozenset({'PRJ.VT.1'})})

    def assert_report_title(self, generated):
        major, minor = generate.KIT_RELEASE
        report_lines = [line for line in generated.splitlines() if line.startswith('report(')]
        self.assertEqual(report_lines, [f'report("zpdk45 v{major}.{minor} DRC", $report)'])

    def test_reached_ids_and_severity(self):
        source = generate.ROOT / 'tech'
        expected = load_rules().rules
        doc = generate.load_tech(source)
        selection = release.Projection(source)
        if not selection.oxide:
            for row in json.loads((source/'thkox.json').read_text())['rules']:
                expected.pop(row['id'])
        reached = {row['id']: row for row in generate.reached_rules(doc)}
        self.assertEqual(reached.keys(), expected.keys())
        self.assertNotIn('PRJ.VTG.1', reached)
        self.assertEqual({rid for rid, rule in reached.items() if generate.rule_severity(rule) == 'warning'},
                         {'PRJ.DENSITY.1', 'PRJ.DENSITY.2'})
        generated = generate.render(doc)['drc/zpdk45.drc']
        self.assert_report_title(generated)
        for name in ('hvt.json', 'rules.json'):
            digest = generate.fingerprint(selection.data[name])
            self.assertIn(f'# INPUT_SHA256 {name} {digest}', generated)
        for row in doc['hvt.json']['rules']:
            effective = reached[row['id']].copy()
            if row['id'] == 'PRJ.VT.1' and selection.oxide:
                self.assertEqual(effective.pop('io_policy'), json.loads((source/'thkox.json').read_text()))
            self.assertEqual(effective, dict(row, applies_from='v1.1'))

    def test_report_title_rejects_wrong_title(self):
        generated = generate.render(generate.load_tech())['drc/zpdk45.drc']
        self.assert_report_title(generated)
        report_line = next(line for line in generated.splitlines() if line.startswith('report('))
        wrong_title = generated.replace(report_line, 'report("Wrong title", $report)', 1)
        with self.assertRaises(AssertionError):
            self.assert_report_title(wrong_title)

    def test_render_and_audit_follow_the_supplied_extension(self):
        doc = generate.load_tech()
        original = generate.render(doc)
        width = next(rule for rule in doc['hvt.json']['rules'] if rule['kind'] == 'width')
        width['value'] += grid_step_nm(doc)
        with self.assertRaises(ValueError):
            generate.audit(original, doc)
        updated = generate.render(doc)['drc/zpdk45.drc']
        self.assertIn(f"vth.width({generate.um(width['value'])})", updated)

    def test_cache_rebuilds_on_each_dimension_and_on_metadata_alone(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tech = root/'alternate-inputs'
            shutil.copytree(generate.ROOT/'tech', tech)
            extension = tech/'hvt.json'
            data = json.loads(extension.read_text())
            path, doc = deck(root/'cache', tech)
            step = grid_step_nm(doc)
            previous = path.read_text()
            for rule in data['rules']:
                if rule['unit'] != 'nm':
                    continue
                rule['value'] += step
                extension.write_text(json.dumps(data))
                path, doc = deck(root/'cache', tech)
                current = path.read_text()
                line = next(line for line in current.splitlines() if f'errors.output("{rule["id"]}"' in line)
                self.assertIn(generate.um(rule['value']), line)
                self.assertNotEqual(current, previous)
                self.assertEqual(current, generate.render(doc)['drc/zpdk45.drc'])
                previous = current
            data['rules'][0]['provenance']['justification'] += ' Changed input.'
            extension.write_text(json.dumps(data))
            path, _ = deck(root/'cache', tech)
            changed_lines = [(a, b) for a, b in zip(previous.splitlines(), path.read_text().splitlines(), strict=True)
                             if a != b]
            self.assertEqual(len(changed_lines), 1)
            self.assertTrue(all(line.startswith('# INPUT_SHA256 hvt.json ') for line in changed_lines[0]))

            # A formerly valid cached deck must not mask an unusable rule file.
            data['rules'][0]['value'] += step / 2
            extension.write_text(json.dumps(data))
            with self.assertRaises(ValueError):
                deck(root/'cache', tech)
            extension.unlink()
            with self.assertRaises(FileNotFoundError):
                deck(root/'cache', tech)


class ThresholdCouponTests(unittest.TestCase):
    def setUp(self):
        doc = generate.load_tech()
        self.dimensions = {rule['kind']: rule_nm(rule) for rule in doc['hvt.json']['rules']
                           if rule['value'] is not None}
        self.step = grid_step_nm(doc)
        self.cases = {bad: {c['case_id']: c for c in public_cases(doc, bad)} for bad in (False, True)}

    def boxes(self, bad, name, layer):
        return [s[1:] for s in self.cases[bad][name]['shapes'] if s[0] == layer]

    def test_frozen_rule_values_pin(self):
        self.assertEqual((self.dimensions, self.step), ({'width': 70, 'space': 20, 'enclosure': 10}, 2.5))

    def test_dimensions_at_and_one_grid_below_the_rule_limits(self):
        width = self.dimensions['width']
        gap = self.dimensions['space']
        margin = self.dimensions['enclosure']
        for bad, short in ((False, 0), (True, self.step)):
            with self.subTest(bad=bad):
                marker, = self.boxes(bad, 'PRJ.VTH.1', 'vth')
                self.assertEqual(marker[2]-marker[0], width-short)
                for suffix, peer in (('', 'vth'), ('.unlike', 'vtg')):
                    case = 'PRJ.VTH.2'+suffix
                    first = self.boxes(bad, case, 'vth')[0]
                    second = self.boxes(bad, case, peer)[-1]
                    self.assertEqual(second[0]-first[2], gap-short)
                for i, edge in enumerate(('left', 'bottom', 'right', 'top')):
                    case = 'PRJ.VTH.3.'+edge
                    marker, = self.boxes(bad, case, 'vth')
                    poly = self.boxes(bad, case, 'poly')[0]
                    active = self.boxes(bad, case, 'active')[0]
                    margins = [poly[0]-marker[0], active[1]-marker[1],
                               marker[2]-poly[2], marker[3]-active[3]]
                    self.assertEqual(margins[i], margin-short)
                    self.assertEqual(min(margins), margin-short)

    def test_whole_marker_swap_moves_only_the_layer(self):
        mixed = self.cases[False]['PRJ.VT.1']['shapes']
        swapped = self.cases[False]['PRJ.VT.1.swap']['shapes']
        self.assertEqual(sum(s[0] == 'vth' for s in mixed), 1)
        self.assertEqual(swapped, [('vtg', *s[1:]) if s[0] == 'vth' else s for s in mixed])

    def test_split_covers_the_gate_in_union(self):
        case = 'PRJ.VT.1.split'
        lower, = self.boxes(True, case, 'vth')
        upper = self.boxes(True, case, 'vtg')[-1]
        active = self.boxes(True, case, 'active')[0]
        poly = self.boxes(True, case, 'poly')[0]
        self.assertLessEqual(lower[1], active[1])
        self.assertLess(active[1], lower[3])
        self.assertEqual(lower[3], upper[1])
        self.assertLess(upper[1], active[3])
        self.assertLessEqual(active[3], upper[3])
        for marker in (lower, upper):
            self.assertLessEqual(marker[0], poly[0])
            self.assertGreaterEqual(marker[2], poly[2])
        self.assertEqual(self.cases[True][case]['expected'], ['PRJ.VT.1', 'PRJ.VTH.2'])
