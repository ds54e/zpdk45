# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the regulator's extracted inputs and comparison without EDA tools."""
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks.common import CheckFailure
from checks.examples.ldo import measure
from checks.examples.ldo.post_layout import check, extraction
from checks.pex import netlist_oracle
from checks.pex.layout_rc.check import expected_header
from examples.analog.ldo import bench, generate
from examples.analog.sim import netlist
from generators.klayout import release
from generators.pcells.tapvia import Inputs
from generators.pex import layout_ports

from tests.test_ldo_bench import AC_HIGH, DC_LOADS, dc_table, good_traces, loop_trace


class ReleaseTests(unittest.TestCase):
    def test_files_are_owned_by_1_4(self):
        paths = ('checks/examples/ldo/post_layout/check.py',
                 'checks/examples/ldo/post_layout/extraction.py',
                 'docs/guide/ldo.md', 'tests/test_ldo_post_layout.py')
        for path in paths:
            with self.subTest(path=path):
                self.assertFalse(release.includes(path, (1, 3)))
                self.assertTrue(release.includes(path, (1, 4)))

    def test_run_reports_the_relocated_kit_version(self):
        build = check.ROOT/'build'
        build.mkdir(exist_ok=True)
        work = Path(self.enterContext(TemporaryDirectory(dir=build)))
        kit = work/'relocated-kit'
        marker = kit/'tech/kit.json'
        marker.parent.mkdir(parents=True)
        installed = kit/check.views.EXAMPLE/'netlist/ldo.spice'
        installed.parent.mkdir(parents=True)
        installed.touch()
        native = work/'native.spice'
        native.touch()
        spec = {'cases': [{'corner': 'tt'}]}
        drc = dict(violations_by_rule={'spacing': 1}, density_by_rule={})
        lvs = dict(device_classes={}, match=True, dimensions_match=True, connectivity_match=True)
        with (patch.object(check.views, 'relocate', return_value=(kit, spec)),
              patch.object(check.probe, 'pinned_ngspice', return_value=(None, 'stub')),
              patch.object(check.views, 'native_version'),
              patch.object(generate, 'load_design'),
              patch.object(check.views, 'verified_netlist', return_value=''),
              patch.object(check.views, 'netlist_schematic', return_value=native),
              patch.object(extraction, 'fingerprints', return_value={}),
              patch.object(extraction, 'replay_mask', return_value=(None, [], drc, lvs, {}))):
            for version in ('1.4', '1.5'):
                with self.subTest(version=version):
                    marker.write_text(json.dumps({'version': version}))
                    with self.assertRaisesRegex(CheckFailure, 'LDO mask did not pass public DRC and LVS') as failure:
                        check.run(work)
                    self.assertEqual(failure.exception.measurements['kit_version'], version)


