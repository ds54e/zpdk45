# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run the HVT inverter guide's netlisting and simulation blocks without EDA tools."""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

from checks.guide.pages import HVT_INVERTER, blocks


GUIDE = Path(__file__).resolve().parents[1] / 'docs/guide' / HVT_INVERTER
CELLS = ('INV_SVT', 'INV_HVT')
ANALYSES = ('leakage_in_0', 'leakage_in_1', 'delay')
LIBRARIES = ('zpdk45_mc.lib', 'zpdk45_hvt_x.lib')
XSCHEM_STUB = r'''#!/bin/bash
set -eu
settings="$HOME/.xschem"
mkdir -p "$settings" || {
    printf 'Cannot create Xschem user directory %s\n' "$settings" >&2
    exit 2
}
[[ $1 == --rcfile && -f $2 && ${@: -3:1} == -o ]]
schematic="${@: -1}"
out="${@: -2:1}"
cell="${schematic##*/}"
cat "$schematic" > "$out/${cell%.sch}.spice"
printf '%s\n' "$schematic" >> "$settings/recent_files"
'''
NGSPICE_STUB = r'''#!/bin/bash
set -eu
case "$PWD/" in
    "$PDK_ROOT/$PDK/"*)
        printf 'Cannot write waveforms in the installation: %s\n' "$PWD" >&2
        exit 3
        ;;
esac
[[ $# == 3 && $1 == -n && $2 == -b && $3 == /* ]]
[[ "$HOME" == "$CALLER_HOME" ]]
deck="$3"
while read -r command path rest; do
    case "$command" in
        .lib)
            [[ $rest == tt && -r "${deck%/*}/$path" ]] || {
                printf 'Cannot read library %s relative to %s\n' "$path" "$deck" >&2
                exit 4
            }
            ;;
        wrdata)
            printf '%s %s\n' "${deck##*/}" "$path" > "$path"
            ;;
    esac
done < "$deck"
'''


class HVTInverterGuideTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.caller_home = self.root / 'caller-home'
        self.caller_home.write_text('original home\n')
        self.out = self.root / 'build/hvt-inverter'
        self.kit = self.root / 'relocated-install/renamed-kit'
        self.example = self.kit / 'examples/analog/hvt_inverter'
        self.schematics = self.example / 'schematic'
        self.schematics.mkdir(parents=True)
        (self.schematics / 'xschemrc').touch()
        for cell in CELLS:
            (self.schematics / f'{cell}.sch').write_text(f'schematic for {cell}\n')

        libraries = self.kit / 'libs.tech/ngspice'
        libraries.mkdir(parents=True)
        for library in LIBRARIES:
            (libraries / library).touch()
        sim = self.example / 'sim'
        sim.mkdir()
        for analysis in ANALYSES:
            (sim / f'{analysis}.cir').write_text(
                '* inverter bench\n'
                + ''.join(f'.lib ../../../../libs.tech/ngspice/{lib} tt\n' for lib in LIBRARIES)
                + '.control\nwrdata wave1.dat output1_v\nwrdata wave2.dat output2_v\n.endc\n.end\n'
            )
        self.install_before = self.install_snapshot()
        for command, script in (('xschem', XSCHEM_STUB), ('ngspice', NGSPICE_STUB)):
            stub = self.root / command
            stub.write_text(script)
            stub.chmod(0o755)

        self.env = dict(HOME=str(self.caller_home), CALLER_HOME=str(self.caller_home),
                        PATH=f'{self.root}{os.pathsep}{os.defpath}',
                        PDK_ROOT=str(self.kit.parent), PDK=self.kit.name)
        guide = dict(blocks(GUIDE.read_text(), GUIDE.name))
        self.netlist = guide['hvt-inverter-netlist']
        self.simulate = guide['hvt-inverter-simulate']

    def install_snapshot(self):
        return {path.relative_to(self.kit): path.read_bytes() if path.is_file() else None
                for path in self.kit.rglob('*')}

    def tearDown(self):
        self.assertEqual(self.install_snapshot(), self.install_before)
        self.assertEqual(self.caller_home.read_text(), 'original home\n')
        self.assertFalse((self.root / 'build/pdk').exists())

    def run_blocks(self, *scripts):
        return subprocess.run(
            ['bash', '--noprofile', '--norc', '-e', '-c',
             '\n'.join((*scripts, 'printf "%s\\n" "$HOME"'))],
            cwd=self.root, env=self.env, capture_output=True, text=True, timeout=10,
        )

    def test_netlists_and_waveforms_are_written_to_the_exercise_output(self):
        result = self.run_blocks(self.netlist, self.simulate)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [str(self.caller_home)])
        recent = self.out / 'home/.xschem/recent_files'
        self.assertEqual(recent.read_text().splitlines(),
                         [str(self.schematics / f'{cell}.sch') for cell in CELLS])
        self.assertEqual({path.name: path.read_text() for path in self.out.glob('*.spice')},
                         {f'{cell}.spice': f'schematic for {cell}\n' for cell in CELLS})
        self.assertEqual({path.name: path.read_text() for path in self.out.glob('*.dat')},
                         {f'{analysis}-{family}.dat': f'{analysis}.cir wave{index}.dat\n'
                          for analysis in ANALYSES for index, family in enumerate(('svt', 'hvt'), 1)})

    def test_control_fails_to_create_settings_without_the_scoped_home(self):
        changed, count = re.subn(r'HOME="[^"\n]*" (?=xschem )', '', self.netlist)
        self.assertEqual(count, 1)
        result = self.run_blocks(changed)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn(f'Cannot create Xschem user directory {self.caller_home / ".xschem"}',
                      result.stderr.splitlines())
        self.assertFalse(list(self.out.glob('*.spice')))

    def test_control_rejects_simulating_in_the_installation(self):
        command = 'cd "$PWD/build/hvt-inverter" || exit'
        self.assertEqual(self.simulate.count(command), 1)
        changed = self.simulate.replace(command, 'cd "$sim" || exit')
        result = self.run_blocks(self.netlist, changed)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn(f'Cannot write waveforms in the installation: {self.example / "sim"}',
                      result.stderr.splitlines())
        self.assertFalse(list(self.out.glob('*.dat')))
