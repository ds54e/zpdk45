# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the live correlation ladder and its refusal and ownership controls."""
from contextlib import redirect_stderr
from copy import deepcopy
from hashlib import sha256
from io import StringIO
from itertools import product
import json
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
from env.python_requirement import require_python
require_python()

from generators.digital.rcx import geometry, spef
from generators.digital.stdcells import generate
from generators.pex import closed_form, layout_ports
from generators.sram.core import loads
from tools import v21_pex_correlation_ladder as ladder


class OwnershipTests(unittest.TestCase):
    def setUp(self):
        self.rows = list(deepcopy(ladder.PARASITIC_OWNERSHIP))

    def entry(self, scope, layer):
        return next(row for row in self.rows if (row['scope'], row['layer']) == (scope, layer))

    def assert_false_claim(self, scope, layer, owner, module):
        original = self.entry(scope, layer)
        claim = {key: original[key] for key in ('scope', 'layer', 'physical_scope', 'parasitics')}
        claim.update(status='owned', owner=owner, module=module, exclusion='external route')
        rows = [claim if row is original else row for row in self.rows]
        # A matching bad report generator must not legitimize an unsupported claim.
        with patch.object(ladder, '_ownership_rows', return_value=rows):
            with self.assertRaisesRegex(ValueError, 'contradicts the shipped coverage'):
                ladder.verify_ownership_matrix(rows)

    def test_duplicate_owned_layer(self):
        self.rows.append(deepcopy(self.entry('inter_cell_routed_m1_m6', 'metal1')))
        with self.assertRaisesRegex(ValueError, 'double-counting'):
            ladder.verify_ownership_matrix(self.rows)

    def test_routed_claim_overlaps_an_internal_master(self):
        internal = self.entry('sram_cell_internal_wire', 'metal1')
        routed = self.entry('inter_cell_routed_m1_m6', 'metal1')
        routed['physical_scope'] = internal['physical_scope']
        with self.assertRaisesRegex(ValueError, 'double-counting.*sram_master.*metal1'):
            ladder.verify_ownership_matrix(self.rows)

    def test_missing_layer_in_scope(self):
        self.rows.remove(self.entry('analog_macro_layout_rc', 'metal6'))
        with self.assertRaisesRegex(ValueError, 'missing required.*analog_macro_layout_rc.*metal6'):
            ladder.verify_ownership_matrix(self.rows)

    def test_missing_sram_wire_scope(self):
        rows = [row for row in self.rows if row['scope'] != 'sram_cell_internal_wire']
        with patch.object(ladder, '_ownership_rows', return_value=rows):
            with self.assertRaisesRegex(ValueError, 'missing required.*sram_cell_internal_wire'):
                ladder.verify_ownership_matrix(rows)

    def test_missing_sram_cut_gaps(self):
        resistance = 'sram_single_connection_point_cut'
        for scope, layer in (
            (resistance, 'contact'), (resistance, 'via1'), (resistance, 'via2'), (resistance, 'via3'),
            ('sram_via_capacitance', 'contact'),
        ):
            with self.subTest(scope=scope, layer=layer):
                omitted = self.entry(scope, layer)
                rows = [row for row in self.rows if row is not omitted]
                with patch.object(ladder, '_ownership_rows', return_value=rows):
                    with self.assertRaisesRegex(ValueError, f'missing required.*{scope}.*{layer}'):
                        ladder.verify_ownership_matrix(rows)

    def test_phantom_owner(self):
        self.entry('inter_cell_routed_m1_m6', 'metal1')['module'] = 'generators/digital/rcx/phantom.py'
        with self.assertRaisesRegex(ValueError, 'missing owner module .*phantom.py'):
            ladder.verify_ownership_matrix(self.rows)

    def test_gap_cannot_have_a_claim_or_lack_a_deferral(self):
        row = self.entry('analog_macro_layout_rc', 'metal6')
        for change in ({'owner': 'analog_layout_rc'}, {'deferred_to': ''}, {'reason': ''}):
            with self.subTest(change=change):
                rows = [item | change if item is row else item for item in self.rows]
                with self.assertRaisesRegex(ValueError, 'contradicts the shipped coverage'):
                    ladder.verify_ownership_matrix(rows)

    def test_existing_modules_cannot_claim_false_coverage(self):
        for scope, layer, owner, module in (
            ('cell_internal_poly_m1', 'metal1', 'stdcell_liberty', ladder.STD_RUN),
            ('analog_macro_layout_rc', 'metal4', 'analog_layout_rc', ladder.LAYOUT_RC),
            ('analog_macro_layout_rc', 'via3', 'analog_layout_rc', ladder.LAYOUT_RC),
            ('sram_cell_internal_wire', 'metal6', 'sram_liberty', ladder.SRAM_LOADS),
        ):
            with self.subTest(scope=scope, layer=layer):
                self.assert_false_claim(scope, layer, owner, module)

    def test_sram_single_connection_point_wire_resistance_is_a_gap(self):
        scope = 'sram_single_connection_point_wire'
        row = self.entry(scope, 'metal1')
        self.assertEqual(row['status'], 'unmodeled_gap')
        self.assertEqual(row['parasitics'], ['wire_resistance'])
        self.assertIn('bitcell storage nodes and nets internal to standard cells', row['reason'])
        self.assert_false_claim(scope, 'metal1', 'sram_liberty', ladder.SRAM_LOADS)

    def test_sram_wire_capacitance_ownership_is_ground_only(self):
        owned = self.entry('sram_cell_internal_wire', 'metal1')
        self.assertEqual(owned['parasitics'], ['wire_resistance', 'wire_ground_capacitance'])
        scope = 'sram_inter_wire_coupling'
        gap = self.entry(scope, 'metal1')
        self.assertEqual(gap['status'], 'unmodeled_gap')
        self.assertEqual(gap['parasitics'], ['wire_coupling_capacitance'])
        self.assertIn('ground-only', gap['reason'])
        self.assert_false_claim(scope, 'metal1', 'sram_liberty', ladder.SRAM_LOADS)

    def test_sram_wire_owner_is_the_extractor(self):
        self.entry('sram_cell_internal_wire', 'metal1')['module'] = ladder.SRAM_PIECES
        with self.assertRaisesRegex(ValueError, 'contradicts the shipped coverage'):
            ladder.verify_ownership_matrix(self.rows)

    def test_rejects_live_sram_single_connection_point_resistance_drift(self):
        getsource = ladder.getsource

        def changed_source(function):
            source = getsource(function)
            if function is loads.native_loads:
                source = source.replace('edges, ids = [], {net:0}', 'edges, ids = [(0, 1, 10)], {net:0}')
            return source

        with patch.object(ladder, 'getsource', side_effect=changed_source):
            with self.assertRaisesRegex(ValueError, 'native_loads: changed ownership contract: if len'):
                ladder.verify_ownership_matrix(self.rows)

    def test_rejects_live_sram_coupled_wire_capacitance(self):
        loaded = loads.Circuit.loaded

        def coupled(circuit, networks):
            deck, aliases = loaded(circuit, networks)
            return deck.replace(' first VSS ', ' first second '), aliases

        with patch.object(loads.Circuit, 'loaded', coupled):
            with self.assertRaisesRegex(ValueError, 'ground-only wire capacitance contract changed'):
                ladder.verify_ownership_matrix(self.rows)

    def test_rejects_live_routed_coverage_drift(self):
        with patch.object(geometry, 'MACRO_SIGNAL_LAYERS', geometry.MACRO_SIGNAL_LAYERS - {'metal6'}):
            with self.assertRaisesRegex(ValueError, 'changed routed layer sets'):
                ladder.verify_ownership_matrix(self.rows)

    def test_rejects_live_layout_port_coverage_drift(self):
        with patch.object(layout_ports, 'VIAS', (*layout_ports.VIAS, 'via3')):
            with self.assertRaisesRegex(ValueError, 'changed flat-layout wire/cut layer sets'):
                ladder.verify_ownership_matrix(self.rows)

    def test_rejects_live_spef_pin_cap_drift(self):
        serialize = spef.serialize

        def with_pin_caps(*args, **kwargs):
            return serialize(*args, **kwargs).replace('PIN_CAP NONE', 'PIN_CAP INPUT')

        with patch.object(spef, 'serialize', side_effect=with_pin_caps):
            with self.assertRaisesRegex(ValueError, 'PIN_CAP NONE ownership contract changed'):
                ladder.verify_ownership_matrix(self.rows)

    def test_rejects_live_stdcell_cdl_wire_rc(self):
        cdl = generate.cdl
        with patch.object(generate, 'cdl', side_effect=lambda cell: cdl(cell) + 'Rwire a b 5\n'):
            with self.assertRaisesRegex(ValueError, 'no longer a transistor-only CDL'):
                ladder.verify_ownership_matrix(self.rows)


