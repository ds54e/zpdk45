# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Geometry, receipt binding and live diagonal abutment controls."""
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from functools import partial
from io import StringIO
import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from generators.klayout import generate as drc_deck, lvs as lvs_deck
from tests.test_v22_multicell_fast_harness import synthetic_receipt
from tests.test_v22_openrcx_diagmodel import diagmodel_report, diagmodel_rules_files
from tools import v22_integrated_closure as closure
from tools import v22_openrcx_diagmodel as diag
from tools import v22_sram_tile_invariance as sram


def native_json(record):
    return (json.dumps(record, sort_keys=True, indent=2, allow_nan=False) + '\n').encode()


def block_drc():
    rules = sram.drc_rules(drc_deck.load_tech())
    return dict(status=0, non_density_errors=0, markers=dict.fromkeys(rules, 0), density_warnings=0)


def block_lvs(mos):
    return dict(status=0, message=closure.lvs.lvs_message('match'), rail_short=0, extracted_mos=mos, reference_mos=mos)


def rules_bundle(*, diagonal=False):
    """Make a small seal fixture without executing either extraction application."""
    base = closure.openrcx
    raw = b'Extraction Rules for OpenRCX\n\nDIAGMODEL ON\nMetal 1 DIAGUNDER\n' if diagonal else b'DIAGMODEL OFF\n'
    rules, manifest = ((closure.DIAGRULES, closure.DIAGMANIFEST) if diagonal else ('openrcx.rules', base.MANIFEST))
    record = dict(schema_version=1, corner='typ', openrcx_rules_sha256=sram.digest(raw),
                  **{f'{key}_sha256': sram.digest(data) for key, data in base._inputs().items()})
    if diagonal:
        record.update(base_mesh_convergence_max_pct=0.1, diagunder_mesh_convergence_max_pct=0.2)
    else:
        record['mesh_convergence_max_pct'] = 0.1
    return {rules: raw, manifest: native_json(record)}


class GeometryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.inputs = closure.Inputs()
        cls.plan, cls.grid, cls.spans = closure.fixture(cls.inputs)

    def test_equalized_rows_have_rule_derived_rails_and_tap_coverage(self):
        plan = self.plan
        nm = self.inputs.dbu_nm
        geometry = closure.geometry_record(plan, self.grid, self.spans, self.inputs)
        self.assertEqual(geometry['orientations'], ['R0', 'MX', 'R0', 'MX'])
        self.assertEqual(geometry['rail_nets'], ['VSS', 'VDD', 'VSS', 'VDD', 'VSS'])
        self.assertEqual((plan.height*nm, plan.top*nm, plan.outer_rail*nm, plan.shared_rail*nm),
                         (1400, 5600, 70, 140))
        self.assertGreater(plan.width*nm, 20_000)
        self.assertEqual(geometry['site_dbu']*nm, 190)
        self.assertTrue(all(b - a > plan.reach for a, b in geometry['active_x_bounds_dbu']))
        for index, row in enumerate(plan.rows):
            x = 0
            taps = []
            for placed in row:
                self.assertEqual((placed.x, placed.row), (x, index))
                x += plan.cells[placed.master].width
                if placed.master == closure.TAP:
                    taps.append(placed.x)
            self.assertEqual(x, plan.width)
            self.assertGreaterEqual(len(taps), 2)
            self.assertEqual((taps[0] // geometry['site_dbu']) % 2, index % 2)
        self.assertEqual([strap.net for strap in self.grid.straps], ['VDD', 'VSS']*3)

    def test_exact_opposite_corners_cover_every_utility_on_both_supplies(self):
        contacts = closure.diagonal_contacts(self.plan)
        counterpart = set()
        for seam, pairs in contacts.items():
            covered = set()
            expected_rows = {2} if seam == 'vss_seam_pairs' else {1, 3}
            self.assertEqual({y//self.plan.height for p in pairs for _, y in [p['corner_dbu']]}, expected_rows)
            for pair in pairs:
                low, high = pair['lower'], pair['upper']
                lx, ux = pair['lower_x_dbu'], pair['upper_x_dbu']
                corner, y = pair['corner_dbu']
                index = y // self.plan.height
                self.assertTrue(any(p.master == low and p.x == lx for p in self.plan.rows[index - 1]))
                self.assertTrue(any(p.master == high and p.x == ux for p in self.plan.rows[index]))
                self.assertIn(corner, (lx + self.plan.cells[low].width, ux + self.plan.cells[high].width))
                self.assertEqual(corner, max(lx, ux))
                covered.update({low, high} & set(closure.UTILITY_NAMES))
                counterpart.update({low, high} - set(closure.UTILITY_NAMES))
            self.assertEqual(covered, set(closure.UTILITY_NAMES))
        self.assertTrue({'INV_X1', 'NAND2_X1', 'DFF_X1', closure.TAP}.issubset(counterpart))
        broken = replace(self.plan, rows=((), *self.plan.rows[1:3], ()))
        with self.assertRaisesRegex(closure.REGRESSION, 'vdd_seam_pairs'):
            closure.diagonal_contacts(broken)


class FrozenReceiptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = TemporaryDirectory(prefix='test-v22-integrated-')
        cls.addClassCleanup(scratch.cleanup)
        cls.work = Path(scratch.name)
        cls.bundles = {
            'openrcx_rules': rules_bundle(),
            'fast_characterization': {sram.RECEIPT: native_json(synthetic_receipt(0.05))},
        }
        # Keep the generated views inside the test workspace for receipt binding.
        with patch.object(closure, 'executable', side_effect=AssertionError('unexpected EDA application')), \
                patch.object(closure, 'TemporaryDirectory', partial(TemporaryDirectory, delete=False)):
            cls.audit = closure.audit_v22_pillars(cls.work, cls.bundles)
        cls.sram_dir, = cls.work.glob('sram-*')
        cls.members = cls.audit['pillars']['sram_invariance']['local']['baseline']

    def test_all_live_local_contracts_and_optional_external_slots(self):
        audit = self.audit
        self.assertEqual(set(audit['pillars']), {*closure.PILLARS, closure.DIAGMODEL})
        result = audit['pillars']['sram_invariance']
        self.assertEqual(result['local']['baseline'], result['local']['mirrored_default'])
        sram.validate_members(result['local']['baseline'])
        self.assertEqual(result['status'], 'not_supplied')
        expected = 'not_supplied' if closure.find_spec(closure.DIAGMODULE) else 'deferred_slot'
        self.assertEqual(audit['pillars'][closure.DIAGMODEL], {'status': expected})
        for name, bundle in self.bundles.items():
            evidence = audit['pillars'][name]
            self.assertEqual(evidence['status'], 'verified')
            self.assertEqual(evidence['files'], {file: sram.digest(raw) for file, raw in bundle.items()})
        self.assertTrue(all(paths == ['release_status'] for paths in audit['artifact_ledger'].values()))

    def test_sram_receipt_requires_complete_drc_and_controls(self):
        baseline = self.sram_dir/'baseline'
        baseline.rename(self.sram_dir/'members')
        clean = dict(markers={}, non_density_errors=0, metal1_protrusions=0)
        leak = dict(markers={sram.RAIL_PROTRUSION: 2}, non_density_errors=2, metal1_protrusions=2)
        controls = dict(rail_leak=dict(status=1, drc=dict.fromkeys(self.members, leak)), rail_coordinate=1,
                        invalid_profiles=2, hardening=dict.fromkeys(sram.HARDENING, 2))
        record = dict(schema=sram.SCHEMA, baseline=sram.BASE_COMMIT, rail_profile=sram.FROZEN_PROFILE,
                      members=self.members, drc=dict.fromkeys((*self.members, sram.COUPON), clean), controls=controls,
                      pdk=dict(root='build/pdk', files={path.as_posix(): digest for path, digest in
                                                       sram.FROZEN_PDK.items()}))
        sram.write_receipt(self.sram_dir, record)
        bundle = closure.read_pillar('sram_invariance', self.sram_dir)
        self.assertEqual(closure.verify_pillar('sram_invariance', bundle, self.work)['receipt_sha256'],
                         sram.digest(bundle[sram.RECEIPT]))
        for missing in ('drc', 'controls'):
            with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, f'Missing {missing} evidence'):
                forged = closure.mirrored.receipt_raw({**record, missing: None})
                closure.verify_pillar('sram_invariance', {**bundle, sram.RECEIPT: forged}, self.work)

    def mirrored_block_evidence(self, out):
        mirrored = closure.mirrored
        out.mkdir()
        geometry = mirrored.build_mirrored_block(out)
        views = {name: (out/name).read_bytes() for name in mirrored.VIEWS}
        mos = geometry['transistors']
        mismatch = {**block_lvs(mos), 'status': 1, 'message': closure.lvs.lvs_message('mismatch')}
        tap_drc = dict(status=1, non_density_errors=4, markers={'PRJ.WELL.TAP.1': 4}, density_warnings=0,
                       uncovered_active=[dict(row=row, markers=1, bounds_dbu=bounds)
                                         for row, bounds in enumerate(geometry['active_bounds_dbu'])])
        controls = {
            mirrored.UNFLIPPED: {**mismatch, 'seam_error': 'Wrong well polarity'},
            mirrored.UNTAPPED: {'status': 1, **{
                name: dict(tap_drc, remaining_tap_origins_dbu=[[taps[-1] if index == 0 else taps[0]]
                                                              for taps in geometry['tap_origins_dbu']])
                for name, index in mirrored.TAP_REMOVALS.items()
            }},
            mirrored.OPEN: {**mismatch, 'signal_vias': 13},
            mirrored.GAP: dict(status=1, non_density_errors=1, markers={'METAL1.2': 1}, density_warnings=0,
                               seam_error='Discontinuous rail'),
            'hardening_probes': dict(existing_output=2, symlink=2, duplicate_key=2, nan=2, infinity=2,
                                     negative_infinity=2, infinite_exponent=2, boolean_integer=2, world_writable=2,
                                     shared_group=2, foreign_owner=2, named_access_acl=2, named_default_acl=2,
                                     upg_0775_umask_0002=0),
        }
        record = dict(schema=mirrored.SCHEMA, baseline=mirrored.BASE_COMMIT, rail_profile=mirrored.PROFILE,
                      geometry=geometry, artifacts=mirrored.artifact_hashes(views), controls=controls,
                      kit={path.as_posix(): digest for path, digest in sram.FROZEN_PDK.items()},
                      drc=block_drc(), lvs=block_lvs(mos), erc=mirrored.erc_result(views['block.cdl'], mos),
                      invariance=dict(baseline=self.members, migrated=self.members, default_cells=54,
                                      default_cells_sha256=mirrored.DEFAULT_CELLS,
                                      patched_default_cells_sha256=mirrored.DEFAULT_CELLS))
        (out/sram.RECEIPT).write_bytes(mirrored.receipt_raw(record))
        return record, closure.read_pillar('mirrored_block', out)

    def test_mirrored_block_receipt_requires_drc_lvs_and_bound_views(self):
        mirrored = closure.mirrored
        record, bundle = self.mirrored_block_evidence(self.work/'mirrored')
        raw = bundle[sram.RECEIPT]
        self.assertEqual(closure.verify_pillar('mirrored_block', bundle, self.work)['receipt_sha256'],
                         sram.digest(raw))
        for field in ('drc', 'lvs'):
            for value in (None, {}, {'status': 0}):
                with self.subTest(field=field, value=value):
                    forged = mirrored.receipt_raw({**record, field: value})
                    with self.assertRaisesRegex(ValueError, f'block {field.upper()}'):
                        closure.verify_pillar('mirrored_block', {**bundle, sram.RECEIPT: forged}, self.work)
        with self.assertRaisesRegex(ValueError, 'artifact digests disagree'):
            closure.verify_pillar('mirrored_block', {**bundle, 'block.gds': b'replaced GDS'}, self.work)
        invalid = mirrored.receipt_raw({**record, 'artifacts': {**record['artifacts'], 'block.gds': 'invalid'}})
        with self.assertRaisesRegex(ValueError, 'Invalid SHA-256'):
            closure.verify_pillar('mirrored_block', {**bundle, sram.RECEIPT: invalid}, self.work)

    def test_mirrored_block_receipt_requires_complete_detected_controls(self):
        mirrored = closure.mirrored
        record, bundle = self.mirrored_block_evidence(self.work/'mirrored-controls')
        controls = record['controls']
        tap = controls[mirrored.UNTAPPED]
        probes = controls['hardening_probes']
        control_variants = {
            'without --run-controls': None,
            'empty': {},
            'missing control': {name: row for name, row in controls.items() if name != mirrored.OPEN},
            'undetected fault': {**controls, mirrored.OPEN: {**controls[mirrored.OPEN], 'status': 0}},
            'missing tap result': {**controls, mirrored.UNTAPPED: {
                name: row for name, row in tap.items() if name != 'remove_right'}},
            'undetected tap removal': {**controls, mirrored.UNTAPPED: {
                **tap, 'remove_right': {**tap['remove_right'], 'status': 0}}},
            'missing probe': {**controls, 'hardening_probes': {name: code for name, code in probes.items()
                                                               if name != 'symlink'}},
            'unverified probe': {**controls, 'hardening_probes': {**probes, 'symlink': 0}},
            'failed private-group publication': {**controls, 'hardening_probes': {
                **probes, 'upg_0775_umask_0002': 2}},
        }
        variants = {case: {**record, 'controls': value} for case, value in control_variants.items()}
        variants['omitted'] = {name: value for name, value in record.items() if name != 'controls'}
        for case, variant in variants.items():
            with self.subTest(case=case), self.assertRaisesRegex(ValueError, 'mirrored_block: .* (receipt|control)'):
                raw = mirrored.receipt_raw(variant)
                closure.verify_pillar('mirrored_block', {**bundle, sram.RECEIPT: raw}, self.work)


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory(prefix='test-v22-integrated-')
        self.addCleanup(scratch.cleanup)
        self.work = Path(scratch.name)

    def test_flow_receipt_requires_pinned_klayout_and_detected_controls(self):
        pdn = closure.pdn
        limits = pdn.IR_LIMITS | pdn.EM_LIMITS

        def grid(drop, density, via, *, fault=None, reason=None):
            rails = {name: dict(rail_width_um=width, max_m1_current_density_ma_per_um=density,
                                max_via1_current_ma=via, worst_vdd_drop_mv=10*drop, worst_vss_bounce_mv=0)
                     for name, width in (('outer', 0.07), ('shared', 0.14))}
            row = dict(schema=1, corner='high', ngspice_version='44.2', fault=fault, reason=reason,
                       limits=limits, limits_basis='project value', m2_gated=False, strap_pitch_um=12,
                       cuts_per_intersection=1, strap_pairs=1 if fault == pdn.MISSING_STRAPS else 6,
                       vdd_v=1.0, cell_current_ua=12, load_sites=104,
                       resistances=dict(metal1=0.418, metal2=0.275, via1=6.9), rails=rails,
                       total_ir_drop_pct=drop, max_m1_current_density_ma_per_um=density, max_via1_current_ma=via,
                       worst_vdd_drop_mv=10*drop, worst_vss_bounce_mv=0, max_m2_current_ma=0.5,
                       peak_m2_density_ma_per_um=2.5)
            violations = pdn.limit_violations(row)
            return dict(row, violations=violations, passed=not violations)

        controls = {
            pdn.MISSING_TAP: dict(passed=False, reason=pdn.TAP_RULE, markers=16, affected_rows=[0, 1, 2, 3]),
            pdn.UNFLIPPED: dict(passed=False, reason='rail_polarity_collision', seams=[1, 2],
                                lvs={**block_lvs(208), 'status': 1, 'message': closure.lvs.lvs_message('mismatch')}),
            pdn.MISSING_STRAPS: grid(9.6, 4.4, 0.62, fault=pdn.MISSING_STRAPS, reason='ir_drop_exceeded'),
            pdn.OVERLOAD: grid(1.2, 1.7, 0.26, fault=pdn.OVERLOAD, reason='em_limit_exceeded'),
        }
        pin = closure.validate_manifest()['tools']['klayout']['version']
        record = dict(passed=True, klayout_version=pin, drc=block_drc(), lvs=block_lvs(208), ir_em=grid(0.7, 0.9, 0.17),
                      sram=dict(members=sorted(sram.FROZEN_MEMBERS), default_cells=54), controls=controls)
        path = self.work/'closure.json'
        pdn.atomic_json(path, record)
        bundle = closure.read_pillar('mirrored_pdn', path)
        self.assertEqual(closure.verify_pillar('mirrored_pdn', bundle, self.work)['receipt_sha256'],
                         sram.digest(path.read_bytes()))
        for field in ('klayout_version', 'controls'):
            incomplete = {key: value for key, value in record.items() if key != field}
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'flow evidence fields'):
                closure.verify_pillar('mirrored_pdn', {path.name: native_json(incomplete)}, self.work)
        invalid_version = native_json({**record, 'klayout_version': '0.0.0'})
        with self.assertRaisesRegex(ValueError, 'Expected KLayout version'):
            closure.verify_pillar('mirrored_pdn', {path.name: invalid_version}, self.work)
        controls[pdn.MISSING_TAP]['markers'] = 0
        with self.assertRaisesRegex(ValueError, 'missing-tap control evidence'):
            closure.verify_pillar('mirrored_pdn', {path.name: native_json(record)}, self.work)
        with self.assertRaisesRegex(ValueError, 'requires closure.json'):
            closure.verify_pillar('mirrored_pdn', {'ir-em-receipt.json': native_json(record['ir_em'])}, self.work)

    def test_utility_receipt_requires_short_mismatch_inside_electrical_control(self):
        utilities = closure.utilities
        match = dict(match=True, message=closure.lvs.lvs_message('match'))
        drc = dict(report_complete=True, non_density_errors=0, violations={}, density_warnings=0)
        physical = dict(klayout='0.30.7', profiles={
            profile: dict.fromkeys(utilities.CELL_NAMES, dict(drc=drc, lvs=match))
            for profile in utilities.RAIL_PROFILES})
        electrical = dict(ngspice=utilities.NGSPICE_VERSION, corner='tt', supply_v=1.0, temperature_c=27,
                          cap_frequency_hz=100_000_000, icg_load_ff=8, delay_load_ff=4, cells=dict(
                              DECAP_X4=dict(cap_f=4e-15, leakage_a=1e-8), DECAP_X8=dict(cap_f=8e-15, leakage_a=2e-8),
                              ANTENNA_X1=dict(reverse_max_a=1e-11), DLY1_X1=dict(rise_delay_ps=20),
                              ICG_X1=dict(rise_transition_ps=15, fall_transition_ps=12),
                              ICG_X2=dict(rise_transition_ps=10, fall_transition_ps=8)))
        controls = dict(
            ungated_and_icg=dict(refused=True, reason='clock glitch', measurements=dict(cycle_2_max_v=1.0)),
            shorted_decap=dict(refused=True, reason='capacitance collapsed', measurements=dict(normal_cap_f=4e-15),
                               lvs=dict(match=False, message=closure.lvs.lvs_message('mismatch'))),
            broken_scan_chain=dict(refused=True, reason='Broken scan chain'),
            missing_icg_te=dict(refused=True, reason='Incorrect test enable'))
        record = dict(schema_version=1, physical=physical, electrical=electrical,
                      scan=utilities.verify_scan_chain(utilities._SCAN_EXAMPLE), controls=controls)
        raw = native_json(record)
        self.assertEqual(closure.verify_pillar('utility_cells', {sram.RECEIPT: raw}, self.work)['receipt_sha256'],
                         sram.digest(raw))
        shorted = controls['shorted_decap']
        mismatch = shorted.pop('lvs')
        controls['shorted_decap_lvs'] = mismatch
        with self.assertRaisesRegex(ValueError, 'utility controls fields'):
            closure.verify_pillar('utility_cells', {sram.RECEIPT: native_json(record)}, self.work)
        del controls['shorted_decap_lvs']
        shorted['lvs'] = match
        with self.assertRaisesRegex(ValueError, 'Missing shorted decap LVS mismatch'):
            closure.verify_pillar('utility_cells', {sram.RECEIPT: native_json(record)}, self.work)

    def test_analog_receipt_requires_producer_refusal_types_and_reasons(self):
        analog = closure.analog
        mos = {device: {nf: dict(gate_strap_ohm=32/nf, id_a=nf*1e-5, normalized_id=1.0)
                        for nf in analog.FINGERS} for device in analog.MOS_DEVICES}
        kelvin = {coupon: {corner: dict(r_2t_ohm=12*scale, r_4t_ohm=10*scale, r_end_access_ohm=2*scale,
                                       analytic_ohm=10*scale, access_analytic_ohm=2*scale,
                                       via_analytic_ohm=scale if coupon == 'm1_m6' else 0,
                                       wire_analytic_ohm=(9 if coupon == 'm1_m6' else 10)*scale,
                                       **({'measured_via_ohm': scale} if coupon == 'm1_m6' else {}))
                           for corner, scale in zip(analog.CORNERS, (0.9, 1.0, 1.1), strict=True)}
                  for coupon in ('res_poly', 'metal5', 'metal6', 'm1_m6')}
        mom = {nf: {corner: dict(capacitance_f=nf*factor) for corner, factor in
                    zip(analog.CAP_CORNERS, (0.95e-15, 1e-15, 1.05e-15), strict=True)} for nf in analog.MOM_FINGERS}
        controls = dict(missing_via5=dict(error='OpenCircuit', reason='No path through via5'),
                        shorted_cap_mom=dict(error='MomShortError', reason='PLUS and MINUS share a net'),
                        unscaled_via5_low=dict(error='ViaResidualError', reason='Via residual exceeds tolerance'),
                        wrong_finger_count=dict(error='FingerScalingError', reason='Normalized current is 0.5'))
        record = dict(schema_version=1, tool_versions=dict(klayout='0.30.7', ngspice='44.2'),
                      drc={'m1_m6': dict(violations=0, warnings={})}, mos=mos, kelvin=kelvin, mom=mom,
                      controls=controls)
        path = self.work/analog.RECEIPT
        analog.publish_receipt(path, record)
        bundle = closure.read_pillar('analog_pex', path)
        self.assertEqual(closure.verify_pillar('analog_pex', bundle, self.work)['receipt_sha256'],
                         sram.digest(path.read_bytes()))
        for forged in ({'refused': True}, {'error': 'OpenCircuit', 'reason': ''}):
            with self.subTest(forged=forged):
                altered = {**record, 'controls': {**controls, 'missing_via5': forged}}
                with self.assertRaisesRegex(ValueError, 'analog control evidence: missing_via5'):
                    closure.verify_pillar('analog_pex', {path.name: native_json(altered)}, self.work)

    def test_rules_seals_refuse_single_byte_tampering_and_bad_schema(self):
        for name, bundle in (('openrcx_rules', rules_bundle()), (closure.DIAGMODEL, rules_bundle(diagonal=True))):
            with self.subTest(pillar=name):
                primary = next(file for file in bundle if file.endswith('manifest.json'))
                record = sram.digest(bundle[primary])
                self.assertEqual(closure.verify_pillar(name, bundle, self.work)['receipt_sha256'], record)
                mutable = bytearray(bundle[primary])
                offset = mutable.index(b'corner') + len(b'corner": "')
                mutable[offset] ^= 1
                with self.assertRaises(ValueError):
                    closure.verify_pillar(name, bundle | {primary: bytes(mutable)}, self.work)
                duplicate = bundle[primary].replace(b'"schema_version": 1', b'"schema_version": 1,"schema_version":1')
                with self.assertRaisesRegex(ValueError, 'duplicate'):
                    closure.verify_pillar(name, bundle | {primary: duplicate}, self.work)

    def test_diagmodel_correlation_receipt_rejects_failed_or_resealed_measurements(self):
        bundle = rules_bundle(diagonal=True)
        bundle.update(diagmodel_rules_files(bundle[closure.DIAGRULES]))
        tech = closure.openrcx._technology(closure.openrcx._inputs())
        report = diagmodel_report(tech, rules=bundle[closure.DIAGRULES])
        controls = diag._file_controls(bundle, diag._seal_receipt(bundle, report))
        controls.update(diag._live_control_summaries(report['corners']))
        body = dict(schema_version=1, files={file: sram.digest(raw) for file, raw in bundle.items()},
                    controls=controls, **report)

        def sealed(value):
            return native_json({**value, 'receipt_sha256': sram.digest(native_json(value))})

        bundle[sram.RECEIPT] = sealed(body)
        self.assertEqual(closure.verify_pillar(closure.DIAGMODEL, bundle, self.work)['receipt_sha256'],
                         sram.digest(bundle[sram.RECEIPT]))
        legacy = {key: value for key, value in body.items() if key != 'qualification_outcome'
                  and not key.endswith('_gate_status')}
        legacy['corners'] = {name: {**{key: value for key, value in corner.items() if not
                                       key.endswith(('_failures', '_gate_status'))}, 'failures': []}
                             for name, corner in body['corners'].items()}
        with self.assertRaisesRegex(ValueError, 'baseline_failures disagrees'):
            closure.verify_pillar(closure.DIAGMODEL, {**bundle, sram.RECEIPT: sealed(legacy)}, self.work)
        with self.assertRaisesRegex(ValueError, 'Unsuccessful'):
            closure.verify_pillar(closure.DIAGMODEL, bundle | {sram.RECEIPT: sealed({**body, 'status': 1})},
                                  self.work)
        tampered = bundle[sram.RECEIPT].replace(b'"r_ohm": 1.0', b'"r_ohm": 2.0', 1)
        with self.assertRaisesRegex(ValueError, 'Stale or invalid'):
            closure.verify_pillar(closure.DIAGMODEL, bundle | {sram.RECEIPT: tampered}, self.work)

        for file, raw in bundle.items():
            sram.write_private_file(self.work/file, raw)
        manifest_path = self.work/closure.DIAGMANIFEST
        snapshot = closure.read_pillar(closure.DIAGMODEL, manifest_path)
        self.assertEqual(snapshot, bundle)
        self.assertEqual(closure.verify_pillar(closure.DIAGMODEL, snapshot, self.work)['status'], 'verified')
        # A re-sealed report still fails if a corner records a failed comparison.
        corners = {**body['corners'], 'typ': {**body['corners']['typ'], 'total_cap_failures': ['coupon_n0']}}
        (self.work/sram.RECEIPT).write_bytes(sealed({**body, 'corners': corners}))
        out = self.work/'absent'
        args = ['capture', '--out', str(out), '--pillar-receipt', f'{closure.DIAGMODEL}={manifest_path}']
        with redirect_stderr(StringIO()) as stderr:
            self.assertEqual(closure.main(args), 2)
        self.assertIn('Unsuccessful DIAGMODEL correlation at typ', stderr.getvalue())
        self.assertFalse(out.exists())

    def test_characterization_receipt_uses_its_native_verifier(self):
        receipt = synthetic_receipt(0.05)
        raw = sram.canonical(receipt)
        result = closure.verify_pillar('fast_characterization', {sram.RECEIPT: raw}, self.work)
        self.assertEqual(result['receipt_sha256'], sram.digest(raw))
        receipt['source_hashes'][closure.characterization.SOURCE_PATHS[0]] = 'a'*64
        with self.assertRaisesRegex(ValueError, 'Source hash mismatch'):
            closure.verify_pillar('fast_characterization', {sram.RECEIPT: sram.canonical(receipt)}, self.work)
        self.assertEqual(closure.tamper_control(self.work)['status'], 2)

    def test_strict_seal_and_release_publication_guards(self):
        self.assertEqual(closure.hardening_probes(self.work)['upg_0775_umask_0002'], 0)
        record = {'schema': closure.SCHEMA, 'partials': [1, 2]}
        out = self.work/'record'
        with sram.stage_output(out) as staged:
            sram.write_receipt(staged, record)
        raw = sram.receipt_bytes(out)
        self.assertEqual(closure.sealed_read(raw, record.keys(), 'probe'), record)
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((out/sram.RECEIPT).stat().st_mode), 0o600)
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            closure.sealed_read(raw.replace(b'[1,2]', b'[1,3]'), record.keys(), 'probe')
        with self.assertRaisesRegex(ValueError, 'canonical'):
            closure.sealed_read(raw.replace(b'[1,2]', b'[1, 2]'), record.keys(), 'probe')
        (out/sram.RECEIPT).chmod(0o644)
        with self.assertRaisesRegex(ValueError, 'private'):
            sram.receipt_bytes(out)

    def test_capture_help_lists_public_pillar_names(self):
        with redirect_stdout(StringIO()) as help_text, self.assertRaises(SystemExit) as result:
            closure.main(['capture', '--help'])
        self.assertEqual(result.exception.code, 0)
        help_text = ' '.join(help_text.getvalue().split())
        self.assertIn('--pillar-receipt NAME=PATH', help_text)
        self.assertIn('sram_invariance, mirrored_block, mirrored_pdn, utility_cells, openrcx_rules, '
                      'analog_pex, fast_characterization, openrcx_diagmodel', help_text)

    def test_reject_duplicate_and_unknown_pillars_before_publication(self):
        out = self.work/'absent'
        base = ['capture', '--out', str(out)]
        for entries in (['unknown=x'], [f'{closure.DIAGMODEL}=a', f'{closure.DIAGMODEL}=b'], ['openrcx_rules=']):
            args = [arg for entry in entries for arg in ('--pillar-receipt', entry)]
            self.assertEqual(closure.main([*base, *args], announce=False), 2)
        self.assertFalse(out.exists())

    def test_missing_native_evidence_requires_explicit_partial_replay(self):
        out = self.work/'partial'
        views = dict(zip(closure.VIEWS, (b'gds fixture', b'cdl fixture'), strict=True))
        audit = dict(pillars={name: {'status': 'not_supplied'} for name in closure.PILLARS},
                     artifact_ledger={})
        audit['pillars'][closure.DIAGMODEL] = {'status': 'deferred_slot'}
        record = dict(schema=closure.SCHEMA, block=closure.BLOCK_NAME, rail_profile=closure.PROFILE, geometry={},
                      artifacts=closure.mirrored.artifact_hashes(views), audit=audit,
                      kit=None, drc=None, lvs=None, controls=None)
        with sram.stage_output(out) as stage:
            for name, raw in views.items():
                sram.write_private_file(stage/name, raw)
            sram.write_receipt(stage, record)
        with self.assertRaisesRegex(ValueError, '--allow-partial'):
            closure.read_publication(out, allow_partial=False)
        self.assertEqual(closure.read_publication(out, allow_partial=True), (record, views, {}))
        (out/closure.VIEWS[0]).write_bytes(b'tampered')
        with self.assertRaisesRegex(ValueError, 'GDS or CDL digest'):
            closure.read_publication(out, allow_partial=True)


class FastModeTests(unittest.TestCase):
    def test_native_test_skips_when_fast_mode_is_set_after_import(self):
        native = NativeClosureTests('test_installed_decks_accept_the_block_and_reject_all_planted_faults')
        with patch.dict(os.environ, {'ZPDK45_TEST_MODE': 'fast'}), \
                patch.object(drc_deck, 'generate', side_effect=AssertionError('unexpected deck generation')), \
                self.assertRaisesRegex(unittest.SkipTest, 'requires pinned KLayout application'):
            native.test_installed_decks_accept_the_block_and_reject_all_planted_faults()


class NativeClosureTests(unittest.TestCase):
    def test_installed_decks_accept_the_block_and_reject_all_planted_faults(self):
        if os.environ.get('ZPDK45_TEST_MODE') == 'fast':
            self.skipTest('requires pinned KLayout application')
        with TemporaryDirectory(prefix='test-v22-integrated-live-') as name, redirect_stderr(StringIO()) as messages:
            work = Path(name)
            pdk = work/'kit'
            drc_deck.generate(pdk)
            lvs_deck.generate(pdk)
            external = work/'external'
            external.mkdir()
            for file, raw in rules_bundle().items():
                sram.write_private_file(external/file, raw)
            out = work/'closed'
            receipt = closure.capture(out, pdk, run_drc=True, run_lvs=True, run_controls=True,
                                      pillar_receipts={'openrcx_rules': external / closure.openrcx.MANIFEST})
            self.assertEqual(receipt['drc']['non_density_errors'], 0)
            for rule in ('IMPLANT.4', 'WELL.4', 'PRJ.WELL.TAP.1', 'PRJ.WELL.TAP.2'):
                self.assertEqual(receipt['drc']['markers'][rule], 0)
            self.assertEqual(receipt['lvs']['message'], closure.lvs.lvs_message('match'))
            for key, count in (('mos', receipt['geometry']['transistors']), ('diodes', 1)):
                self.assertEqual(receipt['lvs'][f'extracted_{key}'], count)
                self.assertEqual(receipt['lvs'][f'reference_{key}'], count)
            controls = receipt['controls']
            self.assertEqual(set(controls), set(closure.CONTROLS))
            for fault, rule in ((closure.IMPLANT_FAULT, 'IMPLANT.4'), (closure.WELL_FAULT, 'WELL.4')):
                self.assertEqual((controls[fault]['status'], controls[fault]['rule']), (1, rule))
                self.assertGreater(controls[fault]['violations'], 0)
            self.assertEqual(controls[closure.LVS_FAULT]['message'], closure.lvs.lvs_message('mismatch'))
            self.assertEqual(controls[closure.TAMPER]['published'], 0)
            self.assertEqual(controls[closure.HARDENING]['symlink'], 2)
            (external/closure.openrcx.MANIFEST).write_bytes(b'tampered original')
            self.assertEqual(closure.verify(out, pdk), receipt)
            self.assertIn('LVS: match', messages.getvalue())
            self.assertIn('LVS: mismatch', messages.getvalue())
            bound = out/'pillars'/'openrcx_rules'/closure.openrcx.MANIFEST
            bound.write_bytes(bound.read_bytes() + b' ')
            with self.assertRaisesRegex(ValueError, 'Bound receipt artifact digest'):
                closure.verify(out, pdk)
