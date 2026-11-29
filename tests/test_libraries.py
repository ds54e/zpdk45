# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Native library coverage and verdict logic; no simulator required here."""
from contextlib import ExitStack, contextmanager, redirect_stdout, redirect_stderr
from fractions import Fraction
import io
import json
import os
from pathlib import Path
import random
import tempfile
import unittest
from generators.klayout import release
from unittest.mock import patch

from checks.mixed import execution
from checks.models import libraries as check
from tests.hvt_fit_fixture import (
    FixtureHang, assert_detached_tree_reaped, assert_reaped, detached_sleeping_tree, fixture_timing,
    run_thread_fixture, wait_for_event, wait_for_future,
)

# Keep the simulator guards from the 0.016 s and 0.004 s enclosing tests.
WORKER_BARRIER_SECONDS = 10
WORKER_RELEASE_SECONDS = 10
# Keep the existing bound for the cancellation handshake.
CANCELLATION_COORDINATOR_SECONDS = 4
# The busy-machine delay control took up to 1.327 s through teardown.
WORKER_FIXTURE_SECONDS = 4.25


class LibraryCheckTests(unittest.TestCase):
    def setUp(self):
        check.BUILD.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def main_fixture(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory(dir=check.BUILD) as temp, ExitStack() as stack:
            scratch = Path(temp)
            (scratch/'bin').mkdir()
            executable = scratch/'bin/ngspice'
            executable.write_text('test executable')
            executable.chmod(0o700)
            stack.enter_context(patch.dict(os.environ, TOOLS_PREFIX=str(scratch)))
            stack.enter_context(patch.object(check, 'BUILD', scratch))
            stack.enter_context(patch.object(execution, 'run_process', return_value=SimpleNamespace(
                stdout='ngspice-44.2\ni(vd) = -0.001\nv(d) = 1\n', stderr='', returncode=0)))
            stages = dict(inventory=None, preflight={'wall_seconds': .001},
                case_plan={'completed'}, range_cases=[check.Case('completed', None, '', '', {})],
                measurements=([], []), multipliers=([], []),
                section_comparison=([], [], dict(detected=True)), numerical_controls=dict(detected=True),
                guard_deletion_controls=[dict(detected=True)], controls_and_limits=({}, []),
                mixed_direct_and_subcircuit=[], top_level_models=[],
                private_model_bindings=([], dict(unsuffixed_control_detected=True)),
                computed_counts=([], dict(tolerance_removal_detected=True)),
                passive_load_times=([], {}),
                mismatch_load_time=([], dict(control_detected=True)),
                mismatch_statistics=([], dict(doubled_random_control=dict(detected=True))))
            for name, value in stages.items():
                stack.enter_context(patch.object(check, name, return_value=value))
            stack.enter_context(redirect_stdout(io.StringIO()))
            yield scratch

    def test_equal_completed_count_requires_the_planned_names(self):
        for name, code in (('completed', 0), ('wrong-name', 2)):
            with self.subTest(name=name), self.main_fixture() as scratch:
                original = check.Runner.run
                def run(runner, case):
                    return dict(original(runner, case), name=name)
                with patch.object(check.Runner, 'run', run):
                    self.assertEqual(check.main([]), code)
                result = json.loads((scratch/'libraries.json').read_text())
                self.assertEqual((result['cases_planned'], result['cases_ran']), (1, 1))
                if code:
                    self.assertIn('complete simulator case plan', result['error'])

    def test_timeout_keeps_failures_from_earlier_stages(self):
        with self.main_fixture() as scratch, \
             patch.object(check, 'measurements', return_value=(['earlier library defect'], [])), \
             patch.object(check, 'multipliers', side_effect=check.CouldNotRun('later-stage timeout')):
            self.assertEqual(check.main(['--out', str(scratch/'out.json')]), 2)
            result = json.loads((scratch/'libraries.json').read_text())
            self.assertEqual(result['failures'], ['earlier library defect'])
            self.assertEqual(result['verdict'], 'ERROR')
            self.assertIn('later-stage timeout', result['error'])
            aggregate = json.loads((scratch/'out.json').read_text())
            self.assertEqual(aggregate['status'], 'could not run')
            self.assertIn('later-stage timeout', aggregate['error'])

    def test_duplicate_planned_names_are_a_check_defect(self):
        with tempfile.TemporaryDirectory(dir=check.BUILD) as temp:
            runner = check.Runner(Path('ngspice'), Path(temp))
            case = check.Case('duplicate', None, '', '', {})
            with patch.object(check, 'range_cases', return_value=[case, case]):
                with self.assertRaisesRegex(check.CouldNotRun, 'duplicate case names') as caught:
                    check.case_plan(runner, check.ROOT)
        with self.main_fixture() as scratch, \
             patch.object(check, 'case_plan', side_effect=caught.exception):
            self.assertEqual(check.main([]), 2)
            result = json.loads((scratch/'libraries.json').read_text())
            self.assertEqual(result['verdict'], 'ERROR')
            self.assertEqual(result['failures'], [])
            self.assertIn('duplicate case names', result['error'])

    def test_output_evidence_is_required_even_with_exit_zero(self):
        finite = 'No. of Data Rows : 1\ni(vd) = -0.001\nv(d) = 0.5\n'
        self.assertEqual(check.classify(0, finite)[0], 'accepted')
        for code, log in ((0, ''), (1, finite), (-11, finite),
                          (0, finite+'Error: deliberate error'),
                          (0, finite+'Warning: unable to find definition of model'),
                          (0, finite.replace('-0.001', 'nan')),
                          (0, finite.replace('0.5', 'inf')),
                          (0, finite+finite)):
            with self.subTest(code=code, log=log):
                self.assertEqual(check.classify(code, log)[0], 'error')
        # ngspice can exit zero after aborting the analysis with M=0.
        refused = 'Fatal: multiplier = 0 is not positive.\nop simulation(s) aborted'
        self.assertEqual(check.classify(0, refused)[0], 'refused')
        for message in ('unknown subckt: x1', 'could not find a valid modelname',
                        'Cannot compute substitute', 'Could not find library absent_section'):
            self.assertEqual(check.classify(1, message)[0], 'refused')
        # A command failure or crash is not a range refusal.
        self.assertEqual(check.classify(1, "Command 'source' failed: missing file")[0], 'error')
        self.assertEqual(check.classify(-11, refused)[0], 'error')

    def test_samples_cover_all_extrema_interior_grid_and_reproduce(self):
        bounds = {'x': dict(min=Fraction(1), max=Fraction(5), grid=Fraction(1, 2)),
                  'count': dict(min=Fraction(1), max=Fraction(4), grid=Fraction(1))}
        points = check.samples(bounds, random.Random(check.SEED))
        self.assertEqual(points, check.samples(bounds, random.Random(check.SEED)))
        for x in (1, 5):
            for count in (1, 4):
                self.assertIn(dict(x=x, count=count), points)
        self.assertIn(dict(x=3, count=1), points)
        for point in points:
            for key, b in bounds.items():
                self.assertTrue(b['min'] <= point[key] <= b['max'])
                self.assertEqual(point[key] % b['grid'], 0)
        bad = dict(check.invalid_samples(bounds))
        for key in bounds:
            self.assertEqual({k for k in bad if k.startswith(key+'_')},
                             {key+'_'+label for label in ('below', 'above', 'off_grid', 'off_grid_close', 'zero', 'negative')})

    def test_inventory_and_every_interface_have_positive_and_negative_cases(self):
        check.inventory()
        cases = list(check.range_cases())
        self.assertEqual(len({c.name for c in cases}), len(cases))
        self.assertEqual([(c.name, c.params) for c in cases],
                         [(c.name, c.params) for c in check.range_cases()])
        self.assertFalse(any(c.device == 'ind_spiral' for c in cases))
        if release.includes('devices/ind_spiral.json'):
            self.assertEqual(check.LIBRARIES['zpdk45_inductor.lib'], ('typ', 'high', 'low'))
        else:
            self.assertNotIn('zpdk45_inductor.lib', check.LIBRARIES)
        passive_devices = {'res_poly', 'cap_mom', 'dio_np', 'dio_pn'}
        for filename, sections in check.LIBRARIES.items():
            devices = ('nfet_core', 'pfet_core') if filename == 'zpdk45.lib' else (
                passive_devices if filename == 'zpdk45_passive.lib' else
                () if filename == 'zpdk45_inductor.lib' else
                ('nfet_core_x', 'pfet_core_x'))
            for section in sections:
                for device in devices:
                    rows = [c for c in cases if (c.library.name, c.section, c.device) ==
                            (filename, section, device) and c.category == 'range']
                    self.assertEqual({r.expected for r in rows}, {'accepted', 'refused'})
        limits = [c for c in cases if c.category == 'direct_limit']
        self.assertEqual(len(limits), 8)
        self.assertTrue(all(c.expected == 'accepted' for c in limits))
        for c in cases:
            if c.category == 'direct_in_wrapper_section':
                self.assertEqual(c.expected, 'refused')
        self.assertEqual(sum(c.category == 'direct_in_wrapper_section' for c in cases), 20)

    def test_notation_covers_every_finger_count_and_dimension_edge(self):
        cases = list(check.range_cases())
        for filename in ('zpdk45_corner.lib', 'zpdk45_mc.lib'):
            for section in check.LIBRARIES[filename]:
                for polarity in 'np':
                    contract = json.loads((check.ROOT/f'devices/{polarity}fet_core.json').read_text())
                    nf = contract['parameters']['NF']
                    rows = [c for c in cases if c.category == 'notation' and
                            (c.library.name, c.section, c.device) ==
                            (filename, section, polarity+'fet_core_x')]
                    self.assertEqual(len(rows), 3*(nf['max']-nf['min']+1+3))
                    for count in range(nf['min'], nf['max']+1):
                        for suffix in ('u', 'n', 'e'):
                            point, = [c for c in rows if c.name.endswith(f'-W-min-{count}-{suffix}')]
                            self.assertIsInstance(point.params['w'], str)
                            self.assertIn('w='+point.params['w'], check.deck(point))
                            self.assertEqual(Fraction(point.params['w'].replace('u', 'e-6').replace('n', 'e-9')),
                                             Fraction(contract['parameters']['W']['min']*count, 10**9))
        point, = [c for c in cases if c.name ==
                  'zpdk45_mc.lib-tt-nfet_core_x-default-notation-W-min-13-u']
        self.assertIn('w=1.17u', check.deck(point))

    def test_passive_divisions_and_range_witnesses_come_from_bounds(self):
        geometry = check.Geometry(check.ROOT)
        contracts = check.Inputs().contracts
        cases = list(check.range_cases())
        divisions = [c for c in cases if c.category == 'passive_division']
        self.assertEqual(len(divisions), 48)
        for case in divisions:
            key = next(k for k, v in case.params.items() if isinstance(v, str) and '/1n}' in v)
            selection = ('metal'+str(case.params['bottom']), case.params['top']) if 'bottom' in case.params else None
            bound = geometry.resolve(contracts[case.device]['parameters'][key]['min'], selection)
            self.assertEqual(case.params[key], '{'+check.literal(bound/Fraction(10**9), 'e')+'/1n}')
            self.assertIn(key+'='+case.params[key], check.deck(case))
        range_only = [c for c in cases if c.category == 'passive_range_binding']
        self.assertEqual(len(range_only), 48)
        for case in range_only:
            selection = ('metal'+str(case.params['bottom']), case.params['top']) if 'bottom' in case.params else None
            for key in ('W', 'L'):
                if key not in case.params:
                    continue
                bounds = contracts[case.device]['parameters'][key]
                bound, grid = (geometry.resolve(bounds[b], selection) for b in ('min', 'grid'))
                distance = abs(Fraction(case.params[key])-bound)
                if distance:
                    self.assertGreater(distance, bound*Fraction(1, 10**12))
                    self.assertLess(distance/grid, Fraction(1, 10**8))
        self.assertFalse(any(c.library.name == 'zpdk45_passive.lib' and c.category == 'range_allowance'
                             for c in cases))

    def test_close_grid_faults_cover_each_section_and_device(self):
        cases = [c for c in check.range_cases() if c.category == 'grid_near']
        self.assertEqual(len(cases), 118)
        self.assertEqual({c.expected for c in cases}, {'refused'})
        for filename in ('zpdk45_corner.lib', 'zpdk45_mc.lib', 'zpdk45_passive.lib'):
            self.assertEqual({c.section for c in cases if c.library.name == filename},
                             set(check.LIBRARIES[filename]))
        for c in cases:
            if c.device.endswith('_x'):
                self.assertIn(c.refusal, ('zpdk45_refuse_wf_off_grid', 'zpdk45_refuse_l_off_grid'))

    def test_random_neutralization_preserves_global_shift_and_wiring(self):
        text = 'delvto={(.03)+agauss(0,sqrt(a*(b+c)),1)-x*z} z={agauss(0,1,1)}'
        self.assertEqual(check.neutralize_random(text), 'delvto={(.03)+0-x*z} z={0}')
        with self.assertRaisesRegex(ValueError, 'unterminated'):
            check.neutralize_random('agauss(0,sqrt(3)')

    def test_electrical_mutations_are_scoped_and_keep_guards(self):
        for filename in ('zpdk45_corner.lib', 'zpdk45_mc.lib'):
            text = (check.ROOT/'models/lib'/filename).read_text()
            for section in check.LIBRARIES[filename]:
                for p in 'np':
                    for kind in ('threshold', 'length', 'corner'):
                        if kind == 'corner' and section in ('tt', 'tt_mc'):
                            continue
                        changed = check.electrical_mutation(text, section, p, kind)
                        self.assertNotEqual(changed, text)
                        self.assertEqual(sum(a != b for a, b in zip(text.splitlines(), changed.splitlines())), 1)
                        self.assertEqual([l for l in changed.splitlines() if l.startswith(('.if', 'Mref_'))],
                                         [l for l in text.splitlines() if l.startswith(('.if', 'Mref_'))])
        with self.assertRaisesRegex(ValueError, 'lacks a section'):
            check.electrical_mutation(text, 'absent', 'n', 'threshold')

    def test_every_section_has_two_length_comparisons_and_fault_controls(self):
        from types import SimpleNamespace
        seen = []
        def batch(cases, jobs):
            seen.extend(cases)
            rows = []
            for c in cases:
                value = -.001 if c.device.startswith('n') else .001
                if c.category == 'electrical_control' and not (
                        c.name.endswith('-length') and c.params['l'] == 200e-9):
                    value *= 1.1
                rows.append(dict(name=c.name, device=c.device, observed='accepted', values={'i(vd)': value}))
            return rows
        with tempfile.TemporaryDirectory(dir=check.BUILD) as temp:
            runner = SimpleNamespace(scratch=Path(temp), batch=batch)
            failures, measured, controls = check.section_comparison(runner, check.ROOT, 1)
        self.assertFalse(failures)
        self.assertEqual(len(measured), 40)
        self.assertEqual({r['length_m'] for r in measured}, {120e-9, 200e-9})
        self.assertEqual(len(controls['by_mutation']), 56)
        self.assertTrue(controls['detected'])
        references = [c for c in seen if c.category == 'section_comparison' and c.device == 'nfet_core']
        self.assertEqual(len(references), 20)
        self.assertEqual(sum(c.params['delvto'] == 0 for c in references), 4)

    def test_top_level_models_cover_types_orders_polarities_and_instantiated_witnesses(self):
        from types import SimpleNamespace
        seen = []
        def observe(message):
            def batch(cases, jobs):
                seen.extend(cases)
                return [dict(name=c.name, section=c.section, expected=c.expected, observed=c.expected,
                             required_refusal=None, refusal_bound=True, model_lookup_refusal=message)
                        for c in cases]
            with tempfile.TemporaryDirectory(dir=check.BUILD) as temp:
                return check.top_level_models(SimpleNamespace(batch=batch, scratch=Path(temp)), check.ROOT, 1)
        rows = observe(True)
        self.assertTrue(all(r['reproduced'] for r in rows))
        self.assertEqual(sum(r['expected'] == 'refused' for r in rows), 90)
        self.assertEqual(len(rows), 440)
        for section in (c+'_mc' for c in check.MC_CORNERS):
            for polarity in 'np':
                for kind in ('D', 'SW', 'R', 'NMOS'):
                    for order in ('before', 'after'):
                        matches = [c for c in seen if c.name ==
                            f'outer-model-zpdk45_mc.lib-{section}-{polarity}-{kind}-{order}']
                        self.assertEqual(len(matches), 1)
                        case = matches[0]
                        self.assertEqual(case.statements if order == 'before' else case.statements_after,
                                         ('.model unused '+kind,))
                        self.assertIn('.model unused '+kind, check.deck(case))
        nested = [c for c in seen if c.name.endswith('-nested-passive')]
        self.assertEqual(len(nested), 20)
        for c in nested:
            text = check.deck(c)
            self.assertIn('Xlocal local 0 user_cell', text)
            self.assertIn('Xpass pass 0 res_poly', text)
            self.assertIn('zpdk45_passive.lib', text)
        self.assertEqual(sum(not r['reproduced'] for r in observe(False)), 90)

    def test_numerical_controls_require_classified_mutation_witnesses(self):
        from types import SimpleNamespace
        cases = list(check.range_cases())
        originals = [dict(name=c.name, expected=c.expected, observed=c.expected,
                          required_refusal=c.refusal, refusal_bound=True) for c in cases]
        def batch(probes, jobs):
            rows = []
            for c in probes:
                observed = 'accepted'
                if c.library.name == 'passive-no-allowance.lib':
                    original = next(x for x in cases if x.name+'-stripped' == c.name)
                    observed = check.passive_rounding_verdict(original)
                rows.append(dict(name=c.name, expected=c.expected, observed=observed,
                                 required_refusal=c.refusal, refusal_bound=c.refusal is None))
            return rows
        with tempfile.TemporaryDirectory(dir=check.BUILD) as temp:
            runner = SimpleNamespace(scratch=Path(temp), rows=originals, batch=batch)
            controls = check.numerical_controls(runner, check.ROOT, 1)
            self.assertTrue(controls['detected'])
            self.assertEqual(len(controls['observations']), 262)
            stripped = [r for r in controls['observations'] if r['mutation'] == 'passive_allowance_removed']
            self.assertGreater(sum(r['changes_verdict'] for r in stripped), 18)
            self.assertTrue(any(r['expected_in_copy'] == 'refused' and '-product-' in r['name']
                                for r in stripped))
            def unclassified(cases, jobs):
                return [dict(r, observed='error') for r in batch(cases, jobs)]
            runner.batch = unclassified
            self.assertFalse(check.numerical_controls(runner, check.ROOT, 1)['detected'])

    def test_private_models_refuse_in_every_mc_section_and_detect_bindable_control(self):
        from types import SimpleNamespace
        seen = []
        def observe(fault=None):
            def batch(cases, jobs):
                seen.extend(cases)
                return [dict(name=c.name, section=c.section, device=c.device, category=c.category,
                             expected=c.expected,
                             observed=(('accepted' if c.expected == 'refused' else 'refused')
                                       if c.category == fault else c.expected),
                             required_refusal=None, refusal_bound=True, model_lookup_refusal=True)
                        for c in cases]
            with tempfile.TemporaryDirectory(dir=check.BUILD) as temp:
                runner = SimpleNamespace(scratch=Path(temp), batch=batch)
                result = check.private_model_bindings(runner, check.ROOT, 1)
                unsafe = (Path(temp)/'bindable-placeholders.lib').read_text()
                self.assertNotIn('.model zpdk45_nfet_core.0 ', unsafe)
                for p in 'np':
                    self.assertEqual(unsafe.count(f'.model zpdk45_{p}fet_core {p}mos level=54 version=4.8'), 5)
                return result
        failures, result = observe()
        self.assertFalse(failures)
        self.assertTrue(result['unsuffixed_control_detected'])
        self.assertEqual(len(result['observations']), 24)
        for section in check.LIBRARIES['zpdk45_mc.lib']:
            for p in 'np':
                case, = [c for c in seen if c.section == section and
                          c.device == f'zpdk45_{p}fet_core' and c.category == 'private_model_binding']
                self.assertEqual(case.expected, 'refused')
                text = check.deck(case)
                self.assertIn(f'Mdut d g 0 0 zpdk45_{p}fet_core ', text)
                self.assertIn('vd d 0 '+str(-.5 if p == 'p' else .5), text)
        self.assertTrue(observe('private_model_binding')[0])
        failures, result = observe('private_model_control')
        self.assertTrue(failures)
        self.assertFalse(result['unsuffixed_control_detected'])

    def test_passive_maximum_products_cover_every_dimension_and_detect_upper_allowance(self):
        cases = [c for c in check.range_cases() if c.category == 'passive_product']
        self.assertEqual(len(cases), 48)
        geometry = check.Geometry(check.ROOT)
        contracts = check.Inputs().contracts
        outward = []
        for case in cases:
            key = next(k for k, v in case.params.items() if isinstance(v, str) and '*1e9}' in v)
            selection = ('metal'+str(case.params['bottom']), case.params['top']) if 'bottom' in case.params else None
            bound = geometry.resolve(contracts[case.device]['parameters'][key]['max'], selection)
            self.assertEqual(case.params[key], '{'+check.literal(bound/Fraction(10**9), 'u')+'*1e9}')
            microns = float(case.params[key][1:].split('*')[0][:-1])
            rounds_up = microns*1e-6*1e9 > float(bound)
            self.assertEqual(check.passive_rounding_verdict(case), 'refused' if rounds_up else 'accepted')
            if rounds_up:
                outward.append(case.device)
        self.assertTrue(outward)

    def test_pre_repair_pin_and_wrapper_model_binding(self):
        text = (check.ROOT/'models/lib/zpdk45_mc.lib').read_text()
        previous = check.previous_mc_library(text)
        import hashlib
        self.assertEqual(hashlib.sha256(previous.encode()).hexdigest(),
                         '751baae5932b81206946b4ae1f7b3db37c0d02520f3ec9acdb08e8d3b18d5244')
        for section in check.LIBRARIES['zpdk45_mc.lib'][1:]:
            body = text.split('.lib '+section+'\n')[1].split('.endl '+section)[0]
            scopes = [set()]
            self.assertIn('.subckt zpdk45_mc_copy ', body)
            self.assertNotIn('.subckt mc_copy ', body)
            for p in 'np':
                line = f'.model zpdk45_{p}fet_core.0 {p}mos level=54 version=4.8'
                self.assertEqual(text.count(line), 5)
                self.assertNotIn(line, check.remove_placeholders(text))
            for line in body.splitlines():
                words = line.split()
                if words[0] == '.subckt':
                    scopes.append(set())
                elif words[0] == '.ends':
                    scopes.pop()
                elif words[0] == '.model':
                    scopes[-1].add(words[1].removesuffix('.1'))
                elif words[0] == 'Mc1':
                    self.assertNotIn(words[5], scopes[-1])
                    self.assertIn(words[5], scopes[-2])
        for bad in (text.replace('mulu0={exp(', 'mulu0={exp(2*'),
                    text.replace('+ level=54', '+ level=53', 1),
                    text.replace('1e-9*max(abs(nint(nf)),1)', '1e-8*max(abs(nint(nf)),1)', 1)):
            with self.assertRaises(ValueError):
                check.previous_mc_library(bad)

    def test_computed_counts_cover_near_integer_edges_and_divisions(self):
        cases = list(check.count_cases())
        self.assertEqual(len(cases), len({c.name for c in cases}))
        for filename in ('zpdk45_corner.lib', 'zpdk45_mc.lib'):
            for section in check.LIBRARIES[filename]:
                for polarity in 'np':
                    for key in ('nf', 'm'):
                        rows = [c for c in cases if (c.library.name, c.section, c.device) ==
                            (filename, section, polarity+'fet_core_x') and '-'+key+'-' in c.name]
                        self.assertEqual({c.expected for c in rows}, {'accepted', 'refused'})
                        self.assertEqual({c.params[key] for c in rows if '-nan-' in c.name},
                                         {'{0/0}', '{sqrt(-1)}'})
                        divisions = [c.params[key] for c in rows if '-division' in c.name]
                        for expression in ('{1.17u/90n}', '{3.42u/90n}', '{0.63u/90n}', '{0.54u/0.09u}'):
                            self.assertIn(expression, divisions)
                        for c in rows:
                            if c.expected == 'refused':
                                self.assertEqual(c.refusal, 'zpdk45_refuse_'+key+'_not_integer')
        for filename in ('zpdk45_corner.lib', 'zpdk45_mc.lib'):
            text = (check.ROOT/'models/lib'/filename).read_text()
            strict = check.strict_count_guards(text)
            self.assertNotIn('1e-9*max(abs(nint(', strict)
            self.assertIn('nf <> floor(nf)', strict)
            self.assertIn('m <> floor(m)', strict)
            self.assertEqual(text.count('.param nf_count='), strict.count('.param nf_count='))

    def test_spread_comparison_detects_scaling_and_zero_variance(self):
        before = [i*1e-7-1e-3 for i in range(32)]
        self.assertTrue(check.spread_matches(before, before)['within_statistical_error'])
        self.assertFalse(check.spread_matches(before, [2*v for v in before])['within_statistical_error'])
        self.assertFalse(check.spread_matches([1]*32, [1]*32)['within_statistical_error'])

    def test_statistics_checks_all_corners_polarities_and_independent_copies(self):
        from types import SimpleNamespace
        seen = []
        def batch(cases, jobs):
            seen.extend(cases)
            rows = []
            for c in cases:
                deviation = 0 if c.name.endswith('-neutral') else (c.seed-check.SEED-16)*1e-7
                if '-double-random-' in c.name:
                    deviation *= 2
                rows.append(dict(name=c.name, observed='accepted', expected='accepted',
                                 required_refusal=None, refusal_bound=True,
                                 values={'i(vd)': -.001+deviation}))
            return rows
        with tempfile.TemporaryDirectory(dir=check.BUILD) as temp:
            failures, result = check.mismatch_statistics(
                SimpleNamespace(batch=batch, scratch=Path(temp)), check.ROOT, 1)
        self.assertFalse(failures)
        self.assertEqual(len(result['comparisons']), 50)
        self.assertTrue(result['doubled_random_control']['detected'])
        for row in result['comparisons']:
            self.assertEqual(row['sample_size'], 32)
            self.assertTrue(row['nominal_equal'] and row['paired_currents_equal'])
        self.assertEqual({c.params['m'] for c in seen}, {1, 3, 5})
        self.assertEqual({r['geometry'] for r in result['comparisons']},
                         {'nominal', 'copies', 'small', 'large', 'fingers'})
        self.assertIn(dict(w=16e-6, l=1e-6, nf=8, m=5), [c.params for c in seen])
        self.assertEqual({c.seed for c in seen}, set(range(check.SEED, check.SEED+32)))

    def test_paired_statistics_reject_changes_inside_the_old_spread_allowance(self):
        from types import SimpleNamespace
        for mutation in ('spread', 'last-bit'):
            def batch(cases, jobs):
                rows = []
                for c in cases:
                    delta = 0 if c.name.endswith('-neutral') else (c.seed-check.SEED-16)*1e-7
                    if '-double-random-' in c.name:
                        delta *= 2
                    value = -.001+delta
                    if '-after-' in c.name and not c.name.endswith('-neutral'):
                        value = -.001+delta*1.5 if mutation == 'spread' else value+1e-16
                    rows.append(dict(name=c.name, observed='accepted', expected='accepted',
                        required_refusal=None, refusal_bound=True, values={'i(vd)': value}))
                return rows
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory(dir=check.BUILD) as temp:
                failures, result = check.mismatch_statistics(
                    SimpleNamespace(batch=batch, scratch=Path(temp)), check.ROOT, 1)
                self.assertEqual(len(failures), 50)
                for row in result['comparisons']:
                    self.assertTrue(row['nominal_equal'])
                    self.assertTrue(row['within_statistical_error'])
                    self.assertFalse(row['paired_currents_equal'])

    def test_load_cost_uses_interleaved_child_cpu_and_clean_completed_controls(self):
        from types import SimpleNamespace
        limit = json.loads((check.ROOT/'devices/nfet_core.json').read_text())['parameters']['M']['max']
        # Changing wall time by orders of magnitude must not change any verdict.
        for wall_scale in (1, 1000):
            for bad_control in (False, True):
                seen = []
                def measured(runner, library, section, name):
                    seen.append((section, name))
                    cpu = 1 if section == 'tt' else (limit+1 if 'control' in name else limit-1)
                    return dict(name=name, cpu_seconds=cpu, wall_seconds=wall_scale*(1000-cpu),
                                completed=not (bad_control and 'control' in name), clean=True)
                with self.subTest(wall_scale=wall_scale, bad_control=bad_control), \
                        tempfile.TemporaryDirectory(dir=check.BUILD) as temp, \
                        patch.object(check, 'timed_load', side_effect=measured):
                    failures, result = check.mismatch_load_time(
                        SimpleNamespace(scratch=Path(temp)), check.ROOT)
                self.assertEqual(result['bound_cpu_seconds'], limit)
                self.assertEqual(bool(failures), bad_control)
                self.assertEqual(result['control_detected'], not bad_control)
                self.assertEqual(len(seen), 18)
                # Every cost sample has an adjacent typical sample; reverse AB/BA.
                for index in range(0, len(seen), 2):
                    self.assertEqual(sum(section == 'tt' for section, _ in seen[index:index+2]), 1)
                self.assertEqual(seen[0][0], 'tt')
                self.assertEqual(seen[6][0], 'tt_mc')

    def test_load_cost_rejects_slow_library_and_requires_completed_control(self):
        from types import SimpleNamespace
        def measured(runner, library, section, name):
            return dict(name=name, cpu_seconds=1 if section == 'tt' else 1000,
                        wall_seconds=.1, completed=True, clean=True)
        with tempfile.TemporaryDirectory(dir=check.BUILD) as temp, \
                patch.object(check, 'timed_load', side_effect=measured):
            failures, result = check.mismatch_load_time(SimpleNamespace(scratch=Path(temp)), check.ROOT)
        self.assertIn('mismatch load exceeds typical-derived bound', failures)
        self.assertTrue(result['control_detected'])

    def test_load_timeout_is_not_a_detected_negative_control(self):
        import subprocess
        with tempfile.TemporaryDirectory(dir=check.BUILD) as temp:
            runner = check.Runner(Path('ngspice'), Path(temp))
            with patch.object(check, 'cpu_process', side_effect=subprocess.TimeoutExpired('ngspice', 300)):
                with self.assertRaisesRegex(check.CouldNotRun, 'could not run load-control'):
                    check.timed_load(runner, Path('copy.lib'), 'tt_mc', 'load-control')
            self.assertEqual(runner.load_rows, [])
            self.assertEqual(runner.could_not_run, ['load-control'])

    def test_cpu_measurement_uses_reaped_child_user_plus_system_and_reports_timeout(self):
        from types import SimpleNamespace
        import subprocess
        for timed_out in (False, True):
            with self.subTest(timed_out=timed_out), tempfile.TemporaryDirectory(dir=check.BUILD) as temp:
                usage = SimpleNamespace(ru_utime=2, ru_stime=.5)
                guard = 0 if timed_out else 300
                with patch.object(check, 'child_process') as launch:
                    child = launch.return_value.__enter__.return_value
                    child.returncode = -9 if timed_out else 0
                    child.wait.return_value = usage, timed_out
                    if timed_out:
                        with self.assertRaises(subprocess.TimeoutExpired):
                            check.cpu_process(['simulator'], Path(temp)/'log', guard, {})
                    else:
                        code, cpu, wall = check.cpu_process(['simulator'], Path(temp)/'log', guard, {})
                        self.assertEqual((code, cpu), (0, 2.5))
                        self.assertGreaterEqual(wall, 0)
                    self.assertEqual(launch.call_args.kwargs['timeout'], guard)
                    child.wait.assert_called_once_with()

    def test_full_plan_needs_no_observations_and_includes_all_load_pairs(self):
        with tempfile.TemporaryDirectory(dir=check.BUILD) as temp:
            runner = check.Runner(Path('ngspice'), Path(temp))
            with patch.object(runner, 'run', side_effect=AssertionError('planning ran a simulator')):
                planned = check.case_plan(runner, check.ROOT)
            self.assertEqual(runner.rows, [])
            self.assertEqual(runner.load_rows, [])
            self.assertIn('simulator-preflight', planned)
            self.assertTrue({c.name for c in check.range_cases()} <= planned)
            self.assertTrue({name for _, pair in check.load_pairs() for _, name in pair} <= planned)
            self.assertIn('passive-load', planned)
            for name in ('inductor-load', 'inductor-missing-library'):
                self.assertEqual(name in planned, release.includes('devices/ind_spiral.json'))
            self.assertTrue(any(name.startswith('statistics-') for name in planned))

    def test_passive_intervals_and_missing_inductor_are_bound_to_simulator_output(self):
        from types import SimpleNamespace
        analysis = ('Doing analysis at TEMP = 27.000000 and TNOM = 27.000000\n\n'
                    'Using SPARSE 1.3 as Direct Linear Solver\n\nNo. of Data Rows : 1\n')
        readings = 'i(vd) = -0.001\nv(d) = 1\n'
        good_op = analysis + readings
        unknown = 'Error: unknown subckt: xcoil d 0 ind_spiral dout=80000\n'
        elapsed = 'elapsed time since last call (seconds) = {} \n'
        cpu = 'CPU time since last call (seconds) = {} \n'
        includes_coil = release.includes('devices/ind_spiral.json')

        def timed_log(source=elapsed.format('0.099'), op=elapsed.format('0.000'), extra=''):
            return 'Total elapsed time (seconds) = 1.234 \n'+source+good_op+op+extra

        coil_log = timed_log(cpu.format('0.700'), cpu.format('0.003'))
        simulator_failure = 'missing a successful ngspice source and operating point timing'
        cases = [
            ('short trace', None, timed_log(), unknown, [], (.099, .0)),
            ('historical boundary', None, timed_log(source=elapsed.format('0.100')), unknown, [], (.100, .0)),
            ('slow trace', None, timed_log(source=elapsed.format('1.234')), unknown, [], (1.234, .0)),
            ('unrelated diagnostic', None, timed_log(), 'Error: unrelated component',
             ['inductor-missing-library: expected ngspice to report an unknown ind_spiral subcircuit']
             if includes_coil else [], (.099, .0)),
            ('passive exit 1 without intervals', 'passive-load', '', unknown,
             ['passive-load: '+simulator_failure], None),
            ('passive exit 1 with valid intervals', 'passive-load', timed_log(), unknown,
             ['passive-load: '+simulator_failure], None),
        ]
        if includes_coil:
            cases.append(('coil exit 1 without intervals', 'inductor-load', timed_log(), unknown,
                          ['inductor-load: '+simulator_failure], (.099, .0)))
        bad_logs = {
            'junk suffix': timed_log(source=elapsed.format('1.234junk')),
            'double decimal point': timed_log(source=elapsed.format('0.1.2')),
            'nonfinite': timed_log(source=elapsed.format('nan')),
            'overflow': timed_log(source=elapsed.format('1e999')),
            'negative': timed_log(source=elapsed.format('-0.001')),
            'missing op interval': timed_log(op=''),
            'op interval before its measurements': elapsed.format('1.234')+elapsed.format('0.000')+good_op,
            'source interval after analysis before print': analysis+elapsed.format('1.234')+readings+elapsed.format('0.000'),
            'data row count after readings': timed_log().replace('No. of Data Rows : 1\n'+readings,
                                                                  readings+'No. of Data Rows : 1\n'),
            'source interval after op current': good_op+elapsed.format('1.234')+elapsed.format('0.000'),
            'third interval': timed_log(extra=elapsed.format('0.000')),
            'malformed third interval': timed_log(extra=elapsed.format('unavailable')),
        }
        timing_failure = 'passive-load: unusable ngspice source and operating point timing'
        cases.extend((name, None, log, unknown, [timing_failure], None) for name, log in bad_logs.items())
        for name, failed_probe, log, refused, expected, seconds in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory(dir=check.BUILD) as temp:
                scratch = Path(temp)
                runner = check.Runner(Path('ngspice'), scratch)
                outputs = {'passive-load': log,
                           'inductor-load': '' if failed_probe == 'inductor-load' else coil_log}

                def simulator(command, *, cwd, **kwargs):
                    self.assertEqual(command[1:4], ['-n', '-Dno_spinit', '-b'])
                    self.assertEqual(kwargs['timeout'], check.CASE_HANG_GUARD_S)
                    payload = (cwd/'payload.cir').read_text()
                    self.assertIn('.lib "models/zpdk45_passive.lib" typ', payload)
                    self.assertIn('.if (0)', payload)
                    coil = cwd.name != 'passive-load'
                    self.assertEqual('Xcoil d 0 ind_spiral' in payload, coil)
                    self.assertEqual('.lib "models/zpdk45_inductor.lib" typ' in payload, cwd.name == 'inductor-load')
                    if cwd.name == 'inductor-missing-library':
                        self.assertEqual(command[-1], 'payload.cir')
                        return SimpleNamespace(returncode=1, stdout=refused)
                    self.assertEqual(command[-1], 'driver.cir')
                    return SimpleNamespace(returncode=int(cwd.name == failed_probe), stdout=outputs[cwd.name])

                with patch.object(execution, 'run_process', side_effect=simulator):
                    failures, readings = check.passive_load_times(runner, Path('models'))
                self.assertEqual(failures, expected)
                self.assertEqual(runner.load_rows, list(readings.values()))
                expected_seconds = {'passive-load': seconds}
                if includes_coil:
                    expected_seconds['inductor-load'] = None if failed_probe == 'inductor-load' else (.700, .003)
                for probe, intervals in expected_seconds.items():
                    row = readings[probe]
                    self.assertEqual(row['exit_code'], int(probe == failed_probe))
                    if intervals is None:
                        self.assertNotIn('source_seconds', row)
                        self.assertNotIn('op_seconds', row)
                    else:
                        self.assertEqual((row['source_seconds'], row['op_seconds']), intervals)
                        clock = 'elapsed' if probe == 'passive-load' else 'CPU'
                        self.assertEqual((row['source_clock'], row['op_clock']), (clock, clock))
                if not includes_coil:
                    self.assertEqual(readings.keys(), {'passive-load'})
                    continue
                self.assertEqual(readings.keys(), {'passive-load', 'inductor-load', 'inductor-missing-library'})
                refusal = readings['inductor-missing-library']
                self.assertEqual(refusal['exit_code'], 1)
                self.assertEqual(refusal['missing_subcircuit_detected'], refused == unknown)
                self.assertEqual(refusal.get('diagnostic'), unknown.strip() if refused == unknown else None)

    def test_timeout_returns_two_with_named_case_and_keeps_completed_batch_counts(self):
        run_thread_fixture(self.assert_timeout_preserves_completed_batch, 'library simulator error fixture',
                           WORKER_FIXTURE_SECONDS)

    def assert_timeout_preserves_completed_batch(self, *, withhold=False):
        from types import SimpleNamespace
        import subprocess
        import threading
        with tempfile.TemporaryDirectory(dir=check.BUILD) as temp:
            scratch = Path(temp)
            (scratch/'bin').mkdir()
            executable = scratch/'bin/ngspice'
            executable.write_text('test executable')
            executable.chmod(0o700)
            cases = [check.Case(name, Path('library.lib'), 'tt', 'nfet_core', {})
                     for name in ('good-before', 'timed-out', 'good-after')]
            timeouts = []
            ready = threading.Barrier(4 if withhold else 3)
            def process(command, **kwargs):
                if '--version' in command:
                    self.assertEqual(kwargs['timeout'], check.VERSION_HANG_GUARD_S)
                    return SimpleNamespace(stdout='ngspice-44.2', returncode=0)
                timeouts.append(kwargs['timeout'])
                if 'simulator-preflight' not in command[-1]:
                    operation = 'library simulator barrier'
                    with fixture_timing(operation):
                        try:
                            ready.wait(timeout=WORKER_BARRIER_SECONDS)
                        except threading.BrokenBarrierError as error:
                            raise FixtureHang(operation, WORKER_BARRIER_SECONDS) from error
                if 'timed-out' in command[-1]:
                    raise subprocess.TimeoutExpired(command, kwargs['timeout'])
                return SimpleNamespace(returncode=0, stdout='i(vd) = -0.001\nv(d) = 1\n', stderr='')
            # This fixture synchronizes three mock commands; it needs its own
            # budget regardless of the surrounding pure-suite process limit.
            with patch.dict(os.environ, TOOLS_PREFIX=str(scratch), ZPDK45_JOBS='3'), \
                 patch.object(check, 'BUILD', scratch), patch.object(check, 'inventory'), \
                 patch.object(check, 'case_plan', return_value={
                     'simulator-preflight', 'good-before', 'timed-out', 'good-after', 'later-stage'}), \
                 patch.object(check, 'range_cases', return_value=iter(cases)), \
                 patch.object(execution, 'run_process', side_effect=process), \
                 patch.object(check, 'ThreadPoolExecutor', wraps=check.ThreadPoolExecutor) as pool, \
                 redirect_stdout(io.StringIO()):
                self.assertEqual(check.main(['--jobs', '64', '--out', str(scratch/'out.json')]), 2)
            self.assertEqual([entry.kwargs for entry in pool.call_args_list],
                             [dict(max_workers=3), dict(max_workers=3)])
            result = json.loads((scratch/'libraries.json').read_text())
            self.assertEqual(result['verdict'], 'ERROR')
            observations = [json.loads(line) for line in (scratch/'libraries/observations.jsonl').read_text().splitlines()]
            if withhold:
                self.assertIn('library simulator barrier hung', result['error'])
                self.assertCountEqual(result['could_not_run'], [case.name for case in cases])
                self.assertEqual((result['cases_planned'], result['cases_ran']), (5, 1))
                self.assertEqual([row['name'] for row in observations], ['simulator-preflight'])
                return
            self.assertEqual(result['could_not_run'], ['timed-out'])
            self.assertIn('could not run timed-out', result['error'])
            self.assertEqual((result['cases_planned'], result['cases_ran']), (5, 3))
            self.assertEqual((result['instances_tried'], result['unclassified']), (3, 0))
            self.assertEqual([r['name'] for r in observations], ['simulator-preflight', 'good-before', 'good-after'])
            self.assertEqual(timeouts, [check.CASE_HANG_GUARD_S] + [result['case_timeout_seconds']]*3)
            aggregate = json.loads((scratch/'out.json').read_text())
            self.assertEqual((aggregate['counts']['cases_planned'], aggregate['counts']['cases_ran']), (5, 3))

    def assert_exception_cancels_queued_cases(self, exception):
        run_thread_fixture(lambda: self.assert_cancellation(exception), 'library cancellation fixture',
                           WORKER_FIXTURE_SECONDS)

    def assert_cancellation(self, exception, *, withhold=False):
        import threading
        released = threading.Event()
        entered = threading.Event()
        cancelled = threading.Event()
        hangs = []
        original_completed = check.as_completed
        def ordered(futures):
            futures = list(futures)
            if withhold:
                wait_for_event(entered, 'library cancellation case start', CANCELLATION_COORDINATOR_SECONDS)
            yield futures[0]
            # Runner cancels queued cases before asking for the next result.
            cancelled.set()
            if not withhold:
                released.set()
            yield from original_completed(futures[1:])
        def run(case):
            if case.name == 'timeout':
                raise exception
            entered.set()
            try:
                wait_for_event(cancelled, 'library coordinator finishing cancellation',
                               CANCELLATION_COORDINATOR_SECONDS)
                wait_for_event(released, 'library case waiting for cancellation release', WORKER_RELEASE_SECONDS)
            except FixtureHang as error:
                hangs.append(str(error))
                raise
            return dict(name=case.name)
        with tempfile.TemporaryDirectory(dir=check.BUILD) as temp:
            runner = check.Runner(Path('ngspice'), Path(temp))
            cases = [check.Case(name, None, '', '', {}) for name in
                     ['timeout']+['queued-'+str(k) for k in range(100)]]
            with patch.object(runner, 'run', side_effect=run), \
                    patch.object(check, 'as_completed', side_effect=ordered):
                with self.assertRaisesRegex(type(exception), str(exception)):
                    runner.batch(cases, 1)
            self.assertEqual(len(runner.planned), 101)
            if withhold:
                self.assertEqual(runner.rows, [])
                self.assertEqual(runner.could_not_run, ['timeout', 'queued-0'])
                self.assertEqual(hangs, ['library case waiting for cancellation release hung '
                                         '(timed out after 0.5 seconds)'])
                return
            self.assertLessEqual(len(runner.rows), 1)
            self.assertEqual(runner.could_not_run, ['timeout'])

    def test_timeout_cancels_queued_cases_and_preserves_running_results(self):
        self.assert_exception_cancels_queued_cases(check.CouldNotRun('could not run timeout: simulator timeout'))

    def test_other_exceptions_cancel_queued_cases_and_preserve_running_results(self):
        self.assert_exception_cancels_queued_cases(ValueError('case defect'))

    def test_worker_barrier_hang_is_distinct_from_simulator_timeout(self):
        self.assertEqual(WORKER_BARRIER_SECONDS, 10)
        with patch(__name__ + '.WORKER_BARRIER_SECONDS', .5):
            run_thread_fixture(lambda: self.assert_timeout_preserves_completed_batch(withhold=True),
                               'library simulator error fixture', WORKER_FIXTURE_SECONDS)

    def test_worker_hang_during_cancellation_cannot_complete_a_case(self):
        self.assertEqual(WORKER_RELEASE_SECONDS, 10)
        with patch(__name__ + '.WORKER_RELEASE_SECONDS', .5):
            run_thread_fixture(lambda: self.assert_cancellation(ValueError('case defect'), withhold=True),
                               'library cancellation fixture', WORKER_FIXTURE_SECONDS)

    def test_worker_hang_wait_starts_after_delayed_cancellation(self):
        from time import sleep

        wait = wait_for_event

        def delay_coordinator(event, operation, timeout):
            wait(event, operation, timeout)
            if operation == 'library cancellation case start':
                sleep(.75)

        with patch(__name__ + '.wait_for_event', new=delay_coordinator):
            self.test_worker_hang_during_cancellation_cannot_complete_a_case()

    def test_executor_shutdown_cannot_keep_a_deadlocked_fixture_alive(self):
        from concurrent.futures import ThreadPoolExecutor
        import subprocess
        self.assertEqual(WORKER_FIXTURE_SECONDS, 4.25)
        with tempfile.TemporaryDirectory(dir=check.BUILD) as directory:
            marker = Path(directory)/'simulator-pids'
            fixture_pid = Path(directory)/'fixture-pid'

            def blocked():
                fixture_pid.write_text(str(os.getpid()))
                with ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(subprocess.run, detached_sleeping_tree(marker))
                    wait_for_future(future, 'fixture blocked simulator future', .1)

            with self.assertRaisesRegex(FixtureHang, 'fixture executor shutdown hung'):
                run_thread_fixture(blocked, 'fixture executor shutdown', .5)
            assert_reaped(self, int(fixture_pid.read_text()))
            assert_detached_tree_reaped(self, marker)

    def test_executor_exit_zero_requires_a_completion_record(self):
        operation = 'library executor fixture'
        with self.assertRaisesRegex(AssertionError, f'{operation} exited with status 0 without recording completion'):
            run_thread_fixture(lambda: os._exit(0), operation, WORKER_FIXTURE_SECONDS)

    def test_incomplete_plan_cannot_pass(self):
        self.assertEqual(check.outcome(dict(execution='RUN', verdict='PASS', cases_planned=3, cases_ran=2)), 2)
        self.assertEqual(check.outcome(dict(execution='RUN', verdict='PASS', cases_planned=3, cases_ran=3)), 0)

    def test_direct_limit_probes_follow_changed_contract_bounds(self):
        import shutil
        with tempfile.TemporaryDirectory(dir=check.BUILD) as temp:
            root = Path(temp)
            (root/'devices').mkdir()
            (root/'tech').mkdir()
            shutil.copyfile(check.ROOT/'tech/rules.json', root/'tech/rules.json')
            contract = json.loads((check.ROOT/'devices/nfet_core.json').read_text())
            contract['parameters']['W']['min'] += 10
            contract['parameters']['NF']['max'] -= 10
            contract['parameters']['M']['max'] -= 10
            (root/'devices/nfet_core.json').write_text(json.dumps(contract))
            points = dict(check.direct_limit_samples(root))
        ps = contract['parameters']
        self.assertEqual(points['excess_fingers']['nf'], ps['NF']['max']+1)
        self.assertEqual(points['excess_multiplier']['m'], ps['M']['max']+1)
        self.assertAlmostEqual(points['width_below_contract']['w'], (ps['W']['min']-.999)*1e-9)

    def test_preflight_has_no_library_and_failure_prevents_library_cases(self):
        from types import SimpleNamespace
        case = check.Case('preflight', None, '', '', {})
        self.assertNotIn('.lib ', check.deck(case))
        self.assertNotIn('.model ', check.deck(case))
        self.assertIn('Rprobe d 0 1000', check.deck(case))
        with tempfile.TemporaryDirectory(dir=check.BUILD) as temp:
            scratch = Path(temp)
            (scratch/'bin').mkdir()
            executable = scratch/'bin/ngspice'
            executable.write_text('test executable')
            executable.chmod(0o700)
            def process(command, **kwargs):
                return SimpleNamespace(returncode=0 if '--version' in command else 1,
                    stdout='ngspice-44.2' if '--version' in command else '',
                    stderr='' if '--version' in command else 'no writable temporary directory')
            with patch.dict(os.environ, TOOLS_PREFIX=str(scratch)), \
                 patch.object(check, 'BUILD', scratch), \
                 patch.object(execution, 'run_process', side_effect=process), \
                 patch.object(check, 'range_cases') as library_cases, \
                 redirect_stdout(io.StringIO()):
                self.assertEqual(check.main([]), 2)
            library_cases.assert_not_called()
            result = json.loads((scratch/'libraries.json').read_text())
            self.assertEqual(result['execution'], 'NOT_RUN')
            self.assertEqual(result['instances_tried'], 1)
            self.assertIn('simulator preflight failed (no library)', result['error'])
            self.assertIn('no writable temporary directory', result['error'])

    def test_geometry_covers_all_sections_sign_masks_and_range_samples(self):
        import itertools
        all_cases = list(check.range_cases())
        for filename in ('zpdk45_corner.lib', 'zpdk45_mc.lib'):
            text = (check.ROOT/'models/lib'/filename).read_text()
            for section in check.LIBRARIES[filename]:
                for polarity in 'np':
                    cases = [c for c in all_cases if (c.library.name,c.section,c.device) ==
                             (filename,section,polarity+'fet_core_x')]
                    explicit = [c for c in cases if c.category=='geometry']
                    nominal = [c for c in cases if '-valid-' in c.name]
                    self.assertEqual(len(explicit),3*len(nominal))
                    self.assertTrue(any(c.params['nf']>1 for c in explicit))
                    for mask in itertools.product((False,True),repeat=4):
                        if not any(mask) or all(mask):
                            continue
                        wanted = {k for k,on in zip(check.PARAMETERS,mask) if on}
                        partial = [c for c in cases if c.category=='geometry_partial'
                                   and set(c.params)&set(check.PARAMETERS)==wanted]
                        self.assertEqual(len(partial),2)
                        for c in partial:
                            self.assertEqual(c.expected,'refused')
                            self.assertEqual(c.refusal,'zpdk45_refuse_junction_geometry_partial')
                            mutated = check.delete_guard(text,c)
                            self.assertEqual(text.count(c.refusal)-mutated.count(c.refusal),1)

    def test_each_transistor_guard_has_a_named_refusal_and_deletion(self):
        for filename in ('zpdk45_corner.lib', 'zpdk45_mc.lib'):
            text = (check.ROOT/'models/lib'/filename).read_text()
            for section in check.LIBRARIES[filename]:
                for polarity in 'np':
                    cases = [c for c in check.range_cases() if c.category == 'range' and
                             c.refusal and (c.library.name, c.section, c.device) ==
                             (filename, section, polarity+'fet_core_x')]
                    self.assertEqual(len(cases), 12)
                    for case in cases:
                        if case.refusal.endswith('nf_below_min'):
                            self.assertGreater(case.params['w'], 0)
                            self.assertEqual(case.params['nf'], 0)
                    self.assertEqual(len({c.refusal for c in cases}), 12)
                    for case in cases:
                        mutated = check.delete_guard(text, case)
                        self.assertEqual(len(text.splitlines())-len(mutated.splitlines()), 3)
                        # Only one instance of this guard, in this section/device, disappears.
                        self.assertEqual(text.count(case.refusal)-mutated.count(case.refusal), 1)
        with self.assertRaisesRegex(ValueError, 'section or refusal'):
            check.delete_guard(text, check.Case('bad', Path('lib'), 'absent', 'nfet_core_x', {}))

    def test_refusal_verdict_requires_the_intended_name(self):
        row = dict(name='bad-width', expected='refused', observed='refused',
                   required_refusal='zpdk45_refuse_wf_below_min', refusal_bound=False)
        self.assertEqual(check.case_failures([row]),
                         ['bad-width: missing refusal zpdk45_refuse_wf_below_min'])
        self.assertFalse(check.case_failures([dict(row, refusal_bound=True)]))
        self.assertTrue(check.case_failures([dict(row, observed='accepted', refusal_bound=True)]))
        self.assertTrue(check.case_failures([dict(row, observed='error', refusal_bound=True)]))

    def test_refusal_matching_does_not_accept_another_guard_or_partial_name(self):
        from types import SimpleNamespace
        name = 'zpdk45_refuse_nf_below_min'
        with tempfile.TemporaryDirectory(dir=check.BUILD) as temp:
            runner = check.Runner(Path('ngspice'), Path(temp))
            case = check.Case('binding', Path('library.lib'), 'tt', 'nfet_core_x', {},
                              'refused', refusal=name)
            for found, expected in ((name, True), (name+'_extra', False),
                                    ('zpdk45_refuse_wf_below_min', False), ('', False)):
                process = SimpleNamespace(returncode=1, stdout=(
                    'm.xdut.mref d g 0 0 xdut.'+found+' w=1u l=1u\n'
                    'could not find a valid modelname'), stderr='')
                with patch.object(execution, 'run_process', return_value=process):
                    row = runner.run(case)
                self.assertEqual(row['observed'], 'refused')
                self.assertEqual(row['refusal_bound'], expected)

    def test_unclassified_output_is_a_library_finding(self):
        with tempfile.TemporaryDirectory(dir=check.BUILD) as temp:
            runner = check.Runner(Path('ngspice'), Path(temp))
            case = check.Case('unclassified', Path('library.lib'), 'tt', 'nfet_core', {})
            from types import SimpleNamespace
            process = SimpleNamespace(returncode=0, stdout='unexpected output', stderr='')
            with patch.object(execution, 'run_process', return_value=process):
                rows = runner.batch([case], 1)
            self.assertEqual(rows[0]['observed'], 'error')
            self.assertTrue(check.case_failures(rows))
            self.assertEqual(check.outcome(dict(execution='RUN', verdict='FAIL')), 1)

    def test_inventory_detects_extra_section_and_missing_device(self):
        with tempfile.TemporaryDirectory(dir=check.BUILD) as temp:
            root = Path(temp)
            destination = root/'models/lib'
            destination.mkdir(parents=True)
            for filename in check.LIBRARIES:
                (destination/filename).write_text((check.ROOT/'models/lib'/filename).read_text())
            base = destination/'zpdk45.lib'
            original = base.read_text()
            base.write_text(original+'\n.lib extra\n.endl extra\n')
            with self.assertRaisesRegex(ValueError, 'section inventory'):
                check.inventory(root)
            base.write_text(original.replace('.endl tt', '.subckt unexpected a b\n.ends\n.endl tt'))
            with self.assertRaisesRegex(ValueError, 'device inventory'):
                check.inventory(root)
            base.write_text(original)
            passive = destination/'zpdk45_passive.lib'
            passive.write_text(passive.read_text().replace('.endl typ', '.subckt ind_spiral a b\n.ends\n.endl typ'))
            with self.assertRaisesRegex(ValueError, 'zpdk45_passive.lib/typ: device inventory'):
                check.inventory(root)

    def test_width_conversion_uses_total_width_and_decks_respect_polarity(self):
        params = check.spice_params('nfet_core_x', dict(W=100, L=50, NF=3, M=2))
        self.assertAlmostEqual(params['w'], 300e-9)
        self.assertEqual(params['m'], 2)
        case = check.Case('test', Path('example.lib'), 'ff', 'pfet_core_x', params)
        deck = check.deck(case)
        self.assertIn('vd d 0 -0.5', deck)
        self.assertIn('vg g 0 -1', deck)
        self.assertIn('Xdut d g 0 0 pfet_core_x', deck)
        self.assertEqual(check.spice_params('cap_mom', dict(bottom='metal3', top=4)),
                         dict(bottom=3, top=4))

    def test_formula_and_scaling_comparisons_detect_faults(self):
        row = dict(name='resistor', observed='accepted', values={'i(vd)': -1/55, 'v(d)': 1})
        self.assertTrue(check.resistor_matches(row, 55))
        self.assertFalse(check.resistor_matches(row, 49.5))
        self.assertTrue(check.resistor_matches(row, 55*1.0005))
        self.assertFalse(check.resistor_matches(row, 55*1.002))
        self.assertFalse(check.resistor_matches(dict(row, observed='refused'), 55))
        self.assertTrue(check.same_current(-3e-3, -1e-3*3))
        self.assertFalse(check.same_current(-2e-3, -1e-3*3))
        for changes in ({'observed': 'refused'}, {'values': {'i(vd)': 0, 'v(d)': 1}}):
            with self.assertRaises(ValueError):
                check.resistance(dict(row, **changes))

    def test_mixed_models_require_equal_finite_currents(self):
        from types import SimpleNamespace
        def observations(shift_mixed=False):
            def batch(cases, jobs):
                return [dict(name=c.name, library=c.library.name, section=c.section,
                    device=c.device, expected=c.expected, observed='accepted',
                    values={'i(vd)': .002 if shift_mixed and 'base-last' in c.name else .001, 'v(d)': .5},
                    redefinition_warning=False, model_lookup_refusal=False)
                        for c in cases]
            return check.mixed_direct_and_subcircuit(SimpleNamespace(batch=batch), check.ROOT, 1)
        rows = observations()
        self.assertEqual(len(rows), 20)
        self.assertTrue(all(r['expected_with_base'] == 'accepted' and r['reproduced'] for r in rows))
        self.assertTrue(all(not r['reproduced'] for r in observations(True)))

    def test_unclassified_guard_deletion_is_not_a_detected_control(self):
        case = next(c for c in check.range_cases() if c.refusal and c.category == 'range')
        original = dict(name=case.name, expected='refused', observed='refused',
                        required_refusal=case.refusal, refusal_bound=True)
        error = dict(original, name=case.name+'-deleted', observed='error', refusal_bound=False)
        with tempfile.TemporaryDirectory(dir=check.BUILD) as temp:
            runner = check.Runner(Path('ngspice'), Path(temp))
            runner.rows = [original]
            with patch.object(check, 'range_cases', return_value=iter([case])), \
                 patch.object(runner, 'batch', return_value=[error]):
                controls = check.guard_deletion_controls(runner, check.ROOT, 1)
            self.assertFalse(controls[0]['detected'])

    def test_main_fails_for_unclassified_control_even_if_control_reports_success(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory(dir=check.BUILD) as temp:
            scratch = Path(temp)
            (scratch/'bin').mkdir()
            executable = scratch/'bin/ngspice'
            executable.write_text('test executable')
            executable.chmod(0o700)
            def deletion(runner, root, jobs):
                runner.rows.append(dict(name='unclassified-control', library='copy.lib',
                    section='tt', device='nfet_core_x', category='guard_deletion',
                    expected='refused', observed='error', required_refusal=None,
                    refusal_bound=True, values={}))
                return [dict(detected=True)]
            with patch.dict(os.environ, TOOLS_PREFIX=str(scratch)), \
                 patch.object(check, 'BUILD', scratch), \
                 patch.object(check, 'inventory'), \
                 patch.multiple(check, preflight=lambda _: {'observed': 'accepted', 'wall_seconds': .001},
                                case_plan=lambda *_: {'unclassified-control'}), \
                 patch.object(check, 'range_cases', return_value=iter([])), \
                 patch.object(execution, 'run_process', return_value=SimpleNamespace(stdout='ngspice-44.2', returncode=0)), \
                 patch.object(check, 'measurements', return_value=([], [])), \
                 patch.object(check, 'multipliers', return_value=([], [])), \
                 patch.object(check, 'section_comparison', return_value=([], [], dict(detected=True))), \
                 patch.object(check, 'guard_deletion_controls', side_effect=deletion), \
                 patch.object(check, 'controls_and_limits', return_value=({}, [])), \
                 patch.object(check, 'mixed_direct_and_subcircuit', return_value=[]), \
                 patch.object(check, 'top_level_models', return_value=[]), \
                 patch.object(check, 'private_model_bindings', return_value=([], dict(unsuffixed_control_detected=True))), \
                 patch.object(check, 'computed_counts', return_value=([], dict(tolerance_removal_detected=True))), \
                 patch.object(check, 'passive_load_times', return_value=([], {})), \
                 patch.object(check, 'mismatch_load_time', return_value=([], dict(control_detected=True))), \
                 patch.object(check, 'mismatch_statistics', return_value=([], dict(doubled_random_control=dict(detected=True)))), \
                 patch.object(check, 'numerical_controls', return_value=dict(detected=True)), \
                 redirect_stdout(io.StringIO()):
                self.assertEqual(check.main([]), 1)
            result = json.loads((scratch/'libraries.json').read_text())
            self.assertEqual(result['failures'], ['unclassified-control: unclassified simulator output'])
            self.assertEqual(result['unclassified'], 1)

    def test_main_returns_one_for_unclassified_native_output(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory(dir=check.BUILD) as temp:
            scratch = Path(temp)
            (scratch/'bin').mkdir()
            executable = scratch/'bin/ngspice'
            executable.write_text('test executable')
            executable.chmod(0o700)
            case = check.Case('unclassified-main', Path('library.lib'), 'tt', 'nfet_core', {})
            def process(command, **kwargs):
                return SimpleNamespace(returncode=0, stdout=(
                    'ngspice-44.2' if '--version' in command else 'unexpected output'), stderr='')
            with patch.dict(os.environ, TOOLS_PREFIX=str(scratch)), \
                 patch.object(check, 'BUILD', scratch), \
                 patch.object(check, 'inventory'), \
                 patch.object(check, 'preflight', return_value={'observed': 'accepted', 'wall_seconds': 2}), \
                 patch.object(check, 'range_cases', return_value=iter([case])), \
                 patch.object(execution, 'run_process', side_effect=process), \
                 redirect_stdout(io.StringIO()):
                self.assertEqual(check.main([]), 1)
            result = json.loads((scratch/'libraries.json').read_text())
            self.assertEqual(result['verdict'], 'FAIL')
            self.assertEqual(result['execution'], 'RUN')
            self.assertGreater(result['unclassified'], 0)
            self.assertGreaterEqual(result['case_timeout_seconds'], 6000)

    def test_missing_environment_and_unwritable_output_are_errors(self):
        with tempfile.TemporaryDirectory(dir=check.BUILD) as temp, patch.dict(os.environ), redirect_stdout(io.StringIO()):
            os.environ.pop('TOOLS_PREFIX', None)
            with patch.object(check, 'BUILD', Path(temp)):
                self.assertEqual(check.main([]), 2)
                result = json.loads((Path(temp)/'libraries.json').read_text())
                self.assertEqual(result['execution'], 'NOT_RUN')
                self.assertEqual(result['verdict'], 'ERROR')
                self.assertEqual(result['error'], 'TOOLS_PREFIX is not set')
            blocked = Path(temp)/'blocked'
            blocked.write_text('deliberate output failure')
            with patch.object(check, 'BUILD', blocked), redirect_stderr(io.StringIO()):
                self.assertEqual(check.main([]), 2)
        for result, code in ((dict(execution='NOT_RUN', verdict='PASS'), 2),
                             (dict(execution='RUN', verdict='ERROR'), 2),
                             (dict(execution='RUN', verdict='FAIL'), 1),
                             (dict(execution='RUN', verdict='PASS'), 0)):
            self.assertEqual(check.outcome(result), code)
