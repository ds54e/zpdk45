# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify macro LEF antenna areas against the CDL and OpenROAD."""
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.sram.abstract.check import read_lef
from checks.sram.timing.check import _release_kit
from examples.mixed.converter import io_slew_cells
from generators.digital.liberty.record import digest
from generators.io import active, views
from generators.io.cells import SPECS, build
from generators.klayout.manifest import executable
from generators.klayout.netlist_ref import flatten, number
from generators.klayout.set_version import copy_checkout
from generators.pcells.tapvia import ROOT
from generators.sram import install, lef
from generators.sram.contract import resolve_member
from generators.sram.core.layout import Core, OUTLINE_LAYER
from generators.sram.core.schematic import render
from generators.sram.family import FAMILY

NEW_ANTENNA = re.compile(r'^    ANTENNA(?!DIFFAREA 2 LAYER metal2 ;$).*\n', re.M)
ANTENNA = re.compile(r'^    ANTENNA(GATE|DIFF)AREA (\S+) LAYER (\S+) ;$', re.M)
SRAM = 'ZPDK45_SRAM_4X2'
LEGACY_VERSIONS = (4, 0), (4, 5), (5, 0), (5, 5)


def lef_areas(text):
    areas = {}
    for master, macro in re.findall(r'^MACRO (\S+)\n(.*?)^END \1$', text, re.M | re.S):
        for pin, block in re.findall(r'^  PIN (\S+)\n(.*?)^  END \1$', macro, re.M | re.S):
            entries = tuple((kind, Decimal(value), layer) for kind, value, layer in ANTENNA.findall(block))
            if entries:
                areas[master, pin] = entries
    return areas


def cdl_totals(text, master):
    """Independently sum the emitted total W and explicit junction terms."""
    flat, _ = flatten(text, master)
    gates, junctions = defaultdict(Decimal), defaultdict(Decimal)
    for line in flat.splitlines():
        if line.startswith('M'):
            _, drain, gate, source, _, _, *tokens = line.split()
            dims = {key: number(value) for key, value in (token.upper().split('=') for token in tokens)}
            scale = dims.get('M', 1) * 10**12
            gates[gate] += dims['W'] * dims['L'] * scale
            junctions[source] += dims.get('AS', 0) * scale
            junctions[drain] += dims.get('AD', 0) * scale
    return gates, junctions


def routed_def(length):
    """Connect die terminals to the three gate pins on their LEF access layers."""
    components, pins, nets = [], [], []
    for net, master, pin, x, y, dx, dy, layer, half_width in (
        ('clk', SRAM, 'CLK', 20_000, 3_100_000, 840, 140, 'metal4', 140),
        ('out_data', 'IO_OUT', 'A', 3_100_000, 400_000, 54_000, 1000, 'metal1', 65),
        ('bidir_data', 'IO_BIDIR', 'A', 3_100_000, 800_000, 54_000, 1000, 'metal1', 65),
    ):
        inst = net + '_load'
        components.append(f'- {inst} {master} + FIXED ( {x} {y} ) N ;')
        end_x, end_y = x + dx, y + dy
        start_x = end_x if layer == 'metal4' else end_x - length
        start_y = end_y - length if layer == 'metal4' else end_y
        pins.append(f'- {net} + NET {net} + DIRECTION INPUT + USE SIGNAL + LAYER {layer} '
                    f'( {-half_width} {-half_width} ) ( {half_width} {half_width} ) '
                    f'+ FIXED ( {start_x} {start_y} ) N ;')
        nets.append(f'- {net} ( PIN {net} ) ( {inst} {pin} ) + ROUTED {layer} '
                    f'( {start_x} {start_y} ) ( {end_x} {end_y} ) ;')
    return '\n'.join((
        'VERSION 5.8 ;', 'DIVIDERCHAR "/" ;', 'BUSBITCHARS "[]" ;', 'DESIGN macro_antenna ;',
        'UNITS DISTANCE MICRONS 2000 ;', 'DIEAREA ( 0 0 ) ( 4000000 4000000 ) ;',
        'COMPONENTS 3 ;', *components, 'END COMPONENTS', 'PINS 3 ;', *pins, 'END PINS',
        'NETS 3 ;', *nets, 'END NETS', 'END DESIGN', '',
    ))


