# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Tool-free checks of published guides, release interfaces and receipt boundaries."""
from dataclasses import replace
from decimal import Decimal
import json
import math
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.contract_core import ContractResult
from checks.digital.routed_rc import v15_layout_rc_contract as routed_rc
from checks.guide.pages import BLOCK
from checks.io import liberty_v16_check as io_timing
from checks.mixed import ramp_ctrl_sta
from checks.top import v20_preflight as die
from generators.digital.liberty.config import SHIPPED_GRID
from generators.sram.contract import load_contract
from generators.sram.liberty_release import read_release_pairs
from tools import boundary_fuzzer
from tools import temp_autofit as autofit
from tools import fast_characterization as characterization
from tools import mirrored_block_closure as block
from tools import mc_yield_sensitivity as mc
from tools import noise_transient_ir as noise
from tools import pnp_bandgap as pnp
from tools._receipt_io import RECEIPT, canonical, write_private_file

ROOT = Path(__file__).resolve().parents[1]


def block_fixture(root):
    views = {'block.cdl': b'.SUBCKT inverter A Y VDD VSS\n.ENDS\n', 'block.gds': b'layout fixture'}
    record = dict(schema=block.SCHEMA, baseline=block.BASE_COMMIT, rail_profile=block.PROFILE,
                  artifacts=block.artifact_hashes(views), geometry={'signal_vias': 1},
                  kit={}, erc={}, invariance={}, drc=None, lvs=None, controls=None)
    source = root / 'source'
    source.mkdir(mode=0o700)
    for name, raw in views.items():
        write_private_file(source / name, raw)
    write_private_file(source / RECEIPT, block.receipt_raw(record))
    parent = root / 'result'
    parent.mkdir(mode=0o700)
    return boundary_fuzzer.BoundaryFixture(source / RECEIPT, parent / 'block')


def republish_block(fixture):
    """Round-trip the partial receipt and bound views through the kit's reader and publisher."""
    try:
        evidence = block.read_publication(fixture.input.parent, allow_partial=True)
        # Supply the measured views at the EDA boundary of the real capture operation.
        with patch.object(block, 'build_record', return_value=evidence):
            block.capture(fixture.output, pdk=fixture.input.parent)
    except (ValueError, block.Regression, OSError) as exc:
        return ContractResult(1, 'refused', (str(exc),), {})
    return 0


def reseal_block(document, encode=canonical):
    payload = {key: value for key, value in document.items() if key != 'receipt_sha256'}
    document['receipt_sha256'] = block.sram.digest(encode(payload))


class ReceiptTests(unittest.TestCase):
    def test_mirrored_block_boundaries(self):
        refusals = {
            'duplicate_json_key': "duplicate JSON key 'signal_vias'",
            'json_nan_constant': "non-finite JSON number 'NaN'",
            'json_infinity_constant': "non-finite JSON number 'Infinity'",
            'json_float_overflow_1e999': "non-finite JSON number '1e999'",
            'bool_for_int_field': 'non-integer measurement or boolean',
            'missing_required_field': 'Invalid receipt fields',
            'unexpected_extra_field': 'Invalid receipt fields',
            'stale_sha256_digest': 'Receipt SHA-256 mismatch',
            'symlink_input_leaf': r'Symlink: receipt\.json',
            'symlink_input_parent': r'Symlink in artifact path: .*/source',
            'dangling_symlink_output': r'Symlink in artifact path: .*/result/block',
            'existing_output_clobber': 'Output directory already exists',
            'world_writable_parent_0777': 'Unsafe receipt parent owner or mode',
            'non_canonical_receipt_bytes': 'Unsupported or noncanonical block receipt',
        }
        spec = boundary_fuzzer.ContractSpec(
            build=block_fixture, verify=republish_block, refusals=refusals,
            integer_field=('geometry', 'signal_vias'), required_field=('geometry',),
            digest_field=('receipt_sha256',), refresh=reseal_block,
            refresh_numeric=reseal_block, refresh_duplicate=reseal_block, directory_output=True,
        )
        self.assertEqual(boundary_fuzzer.run(spec), len(refusals))

    def test_mirrored_block_binds_both_views(self):
        with TemporaryDirectory() as work:
            fixture = block_fixture(Path(work))
            original = block.read_publication(fixture.input.parent, allow_partial=True)
            self.assertEqual(republish_block(fixture), 0)
            self.assertEqual(block.read_publication(fixture.output, allow_partial=True), original)
            for name, raw in original[1].items():
                with self.subTest(view=name):
                    path = fixture.input.parent / name
                    path.write_bytes(raw + b'!')
                    with self.assertRaisesRegex(block.Regression, 'GDS or CDL digest differs'):
                        block.read_publication(fixture.input.parent, allow_partial=True)
                    path.write_bytes(raw)


