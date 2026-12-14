# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify banked IO threshold names against both validators and OpenSTA."""
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
import unittest

from checks.digital.tools.check import clean
from checks.io import liberty_v16_check as readback, v16_release_bridge as bridge
from env.check_tools import guarded_run
from generators.io import liberty_v16 as lib
from generators.klayout.manifest import executable
from tools.utility_cells import ScanChainError, _SCAN_EXAMPLE, verify_scan_chain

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
        with self.assertRaisesRegex(ValueError, 'missing input_threshold_pct_rise'):
            bridge._thresholds(bridge._parse_library(broken).attrs)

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