class MacroAntennaAreas(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build_dir = ROOT / 'build'
        build_dir.mkdir(exist_ok=True)
        cls.work = Path(cls.enterClassContext(TemporaryDirectory(prefix='macro-antenna-', dir=build_dir)))
        cls.cores = {}
        for member in FAMILY:
            contract = resolve_member(member.master)
            path = cls.work / (member.master + '.gds')
            Core(contract).write_gds(path)
            cls.cores[member.master] = (path, contract, render(contract))
        cls.io_cells = tuple(map(build, SPECS))

    def render_sram(self, master, selected, *, cdl=None):
        path, contract, _ = self.cores[master]
        return lef.generate(path, outline_layer=OUTLINE_LAYER, contract=contract, cdl=cdl, selected=selected)

    def assert_cdl_areas(self, abstract, master, cdl, expected, layer, *, pad=None):
        gates, junctions = cdl_totals(cdl, master)
        want = {}
        for pin, values in expected.items():
            measured = gates[pin], junctions[pin]
            self.assertEqual(measured, tuple(map(Decimal, values)), (master, pin))
            want[master, pin] = tuple((kind, area, layer)
                                      for kind, area in zip(('GATE', 'DIFF'), measured) if area > 0)
        if pad:
            want[master, pad] = (('DIFF', Decimal(2), 'metal2'),)
        self.assertEqual(lef_areas(abstract), want)

    def test_sram_cdl_areas(self):
        clocks = ('0.42', '0.48', '0.60')
        outputs = (('0.02', '0.0535'), ('0', '0.208'), ('0', '0.208'))
        for member, clock, output in zip(FAMILY, clocks, outputs):
            with self.subTest(master=member.master):
                _, contract, cdl = self.cores[member.master]
                expected = {'CLK': (clock, '0')}
                for port in ('CS', 'WE', 'A', 'DIN'):
                    expected.update((pin, ('0', '0.052')) for pin in contract.port_bits[port])
                expected.update((pin, output) for pin in contract.port_bits['DOUT'])
                self.assert_cdl_areas(self.render_sram(member.master, (6, 0)),
                                      member.master, cdl, expected, 'metal4')

    def test_rebound_clock_load_moves_area(self):
        _, _, original = self.cores[SRAM]
        changed = original.replace('Xphase1 CLK CK1 ', 'Xphase1 CS CK1 ', 1)
        self.assertNotEqual(changed, original)
        before = lef_areas(self.render_sram(SRAM, (6, 0)))
        after = lef_areas(self.render_sram(SRAM, (6, 0), cdl=changed))
        self.assertEqual(after[SRAM, 'CS'][1:], before[SRAM, 'CS'])
        self.assertEqual(after[SRAM, 'CS'][0][0::2], ('GATE', 'metal4'))
        self.assertGreater(after[SRAM, 'CS'][0][1], 0)
        self.assertEqual(before[SRAM, 'CLK'][0][1] - after[SRAM, 'CLK'][0][1],
                         after[SRAM, 'CS'][0][1])

    def test_io_cdl_areas(self):
        expected = {
            'IO_OUT': {'A': ('0.08', '0')},
            'IO_BIDIR': {'A': ('0.08', '0'), 'OE': ('0.06', '0'), 'Y': ('0', '0.172')},
            'IO_IN': {'Y': ('0', '0.172')},
        }
        with patch.object(views, 'kit_version', return_value=(6, 0)):
            for name, pins in expected.items():
                with self.subTest(master=name):
                    cell = build(name)
                    self.assert_cdl_areas(views.lef((cell,)), name, views.cdl(cell), pins, 'metal1', pad='PAD')
            self.assertEqual(lef_areas(views.lef((build('IO_ANA'),))),
                             {('IO_ANA', 'ANA'): (('DIFF', Decimal(2), 'metal2'),)})

    def test_legacy_projections_preserve_lef_bytes(self):
        # Isolate antenna output from the separate supply-pin geometry projection.
        with (patch.object(views, 'kit_version', return_value=(6, 0)),
              patch.object(views, 'wide_spacing_tiers', return_value={})):
            updated_io = views.lef(self.io_cells)
        updated_sram = {master: self.render_sram(master, (6, 0)) for master in self.cores}
        for selected in LEGACY_VERSIONS:
            with self.subTest(selected=selected), patch.object(views, 'kit_version', return_value=selected):
                self.assertEqual(views.lef(self.io_cells), NEW_ANTENNA.sub('', updated_io))
                for master, updated in updated_sram.items():
                    self.assertEqual(self.render_sram(master, selected), NEW_ANTENNA.sub('', updated), master)

    def test_banked_install_uses_composite_cdls(self):
        with patch.object(views, 'kit_version', return_value=(6, 0)):
            active.install(self.work)
        library = self.work / 'libs.ref' / active.LIBRARY
        combined = lef_areas((library / 'lef' / (active.LIBRARY + '.lef')).read_text())
        for name, pins in (
            ('IO_BIDIR_C', {'A': ('0.08', '0'), 'OE': ('0.06', '0'), 'Y': ('0', '0.172')}),
            ('IO_OUT_IO', {'A': ('0.36', '0')}),
            ('IO_DOWN', {'A': ('0.18', '0')}),
        ):
            with self.subTest(master=name):
                abstract = (library / 'lef' / (name + '.lef')).read_text()
                cdl = (library / 'cdl' / (name + '.cdl')).read_text()
                self.assert_cdl_areas(abstract, name, cdl, pins, 'metal1',
                                      pad='PAD' if name != 'IO_DOWN' else None)
                self.assertEqual({key: value for key, value in combined.items() if key[0] == name},
                                 lef_areas(abstract))
        with patch.object(views, 'kit_version', return_value=(6, 0)):
            io_slew_cells.install(self.work)
        revised = lef_areas((library / 'lef' / (active.LIBRARY + '.lef')).read_text())
        self.assertIn(('IO_OUT_IO', 'A'), combined)
        self.assertNotIn(('IO_OUT_IO', 'A'), revised)
        self.assertIn(('IO_UP', 'Y'), combined)
        self.assertNotIn(('IO_UP', 'Y'), revised)
        self.assertEqual(revised['IO_DOWN', 'A'], combined['IO_DOWN', 'A'])
        self.assert_cdl_areas((library / 'lef' / 'IO_UP.lef').read_text(), 'IO_UP',
                              (library / 'cdl' / 'IO_UP.cdl').read_text(), {'A': ('0.009', '0')}, 'metal1')

    def test_install_checks_resealed_antenna_mutation(self):
        import json

        kit = self.work / 'kit'
        _release_kit(kit)
        (kit / 'tech/kit.json').write_text('{"version":"6.0"}\n')
        library = install.install_views(kit)
        _, paths = install.verify_views(kit)
        abstract = next(path for path in paths if path.suffix == '.lef')
        self.assertEqual(abstract.read_text(), self.render_sram(SRAM, (6, 0)))
        read_lef(abstract, 2000)
        # The sealed area is checked against a regenerated outline. Give the
        # isolated verifier a clean copy of its layout code and technology data.
        code = copy_checkout(ROOT, self.work / 'verifier code')
        relocated = kit.rename(self.work / 'relocated kit')
        result = subprocess.run(
            [sys.executable, '-I', '-B', '-c',
             'import sys\nsys.path.insert(0, sys.argv[1])\n'
             'from generators.sram.install import verify_views\nverify_views(sys.argv[2])',
             str(code), str(relocated)],
            cwd=code, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        abstract = relocated / abstract.relative_to(kit)
        library = relocated / library.relative_to(kit)
        original = abstract.read_text()
        abstract.write_text(original.replace('ANTENNAGATEAREA 0.42', 'ANTENNAGATEAREA 0.43', 1))
        record_path = library / 'views.json'
        record = json.loads(record_path.read_text())
        record['files'][abstract.relative_to(library).as_posix()] = digest(abstract.read_bytes())
        record_path.write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError, 'pin CLK: antenna areas'):
            install.verify_views(relocated)

    def test_openroad_reports_routed_violations(self):
        openroad = shutil.which(executable('openroad')) or shutil.which('openroad')
        if openroad is None:
            self.skipTest('OpenROAD is unavailable')

        from generators.digital.stdcells.lef import generate as std_lef
        from generators.digital.techlef.generate import generate as tech_lef

        (self.work / 'tech.lef').write_text(tech_lef())
        (self.work / 'std.lef').write_text(std_lef())
        io = {cell.name: cell for cell in self.io_cells}
        for name, selected, length, count in (
            ('long', (6, 0), 3_000_000, 3),
            ('short', (6, 0), 10_000, 0),
            ('legacy', (5, 5), 3_000_000, 0),
        ):
            with self.subTest(case=name), patch.object(views, 'kit_version', return_value=selected):
                (self.work / 'io.lef').write_text(views.lef(io.values()))
                read_sram = []
                for master in self.cores:
                    (self.work / (master + '.lef')).write_text(self.render_sram(master, selected))
                    read_sram.append(f'read_lef {master}.lef')
                (self.work / 'routed.def').write_text(routed_def(length))
                script = self.work / 'antenna.tcl'
                script.write_text('\n'.join((
                    'read_lef -tech tech.lef', 'read_lef std.lef', *read_sram, 'read_lef io.lef',
                    'read_def routed.def',
                    f'puts "VIOLATIONS [check_antennas -verbose -report_file {name}.rpt]"', '',
                )))
                result = subprocess.run([openroad, '-exit', script.name], cwd=self.work,
                                        capture_output=True, text=True, timeout=60)
                log = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, log)
                self.assertNotRegex(log, r'(?im)^\s*(?:\[)?(?:warning|error)\b')
                self.assertIn(f'VIOLATIONS {count}', log.splitlines(), log)
                report = (self.work / (name + '.rpt')).read_text()
                self.assertEqual(report.count('(VIOLATED)'), count, report)
                if count:
                    for net, pin in (('clk', 'CLK'), ('out_data', 'A'), ('bidir_data', 'A')):
                        self.assertRegex(report, rf'Net: {net}\n\s+Pin:\s+{net}_load/{pin}\b')
