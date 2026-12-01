# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check installed selector cards and the guarded circuit input boundary."""
from pathlib import Path
import re
import shutil
import tempfile
import unittest

from generators.klayout.release import kit_version


ROOT = Path(__file__).resolve().parents[1]
MODEL_SOURCE = ROOT / 'models/lib'
MATRIX = (
    ('tt', 'zpdk45_mc.lib',     (0, 0)),
    ('ss', 'zpdk45_corner.lib', (+1, -1)),
    ('ff', 'zpdk45_corner.lib', (-1, +1)),
    ('fs', 'zpdk45_corner.lib', (-1, -1)),
    ('sf', 'zpdk45_corner.lib', (+1, +1)),
)
TEMPERATURES = (-40, 27, 125)
PASSIVE_LIBRARY = 'zpdk45_passive.lib'
NMOS = 'XMN Y A VSS VSS nfet_core_x w=0.000001 l=0.0000005 nf=1 m=1'
PMOS = 'XMP Y A VDD VDD pfet_core_x w=0.000002 l=0.0000005 nf=1 m=1'
RESISTOR = 'XR1 Y Z res_poly W=1000 L=1000'
MOM = 'XC1 Z VSS cap_mom bottom=1 top=3 fingers=8 L=1000'
MIXED = '\n'.join(('* Test circuit', '.subckt MIXED VDD VSS A Y',
                   NMOS, PMOS, RESISTOR, MOM, '.ends MIXED', ''))


