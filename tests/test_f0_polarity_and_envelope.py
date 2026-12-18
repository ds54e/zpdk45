# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify F0 front-end and return paths and the bank envelope with pinned ngspice."""

from contextlib import redirect_stderr
from io import StringIO
from math import inf, nextafter
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
import unittest
from unittest.mock import patch

from checks.mixed import counterfactual_f0 as counterfactual, f0_extensions as extensions
from models.fit import assume
from tools import zpdk45_f0_die as die


class DeckOwnership(unittest.TestCase):
    def test_audits_both_isolation_states(self):
        for isolated in (True, False):
            with self.subTest(isolated=isolated):
                circuit = die.die_circuit(die.Experiment(), '111', isolated=isolated)
                report = die.LEDGER.audit(circuit, isolated=isolated)
                self.assertEqual(report['double_counted_edges'], 0)
                terms = {edge['element']: edge['nodes'] for edge in report['edges']}
                self.assertEqual(terms['Gpdn'], ['vdd', '0'])
                self.assertEqual(terms['Cwire_src'], ['bus', '0'])
                self.assertNotIn('Cload0', terms)
                self.assertEqual('Rguard' in terms, isolated)
                drive, = (line.split('V=')[1] for line in circuit.splitlines()
                          if line.startswith('Bsubdrive '))
                self.assertEqual(drive.split('+'),
                                 ['v(bus)', *(f'v(bus{lane})' for lane in range(1, 8)),
                                  *(f'v(xslice{lane}.blb)' for lane in range(4))])
                title, *lines = circuit.splitlines()
                indented = '\n'.join([title, *(' \t' + line for line in lines)])
                self.assertEqual(die.LEDGER.audit(indented, isolated=isolated), report)
                for bad, message in (
                    (circuit + '\nCduplicate 0 bus 8f', 'Double-counted parasitic edge'),
                    (circuit + '\n  Cduplicate 0 bus 8f', 'Double-counted parasitic edge'),
                    (circuit + '\n\tCduplicate 0 BUS 8f', 'Double-counted parasitic edge'),
                    (circuit + '\nCextra bus vdd 8f', 'Unowned parasitic stamp'),
                    (circuit + '\ncwire_src bus 0 8f', 'Double-counted parasitic stamp'),
                    (circuit.replace('Gpdn vdd 0', 'Gpdn avdd vdd'), 'changed parasitic stamp'),
                    (circuit.replace('Cwire_src bus 0 8f', ''), 'Missing or changed parasitic stamp'),
                ):
                    with self.assertRaisesRegex(ValueError, message):
                        die.LEDGER.audit(bad, isolated=isolated)
                with self.assertRaisesRegex(ValueError, 'parasitic stamp'):
                    die.LEDGER.audit(circuit, isolated=not isolated)


