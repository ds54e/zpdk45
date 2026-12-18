# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Test the routed converter check and compare transient solver options."""
from dataclasses import replace
from hashlib import sha256
import json
from math import nextafter
from pathlib import Path
from tempfile import mkdtemp, TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.digital.paths.spice import Trace
from checks.mixed import converter, dual_domain_conversion_check as check
from examples.mixed.converter import dual_domain_bench as bench
from generators.symbols.schematic import thkox_library_source


BASELINE_OPTIONS = '.options tnom=27 reltol=1e-5 abstol=1e-14 vntol=1e-8'
APPROVED_OPTIONS = '.options tnom=27 reltol=1e-5 abstol=1e-12 vntol=1e-6 method=gear maxord=2'


def load_tests(loader, tests, pattern):
    # Discovery stays tool-free. Explicit module invocation also runs the native comparison.
    return loader.loadTestsFromTestCase(BenchTests) if pattern is not None else tests


def conversion_waveform(*, timed_out=True, power_on=False, early_done=None, late_data=False,
                        reset_glitch=False, stuck_done=False, done_fault=None, half_rail_pad=None):
    period = converter.PERIOD_PS
    half = period // 2
    start = converter.START_PS
    vin, code, done_cycle = (converter.TIMEOUT_REGION_V, converter.TIMEOUT_CODE,
                             converter.TIMEOUT_CODE) if timed_out else (.6, 4, 5)
    done = start + done_cycle * period
    clear = converter.FIRST_PS + 2 * period + 100
    clock = [(converter.FIRST_PS + i*half, 1-i % 2) for i in range(2*(converter.START_EDGE + 18))]
    pins = dict(cmp=[(0, 0.)], vin=[(0, vin)], vramp=[(0, converter.RAMP_BASE_V)])
    if not timed_out:
        pad_enable = start + 200
        equality = pad_enable + 1000 * (vin - converter.RAMP_BASE_V) / converter.SLOPE_V_NS
        pins['vramp'].append((equality, vin))
        pins['cmp'].append((equality + 100, 1.))
    for pin, events in (('clk', clock), ('rst_n', [(start-5*half, 1)]),
                        ('start', [(start-half, 1), (start+half, 0)])):
        for prefix, delay, supply in (('pad', 0, 1.8), ('io', 25, 1.8), ('core', 50, 1.)):
            pins[f'{prefix}_{pin}'] = [(0, 0.), *((t+delay, bit*supply) for t, bit in events)]
    done_events = [(0, int(power_on))]
    if power_on:
        done_events.append((clear, 0))
    if early_done is not None:
        edge = converter.FIRST_PS + early_done * period
        done_events.extend(((edge+300, 1), (edge+period-100, 0)))
    done_events.append((done, 1))
    outputs = {'done': done_events, 'ramp_en': [(0, 0), (start+100, 1), (done, 0)],
               **{f'data{i}': [(0, 0), (done-100, 1)] if code & (1 << i) else [(0, 0)] for i in range(4)}}
    for pin, events in outputs.items():
        for prefix, delay, supply in (('core', 0, 1.), ('io', 50, 1.8), ('pad', 100, 1.8)):
            if prefix == 'pad' and pin == 'data0' and late_data:
                delay += 200
            signals = pins[f'{prefix}_{pin}'] = [(t+delay if t else 0, bit*supply) for t, bit in events]
            if pin == 'done' and prefix == 'io' and done_fault is not None:
                signals[-1] = (done+delay, done_fault)
    if reset_glitch:
        idle = start - half + 50
        pins['pad_data0'][1:1] = [(idle-10, 1.8), (idle+10, 0.)]
    if stuck_done:
        pins['pad_done'] = [(0, 1.8)]
    if half_rail_pad:
        # Enter the plateau before the window opens at 7425 ps.
        pins[half_rail_pad][1:1] = [(7423, .9), (7926, 0.)]
    times = sorted({0, bench.END_PS} | {t + offset for steps in pins.values()
                                        for t, _ in steps if t > 0 for offset in (-1, 1)})
    return Trace([(time, *(next(value for t, value in reversed(steps) if t <= time)
                          for steps in pins.values())) for time in times], list(pins))


