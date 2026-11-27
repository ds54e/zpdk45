# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run the published SRAM shell blocks against a relocated fixture kit."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from checks.common import ROOT
from checks.guide.pages import SHELL
from checks.sram.timing.check import _guide_blocks


GUIDE = ROOT / 'docs/guide'
RECIPES = ('sram-simulation', 'sram-synthesis', 'sram-timing', 'sram-drc', 'sram-lvs')
CELL = 'ZPDK45_SRAM_4X2'
MODEL = f'{CELL}.v'
STUB = f'{CELL}_blackbox.v'
EXAMPLE = Path('build/sram-example')
WRAPPER = str(EXAMPLE / 'sram_example.v')
STIMULUS = str(EXAMPLE / 'sram_stimulus.v')

STAND_IN = '''
import json
import os
from pathlib import Path
import shlex
import sys

tool, *args = sys.argv[1:]
expected = json.loads(Path(os.environ['SRAM_TEST_EXPECTED']).read_text())
if tool not in expected:
    raise SystemExit(f'{tool}: unexpected invocation')
call = expected[tool]
if tool == 'yosys' and len(args) == 2 and args[0] == '-p':
    args = ['-p', [shlex.split(command) for command in args[1].split(';')]]
if args != call['args']:
    raise SystemExit(f'{tool}: wrong arguments {args!r}')
if Path.cwd() != Path(call['cwd']):
    raise SystemExit(f'{tool}: wrong working directory')
if 'kit' in call and os.environ.get('ZPDK45_KIT') != call['kit']:
    raise SystemExit(f'{tool}: wrong loader path in ZPDK45_KIT')
for name, contents in call['files'].items():
    if Path(name).read_text() != contents:
        raise SystemExit(f'{tool}: wrong fixture contents for {name}')
if tool == 'yosys' and 'sim' in [command[0] for command in args[1]]:
    if 'module sram_stimulus' not in Path(args[1][1][-1]).read_text():
        raise SystemExit('yosys: missing clocked stimulus')
print(tool)
'''


class SramViewCommands(unittest.TestCase):
    def setUp(self):
        page = (GUIDE / 'sram-views.md').read_text(encoding='utf-8')
        blocks = SHELL.findall(page)
        self.assertEqual(len(blocks), len(RECIPES))
        self.recipes = dict(zip(RECIPES, blocks))

    def run_recipe(self, recipe, *, replace=None):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        kit = root / 'installed kits' / 'renamed-kit'
        library = kit / 'libs.ref/zpdk45_sram'
        behavior = library / 'verilog' / MODEL
        stub = library / 'verilog' / STUB
        layout = library / 'gds' / f'{CELL}.gds'
        cdl = library / 'cdl' / f'{CELL}.cdl'
        loader = kit / 'libs.tech/openroad/zpdk45_sram.tcl'
        for path in (behavior, stub, layout, cdl, loader):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f'Fixture for {path.name}\n', encoding='ascii')
        example = root / EXAMPLE
        example.mkdir(parents=True)
        verilog, tcl = _guide_blocks(GUIDE / 'digital-flow.md')
        (root / WRAPPER).write_text(verilog, encoding='ascii')
        timing_script = example / 'sram_timing.tcl'
        timing_script.write_text(tcl, encoding='ascii')

        calls = {}

        def expect(tool, args, *files, timing=False):
            calls[tool] = dict(args=args, cwd=str(example if timing else root),
                               files={str(path): path.read_text() for path in files})
            if timing:
                calls[tool]['kit'] = str(kit)

        if recipe == 'sram-simulation':
            expect('yosys', ['-p', [
                ['read_verilog', str(behavior)],
                ['read_verilog', WRAPPER, STIMULUS],
                ['hierarchy', '-check', '-top', 'sram_stimulus'],
                ['proc'], ['flatten'], ['opt_clean'], ['memory_map'],
                ['sim', '-clock', 'clk', '-n', '11', '-vcd', str(EXAMPLE / 'sram.vcd'), 'sram_stimulus'],
            ]], behavior, root / WRAPPER)
        elif recipe == 'sram-synthesis':
            selector = f'sram_example/t:{CELL}'
            expect('yosys', ['-p', [
                ['read_verilog', str(stub)], ['read_verilog', WRAPPER],
                ['synth', '-top', 'sram_example', '-flatten'], ['check', '-assert'],
                ['select', '-assert-count', '1', selector], ['select', '-list', selector],
                ['write_verilog', str(EXAMPLE / 'sram_synth.v')],
            ]], stub, root / WRAPPER)
        elif recipe == 'sram-timing':
            for tool in ('sta', 'openroad'):
                expect(tool, ['-exit', 'sram_timing.tcl'], loader, timing_script, timing=True)
        elif recipe == 'sram-drc':
            expect('python', ['tools/zpdk45_drc.py', '--layout', str(layout), '--top', CELL,
                              '--report', str(EXAMPLE / 'sram-drc.lyrdb')], layout)
        elif recipe == 'sram-lvs':
            expect('python', ['tools/zpdk45_lvs.py', '--layout', str(layout), '--mixed-netlist', str(cdl),
                              '--cell', CELL, '--report', str(EXAMPLE / 'sram-lvs.lvsdb')], layout, cdl)

        driver = root / 'stand_in.py'
        driver.write_text(STAND_IN, encoding='ascii')
        expected = root / 'expected.json'
        expected.write_text(json.dumps(calls), encoding='ascii')
        tools = root / 'bin'
        tools.mkdir()
        for tool in ('yosys', 'sta', 'openroad', 'python'):
            path = tools / tool
            path.write_text('#!/bin/sh\nexec "$SRAM_TEST_PYTHON" "$SRAM_TEST_DRIVER" "${0##*/}" "$@"\n',
                            encoding='ascii')
            path.chmod(0o755)

        env = dict(os.environ, PDK_ROOT=str(kit.parent), PDK=kit.name, PATH=f'{tools}:{os.defpath}',
                   SRAM_TEST_PYTHON=sys.executable, SRAM_TEST_DRIVER=str(driver),
                   SRAM_TEST_EXPECTED=str(expected))
        env.pop('ZPDK45_KIT', None)
        script = self.recipes[recipe]
        if replace is not None:
            old, new = replace
            self.assertEqual(script.count(old), 1)
            script = script.replace(old, new)
        result = subprocess.run(['bash', '-eu', '-c', script], cwd=root, env=env,
                                capture_output=True, text=True, timeout=10)
        return result, list(calls)

    def test_commands_use_the_relocated_install(self):
        for recipe in RECIPES:
            with self.subTest(recipe=recipe):
                result, tools = self.run_recipe(recipe)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), tools)

    def test_verilog_views_cannot_be_interchanged(self):
        for recipe, old, new in (('sram-simulation', MODEL, STUB), ('sram-synthesis', STUB, MODEL)):
            with self.subTest(recipe=recipe):
                result, _ = self.run_recipe(recipe, replace=(old, new))
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn('yosys: wrong arguments', result.stderr)

    def test_routed_lvs_is_rejected(self):
        result, _ = self.run_recipe('sram-lvs', replace=('--mixed-netlist', '--routed-netlist'))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('python: wrong arguments', result.stderr)

    def test_timing_requires_the_kit_export(self):
        result, _ = self.run_recipe('sram-timing', replace=('  export ZPDK45_KIT="$PDK_ROOT/$PDK" &&\n', ''))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('sta: wrong loader path in ZPDK45_KIT', result.stderr)