class LiveF0(unittest.TestCase):
    def setUp(self):
        die.BUILD.mkdir(mode=0o700, exist_ok=True)
        self.work = Path(self.enterContext(TemporaryDirectory(prefix='f0-test-', dir=die.BUILD)))

    def test_mask_isolation_signed_droop_and_bitline_current(self):
        f0 = counterfactual
        seed = 13
        with patch.object(f0, 'BUILD', self.work):
            records = f0.run_die('tt', seed, 'active')
        out = self.work/'receipt'
        f0.seal(out, records)
        self.assertEqual(f0.verify(out), records)
        receipt = records['causal_receipt.json']
        self.assertEqual(receipt['schema_version'], 2)
        self.assertEqual(records['ecf_and_limits.json']['configuration']['ngspice_version'], '44.2')
        diagonal = records['ecf_and_limits.json']['diagonal_invariance']
        self.assertLessEqual(diagonal['max_relative_conductance_delta'], 1e-9)
        for row in diagonal['masks'].values():
            self.assertAlmostEqual(row['self_conductance_s'], .0005, places=14)
        self.assertGreater(receipt['quiet_recovery_ratio'], 0)
        active = receipt['runs']['active']
        self.assertLess(active['shapley_v']['P'], 0)
        for schedule in receipt['runs'].values():
            self.assertEqual(schedule['conservation_residual_v'], 0)

        for fault, message in (
                (patch.dict(receipt, schema_version=1), 'schema_version'),
                (patch.dict(active, masks={k: v for k, v in active['masks'].items() if k != '001'}), 'eight masks'),
                (patch.dict(active['shapley_v'], P=1.), 'shapley_v'),
                (patch.dict(receipt, quiet_recovery_ratio=-1.), 'quiet_recovery_ratio'),
                (patch.dict(receipt['substrate_guard_control']['unguarded_shapley_v'], S=True), 'substrate_guard_control'),
                (patch.dict(diagonal, masks={k: v for k, v in diagonal['masks'].items() if k != '001'}),
                 'diagonal invariance')):
            with self.subTest(field=message), fault:
                for name, document in records.items():
                    (out/name).write_bytes(f0._canonical(document))
                (out/f0.SEAL).write_bytes(f0._canonical({name: f0._digest(d) for name, d in records.items()}))
                with self.assertRaisesRegex(ValueError, message):
                    f0.verify(out)

        bands = assume.load_profile(f0.F0_PROFILE, tech=f0.ROOT/'tech')
        _, points, _ = f0.write_deck(self.work, 'tt', seed, bands, masks=('111',))
        deck = self.work/'f0.cir'
        bitline_currents = '+'.join(f'i(v{stem}{bank})'
                                    for bank in range(f0.SRAM_BANKS) for stem in ('bl', 'blb'))
        access = 'from=17.94n to=18.14n'
        probes = '\n'.join((
            'setplot tran1',
            f'meas tran rail_change find v(pkgnom) at={f0.SAMPLE_NS["active"]}n',
            f'meas tran supply max i(vdig) {access}',
            f'meas tran ret_current max i(vret) {access}',
            f'let bl_demand=-({bitline_currents})',
            f'meas tran bitline max bl_demand {access}',
            'let balance=vecmax(abs(i(vdig)-i(vret)))',
            'let probe_scale=0',
            'setscale probe_scale',
            'wrdata supply.dat rail_change supply ret_current bitline balance',
        ))
        deck.write_text(deck.read_text().replace('\nquit\n', f'\n{probes}\nquit\n'), encoding='ascii')
        f0.guarded_spice_command([f0.executable('ngspice'), '-n', '-b', deck.name],
                                 self.work/'single-mask.log', timeout=60, cwd=self.work)
        # boot_vgs, victim111, factorial points, guard controls, held, cdac, out111, SRAM
        count = 1 + 1 + len(points) + len(f0.MASKS) + 2 + 1 + f0.SRAM_BANKS
        single = f0.read_vector(self.work, 'active', count)[-1-f0.SRAM_BANKS]
        self.assertAlmostEqual(active['comparator_output_v']['111'], single, delta=0.1e-3)
        rail_change, supply, returned, bitline, balance = f0.read_vector(self.work, 'supply', 5)
        self.assertLess(rail_change, 0)
        self.assertGreater(bitline, .02)
        self.assertGreater(supply, bitline)
        self.assertAlmostEqual(supply, returned, delta=1e-9)
        self.assertLess(balance, 1e-9)
        cap, conductance = f0.read_vector(self.work, 'ac', 2)
        self.assertAlmostEqual(cap, diagonal['masks']['111']['self_cap_f'], places=24)
        self.assertAlmostEqual(conductance, .0005, places=14)

    def test_quiet_schedule_recovers_after_package_settling(self):
        f0 = counterfactual
        out = self.work/'receipt'
        self.assertEqual(f0.TRACK_NS, {'active': 16.25, 'quiet_schedule': 12.25})
        with patch.object(f0, 'BUILD', self.work):
            status = f0.main(['run', '--corner', 'tt', '--seed', '0',
                              '--aggressor', 'quiet_schedule', '--out', str(out)])
        self.assertEqual(status, 0)
        receipt = f0.verify(out)['causal_receipt.json']
        self.assertEqual(receipt['sample_time_ns'], {'active': 18.02, 'quiet_schedule': 14.02})
        self.assertGreater(receipt['quiet_recovery_ratio'], 0)

    def test_early_quiet_schedule_refuses_publication(self):
        f0 = counterfactual
        out = self.work/'receipt'
        with (patch.object(f0, 'BUILD', self.work),
              patch.object(f0, 'SAMPLE_NS', dict(f0.SAMPLE_NS, quiet_schedule=8.02)),
              patch.object(f0, 'TRACK_NS', dict(f0.TRACK_NS, quiet_schedule=6.25)),
              redirect_stderr(StringIO()) as stderr):
            status = f0.main(['run', '--corner', 'tt', '--seed', '0',
                              '--aggressor', 'quiet_schedule', '--out', str(out)])
        self.assertEqual(status, 2)
        self.assertIn('Quiet scheduling did not recover any input-referred disturbance',
                      stderr.getvalue())
        self.assertFalse(out.exists())

    def test_conductance_mismatch_refuses_publication(self):
        f0 = counterfactual
        victim = f0.victim

        def extra_shunt(tag, *args):
            stamps = victim(tag, *args)
            if tag == '000':
                stamps.append('Rextra victim000 0 2k')
            return stamps

        out = self.work/'receipt'
        with (patch.object(f0, 'BUILD', self.work), patch.object(f0, 'victim', extra_shunt),
              redirect_stderr(StringIO()) as stderr):
            status = f0.main(['run', '--corner', 'tt', '--seed', '13',
                              '--aggressor', 'active', '--out', str(out)])
        self.assertEqual(status, 2)
        self.assertIn('Mask diagonal invariance failed', stderr.getvalue())
        self.assertFalse(out.exists())
        run, = (self.work/'counterfactual-f0').iterdir()
        dc = f0.read_vector(run, 'dc', len(f0.MASKS) + 2)
        ac = f0.read_vector(run, 'ac', 2 * len(f0.MASKS))
        self.assertEqual(set(dc[:len(f0.MASKS)]), {0.0})
        self.assertEqual(len(set(ac[:len(f0.MASKS)])), 1)
        self.assertAlmostEqual(ac[len(f0.MASKS)], .001, places=14)
        self.assertAlmostEqual(ac[-1], .0005, places=14)

    def test_kelvin_bridge_and_high_return_resistance(self):
        circuit = extensions.deck()
        self.assertIn('Rbridge ret noisy_ret {rbridge}', circuit)
        self.assertIn('rret=6', circuit)
        self.assertEqual(extensions.FAULTS['kelvin_return_shorted'], {'rbridge': .05})
        self.assertEqual(extensions.FAULTS['high_return_resistance'], {'rret': 12})
        report = extensions.challenges(self.work)
        self.assertEqual(report['ngspice_version'], '44.2')
        nominal = report['nominal']
        kelvin = report['faults']['kelvin_return_shorted']
        high_return = report['faults']['high_return_resistance']
        self.assertEqual(nominal['masks']['111']['code'], 22)
        self.assertEqual(kelvin['masks']['111']['code'], 22)
        self.assertGreaterEqual(kelvin['phi_ratios']['P'], 1.5)
        self.assertGreater(kelvin['phi_ratios']['P'], high_return['phi_ratios']['P'])
        self.assertEqual(extensions.detect_fault('kelvin_return_shorted', nominal, kelvin),
                         {'phi_ratios': kelvin['phi_ratios']})
        with self.assertRaisesRegex(AssertionError, 'insufficient selective P growth'):
            extensions.detect_fault('kelvin_return_shorted', nominal, high_return)

    def test_msb_margin_matches_held_bit_at_closure(self):
        self.assertAlmostEqual(extensions.MSB_SAMPLE_NS, 91.904)
        with patch.object(extensions, 'VIN', .738515):
            report = extensions.challenges(self.work)
        row = report['nominal']['masks']['011']
        self.assertEqual(row['code'], 31)
        self.assertLess(row['msb_margin_lsb'], 0)
        self.assertEqual(row['msb_margin_lsb'] > 0, bool(row['code'] & 32))

    def test_sar_carry_uses_binary_feedback(self):
        model = 'zpdk45.lib'
        (self.work/model).write_bytes((extensions.ROOT/'models/lib'/model).read_bytes())
        deck = self.work/'challenge.cir'
        outputs = [self.work/name for name in ('dc.dat', 'ac.dat', 'transient.dat')]
        codes = []
        with patch.object(extensions, 'FAULTS', {}):
            for vin in (.73850, .73870, .73872, .73900):
                with patch.object(extensions, 'VIN', vin):
                    deck.write_text(extensions.deck(), encoding='ascii')
                counterfactual.guarded_spice_command(
                    [extensions.executable('ngspice'), '-n', '-b', deck.name],
                    self.work/'ngspice.log', cwd=self.work, timeout=60, fresh=outputs)
                codes.append(extensions.read_metrics(self.work)['nominal'][0]['code'])
        self.assertEqual(codes, [31, 31, 32, 32])

    def test_bank_terminal_envelope_substrate_scaling_and_sample_ac(self):
        magnitudes = []
        for banks in (1, 8, 16):
            with self.subTest(banks=banks):
                experiment = die.Experiment(banks=banks)
                spice = die.Spice(self.work, monotonic() + 60)
                records = die.simulate(experiment, spice)
                causal, _, _, ledger = (records[name] for name in die.ARTIFACTS)
                envelope = causal['core_terminal_peaks_v']
                self.assertEqual(causal['simulator']['ngspice_version'], '44.2')
                self.assertEqual(envelope['banks'], banks)
                self.assertEqual(envelope['limit_v'], 1.1)
                self.assertEqual(len(envelope['second_pmos_vgs_v']), banks)
                peak = max(envelope['second_pmos_vgs_v'])
                self.assertEqual(envelope['max_vgs_v'], peak)
                self.assertEqual(envelope['within_core_envelope'], banks == 1)
                self.assertEqual(peak <= 1.1, banks == 1)
                self.assertEqual(ledger['double_counted_edges'], 0)
                self.assertEqual(ledger['unguarded_edges'],
                                 [edge for edge in ledger['edges'] if edge['element'] != 'Rguard'])
                magnitudes.append(abs(causal['shapley_lsb']['S']))

                case = causal['active']['111']
                circuit = die.die_circuit(experiment, '111')
                die.validate_case(case, circuit)
                changed = dict(case, core_terminal_peaks_v=dict(
                    envelope, within_core_envelope=not envelope['within_core_envelope']))
                with self.assertRaisesRegex(ValueError, 'Invalid core terminal envelope'):
                    die.validate_case(changed, circuit)
                diagonal = case['diagonal_f']
                upper = diagonal['sample_f'] + die.SAMPLE_MOS_CAP_LIMIT_F
                at_limit = dict(case, diagonal_f=dict(diagonal, sample_ac_f=upper))
                die.validate_case(at_limit, circuit)
                for bad in (-1, 0, diagonal['sample_f'], nextafter(upper, inf), 999.0, inf):
                    changed = dict(case, diagonal_f=dict(diagonal, sample_ac_f=bad))
                    with self.assertRaisesRegex(ValueError, 'sample_ac_f|Invalid numbers'):
                        die.validate_case(changed, circuit)

        one, eight, sixteen = magnitudes
        self.assertGreater(eight, 1.5 * one)
        self.assertGreater(sixteen, 1.3 * eight)