class BenchTests(unittest.TestCase):
    def test_slices_partition_the_established_sweep(self):
        parts = [bench.select_vin(f'{i}/5') for i in range(5)]
        self.assertEqual(parts[0], [(0, .55), (1, .625)])
        self.assertEqual([row for part in parts for row in part], list(enumerate(converter.INPUTS_V)))
        for bad in ('0/0', '-1/2', '2/2', '0/11', '1', '1/2/3'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                bench.select_vin(bad)

    def test_model_envelope(self):
        model = thkox_library_source(bench.ROOT).read_bytes()
        nominal = bench.Conditions()
        bench.validate_envelope(nominal, model)
        for conditions, content, message in ((replace(nominal, temp=85), model, 'temperature'),
                                             (replace(nominal, v_core=1.01), model, 'supply envelope'),
                                             (replace(nominal, v_core=1.00005), model, 'supply envelope'),
                                             (replace(nominal, v_io=0), model, 'supply envelope'),
                                             (replace(nominal, v_io=1.80005), model, 'supply envelope'),
                                             (replace(nominal, v_io=float('nan')), model, 'supply envelope'),
                                             (nominal, model + b' ', 'SHA-256')):
            with self.subTest(conditions=conditions, message=message), self.assertRaisesRegex(ValueError, message):
                bench.validate_envelope(conditions, content)

    def test_cli_refuses_invalid_inputs_before_creating_work_or_probing_tools(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        build = root/'build'
        models = build/'pdk'/bench.MODEL_DIR
        models.mkdir(parents=True)
        (models/bench.THICK_LIB).write_bytes(thkox_library_source(bench.ROOT).read_bytes())
        receipt = build/'piece.json'
        deck, manifest = root/'converter.spice', root/'manifest.json'
        deck.write_text('.include other.lib\n')
        external = ['--pex-spice', str(deck), '--pex-manifest', str(manifest)]
        record = dict(top='dut', rc_corner='typ', die_pex_sha256=sha256(deck.read_bytes()).hexdigest(),
                      ports=dict(zip(bench.PORTS, bench.PORTS)),
                      probes=dict(zip(bench.INTERNAL_PROBES, bench.INTERNAL_PROBES)))
        for args, fields, message in ((['--standalone-pex', '--temp', '85'], {}, 'temperature'),
                                      (['--standalone-pex', '--vin-slice', '5/5'], {}, 'VIN slice'),
                                      (external, {}, 'digest'),
                                      (external, record, 'Unsupported stitched SPICE card')):
            with (self.subTest(message=message), patch.object(bench, 'ROOT', root),
                  patch.object(bench, 'pinned_ngspice') as ngspice,
                  patch.object(bench, 'mapped_controller') as yosys):
                manifest.write_text(json.dumps(fields))
                self.assertEqual(check.main([*args, '--piece-out', str(receipt)]), 2)
                result = json.loads(receipt.read_text())
                self.assertIn(message, result['error'])
                self.assertEqual(result['conditions']['comparison_tolerance_V'],
                                 bench.TERMINAL_COMPARISON_TOLERANCE_V)
                self.assertEqual(list(build.glob('dual-domain-*')), [])
                ngspice.assert_not_called()
                yosys.assert_not_called()

    def test_terminal_audit_tracks_internal_and_body_pairs(self):
        cells = bench.definitions('''
.subckt top rail ground
Xchild rail ground leaf
.ends top
.subckt leaf vdd vss
Xm vdd sense vss well pfet_core_x w=1u
Rwell well vdd 1
.ends leaf
''')
        devices = tuple(bench.instance_devices(cells, 'top', ('rail', 'ground')))
        self.assertEqual(devices[0][2], ('rail', 'xdut.xchild.sense', 'ground', 'xdut.xchild.well'))
        trace = Trace([(0, 1., 0., 0., 1.), (10, 1., -.15, 0., 1.)], list(devices[0][2]))
        maxima, overdrives = bench.audit_terminals(trace, devices, bench.Conditions())
        peak = maxima['thin']
        self.assertEqual(peak['time_ps'], 10)
        self.assertAlmostEqual(peak['voltage_V'], 1.15)
        self.assertGreater(peak['voltage_V'], peak['limit_V'])
        self.assertEqual(overdrives[0]['cell'], 'xdut.xchild')

    def test_terminal_comparison_boundaries(self):
        self.assertEqual(bench.TERMINAL_COMPARISON_TOLERANCE_V, 1e-4)
        self.assertEqual(bench.THIN_MAX_V, 1.1)
        self.assertEqual(bench.Conditions().v_io, 1.8)
        for oxide, model, limit, voltages in (
            ('thin', 'nfet_core_x', 1.1, (1.100014, 1.10009, 1.10010, 1.10011, 1.113, 1.450)),
            ('thick', 'nfet_thkox_x', 1.8, (1.800014, 1.80009, 1.80010, 1.80011, 1.813, 2.150)),
            ('thick', 'nfet_thkox_x', 1.62, (1.620014, 1.62009, 1.62010, 1.62011, 1.633, 1.970)),
            # Binary float addition puts the edge one float below 1.13010.
            ('thick', 'nfet_thkox_x', 1.13, (1.130014, 1.13009, 1.13010, 1.13011, 1.143, 1.480))):
            conditions = bench.Conditions() if oxide == 'thin' else bench.Conditions(v_io=limit)
            devices = (('xdut.x0', model, ('ground', 'gate', 'ground', 'ground')),)
            feedthrough, below, edge, above, millivolts, large = voltages
            for voltage, fails in ((limit, False), (feedthrough, False),
                                   (below, False), (edge, False), (nextafter(edge, float('inf')), True),
                                   (above, True), (millivolts, True), (large, True)):
                with self.subTest(oxide=oxide, limit=limit, voltage=voltage):
                    trace = Trace([(0, 0., 0.), (10, 0., voltage)], ['ground', 'gate'])
                    maxima, overdrives = bench.audit_terminals(trace, devices, conditions)
                    peak = maxima[oxide]
                    self.assertEqual(peak['voltage_V'], voltage)
                    self.assertEqual(peak['limit_V'], limit)
                    self.assertEqual(peak['comparison_tolerance_V'], bench.TERMINAL_COMPARISON_TOLERANCE_V)
                    self.assertEqual(overdrives, [dict(peak, oxide=oxide, cell='xdut')] if fails else [])

    def test_terminal_comparison_rejects_nonfinite_voltage(self):
        devices = (('xdut.x0', 'nfet_core_x', ('ground', 'gate', 'ground', 'ground')),)
        for voltage in (float('nan'), float('inf'), float('-inf')):
            with self.subTest(voltage=voltage):
                trace = Trace([(0, 0., 0.), (10, 0., 1.)], ['ground', 'gate'])
                trace.samples[1] = (10, 0., voltage)
                with self.assertRaisesRegex(ValueError, 'Nonfinite transient terminal voltage'):
                    bench.audit_terminals(trace, devices, bench.Conditions())

    def test_point_reports_each_device_above_the_comparison_boundary(self):
        thin = 'nfet_core_x'
        thick = 'nfet_thkox_x'
        trace = Trace([(0, 0., 1.113, 1.8, 1.800014, 1.800110), (10, 0., 1.113, 1.8, 1.800014, 1.800110)],
                      ['ground', 'core', 'rail', 'feedthrough', 'over_rail'])
        devices = tuple((name, model, ('ground', gate, 'ground', 'ground')) for name,
                        model, gate in (('xdut.xctrl.x0', thin, 'core'),
                                        ('xdut.xout0.x0', thick, 'over_rail'), ('xdut.xout0.x1', thick, 'over_rail'),
                                        ('xdut.xout1.x0', thick, 'rail'), ('xdut.xout2.x0', thick, 'feedthrough')))
        with (TemporaryDirectory() as directory, patch.object(bench, 'simulate', return_value=trace),
              patch.object(check, 'decode', return_value=((), ())),
              patch.object(check, 'verify_replay', return_value={})):
            row = check.run_point(Path(directory)/'point', None, None, None, (None, devices),
                                  bench.Conditions(), .625, None, None)
        self.assertEqual(row['status'], 1)
        self.assertEqual(row['terminal_maxima']['thick']['voltage_V'], 1.800110)
        self.assertEqual([(f['device'], f['cell'], f['oxide'], f['limit_V']) for f in row['failures']],
                         [('xdut.xctrl.x0', 'xdut.xctrl', 'thin', 1.1), ('xdut.xout0.x0', 'xdut.xout0', 'thick', 1.8),
                          ('xdut.xout0.x1', 'xdut.xout0', 'thick', 1.8)])
        for failure in row['failures']:
            self.assertEqual(failure['comparison_tolerance_V'], bench.TERMINAL_COMPARISON_TOLERANCE_V)
            self.assertIn('comparison tolerance 0.1 mV', failure['diagnostic'])

    def test_bypass_catches_only_start_boundary_or_receiver_overdrive(self):
        network = bench.Network('', 'dut', {'core_start': 'xdut.io_start'}, {})
        devices = (('xdut.start_fet', 'nfet_core_x', ('d', 'xdut.io_start', 's', 'b')),
                   ('xdut.other_fet', 'nfet_core_x', ('d', 'xdut.cmp', 's', 'b')),
                   ('xdut.pad_fet', 'nfet_thkox_x', ('d', 'xdut.io_start', 's', 'b')))
        for criterion, device, voltage, expected in (('overdrive', 'xdut.start_fet', 1.113, False),
            ('overdrive', 'xdut.start_fet', 1.5, False), ('overdrive', 'xdut.other_fet', 1.8, False),
            ('overdrive', 'xdut.pad_fet', 1.84, False), ('overdrive', 'xdut.start_fet', 1.6, True),
            ('level-shifter', 'io_start to core_start changed edge order', 0., True),
            ('logic-level', 'core_start: unsettled', 0., True),
            ('logic-level', 'core_rst_n was unsettled', 0., False),
            ('level-shifter', 'core_startup lost an edge', 0., False)):
            with self.subTest(criterion=criterion, device=device, voltage=voltage):
                row = dict(status=1, failures=[dict(criterion=criterion, device=device,
                                                    voltage_V=voltage, diagnostic=device)])
                self.assertIs(check.caught_control('bypassed-shifter', row, network, devices,
                                                   bench.Conditions()), expected)

    def test_waveform_endpoint_normalizes_roundoff_after_grid_check(self):
        with TemporaryDirectory() as directory, patch.object(bench, 'END_PS', 10):
            path = Path(directory)/'transient.dat'
            path.write_text('time v(node)\n0 0\n9.99999999999e-12 1\n')
            waveform = bench.load_trace(path, {'pin': 'node'}, ['v(node)'])
            self.assertEqual(waveform.at('pin', 10), 1)
            path.write_text('time v(node)\n0 0\n8e-12 1\n')
            with self.assertRaisesRegex(ValueError, 'time grid'):
                bench.load_trace(path, {'pin': 'node'}, ['v(node)'])

    def test_simulation_emits_approved_solver_options(self):
        with (TemporaryDirectory() as directory, patch.object(bench, 'native'), patch.object(bench, 'load_trace')):
            work = Path(directory)
            (work/'ngspice.log').touch()
            network = bench.Network('', 'dut', {'node': 'node'}, {})
            bench.simulate('ngspice', work, (), network, ('Xdut node dut', ()), bench.Conditions(), .55)
            deck = (work/'converter.cir').read_text()
        self.assertEqual([line for line in deck.splitlines() if line.startswith('.options')], [APPROVED_OPTIONS])
        self.assertNotRegex(deck, r'\b(?:cshunt|rshunt|gmin)\b')
        self.assertEqual(bench.STEP_PS, 10)
        self.assertIn(f'tran 10p {bench.END_PS:g}p 0 10p', deck.splitlines())

    def test_external_binding_and_digest(self):
        directory = self.enterContext(TemporaryDirectory())
        deck = Path(directory)/'converter.spice'
        manifest = Path(directory)/'manifest.json'
        deck.write_text('.subckt dut ' + ' '.join(bench.PORTS[:5]) + '\n   +'
                        + ' '.join(bench.PORTS[5:]) + '\nXcore vddc vddc vssc\n+ vssc nfet_core_x\n'
                        'Xio vddio vddio vssio vssio nfet_thkox_x\n.ends dut\n')
        digest = sha256(deck.read_bytes()).hexdigest()
        record = dict(top='dut', rc_corner='typ', ports=dict(zip(bench.PORTS, bench.PORTS)),
                      probes=dict(zip(bench.INTERNAL_PROBES, bench.INTERNAL_PROBES)))
        for fields in (dict(die_pex_sha256=digest), dict(spice_sha256=digest, temperature_C=25),
                       dict(die_pex_sha256=digest, spice_sha256=digest)):
            with self.subTest(fields=fields):
                manifest.write_text(json.dumps(record | fields))
                network, ports = bench.external(deck, manifest, bench.Conditions())
                line, devices = bench.prepare(network, ports)
                self.assertTrue(line.endswith(' dut'))
                self.assertEqual(len(devices), 2)
                self.assertEqual(network.provenance['spice_sha256'], digest)
        for fields in ({}, dict(spice_sha256=digest, die_pex_sha256=None),
            dict(die_pex_sha256=digest, spice_sha256='wrong'), dict(die_pex_sha256=digest, rc_corner='max'),
            dict(die_pex_sha256=digest, temperature_C=85), dict(die_pex_sha256=digest, temperature_C=None)):
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, 'digest or operating'):
                manifest.write_text(json.dumps(record | fields))
                bench.external(deck, manifest, bench.Conditions())
        manifest.write_text(json.dumps(record | dict(die_pex_sha256=digest)))
        deck.write_text(deck.read_text() + '* changed bytes\n')
        with self.assertRaisesRegex(ValueError, 'digest'):
            bench.external(deck, manifest, bench.Conditions())

    def test_stitched_deck_cannot_override_model_directives(self):
        with self.assertRaisesRegex(ValueError, 'Unsupported stitched SPICE card'):
            bench.definitions('.subckt DUT VDD VSS\n.include\n+ other.lib\n.ends DUT\n')
        with self.assertRaisesRegex(ValueError, 'Orphan or empty SPICE continuation'):
            bench.definitions('+ VDD VSS\n')

    def test_pulsed_shifter_must_reach_valid_high(self):
        trace = Trace([(0, 0., 0.), (10, 1.8, 0.), (20, 1.8, .7),
                       (30, 0., .7), (40, 0., 0.)], ['io_start', 'core_start'])
        with (patch.object(bench, 'END_PS', 40),
              self.assertRaisesRegex(check.ConversionFailure, 'core_start.*valid high') as error):
            check.check_boundary(trace, 'io_start', 'core_start', 1.8, 1.)
        self.assertEqual(error.exception.criterion, 'level-shifter')

    def test_every_clock_cycle_must_reach_both_logic_bands(self):
        for low, high, missing in ((.3, .8, 'low'), (.2, .7, 'high')):
            trace = Trace([(0, 0.), (10, .8), (20, low), (30, high), (40, .2)], ['core_clk'])
            with (self.subTest(missing=missing), patch.object(bench, 'END_PS', 40),
                  self.assertRaisesRegex(check.ConversionFailure, f'core_clk.*valid {missing}')):
                edges = check.transitions(trace, 'core_clk', 1.)
                self.assertEqual([bit for _, bit in edges], [1, 0, 1, 0])
                check.check_pulse_levels(trace, 'core_clk', 1., edges, 'clock')

    def test_sampled_comparator_must_settle_outside_capture_aperture(self):
        trace = Trace([(0, .8, .2, .2), (100, .8, .2, .6), (200, .8, .2, .8)], ['core_rst_n', 'core_start', 'cmp'])
        vectors, flagged = check.cmp_candidates(trace, [0, 100, 200], 1., 100)
        self.assertEqual(flagged, [1])
        self.assertEqual(vectors, [((1, 0, 0), (1, 0, bit), (1, 0, 1)) for bit in (0, 1)])
        with self.assertRaisesRegex(check.ConversionFailure, 'cmp.*unsettled logic level'):
            check.cmp_candidates(trace, [0, 100, 200], 1., 200)

    def test_sampled_reset_and_start_must_settle_even_inside_capture_aperture(self):
        for pin, reset, start in (('core_rst_n', .7, 0.), ('core_start', 1., .3)):
            trace = Trace([(0, reset, start, .6), (100, reset, start, .6)], ['core_rst_n', 'core_start', 'cmp'])
            with self.subTest(pin=pin), self.assertRaisesRegex(check.ConversionFailure, pin):
                check.cmp_candidates(trace, [100], 1., 100)

    def test_logic_limits_are_inclusive_on_scaled_rails(self):
        supply = .7
        trace = Trace([(0, .2*supply, .8*supply), (100, .2*supply, .8*supply)], ['low', 'high'])
        self.assertEqual(check.logic(trace, 'low', 100, supply), 0)
        self.assertEqual(check.logic(trace, 'high', 100, supply), 1)

    def decode_timeout(self, result, **waveform):
        return check.decode(conversion_waveform(**waveform), converter.TIMEOUT_REGION_V, bench.Conditions(), result)

    def test_pad_code_at_done_settling_and_pad_reset(self):
        result = {}
        self.decode_timeout(result)
        self.assertEqual(result['code'], 15)
        self.assertGreater(result['pad_done_settled_ps'], result['pad_done_ps'])
        for changes, diagnostic in ((dict(late_data=True), 'when pad_done settles'),
                                    (dict(reset_glitch=True), 'pad_data0 did not reset')):
            self.assertRaisesRegex(check.ConversionFailure, diagnostic, self.decode_timeout, {}, **changes)

    def test_done_pad_still_high_at_idle_fails_reset(self):
        with self.assertRaisesRegex(check.ConversionFailure, 'pad_done did not reset') as error:
            self.decode_timeout({}, power_on=True, stuck_done=True)
        self.assertEqual(error.exception.criterion, 'reset')

    def test_power_on_done_clears_before_replay(self):
        trace = conversion_waveform(power_on=True)
        for pin, supply in (('core_done', 1.), ('io_done', 1.8), ('pad_done', 1.8)):
            self.assertEqual(check.logic(trace, pin, 0, supply), 1)
        clock = check.transitions(trace, 'core_clk', 1.)
        edges = [time for time, rising in clock if rising]
        sample = edges[2] + .75 * converter.PERIOD_PS
        idle = (edges[5] + edges[6]) / 2
        for pin, supply in (('core_done', 1.), ('io_done', 1.8), ('pad_done', 1.8)):
            self.assertEqual(check.logic(trace, pin, sample, supply), 0)
            self.assertEqual(check.logic(trace, pin, idle, supply), 0)
        result = {}
        vectors, observed = check.decode(trace, converter.TIMEOUT_REGION_V, bench.Conditions(), result)
        self.assertEqual((result['code'], result['done_cycle']), (15, 15))
        expected = [None] * 2 + [(0, 0, 0)] * 4 + [(1, 0, 0)] * 15 + [(0, 15, 1)] * 3
        with patch.object(check, 'yosys_replay', return_value=expected) as replay:
            row = check.verify_replay(None, vectors, observed, None, None, 300)
        self.assertEqual(replay.call_count, 2)
        self.assertEqual(row['verified_cycles'], 22)

    def test_done_before_start_fails_after_reset(self):
        for edge in (2, 5):
            with (self.subTest(edge=edge),
                  self.assertRaisesRegex(check.ConversionFailure, 'Core done asserted before start') as error):
                self.decode_timeout({}, power_on=True, early_done=edge)
            self.assertEqual(error.exception.criterion, 'conversion')

    def test_done_boundaries_must_propagate_a_settled_conversion_edge(self):
        for level, diagnostic in ((0., 'core_done to io_done lost or added an edge'),
                                  (1.26, 'io_done did not reach a valid high')):
            with (self.subTest(level=level), self.assertRaisesRegex(check.ConversionFailure, diagnostic) as error):
                self.decode_timeout({}, power_on=True, done_fault=level)
            self.assertEqual(error.exception.criterion, 'level-shifter')

    def test_pad_half_rail_at_first_defined_sample_fails_even_if_it_recovers(self):
        conditions = bench.Conditions()
        result = {}
        check.decode(conversion_waveform(timed_out=False), .6, conditions, result)
        self.assertEqual((result['code'], result['done_cycle']), (4, 5))
        for pin, crossings in (('pad_done', 1), ('pad_data0', 0)):
            with self.subTest(pin=pin):
                trace = conversion_waveform(timed_out=False, half_rail_pad=pin)
                edges = [time for time, rising in check.transitions(trace, 'core_clk', 1.) if rising]
                start = edges[check.FIRST_DEFINED] + .75 * converter.PERIOD_PS
                idle = (edges[converter.START_EDGE - 1] + edges[converter.START_EDGE]) / 2
                self.assertEqual(trace.at(pin, start), .9)
                self.assertEqual(trace.at(pin, idle), 0.)
                self.assertEqual(len(check.transitions(trace, pin, 1.8, start_ps=start)), crossings)
                with self.assertRaisesRegex(check.ConversionFailure, f'{pin}.*unsettled logic level') as error:
                    check.decode(trace, .6, conditions, {})
                self.assertEqual(error.exception.criterion, 'logic-level')

    def test_output_initial_phase_requires_settled_window_entrance(self):
        for end_level in (1.8, 0.):
            trace = Trace([(0, 0.), (10, .9), (20, .9), (30, 0.), (40, end_level)], ['pad_done'])
            with (self.subTest(end_level=end_level), patch.object(bench, 'END_PS', 40),
                  self.assertRaisesRegex(check.ConversionFailure, 'pad_done.*unsettled logic level')):
                edges = check.transitions(trace, 'pad_done', 1.8, start_ps=15)
                check.check_pulse_levels(trace, 'pad_done', 1.8, edges, 'level-shifter', start_ps=15)

    def test_replay_catches_data_or_done_disagreement(self):
        pins = [(0, 0, 0)] * 4
        expected = [None, None, (1, 0, 0), (0, 2, 1)]
        with patch.object(check, 'yosys_replay', return_value=expected):
            self.assertEqual(check.verify_replay(None, [pins], expected, None, None, 300)['verified_cycles'], 2)
            for wrong in ((0, 3, 1), (0, 2, 0)):
                with self.subTest(wrong=wrong), self.assertRaisesRegex(check.ConversionFailure, 'cycle 3'):
                    check.verify_replay(None, [pins], [*expected[:3], wrong], None, None, 300)

    def test_success_discards_waveform_unless_capture_is_ambiguous(self):
        def simulate(tool, work, *args):
            (work/'transient.dat').touch()

        root = Path(self.enterContext(TemporaryDirectory()))
        for ambiguous in (False, True):
            def decode(trace, vin, conditions, result):
                result['capture_aperture_edges'] = [9] if ambiguous else []
                return (), ()

            folder = root/str(ambiguous)
            with (patch.object(bench, 'ROOT', root), patch.object(bench, 'simulate', side_effect=simulate),
                  patch.object(bench, 'audit_terminals', return_value=({}, [])),
                  patch.object(check, 'decode', side_effect=decode),
                  patch.object(check, 'verify_replay', return_value={})):
                row = check.run_point(folder, None, None, None, (None, ()), bench.Conditions(), .625, None, None)
            self.assertEqual(row['status'], 0)
            self.assertEqual((folder/'transient.dat').exists(), ambiguous)
            self.assertEqual('waveform' in row, ambiguous)

    def test_corner_refresh_validates_record_tag_and_conversion_fields(self):
        import copy
        import tomllib
        from checks.mixed.corners import CORNERS, record_path
        from examples.mixed.converter.refresh_corners import refresh
        root = Path(self.enterContext(TemporaryDirectory()))
        (root/'tech').mkdir()
        (root/'tech/kit.json').write_text(json.dumps(dict(version='5.0')))
        record = record_path(root, release_50=True)
        record.parent.mkdir(parents=True)
        record.write_text('original')
        corners = tomllib.loads(record_path(release_50=True).read_text())
        receipt = root/'mixed.json'

        def run(mutate=lambda rows: None, **metadata):
            cases = copy.deepcopy(corners)
            mutate(cases[CORNERS[0]]['conversions'])
            result = dict(name='mixed', tool_versions=dict(ngspice='44.2'),
                          measurements=dict(corners=cases, **metadata))
            receipt.write_text(json.dumps(result, allow_nan=True))
            refresh(receipt, root)

        run(record='examples/mixed/converter/corners-v50.toml')  # Tagged only through the record name.
        self.assertEqual(tomllib.loads(record.read_text()), corners)
        self.assertLess(min(row['delay_ps'] for row in corners['ss']['conversions'] if 'delay_ps' in row), 0)  # Valid.
        for metadata in ({'record': 'corners-v45.toml'}, {'record': 7}, {}):
            record.write_text('original')
            with self.subTest(metadata=metadata), self.assertRaisesRegex(ValueError, 'does not match|missing a kit'):
                run(**metadata)
            self.assertEqual(record.read_text(), 'original')
        for delay in (True, 'bad', float('nan'), float('inf'), [1.0]):
            with self.subTest(delay_ps=delay), self.assertRaisesRegex(ValueError, 'invalid delay_ps|invalid JSON'):
                run(lambda rows: rows[0].update(delay_ps=delay), kit_version='5.0')
        for field, value in (('code', 'BOGUS'), ('done_edge', -99), ('delay_ps', 'bad'), ('delay_ps', 1.0)):
            def incomplete(rows):
                rows[0].update(completed=False, code=None, done_edge=None, delay_ps=None)
                rows[0][field] = value
            with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, 'did not complete'):
                run(incomplete, kit_version='5.0')
            self.assertEqual(record.read_text(), 'original')


