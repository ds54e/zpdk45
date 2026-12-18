# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify clock-driver power through the full live closure binding chain."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from generators.digital.power.liberty import clkbuf
from generators.digital.rcx.routed import digest
from tests import test_v15_release_closure as fixture
from tests.test_clkbuf_handoff import generated_power, write_json
from tools import release_closure as closure


class ClockPowerClosureTests(unittest.TestCase):
    def test_live_closure_requires_power_even_with_rebound_controller_receipt(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        paths, pin, environment = fixture.build_fixture(root)
        self.enterContext(patch.dict(os.environ, environment))
        timing = clkbuf.read_timing(paths['clkbuf_handoff'])
        parents = {clkbuf.filename(*key): text.encode('ascii') for key, text in timing.views.items()}
        _, candidates = generated_power(parents)
        views = {key: candidates[clkbuf.filename(*key)] for key in timing.views}
        driver = paths['driver_power_dir']

        def rebind(power):
            clkbuf.write_views(driver, timing, power)
            receipt = closure.capture_tree(paths['sram_ctrl_power'].parent).object('result.json')
            receipt['driver_record_sha256'] = digest(driver / clkbuf.RECORD)
            receipt['sha256']['clock_driver_power'] = closure.capture_tree(driver).hashes
            write_json(paths['sram_ctrl_power'], receipt)

        rebind(views)
        manifest = closure._live_manifest(paths, pin)
        self.assertEqual(manifest['driver_record_sha256'], digest(driver / clkbuf.RECORD))
        rebind(timing.views)
        with self.assertRaisesRegex(ValueError, 'internal_power'):
            closure._live_manifest(paths, pin)
        rebind(views | {('tt', 'max'): views['tt', 'max'].replace('cell (CLKBUF_X4)', 'cell (BUF_X4)')})
        with self.assertRaisesRegex(ValueError, 'power payloads differ'):
            closure._live_manifest(paths, pin)