class GuideTests(unittest.TestCase):
    def test_routing_and_filled_layout_recipes_stop_at_the_failed_tool(self):
        flow, drc, lvs = (f'tools/zpdk45_{tool}.py' for tool in ('flow', 'drc', 'lvs'))
        pages = (
            ('examples/digital/counter4/README.md', 'counter-route', (flow, drc, lvs)),
            ('docs/guide/own-layout.md', 'own-layout-check-fill', (drc, lvs)),
        )
        with TemporaryDirectory() as directory:
            stub = Path(directory) / 'python'
            stub.write_text('#!/bin/sh\nprintf "%s\\n" "$1"\nif [ "$1" = "$FAIL" ]; then exit 7; fi\n')
            stub.chmod(0o755)
            for page, label, commands in pages:
                script, = [body for name, body in BLOCK.findall((ROOT / page).read_text()) if name == label]
                for index, fail in enumerate((*commands, '')):
                    with self.subTest(recipe=label, fail=fail):
                        result = subprocess.run(
                            ['/bin/sh', '+e', '-c', script], cwd=directory, text=True,
                            env={'PATH': directory, 'FAIL': fail, 'PDK_ROOT': 'kit root', 'PDK': 'selected'},
                            capture_output=True, timeout=10,
                        )
                        self.assertEqual(result.returncode, 7 if fail else 0, result.stderr)
                        self.assertEqual(result.stdout.splitlines(), list(commands[:index + 1]))

    def test_documented_liberty_axes(self):
        guide = (ROOT / 'generators/digital/liberty/README.md').read_text()
        section = guide.split('\n## Measurement conventions\n')[1].split('\n## ')[0]
        record = json.loads((ROOT / 'liberty/record.json').read_bytes())['grid']
        for label, slews, loads in (
                (f"Published (`{record['name']}`)", record['slews_ps'], record['loads_ff']),
                ('Older preview (`--grid shipped`)', SHIPPED_GRID.slews_ps, SHIPPED_GRID.loads_ff)):
            with self.subTest(label=label):
                row, = [line for line in section.splitlines() if line.startswith(f'| {label} |')]
                _, slew, load = (cell.strip() for cell in row.strip('|').split('|'))
                for cell, unit, expected in ((slew, 'ps', slews), (load, 'fF', loads)):
                    numbers, actual_unit = cell.rsplit(' ', 1)
                    self.assertEqual(actual_unit, unit)
                    self.assertEqual([Decimal(n) for n in numbers.split(',')], [Decimal(str(n)) for n in expected])

    def test_guide_reports_and_signal_behavior(self):
        for page, section, passages in (
                ('docs/guide/digital-flow.md', 'Read the routed timing results',
                 ('look in `detailed-route.log` for `ROUTED_ANTENNA_VIOLATIONS 0`',
                  'Read `antennas.rpt` for violation details.')),
                ('generators/io/README.logic.md', 'Functional Verilog',
                 ('.A(drive_data)', '.OE(drive_enable)', '.Y(readback)',
                  'If both drivers release the wire, the functional model shows `z` on `PAD` and `z` on `Y`')),
                ('examples/digital/fracn/README.md', 'Serial registers',
                 ('Once the synchronized chip select is high, `serial_out` drives logic zero.',
                  'connect each return wire to a separate multiplexer input')),
                ('docs/guide/corners-and-monte-carlo.md', 'Sample local mismatch',
                 ('`m=2` gives two parallel copies of the transistor with independent mismatch draws',
                  '[mismatch model notes](../../models/mc/README.md)'))):
            with self.subTest(page=page, section=section):
                body = (ROOT / page).read_text().split(f'\n## {section}\n')[1].split('\n## ')[0]
                for passage in passages:
                    self.assertIn(passage, ' '.join(body.split()))