@unittest.skipUnless(kit_version() >= (1, 4), 'analog conditions require kit version 1.4')
class AnalogConditionSelectionTests(unittest.TestCase):
    def setUp(self):
        from checks.examples.conditions import selection

        self.selection = selection
        self.point = selection.Condition('fs', 27)
        work = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.kit = work / 'selected kit'
        self.ngspice = self.kit / 'libs.tech/ngspice'
        self.ngspice.mkdir(parents=True)
        for name in ('zpdk45_mc.lib', 'zpdk45_corner.lib', PASSIVE_LIBRARY):
            shutil.copyfile(MODEL_SOURCE / name, self.ngspice / name)

    def test_all_points(self):
        # The signed BSIM shifts encode the n/p order. A positive shift slows
        # nMOS and speeds pMOS. The guarded typical section has no shift.
        for corner, name, expected_signs in MATRIX:
            path = self.ngspice / name
            for temperature in TEMPERATURES:
                with self.subTest(corner=corner, temperature=temperature):
                    point = self.selection.Condition(corner, temperature)
                    self.assertEqual(self.selection.select(point, self.kit), (
                        f'.lib "{path}" {corner}',
                        f'.lib "{self.ngspice / PASSIVE_LIBRARY}" typ',
                        f'.temp {temperature}',
                    ))
            section = path.read_text().split(f'\n.lib {corner}\n')[1].split(f'\n.endl {corner}\n')[0]
            for polarity, expected_sign in zip(('n', 'p'), expected_signs, strict=True):
                with self.subTest(corner=corner, polarity=polarity):
                    line, = re.findall(rf'^M1 d g s b zpdk45_{polarity}fet_core .+$', section, re.M)
                    shift = re.search(r'\bdelvto=(-?[0-9.]+)$', line)
                    value = float(shift[1]) if shift else 0
                    self.assertEqual((value > 0) - (value < 0), expected_sign)

    def test_invalid_requests(self):
        for corner in ('typ', 'tt_mc', 'TT', ('tt', 'ff')):
            with self.subTest(corner=corner), self.assertRaisesRegex(ValueError, '^UNSUPPORTED_MOS_CORNER$'):
                self.selection.select(self.selection.Condition(corner, 27), self.kit)
        for temperature in (25, 85, True, 27.0, '27', (27, 125),
                            float('nan'), float('inf'), float('-inf')):
            with self.subTest(temperature=temperature), self.assertRaisesRegex(ValueError, '^UNSUPPORTED_TEMPERATURE$'):
                self.selection.select(self.selection.Condition('tt', temperature), self.kit)
        with self.assertRaisesRegex(ValueError, '^EXPECTED_ONE_CONDITION$'):
            self.selection.select([self.point, self.point], self.kit)

    def test_requires_both_libraries_in_the_selected_installation(self):
        for corner, name in (('tt', 'zpdk45_mc.lib'), ('fs', 'zpdk45_corner.lib'),
                             ('fs', PASSIVE_LIBRARY)):
            with self.subTest(corner=corner, name=name):
                point = self.selection.Condition(corner, 27)
                path = self.ngspice / name
                source = MODEL_SOURCE / name
                self.assertTrue(source.is_file())
                path.unlink()
                with self.assertRaisesRegex(ValueError, rf'^MISSING_INSTALLED_LIBRARY: {re.escape(name)}$'):
                    self.selection.select(point, self.kit)
                path.symlink_to(source)
                with self.assertRaisesRegex(ValueError, rf'^LIBRARY_OUTSIDE_INSTALLATION: {re.escape(name)}$'):
                    self.selection.select(point, self.kit)
                path.unlink()
                shutil.copyfile(source, path)

    def test_requires_one_complete_definition_of_each_selected_section(self):
        for name, section in (('zpdk45_corner.lib', 'fs'), (PASSIVE_LIBRARY, 'typ')):
            path = self.ngspice / name
            original = path.read_text()
            before, header, rest = original.partition(f'\n.lib {section}\n')
            body, footer, after = rest.partition(f'\n.endl {section}\n')
            self.assertTrue(header and footer)
            cases = (
                (before + '\n' + after, 'MISSING_INSTALLED_SECTION'),
                (before + f'\n.lib "other.lib" {section}\n' + after, 'MISSING_INSTALLED_SECTION'),
                (original + header + body + footer, 'DUPLICATE_INSTALLED_SECTION'),
                (before + header + body + '\n' + after, 'INVALID_INSTALLED_SECTION'),
            )
            for contents, diagnostic in cases:
                with self.subTest(name=name, section=section, diagnostic=diagnostic):
                    path.write_text(contents)
                    message = re.escape(f'{diagnostic}: {name} {section}')
                    with self.assertRaisesRegex(ValueError, f'^{message}$'):
                        self.selection.select(self.point, self.kit)
            path.write_text(original)

    def test_refuses_unrepresentable_installation_path(self):
        unsafe = self.kit.with_name('kit"name')
        self.kit.rename(unsafe)
        with self.assertRaisesRegex(ValueError, r'^INVALID_INSTALLED_LIBRARY_PATH: zpdk45_corner\.lib$'):
            self.selection.select(self.point, unsafe)

    def test_generated_circuits(self):
        from examples.analog.sim import netlist

        for name in netlist.DESIGN_NAMES:
            with self.subTest(name=name):
                self.selection.validate_circuit(netlist.render(netlist.load(name)))

    def test_mixed_circuit_with_comments_and_continuations(self):
        circuit = MIXED.replace(' A Y\n', ' A\n + Y\n').replace(
            ' nf=1 m=1', '\n * An ordinary comment, even with .include text\n + nf=1 m=1', 1)
        circuit = circuit.replace(' fingers=8', '\n+ fingers=8').replace('\n', '\r\n')
        self.assertEqual(self.selection.select_for_circuit(self.point, self.kit, circuit),
                         self.selection.select(self.point, self.kit))
        reference = self.selection.validate_circuit(circuit)
        self.assertEqual([entry['device'] for entry in reference['devices']],
                         ['nfet_core', 'pfet_core', 'res_poly', 'cap_mom'])

    def assert_circuit_refused(self, text, diagnostic):
        with self.assertRaisesRegex(ValueError, '^' + re.escape(diagnostic) + '$'):
            self.selection.select_for_circuit(self.point, self.kit, text)

    def test_required_circuit_refusals(self):
        cases = (
            (MIXED.replace(NMOS, 'x' + NMOS[1:]), 'LOWERCASE_INSTANCE_PREFIX: xMN'),
            (MIXED.replace(' w=', ' W=', 1), 'NONLOWERCASE_MOS_PARAMETER: W'),
            (MIXED.replace(NMOS, NMOS[1:].replace('nfet_core_x', 'nfet_core')),
             'DIRECT_TYPICAL_MOS: nfet_core'),
            (MIXED.replace('nfet_core_x', 'nfet_hvt_x'), 'HIGH_THRESHOLD_MOS: nfet_hvt_x'),
            (MIXED.replace('pfet_core_x', 'pfet_thkox_x'), 'THICK_OXIDE_MOS: pfet_thkox_x'),
            (MIXED + '.subckt nfet_core_x D G S B\n.ends nfet_core_x\n',
             'LOCAL_WRAPPER_SHADOW: nfet_core_x'),
            (MIXED.replace(NMOS, NMOS + '\n  .InClUdE hiding.spice'), 'CIRCUIT_INCLUDE: .include'),
        )
        for text, diagnostic in cases:
            with self.subTest(diagnostic=diagnostic):
                self.assert_circuit_refused(text, diagnostic)

    def test_refuses_extra_cards_and_hidden_overrides(self):
        cases = (
            ('.lib "old.lib" tt', 'CIRCUIT_LIBRARY_SELECTOR: .lib'),
            ('.lib "old.lib" typ', 'CIRCUIT_LIBRARY_SELECTOR: .lib'),
            ('.temp 27', 'CIRCUIT_TEMPERATURE: .temp'),
            ('+ .temp 27', 'CIRCUIT_TEMPERATURE: .temp'),
            ('+ .inc hiding.spice', 'CIRCUIT_INCLUDE: .inc'),
            ('.end', 'UNSUPPORTED_CIRCUIT_DIRECTIVE: .end'),
            ('.title hiding', 'UNSUPPORTED_CIRCUIT_DIRECTIVE: .title'),
            ('.options temp=125', 'UNSUPPORTED_CIRCUIT_DIRECTIVE: .options'),
            ('.param temp=125', 'UNSUPPORTED_CIRCUIT_DIRECTIVE: .param'),
            ('.model nfet_core nmos', 'LOCAL_MODEL_DEFINITION: .model'),
            ('*# set temp=125', 'UNSUPPORTED_CIRCUIT_DIRECTIVE: *#'),
            ('; .temp 125', 'UNSUPPORTED_CIRCUIT_DEVICE: ;'),
        )
        for card, diagnostic in cases:
            with self.subTest(card=card):
                self.assert_circuit_refused(MIXED + card + '\n', diagnostic)
                self.assert_circuit_refused(MIXED.replace(NMOS, NMOS + '\n' + card), diagnostic)

    def test_refuses_other_device_forms_and_parameter_syntax(self):
        cases = (
            ('nfet_core', 'GUARDED_CORE_MOS_REQUIRED: nfet_core'),
            ('NFET_CORE_X', 'GUARDED_CORE_MOS_REQUIRED: NFET_CORE_X'),
            ('nfet_core_x.1', 'UNSUPPORTED_CIRCUIT_DEVICE: nfet_core_x.1'),
            ('"nfet_core_x"', 'UNSUPPORTED_CIRCUIT_DEVICE: "nfet_core_x"'),
            ('nfet_core_x params:', 'UNSUPPORTED_CIRCUIT_DEVICE: params:'),
            ('local', 'UNSUPPORTED_CIRCUIT_DEVICE: local'),
            ('dio_np', 'UNSUPPORTED_CIRCUIT_DEVICE: dio_np'),
            ('nfet_core_x temp=125', 'UNSUPPORTED_DEVICE_PARAMETER: temp'),
            ('nfet_core_x AS=0', 'UNSUPPORTED_DEVICE_PARAMETER: AS'),
            ('nfet_core_x delvto=0.1', 'UNSUPPORTED_DEVICE_PARAMETER: delvto'),
        )
        for spelling, diagnostic in cases:
            with self.subTest(spelling=spelling):
                self.assert_circuit_refused(MIXED.replace('nfet_core_x', spelling), diagnostic)
        for value in ('27.0e-8', '1u', "'1000*1e-9'", '{width}', 'NaN', '0.000001;'):
            with self.subTest(value=value):
                self.assert_circuit_refused(MIXED.replace('0.000001', value), 'EXPECTED_LITERAL_DEVICE_VALUE: w')

    def test_flat_parser_validates_structure_and_contracts(self):
        cases = (
            (MIXED.replace('.ends MIXED', '.ends OTHER'), 'INVALID_ENDS'),
            (MIXED.replace('.ends MIXED', '.ends'), 'INVALID_ENDS'),
            (MIXED.replace('.ends MIXED', ''), 'MISSING_SUBCKT_OR_ENDS'),
            (MIXED + '.ends MIXED\n', 'INVALID_ENDS'),
            (MIXED + '.subckt LOCAL A B\n.ends LOCAL\n', 'EXPECTED_ONE_SUBCKT'),
            ('+ A\n' + MIXED, 'ORPHAN_OR_EMPTY_CONTINUATION'),
            (MIXED.replace(NMOS, NMOS + '\\'), 'UNSUPPORTED_CONTINUATION'),
            (MIXED.replace(NMOS, NMOS + '\x0b'), 'UNSUPPORTED_CIRCUIT_TEXT'),
            (MIXED.replace(NMOS + '\n' + PMOS + '\n', ''), 'EXPECTED_GUARDED_CORE_MOS'),
            (MIXED.replace(' nf=1', ' nf=0', 1), 'OUT_OF_RANGE: NF'),
            (MIXED.replace('w=0.000001', 'w=0.000001001'), 'OFF_GRID: W'),
            (MIXED.replace(' W=1000', ' W=50'), 'OUT_OF_RANGE: W'),
            (MIXED.replace('bottom=1 top=3', 'bottom=4 top=3'), 'UNSUPPORTED_MOM_STACK'),
        )
        for text, diagnostic in cases:
            with self.subTest(diagnostic=diagnostic):
                self.assert_circuit_refused(text, diagnostic)