class NativeSolverOptions(unittest.TestCase):
    def test_standalone_solver_options_preserve_conversion_and_kickback(self):
        kit = bench.installed_kit(bench.ROOT)
        work = Path(mkdtemp(prefix='converter-solver-options-', dir=bench.ROOT/'build'))
        conditions = bench.Conditions(timeout=1800)
        tool, _ = bench.pinned_ngspice()
        thick = bench.checked_thick_model(kit, conditions)
        models = bench.stage_models(kit, work, conditions, thick)
        module, mapped = bench.mapped_controller(kit, work, conditions.timeout)
        library = kit/bench.STD/'verilog/zpdk45_std.v'
        routed = bench.extract_io(work, conditions.rc_corner)
        network = bench.standalone(kit, work, conditions, module, routed)
        topology = bench.prepare(network)
        native = bench.native

        def baseline_native(argv, folder, log, timeout):
            if argv[-1] == 'converter.cir':
                deck = folder/'converter.cir'
                text = deck.read_text()
                self.assertEqual(text.count(APPROVED_OPTIONS), 1)
                deck.write_text(text.replace(APPROVED_OPTIONS, BASELINE_OPTIONS))
            return native(argv, folder, log, timeout)

        # The exact parent trapezoidal deck converges at 0.625 V.
        vin = .625
        pair = {}
        for label, runner in (('baseline', baseline_native), ('approved', native)):
            folder = work/label
            with patch.object(bench, 'native', side_effect=runner):
                row = check.run_point(folder, tool, models, network, topology, conditions, vin, library, mapped)
            self.assertEqual(row['status'], 1, row.get('error'))
            self.assertEqual([fault for fault in row['failures'] if fault['criterion'] != 'overdrive'], [])
            self.assertEqual((row['core_code'], row['code'], row['done_cycle']), (8, 8, 9))
            self.assertEqual(row['replay']['verified_cycles'], 22)
            thick_faults = [fault for fault in row['failures'] if fault['oxide'] == 'thick']
            thick_devices = sorted(fault['device'] for fault in thick_faults)
            self.assertEqual(len(thick_devices), 51)
            io_up_peak = max(fault['voltage_V'] for fault in thick_faults if fault['cell'].startswith('xdut.xup_'))
            thin_peak = row['terminal_maxima']['thin']['voltage_V']
            self.assertGreater(io_up_peak, 1.9)
            self.assertGreater(thin_peak, bench.THIN_MAX_V + bench.TERMINAL_COMPARISON_TOLERANCE_V)
            pair[label] = dict(code=row['code'], done_cycle=row['done_cycle'],
                               verified_cycles=row['replay']['verified_cycles'], thin_peak_v=thin_peak,
                               io_up_peak_v=io_up_peak, thick_devices=thick_devices,
                               simulation_wall_s=row['simulation_wall_s'])
        self.assertEqual(pair['baseline']['thick_devices'], pair['approved']['thick_devices'])
        bench.write_receipt(work/'solver-comparison.json', dict(input_v=vin, **pair))