class CorrelationControls(unittest.TestCase):
    def test_unexpected_public_refusal_on_in_domain_rung(self):
        key = ('metal2', 1, 1)
        section = dict(ladder._geometry_ladder())[key]
        diagnostic = 'pair_total.s_over_h: requires 0.5 < ratio < 10.0'
        with patch.object(closed_form, 'parallel_pair', side_effect=ValueError(diagnostic)):
            with self.assertRaisesRegex(ValueError, 'unexpected closed-form refusal.*pair_total.s_over_h'):
                ladder._closed_form_capacitance(key, section)

    def test_unexpected_error_is_not_an_expected_domain_refusal(self):
        key = ('metal5', 1, 1)
        section = dict(ladder._geometry_ladder())[key]
        with patch.object(closed_form, 'parallel_pair', side_effect=ValueError('planted solver error')):
            with self.assertRaisesRegex(ValueError, 'unexpected closed-form refusal.*planted solver error'):
                ladder._closed_form_capacitance(key, section)

    def test_expected_refusal_cannot_silently_disappear(self):
        key = ('metal5', 1, 1)
        section = dict(ladder._geometry_ladder())[key]
        with patch.object(closed_form, 'parallel_pair', return_value={}):
            with self.assertRaisesRegex(ValueError, 'expected closed-form refusal was not raised'):
                ladder._closed_form_capacitance(key, section)

    def test_non_monotonic_coupling(self):
        rows = {(layer, width, spacing): {'corners': {'typ': {'closed_form': {
            'C_c': 0.0 if spacing is None else 1 / spacing, 'C_total': float(width),
        }}}} for layer, width, spacing in product(ladder.METALS, ladder.WIDTHS, ladder.SPACINGS)}
        rows['metal2', 1, 2]['corners']['typ']['closed_form']['C_c'] = 1.01
        with self.assertRaisesRegex(ValueError, 'C_c must decrease with spacing'):
            ladder._check_sequences(rows, 'closed_form', 'typ')

    def test_bias_exceeding_hard_envelope(self):
        reference = {'C_gnd': 1.0, 'C_c': 0.0, 'C_total': 1.0}
        biased = {'C_gnd': 1.2, 'C_c': 0.0, 'C_total': 1.2}
        key = ('metal2', 2, None)
        with self.assertRaisesRegex(ValueError, r'C_gnd: error \+20\.000000% exceeds 15%'):
            ladder._component_errors(key, 'typ', reference, biased, 5.0, 15.0)
        errors = ladder._component_errors(key, 'typ', reference, biased, 10.0, 25.0)
        self.assertTrue(errors['C_gnd']['warn'])
        self.assertIsNone(errors['C_c'])

    def test_failed_cli_preserves_existing_report(self):
        error = StringIO()
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            report = folder / 'correlation-report.json'
            report.write_bytes(b'previous report\n')
            with (patch.object(ladder, 'verify_ownership_matrix', return_value={}),
                  patch.object(ladder, 'run_correlation_ladder', side_effect=ValueError('planted failure')),
                  redirect_stderr(error)):
                self.assertEqual(ladder.main(['--out', work]), 2)
            self.assertIn('planted failure', error.getvalue())
            self.assertEqual(report.read_bytes(), b'previous report\n')
            self.assertEqual(list(folder.iterdir()), [report])

    def test_failed_report_replace_removes_staging_file(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            report = folder / 'correlation-report.json'
            report.write_bytes(b'previous report\n')
            with patch.object(ladder.os, 'replace', side_effect=OSError('planted replace failure')):
                with self.assertRaisesRegex(OSError, 'planted replace failure'):
                    ladder._write_report(report, {'status': 'pass'})
            self.assertEqual(report.read_bytes(), b'previous report\n')
            self.assertEqual(list(folder.iterdir()), [report])


class LiveCorrelationTests(unittest.TestCase):
    def setUp(self):
        self.build = ladder.ROOT / 'build'
        self.build.mkdir(exist_ok=True)

    def run_ladder_report(self):
        with tempfile.TemporaryDirectory(dir=self.build) as directory:
            parent = Path(directory)
            work = parent / 'out'
            self.assertEqual(ladder.main(['--out', str(work)]), 0)
            self.assertEqual(set(parent.iterdir()), {work}, 'unexpected entries beside ladder output')
            path = work / 'correlation-report.json'
            self.assertEqual(list(work.iterdir()), [path])
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
            report = json.loads(path.read_text())
            path.unlink()
            work.rmdir()
            self.assertEqual(list(parent.iterdir()), [])
        return report

    def test_stray_staging_file_beside_report_is_detected(self):
        write_report = ladder._write_report

        def leave_staging_file(path, report):
            write_report(path, report)
            (path.parent.parent / 'stray-staging').touch()

        with (patch.object(ladder, 'run_correlation_ladder', return_value={}),
              patch.object(ladder, '_write_report', side_effect=leave_staging_file)):
            with self.assertRaisesRegex(AssertionError, 'unexpected entries beside ladder output'):
                self.run_ladder_report()

    def test_full_ladder_and_ownership_report(self):
        run_correlation_ladder = ladder.run_correlation_ladder

        def run_with_sibling(**kwargs):
            # Simulate another test starting while the ladder runs. Keep its directory through the assertions.
            self.enterContext(tempfile.TemporaryDirectory(dir=self.build, prefix='ladder-sibling-'))
            return run_correlation_ladder(**kwargs)

        with (patch.object(ladder, 'run_correlation_ladder', side_effect=run_with_sibling),
              patch.object(ladder, '_fvm_capacitance', wraps=ladder._fvm_capacitance) as solve):
            report = self.run_ladder_report()
            self.assertEqual(solve.call_count, 74)
            self.assertEqual([call.args[1] for call in solve.call_args_list], [24] * 72 + [48] * 2)

        self.assertEqual(report['status'], 'pass')
        self.assertEqual(report['geometry_count'], 72)
        self.assertEqual(report['counts'], {'compared': 56, 'domain_refused': 16})
        self.assertEqual(report['corner_scales'], {'min': 0.95, 'typ': 1.0, 'max': 1.05})
        self.assertEqual(report['monotonicity']['corners'], {'fvm': 72, 'closed_form': 56})
        for corner in ('min', 'typ', 'max'):
            self.assertEqual(report['monotonicity']['sequences']['fvm'][corner], {
                'width': 24, 'spacing': 18, 'incomplete_width': 0, 'incomplete_spacing': 0,
            })
            self.assertEqual(report['monotonicity']['sequences']['closed_form'][corner], {
                'width': 16, 'spacing': 6, 'incomplete_width': 8, 'incomplete_spacing': 12,
            })
        meshes = report['mesh_refinement']['layers']
        self.assertEqual(set(meshes), {'metal1', 'metal4'})
        for row in meshes.values():
            self.assertLessEqual(row['max_change_pct'], 1.0)
            self.assertEqual(row['max_change_pct'], max(row['change_pct'].values()))
        self.assertEqual(set(report['layers']), {f'metal{n}' for n in range(1, 7)})
        self.check_rungs(report)
        self.check_ownership(report['ownership'])
        for source in ('tech/stack.json', 'generators/pex/closed_form.py', 'generators/digital/rcx/spef.py'):
            self.assertEqual(report['source_hashes'][source], sha256((ladder.ROOT / source).read_bytes()).hexdigest())

    def check_rungs(self, report):
        for layer, layer_data in report['layers'].items():
            factors = [(row['width_factor'], row['spacing_factor']) for row in layer_data['rungs']]
            self.assertEqual(factors, list(product((1, 2, 4), (1, 2, 5, None))))
            for row in layer_data['rungs']:
                width, spacing = row['width_factor'], row['spacing_factor']
                with self.subTest(layer=layer, width=width, spacing=spacing):
                    refused = (layer in ('metal1', 'metal4') and spacing is not None and (width == 4 or spacing == 5)
                               or layer in ('metal5', 'metal6') and spacing == 1)
                    self.assertEqual(row['status'], 'domain_refused' if refused else 'compared')
                    if refused:
                        g = row['geometry']
                        with self.assertRaises(ValueError) as original:
                            closed_form.parallel_pair(g['width_nm'], g['thickness_nm'], g['height_nm'],
                                                      g['spacing_nm'], g['eps_r'])
                        self.assertEqual(row['diagnostic'], str(original.exception))
                    for corner in row['corners'].values():
                        if spacing is None:
                            self.assertEqual(corner['fvm']['C_c'], 0)
                        if refused:
                            self.assertIsNone(corner['closed_form'])
                            self.assertIsNone(corner['relative_errors'])
                        else:
                            for name, reference in corner['fvm'].items():
                                closed = corner['closed_form'][name]
                                error = corner['relative_errors'][name]
                                if reference == 0:
                                    self.assertEqual(closed, 0)
                                    self.assertIsNone(error)
                                else:
                                    exact = (closed - reference) / reference
                                    self.assertEqual(error['signed_relative'], exact)
                                    self.assertEqual(error['abs_relative'], abs(exact))
                                    self.assertEqual(error['warn'], abs(exact) * 100 > report['report_warn_pct'])
                                    self.assertLessEqual(abs(exact) * 100, report['hard_fail_pct'])

    def check_ownership(self, ownership):
        self.assertEqual(ownership['status'], 'pass')
        self.assertEqual(ownership['double_counting'], 0)
        self.assertEqual(ownership['counts'], {'owned': 30, 'unmodeled_gap': 45})
        rows = {(row['scope'], row['layer']): row for row in ownership['entries']}
        for layer in ('poly', 'contact', 'metal1'):
            row = rows['cell_internal_poly_m1', layer]
            self.assertEqual(row['status'], 'unmodeled_gap')
            self.assertIsNone(row['owner'])
        for layer in ('metal4', 'metal5', 'metal6', 'via3', 'via4', 'via5'):
            row = rows['analog_macro_layout_rc', layer]
            self.assertEqual(row['status'], 'unmodeled_gap')
            self.assertEqual(row['deferred_to'], 'future multilayer flat-layout extraction')
        for layer in ('poly', 'metal1', 'metal2', 'metal3', 'metal4'):
            self.assertEqual(rows['sram_cell_internal_wire', layer]['module'], ladder.SRAM_LOADS)
            for scope, term in (('sram_single_connection_point_wire', 'wire_resistance'),
                                ('sram_inter_wire_coupling', 'wire_coupling_capacitance')):
                row = rows[scope, layer]
                self.assertEqual(row['status'], 'unmodeled_gap')
                self.assertEqual(row['parasitics'], [term])
        for layer in ('contact', 'via1', 'via2', 'via3'):
            row = rows['sram_single_connection_point_cut', layer]
            self.assertEqual(row['physical_scope'], 'sram_master_single_connection_point')
            self.assertEqual(row['status'], 'unmodeled_gap')
            self.assertIsNone(row['owner'])
            self.assertEqual(row['parasitics'], ['cut_resistance'])
        vias = ('via1', 'via2', 'via3', 'via4', 'via5')
        for scope, layers in (
            ('inter_cell_via_capacitance', vias),
            ('sram_via_capacitance', ('contact', *vias)),
            ('analog_macro_via_capacitance', vias),
        ):
            for layer in layers:
                row = rows[scope, layer]
                self.assertEqual(row['status'], 'unmodeled_gap')
                self.assertIsNone(row['owner'])
                self.assertEqual(row['parasitics'], ['cut_capacitance'])
