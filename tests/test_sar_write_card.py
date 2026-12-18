# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Physical CDAC inventory, causal receipts and behavioral boundary controls."""

from contextlib import redirect_stdout
from dataclasses import replace
from fractions import Fraction
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from checks.evidence_schema import validate_receipt
from checks.mixed.counterfactual_f0 import shapley
from checks.mixed import sar_write_card
from checks.mixed.sar_write_card import (LIMITS, capture, control, diagnose, generate_receipts, periodic_step,
                                         predict, receipt, row_verified)
from examples.mixed.bundle_sar_write import fixture, replay
from generators.mixed.mom_cdac_array import BRIDGE_LENGTH, FAULTS, FINGERS, LENGTH, build, units
from generators.pcells.tapvia import Inputs as LayoutInputs
from generators.pex.layout_ports_multi import Extraction, parse_schematic
from models.passive.generate import Inputs
from tools import zpdk45_drc
from tools.strict_io import canonical_json

ROOT = Path(__file__).resolve().parents[1]
QUIET = dict.fromkeys(replay.MASKS, 0.)
DECK = f"""SPICE title{replay.BOOTSTRAP}
.subckt sar_control_logic a b c
Vchoose a b PULSE(0 1 1n 1n 1n 1n 4n)
.ends sar_control_logic
.end
"""


def observation(response, **steps):
    terms, _ = shapley(response)
    metrics = dict(predicted_32_code_step_v=-.001, measured_32_code_step_v=-.001,
                   decreasing_carry_count=31, carry_count=31, latch_min_input_overdrive_v=.23)
    return dict(response=response, metrics=metrics | steps | {f'{p}_v': val for p, val in terms.items()},
                latch=True, diagonal={}, ledger_sha256='0'*64)


