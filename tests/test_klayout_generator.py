# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Generated technology validation; no native tool is imported or executed."""
import copy
from itertools import permutations
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from generators.klayout.generate import audit, generate, gap_reason, load_tech, render, reached_rules, output_rules, tap_kernel_spec, um


class GeneratorTest(unittest.TestCase):
    def setUp(self):
        self.doc = load_tech()
        self.outputs = render(self.doc)

    def test_deterministic_and_all_reached_ids_exactly_once(self):
        audit(self.outputs, self.doc)
        deck = self.outputs['drc/zpdk45.drc']
        expected = {r['id'] for r in reached_rules(self.doc)} | {'FILL.TOUCH'}
        emitted = set(re.findall(r'errors.output\("([^"]+)"', deck))
        gaps = set(re.findall(r'^# UNIMPLEMENTED ([^:]+):', deck, re.M))
        self.assertEqual(expected, emitted | gaps)
        self.assertFalse(emitted & gaps)
        self.assertLessEqual({'PRJ.PAD.1', 'PRJ.PAD.2', 'PRJ.PAD.3'}, emitted)
        self.assertIn('source($input)', deck)
        self.assertIn('$report)', deck)
        for item in self.doc['rules.json']['missing']:
            self.assertIn(item['id'] + ': ' + item['provenance']['reason'], deck)

    def test_release_filter_emits_reached_rules_and_lists_deferred_rules(self):
        source = next(rule for rule in self.doc['rules.json']['rules'] if rule['id'] == 'PRJ.PAD.1')
        controls = (('PRJ.TEST.EARLIER', 'v1.1', True),
                    ('PRJ.TEST.CURRENT', 'v1.2', True), ('PRJ.TEST.LATER', 'v1.10', False),
                    ('PRJ.TEST.UNKNOWN', 'future', False), ('PRJ.TEST.NULL', None, False))
        for identifier, release, _ in controls:
            self.doc['rules.json']['rules'].append(dict(source, id=identifier, applies_from=release))
        with patch('generators.klayout.generate.KIT_RELEASE', (1, 2)):
            outputs = render(self.doc)
            audit(outputs, self.doc)
            reported = {rule['id'] for rule in output_rules(self.doc)}
        deck = outputs['drc/zpdk45.drc']
        header = deck.split('source($input)', 1)[0]
        self.assertIn('errors.output("GRID.1"', deck)  # Defaults to v0.5.
        for identifier, release, reached in controls:
            with self.subTest(release=release):
                self.assertEqual(f'errors.output("{identifier}"' in deck, reached)
                self.assertEqual(identifier in reported, reached)
                self.assertEqual(f'# DEFERRED {identifier}: applies_from {release!r}' in header, not reached)

    def test_rule_severity_uses_latest_entry(self):
        fixture = dict(id='PRJ.TEST.SEVERITY', applies_from='v0.5', kind='width', layers=['pad'], value=40000, unit='nm')
        self.doc['rules.json']['rules'].append(fixture)
        controls = (({}, 'error'),
                    ({'future': 'warning'}, 'error'), ({'v0.8': 'error', 'v1.2': 'warning'}, 'warning'),
                    ({'v1.10': 'error', 'v0.8': 'error', 'v1.2': 'warning'}, 'error'),
                    ({'v1.2': 'error', 'v1.10': 'warning', 'v0.8': 'error'}, 'warning'))
        for entries, severity in controls:
            with self.subTest(entries=entries):
                fixture['severity'] = entries
                deck = render(self.doc)['drc/zpdk45.drc']
                self.assertIn(f'errors.output("PRJ.TEST.SEVERITY", "{severity}: width")', deck)

    def test_density_rules_are_emitted_as_warnings(self):
        deck = self.outputs['drc/zpdk45.drc']
        self.assertIn('errors.output("PRJ.DENSITY.1", "warning: density_min")', deck)
        self.assertIn('errors.output("PRJ.DENSITY.2", "warning: density_max")', deck)

    def test_release_after_all_rule_tags_changes_only_report_title(self):
        deck = self.outputs['drc/zpdk45.drc']
        expected = re.sub(r'(?m)^report\("zpdk45 v[0-9]+\.[0-9]+ DRC", \$report\)$',
                          'report("zpdk45 v99.0 DRC", $report)', deck)
        self.assertNotEqual(deck, expected)
        with patch('generators.klayout.generate.KIT_RELEASE', (99, 0)):
            self.assertEqual(render(self.doc)['drc/zpdk45.drc'], expected)

    def test_all_layer_purposes_and_map(self):
        lyp = ET.fromstring(self.outputs['tech/zpdk45.lyp'])
        expected = {f"{l['name']}.{p}": f"{l['gds_layer']}/{d}@1"
                    for l in self.doc['layers.json']['layers'] for p, d in l['purposes'].items()}
        self.assertEqual({x.findtext('name'): x.findtext('source') for x in lyp}, expected)
        lyt = ET.fromstring(self.outputs['tech/zpdk45.lyt'])
        self.assertEqual(lyt.findtext('dbu'), '0.0005')
        layer_map = lyt.findtext('reader-options/common/layer-map')
        for layer in self.doc['layers.json']['layers']:
            self.assertIn(f"{layer['name']} = input({layer['gds_layer']}, {layer['purposes']['drawing']})", self.outputs['drc/zpdk45.drc'])
            for purpose, datatype in layer['purposes'].items():
                self.assertIn(f"{layer['gds_layer']}/{datatype} : {layer['name']}_{purpose}", layer_map)

    def test_xml_reader_map_requires_wrapped_quoted_expressions(self):
        # Technology XML uses the internal serialized value, not the public
        # LayerMap mapping-file syntax. Pinned source and the native
        # API save/load diagnostic independently establish this grammar.
        lyt = ET.fromstring(self.outputs['tech/zpdk45.lyt'])
        text = lyt.findtext('reader-options/common/layer-map')

        def decode(value):
            if not value.startswith('layer_map(') or not value.endswith(')'):
                raise ValueError('Missing internal layer_map wrapper')
            parsed = {}
            for expression in value[len('layer_map('):-1].split(';'):
                match = re.fullmatch(r"'(\d+)/(\d+) : ([A-Za-z_]\w*) \((\d+)/(\d+)\)'", expression)
                if match is None:
                    raise ValueError('Mapping expression is not separately quoted')
                layer, datatype, name, target_layer, target_datatype = match.groups()
                if (layer, datatype) != (target_layer, target_datatype):
                    raise ValueError('Unexpected target renumbering')
                parsed[(int(layer), int(datatype))] = name
            return parsed

        expected = {(layer['gds_layer'], datatype): f"{layer['name']}_{purpose}"
                    for layer in self.doc['layers.json']['layers'] for purpose, datatype in layer['purposes'].items()}
        self.assertEqual(decode(text), expected)
        expressions = text[len('layer_map('):-1].split(';')
        self.assertEqual(len(expressions), len(expected))
        raw = [expression[1:-1] for expression in expressions]
        with self.assertRaises(ValueError):
            decode(';'.join(raw))
        with self.assertRaises(ValueError):
            decode('\n'.join(raw))
        with self.assertRaises(ValueError):
            decode('layer_map(' + ';'.join(raw) + ')')

    def test_edge_pair_check_results_use_join_not_boolean_or(self):
        deck = self.outputs['drc/zpdk45.drc']
        for identifier in ('IMPLANT.1', 'IMPLANT.2'):
            line = next(line for line in deck.splitlines() if f'errors.output("{identifier}"' in line)
            self.assertIn('.separation(', line)
            self.assertIn('.enclosing(', line)
            self.assertIn(' + ', line)
            self.assertNotIn(' | ', line)

    def test_native_invocation_paths_are_absolute_before_klayout_resolves_them(self):
        from types import SimpleNamespace
        from unittest import mock
        import os
        sys.path.insert(0, str(ROOT / 'checks/drc'))
        import runtime
        from generators.klayout.manifest import validate_manifest
        data = validate_manifest()
        with tempfile.TemporaryDirectory() as directory:
            relative = Path(os.path.relpath(directory))
            expected_report = Path(directory) / 'result.lyrdb'

            def fake_run(command, **kwargs):
                if command[-2:] == ['-b', '-v']:
                    return SimpleNamespace(returncode=0, stdout='KLayout 0.30.7\n', stderr='')
                self.assertTrue(Path(command[3]).is_absolute())
                self.assertIn('input=' + str(Path(directory) / 'input.gds'), command)
                self.assertIn('report=' + str(expected_report), command)
                categories=''.join('<category><name>'+r['id']+'</name></category>' for r in output_rules(self.doc))
                expected_report.write_text('<report-database><categories>'+categories+'</categories><items/></report-database>')
                Path(command[3]).write_text(self.outputs['drc/zpdk45.drc'])
                return SimpleNamespace(returncode=0, stdout='', stderr='')

            with mock.patch.object(runtime, 'identities', return_value=data), mock.patch.object(runtime.subprocess, 'run', side_effect=fake_run):
                result = runtime.invoke(relative / 'deck.drc', relative / 'input.gds', relative / 'result.lyrdb', route='/usr/bin/klayout')
            self.assertTrue(result['report_written'])

    def test_numeric_rules_are_converted_in_executable_checks(self):
        deck = self.outputs['drc/zpdk45.drc']
        for rule in reached_rules(self.doc):
            if gap_reason(rule):
                continue
            lines = deck.splitlines()
            index = next(i for i, line in enumerate(lines) if f'errors.output("{rule["id"]}"' in line)
            metadata = json.loads(lines[index - 1].removeprefix('# CHECK '))
            self.assertEqual(metadata['value'], rule['value'])
            self.assertEqual(metadata['kind'], rule['kind'])
            if rule['unit'] in ('nm', 'pm'):
                if rule['kind'] == 'max_distance':
                    self.assertIn(f"tap_radius = ({um(rule['value'])} / dbu).round", deck)
                else:
                    self.assertIn(um(rule['value'], rule['unit']), lines[index])
            if rule['kind'] == 'wide_space':
                for value in rule['conditions'].values():
                    self.assertIn(um(value), lines[index])
                self.assertIn('projecting >', lines[index])
                self.assertIn('width >', lines[index])
            if rule['kind'] == 'antenna_ratio':
                self.assertIn(str(float(rule['value'])), lines[index])
        self.assertEqual(um(2500, 'pm'), '0.0025')
        self.assertEqual(um(70), '0.07')
        self.assertEqual(um(0), '0.0')
        self.assertIn('warning: density_min', deck)

    def test_mutated_rule_value_is_detected_negative_control(self):
        changed = copy.deepcopy(self.doc)
        rule = next(r for r in changed['rules.json']['rules'] if r['id'] == 'VIA2.1')
        rule['value'] += 5
        with self.assertRaises(ValueError):
            audit(self.outputs, changed)
        changed_output = render(changed)
        self.assertIn('with_bbox_width(0.075)', changed_output['drc/zpdk45.drc'])
        with self.assertRaises(ValueError):
            audit(changed_output, self.doc)

    def test_mutated_layer_is_detected_negative_control(self):
        changed = copy.deepcopy(self.doc)
        changed['layers.json']['layers'][0]['gds_layer'] = 123
        with self.assertRaises(ValueError):
            audit(self.outputs, changed)
        changed_output = render(changed)
        self.assertIn('active = input(123, 0)', changed_output['drc/zpdk45.drc'])
        with self.assertRaises(ValueError):
            audit(changed_output, self.doc)

    def test_artifact_tampering_is_detected(self):
        changed = dict(self.outputs)
        changed['drc/zpdk45.drc'] = changed['drc/zpdk45.drc'].replace('with_bbox_width(0.07)', 'with_bbox_width(0.065)', 1)
        with self.assertRaises(ValueError):
            audit(changed, self.doc)

    def test_mutated_parallel_length_is_detected_negative_control(self):
        changed = copy.deepcopy(self.doc)
        rule = next(r for r in changed['rules.json']['rules'] if r['id'] == 'METAL1.5')
        rule['conditions']['length_gt_nm'] += 5
        with self.assertRaises(ValueError):
            audit(self.outputs, changed)
        self.assertIn('projecting > 0.905', render(changed)['drc/zpdk45.drc'])


    def test_island_declaration_and_controls_detect_missing_taps(self):
        sys.path.insert(0, str(ROOT / 'checks/drc'))
        from fixtures import all_cases, untapped_islands, validate_case
        cases = {(('negative' if bad else 'positive'), c['case_id']): c
                 for bad in (False, True) for c in all_cases(bad, self.doc)}
        for polarity, suffix, count in [('positive', '', 0), ('positive', '.P2', 0), ('positive', '.BARE', 0),
                                        ('positive', '.CHILD', 0), ('negative', '', 1), ('negative', '.N2', 1),
                                        ('negative', '.MULTI', 2), ('negative', '.ISOLATED', 1)]:
            control = cases[polarity, 'PRJ.WELL.TAP.2'+suffix]
            self.assertEqual(len(untapped_islands(control['shapes'], self.doc)), count)
            validate_case(control, self.doc)
        changed = copy.deepcopy(cases['negative', 'PRJ.WELL.TAP.2'])
        changed['expected'] = []
        with self.assertRaises(ValueError):
            validate_case(changed, self.doc)
        control = cases['positive', 'PRJ.WELL.TAP.2']
        no_tap = [s for s in control['shapes'] if s[0] != 'nimplant']
        self.assertEqual(len(untapped_islands(no_tap, self.doc)), 1)
        # Active covered wholly by poly has no sd_active; a bare well is exempt.
        self.assertEqual(untapped_islands([('nwell', 0, 0, 1000, 1000),
                         ('active', 200, 200, 800, 800), ('poly', 200, 200, 800, 800)], self.doc), [])



    def test_output_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            path = generate(directory)
            self.assertEqual(set(str(p.relative_to(path)) for p in path.rglob('*') if p.is_file()), set(self.outputs))
            audit({name: (path / name).read_text() for name in self.outputs}, self.doc)

    def test_built_kit_contains_unmodified_licence_texts(self):
        from generators.klayout.pdk import build
        from tests.test_licence_headers import THIRD_PARTY
        from tests.test_licence_inventory import NOTICE_SEPARATOR

        licence_files = {path.relative_to(ROOT) for path in (ROOT/'LICENSES').rglob('*') if path.is_file()}
        source = (ROOT/'NOTICE').read_bytes()
        headings = re.compile(rf'^{NOTICE_SEPARATOR}\n.+\n{NOTICE_SEPARATOR}$', re.M)
        ncsu = json.loads((ROOT/'sources/ncsu-freepdk45-page.json').read_bytes())['license_statement']
        method = json.loads((ROOT/'models/fit/log/shipped/provenance.json').read_bytes())['method']
        with tempfile.TemporaryDirectory() as directory:
            for selected in ((4, 0), (4, 5), (5, 0), (5, 5), (6, 0)):
                with self.subTest(selected=selected):
                    version = '.'.join(map(str, selected))
                    kit = build(Path(directory)/version, selected=selected)
                    self.assertEqual({path.relative_to(kit) for path in (kit/'LICENSES').rglob('*')
                                      if path.is_file()}, licence_files)
                    for path in (Path('LICENSE'), *sorted(licence_files)):
                        self.assertEqual((kit/path).read_bytes(), (ROOT/path).read_bytes(), str(path))
                    if selected < (5, 5):
                        self.assertEqual((kit/'NOTICE').read_bytes(), source)
                        continue
                    notice = (kit/'NOTICE').read_bytes().decode('utf-8')
                    self.assertEqual(headings.findall(notice), headings.findall(source.decode('utf-8')))
                    words = ' '.join(notice.split())
                    for holder in THIRD_PARTY['NOTICE'][1]:
                        self.assertIn(holder, words)
                    self.assertIn(f'"{ncsu}"', words)
                    self.assertIn(method, words)
                    self.assertTrue(notice.startswith(f'Installed ZPDK45 kit, version {version}\n'))
                    self.assertIn('https://github.com/ds54e/zpdk45', notice)
                    self.assertIn('In the ZPDK45 source repository (not installed in this kit)', notice)
                    self.assertNotRegex(words, r'See (?:models/(?:fit|targets)/|sources/|the source record)')
                    self.assertNotRegex(words, r'The source record (?:gives|lists|quotes)')

    def test_independent_heavy_fixture_catalog_is_complete(self):
        sys.path.insert(0, str(ROOT / 'checks/drc'))
        from fixtures import all_cases, case
        good, bad = all_cases(False, self.doc), all_cases(True, self.doc)
        implemented = {r['id'] for r in reached_rules(self.doc) if not gap_reason(r)}
        self.assertEqual({c['rule'] for c in good}, implemented)
        self.assertEqual({c['rule'] for c in bad}, implemented)
        self.assertEqual([(c['case_id'], c['expected']) for c in good if c['expected']],
                         [('PRJ.WELL.TAP.1.D1', ['PRJ.WELL.TAP.2'])])
        self.assertTrue(all(c['rule'] in c['expected'] for c in bad))
        for cases in (good, bad):
            for item in cases:
                self.assertTrue(item['shapes'])
                for _, x1, y1, x2, y2 in item['shapes']:
                    self.assertLess(x1, x2)
                    self.assertLess(y1, y2)
                    self.assertTrue(0 <= x1 < x2 <= 100000)
                    self.assertTrue(0 <= y1 < y2 <= 100000)
        grid = next(r for r in reached_rules(self.doc) if r['id'] == 'GRID.1')
        with self.assertRaises(ValueError):
            case(grid, True, 2.5, self.doc)
        with self.assertRaises(ValueError):
            case(grid, True, 0.25, self.doc)

    def test_pad_fixtures_are_on_the_limit_or_one_grid_step_short(self):
        from checks.drc.fixtures import all_cases, tile_size
        width_id, enclosure_id, space_id = ('PRJ.PAD.1', 'PRJ.PAD.2', 'PRJ.PAD.3')
        values = {rule['id']: rule['value'] for rule in reached_rules(self.doc)}
        for bad in (False, True):
            step = values['GRID.1']/1000 if bad else 0
            for fixture in all_cases(bad, self.doc):
                identifier = fixture['rule']
                if identifier not in (width_id, enclosure_id, space_id):
                    continue
                with self.subTest(rule=identifier, bad=bad):
                    openings = sorted(s[1:] for s in fixture['shapes'] if s[0] == 'pad')
                    plates = sorted(s[1:] for s in fixture['shapes']
                                    if s[0] == 'metal10' and 0 < s[2] < s[4] < tile_size(self.doc))
                    count = 2 if identifier == space_id else 1
                    self.assertEqual(len(openings), count)
                    self.assertEqual(len(plates), count)
                    width = values[width_id] - (step if identifier == width_id else 0)
                    margin = values[enclosure_id] - (step if identifier == enclosure_id else 0)
                    for (x1, y1, x2, y2), plate in zip(openings, plates):
                        self.assertEqual((x2-x1, y2-y1), (width, values[width_id]))
                        self.assertEqual(plate, (x1-margin, y1-margin, x2+margin, y2+margin))
                    if count == 2:
                        self.assertEqual(openings[1][0]-openings[0][2], values[space_id]-step)
                    self.assertEqual(fixture['expected'], [identifier] if bad else [])

    def test_report_oracle_rejects_wrong_rule_and_wrong_location(self):
        sys.path.insert(0, str(ROOT / 'checks/drc'))
        from verify import verify
        cases = [{'rule': 'METAL1.1', 'expected': ['METAL1.1'], 'bbox_um': [0, 0, 100, 100]}]
        marker = {'rule': 'METAL1.1', 'values': ['edge-pair: (50,50;50.05,50)/(50,51;50.05,51)']}
        self.assertEqual(verify([marker], cases), {'METAL1.1': ['METAL1.1']})
        with self.assertRaises(AssertionError):
            verify([{**marker, 'rule': 'METAL2.1'}], cases)
        with self.assertRaises(AssertionError):
            verify([{**marker, 'values': ['polygon: (150,150;151,150;151,151)']}], cases)
        with self.assertRaises(AssertionError):
            verify([], cases)
        with self.assertRaises(AssertionError) as failure:
            verify([{**marker, 'rule': 'METAL2.1'},
                    {**marker, 'values': ['polygon: (150,150;151,150;151,151)']}], cases)
        all_errors = json.loads(str(failure.exception))
        self.assertEqual(all_errors['outside_count'], 1)
        self.assertEqual(all_errors['case_mismatches'][0]['unexpected'], ['METAL2.1'])

    def test_cut_spacing_fixtures_keep_exact_cuts_and_legal_common_landings(self):
        sys.path.insert(0, str(ROOT / 'checks/drc'))
        from fixtures import all_cases
        rules = self.doc['rules.json']['rules']
        cuts = {rule['layers'][0]: rule['value'] for rule in rules if rule['kind'] == 'cut_size'}
        minimum_width = {layer: rule['value'] for rule in rules if rule['kind'] == 'width' for layer in rule['layers']}
        by_id = {rule['id']: rule for rule in rules}

        def check(specification):
            name = by_id[specification['rule']]['layers'][0]
            cut_boxes = [shape[1:] for shape in specification['shapes'] if shape[0] == name]
            self.assertEqual(len(cut_boxes), 2)
            for x1, y1, x2, y2 in cut_boxes:
                self.assertEqual(x2-x1, cuts[name])
                self.assertEqual(y2-y1, cuts[name])
            metals = ['metal1'] if name == 'contact' else [f'metal{int(name[3:])}', f'metal{int(name[3:])+1}']
            for metal in metals:
                # A single continuous conductor enclosing both cut boxes
                # cannot introduce a gap between their individual landings.
                common = [s[1:] for s in specification['shapes'] if s[0] == metal
                          and all(s[1] <= x1 and s[2] <= y1 and s[3] >= x2 and s[4] >= y2
                                  for x1, y1, x2, y2 in cut_boxes)]
                self.assertTrue(common, metal)
                for x1, y1, x2, y2 in common:
                    self.assertGreaterEqual(min(x2-x1, y2-y1), minimum_width[metal])

        candidates = [item for bad in (False, True)
                      for item in all_cases(bad, self.doc) if by_id[item['rule']]['kind'] == 'space'
                      and not by_id[item['rule']].get('relative_to') and by_id[item['rule']]['layers'][0] in cuts]
        self.assertEqual(len(candidates), 20)  # contact plus all nine vias, both polarities
        for item in candidates:
            check(item)
        changed = copy.deepcopy(candidates[0])
        name = by_id[changed['rule']]['layers'][0]
        index = next(i for i, shape in enumerate(changed['shapes']) if shape[0] == name)
        layer, x1, y1, x2, y2 = changed['shapes'][index]
        changed['shapes'][index] = (layer, x1, y1, x2+5, y2)
        with self.assertRaises(AssertionError):
            check(changed)


    def test_ruled_tap_kernel_and_geometry_controls(self):
        import math
        sys.path.insert(0, str(ROOT / 'checks/drc'))
        from fixtures import all_cases
        rule = next(r for r in reached_rules(self.doc) if r['kind'] == 'max_distance')
        dbu_nm = self.doc['layers.json']['database_unit_nm']['value']
        count, bound = tap_kernel_spec(rule['value'], dbu_nm)
        self.assertEqual(count, 32)
        self.assertLessEqual(bound, 100)
        radius = round(rule['value']/dbu_nm)
        points = []
        for index in range(count):
            x, y = math.cos(2*math.pi*index/count), math.sin(2*math.pi*index/count)
            points.append((math.floor(abs(x)*radius)*(1 if x>=0 else -1),
                           math.floor(abs(y)*radius)*(1 if y>=0 else -1)))
        self.assertTrue(all(x*x+y*y <= radius*radius for x,y in points))
        cases = all_cases(False, self.doc) + all_cases(True, self.doc)
        tap = [item for item in cases if item['rule'] == rule['id']]
        self.assertEqual(len(tap), 9)
        for bad in (False, True):
            array = [item for item in cases if item['bad'] == bad]
            self.assertEqual(len({item['case_id'] for item in array}), len(array))
        island = next(item for item in tap if item['case_id'].endswith('.D1'))
        self.assertTrue(island['child_indices'])
        self.assertEqual(island['expected'], ['PRJ.WELL.TAP.2'])
        mirror = next(item for item in tap if item['case_id'].endswith('.P3'))
        self.assertTrue(any(shape[0]=='pwell' for shape in mirror['shapes']))
        self.assertIn('own well TYPE', self.outputs['drc/zpdk45.drc'])

    def test_ruled_polyres_controls_have_no_active_and_no_invented_end_enclosure(self):
        sys.path.insert(0, str(ROOT / 'checks/drc'))
        from fixtures import all_cases
        cases = [item for bad in (False,True) for item in all_cases(bad,self.doc) if item['rule']=='PRJ.POLYRES.1']
        self.assertEqual(len(cases), 4)
        self.assertTrue(all(not any(shape[0]=='active' for shape in item['shapes']) for item in cases))
        positive = next(item for item in cases if not item['bad'])
        poly = next(shape for shape in positive['shapes'] if shape[0]=='poly')
        marker = next(shape for shape in positive['shapes'] if shape[0]=='polyres')
        self.assertLess(poly[2], marker[2])
        self.assertGreater(poly[4], marker[4])
        self.assertEqual(poly[1]-marker[1], 75)
        self.assertEqual(marker[3]-poly[3], 75)
        for item in cases:
            for name,x1,y1,x2,y2 in item['shapes']:
                if name=='polyres':
                    self.assertGreaterEqual(min(x2-x1,y2-y1),100)

    def test_density_axis_domain_and_exact_merged_area(self):
        sys.path.insert(0,str(ROOT/'checks/drc'))
        from density_oracle import axis_windows, expected_density, union_area
        starts = {0:[],60:[0],100:[0],150:[0,50],175:[0,50,75], 275:[0,50,100,150,175],300:[0,50,100,150,200]}
        for length,positions in starts.items():
            for origin in (0,10125,-4875):
                actual = axis_windows(origin,origin+length,100,50)
                self.assertEqual([a-origin for a,b in actual],positions)
                self.assertTrue(all(origin<=a<b<=origin+length for a,b in actual))
        self.assertEqual(union_area([(0,0,60,100),(40,0,100,100)],(0,0,100,100)),10000)
        self.assertEqual(expected_density([],self.doc),[])

    def test_density_boundary_oracle_matches_all_hand_expectations(self):
        sys.path.insert(0,str(ROOT/'checks/drc'))
        from density_oracle import boundary_controls, expected_density, geometry, hand_counter, to_dbu, validate_boundary_hand_expectations
        from collections import Counter
        controls = boundary_controls()
        counts = []
        quantum = self.doc['layers.json']['database_unit_nm']['value']
        for control in controls:
            expected = validate_boundary_hand_expectations(control,self.doc)
            counts.append(len(expected))
            domain,_ = geometry(control['shapes'],self.doc)
            self.assertEqual(domain,tuple(to_dbu(value,quantum) for value in control['domain_nm']))
        self.assertEqual(counts,[0,1,1,1,1,0,1,9,0,1])
        for control in controls[:2]:
            shifted = expected_density(control['shapes'],self.doc,legacy=True)
            actual = Counter((item['rule'],tuple(item['rect_dbu'])) for item in shifted)
            self.assertNotEqual(actual,hand_counter(control,self.doc))
        self.assertEqual(len(expected_density(controls[0]['shapes'],self.doc,legacy=True)),110)

    def test_density_main_array_oracle_and_step_mutation(self):
        sys.path.insert(0,str(ROOT/'checks/drc'))
        from density_oracle import array_shapes, expected_density, geometry, to_dbu
        from fixtures import all_cases
        quantum = self.doc['layers.json']['database_unit_nm']['value']
        for bad in (False,True):
            cases = all_cases(bad,self.doc)
            shape_manifest = array_shapes(cases)
            domain,_ = geometry(shape_manifest,self.doc)
            self.assertEqual(domain,(0,0,to_dbu(1000000,quantum),to_dbu(((len(cases)+9)//10)*100000,quantum)))
            expected = expected_density(shape_manifest,self.doc)
            self.assertEqual(len(expected),sum(len(r['layers']) for r in self.doc['rules.json']['rules'] if r['kind'] in ('density_min','density_max')) if bad else 0)
            if bad:
                self.assertEqual({item['rule'] for item in expected},{'PRJ.DENSITY.1','PRJ.DENSITY.2'})
                self.assertEqual({(item['rule'],item['layer']) for item in expected},
                                 {(r['id'],layer) for r in self.doc['rules.json']['rules']
                                  if r['kind'] in ('density_min','density_max') for layer in r['layers']})
        changed = copy.deepcopy(self.doc)
        rule = next(r for r in changed['rules.json']['rules'] if r['kind']=='density_min')
        rule['conditions']['step_nm'] = 25000
        with self.assertRaises(ValueError):
            audit(self.outputs,changed)
        deck = render(changed)['drc/zpdk45.drc']
        self.assertIn('density_domain, (100.0 / dbu).round, (25.0 / dbu).round, 20, true',deck)
        self.assertIn('window_area = (x2 - x1) * (y2 - y1)',deck)
        self.assertNotIn('padding_zero',deck)

    def test_density_report_rejects_merged_windows_and_extra_categories(self):
        sys.path.insert(0,str(ROOT/'checks/drc'))
        from density_oracle import boundary_controls, compare_density, validate_boundary_hand_expectations
        control = next(c for c in boundary_controls() if c['case_id']=='C7')
        expected = validate_boundary_hand_expectations(control,self.doc)
        def marker(rectangle):
            scale = self.doc['layers.json']['database_unit_nm']['value']/1000
            x1,y1,x2,y2 = [value*scale for value in rectangle]
            return {'rule':'PRJ.DENSITY.1','values':[f'polygon: ({x1:g},{y1:g};{x1:g},{y2:g};{x2:g},{y2:g};{x2:g},{y1:g})']}
        actual = [marker(item['rect_dbu']) for item in expected]
        self.assertEqual(compare_density(actual,expected,self.doc,full_report=True),9)
        merged = marker((200000,0,600000,400000))
        with self.assertRaises(AssertionError):
            compare_density([merged],expected,self.doc,full_report=True)
        with self.assertRaises(AssertionError):
            compare_density(actual+[actual[0]],expected,self.doc,full_report=True)
        with self.assertRaises(AssertionError):
            compare_density(actual+[{'rule':'METAL1.1','values':[]}],expected,self.doc,full_report=True)

    def test_density_report_requires_a_perimeter_walk(self):
        from checks.drc.density_oracle import boundary_controls, compare_density, validate_boundary_hand_expectations
        control = next(c for c in boundary_controls(self.doc) if c['case_id'] == 'C5a')
        expected = validate_boundary_hand_expectations(control, self.doc)
        [(rule, bounds_nm)] = control['hand_expected_nm']
        x1, y1, x2, y2 = (value / 1000 for value in bounds_nm)
        corners = ((x1, y1), (x2, y1), (x2, y2), (x1, y2))
        perimeter_walks = {walk[start:] + walk[:start]
                           for walk in (corners, corners[::-1]) for start in range(len(corners))}
        # Start the permutations with KLayout's bow-tie readback order.
        bow_tie = (corners[0], corners[1], corners[3], corners[2])
        for order in permutations(bow_tie):
            coordinates = ';'.join(f'{x:g},{y:g}' for x, y in order)
            value = f'polygon: ({coordinates})'
            items = [{'rule': rule, 'values': [value]}]
            with self.subTest(value=value):
                if order in perimeter_walks:
                    self.assertEqual(compare_density(items, expected, self.doc, full_report=True), 1)
                else:
                    with self.assertRaisesRegex(AssertionError,
                                                r"'malformed': \['Merged/nonrectangular density marker'\]"):
                        compare_density(items, expected, self.doc, full_report=True)


    def test_formal_reviewer_named_injections_have_exact_fixture_sets(self):
        sys.path.insert(0,str(ROOT/'checks/drc'))
        from fixtures import case
        rules = {r['id']:r for r in reached_rules(self.doc)}
        for identifier,delta in (('METAL3.4',5),('PRJ.WELL.TAP.1',50)):
            specification = case(rules[identifier],True,delta,self.doc)
            self.assertEqual(specification['expected'],[identifier])
            self.assertEqual(specification['entailed'],{})


    def test_self_injection_regression_markers_match_hand_computed_facing_edges(self):
        sys.path.insert(0,str(ROOT/'checks/drc'))
        from verify import verify_regression_edges
        cases = [('METAL2.7',47.5,'edge-pair: (50.5025,50;50.5025,51.8025)|(50.955,51.8025;50.955,50)'),
                 ('CONTACT.6',10,'edge-pair: (50.075,50.05;50.075,50.115)|(50.05,50.14;50.05,50.025)')]
        for rule,delta,value in cases:
            self.assertTrue(verify_regression_edges([{'rule':rule,'values':[value]}],rule,delta)['checked'])
            wrong = value.replace('50.075','50.08') if rule=='CONTACT.6' else value.replace('50.955','50.96')
            with self.assertRaises(AssertionError):
                verify_regression_edges([{'rule':rule,'values':[wrong]}],rule,delta)
