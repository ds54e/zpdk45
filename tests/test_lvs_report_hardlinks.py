# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""LVS report destination checks with private inputs and stubbed native work."""
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import io
import os
import shutil
import unittest
from unittest.mock import patch

from tests import test_cli_lvs
from tools import zpdk45_lvs as cli


MODES = ('--reference', '--netlist', '--mixed-netlist')


class LVSReportHardlinks(unittest.TestCase):
    @contextmanager
    def fixture(self, mode):
        fixture = test_cli_lvs.CLILVS()
        try:
            fixture.setUp()
            fixture.stub()
            if mode != '--reference':
                fixture.source = fixture.base/'reference.cdl'
                fixture.source.write_text('.subckt TOP D G S B\n'
                                          'M1 D G S B nfet_core W=1u L=1u\n'
                                          '.ends TOP\n')
            if mode == '--mixed-netlist':
                prepare = fixture.prepared.side_effect

                def prepare_mixed(helper, source, destination, tools, _public, *, timeout=None):
                    return prepare(helper, source, destination, tools, timeout=timeout)

                fixture.prepared.side_effect = prepare_mixed
            self.assertFalse(fixture.layout.samefile(fixture.source))
            yield fixture
        finally:
            fixture.doCleanups()

    def call(self, fixture, mode):
        args = ['--layout', str(fixture.layout), mode, str(fixture.source),
                '--cell', 'TOP', '--report', str(fixture.report), '--klayout', str(fixture.app)]
        output = io.StringIO()
        with patch.dict(os.environ), redirect_stdout(output), redirect_stderr(output):
            os.environ.pop('PDK_ROOT', None)
            os.environ.pop('PDK', None)
            code = cli.main(args)
        return code, output.getvalue()

    def test_distinct_reports_are_written(self):
        invoke = cli.lvs_invoke

        def normalize_or_invoke(stage, command, timeout=None):
            if stage == 'LVS layout normalization':
                layout, normalized = command[4:6]
                shutil.copyfile(layout, normalized)
                return
            return invoke(stage, command, timeout)

        for mode in MODES:
            for existing in (True, False):
                with self.subTest(mode=mode, existing=existing), self.fixture(mode) as fixture:
                    if existing:
                        shutil.copyfile(fixture.layout, fixture.report)
                        self.assertFalse(fixture.report.samefile(fixture.layout))
                    layout, source = fixture.layout.read_bytes(), fixture.source.read_bytes()

                    with patch.object(cli, 'lvs_invoke', side_effect=normalize_or_invoke):
                        code, message = self.call(fixture, mode)
                    self.assertEqual(code, 0, message)
                    self.assertEqual(fixture.report.read_text(), 'native report')
                    self.assertEqual(fixture.layout.read_bytes(), layout)
                    self.assertEqual(fixture.source.read_bytes(), source)

    def test_hardlinked_reports_are_refused_before_native_work(self):
        for mode in MODES:
            for name in ('layout', 'source'):
                with self.subTest(mode=mode, input=name), self.fixture(mode) as fixture:
                    target = getattr(fixture, name)
                    fixture.report.hardlink_to(target)
                    original_inode = target.stat()
                    layout, source = fixture.layout.read_bytes(), fixture.source.read_bytes()
                    diagnostic = 'Report must differ from layout and reference'
                    if mode == '--netlist' and name == 'source':
                        diagnostic = 'Report must differ from netlist'

                    with patch.object(cli, 'lvs_invoke', side_effect=AssertionError('Unexpected native launch')):
                        self.assertEqual(self.call(fixture, mode), (2, f'Error: {diagnostic}\n'))
                    fixture.prepared.assert_not_called()
                    self.assertEqual(fixture.layout.read_bytes(), layout)
                    self.assertEqual(fixture.source.read_bytes(), source)
                    self.assertTrue(fixture.report.samefile(target))
                    self.assertTrue(os.path.samestat(fixture.report.lstat(), original_inode))
