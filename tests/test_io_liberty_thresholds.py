# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check banked IO Liberty areas, thresholds and timing-tool readback."""
from hashlib import sha256
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.digital.tools.check import clean
from checks.io import liberty_v16_check as readback, v16_release_bridge as bridge
from env.check_tools import guarded_run
from generators.io import active, liberty_v16 as lib, views
from generators.klayout.manifest import executable
from tools.utility_cells import ScanChainError, _SCAN_EXAMPLE, verify_scan_chain

CELLS = {
    'IO_UP': 'IO_UP',
    'IO_DOWN': 'IO_DOWN',
    'IO_IN_IO': 'IO_IN_IO_COMPOSITE',
    'IO_OUT_IO': 'IO_OUT_IO_COMPOSITE',
    'IO_BIDIR_IO': 'IO_BIDIR_IO_COMPOSITE',
}


class BankedIOAreaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        grid = lib.SMOKE_GRID
        provenance = dict(frozen_sha='a'*40, thkox_sha256='b'*64, rc_corner='typ', core_corner='tt',
                          ngspice_version='44.2', tool_lock_sha256='c'*64,
                          decks={cell: {'layout_sha256': 'd'*64} for cell in lib.ROLES})
        metrics = dict.fromkeys((*lib.METRICS, *lib.AUX_METRICS), 1.0)
        rows = [(*point, metrics) for point in lib.points(grid)]
        cls.liberty = lib.emit(lib.Conditions(), grid, provenance, rows, kit_version=(6, 0))

    def test_liberty_area_matches_lef_size(self):
        work = Path(self.enterContext(TemporaryDirectory()))
        with patch.object(views, 'kit_version', return_value=(6, 0)):
            active.install(work)
        lef = work/'libs.ref'/active.LIBRARY/'lef'
        areas = dict(re.findall(r'^  cell \((\w+)\) \{\n    area : ([\d.]+);$', self.liberty, re.M))
        self.assertEqual(areas.keys(), set(CELLS.values()))
        for master, timing_cell in CELLS.items():
            with self.subTest(cell=timing_cell):
                self.assertEqual(lib.composite_cell_name(master, kit_version=(6, 0)), timing_cell)
                macro = (lef/f'{master}.lef').read_text().split(f'MACRO {master}\n', 1)[1]
                width, height = map(float, re.search(r'^  SIZE ([\d.]+) BY ([\d.]+) ;$', macro, re.M).groups())
                area = float(areas[timing_cell])
                self.assertGreater(area, 0)
                self.assertAlmostEqual(area, width * height, delta=1e-4)
        self.assertAlmostEqual(float(areas['IO_UP']), 204.01, places=2)
        self.assertAlmostEqual(float(areas['IO_DOWN']), 1625.23, places=2)

    @unittest.skipUnless(shutil.which(executable('yosys')), 'Pinned Yosys is unavailable')
    def test_yosys_stat_reports_area_for_every_cell(self):
        work = Path(self.enterContext(TemporaryDirectory()))
        (work/'io.lib').write_text(self.liberty)
        shutil.copyfile(lib.ROOT/'liberty/zpdk45_std__tt_1p00V_27C__max.lib', work/'std.lib')
        (work/'area.v').write_text('''module shifters(input a, output [2:0] y);
  IO_UP up(.A(a), .Y(y[0]));
  IO_DOWN down(.A(a), .Y(y[1]));
  INV_X1 inv(.A(a), .Y(y[2]));
endmodule
module pads(input a, inout pad, output [2:0] y);
  IO_IN_IO_COMPOSITE io_in(.PAD(pad), .Y(y[0]));
  IO_OUT_IO_COMPOSITE io_out(.A(a), .PAD(y[1]));
  IO_BIDIR_IO_COMPOSITE io_bidir(.A(a), .OE(a), .PAD(pad), .Y(y[2]));
endmodule
''')
        script = ('read_liberty -lib std.lib; read_liberty -lib io.lib; '
                  'read_verilog area.v; hierarchy -check; stat -liberty std.lib -liberty io.lib')
        result = subprocess.run([executable('yosys'), '-Q', '-T', '-p', script], cwd=work,
                                capture_output=True, text=True, timeout=30)
        log = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, log)
        self.assertNotRegex(log, r'Area for cell type .* is unknown!')
        for module, expected in (('shifters', 1830.302450), ('pads', 10800.0)):
            with self.subTest(module=module):
                area = re.search(rf"Chip area for module '\\{module}':\s+([\d.]+)", log)
                self.assertIsNotNone(area, log)
                self.assertAlmostEqual(float(area[1]), expected, delta=1e-4)


