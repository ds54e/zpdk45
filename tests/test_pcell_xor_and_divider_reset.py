# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check missing and extra PCell layers and reset timing at each divider corner."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from klayout import db

from checks.common import ROOT
from checks.digital.divider import check as divider
from checks.pcells.check import xor_layer_mismatch
from generators.pcells import zpdk45_pcells as api
from generators.pcells.tapvia import Inputs
from tests.test_divider_check import ROUTED_HOLD_FAILURE


class PCellLayerXorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        api.register(db, ROOT)

    def setUp(self):
        self.layout = db.Layout()
        self.layout.dbu = float(Inputs(ROOT).dbu_nm / 1000)
        parameters = {'kind': 'ptap', 'W': 1000, 'L': 1000}
        cell = api.create(self.layout, 'tap', parameters)
        self.top = self.layout.create_cell('tap_sample')
        self.top.insert(db.CellInstArray(cell.cell_index(), db.Trans()))
        self.expected = {}
        for r in api.geometry(ROOT, 'tap', parameters):
            self.expected.setdefault((r.layer, r.datatype), db.Region()).insert(
                db.Box(r.x1, r.y1, r.x2, r.y2))

    def test_clean_tap(self):
        self.assertEqual(xor_layer_mismatch(self.layout, self.top, self.expected), {})

    def test_missing_contact_layer(self):
        key = (10, 0)
        self.layout.delete_layer(self.layout.find_layer(*key))
        self.assertIsNone(self.layout.find_layer(*key))
        area = self.expected[key].area()
        self.assertGreater(area, 0)
        self.assertEqual(xor_layer_mismatch(self.layout, self.top, self.expected), {key: area})

    def test_unexpected_layer(self):
        key = (99, 0)
        self.assertNotIn(key, self.expected)
        box = db.Box(0, 0, 100, 100)
        self.top.shapes(self.layout.layer(*key)).insert(box)
        self.assertEqual(xor_layer_mismatch(self.layout, self.top, self.expected), {key: box.area()})


class DividerResetCornerTests(unittest.TestCase):
    def check_fixture(self, failing_corner=None):
        cells = {f'ff{i}': {'type': 'DFFR_X1'} for i in range(5)}

        def report_reset(runner, pdk, sdc, corner, register_count, *, unconstrained=False):
            self.assertEqual(register_count, 5)
            if unconstrained:
                return {'recovery': {}, 'removal': {}}
            removal = dict.fromkeys(cells, 0.02)
            if corner == failing_corner:
                removal['ff4'] = -0.12
            return {'recovery': dict.fromkeys(cells, 0.20), 'removal': removal}

        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            (work/'synth.json').write_text(json.dumps({'modules': {'divider': {'cells': cells}}}))
            hold_disabled = work/'hold-disabled'
            hold_disabled.mkdir()
            (hold_disabled/'timing-tt.log').write_text(ROUTED_HOLD_FAILURE)
            (hold_disabled/'physical.json').write_text('{}')
            counts = {}
            with (patch.object(divider, 'verify', return_value=({}, {})),
                  patch.object(divider, 'report_reset', side_effect=report_reset),
                  patch.object(divider, 'run_flow')):
                divider.check_controls(work, SimpleNamespace(out=work), None, 'divider',
                                       work/'divider.v', work/'divider.sdc', counts, {})
        return counts

    def test_all_corners_pass_with_positive_slack(self):
        counts = self.check_fixture()
        for corner in ('tt', 'ss', 'ff'):
            with self.subTest(corner=corner):
                self.assertEqual(counts[f'reset_timing_{corner}'], {
                    'recovery': {'worst_slack_ns': 0.20, 'endpoints': 5},
                    'removal': {'worst_slack_ns': 0.02, 'endpoints': 5},
                })

    def test_each_corner_rejects_negative_removal_slack(self):
        for corner in ('tt', 'ss', 'ff'):
            message = (rf'{corner} routed reset timing failed \(removal slack -0\.12 ns\)\. '
                       rf'See timing-reset-{corner}\.log')
            with self.subTest(corner=corner), self.assertRaisesRegex(AssertionError, message):
                self.check_fixture(failing_corner=corner)
