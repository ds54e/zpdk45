# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Analog design contracts, synthetic waveform criteria and outcome controls."""
from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from examples.analog import schematic
from examples.analog.sim import benches, netlist
from checks.examples import waveforms
from checks.examples.check import (COMPARATOR_FAULTS, comparator_fault,
                                   comparator_edge, comparator_corner_observations,
                                   compare_comparator_record,
                                   check_native_netlist, lvs_faults,
                                   check_installed_netlist, check_installed_deck,
                                   check_installed_views)
from generators.klayout import netlist_ref
from generators.klayout.pdk import library_selectors


def metadata(bench):
    return benches.deck(bench, netlist.render(netlist.load(bench.split('_', 1)[0])))[1]


def assess(bench, rows, status=0, output=''):
    meta = metadata(bench)
    text = ' '.join(meta['columns'])+'\n'+'\n'.join(' '.join(map(str, r)) for r in rows)+'\n'
    return waveforms.assess(status, output, text, meta)


class AnalogSimTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        inventory = Path(directory.name)/'selectors.json'
        inventory.write_text(json.dumps(library_selectors()))
        patcher = patch.object(netlist_ref, 'SELECTOR_INVENTORY', inventory)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_shared_design_round_trip(self):
        for name in netlist.DESIGN_NAMES:
            design = netlist.load(name)
            text = netlist.render(design)
            actual, ignored = netlist_ref.parse(text, name.upper())
            self.assertFalse(ignored)
            self.assertEqual(actual['devices'], netlist.specification(design)['devices'])
            self.assertEqual({n[0] for n in actual['expected_nets']}, set(design['nets']))
            self.assertEqual(sum(line.startswith('X') for line in text.splitlines()), len(design['devices']))
            self.assertNotIn('_unchecked', schematic.render(design))
            for corner in schematic.CORNERS:
                selected = '\n'.join(f'.lib {lib} {sec}' for lib, sec in schematic.selectors(corner))
                native = text.replace('.ends ', selected+'\n.ends ')
                check_native_netlist(native, design, corner)
                with self.assertRaises(AssertionError):
                    check_native_netlist(native.replace('w=0.000001 ', 'w=0.0000010025 ', 1), design, corner)

    def test_parameter_and_topology_refusals(self):
        mutations = [lambda d: d['devices'][0]['parameters'].update(W=91),
                     lambda d: d['devices'][0]['parameters'].update(NF=1.5),
                     lambda d: d['devices'][0]['terminals'].update(G='absent'),
                     lambda d: d['pins'].append(d['pins'][0])]
        for mutate in mutations:
            d = netlist.load('inv'); mutate(d)
            with self.assertRaises(ValueError): netlist.render(d)
            with self.assertRaises(ValueError): schematic.render(d)

    def test_comparator_pins_and_ota_sizes(self):
        design = netlist.load('comparator')
        self.assertEqual(design['pins'], ['VDD', 'VSS', 'VRAMP', 'VIN', 'IBIAS', 'CMP'])
        ota = netlist.load('ota5t')
        self.assertEqual([d['parameters'] for d in design['devices'][:6]],
                         [d['parameters'] for d in ota['devices']])

    def test_comparator_deck_stimulus_and_faults(self):
        circuit = netlist.render(netlist.load('comparator'))
        lo, hi = benches.COMPARATOR_RANGE_V
        self.assertGreaterEqual(hi-lo, Decimal('0.3'))
        self.assertEqual(benches.COMPARATOR_INPUTS_V['comparator_mid'], (lo+hi)/2)
        self.assertEqual(benches.COMPARATOR_INPUTS_V.keys(), COMPARATOR_FAULTS.keys())
        for bench, fault in COMPARATOR_FAULTS.items():
            text, meta = benches.deck(bench, circuit)
            self.assertAlmostEqual((meta['ramp_end_s']-meta['ramp_start_s'])*float(hi-lo),
                                   32e-9, places=17)
            command = next(line.split() for line in text.splitlines() if line.startswith('tran '))
            self.assertLessEqual(float(command[-1].removesuffix('p')), 10)
            self.assertIn('CLOAD cmp vss 6.2f', text)
            changed = comparator_fault(text, fault)
            self.assertEqual(changed[changed.index('.control'):], text[text.index('.control'):])
            if fault == 'inputs_exchanged':
                self.assertIn('XDUT vdd vss vin vramp ibias cmp COMPARATOR', changed)
            elif fault == 'bias_off':
                self.assertIn('IBIAS vdd ibias 0\n', changed)
            else:
                self.assertNotRegex(changed, r'(?m)^XM[NP]2\b')
                self.assertEqual(len(re.findall(r'(?m)^XM[NP]1 CMP AMP ', changed)), 2)
            coarse = ' '.join(meta['columns'])+'\n'+f"0 0 {meta['vin_v']} 0 1e-5\n"
            coarse += f"{meta['stop_s']} 1 {meta['vin_v']} 1 1e-5\n"
            self.assertEqual(waveforms.assess(0, '', coarse, meta)['errors'], ['transient_grid'])

    def test_comparator_project_bounds_are_pinned(self):
        self.assertEqual(benches.COMPARATOR_BITS, 4)
        self.assertEqual(benches.COMPARATOR_RANGE_V, (Decimal('0.55'), Decimal('0.95')))
        self.assertEqual(benches.COMPARATOR_RANGE_STEP_V, Decimal('0.01'))
        points = benches.comparator_range_points()
        self.assertEqual(len(points), 41)
        self.assertEqual(points, tuple(Decimal(mv)/1000 for mv in range(550, 951, 10)))
        self.assertEqual(benches.COMPARATOR_OFFSET_LIMIT_V, Decimal('0.025'))
        self.assertEqual(benches.COMPARATOR_RAIL_FRACTION, Decimal('0.10'))
        self.assertEqual(benches.COMPARATOR_SAMPLING['load_fF'], Decimal('6.2'))
        self.assertEqual(benches.COMPARATOR_SAMPLING['conversion_ns'], Decimal('32'))
        meta = metadata('comparator_mid')
        self.assertEqual(meta['rail_fraction'], .10)
        self.assertEqual(meta['offset_limit_v'], .025)

    def test_comparator_transient_timing_is_pinned_in_each_deck(self):
        def require_timing(text):
            ramp, = re.findall(r'(?m)^VRAMP vramp vss PWL\((.+)\)$', text)
            start, initial, rise, low, end, _ = ramp.split()
            self.assertEqual((start, initial, rise, low), ('0', '0', '8n', '0'),
                             'initial hold')
            tran, = re.findall(r'(?m)^tran (.+)$', text)
            _, stop, _, max_step = tran.split()
            self.assertEqual(max_step, '5p', 'maximum step')
            self.assertTrue(end.endswith('n') and stop.endswith('n'))
            self.assertEqual(Decimal(stop[:-1]) - Decimal(end[:-1]), Decimal('8'),
                             'final hold')

        circuit = netlist.render(netlist.load('comparator'))
        for bench in benches.COMPARATOR_INPUTS_V:
            text, _ = benches.deck(bench, circuit)
            with self.subTest(bench=bench):
                require_timing(text)
                for original, replacement, fault in (
                        ('PWL(0 0 8n 0 ', 'PWL(0 0 9n 0 ', 'initial hold'),
                        (' 0 5p\n', ' 0 6p\n', 'maximum step')):
                    with self.subTest(fault=fault), self.assertRaisesRegex(AssertionError, fault):
                        require_timing(text.replace(original, replacement, 1))

    def test_comparator_trip_and_failure_detection(self):
        meta = metadata('comparator_mid') | dict(vin_v=.5, ramp_start_s=8e-9, ramp_end_s=20e-9,
                                                 stop_s=24e-9)
        times = [0, 4, 8, 10, 12, 14, 16, 18, 20, 22, 24]
        outputs = [0, 0, 0, 0, 0, .45, 1, 1, 1, 1, 1]
        rows = [[ns*1e-9, min(1, max(0, (ns-8)/12)), .5, out, 10e-6]
                for ns, out in zip(times, outputs)]
        measured, failures = waveforms.compare_ramp(rows, meta)
        self.assertFalse(failures)
        self.assertEqual(measured['rising_edges'], 1)
        self.assertEqual(measured['falling_edges'], 0)
        self.assertAlmostEqual(measured['delay_s']/1e-9, 2/11)
        self.assertAlmostEqual(measured['offset_v'], 2/11/12)
        self.assertAlmostEqual(measured['mean_supply_a'], 10e-6)
        for index, value, failure in ((1, .101, 'comparator_low_rail'),
                                      (-2, .899, 'comparator_high_rail'),
                                      (5, 0, 'comparator_offset'),
                                      (4, .5, 'comparator_transition')):
            with self.subTest(failure=failure):
                changed = deepcopy(rows)
                changed[index][3] = value
                self.assertIn(failure, waveforms.compare_ramp(changed, meta)[1])
        opposite = dict(measured, offset_v=-.01)
        spread, failures = waveforms.comparator_offset_spread(
            [dict(measured=v) for v in (measured, opposite)], meta['offset_limit_v'])
        self.assertAlmostEqual(spread, measured['offset_v']+.01)
        self.assertEqual(failures, ['comparator_offset_spread'])

    def test_comparator_static_trip_and_grid(self):
        bench = 'comparator_static_mid'
        meta = metadata(bench)
        trip = .750125
        rows = []
        for i in range(meta['points']):
            ramp = i*meta['dc_step_v']
            rows.append([ramp, ramp, meta['vin_v'], min(1, max(0, .5+(ramp-trip)*2000))])
        result = assess(bench, rows)
        self.assertFalse(result['errors'] or result['failed_checks'])
        self.assertAlmostEqual(result['measured']['static_trip_v'], trip)
        self.assertAlmostEqual(result['measured']['static_offset_v'], trip-meta['vin_v'])
        reversed_cmp = [[sweep, ramp, vin, 1-cmp] for sweep, ramp, vin, cmp in rows]
        reversed_result = assess(bench, reversed_cmp)
        self.assertIn('comparator_transition', reversed_result['failed_checks'])
        self.assertIsNone(reversed_result['measured']['static_offset_v'])
        rows[1][1] = 0
        self.assertEqual(assess(bench, rows)['errors'], ['comparator_dc_grid'])

    def test_comparator_edge_walk_stops_at_first_failure(self):
        lo = benches.COMPARATOR_RANGE_V[0]
        step = benches.COMPARATOR_EDGE_STEP_V
        visits = []

        def simulate_at(vin):
            visits.append(vin)
            return dict(measured=dict(vin_v=vin), errors=[],
                        failed_checks=['comparator_offset'] if vin == lo-2*step else [])

        start = dict(measured=dict(vin_v=lo), errors=[], failed_checks=[])
        edge = comparator_edge(simulate_at, lo, start, -1, 'comparator_offset')
        self.assertEqual(visits, [lo-step, lo-2*step])
        self.assertEqual(edge['passing']['measured']['vin_v'], lo-step)
        self.assertEqual(edge['failing']['measured']['vin_v'], lo-2*step)
        with self.assertRaisesRegex(AssertionError, 'expected comparator_high_rail'):
            comparator_edge(simulate_at, lo, start, -1, 'comparator_high_rail')

    def test_comparator_corner_observations_include_either_sign_and_missing_trip(self):
        cases = (('tt', 27, .03), ('ss', -40, .025), ('sf', -40, .026),
                 ('fs', 125, -.026), ('fs', -40, None))
        rows = [dict(bench='comparator_high', corner=c, temperature_c=t,
                     errors=[], measured=dict(offset_v=v)) for c, t, v in cases]
        selected = comparator_corner_observations(rows, dict(corner='tt', temperature_c=27))
        self.assertEqual([(r['corner'], r['temperature_c'], r['measured']['offset_v'])
                          for r in selected], list(cases[2:]))

    def test_comparator_record_checks_every_edge_input_and_observation(self):
        expected = json.loads((netlist.ROOT/'checks/examples/expected.json').read_text())
        edges = {end: {state: dict(measured=deepcopy(values)) for state, values in rows.items()}
                 for end, rows in expected['comparator_edges'].items()}
        observations = deepcopy(expected['comparator_corner_observations'])
        self.assertEqual(compare_comparator_record(edges, observations[::-1], expected), [])

        for end, rows in edges.items():
            for state in rows:
                changed = deepcopy(edges)
                changed[end][state]['measured']['vin_v'] += .001
                with self.subTest(end=end, state=state):
                    error, = compare_comparator_record(changed, observations, expected)
                    self.assertTrue(error.startswith('comparator edge inputs:'))

        error, = compare_comparator_record(edges, observations[1:], expected)
        self.assertTrue(error.startswith('comparator corner observations: missing [('))
        for key, changed in (('corner', 'tt'), ('temperature_c', 27), ('measured', dict(vin_v=.99))):
            extra = dict(observations[0], **{key: changed})
            with self.subTest(key=key):
                error, = compare_comparator_record(edges, [*observations, extra], expected)
                self.assertTrue(error.startswith('comparator corner observations: missing [], unexpected [('))

    def test_sections_and_conditions(self):
        for corner in schematic.CORNERS:
            for temp in (-40, 27, 125):
                for bench in benches.BENCHES:
                    text, meta = benches.deck(bench, netlist.render(netlist.load(bench.split('_', 1)[0])), corner, temp)
                    self.assertEqual(meta['temperature_c'], temp)
                    self.assertEqual(meta['section'], corner)
                    self.assertEqual(text.count('.lib '), 2)
                    self.assertEqual(text.count('.temp '), 1)
                    with self.assertRaises(ValueError): benches.lint(text+'\n.lib zpdk45_mc.lib tt\n', corner, temp)
        with self.assertRaises(ValueError): schematic.selectors('invalid')
        with self.assertRaises(ValueError): benches.deck('inv_dc', '', temperature=28)

    def test_transfer_bounds_and_error_controls(self):
        rows = [[i*.005, i*.005, 1-i*.005] for i in range(201)]
        good = assess('inv_dc', rows)
        self.assertEqual(good['failed_checks'], [])
        self.assertAlmostEqual(good['measured']['vm_v'], .5)
        for mutate, failure in [(lambda r: r[0].__setitem__(2, .8), 'inv_low_input_rail'),
                                (lambda r: r[100].__setitem__(2, .6), 'inv_not_nonincreasing'),
                                (lambda r: r[-1].__setitem__(2, .2), 'inv_high_input_rail')]:
            bad = deepcopy(rows); mutate(bad)
            self.assertIn(failure, assess('inv_dc', bad)['failed_checks'])
        for mutate, failure in [(lambda r: r[0].__setitem__(2, float('nan')), 'nonfinite'),
                                (lambda r: r[1].__setitem__(0, .2), 'dc_grid')]:
            bad = deepcopy(rows); mutate(bad)
            self.assertIn(failure, assess('inv_dc', bad)['errors'])
        self.assertIn('exit_status', assess('inv_dc', rows, status=1)['errors'])
        self.assertIn('native_error', assess('inv_dc', rows, output='Error: convergence')['errors'])

    def test_current_and_node_bounds(self):
        rows = [[i*.005, i*.005, 10e-6] for i in range(201)]
        self.assertEqual(assess('mirror_dc', rows)['measured']['ratio_at_0p5_v'], 1)
        rows[100][2] = 0
        self.assertEqual(assess('mirror_dc', rows)['failed_checks'], ['mirror_nonpositive_current'])
        nodes = [[0, 1, 0, .6, .6, .6, .5, .5, .2, .6]]
        self.assertEqual(assess('ota5t_op', nodes)['failed_checks'], [])
        for value in (-.002, 1.002):
            nodes[0][7] = value
            self.assertEqual(assess('ota5t_op', nodes)['failed_checks'], ['ota_node_outside_rails'])

    def test_interpolated_measurements(self):
        rows = []
        for i in range(221):
            f = 10**(i/20); gain = 100/(1+1j*f/1e6)
            rows.append([f, gain.real, gain.imag])
        data = assess('ota5t_ac', rows)
        self.assertFalse(data['errors'])
        self.assertAlmostEqual(data['measured']['low_frequency_gain_v_v'], 100, places=6)
        self.assertAlmostEqual(data['measured']['unity_gain_hz']/1e8, 1, places=3)
        self.assertAlmostEqual(data['measured']['phase_margin_deg'], 90.573, places=2)
        self.assertIsNone(waveforms.measure([[1, .2, 0], [10, .1, 0]], 'ota5t_ac')['unity_gain_hz'])
        delays = waveforms.measure([[0,0,1],[.4e-9,0,1],[.6e-9,1,1],[.8e-9,1,0],
                                   [1.4e-9,1,0],[1.6e-9,0,0],[1.8e-9,0,1]], 'inv_tran')
        self.assertAlmostEqual(delays['tphl_s_mean']/1e-9, .2)
        self.assertAlmostEqual(delays['tplh_s_mean']/1e-9, .2)

    def test_expected_outcome_changes_fail_both_ways(self):
        expected = json.loads((netlist.ROOT/'checks/examples/expected.json').read_text())
        self.assertEqual(set(expected['outcomes']), set(benches.BENCHES))
        rows = [dict(bench=k, errors=[], failed_checks=v[:], corner='tt', temperature_c=27) for k, v in expected['outcomes'].items()]
        self.assertEqual(waveforms.compare(rows, expected), [])
        rows[0]['failed_checks'] = []
        self.assertEqual(waveforms.compare(rows, expected),
                         ["inv_dc: expected class ['inv_not_nonincreasing'], found class []; errors []"])
        rows[1]['failed_checks'] = ['new_failure']
        self.assertEqual(waveforms.compare(rows, expected),
                         ["inv_dc: expected class ['inv_not_nonincreasing'], found class []; errors []",
                          "inv_tran: expected class [], found class ['new_failure']; errors []"])
        self.assertEqual(waveforms.compare(rows+rows[:1], expected), ['bench_inventory'])

    def test_installed_netlist_binding_and_faults(self):
        for name in netlist.DESIGN_NAMES:
            design = netlist.load(name)
            text = netlist.render(design)
            # Native expressions and selectors differ in spelling only.
            native = text.replace('w=0.000001 ', "w='1000*1*1e-9' ")
            native = native.replace('.ends ', '.lib zpdk45_mc.lib tt\n.lib zpdk45_passive.lib typ\n.ends ')
            check_installed_netlist(text, native, name)
            first = design['devices'][0]
            width = re.search(r'\bw=(\S+)', text)[0]
            for bad in (text.replace(width, 'w=0.0000010025', 1),
                        text.replace('nf=1', 'nf=2', 1),
                        text.replace('m=1', 'm=2', 1),
                        text.replace('l=0.0000005', 'l=0.0000005025', 1),
                        text.replace(' '.join(design['pins']), ' '.join(reversed(design['pins'])), 1),
                        text.replace(first['terminals']['D']+' '+first['terminals']['G'],
                                     first['terminals']['G']+' '+first['terminals']['D'], 1)):
                if bad != text:
                    with self.subTest(name=name, bad=bad), self.assertRaises((AssertionError, ValueError)):
                        check_installed_netlist(bad, native, name)
        # The LVS parser normalizes guarded and direct MOS onto one contract;
        # the installed binding must additionally preserve their model/form.
        text = netlist.render(netlist.load('inv'))
        bad = text.replace('XMN', 'MMN').replace('nfet_core_x', 'nfet_core')
        with self.assertRaisesRegex(AssertionError, 'installed netlist'):
            check_installed_netlist(bad, text, 'inv')

    def test_installed_deck_keeps_netlist_bytes(self):
        for bench in benches.BENCHES:
            text = netlist.render(netlist.load(bench.split('_', 1)[0]))
            deck, _ = benches.deck(bench, text)
            check_installed_deck(deck, text)
            for bad in (deck.replace('w=0.000001 ', 'w=0.0000010025 ', 1),
                        deck+text, deck.replace('.ends', '.ends  ', 1)):
                if bad != deck:
                    with self.assertRaisesRegex(AssertionError, 'deck netlist differs'):
                        check_installed_deck(bad, text)

    def test_installed_measurements_relative_comparison(self):
        rows = [dict(bench='test', corner='tt', temperature_c=27, errors=[],
                     points=3, failed_checks=[], measured=dict(x=2.0, ys=[0, 1e-15, None]))]
        self.assertEqual(waveforms.compare_paths(rows, deepcopy(rows)), 0)
        small = deepcopy(rows); small[0]['measured']['x'] *= 1+5e-10
        self.assertAlmostEqual(waveforms.compare_paths(small, rows)/5e-10, 1, places=5)
        mutations = [lambda r: r['measured'].update(x=2.0*(1+2e-9)),
                     lambda r: r['measured']['ys'].__setitem__(0, 1e-30),
                     lambda r: r['measured']['ys'].__setitem__(1, 1.1e-15),
                     lambda r: r['measured']['ys'].__setitem__(2, 0),
                     lambda r: r['measured'].update(x=float('nan')),
                     lambda r: r['measured'].update(x=True),
                     lambda r: r['measured'].pop('x'),
                     lambda r: r['measured']['ys'].pop(),
                     lambda r: r['failed_checks'].append('unexpected'),
                     lambda r: r['errors'].append('nonfinite'),
                     lambda r: r.update(points=2), lambda r: r.update(corner='ss')]
        for mutate in mutations:
            bad = deepcopy(rows); mutate(bad[0])
            with self.subTest(bad=bad), self.assertRaises(AssertionError):
                waveforms.compare_paths(bad, rows)
        for bad in ([], rows+rows):
            with self.assertRaises(AssertionError): waveforms.compare_paths(bad, rows)

    def test_limits_read_known_failure_and_refuse_its_removal(self):
        from models.fit.limits import analog_lines
        expected = json.loads((netlist.ROOT/'checks/examples/expected.json').read_text())
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root/'checks/examples/expected.json'
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(expected))
            self.assertIn('4.33697513404e-07 V', '\n'.join(analog_lines(root)))
            expected['measured']['inv_dc']['maximum_upturn_v'] = 2e-7
            path.write_text(json.dumps(expected))
            self.assertIn('2e-07 V', '\n'.join(analog_lines(root)))
            for mutate in (lambda e: e['outcomes'].update(inv_dc=[]),
                           lambda e: e['outcomes'].update(inv_dc=['unknown']),
                           lambda e: e['measured']['inv_dc'].update(maximum_upturn_v=0),
                           lambda e: e['conditions'].update(temperature_c=125)):
                bad = deepcopy(expected); mutate(bad)
                path.write_text(json.dumps(bad))
                with self.assertRaises(ValueError): analog_lines(root)

    def test_comparator_descriptions_render_from_measurements(self):
        from examples.analog.report import comparator_lines, render_readme
        from models.fit.limits import analog_lines

        root = netlist.ROOT
        expected = json.loads((root/'checks/examples/expected.json').read_text())
        readme = (root/'examples/analog/README.md').read_text()
        self.assertEqual(render_readme(readme, expected), readme)
        self.assertIn('\n'.join(comparator_lines(expected)), '\n'.join(analog_lines(root)))
        missing_trip = 'no transition and the output stayed low'
        self.assertIn(missing_trip, ' '.join(readme.split()))
        modified = deepcopy(expected)
        modified['comparator_corner_observations'] = []
        self.assertNotIn(missing_trip, ' '.join(render_readme(readme, modified).split()))

    def test_physical_faults_change_layout_not_reference(self):
        from examples.analog.layout.build import build
        design = netlist.load('inv'); before = deepcopy(design)
        base = build(design); faults = lvs_faults(design)
        self.assertEqual(set(faults), {'open', 'swapped', 'size'})
        self.assertEqual(len(faults['open'].rectangles), len(base.rectangles)-1)
        for layout in faults.values():
            self.assertNotEqual(layout.rectangles, base.rectangles)
            self.assertEqual(layout.labels, base.labels)
        self.assertEqual(design, before)

    def test_portable_generated_views_and_wrong_expected_value(self):
        from examples.analog.generate import install
        from examples.analog.layout.build import build
        with tempfile.TemporaryDirectory() as temp:
            out = install(temp)
            for name in netlist.DESIGN_NAMES:
                self.assertEqual((out/'layout'/(name+'.json')).read_bytes(),
                                 build(netlist.load(name)).canonical_bytes())
                self.assertEqual((out/'schematic'/(name.upper()+'.sch')).read_text(),
                                 schematic.render(netlist.load(name)))
            text = (out/'sim/inv_dc.cir').read_text()
            self.assertIn('../../../libs.tech/ngspice/zpdk45_mc.lib', text)
            self.assertNotIn(str(temp), text)
        meta = metadata('mirror_dc')
        text = ' '.join(meta['columns'])+'\n'+'\n'.join(
            f'{i*.005} {i*.005} 0.00001' for i in range(201))
        self.assertFalse(waveforms.assess(0, '', text, meta)['failed_checks'])
        self.assertEqual(waveforms.assess(0, '', text, meta, minimum_current_a=1)['failed_checks'],
                         ['mirror_nonpositive_current'])

    def test_installed_view_bytes_and_faults(self):
        from examples.analog.generate import install
        from examples.analog.layout.build import build
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            installed = install(root/'pdk')
            generated = root/'schematic'
            schematic.generate(generated)
            for name in netlist.DESIGN_NAMES:
                layout = build(netlist.load(name))
                source = generated/(name.upper()+'.sch')
                check_installed_views(installed, name, source, layout)
                for path in (installed/'schematic'/source.name,
                             installed/'layout'/(name+'.json')):
                    original = path.read_bytes()
                    # Valid text with only whitespace drift must still fail.
                    path.write_bytes(original+b'\n')
                    with self.subTest(name=name, file=path.name), self.assertRaisesRegex(
                            AssertionError, 'installed view bytes differ'):
                        check_installed_views(installed, name, source, layout)
                    path.write_bytes(original)

    def test_guide_ac_waveform_uses_bench_name_without_circuit_metadata(self):
        meta = {key: value for key, value in metadata('ota5t_ac').items()
                if key in ('bench', 'columns', 'points', 'section', 'temperature_c')}
        text = ' '.join(meta['columns'])+'\n'+'\n'.join(
            f'{10**(i/20)} 2 0' for i in range(meta['points']))
        result = waveforms.assess(0, '', text, meta)
        self.assertEqual(result['errors'], [])
        self.assertEqual(result['points'], 221)
        self.assertEqual(result['measured']['low_frequency_gain_v_v'], 2)

    def test_waveform_structure_refusals(self):
        meta = metadata('inv_dc')
        for bad in ('', 'wrong header\n', ' '.join(meta['columns'])+'\n0 0 1\n'):
            with self.assertRaises(ValueError): waveforms.parse(bad, meta)