@unittest.skipUnless(release.includes('examples/analog/ldo/layout.py'), 'requires kit 1.4')
class SavedExtractionTests(unittest.TestCase):
    def setUp(self):
        self.spec = bench.load_spec()
        self.kit = bench.ROOT
        build = self.kit/'build'
        build.mkdir(exist_ok=True)
        self.folder = Path(self.enterContext(TemporaryDirectory(dir=build)))
        self.design = generate.load_design(generate.DESIGN, self.spec)
        self.circuit = netlist.render(self.design)
        self.reference = layout_ports.parse_schematic(self.circuit, self.kit)
        nets = self.design['nets']
        nodes = {name: f'px{i}_0' for i, name in enumerate(nets)}
        body = []
        for line in self.circuit.splitlines():
            if line.startswith('X'):
                words = line.split()
                words[1:5] = [nodes[node] for node in words[1:5]]
                body.append(' '.join(words))
        body.extend(f'R{i} {net} {nodes[net]} 2' for i, net in enumerate(nets))
        pairs = [(net, 'VSS') for net in nets if net != 'VSS']
        body.extend(f'C{i} {a} {b} 1e-15' for i, (a, b) in enumerate(pairs))
        self.text = '\n'.join([expected_header('typ'),
                              '.subckt LDO '+' '.join(self.design['pins']), *body, '.ends LDO', ''])
        self.report = dict(rc_corner='typ', reference_temperature_c=27,
                           units=dict(resistance='ohm', capacitance='F', dbu='nm'),
                           dbu_nm=float(Inputs(self.kit).dbu_nm), substrate='VSS',
                           connected_poly_components=len(self.design['devices']), refusals=0, notices=[],
                           resistor_count=len(nets),
                           scope=dict(sheet_resistance=['metal1', 'metal2', 'metal3'],
                                      cut_resistance=['via1', 'via2'],
                                      wire_capacitance=['area', 'fringe', 'mutual', 'field_substrate'],
                                      device_capacitance='guarded device models'),
                           net_totals_F={net: sum(net in pair for pair in pairs)*1e-15 for net in nets},
                           components=[dict(a=a, b=b, farads=1e-15, kind='area') for a, b in pairs])
        self.path = self.folder/'typ.spice'
        self.report_path = self.folder/'typ.report.json'
        self.source = self.folder/'guarded.spice'
        self.source.write_text(self.circuit)
        self.expected = extraction.fingerprints((self.source,))
        self.save()

    def save(self, text=None, report=None):
        self.path.write_text(self.text if text is None else text)
        self.report_path.write_text(json.dumps(self.report if report is None else report)+'\n')

    def verify(self, corner='typ', expected=None):
        return extraction.verify_output(self.path, self.expected if expected is None else expected,
                                        self.reference, corner, self.kit, self.report_path)

    def test_saved_circuit_routes_and_common_series_control(self):
        deck, measurements = self.verify()
        self.assertEqual(measurements['routes']['VOUT']['terminal'], 'XMPASS.D')
        self.assertEqual(measurements['routes']['PASS_GATE']['terminal'], 'XMPASS.G')
        self.assertEqual(measurements['routes']['VOUT']['resistance_ohm'], 2)
        diagnostic = self.folder/'control.spice'
        rc = extraction.Extracted('typ', self.path, deck, {}, measurements)
        self.assertAlmostEqual(extraction.output_fault(rc, diagnostic), 10002, places=6)
        fault = diagnostic.read_text()
        resistors = netlist_oracle.elements(fault, 'R')
        self.assertEqual([row for row in resistors if 'VOUT' in row[1:3]],
                         [(f'R{len(resistors)-1}', 'post_layout_output_landing', 'VOUT', 10000)])
        self.assertEqual(len(netlist_oracle.elements(fault, 'C')), measurements['capacitor_count'])
        self.assertEqual(self.path.read_text(), self.text)

    def test_schematic_substitution_fails_identity_and_rc(self):
        both = {**self.expected, **extraction.fingerprints((self.path, self.report_path))}
        self.save(self.circuit)
        with self.assertRaisesRegex(ValueError, 'saved input identity changed'):
            self.verify(expected=both)
        with self.assertRaisesRegex(ValueError, 'extracted header'):
            self.verify()

    def test_stale_report_and_output_corner_are_refused(self):
        self.save(report=dict(self.report, rc_corner='low'))
        with self.assertRaisesRegex(ValueError, 'drawing and corner'):
            self.verify()
        with self.assertRaisesRegex(ValueError, 'extracted header'):
            self.verify(corner='high')

    def test_nonfinite_or_unsupported_elements_and_ordered_drain_swap(self):
        lines = self.text.splitlines()
        index, = [i for i, line in enumerate(lines) if line.startswith('XMPASS ')]
        call = lines[index].split()
        call[1], call[3] = call[3], call[1]
        lines[index] = ' '.join(call)
        for damaged, reason in (
            ('\n'.join(lines)+'\n', 'shorted deck differs'),
            (self.text.replace(' 1e-15\n', ' 1e309\n', 1), 'finite positive'),
            (self.text.replace('.ends LDO', 'Vforeign VIN VOUT 1\n.ends LDO'), 'foreign record'),
            (self.text.replace('VIN VSS VREF', 'VSS VIN VREF', 1), 'ordered pins'),
        ):
            with self.subTest(reason=reason):
                self.save(damaged)
                with self.assertRaisesRegex(ValueError, reason):
                    self.verify()

    def test_report_refusals_counts_and_caps_are_checked(self):
        for edit in (dict(refusals=1), dict(resistor_count=0), dict(components=[])):
            with self.subTest(edit=edit):
                self.save(report=dict(self.report, **edit))
                with self.assertRaises(ValueError):
                    self.verify()

    def test_refuses_link_and_preexisting_extraction_output(self):
        link = self.folder/'alias.spice'
        link.symlink_to(self.path)
        with self.assertRaisesRegex(ValueError, 'distinct saved file'):
            extraction.read_saved(link)
        drawing = extraction.Drawing(self.path, self.source, self.source)
        with self.assertRaisesRegex(ValueError, 'outputs already exist'):
            extraction.extract(drawing, self.reference, 'typ', self.kit, self.folder, {}, self.expected)


