# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the release boundary and domain audit on emitted banked IO views."""
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import klayout.db as db

from generators.io import active, liberty_v16 as lib, segmented, views
from generators.klayout.netlist_ref import subcircuits


# Digest of the bytes emitted by the unmodified release branch for the inputs below.
LEGACY_SHA256 = '347dbdc0a99090a20f552711721119c4936d17ad1e6512aff040f950a397234e'
COMPOSITES = ('IO_IN_IO_COMPOSITE', 'IO_OUT_IO_COMPOSITE', 'IO_BIDIR_IO_COMPOSITE')


class SegmentedIOTests(unittest.TestCase):
    def test_catalog_requires_two_banks(self):
        low, high = segmented.BANKS
        for banks in (None, (), (low,), (low, high, high), (low, object())):
            with self.subTest(banks=banks), self.assertRaisesRegex(ValueError, 'two Bank objects'):
                segmented.catalog(banks)

    def test_catalog_requires_finite_positive_ordered_voltages(self):
        low, high = segmented.BANKS
        for v in (float('nan'), float('inf'), -1.8, 0.0, True, False, '1.8'):
            for banks in ((replace(low, nominal_v=v), high), (low, replace(high, nominal_v=v))):
                with self.subTest(banks=banks), self.assertRaisesRegex(ValueError, 'voltages'):
                    segmented.catalog(banks)
        for v in (low.nominal_v, 0.5):
            with self.subTest(high_v=v), self.assertRaisesRegex(ValueError, 'voltages'):
                segmented.catalog((low, replace(high, nominal_v=v)))

    def test_segmented_views_follow_their_own_pins_and_sites(self):
        low, high = segmented.BANKS
        custom_low = segmented.Bank('CORE', 'UP', 'LRET', 1)
        custom_high = segmented.Bank('IO', 'HPOWER', 'HRET', 2)
        banks_by_name = {
            'default': {},
            'custom': {'banks': (replace(low, name='LO'), replace(high, name='HI'))},
            'colliding_pads': {'banks': (custom_low, custom_high)},
            'colliding_breakers': {'banks': (replace(custom_low, name='C'), custom_high)},
        }
        root = Path(self.enterContext(TemporaryDirectory()))
        for label, kwargs in banks_by_name.items():
            with self.subTest(label=label):
                out = root / label
                cells = segmented.emit(out, **kwargs)
                self.assertEqual(len(cells), 14)
                lef = (out / 'lef' / f'{segmented.LIBRARY}.lef').read_text()
                cdl = (out / 'cdl' / f'{segmented.LIBRARY}.cdl').read_text()
                definitions, _ = subcircuits(cdl)
                self.assertEqual(set(definitions), {name.lower() for name in cells})
                self.assertEqual(set(re.findall(r'^MACRO (\w+)$', lef, re.M)), set(cells))
                for name, cell in cells.items():
                    layout = db.Layout()
                    layout.read(str(out / 'gds' / f'{name}.gds'))
                    self.assertEqual([top.name for top in layout.top_cells()], [name])
                    pins = [pin.name for pin in cell.terminals]
                    self.assertEqual(definitions[name.lower()][1], pins)
                    macro = lef.split(f'MACRO {name}\n', 1)[1].split(f'\nEND {name}\n', 1)[0]
                    self.assertEqual(re.findall(r'^  PIN (\w+)\n    DIRECTION INOUT ;$', macro, re.M), pins)
                    site = views.CORNER_SITE if name.startswith('IO_CORNER_') else views.SITE
                    self.assertIn(f'  SITE {site} ;', macro)

    def test_direction_rejects_unknown_catalog_pin(self):
        with self.assertRaisesRegex(ValueError, 'IO_UP.*MISSING'):
            views.direction('IO_UP', 'MISSING')


class BankedIOCrossViewDomainsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.verilog = '\n'.join(map(active.logic_view, active.LOGIC))
        cls.grid = lib.SMOKE_GRID
        cls.provenance = dict(frozen_sha='a'*40, thkox_sha256='b'*64, rc_corner='typ', core_corner='tt',
                              ngspice_version='44.2', tool_lock_sha256='c'*64,
                              decks={cell: {'layout_sha256': 'd'*64} for cell in lib.ROLES})
        cls.rows = []
        for index, slew, load in lib.points(cls.grid):
            value = index + slew / 10 + load / 10
            metrics = dict.fromkeys((*lib.METRICS, *lib.AUX_METRICS), value)
            metrics['peak_thin_voltage_v'] = 1.0
            cls.rows.append([index, slew, load, metrics])

    def emit(self, version=None):
        return lib.emit(lib.Conditions(), self.grid, self.provenance, self.rows, kit_version=version)

    def change_cell(self, text, cell, old, new):
        before, marker, after = text.partition(f'\n  cell ({cell}) {{')
        self.assertTrue(marker)
        block, next_cell, rest = after.partition('\n  cell (')
        self.assertIn(old, block)
        return before + marker + block.replace(old, new, 1) + next_cell + rest

    def test_earlier_liberty_bytes(self):
        for version in ((4, 5), (5, 0), (5, 5), (5, 99)):
            with self.subTest(version=version):
                self.assertEqual(sha256(self.emit(version).encode()).hexdigest(), LEGACY_SHA256)
        with patch.object(lib.release, 'kit_version', return_value=(4, 5)):
            self.assertEqual(self.emit(), self.emit((4, 5)))

    def test_release_six_names_and_domains(self):
        text = self.emit((6, 0))
        self.assertEqual(re.findall(r'^  cell \((\w+)\)', text, re.M), ['IO_UP', 'IO_DOWN', *COMPOSITES])
        names = zip(COMPOSITES, ('IO_IN_IO', 'IO_OUT_IO', 'IO_BIDIR_IO'), strict=True)
        legacy_names = dict(names)
        restored = re.sub(r'(^  cell \()(\w+)(\))',
                          lambda m: m[1] + legacy_names.get(m[2], m[2]) + m[3], text, flags=re.M)
        restored, areas = re.subn(r'(^  cell \(\w+\) \{\n)    area : \d+\.\d{6};\n',
                                  r'\1', restored, flags=re.M)
        self.assertEqual(areas, len(lib.ROLES))
        self.assertEqual(restored, self.emit((4, 5)))
        lib.audit_cross_view_domains(self.verilog, text)
        self.assertEqual(self.emit((6, 1)), text)
        with patch.object(lib.release, 'kit_version', return_value=(6, 0)):
            self.assertEqual(self.emit(), text)

    def test_legacy_pad_name_is_rejected(self):
        with self.assertRaisesRegex(ValueError, r'IO_IN_IO: Liberty supply rails.*VDDC.*VSSC'):
            lib.audit_cross_view_domains(self.verilog, self.emit((4, 5)))

    def test_swapped_shifter_pin_domain_is_rejected(self):
        text = self.change_cell(self.emit((6, 0)), 'IO_UP',
                                'related_power_pin : VDDC;', 'related_power_pin : VDDIO;')
        with self.assertRaisesRegex(ValueError, r'IO_UP pin A:.*VDDC.*VDDIO'):
            lib.audit_cross_view_domains(self.verilog, text)

    def test_composite_requires_both_banks_and_all_pin_domains(self):
        cell = 'IO_BIDIR_IO_COMPOSITE'
        text = self.emit((6, 0))
        for old, new, diagnostic in (
            ('pg_pin (VSSC)', 'pg_pin (VSS)', 'Liberty supply rails.*VSSC'),
            ('related_power_pin : VDDIO;', 'related_power_pin : VDDC;', 'pin PAD:.*VDDIO.*VDDC'),
            ('pin (OE)', 'pin (ENABLE)', 'Liberty signal pins.*OE.*ENABLE'),
            ('related_ground_pin : VSSC;', '', 'pin A:.*VSSC.*None'),
        ):
            with self.subTest(old=old), self.assertRaisesRegex(ValueError, f'{cell}.*{diagnostic}'):
                lib.audit_cross_view_domains(self.verilog, self.change_cell(text, cell, old, new))

    def test_composite_name_cannot_be_a_verilog_master(self):
        verilog = self.verilog.replace('module IO_IN_IO(', 'module IO_IN_IO_COMPOSITE(')
        with self.assertRaisesRegex(ValueError, r'IO_IN_IO_COMPOSITE:.*collides.*VDDIO.*VSSIO'):
            lib.audit_cross_view_domains(verilog, self.emit((6, 0)))

    def test_release_six_emission_checks_verilog_ports(self):
        logic_view = active.logic_view

        def extra_shifter_port(cell):
            text = logic_view(cell)
            return text.replace('A, Y);', 'A, Y, EXTRA);\n  inout EXTRA;') if cell == 'IO_UP' else text

        with patch.object(active, 'logic_view', side_effect=extra_shifter_port):
            with self.assertRaisesRegex(ValueError, 'IO_UP: Verilog ports.*EXTRA'):
                self.emit((6, 0))
