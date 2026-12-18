# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Negative controls for released kit contents and extracted circuits."""
from dataclasses import replace
import gzip
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

from checks.kit.inventory import check as inventory
from checks.mixed.execution import InvocationTimeout, _Invocation, run_process, timed_command
from checks.pex.io import fixtures, oracle, simulation
from checks.pex.layout_rc import check as layout_rc
from checks.pex.post_sim import check as post_sim
from examples.repro_bundles.pex_coupling_drop import verify as coupling_bundle
from examples.repro_bundles.sta_false_optimism_guard import verify as timing_bundle
from generators.klayout import pdk, release
from generators.klayout.manifest import executable
from generators.pex import generate, thkox


ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT/'build'


class PexProjection(unittest.TestCase):
    def test_native_import_and_earlier_pex_source_bytes(self):
        native = Path('checks/pex/native.py')
        layout = Path('checks/pex/layout_rc/check.py')
        io = Path('checks/pex/io/simulation.py')
        # Pin the last pre-6.0 writer and IO sources.
        shipped = {
            native: 'e5a25d608064cb1f9d5b2e9a5506c74693e5be0c64c8b1f5779896f51b682ffd',
            io: '8e833eabe05374409a3f78837dc28a95bcd5dbd9838f37698bfbdda68a59d693',
        }
        probe = """
import sys
from pathlib import Path
sys.path.append(sys.argv[1])
from checks.pex.layout_rc import check
from checks.pex import native
assert Path(native.__file__).resolve() == Path.cwd()/'checks/pex/native.py', native.__file__
assert Path(check.__file__).resolve() == Path.cwd()/'checks/pex/layout_rc/check.py', check.__file__
if sys.argv[2] == '6.0':
    assert native.native_port_measurement is check.native_port_measurement
else:
    assert not hasattr(native, 'native_port_measurement')
    assert not hasattr(check, 'native_port_measurement')
"""
        BUILD.mkdir(exist_ok=True)
        work = Path(self.enterContext(tempfile.TemporaryDirectory(dir=BUILD)))
        for selected in ((4, 0), (4, 5), (5, 0), (5, 5), (6, 0)):
            version = '.'.join(map(str, selected))
            with self.subTest(version=version):
                projected = work/version
                for source in (native, layout, io):
                    target = projected/source
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes((ROOT/source).read_bytes())
                generate.project_checks(projected, selected=selected)
                result = subprocess.run([sys.executable, '-E', '-B', '-c', probe, str(ROOT), version],
                                        cwd=projected, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                if selected < (6, 0):
                    layout_digest = ('f6cfacc1d23bd944e0dcb2e929ec54117be2a5acb5223284c42acac28740b46e'
                                     if selected < (5, 5) else
                                     'dbc92d3705afdb7368a54d2b127b9260cd503d1ab3f50d6706882bd8c9980b80')
                    self.assertEqual(sha256((projected/layout).read_bytes()).hexdigest(), layout_digest)
                else:
                    self.assertEqual((projected/layout).read_bytes(), (ROOT/layout).read_bytes())
                for path, digest in shipped.items():
                    if selected < (6, 0):
                        self.assertEqual(sha256((projected/path).read_bytes()).hexdigest(), digest, path)
                    else:
                        self.assertEqual((projected/path).read_bytes(), (ROOT/path).read_bytes(), path)


class InstalledKit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        BUILD.mkdir(exist_ok=True)
        cls.work = Path(cls.enterClassContext(tempfile.TemporaryDirectory(dir=BUILD)))
        cls.kit = pdk.build(cls.work/'kit')
        cls.selected = release.kit_version()
        cls.expected = inventory.expected_files(cls.selected)

    def test_reference_digests_and_corrupt_payloads(self):
        files, faults = inventory.inspect(self.kit, self.selected, expected=self.expected)
        self.assertEqual(faults, [])
        self.assertEqual(set(files), self.expected.keys())
        gds = next(name for name in files if name.endswith('.gds'))
        archive = 'libs.tech/pex/qualification.json.gz'
        passive = 'libs.tech/ngspice/zpdk45_passive.lib'
        blanked = ('libs.tech/klayout/drc/zpdk45.drc', 'libs.tech/klayout/lvs/zpdk45.lvs',
                   'libs.tech/ngspice/zpdk45.lib')
        damaged = {name: b'' for name in blanked}
        damaged.update({gds: bytes(64), archive: gzip.compress(b'CORRUPTED NOT JSON {{{')})
        originals = {name: (self.kit/name).read_bytes() for name in (*damaged, passive)}

        try:
            for name, payload in damaged.items():
                (self.kit/name).write_bytes(payload)
            (self.kit/passive).unlink()
            (self.kit/passive).symlink_to('../../LICENSE')
            _, faults = inventory.inspect(self.kit, self.selected, expected=self.expected)
            for name in damaged:
                with self.subTest(path=name):
                    self.assertIn(f'{name}: installed SHA-256 differs from reference build', faults)
            self.assertTrue(any(fault.startswith(f'{gds}: Invalid GDS') for fault in faults), faults)
            self.assertTrue(any(fault.startswith(f'{archive}: Expecting value') for fault in faults), faults)
            self.assertIn(f'{passive}: invalid installed link', faults)

            # A path-only legacy caller still rejects malformed gzip.
            (self.kit/archive).write_bytes(b'bad gzip')
            _, faults = inventory.inspect(self.kit, self.selected, expected=set(self.expected))
            self.assertTrue(any(fault.startswith(f'{archive}: Not a gzipped file') for fault in faults), faults)
        finally:
            (self.kit/passive).unlink()
            for name, payload in originals.items():
                (self.kit/name).write_bytes(payload)

    def test_routed_pad_preserves_both_clamps_and_multiple_mos(self):
        work = self.work/'routed'
        work.mkdir()
        result = simulation.routed_pad(work, self.kit, work/'sections')
        self.assertIn('dio_np', result['devices'].values())
        self.assertIn('dio_pn', result['devices'].values())
        self.assertGreater(sum('fet_' in device for device in result['devices'].values()), 1)
        self.assertGreater(result['resistors'], 0)
        self.assertGreater(result['capacitors'], 0)

    def test_conducting_drain_and_source_access(self):
        work = self.work/'conducting'
        work.mkdir()
        case = fixtures.fixtures(work, self.kit)[20]
        schematic = thkox.read_reference(case.schematic.read_text(), 'TOP', self.kit)
        geometry = simulation.geometry_from_masks(case.gds, self.kit, schematic)
        deck, _ = io_decks(schematic, self.kit)
        binary = executable('ngspice')
        point = simulation.conducting_point(binary, work, deck, schematic, self.kit, geometry)
        self.assertEqual(point['units'].keys(), {'XN', 'XP'})
        for name, unit in point['units'].items():
            sign = {'XN': 1, 'XP': -1}[name]
            self.assertGreaterEqual(sign * unit['drain_current_A'], 1e-6)
            for term in ('D', 'S'):
                with self.subTest(device=name, terminal=term):
                    failed = series_fault(deck, schematic, self.kit, name, term)
                    with self.assertRaisesRegex(ValueError, rf'{name} local D/G/S/B voltage'):
                        simulation.conducting_point(binary, work, failed, schematic, self.kit, geometry)


class ReproBundleOracles(unittest.TestCase):
    def copy_bundle(self, source, deck_name):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))/'bundle'
        shutil.copytree(source, work)
        netlist, case_file = work/deck_name, work/'case.json'
        original, case = netlist.read_text(), json.loads(case_file.read_text())

        def verify(deck):
            netlist.write_text(deck)
            case['digests'][netlist.name] = sha256(netlist.read_bytes()).hexdigest()
            case_file.write_text(json.dumps(case))
            return subprocess.run([sys.executable, '-I', '-S', '-B', work/'verify.py'], cwd=work,
                                  capture_output=True, text=True, timeout=10)

        return original, verify

    def test_sta_ground_capacitor_terminal_order_preserves_verdicts(self):
        original, verify = self.copy_bundle(timing_bundle.HERE, 'path.spice')
        cap = 'C5 n5 0 11.4f'
        self.assertIn(cap, original)

        def verify_netlist(deck, code=0):
            run = verify(deck)
            self.assertEqual(run.returncode, code, run.stdout + run.stderr)
            if code == 2:
                self.assertIn('refused: SPICE continuation lines are unsupported', run.stderr)
            return run.stdout

        clean = verify_netlist(original)
        for verdict in ('baseline: PASS', 'wire_r_1p3x: FAIL', 'repair_r_1p3x: PASS'):
            self.assertIn(verdict, clean)
        for label, deck in (
            ('reversed terminals', original.replace(cap, 'C5 0 n5 11.4f')),
            ('mixed capacitor node case', original.replace(cap, 'C5 0 N5 11.4f')),
            ('mixed resistor node case', original.replace('n4 n5 400', 'N4 N5 400').replace('Rdrv ', 'RDRV ')),
        ):
            with self.subTest(label=label):
                self.assertNotEqual(deck, original)
                self.assertEqual(verify_netlist(deck), clean)
                for scale in (1, 1.3):
                    self.assertEqual(timing_bundle.spice_arrival(deck, scale),
                                     timing_bundle.spice_arrival(original, scale))
        extra = original.replace(cap, f'{cap}\nCextra 0 n5 11.4f')
        mixed = extra.replace('Cextra 0 n5', 'Cextra 0 N5')
        failed = verify_netlist(extra, 1)
        self.assertIn('baseline: FAIL', failed)
        self.assertEqual(verify_netlist(mixed, 1), failed)
        for scale in (1, 1.3):
            self.assertEqual(timing_bundle.spice_arrival(mixed, scale), timing_bundle.spice_arrival(extra, scale))
        for card in ('C5 0 0 11.4f', 'C5 n5 n4 11.4f', 'C5 n5 0'):
            with self.subTest(card=card), self.assertRaises(timing_bundle.Refused):
                timing_bundle.spice_arrival(original.replace(cap, card), 1)
        verify_netlist(original.replace(cap, 'C5 0 N5 11.4f\n+ m=2'), 2)

    def test_sta_refuses_extra_resistor_and_capacitor_fields(self):
        original, verify = self.copy_bundle(timing_bundle.HERE, 'path.spice')
        driver, cap = 'Rdrv in n0 800', 'C5 n5 0 11.4f'
        self.assertIn(driver, original)
        self.assertIn(cap, original)
        for card, suffix, diagnostic in (
            (driver, ' m=0.5', 'a SPICE resistor needs two nodes and a value'),
            (driver, '\n+ m=0.5', 'SPICE continuation lines are unsupported'),
            (cap, ' m=0.5', 'a SPICE capacitor needs two nodes and a value'),
        ):
            with self.subTest(card=card, suffix=suffix):
                run = verify(original.replace(card, card + suffix))
                self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
                self.assertIn(f'refused: {diagnostic}', run.stderr)

        run = verify(original.replace(driver, 'Rdrv in n0 1600'))
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn('baseline: FAIL', run.stdout)

        clean = verify(original)
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
        for comment in (' ; note', ' // note', ' $ note'):
            with self.subTest(comment=comment):
                run = verify(original.replace(driver, driver + comment).replace(cap, cap + comment))
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertEqual(run.stdout, clean.stdout)

    def test_sta_refuses_unsupported_spice_cards(self):
        original, verify = self.copy_bundle(timing_bundle.HERE, 'path.spice')
        cap = 'C5 n5 0 11.4f'
        for deck, diagnostic in (
            (original.replace(cap, f'.if (0)\n{cap}\n.endif'), 'unsupported SPICE directive .if'),
            (original.replace(cap, f'.OPTIONS gmin=1\n{cap}'), 'unsupported SPICE directive .options'),
            (original.replace(cap, f'.end\n{cap}'), 'SPICE card after .end'),
            (original.replace(cap, f'{cap}\n*#alter C5=22.8f'),
             'executable ngspice *# command lines are unsupported'),
            (original.replace(cap, f'{cap}\n  *#alter C5=22.8f'),
             'executable ngspice *# command lines are unsupported'),
            (original.replace(' n4 ', ' GND '), 'reserved SPICE ground alias gnd'),
            (original.replace('Vin in 0', 'Vin in GND'), 'reserved SPICE ground alias gnd'),
            (original.replace(cap, 'c4 n5 0 11.4f'), 'duplicate SPICE device name c4'),
            (original.replace('Rdrv ', 'Vextra other 0 PULSE(0 1 40p 1p 1p 5n 10n)\nRdrv '),
             'the ladder needs a single voltage source'),
        ):
            with self.subTest(diagnostic=diagnostic):
                self.assertNotEqual(deck, original)
                run = verify(deck)
                self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
                self.assertIn(f'refused: {diagnostic}', run.stderr)

        run = verify(original.replace(cap, f'{cap}\n* alter C5=22.8f'))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_sta_ladder_requires_distinct_nodes(self):
        original, verify = self.copy_bundle(timing_bundle.HERE, 'path.spice')
        clean = verify(original)
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
        for node, code in (('n4', 2), ('n5', 2), ('drive', 0)):
            with self.subTest(node=node):
                deck = original.replace('Vin in 0', f'Vin {node} 0').replace('Rdrv in n0', f'Rdrv {node} n0')
                self.assertNotEqual(deck, original)
                run = verify(deck)
                self.assertEqual(run.returncode, code, run.stdout + run.stderr)
                if code == 2:
                    self.assertIn('refused: ', run.stderr)
                else:
                    self.assertEqual(run.stdout, clean.stdout)

    def test_sta_refuses_invalid_or_unmodeled_ladder_nodes(self):
        original, verify = self.copy_bundle(timing_bundle.HERE, 'path.spice')
        cap = 'C5 n5 0 11.4f'
        for deck, diagnostic in (
            (original.replace('Vin in 0', 'Vin n4, 0').replace('Rdrv in n0', 'Rdrv n4, n0'),
             'invalid SPICE node name on vin'),
            (original.replace('Vin in 0', 'Vin (n4) 0').replace('Rdrv in n0', 'Rdrv (n4) n0'),
             'invalid SPICE node name on vin'),
            (original.replace('Rdrv in n0', 'Rdrv in n0,'), 'invalid SPICE node name on rdrv'),
            (original.replace(cap, f'{cap}\nCextra n5, 0 11.4f'), 'invalid SPICE node name on cextra'),
            (original.replace(cap, f'{cap}\nCextra (n5) 0 11.4f'), 'invalid SPICE node name on cextra'),
            (original.replace(cap, f'{cap}\nCextra stray_node 0 11.4f'),
             'SPICE capacitor node stray_node is outside the ladder'),
            (original.replace(cap, f'{cap}\nCextra 0 stray_node 11.4f'),
             'SPICE capacitor node stray_node is outside the ladder'),
        ):
            with self.subTest(diagnostic=diagnostic):
                self.assertNotEqual(deck, original)
                run = verify(deck)
                self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
                self.assertIn(f'refused: {diagnostic}', run.stderr)

    def test_sta_measures_the_final_ladder_node(self):
        original, verify = self.copy_bundle(timing_bundle.HERE, 'path.spice')
        self.assertIn('Rdrv in n0 800', original)
        self.assertIn('C5 n5 0 11.4f', original)
        self.assertIn('v(n5)=0.5', original)
        swapped = original.replace(' n0 ', ' swap ').replace(' n5 ', ' n0 ').replace(' swap ', ' n5 ')
        run = verify(swapped)
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn('refused: the SPICE .meas must target the final ladder node', run.stderr)

        renamed = verify(swapped.replace('v(n5)=0.5', 'v(n0)=0.5'))
        self.assertEqual(renamed.returncode, 0, renamed.stdout + renamed.stderr)
        clean = verify(original)
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
        self.assertEqual(renamed.stdout, clean.stdout)

    def test_sta_requires_one_half_supply_first_rise_measurement(self):
        original, verify = self.copy_bundle(timing_bundle.HERE, 'path.spice')
        meas = '.meas tran arrival when v(n5)=0.5 rise=1'
        self.assertIn(meas, original)
        clean = verify(original)
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
        run = verify(original.replace(meas, '.MEAS TRAN edge_1 WHEN V(N5) = 5e-1 RISE = 1 ; note'))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(run.stdout, clean.stdout)
        for replacement in (
            '', f'{meas}\n{meas}', meas.replace('=0.5', '=0.7'), meas.replace('=0.5', '=0.5v'),
            meas.replace('=0.5', '=NaN'), meas.replace('=0.5', '=1e999'),
            meas.replace('rise=1', 'rise=2'), meas.replace('rise=1', 'fall=1'),
            meas.replace('rise=1', 'cross=1'), meas.replace('v(n5)', 'v(n5,n0)'),
            meas.replace('v(n5)', 'v(n5,)'), meas.replace('tran', 'ac'),
            *(f'{meas} {clause}' for clause in ('td=10p', 'from=0', 'to=300p')),
        ):
            with self.subTest(replacement=replacement):
                run = verify(original.replace(meas, replacement))
                self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
                self.assertIn('refused: ', run.stderr)

    def test_sta_requires_a_unit_step_stimulus(self):
        original, verify = self.copy_bundle(timing_bundle.HERE, 'path.spice')
        args = '0 1 40p 0.001p 0.001p 5n 10n'
        self.assertIn(args, original)
        # ngspice uses the transient step for a zero rise time.
        self.assertIn('.tran 0.01p 600p', original)
        coarse_step = original.replace('.tran 0.01p 600p', '.tran 50p 600p')
        for pulse in ('0 1 40p 0 0.001p 5n 10n', '0 1 40p 50p 0.001p 5n 10n',
                      '0 1 40p 20p 0.001p 5n 10n',
                      '0.1 1 40p 1p 1p 5n 10n', '0 2 40p 1p 1p 5n 10n',
                      '0 1 -40p 1p 1p 5n 10n', '0 1 40p -1p 1p 5n 10n',
                      '0 1 40p 1p -1p 5n 10n', '0 1 40p 1p 1p 50p 10n',
                      '0 1 40p 1p 1p 5n 100p', '0 1 40p 1p 1p 5n 1e309',
                      '0 1 40p 1p 1p 5n'):
            with self.subTest(pulse=pulse):
                run = verify(coarse_step.replace(args, pulse))
                self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
                self.assertIn('refused: ', run.stderr)

        clean = verify(original)
        limit = verify(original.replace(args, '0 1 40p 1p 1p 5n 10n'))
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
        self.assertEqual(limit.returncode, 0, limit.stdout + limit.stderr)
        self.assertEqual(limit.stdout, clean.stdout)

    def test_sta_requires_one_valid_transient_card(self):
        original, verify = self.copy_bundle(timing_bundle.HERE, 'path.spice')
        tran = '.tran 0.01p 600p'
        self.assertIn(tran, original)
        clean = verify(original)
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
        for replacement in ('.tran 1p 10.6n 0', '.TRAN 1e-12 0.0106u 40p 2p ; note',
                            f'{tran} 0 1p', f'{tran} 0 2p'):
            with self.subTest(replacement=replacement):
                run = verify(original.replace(tran, replacement))
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertEqual(run.stdout, clean.stdout)
        for verdict in ('baseline: PASS', 'wire_r_1p3x: FAIL', 'repair_r_1p3x: PASS'):
            self.assertIn(verdict, clean.stdout)
        for replacement in (
            '', f'{tran}\n{tran.upper()}', '.tran 1p', f'{tran} uic', f'{tran} 0 1p UIC',
            f'{tran} 0 1p 2p', '.tran 1p junk', '.tran NaN 600p', '.tran 1p 1e999',
            '.tran 1p 600p 0 1e308k', '.tran 0 600p', '.tran -1p 600p',
            '.tran 1p 0', '.tran 1p -600p', '.tran 1p 600p -1p', '.tran 1p 600p 600p',
            '.tran 1p 600p 0 0', '.tran 1p 600p 0 -1p', '.tran 1p 0.5p', '.tran 50p 600p',
            f'{tran} 0 50p', f'{tran} 0 100p',
        ):
            with self.subTest(replacement=replacement):
                run = verify(original.replace(tran, replacement))
                self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
                self.assertIn('refused: ', run.stderr)

    def test_sta_transient_window_contains_each_arrival(self):
        original, verify = self.copy_bundle(timing_bundle.HERE, 'path.spice')
        tran = '.tran 0.01p 600p'
        self.assertIn(tran, original)
        short_window = original.replace(tran, '.tran 0.01p 115p')
        self.assertEqual(timing_bundle.spice_arrival(short_window, 1.0),
                         timing_bundle.spice_arrival(original, 1.0))
        control_arrival_s = timing_bundle.spice_arrival(original, 1.3) * 1e-12
        for replacement, diagnostic in (
            ('.tran 1p 10.6n 10n', 'must include the SPICE PULSE start'),
            ('.tran 0.01p 40p', 'must include the SPICE PULSE start'),
            ('.tran 0.01p 80p', 'must include the first half-supply crossing'),
            ('.tran 0.01p 115p', 'must include the first half-supply crossing'),
            (f'.tran 0.01p {control_arrival_s}', 'must include the first half-supply crossing'),
        ):
            with self.subTest(replacement=replacement):
                run = verify(original.replace(tran, replacement))
                self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
                self.assertIn('refused: the .tran recording window ' + diagnostic, run.stderr)

    def test_sta_transient_window_reserves_the_pulse_rise_margin(self):
        original, verify = self.copy_bundle(timing_bundle.HERE, 'path.spice')
        pulse, tran = 'PULSE(0 1 40p 0.001p 0.001p 5n 10n)', '.tran 0.01p 600p'
        self.assertIn(pulse, original)
        self.assertIn(tran, original)
        clean = verify(original)
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
        for rise, stop, code in (('0.001p', '121p', 0), ('1p', '121p', 2), ('1p', '122p', 0)):
            with self.subTest(rise=rise, stop=stop):
                deck = original.replace(pulse, f'PULSE(0 1 40p {rise} 0.001p 5n 10n)')
                run = verify(deck.replace(tran, f'.tran 0.01p {stop}'))
                self.assertEqual(run.returncode, code, run.stdout + run.stderr)
                if code == 2:
                    self.assertIn('baseline: PASS', run.stdout)
                    self.assertIn('refused: the .tran recording window must include the first half-supply crossing',
                                  run.stderr)
                else:
                    self.assertEqual(run.stdout, clean.stdout)

    def test_bundle_decks_require_a_comment_title(self):
        for source, name, cap in ((timing_bundle.HERE, 'path.spice', 'C5 n5 0 11.4f'),
                                  (coupling_bundle.HERE, 'rc.spice', 'Cc1 a1 b1 0.3623f')):
            with self.subTest(deck=name):
                original, verify = self.copy_bundle(source, name)
                title, body = original.split('\n', 1)
                self.assertTrue(title.startswith('*'))
                self.assertIn(f'{cap}\n', body)
                body = body.replace(f'{cap}\n', '', 1)
                clean = verify(original)
                self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
                second = verify(f'{title}\n{cap}\n{body}')
                self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
                self.assertEqual(second.stdout, clean.stdout)
                for first, deck in ((cap, f'{cap}\n{title}\n{body}'), ('', f'\n{title}\n{cap}\n{body}')):
                    with self.subTest(first=first):
                        run = verify(deck)
                        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
                        self.assertIn('refused: the SPICE deck must start with a * comment title', run.stderr)

    def test_pex_ground_capacitor_terminal_order_and_spice_units(self):
        for ground in ('Cga1 0 a1 0.1341f', 'Cga1 a1 0 0.1341F', 'Cga1 0 a1 1.341e-16'):
            with self.subTest(ground=ground):
                self.assertEqual(coupling_bundle.read_spice(f'{ground}\nCc1 a1 b1 0.3623f\n'), (0.1341, 0.3623))
        for suffix, exponent in (('p', -12), ('n', -9), ('u', -6), ('m', -3),
                                 ('k', 3), ('meg', 6), ('g', 9), ('t', 12)):
            with self.subTest(suffix=suffix):
                self.assertEqual(coupling_bundle.read_spice(f'C1 a 0 2{suffix}'), (2 * 10.**(15 + exponent), 0.))
        self.assertEqual(coupling_bundle.read_spice('C1 0 0 2f'), (0., 2.))
        self.assertEqual(coupling_bundle.read_spice('Cc1 a1 a2 0.3623f'), (0., 0.3623))
        for value in ('NaN', '1e308p'):
            with self.subTest(value=value), self.assertRaises(coupling_bundle.Refused):
                coupling_bundle.read_spice(f'C1 a 0 {value}')

    def test_pex_refuses_unsupported_capacitor_fields(self):
        original, verify = self.copy_bundle(coupling_bundle.HERE, 'rc.spice')
        cap = 'Cc1 a1 b1 0.3623f'
        self.assertIn(cap, original)
        for suffix, code in (('; note', 0), ('// note', 0), (' $ note', 0),
                             (' m=2 ; note', 2), ('\n+ m=2', 2)):
            with self.subTest(suffix=suffix):
                run = verify(original.replace(cap, cap + suffix))
                self.assertEqual(run.returncode, code, run.stdout + run.stderr)
                if code == 2:
                    self.assertIn('refused: ', run.stderr)
                else:
                    self.assertIn('baseline: PASS', run.stdout)

    def test_pex_refuses_unsupported_spice_cards(self):
        original, verify = self.copy_bundle(coupling_bundle.HERE, 'rc.spice')
        cap = 'Cc1 a1 b1 0.3623f'
        for card, replacement, diagnostic in (
            ('Cga1 a1 0 0.1341f', '.if (0)\nCga1 a1 0 0.1341f\n.endif', 'unsupported SPICE directive .if'),
            (cap, f'.if (0)\n{cap}\n.endif', 'unsupported SPICE directive .if'),
            ('.end', '.INCLUDE extra.spice\n.end', 'unsupported SPICE directive .include'),
            (cap, f'.end\n{cap}', 'SPICE card after .end'),
            (cap, f'{cap}\n*#alter Cc1=0.7246f', 'executable ngspice *# command lines are unsupported'),
            (cap, f'{cap}\n  *#alter Cc1=0.7246f', 'executable ngspice *# command lines are unsupported'),
            (' a1 ', ' GND ', 'reserved SPICE ground alias gnd'),
            ('Cc2 ', 'cc1 ', 'duplicate SPICE device name cc1'),
        ):
            with self.subTest(replacement=replacement):
                self.assertIn(card, original)
                run = verify(original.replace(card, replacement))
                self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
                self.assertIn(f'refused: {diagnostic}', run.stderr)

        run = verify(original.replace(cap, f'{cap}\n* alter Cc1=0.7246f'))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_pex_mutual_capacitors_must_span_the_two_wires(self):
        original, verify = self.copy_bundle(coupling_bundle.HERE, 'rc.spice')
        cap = 'Cc1 a1 b1 0.3623f'
        self.assertIn(cap, original)
        clean = verify(original)
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
        for terminals in ('b1 a1', 'B1 A1'):
            with self.subTest(terminals=terminals):
                run = verify(original.replace(cap, f'Cc1 {terminals} 0.3623f'))
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertEqual(run.stdout, clean.stdout)
        for terminals in ('a1 a2', 'b1 a3'):
            with self.subTest(terminals=terminals):
                run = verify(original.replace(cap, f'Cc1 {terminals} 0.3623f'))
                self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
                self.assertIn('refused: Cc1 must connect the two SPICE wires', run.stderr)
        run = verify(original.replace(cap, f'Rbridge a1 b1 1\n{cap}'))
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn('refused: the SPICE resistor network must form two separate wires', run.stderr)

    def test_pex_node_renames_require_plain_tokens(self):
        original, verify = self.copy_bundle(coupling_bundle.HERE, 'rc.spice')
        clean = verify(original)
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
        for node in ('a1,', '(a1)', 'new_b1'):
            with self.subTest(node=node):
                deck = original.replace(' b1 ', f' {node} ')
                self.assertNotEqual(deck, original)
                run = verify(deck)
                if node == 'new_b1':
                    self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                    self.assertEqual(run.stdout, clean.stdout)
                else:
                    self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
                    self.assertIn('refused: invalid SPICE node name on Rb1', run.stderr)

        with self.assertRaisesRegex(coupling_bundle.Refused, 'invalid SPICE node name on Cc1'):
            coupling_bundle.read_spice('Cc1 a1 b1, 0.3623f')

    def test_pex_ground_capacitance_matches_each_wire(self):
        original, verify = self.copy_bundle(coupling_bundle.HERE, 'rc.spice')
        cap_a, cap_b = 'Cga1 a1 0 0.1341f', 'Cgb1 b1 0 0.1341f'
        self.assertIn(cap_a, original)
        self.assertIn(cap_b, original)
        clean = verify(original)
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
        reversed_cap = verify(original.replace(cap_a, 'Cga1 0 A1 0.1341f'))
        self.assertEqual(reversed_cap.returncode, 0, reversed_cap.stdout + reversed_cap.stderr)
        self.assertEqual(reversed_cap.stdout, clean.stdout)

        for cap, replacement in ((cap_a, 'Cga1 0 b1 0.1341f'), (cap_a, 'Cga1 b1 0 0.1341f'),
                                 (cap_b, 'Cgb1 b1 0 0.1356f')):
            with self.subTest(replacement=replacement):
                run = verify(original.replace(cap, replacement))
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertIn('baseline: FAIL', run.stdout)

        run = verify(original.replace(cap_a, 'Cga1 0 a3 0.1341f'))
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn('refused: Cga1 must connect a SPICE wire to ground', run.stderr)