class PerformanceTests(unittest.TestCase):
    def setUp(self):
        self.spec = bench.load_spec()
        self.traces = good_traces()
        self.score = measure.assess(self.spec, self.traces)
        point = check.conditions.approved_points(self.spec)[0]
        self.before = check.Simulation(point, self.score, self.traces, {}, bench.ROOT/'build')

    def test_incomplete_recovery_interval_is_rejected_with_endpoints_present(self):
        traces = check.without_fall_recovery(self.spec, self.traces)
        a = bench.Acquisition('transient')
        old, new = (wave[a].wave.splitlines() for wave in (self.traces, traces))
        self.assertEqual(old[:2], new[:2])
        self.assertEqual(old[-1], new[-1])
        with self.assertRaisesRegex(ValueError, '^transient_time_step$'):
            measure.assess(self.spec, traces)

    def test_supplemental_pair_enforces_dc_and_each_phase_bound(self):
        traces = {**self.traces,
                  bench.Acquisition('dc', DC_LOADS[-1]): measure.Trace(dc_table(DC_LOADS[-1], (.74, .74, .74))),
                  AC_HIGH: loop_trace(50e-6, angle=-109.9)}
        after = replace(self.before, score=measure.assess(self.spec, traces))
        self.assertEqual(check.extra_pair(self.spec, self.before, after).failed_checks, ())
        traces[bench.Acquisition('dc', DC_LOADS[-1])] = measure.Trace(dc_table(DC_LOADS[-1], (.739,)*3))
        traces[AC_HIGH] = loop_trace(50e-6, angle=-111)
        after = replace(self.before, score=measure.assess(self.spec, traces))
        self.assertEqual(check.extra_pair(self.spec, self.before, after).failed_checks,
                         ('matched_dc', 'matched_phase_margin/5e-05'))

    def test_absolute_failure_is_retained_when_paired_delta_is_zero(self):
        dc = bench.Acquisition('dc', DC_LOADS[-1])
        traces = {**self.traces, dc: measure.Trace(dc_table(DC_LOADS[-1], (.70,)*3))}
        failed = measure.assess(self.spec, traces)
        work = bench.ROOT/'build'

        def simulate(point, path, identity):
            score = failed if point.corner == 'tt' and path.stem != 'typ' else self.score
            return replace(self.before, point=point, score=score)

        runner = SimpleNamespace(spec=self.spec, kit=bench.ROOT, work=work, run=simulate)
        paths = {row['corner']: work/'guarded.spice' for row in self.spec['cases']}
        decks = {rc: SimpleNamespace(path=work/f'{rc}.spice', identity={}) for rc in ('typ', 'low', 'high')}
        measurements = dict(schematic={}, extracted={}, paired={})
        errors, *_ = check.simulate_matrix(runner, paths, decks, {}, measurements)
        self.assertEqual(len(measurements['schematic']), 3)
        self.assertEqual(len(measurements['paired']), 9)
        self.assertEqual(measurements['paired']['tt/27/low']['maximum_dc_delta_v'], 0)
        self.assertIn('tt/27/low/extracted/dc_accuracy', errors)
        self.assertIn('tt/27/schematic/dc_accuracy', errors)

    def test_stale_selection_and_duplicate_case_are_rejected_by_original_scorer(self):
        schematic, extracted = [], []
        for row, point in zip(self.spec['cases'], check.conditions.approved_points(self.spec), strict=True):
            run = replace(self.before, point=point)
            schematic.append(check.scorer_case(run, self.spec, 'schematic'))
            extracted.append(check.scorer_case(run, self.spec, 'extracted', row['routed_rc']))
        with self.assertRaisesRegex(ValueError, 'duplicate extracted'):
            measure.compare_views(schematic, [*extracted, extracted[0]])
        stale = replace(extracted[0], case=replace(extracted[0].case, routed_rc='high'))
        with self.assertRaisesRegex(ValueError, "expected routed RC 'typ'"):
            measure.compare_views(schematic, [stale, *extracted[1:]])

    def test_series_fault_requires_the_full_load_output_to_be_out_of_band(self):
        with self.assertRaisesRegex(AssertionError, 'full-load DC output band'):
            check.fault_measurement(self.spec, self.before, 10000)
        traces = dict(self.traces)
        traces[bench.Acquisition('dc', DC_LOADS[-1])] = measure.Trace(dc_table(DC_LOADS[-1], (.41, .45, .50)))
        score = measure.assess(self.spec, traces)
        result = check.fault_measurement(self.spec, replace(self.before, score=score, traces=traces), 10000)
        self.assertEqual(result['diagnostic'], 'dc_accuracy')
        self.assertEqual(result['completed_analyses'], 7)
        self.assertEqual(result['series_drop_v'], .5)
