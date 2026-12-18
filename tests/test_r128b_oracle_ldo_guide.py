# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Regression checks for extracted parasitics, the LDO and the mismatch guide."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.examples.ldo.views import check as views
from checks.pex import netlist_oracle as oracle
from docs.guide.generate_reference import user_pages
from examples.analog import schematic
from examples.analog.ldo import bench, generate, layout
from generators.klayout import pdk, release
from generators.pcells.tapvia import Inputs
from models.mc import generate as mc_generate
from models.passive import generate as passive_generate


class ParasiticTests(unittest.TestCase):
    def test_scale_and_exponent_values(self):
        cases = [('2f', 2e-15), ('2p', 2e-12), ('2n', 2e-9), ('2u', 2e-6),
                 ('2m', 2e-3), ('2k', 2e3), ('2meg', 2e6), ('2g', 2e9), ('2t', 2e12),
                 ('0.0194866921936f', 1.94866921936e-17), ('+.5', .5), ('2.', 2.),
                 ('1.2e+3', 1200.), ('.3e-9', 3e-10), ('1.25MeG', 1.25e6),
                 ('1.2e-15', 1.2e-15), ('1.2e3f', 1.2e-12), ('1.2E+03f', 1.2e-12),
                 ('1.5e-2p', 15e-15), ('1e-2p', 10e-15),
                 (f'{1.23456789012e-6:.12g}f', 1.23456789012e-21)]
        for token, expected in cases:
            for value in (token, token.upper()):
                with self.subTest(value=value):
                    fields = ['C1', 'tap', 'in', value]
                    self.assertEqual(oracle._parasitic_element(fields), ('C1', 'tap', 'in', expected))
                    deck = f'X1 tap in cell\nRwire out tap {value}\nC1 tap in {value}\n'
                    self.assertEqual(oracle.shorted(deck, {'out', 'in'}), 'X1 out in cell\n')
                    oracle.check_capacitors(deck, [('tap', 'in', expected)])

    def test_scaled_resistance_and_capacitance(self):
        deck = 'Rwire out tap 1.2k\nC1 tap in 2.5p\n'
        self.assertAlmostEqual(oracle.resistance(deck, 'out', 'tap'), 1200)
        oracle.check_capacitors(deck, [('tap', 'in', 2.5e-12)])

    def test_invalid_values_and_field_counts(self):
        for token in ('0f', '-1f', 'nan', 'inf', '1.2x', '1.2ff', '1.2e3k', '1farad',
                      '1e3meg', '1ef', '1e+f', '1e3ff', '1e3fF', '1e324f', '1e-310f',
                      '1ohm', '1_0', '1e', '1e309', '1e-999', '', '1 extra'):
            with self.subTest(token=token):
                wire = f'Rwire out tap {token}\n'
                cap = f'C1 tap in {token}\n'
                with self.assertRaises(ValueError):
                    oracle._parasitic_element(wire.split())
                with self.assertRaises(ValueError):
                    oracle.elements(cap, 'C')
                with self.assertRaises(ValueError):
                    oracle.resistance(wire, 'out', 'tap')
                with self.assertRaisesRegex(ValueError, '[Pp]arasitic element'):
                    oracle.check_capacitors(cap, [])
                for cards in (wire, 'Rwire out tap 1\n' + cap):
                    with self.assertRaises(ValueError):
                        oracle.shorted('X1 tap in cell\n' + cards, {'out', 'in'})


class ReleaseTests(unittest.TestCase):
    def test_installer_uses_destination_kit_for_layout(self):
        design = generate.load_design(generate.DESIGN, bench.load_spec())
        with TemporaryDirectory() as folder:
            kit = Path(folder)
            (kit/'tech').mkdir()
            schematic.generate(kit/'examples/analog/schematic')
            for tag in ('5.5', '6.0'):
                with self.subTest(tag=tag):
                    (kit/'tech/kit.json').write_text(f'{{"version":"{tag}"}}')
                    generate.install(kit)
                    with patch.object(release, 'kit_version', return_value=release.version(tag)):
                        generate.write_gds(layout.build(design), kit/'expected.gds')
                    self.assertEqual((kit/'examples/analog/ldo/layout/ldo.gds').read_bytes(),
                                     (kit/'expected.gds').read_bytes())

    def test_tap_spacing_in_both_banks(self):
        design = generate.load_design(generate.DESIGN, bench.load_spec())
        inputs = Inputs(views.ROOT)
        for selected in ((4, 5), (5, 0), (5, 5), (6, 0)):
            with self.subTest(selected=selected), patch.object(release, 'kit_version', return_value=selected):
                accesses, bodies, _ = layout.place(design, inputs, [])
                gaps = [tap.x1 - accesses[name, 'D'].x2 for name, _, tap in bodies]
                expected = inputs.rule('METAL1.6') if selected >= (6, 0) else 247.5 / inputs.dbu_nm
                self.assertEqual(gaps, [expected, expected])

    def test_mismatch_table_for_selected_kit(self):
        page = Path('docs/guide/corners-and-monte-carlo.md')
        for selected, row in (((5, 5), '| 16 | 350.2 | 7.5 | 335.2 | 362.7 |'),
                              ((6, 0), '| 16 | 351.3 | 3.9 | 345.1 | 359.6 |')):
            with self.subTest(selected=selected):
                rendered = user_pages(views.ROOT, release.Projection(selected=selected))[page]
                self.assertEqual([line for line in rendered.splitlines() if line.startswith('| 16 |')], [row])
                if release.kit_version() == selected:
                    self.assertEqual(rendered.encode(), (views.ROOT/page).read_bytes())


class RelocatedLibraryTests(unittest.TestCase):
    def test_release_libraries_and_one_byte_corruption(self):
        selected = (6, 0)
        with TemporaryDirectory() as folder, patch.object(release, 'kit_version', return_value=selected):
            root = Path(folder)
            source = root/'source'
            (source/'tech').mkdir(parents=True)
            (source/'tech/kit.json').write_text('{"version":"6.0"}')
            schematic.generate(source/'examples/analog/schematic')
            pdk.install_ldo_bench(source)
            libraries = source/views.LIBRARIES
            libraries.mkdir(parents=True)
            frozen = views.ROOT/'models/lib'
            corner = 'zpdk45_corner.lib'
            (libraries/corner).write_bytes((frozen/corner).read_bytes())
            for name, generator in (('zpdk45_mc.lib', mc_generate),
                                    ('zpdk45_passive.lib', passive_generate)):
                data = generator.render(root=views.ROOT, kit_version=selected).encode('ascii')
                (libraries/name).write_bytes(data)
                self.assertEqual(views._expected_library(name, selected), data)
                self.assertEqual(views._expected_library(name, (5, 5)), (frozen/name).read_bytes())

            views.relocate(source, root/'intact')
            for path in sorted(libraries.iterdir()):
                with self.subTest(library=path.name):
                    data = bytearray(path.read_bytes())
                    data[0] ^= 1
                    path.write_bytes(data)
                    with self.assertRaises(ValueError) as error:
                        views.relocate(source, root/path.name)
                    self.assertEqual(str(error.exception),
                                     f'installed model library differs from the selected kit: {path.name}')
                    data[0] ^= 1
                    path.write_bytes(data)