class NativeExecution(unittest.TestCase):
    def test_watchdog_rejects_ambiguous_or_nonfinite_report(self):
        for report in ('{"pid":1,"pid":2}\n', '{"pid":NaN}\n', '{"pid":1e999}\n'):
            with self.subTest(report=report), self.assertRaisesRegex(OSError, 'Invalid result from the watchdog'):
                _Invocation(StringIO(report), ['simulator'], 1)

    def test_timeout_logs_partial_text_and_replaces_split_utf8(self):
        log = Path(self.enterContext(tempfile.TemporaryDirectory()))/'timeout.log'
        argv = [sys.executable, '-c', "import os, time; os.write(1, b'PARTIAL_STDOUT\\xe2'); "
                                     "os.write(2, b'PARTIAL_STDERR\\xc3'); time.sleep(60)"]
        with self.assertRaises(InvocationTimeout) as raised:
            timed_command(argv, log, mode='test', timeout=0.2, encoding='utf-8')
        cause = raised.exception.__cause__
        self.assertIsInstance(cause, subprocess.TimeoutExpired)
        self.assertEqual(cause.output, 'PARTIAL_STDOUT\ufffd')
        self.assertEqual(cause.stderr, 'PARTIAL_STDERR\ufffd')
        self.assertEqual(log.read_text(), 'PARTIAL_STDOUT\ufffd\nPARTIAL_STDERR\ufffd')
        self.assertEqual(json.loads(log.with_suffix('.execution.json').read_text())['outcome'], 'timeout')

        with self.assertRaises(subprocess.TimeoutExpired) as binary:
            run_process(argv, timeout=0.2, capture_output=True)
        self.assertEqual(binary.exception.output, b'PARTIAL_STDOUT\xe2')
        self.assertEqual(binary.exception.stderr, b'PARTIAL_STDERR\xc3')

    def test_timeout_logs_surrogateescaped_output(self):
        log = Path(self.enterContext(tempfile.TemporaryDirectory()))/'timeout.log'
        argv = [sys.executable, '-c', r"import os, time; os.write(1, b'out\xe2\x82'); "
                                     r"os.write(2, b'err\xe2\x82'); time.sleep(60)"]
        with self.assertRaises(InvocationTimeout) as raised:
            timed_command(argv, log, mode='test', timeout=1, encoding='utf-8', errors='surrogateescape')
        cause = raised.exception.__cause__
        self.assertIsInstance(cause, subprocess.TimeoutExpired)
        self.assertEqual(cause.stdout, 'out\udce2\udc82')
        self.assertEqual(cause.stderr, 'err\udce2\udc82')
        self.assertEqual(log.read_text(encoding='utf-8'), 'out\\udce2\\udc82\nerr\\udce2\\udc82')

    def test_timed_command_merges_explicit_environment(self):
        log = Path(self.enterContext(tempfile.TemporaryDirectory()))/'env.log'
        argv = [sys.executable, '-c', "import os; print(*(os.environ[key] for key in "
                                     "('CUSTOM_KEY', 'QT_QPA_PLATFORM', 'EXTRA_KEY')))"]
        result = timed_command(argv, log, mode='test', timeout=5,
                               env={'CUSTOM_KEY': '1', 'QT_QPA_PLATFORM': 'caller', 'EXTRA_KEY': 'base'},
                               extra_env={'EXTRA_KEY': 'extra'})
        self.assertEqual(result.stdout, '1 offscreen extra\n')
        self.assertEqual(log.read_text(), '1 offscreen extra\n\n')


