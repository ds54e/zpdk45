# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Pure checks for the directional shifter view and terminal contracts."""
from dataclasses import replace
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from checks.io.shifter_dc import FRACTIONS, operating_point, point_errors, terminal_report
from checks.io.shifters import PORTS, check_pin_order, device_domains, reference
from generators.io.catalog import CELLS, Bank
from generators.io.shifters import CIRCUITS, Device, install, render
from generators.klayout import release
from generators.symbols.generate import all_contracts


@unittest.skipUnless(release.includes('devices/thkox/nfet_thkox.json'),
                     'the selected kit has no thick-oxide model')
class ShifterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.contracts = all_contracts()

    def test_private_install_and_reference_agree_on_geometry_and_pins(self):
        with tempfile.TemporaryDirectory() as folder:
            kit = Path(folder)
            self.assertEqual(len(install(kit)), 6)
            library = kit/'libs.ref/zpdk45_shifters'
            symbols = kit/'libs.tech/xschem/zpdk45'
            for name, circuit in CIRCUITS.items():
                with self.subTest(name=name):
                    simulation = (library/'spice'/f'{name}.spice').read_text()
                    cdl = (library/'cdl'/f'{name}.cdl').read_text()
                    self.assertEqual(reference(simulation, circuit), reference(cdl, circuit))
                    symbol = (symbols/f'{name}.sym').read_text()
                    pins = tuple(line.split('{name=')[1].split()[0]
                                 for line in symbol.splitlines() if line.startswith('B 5 '))
                    self.assertEqual(pins, PORTS)
                    self.assertIn(f'format="@name @pinlist {name}"', symbol)
                    self.assertTrue(all(line.startswith('X') for line in simulation.splitlines()
                                        if line and line[0] not in '*.'))
            self.assertEqual(CELLS['IO_UP'].banks, (Bank.CORE, Bank.IO))
            self.assertEqual(CELLS['IO_DOWN'].banks, (Bank.IO, Bank.CORE))
            self.assertFalse((kit/'libs.ref/zpdk45_io').exists())

    def test_guard_and_domain_controls_reject_invalid_circuit_cards(self):
        up = CIRCUITS['IO_UP']
        good = render(up, self.contracts)
        devices = device_domains(good, up)
        self.assertEqual(len(devices), 10)
        for device in devices:
            if device['device'].endswith('_thkox'):
                self.assertEqual(device['parameters']['NF'], 1)
                self.assertEqual(device['parameters']['M'], 1)
        wrong = good.replace('XMLatchP Y LATCH_BAR VDDIO VDDIO',
                             'XMLatchP Y LATCH_BAR VDDIO VSSC')
        with self.assertRaisesRegex(ValueError, 'MLatchP: source and body'):
            device_domains(wrong, up)
        wrong = good.replace('XMLatchN2 Y INPUT_BAR VSSIO VSSIO nfet_thkox_x w=0.00000125 '
                             'l=0.00000018 nf=1', 'XMLatchN2 Y INPUT_BAR VSSIO VSSIO '
                             'nfet_thkox_x w=0.00000125 l=0.00000018 nf=2')
        with self.assertRaisesRegex(ValueError, 'NF'):
            device_domains(wrong, up)
        thin = Device('MThin', 'nfet_core', ('Y', 'VSSC', 'VSSC', 'VSSC'), 90, 50)
        wrong = replace(up, devices=(*up.devices, thin))
        with self.assertRaisesRegex(ValueError, r'MThin\.D: Y requires the core domain'):
            device_domains(render(wrong, self.contracts), up)

    def test_pin_oracle_detects_unchanged_target_with_exchanged_signals(self):
        good = ('Xlift quartz ember juniper garnet wren finch IO_UP\n'
                'Xlower thyme coral spruce topaz tern lark IO_DOWN\n')
        check_pin_order(good)
        with self.assertRaisesRegex(ValueError, 'pin order'):
            check_pin_order(good.replace('wren finch', 'finch wren'))

    def test_terminal_check_keeps_envelope_and_existing_slice_distinct(self):
        down = CIRCUITS['IO_DOWN']
        device, resistor, *_ = device_domains(render(down, self.contracts), down)
        passive = terminal_report(resistor, dict(A=1, B=0.15), self.contracts)
        self.assertEqual(passive['pair_V'], {'VAB': 0.85})
        self.assertEqual(passive['outside_bias'], {})
        for d, g, supported in ((0.1, 1.44, True), (0.09, 1.44, False),
                                (0.09, 1.98, False)):
            with self.subTest(d=d, g=g):
                result = terminal_report(device, dict(D=d, G=g, S=0, B=0), self.contracts)
                self.assertEqual(result['pair_V']['VDB'], d)
                self.assertEqual(result['pair_V']['VGB'], g)
                self.assertEqual(result['nominal_unloaded_slice'].startswith('matches'), supported)
                self.assertEqual(bool(result['outside_bias']), g > 1.8)

    def test_point_errors_report_output_bound_failure(self):
        point = dict(output_V=1.8, output_meets_limit=False, devices={'MLoadN': {'outside_bias': {}}})
        self.assertEqual(point_errors('wrong-output-0', point),
                         ['wrong-output-0: output 1.8 V misses the logic bound'])
        self.assertEqual(point_errors('valid-output', dict(point, output_meets_limit=True)), [])

    def test_point_errors_report_terminal_limit_failure_with_valid_output(self):
        device = dict(device='nfet_core', terminals=dict(D='SENSE', G='A', S='VSSC', B='VSSC'))
        report = terminal_report(device, dict(D=0, G=1.8, S=0, B=0), self.contracts)
        point = dict(output_V=1.0, output_meets_limit=True, devices={'MBypassInputN': report})
        self.assertEqual(point_errors('core-bypass-1', point), [
            "core-bypass-1.MBypassInputN: outside terminal limits {'VGS': 1.8, 'VGB': 1.8, 'VGD': 1.8}",
        ])

    def test_dc_fixture_keeps_rail_returns_and_receiving_load_distinct(self):
        native = SimpleNamespace(library_dir=Path('lib'))
        self.assertEqual(FRACTIONS, (0, 0.2, 0.8, 1))
        for name, drive, loads in (
                ('IO_UP', 'Vin A VSSC 0.8', (
                    'XMLoadN LOAD_Y Y VSSIO VSSIO nfet_thkox_x w=0.000001 l=0.00000018 nf=1 m=1',
                    'XMLoadP LOAD_Y Y VDDIO VDDIO pfet_thkox_x w=0.000001 l=0.00000018 nf=1 m=1')),
                ('IO_DOWN', 'Vin A VSSIO 1.44', (
                    'XMLoadN LOAD_Y Y VSSC VSSC nfet_core_x w=0.00000009 l=0.00000005 nf=1 m=1',
                    'XMLoadP LOAD_Y Y VDDC VDDC pfet_core_x w=0.00000009 l=0.00000005 nf=1 m=1'))):
            with self.subTest(name=name):
                circuit = CIRCUITS[name]
                spice = render(circuit, self.contracts)
                devices = device_domains(spice, circuit)
                deck, vectors, _, _ = operating_point(native, circuit, spice, devices, self.contracts, 0.8)
                top = deck.split('.ends ' + name)[1].split('.control')[0].strip().splitlines()
                self.assertEqual(top[:8], [
                    f'Xdut VSSC VDDC VSSIO VDDIO A Y {name}', *loads,
                    'Vcore VDDC VSSC 1', 'Vio VDDIO VSSIO 1.8',
                    'Vcore_return VSSC 0 0', 'Vio_return VSSIO 0 0', drive,
                ])
                self.assertTrue({'i(vcore)', 'i(vio)', 'i(vcore_return)', 'i(vio_return)'} <= set(vectors))
