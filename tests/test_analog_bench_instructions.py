# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the printed analog bench commands without an EDA tool."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from checks.guide.pages import SHELL, blocks
from examples.analog import generate, schematic
from examples.analog.sim import benches


ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / 'docs/guide/analog-flow.md'
NGSPICE = r'''#!/usr/bin/env python
import json
import os
from pathlib import Path
import shlex
import sys

args = sys.argv[1:]
with open(os.environ["SIMULATOR_LOG"], "a", encoding="utf-8") as log:
    print(json.dumps([str(Path.cwd()), args]), file=log)

if "-n" in args:
    args.remove("-n")
else:
    startup = Path.home() / ".spiceinit"
    if startup.is_file() and "quit" in startup.read_text(encoding="utf-8").splitlines():
        sys.exit(0)

flag, name = args
assert flag == "-b"
deck = Path(name).resolve()
libraries = []
for line in deck.read_text(encoding="utf-8").splitlines():
    if line.startswith(".lib "):
        _, name, _ = shlex.split(line)
        library = Path(name)
        if not library.is_file():
            library = deck.parent / library
        library = library.resolve()
        try:
            library.read_text(encoding="utf-8")
        except FileNotFoundError:
            sys.exit(f"Missing library: {library}")
        libraries.append(str(library))
Path("wave.dat").write_text("\n".join(libraries) + "\n", encoding="utf-8")
'''


class AnalogBenchInstructionsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.kit = self.root / 'installations' / 'renamed-kit'
        self.analog = generate.install(self.kit)
        self.deck = self.analog / 'sim/inv_dc.cir'
        self.library_dir = self.kit / 'libs.tech/ngspice'
        self.library_dir.mkdir(parents=True)
        self.libraries = [self.library_dir / name for name, _ in schematic.selectors('tt')]
        for library in self.libraries:
            library.write_text('* Model library fixture\n', encoding='utf-8')
        self.guide = GUIDE.read_text(encoding='utf-8')
        self.guide_blocks = dict(blocks(self.guide, GUIDE.name))
        self.ota_script = self.guide_blocks['schematic-ac']
        self.ota_flow = self.root / 'build/ota-flow'
        self.ota_dir = self.ota_flow / 'schematic'
        self.ota_dir.mkdir(parents=True)
        self.user_home = self.root / 'home'
        self.user_home.mkdir()

        bin_dir = self.root / 'tools/bin'
        bin_dir.mkdir(parents=True)
        (bin_dir / 'python').symlink_to(sys.executable)
        simulator = bin_dir / 'ngspice'
        simulator.write_text(NGSPICE, encoding='utf-8')
        simulator.chmod(0o755)
        self.log = self.root / 'ngspice-calls.jsonl'
        self.env = dict(
            HOME=str(self.user_home), PATH=f'{bin_dir}{os.pathsep}{os.defpath}',
            TOOLS_PREFIX=str(bin_dir.parent),
            PDK_ROOT=str(self.kit.parent), PDK=self.kit.name, PYTHONPATH=str(ROOT),
            PYTHONDONTWRITEBYTECODE='1', SIMULATOR_LOG=str(self.log),
        )
        self.assertFalse((self.root / 'build/pdk').exists())

    def run_bash(self, script, cwd=None):
        # The printed commands must work in plain Bash, with errexit off.
        return subprocess.run(
            ['bash', '--noprofile', '--norc', '-c', script], cwd=cwd or self.root,
            env=self.env, capture_output=True, text=True, timeout=15,
        )

    def simulator_calls(self):
        return [json.loads(line) for line in self.log.read_text(encoding='utf-8').splitlines()]

    def readme_recipe(self):
        readme = (self.analog / 'README.md').read_text(encoding='utf-8')
        recipe, = (script for script in SHELL.findall(readme) if 'ngspice' in script)
        return recipe

    def write_startup_quit(self):
        (self.user_home / '.spiceinit').write_text('quit\n', encoding='utf-8')

    def prepare_ota_ac(self):
        self.write_startup_quit()
        schematic_input = (self.analog / 'netlist/ota5t.spice').read_text(encoding='utf-8')
        extracted_input = schematic_input.replace('.ends OTA5T', 'Cwire OUT VSS 1f\n.ends OTA5T')
        self.assertNotEqual(schematic_input, extracted_input)
        (self.ota_flow / 'OTA5T.spice').write_text(schematic_input, encoding='utf-8')
        (self.ota_flow / 'ota5t-extracted.spice').write_text(extracted_input, encoding='utf-8')
        extracted_dir = self.ota_flow / 'extracted'
        extracted_dir.mkdir()
        return {self.ota_dir: schematic_input, extracted_dir: extracted_input}

    def run_ota_ac(self, schematic_block):
        return self.run_bash(schematic_block + 'test "$?" -eq 0 || exit\n'
                             + self.guide_blocks['extracted-ac'])

    def assert_waveform(self, directory):
        wave = directory / 'wave.dat'
        self.assertTrue(wave.is_file(), f'{directory.name}: missing wave.dat')
        self.assertEqual(wave.read_text(encoding='utf-8').splitlines(), list(map(str, self.libraries)))

    def test_readme_runs_installed_deck_in_private_directories(self):
        self.write_startup_quit()
        competing_library = self.root / 'libs.tech/ngspice' / self.libraries[0].name
        competing_library.parent.mkdir(parents=True)
        competing_library.write_text('* Library from another kit\n', encoding='utf-8')
        recipe = self.readme_recipe()
        for _ in range(2):
            result = self.run_bash(recipe)
            self.assertEqual(result.returncode, 0, result.stderr)

        first, second = self.simulator_calls()
        self.assertNotEqual(first[0], second[0])
        for directory, args in (first, second):
            self.assertEqual(args, ['-n', '-b', str(self.deck)])
            self.assert_waveform(Path(directory))
        self.assertFalse((self.deck.parent / 'wave.dat').exists())
        self.assertFalse((self.root / 'wave.dat').exists())

    def test_readme_waveform_assertion_catches_startup_quit(self):
        self.write_startup_quit()
        control, count = re.subn(r'(?<=/ngspice" )-n (?=-b )', '', self.readme_recipe())
        self.assertEqual(count, 1)

        result = self.run_bash(control)

        self.assertEqual(result.returncode, 0, result.stderr)
        (directory, args), = self.simulator_calls()
        self.assertEqual(args, ['-b', str(self.deck)])
        with self.assertRaisesRegex(AssertionError, r'sim: missing wave\.dat'):
            self.assert_waveform(Path(directory))

    def test_readme_refuses_to_run_inside_selected_kit(self):
        recipe = self.readme_recipe()
        (self.root / 'analog-alias').symlink_to(self.analog, target_is_directory=True)
        for cwd, script in (
            (self.kit, recipe),
            (self.analog, recipe),
            (self.root, 'cd ./analog-alias || exit\n' + recipe),
        ):
            with self.subTest(cwd=cwd):
                result = self.run_bash(script, cwd=cwd)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn('outside the installed kit', result.stderr)
                self.assertFalse(self.log.exists())
                self.assertFalse((self.kit / 'build').exists())
                self.assertFalse((self.analog / 'build').exists())

    def test_deck_copied_alone_cannot_find_library(self):
        isolated = self.root / 'isolated/examples/analog/sim'
        isolated.mkdir(parents=True)
        shutil.copyfile(self.deck, isolated / self.deck.name)

        result = self.run_bash('ngspice -b inv_dc.cir', cwd=isolated)
        self.assertEqual(result.returncode, 1, result.stderr)
        missing_library = self.root / 'isolated/libs.tech/ngspice' / self.libraries[0].name
        self.assertIn(f'Missing library: {missing_library}', result.stderr)
        self.assertFalse((isolated / 'wave.dat').exists())

    def test_missing_ota_input_stops_before_simulation(self):
        self.assertTrue((self.analog / 'netlist/ota5t.spice').is_file())

        result = self.run_bash(self.ota_script)
        self.assertNotEqual(result.returncode, 0)
        self.assertRegex(result.stderr, r"FileNotFoundError: .*'build/ota-flow/OTA5T\.spice'")
        self.assertEqual(list(self.ota_dir.iterdir()), [])
        self.assertFalse(self.log.exists())

    def test_failed_generator_never_publishes_partial_deck(self):
        generator = r'''python() {
  printf 'partial deck\n'
  if test -e build/ota-flow/schematic/bench.cir; then
    return 99
  fi
  return 7
}
'''
        result = self.run_bash(generator + self.ota_script)
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(list(self.ota_dir.iterdir()), [])
        self.assertFalse(self.log.exists())

    def test_both_ota_ac_blocks_skip_user_startup(self):
        inputs = self.prepare_ota_ac()

        result = self.run_ota_ac(self.ota_script)

        self.assertEqual(result.returncode, 0, result.stderr)
        for directory, circuit in inputs.items():
            with self.subTest(run=directory.name):
                self.assert_waveform(directory)
                expected, _ = benches.deck('ota5t_ac', circuit, library_dir=str(self.library_dir))
                self.assertEqual((directory / 'bench.cir').read_text(encoding='utf-8'), expected)
        self.assertEqual(self.simulator_calls(), [
            [str(directory), ['-n', '-b', 'bench.cir']] for directory in inputs
        ])

    def test_ota_waveform_assertion_catches_startup_quit(self):
        inputs = self.prepare_ota_ac()
        control, count = re.subn(r'(?<=ngspice )-n (?=-b bench\.cir)', '', self.ota_script)
        self.assertEqual(count, 1)

        result = self.run_ota_ac(control)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.simulator_calls(), [
            [str(directory), ['-b', 'bench.cir']] for directory in inputs
        ])
        for directory in inputs:
            with self.subTest(run=directory.name):
                with self.assertRaisesRegex(AssertionError, rf'{directory.name}: missing wave\.dat'):
                    self.assert_waveform(directory)

    def test_explicit_installed_ota_input_reaches_simulator(self):
        assignment, = re.findall(r'`(ota_netlist=[^`]+)`', self.guide)
        script = re.sub(r'^ota_netlist=.*$', assignment, self.ota_script, flags=re.M)

        result = self.run_bash(script)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.simulator_calls(), [[str(self.ota_dir), ['-n', '-b', 'bench.cir']]])
        netlist = (self.analog / 'netlist/ota5t.spice').read_text(encoding='utf-8')
        self.assertIn(netlist, (self.ota_dir / 'bench.cir').read_text(encoding='utf-8'))
        self.assert_waveform(self.ota_dir)