class SarWriteTests(unittest.TestCase):
    def setUp(self):
        (ROOT/'build').mkdir(exist_ok=True)
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT/'build')))
        self.netlist = self.work/'input.cir'

    def replay_cli(self, *args):
        return subprocess.run([sys.executable, '-BE', replay.__file__, *args], cwd=self.work,
                              capture_output=True, text=True, timeout=10)

    def test_split_banks_and_bridge(self):
        inventory = list(units())
        self.assertEqual(len(inventory), 64)
        self.assertEqual(inventory.count(('fine', 'vss', LENGTH)), 1)
        self.assertEqual(inventory.count(('dac', 'fine', BRIDGE_LENGTH)), 1)
        for bit in range(10):
            bank = 'dac' if bit >= 5 else 'fine'
            self.assertEqual(inventory.count((bank, f'p{bit}', LENGTH)), 1 << (bit%5))
        _, gap = Inputs().mom_plan('metal1', 2)
        self.assertEqual(Fraction(BRIDGE_LENGTH-gap, LENGTH-gap), Fraction(32, 31))

    def test_layout_faults_change_drawn_inputs(self):
        from klayout import db

        def produce(fault):
            gds, cdl = (self.work/f'{fault}.{suffix}' for suffix in ('gds', 'cdl'))
            build(gds, cdl, fault=fault)
            layout = db.Layout()
            layout.read(str(gds))
            sam = parse_schematic(cdl.read_text())
            self.assertEqual(len([row for row in sam.reference['devices'] if row['device'] == 'cap_mom']), 64)
            self.assertEqual(layout.top_cell().name, sam.reference['circuit'])
            metal = LayoutInputs().layers['metal6']
            index = layout.find_layer(metal['gds_layer'], metal['purposes']['drawing'])
            metal6 = db.Region(layout.top_cell().begin_shapes_rec(index)).area()
            return {row['name']: row['terminals'] for row in sam.reference['devices']}, metal6

        good, nominal_area = produce(None)
        unguarded, _ = produce('guard_ring_removed')
        top, injected_area = produce('cdac_top_aggressor')
        self.assertEqual(good, top)
        self.assertGreater(injected_area, nominal_area)
        self.assertEqual(good['Xsample']['G'], 'gate')
        self.assertEqual(good['Xhigh9']['G'], 'hi9')
        self.assertEqual(good['Xlow9']['S'], 'kelvin')
        self.assertNotIn('Xguard', unguarded)
        self.assertEqual(produce('kelvin_return_shorted')[0]['Xlow9']['S'], 'wrret')
        self.assertEqual(produce('msb_plate_inverted')[0]['Xhigh9']['G'], 'lo9')
        self.assertEqual(produce('sampling_window_collision')[0]['Xsample']['G'], 'gate_late')

    def test_coupon_passes_klayout_drc(self):
        tech = zpdk45_drc.generate.load_tech(ROOT/'tech')
        app = zpdk45_drc.executable('klayout')
        for fault in (None, 'cdac_top_aggressor', 'kelvin_return_shorted'):
            with self.subTest(fault=fault), redirect_stdout(io.StringIO()) as printed:
                work = self.work/(fault or 'nominal')
                work.mkdir()
                gds, cdl, report = (work/f'sar.{suffix}' for suffix in ('gds', 'cdl', 'lyrdb'))
                build(gds, cdl, fault=fault)
                self.assertEqual(zpdk45_drc.run(gds, report, app), 0, printed.getvalue())
                counts, warnings = zpdk45_drc.report_counts(report, tech)
                self.assertEqual(counts.keys() - (warnings & {'PRJ.DENSITY.1'}), set())

    def test_boundary_command_refuses_unauthorized_elements(self):
        self.netlist.write_text(DECK)
        self.assertEqual(self.replay_cli('--check-netlist', self.netlist).returncode, 0)
        for line, boundary in (
            ('Sbad a b ctrl 0 sw', '.end'), ('Wbad a b Vm wmod', '.end'),
            ("Rsw a b r='v(c) > 0.5 ? 1 : 1e12'", '.end'),
            ("Cbad a b c='I (vsense)'", '.end'),
            ('Bbad a 0 v=1', '.ends sar_control_logic'),
            ('Bbad a 0 v=1', '.ends bootstrap_drive'),
        ):
            with self.subTest(line=line, boundary=boundary):
                self.netlist.write_text(DECK.replace(boundary+'\n', f'{line}\n{boundary}\n'))
                run = self.replay_cli('--check-netlist', self.netlist)
                self.assertEqual(run.returncode, 2, run.stderr)
                self.assertIn(line.split()[0].lower(), run.stdout)

    def test_boundary_cannot_be_spoofed_by_comment_or_indirection(self):
        for line in ('Sbad a b c 0 sw', 'b1 a 0 v=1', 'e1 a 0 b 0 1', 'g1 a 0 b 0 1',
                     *(f'{kind}1 a b 0 1' for kind in 'afhnt'), '.include bad.cir', '*#source bad.cir',
                     "Rsw a b r='time > 5n ? 1 : 1e12'",
                     ".func ctl() {v(c)}\nRsw a b r='ctl() > 0.5 ? 1 : 1e12'",
                     '.control\nsource bad.cir\n.endc'):
            with self.subTest(line=line), self.assertRaises(replay.BoundaryError):
                replay.check_boundaries(DECK.replace('.end\n', f'* .subckt bootstrap_drive\n{line}\n.end\n'))
        with self.assertRaises(replay.BoundaryError):
            replay.check_boundaries(DECK.replace('.end\n', '.subckt bootstrap_drive a b\n.ends\n.end\n'))

    def test_control_rejects_redirection_in_allowed_commands(self):
        for line in ('set < fixture.txt', 'print v(a) > result.txt'):
            with self.subTest(line=line), self.assertRaisesRegex(replay.BoundaryError,
                                                                 'unscanned simulator command'):
                replay.check_boundaries(DECK.replace('.end\n', f'.control\n{line}\n.endc\n.end\n'))

    def test_boundary_rejects_additional_top_level_element_prefixes(self):
        for card in ('K1 L1 L2 0.9', 'O1 a 0 b 0 line', 'P1 a 0 b 0 line',
                     'U1 a b 0 line', 'Y1 a 0 b 0 line'):
            for line in (card, card[0].lower() + card[1:]):
                with self.subTest(line=line), self.assertRaisesRegex(replay.BoundaryError,
                                                                     'outside a declared boundary'):
                    replay.check_boundaries(DECK.replace('.end\n', f'{line}\n.end\n'))

    def test_boundary_accepts_fixture_and_supported_top_level_cards(self):
        data = json.loads(fixture.CASE)
        caps = {(a, b): value for a, b, value in data['nominal']}
        circuit = replay.deck_from_fixture(data['cards'], caps)
        replay.check_boundaries(f'SPICE title\n{circuit}\n.end\n')

        cards = ('Rload a b 1k', 'C1 a 0 1p', 'L1 b 0 1n', 'M1 a b 0 0 nmos',
                 'V1 a 0 1', 'I1 b 0 1m', 'X1 a b 0 sar_control_logic')
        control = ('.control', 'set numdgt=17', 'op', 'print v(a)', 'quit', '.endc')
        replay.check_boundaries(DECK.replace('.end\n', '\n'.join((*cards, *control, '.end', ''))))

    def test_missing_ngspice_is_a_tool_failure(self):
        (self.work/'libs.tech').mkdir()
        (self.work/'libs.tech/ngspice').symlink_to(ROOT/'models/lib', target_is_directory=True)
        run = self.replay_cli('--pdk', self.work, '--ngspice', self.work/'missing-ngspice')
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertIn('missing-ngspice', run.stderr)
        self.assertNotIn('Traceback', run.stderr)

    def test_tied_faults_and_outer_receipt(self):
        different = QUIET | {'111': .001}
        fixtures = dict.fromkeys(FAULTS[:3], different)
        verdict, candidates, probe = diagnose(different, QUIET, fixtures)
        self.assertEqual((verdict, candidates), ('INCONCLUSIVE', list(FAULTS[:3])))
        self.assertEqual(probe['probe_id'], 'guard_return')
        self.assertEqual(probe['discriminates'], list(FAULTS[:2]))
        record = receipt(None, observation(different), QUIET, fixtures, {}, [control('one_omitted_parasitic', 1, 1)])
        self.assertIs(validate_receipt(record), record)
        self.assertEqual((record['limit_ids'], record['levers']), (LIMITS, list('PSW')))
        self.assertLessEqual({'bootstrap_drive', 'sar_control_logic'}, record['behavioral_boundaries'].keys())
        seal = record.pop('sha256')
        self.assertEqual(seal, sha256(canonical_json(record)).hexdigest())

    def test_unmatched_signature_does_not_name_known_faults(self):
        response = dict.fromkeys(replay.MASKS, .001)
        fixtures = dict.fromkeys(FAULTS, dict.fromkeys(replay.MASKS, .002))
        verdict, candidates, probe = diagnose(response, QUIET, fixtures)
        self.assertEqual((verdict, candidates, probe['probe_id']), ('INCONCLUSIVE', [], 'unmatched_signature'))
        record = receipt(None, observation(response), QUIET, fixtures, {}, [])
        self.assertEqual(record['indistinguishable_candidates'], ['unmatched'])
        self.assertTrue(set(FAULTS).isdisjoint(record['next_best_probe']['discriminates']))

    def test_static_shift_ranks_above_path_changes(self):
        for fault, quiet, package, wire in (('msb_plate_inverted', .391670, -.008152, .000030),
                                            ('sampling_window_collision', .004737, 0., -.000011)):
            with self.subTest(fault=fault):
                response = {mask: quiet+int(mask[0])*package+int(mask[2])*wire for mask in replay.MASKS}
                record = receipt(fault, observation(response), QUIET, {fault: response}, {}, [])
                self.assertEqual(record['verdict'], 'FAIL')
                self.assertEqual(record['levers'][0], 'quiet_000')

    def test_prediction_agreement_gates_receipt(self):
        for simulated, verdict in ((4., 'PASS'), (3.99, 'INCONCLUSIVE'), (-5., 'INCONCLUSIVE')):
            with self.subTest(simulated=simulated):
                data = observation(QUIET, predicted_32_code_step_v=5., measured_32_code_step_v=simulated)
                self.assertEqual(receipt(None, data, QUIET, {}, {}, [])['verdict'], verdict)

    def test_prediction_disagreement_preserves_failures(self):
        fault = FAULTS[0]
        changed = QUIET | {'111': .001}
        for case, response, latch, controls, verdict, candidates in (
            (fault, QUIET, True, [control('one_omitted_parasitic', 1, 0)], 'FAIL', []),
            (None, QUIET, False, [], 'FAIL', []),
            (fault, changed, True, [], 'FAIL', []),
            (None, QUIET, True, [], 'INCONCLUSIVE', ['step_prediction_disagreement']),
        ):
            with self.subTest(case=case, latch=latch, controls=controls):
                data = observation(response, measured_32_code_step_v=.001) | dict(latch=latch)
                record = receipt(case, data, QUIET, {fault: changed}, {}, controls)
                self.assertEqual((record['verdict'], record['indistinguishable_candidates']), (verdict, candidates))
                if verdict == 'FAIL':
                    self.assertIsNone(record['next_best_probe'])
                if controls:
                    self.assertFalse(row_verified(case, record))

    def test_charge_sharing_uses_fine_node_parasitics(self):
        gds, cdl = (self.work/name for name in ('array.gds', 'array.cdl'))
        build(gds, cdl)
        schematic = parse_schematic(cdl.read_text())
        without = Extraction('sar_cdac', schematic.pins, ('fine',), 'sub', tuple(schematic.reference['devices']), ())
        edge = ('a'*64, ('fine', 'sub'), 'substrate_area_capacitance', 3e-15)
        loaded = replace(without, edges=(edge,))
        fine, coarse = predict(without, [1, 32])
        fine_loaded, coarse_loaded = predict(loaded, [1, 32])
        self.assertGreater(fine, fine_loaded)
        self.assertGreater(coarse, coarse_loaded)
        self.assertLess(fine_loaded/coarse_loaded, fine/coarse)

        codes = [30, 31, 32, 33]
        data = observation(QUIET, predicted_32_code_step_v=periodic_step(predict(without, codes)),
                           measured_32_code_step_v=periodic_step(predict(loaded, codes)))
        record = receipt(None, data, QUIET, {}, {}, [])
        self.assertEqual(record['verdict'], 'INCONCLUSIVE')
        self.assertEqual(record['next_best_probe']['probe_id'], 'floating_node_capacitance')

    def test_checkout_free_fixture_is_canonical_and_within_budget(self):
        data = json.loads(fixture.CASE)
        self.assertEqual(replay.canonical(data), fixture.CASE)
        self.assertEqual(sha256(fixture.CASE.encode()).hexdigest(), fixture.DIGEST)
        files = Path(replay.__file__).parent
        self.assertLess(sum(path.stat().st_size for path in files.rglob('*')
                            if path.is_file() and '__pycache__' not in path.parts), 50000)
        self.assertEqual(data['reference_masks_v'].keys(), set(replay.MASKS))
        self.assertTrue(data['aggressor_delta'])

    def test_periodic_excess_removes_local_lsb_size(self):
        self.assertEqual(periodic_step([0, 1, 4, 5, 6, 8, 13, 15]), 2.5)

    def out_path(self, omitted):
        """Run the --out path with canned measurements; `omitted` maps a case to its omitted-edge count."""
        rows = {None: QUIET, **{fault: QUIET | {'111': .001*(i+1)} for i, fault in enumerate(FAULTS)}}
        measured = lambda tool, lib, trace, case: observation(rows[case]) | dict(missing=omitted.get(case, 1))
        out = self.work/'out'
        with (patch.object(sar_write_card, 'executable', return_value='ngspice'),
              patch.object(replay, 'libraries', return_value=('', {})),
              patch.object(replay, 'write_trace', return_value=()),
              patch.object(sar_write_card, 'capture', side_effect=lambda directory, case: (directory.mkdir(exist_ok=True), case)[1]),
              patch.object(sar_write_card, 'measure', side_effect=measured)):
            code = generate_receipts(out, matrix=True)
        return code, {case: json.loads((out/(case or 'nominal')/'receipt.json').read_text()) for case in rows}

    def test_out_path_credits_faults_only_when_controls_pass(self):
        code, records = self.out_path({})
        self.assertEqual(code, 0)
        self.assertTrue(all(row_verified(case, record) for case, record in records.items()))
        fault = FAULTS[0]
        # A failed control forces the fault receipt to FAIL, which must not be credited as coverage.
        code, records = self.out_path({fault: 0})
        self.assertEqual((records[fault]['verdict'], code), ('FAIL', 1))
        self.assertFalse(records[fault]['negative_controls'][0]['passed'])
        self.assertFalse(row_verified(fault, records[fault]))
        self.assertTrue(all(row_verified(case, record) for case, record in records.items() if case != fault))
        code, records = self.out_path({None: 0})
        self.assertEqual((code, row_verified(None, records[None])), (1, False))

    @unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'requires pinned ngspice 44.2 and KLayout')
    def test_live_extraction_and_spice_replay(self):
        result, ledger, missing, netlist, cards = capture(self.work/'live', None)
        aggressor_ledger = capture(self.work/'aggressor', 'cdac_top_aggressor')[1]
        self.assertEqual([ledger['sha256'], aggressor_ledger['sha256']], json.loads(fixture.CASE)['ledger_sha256'])
        (self.work/'libs.tech').mkdir()
        (self.work/'libs.tech/ngspice').symlink_to(ROOT/'models/lib', target_is_directory=True)
        with redirect_stdout(io.StringIO()) as printed:
            self.assertEqual(replay.replay_fixture(self.work, ngspice if os.getenv('TOOLS_PREFIX') and Path(ngspice := sar_write_card.executable('ngspice')).is_file() else 'ngspice'), 0)
        self.assertEqual([json.loads(line)['verdict'] for line in printed.getvalue().splitlines()], ['PASS', 'FAIL', 'PASS'])
        self.assertEqual((ledger['double_counted_edges'], ledger['missing_edges'], missing), (0, 0, 1))
        self.assertEqual(ledger['edge_count'], len(result.edges))
        self.assertTrue(netlist.startswith(cards[0]) and netlist.count('Cpex') >= len(result.edges))
        self.assertEqual([p for p in (self.work/'live').rglob('*') if p.suffix in ('.raw', '.csv', '.tr0')], [])