class ElectricalOracles(unittest.TestCase):
    def test_conducting_voltage_and_current_bounds(self):
        geometry = [1e-6, 180e-9, 1, 1, 1.65e-13, 1.65e-13, 2.33e-6, 2.33e-6]
        fields = dict(zip(simulation.bench.GEOMETRY, geometry, strict=True))
        for name, biases, sign in (('XN', [0.9, 1.8, 0, 0], 1), ('XP', [0.9, 0, 1.8, 1.8], -1)):
            target, expected_geometry = {name: biases}, {name: fields}
            point = [1.8, 27, *biases, *geometry, sign * 2e-6]

            def verify(values):
                return simulation.verify_conducting_point(values, target, expected_geometry)['units'][name]

            self.assertEqual(verify(point)['drain_current_A'], sign * 2e-6)
            for term in ('D', 'S', 'B'):
                index = 2 + thkox.TERMINALS.index(term)
                for direction in (-1, 1):
                    with self.subTest(device=name, terminal=term, direction=direction):
                        shifted = point.copy()
                        shifted[index] += direction * .045
                        actual = verify(shifted)['terminal_V'][term]
                        self.assertAlmostEqual(actual, shifted[index])
                        shifted[index] += direction * .001
                        with self.assertRaisesRegex(ValueError, rf'{name} local D/G/S/B voltage'):
                            verify(shifted)
            self.assertEqual(verify([*point[:-1], sign * 1e-6])['drain_current_A'], sign * 1e-6)
            for current in (sign * 0.99e-6, -sign * 2e-6, 0.0, float('nan'), float('inf'), True, '2e-6'):
                with self.subTest(device=name, current=current), self.assertRaisesRegex(ValueError, rf'{name} conducting current'):
                    verify([*point[:-1], current])

    def test_gds_requires_complete_library_framing(self):
        prefix = struct.pack('>HBBH', 6, 0, 2, 600) + struct.pack('>HBB12H', 28, 1, 2, *([0] * 12))
        layer = struct.pack('>HBBH', 6, 13, 2, 7)
        end = struct.pack('>HBB', 4, 4, 0)
        self.assertEqual(list(inventory.layout_layers(prefix + layer + end + bytes(8))), [7])
        for invalid in (b'', layer + end, prefix + layer, prefix + layer + end[:-1],
                        prefix + layer + end + b'garbage'):
            with self.subTest(payload=invalid), self.assertRaisesRegex(ValueError, 'GDS'):
                list(inventory.layout_layers(invalid))

    def test_a_star_matches_every_label_resistance_but_not_the_terminal_pair(self):
        case = SimpleNamespace(cell='BRANCH', devices={
            'XN': (None, None, None, {'D': ('OUT', ())}),
            'XP': (None, None, None, {'D': ('OUT', ())}),
        })
        terminals = {'XN': ('d1', 'g1', 's1', 'b1'), 'XP': ('d2', 'g2', 's2', 'b2')}
        trunk = layout_rc.Deck('Rmain OUT junction 18.46\nRleft junction d1 1\nRright junction d2 1',
                               terminals, {})
        star = replace(trunk, text='Rleft OUT d1 19.46\nRright OUT d2 19.46')
        labels = {'XN': {'D': 19.46}, 'XP': {'D': 19.46}}
        pairs = {'XN.D to XP.D': 2.0}
        layout_rc.compare_resistances(star, case, labels)
        layout_rc.compare_resistances(trunk, case, labels, pairs=pairs)
        with self.assertRaisesRegex(ValueError, r'XN\.D to XP\.D on OUT'):
            layout_rc.compare_resistances(star, case, labels, pairs=pairs)

    def test_every_mos_terminal_rejects_a_megohm_on_both_coupons(self):
        schematic = thkox.read_reference(
            '.subckt TOP DN GN VSS DP GP VDDIO\n'
            'XN DN GN VSS VSS nfet_thkox_x w=1000n l=180n nf=1 m=1\n'
            'XP DP GP VDDIO VDDIO pfet_thkox_x w=1000n l=1800n nf=1 m=1\n'
            '.ends TOP\n', 'TOP', ROOT)
        short, long = io_decks(schematic, ROOT)
        corner = SimpleNamespace(metal_sheet_r_multiplier=1, via_r_per_cut_multiplier=1)

        def compare(before, after):
            return oracle.compare_extensions(before, after, 1e-15, 3e-15, .1, 8, corner, 65)

        expected = {f'{name}.{term}' for name in ('XN', 'XP') for term in thkox.TERMINALS}
        self.assertEqual(compare(short, long)['terminal_resistance_ohm'].keys(), expected)
        for key in sorted(expected):
            name, term = key.split('.')
            with self.subTest(terminal=key):
                altered = [series_fault(deck, schematic, ROOT, name, term) for deck in (short, long)]
                with self.assertRaisesRegex(ValueError, rf'IO_PEX_WIRE_R: {name}\.{term}'):
                    compare(*altered)

    def test_inverted_delay_resistance_and_capacitance_fail_independently(self):
        def corners(delay, resistance=(1, 2, 3), capacitance=(1e-15, 2e-15, 3e-15)):
            return {name: dict(extraction=dict(total_R_ohm=r, total_C_F=c),
                               transitions=[dict(output_edge=edge, delta_ps=delta) for edge in ('rise', 'fall')])
                    for name, delta, r, c in zip(('low', 'typ', 'high'), delay, resistance, capacitance, strict=True)}

        self.assertEqual(post_sim.corner_errors(corners((21.7, 28.9, 38.6))), [])
        for rows, field in (
                (corners((38.6, 28.9, 21.7)), 'delta_ps'),
                (corners((21.7, 28.9, 38.6), resistance=(3, 2, 1)), 'total_R_ohm'),
                (corners((21.7, 28.9, 38.6), capacitance=(1e-15, 1e-15, 3e-15)), 'total_C_F')):
            with self.subTest(field=field):
                faults = post_sim.corner_errors(rows)
                self.assertTrue(faults)
                self.assertTrue(all(fault.startswith(field) for fault in faults), faults)