class ReleaseContractTests(unittest.TestCase):
    def test_routed_spef_unit_conversion_and_provenance(self):
        template = '''*SPEF "IEEE 1481-1998"
*DESIGN "controller"
*DESIGN_FLOW "ROUTED_LAYOUT_RC" "PIN_CAP NONE"
*DIVIDER /
*DELIMITER :
*BUS_DELIMITER [ ]
*C_UNIT 1 {cap_unit}
*R_UNIT 1 {res_unit}
*D_NET data {cap}
*CONN
*P din I
*CAP
1 din {cap}
*RES
1 din data:1 {res}
*END
'''
        for cap_unit, cap, res_unit, res in (('FF', '2', 'OHM', '5'), ('PF', '0.002', 'KOHM', '0.005')):
            with self.subTest(cap_unit=cap_unit, res_unit=res_unit):
                spef = template.format(cap_unit=cap_unit, cap=cap, res_unit=res_unit, res=res).encode()
                _, nets = routed_rc._spef(spef, 'typ', 'controller')
                self.assertEqual(nets['data'].total, 2)
                self.assertEqual(nets['data'].ground, {('din',): 2})
                self.assertEqual(nets['data'].resistors, {('data:1', 'din'): [5]})
                for old, bad, reason in ((b'PIN_CAP NONE', b'PIN_CAP INCLUDED', 'included pin capacitance'),
                                         (b'ROUTED_LAYOUT_RC', b'PLACEMENT_RC', 'placement-RC substitution')):
                    with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, reason):
                        routed_rc._spef(spef.replace(old, bad), 'typ', 'controller')

    def test_sram_release_binds_early_and_late_files(self):
        directory = ROOT / 'sram/liberty'
        pairs = read_release_pairs(directory, load_contract())
        conditions = {'ff': '1p10V_m40C', 'ss': '0p90V_125C', 'tt': '1p00V_27C'}
        self.assertEqual(set(pairs), set(conditions))
        for corner, tag in conditions.items():
            with self.subTest(corner=corner):
                self.assertEqual(pairs[corner], tuple(
                    directory / f'zpdk45_sram__{corner}_{tag}__{side}.lib' for side in ('min', 'max')))

    def test_dual_domain_io_liberty_interpolation(self):
        grid = ((20, 80), (10, 40))
        table = ((10, 70), (70, 130))
        for slew, load, expected in ((40, 20, 50), (23, 38.5, 70), (77, 11.5, 70)):
            with self.subTest(slew=slew, load=load):
                self.assertAlmostEqual(io_timing.interpolate(table, grid, slew, load), expected)
        for slew, load in ((20, 20), (40, 40), (19, 20), (40, 41)):
            with self.subTest(slew=slew, load=load), self.assertRaises(ValueError):
                io_timing.interpolate(table, grid, slew, load)

    def test_ramp_controller_timing_margins(self):
        metrics = dict(setup_slack_ns=0.1, hold_slack_ns=0.1, setup_tns_ns=0, hold_tns_ns=0,
                       sync_hold_slack_ns={'reset_sample->running': 0.1, 'cmp_sample->cmp_sync': 0.1},
                       slew_violations=0, capacitance_violations=0, min_period_ns=0.5,
                       min_pulse_width_violations=0)
        self.assertTrue(ramp_ctrl_sta.meets_requirements(metrics, 2.5))
        for key, value in (('setup_slack_ns', 0), ('hold_slack_ns', 0), ('min_period_ns', 2.5),
                           ('min_pulse_width_violations', 1),
                           ('sync_hold_slack_ns', {**metrics['sync_hold_slack_ns'], 'reset_sample->running': 0})):
            with self.subTest(metric=key):
                self.assertFalse(ramp_ctrl_sta.meets_requirements({**metrics, key: value}, 2.5))

    def test_die_capacity_and_slot_coverage(self):
        plan = die.reference_plan()
        floorplan = die.floorplan(plan)
        self.assertEqual(floorplan['capacity'], {'north': 8, 'south': 8, 'east': 7, 'west': 7})
        for side, slots in floorplan['slots'].items():
            with self.subTest(side=side):
                occupied = [i for row in slots for i in range(row['slot'], row['slot'] + row['span'])]
                self.assertEqual(occupied, list(range(floorplan['capacity'][side])))
        for dimensions, reason in (((1_200_001, 1_080_000), 'DIE_PITCH'), ((1_200_000, 960_000), 'PAD_CAPACITY')):
            with self.subTest(dimensions=dimensions), self.assertRaisesRegex(die.PreflightError, reason):
                die.floorplan(replace(plan, die_dbu=dimensions))

    def test_frozen_temperature_target_inputs(self):
        directory = ROOT / 'models/targets/v21_temp'
        entries = [line.split() for line in (directory / 'SHA256SUMS').read_text().splitlines()]
        self.assertCountEqual([name for _, name in entries],
                              [f'{p}fet_{family}.json' for p in 'np' for family in ('hvt', 'thkox')])
        for digest, name in entries:
            with self.subTest(device=name):
                spec = autofit.load_target_spec(directory / name, digest)
                self.assertEqual(spec['device'], Path(name).stem)
                self.assertEqual(spec['fit_temperatures_c'], (-40, -10, 27, 40, 70, 125))
                self.assertEqual(spec['holdout_temperatures_c'], (0, 60, 85, 100))
                with self.assertRaisesRegex(ValueError, 'target spec SHA-256 mismatch'):
                    autofit.load_target_spec(directory / name, '0' * 64)

    def test_warm_constraint_search_at_edges_and_with_stale_hints(self):
        for crossing, hint in ((-63.75, -100.5), (-0.5, 0), (12, -43), (63.75, 100.5)):
            with self.subTest(crossing=crossing, hint=hint):
                result = characterization.warm_bisect_constraint(
                    lambda offset: offset >= crossing, -64, 64, hint_ps=hint, audit_full=True)
                first_pass = math.ceil(crossing)
                self.assertEqual((result['fail_ps'], result['pass_ps']), (first_pass - 1, first_pass))

    def test_yield_interval_including_empty_and_full_success(self):
        for passed, expected in ((0, (0, 0.2775327998628892)), (5, (0.236593090512564, 0.763406909487436)),
                                 (10, (0.7224672001371107, 1))):
            with self.subTest(passed=passed):
                for actual, bound in zip(mc.wilson_95(passed, 10), expected, strict=True):
                    self.assertAlmostEqual(actual, bound, places=14)
        for passed, count in ((True, 1), (-1, 10), (11, 10), (0, 0)):
            with self.subTest(passed=passed, count=count), self.assertRaisesRegex(ValueError, 'invalid binomial'):
                mc.wilson_95(passed, count)

    def test_log_noise_integral_at_and_between_sample_frequencies(self):
        spectrum = [(1, 4), (10, 0.4), (100, 0.04)]
        for stop in (10, 30, 100):
            with self.subTest(stop=stop):
                self.assertAlmostEqual(noise._integrate_log_psd(spectrum, stop), 4 * math.log(stop))
        with self.assertRaises(ValueError):
            noise._integrate_log_psd(spectrum, 101)

    def test_bandgap_inclusive_limits(self):
        limits = dict(v_bg_27c=1.15, tc_ppm_per_c=60, peak_temperature_c=60, max_delta_v_be_relative_error=0.03)
        self.assertEqual(pnp.temperature_failures(limits), [])
        for field, outside, reason in (
                ('v_bg_27c', math.nextafter(1.15, 0), 'nominal_voltage'),
                ('tc_ppm_per_c', math.nextafter(60, math.inf), 'temperature_coefficient'),
                ('peak_temperature_c', None, 'zero_tc_peak'),
                ('max_delta_v_be_relative_error', math.nextafter(0.03, math.inf), 'delta_v_be')):
            with self.subTest(field=field):
                self.assertEqual(pnp.temperature_failures({**limits, field: outside}), [reason])