THRESHOLDS = {'input': ('input_threshold', 50), 'output': ('output_threshold', 50),
              'lower': ('slew_lower_threshold', 10), 'upper': ('slew_upper_threshold', 90)}
EDGES = ('rise', 'fall')
STANDARD_LINES = [f'  {name}_pct_{edge} : {value};'
                  for name, value in THRESHOLDS.values() for edge in EDGES]


class LibertyThresholdTests(unittest.TestCase):
    def setUp(self):
        self.cfg = lib.Conditions()
        self.provenance = dict(frozen_sha=self.cfg.frozen_sha, thkox_sha256=lib.THKOX_SHA256,
                               rc_corner=self.cfg.rc_corner, core_corner=self.cfg.core_corner,
                               ngspice_version=lib.NGSPICE_VERSION, tool_lock_sha256='0'*64, decks={})
        metrics = dict.fromkeys((*lib.METRICS, *lib.AUX_METRICS), 1)
        rows = [(*point, metrics) for point in lib.points(lib.SMOKE_GRID)]
        self.fixed = lib.emit(self.cfg, lib.SMOKE_GRID, self.provenance, rows)

    def test_validator_readback(self):
        self.assertLessEqual(set(STANDARD_LINES), set(self.fixed.splitlines()))
        self.assertNotRegex(self.fixed, r'_(?:rise|fall)_pct\b')
        broken = self.fixed.replace('input_threshold_pct_rise', 'input_threshold_rise_pct')
        with TemporaryDirectory() as work:
            path = Path(work)/'candidate.lib'
            path.write_text(self.fixed, encoding='utf-8')
            self.assertEqual(readback.read_library(path, self.cfg, self.provenance).grid, lib.SMOKE_GRID)
            path.write_text(broken, encoding='utf-8')
            with self.assertRaisesRegex(readback.EvidenceError, 'thresholds'):
                readback.read_library(path, self.cfg, self.provenance)
        expected = {f'{key}_{edge}': value for key, (_, value) in THRESHOLDS.items() for edge in EDGES}
        self.assertEqual(bridge._thresholds(bridge._parse_library(self.fixed).attrs), expected)
        with self.assertRaisesRegex(ValueError, 'non-standard threshold attribute: input_threshold_rise_pct'):
            bridge._thresholds(bridge._parse_library(broken).attrs)

    def test_threshold_values_are_compared_numerically_like_the_bridge(self):
        line = '  input_threshold_pct_rise : 50;'
        self.assertIn(line, self.fixed)
        for value, accepted in (('50.0', True), ('50.00', True), ('50.1', False), ('nan', False),
                                ('abc', False), ('5_0', False)):
            with self.subTest(value=value):
                text = self.fixed.replace(line, f'  input_threshold_pct_rise : {value};')
                if accepted:
                    self.assertEqual(self._read(text, self.provenance).grid, lib.SMOKE_GRID)
                    self.assertEqual(bridge._thresholds(bridge._parse_library(text).attrs)['input_rise'], 50)
                else:
                    with self.assertRaisesRegex(readback.EvidenceError, 'thresholds'):
                        self._read(text, self.provenance)
        for name, number in THRESHOLDS.values():
            for edge in EDGES:
                with self.subTest(name=name, edge=edge):
                    standard = f'  {name}_pct_{edge} : {number};'
                    self.assertEqual(self._read(self.fixed.replace(standard, f'  {name}_pct_{edge} : {number}.0;'),
                                                self.provenance).grid, lib.SMOKE_GRID)
                    with self.assertRaisesRegex(readback.EvidenceError, 'thresholds'):
                        self._read(self.fixed.replace(standard + '\n', ''), self.provenance)

    def _bridge_fixture(self):
        provenance = dict(frozen_sha=self.cfg.frozen_sha, thkox_sha256='b'*64, rc_corner=self.cfg.rc_corner,
                          core_corner=self.cfg.core_corner, ngspice_version='44.2', tool_lock_sha256='c'*64,
                          decks={cell: {'layout_sha256': 'd'*64} for cell in lib.ROLES})
        metrics = dict.fromkeys((*lib.METRICS, *lib.AUX_METRICS), 1.0)
        metrics['peak_thin_voltage_v'] = 0.0
        text = lib.emit(self.cfg, lib.SMOKE_GRID, provenance,
                        [(*point, metrics) for point in lib.points(lib.SMOKE_GRID)], kit_version=(1, 6))
        record = dict(provenance=provenance, rails_v=self.cfg.rails(), temperature_c=self.cfg.temp,
                      grid=[list(axis) for axis in lib.SMOKE_GRID], arcs=[list(arc) for arc in lib.ARCS],
                      peak_thin_voltage_v=0.0)
        return provenance, text, record

    def _normalize(self, text, record):
        return bridge.normalize_liberty(text, record | dict(liberty_sha256=sha256(text.encode()).hexdigest()))

    def _read(self, text, provenance):
        with TemporaryDirectory() as work:
            path = Path(work)/'candidate.lib'
            path.write_text(text, encoding='utf-8')
            return readback.read_library(path, self.cfg, provenance)

    def test_split_value_tokens_rejected_by_both_readers(self):
        provenance, fixed, record = self._bridge_fixture()
        for name, number in THRESHOLDS.values():
            for edge in EDGES:
                key = f'{name}_pct_{edge}'
                line = f'{key} : {number};'
                self.assertEqual(fixed.count(line), 1)
                tens = number // 10
                for token, valid in ((str(number), True), (f'{number}.0', True), (f'{tens}.0e1', True),
                                     (f'{tens} 0.0', False), (f'{tens} /* split */ 0e0', False),
                                     (f'{number} 0e-1', False)):
                    with self.subTest(key=key, token=token):
                        text = fixed.replace(line, f'{key} : {token};')
                        if valid:
                            self.assertEqual(self._read(text, provenance).grid, lib.SMOKE_GRID)
                            self._normalize(text, record)
                        else:
                            with self.assertRaisesRegex(readback.EvidenceError, 'thresholds'):
                                self._read(text, provenance)
                            with self.assertRaisesRegex(ValueError, 'expected one value token'):
                                self._normalize(text, record)
        # Nominal and operating conditions share the same joined-token hazard.
        for line in ('  nom_process : 1.0;', '  nom_temperature : 25.0;', '    process : 1.0;', '    temperature : 25.0;'):
            self.assertEqual(fixed.count(line), 1, line)
            value = line.split(': ')[1]
            for token in (value[:-1].replace('.', ' ') + ';', '1 /* split */ .0;'):
                with self.subTest(line=line, token=token):
                    with self.assertRaises(readback.EvidenceError):
                        self._read(fixed.replace(line, line.split(': ')[0] + ': ' + token), provenance)

    def test_non_ascii_or_padded_numerals_rejected(self):
        # Review r3: padded/escaped/full-width scalars were read as 10% by Python but 20% by OpenSTA.
        provenance, fixed, _ = self._bridge_fixture()
        for name, number in THRESHOLDS.values():
            for edge in EDGES:
                key = f'{name}_pct_{edge}'
                line = f'{key} : {number};'
                tens, ones = divmod(number, 10)
                wide = ''.join(chr(0xff10 + int(digit)) for digit in f'{number}') + '.\uff10'
                for token in (f'"{number}.0 "', f'" {number}.0"', f'"{number}\\n"', f'"{tens}\\{ones}.0"', f'"{wide}"', wide,
                              f'\\{number}.0', f'\\ {number}.0', f'"{number}.0" ', f'0x{number}', f'"nan"', f'"{number}_0"'):
                    with self.subTest(key=key, token=token):
                        text = fixed.replace(line, f'{key} : {token};')
                        if token == f'"{number}.0" ':
                            self.assertEqual(self._read(text, provenance).grid, lib.SMOKE_GRID)
                        else:
                            with self.assertRaisesRegex(readback.EvidenceError, 'thresholds'):
                                self._read(text, provenance)
        for line in ('  nom_process : 1.0;', '  nom_temperature : 25.0;', '    process : 1.0;', '    temperature : 25.0;'):
            value = line.split(': ')[1]
            for token in (f'"{value[:-1]} "', '"\uff11.0";'):
                with self.subTest(line=line, token=token):
                    with self.assertRaises(readback.EvidenceError):
                        self._read(fixed.replace(line, line.split(': ')[0] + ': ' + token.rstrip(';') + ';'), provenance)

    def test_quoted_leading_plus_rejected(self):
        for name, number in THRESHOLDS.values():
            for edge in EDGES:
                key = f'{name}_pct_{edge}'
                for token in (f'"+{number}.0"', f'"+{number}"', f'"+{number // 10}e1"'):
                    with self.subTest(key=key, token=token):
                        text = self.fixed.replace(f'{key} : {number};', f'{key} : {token};')
                        with self.assertRaisesRegex(readback.EvidenceError, 'thresholds'):
                            self._read(text, self.provenance)
        for prefix in ('  nom_', '    '):
            for key, value in (('process', 1.0), ('voltage', self.cfg.v_core), ('temperature', 25.0)):
                attr = f'{prefix}{key} : '
                line = f'{attr}{value};'
                with self.subTest(line=line):
                    self.assertEqual(self.fixed.count(line), 1)
                    with self.assertRaisesRegex(readback.EvidenceError, 'conditions'):
                        self._read(self.fixed.replace(line, f'{attr}"+{value}";'), self.provenance)

    def test_ascii_numeral_forms_agree_with_opensta(self):
        if shutil.which(executable('sta')) is None:
            self.skipTest('pinned OpenSTA is unavailable')
        provenance, fixed, record = self._bridge_fixture()
        with TemporaryDirectory() as work:
            root = Path(work)
            (root/'read.tcl').write_text('read_liberty candidate.lib\nsta::write_liberty zpdk45_io_v16 out.lib\n')
            for name, number in THRESHOLDS.values():
                for edge in EDGES:
                    key = f'{name}_pct_{edge}'
                    for token in (f'{number}', f'{number}.0', f'{number // 10}.0e1', f'"{number}.0"',
                                  f'+{number}.0', f'"{number // 10}e+1"'):
                        with self.subTest(key=key, token=token):
                            text = fixed.replace(f'{key} : {number};', f'{key} : {token};')
                            self.assertEqual(self._read(text, provenance).grid, lib.SMOKE_GRID)
                            self._normalize(text, record)
                            (root/'candidate.lib').write_text(text, encoding='utf-8')
                            (root/'out.lib').unlink(missing_ok=True)
                            result = guarded_run([shutil.which(executable('sta')), '-exit', 'read.tcl'], cwd=root,
                                                 operation='OpenSTA Liberty readback', capture_output=True, text=True, timeout=30)
                            self.assertTrue(clean(result, allow_readline=True), result.stdout + result.stderr)
                            seen = re.search(rf'\b{key}\s*:\s*([^;]+);', (root/'out.lib').read_text())
                            self.assertEqual(float(seen[1]), number)

    def test_legacy_alias_controls(self):
        provenance, fixed, record = self._bridge_fixture()
        self.assertEqual(self._read(fixed, provenance).grid, lib.SMOKE_GRID)
        self.assertIn(self.cfg.core_corner, self._normalize(fixed, record))
        standard = '  input_threshold_pct_rise : 50;'
        legacy = '  input_threshold_rise_pct : 80;'
        self.assertIn(standard, fixed)
        controls = {'legacy-only': fixed.replace(standard, legacy.replace('80', '50')),
                    'conflicting': fixed.replace(standard, standard + '\n' + legacy)}
        for edge in EDGES:
            for name, _ in THRESHOLDS.values():
                controls[f'{name}_{edge}'] = fixed.replace(
                    f'  {name}_pct_{edge} :', f'  {name}_{edge}_pct : 50;\n  {name}_pct_{edge} :')
        for label, text in controls.items():
            with self.subTest(control=label):
                with self.assertRaisesRegex(ValueError, 'non-standard threshold attribute'):
                    self._normalize(text, record)
                with self.assertRaisesRegex(readback.EvidenceError, 'non-standard attribute names'):
                    self._read(text, provenance)

    def test_pin_override_rejected_by_both_readers(self):
        provenance, fixed, record = self._bridge_fixture()
        pin = '    pin (A) {\n'
        names = sorted(readback.PIN_OVERRIDES)
        self.assertEqual(len(names), 20)
        self.assertEqual(readback.PIN_OVERRIDES, bridge._PIN_OVERRIDES)
        self.assertIn(pin, fixed)
        for name in names:
            for label, injected in (('attribute', f'      {name} : 80;\n'), ('group', f'      {name} (x) {{ }}\n')):
                text = fixed.replace(pin, pin + injected, 1)
                with self.subTest(name=name, form=label):
                    with self.assertRaisesRegex(ValueError, 'unexpected threshold'):
                        self._normalize(text, record)
                    with self.assertRaisesRegex(readback.EvidenceError, r'IO_UP\.A: unexpected threshold'):
                        self._read(text, provenance)
        # A comment mentioning an override is not an override.
        self.assertEqual(self._read(fixed.replace(pin, pin + '      /* input_threshold_rise_pct : 80; */\n', 1),
                                    provenance).grid, lib.SMOKE_GRID)

    def test_opensta_readback(self):
        sta = shutil.which(executable('sta'))
        if sta is None:
            self.skipTest('pinned OpenSTA is unavailable')
        broken = re.sub(r'(threshold)_pct_(rise|fall)', r'\1_\2_pct', self.fixed)
        # OpenSTA can silently default missing thresholds. Check its parsed values.
        with TemporaryDirectory() as work:
            for name, source in (('fixed', self.fixed), ('broken', broken)):
                root = Path(work)
                (root/f'{name}.lib').write_text(source, encoding='utf-8')
                script = (f'read_liberty {name}.lib\nsta::write_liberty zpdk45_io_v16 {name}-readback.lib\n'
                          f'set fd [open {name}-readback.lib]\nset parsed [split [read $fd] "\\n"]\nclose $fd\n'
                          'foreach line {' + ' '.join(f'{{{line}}}' for line in STANDARD_LINES) + '} {\n'
                          '    if {$line ni $parsed} { error "threshold readback mismatch: $line" }\n}\n')
                (root/'read.tcl').write_text(script, encoding='utf-8')
                result = guarded_run([sta, '-exit', 'read.tcl'], cwd=root, operation='OpenSTA Liberty readback',
                                     capture_output=True, text=True, timeout=30)
                output = result.stdout + result.stderr
                if name == 'fixed':
                    self.assertTrue(clean(result, allow_readline=True), output)
                else:
                    self.assertRegex(output, r'(?m)^Error: .*threshold readback mismatch: .*slew_lower_threshold_pct_rise')

    def test_opensta_bidir_self_read(self):
        if shutil.which(executable('sta')) is None:
            self.skipTest('pinned OpenSTA is unavailable')
        with TemporaryDirectory() as work:
            root = Path(work)
            path = root/'candidate.lib'
            path.write_text(self.fixed, encoding='utf-8')
            parsed = readback.read_library(path, self.cfg, self.provenance)
            readback.opensta(path, root/'sta', parsed)
            output = (root/'sta'/'opensta.log').read_text()
        self.assertIn('SELF_READ 1\nStartpoint: bidir_a (input port)\nEndpoint: bidir_y (output port)', output)
        self.assertRegex(output, r'(?s)u_bidir/A .*?u_bidir/PAD .*?u_bidir/Y ')
        self.assertIn('SELF_READ 0\nNo paths found.\nEND_SELF_READ', output)


class ScanClockTests(unittest.TestCase):
    def test_scan_clock_connections(self):
        self.assertEqual(verify_scan_chain(_SCAN_EXAMPLE),
                         dict(chain=['head', 'tail'], clock_gates=['clock_gate']))
        faults = (
            ('.CLK(gated), .Q(carry)', ".CLK(1'b0), .Q(carry)", r'head\.CLK is tied to a constant'),
            ('.CK(CK)', ".CK(1'b0)", r'clock_gate\.CK is tied to a constant'),
            ('.CLK(gated)', '.CLK(CK)', r'clock_gate\.GCK does not drive a clock input'),
        )
        for old, new, diagnostic in faults:
            with self.subTest(connection=new), self.assertRaisesRegex(ScanChainError, diagnostic):
                verify_scan_chain(_SCAN_EXAMPLE.replace(old, new))