def io_decks(schematic, kit):
    lines = [oracle.expected_header('typ'), '.subckt TOP ' + ' '.join(schematic.pins)]
    for device in schematic.reference['devices']:
        name = device['name']
        w, l = (device['parameters'][key] for key in ('W', 'L'))
        nets = [device['terminals'][term] for term in thkox.TERMINALS]
        if name == 'XN':
            nets[0] = 'drain'
        model = f"{device['device']}_x"
        lines.append(f'{name} {" ".join(nets)} {model} w={w}n l={l}n nf=1 m=1')
    lines.extend(('Rlead DN a 4', 'Rvia a b 8', 'Rpad b drain 1', 'Cwire DN VSS 1e-15', '.ends TOP', ''))
    text = '\n'.join(lines)
    return tuple(oracle.parse_deck(raw, schematic, 'typ', kit) for raw in (
        text, text.replace('Rlead DN a 4', 'Rlead DN a 9').replace('Cwire DN VSS 1e-15', 'Cwire DN VSS 3e-15')))


def series_fault(deck, schematic, kit, name, term):
    lines = deck.text.splitlines()
    index, = (i for i, line in enumerate(lines) if line.startswith(name + ' '))
    fields = lines[index].split()
    node = 1 + thkox.TERMINALS.index(term)
    original, fields[node] = fields[node], 'damaged_access'
    lines[index] = ' '.join(fields)
    lines.insert(-1, f'Rdamage {original} damaged_access 1e6')
    return oracle.parse_deck('\n'.join(lines) + '\n', schematic, 'typ', kit)
