# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the published assembly recipes and the separate transient instructions."""
from contextlib import chdir, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from checks.digital.paths.spice import Circuit, Trace
from checks.guide import pages
from checks.guide.check import verify_converter
from checks.mixed import converter
from examples.mixed.converter import simulate
from examples.mixed.converter.layout import description
from tests.test_comparator_package import install_comparator_fixture


ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = Path('examples/mixed/converter')
COMPARATOR_CDL = Path('examples/analog/netlist/comparator.spice')
IO_CDL = Path('libs.ref/zpdk45_io/cdl/zpdk45_io.cdl')
TOP_README = ROOT/'generators/top/README.md'
CONVERTER_GUIDE = ROOT/'docs/guide/converter.md'
CROSSING_LEVELS = {'v(pad_ramp_en)': '0.5', 'v(ramp)': '0.625', 'v(cmp)': '0.5'}

# Time in seconds, then CMP, buffered CLK, enable pad and ramp voltages.
WAVEFORM = """\
0          0   0   0   0.53
1.300e-8   0   0.2 0   0.53
1.310e-8   0   0.8 0   0.53
1.420e-8   0   0.8 0   0.53
1.440e-8   0   0.2 0   0.53
1.550e-8   0   0.2 0   0.53
1.570e-8   0   0.8 0   0.53
1.616e-8   0   0.8 0.4 0.53
1.618e-8   0   0.8 0.6 0.53
1.700e-8   0   0   1   0.54
1.800e-8   0   0.2 1   0.55
1.820e-8   0   0.8 1   0.56
2.382e-8   0   0   1   0.62
2.384e-8   0   0   1   0.63
2.506e-8   0.4 0   1   0.64
2.510e-8   0.6 0   1   0.65
6.050e-8   1   0   0   0.70
"""

# Run the description writer and stand in for the commands that need EDA tools.
PYTHON_STUB = r'''
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
if args == ['-']:
    os.execv(sys.executable, [sys.executable, *args])

def option(name):
    return Path(args[args.index(name) + 1])

with Path('calls.jsonl').open('a') as calls:
    calls.write(json.dumps(args) + '\n')

if args[:2] == ['-m', 'examples.analog.comparator_package']:
    os.execv(sys.executable, [sys.executable, *args])
elif Path(args[0]).name == 'zpdk45_flow.py':
    out = option('--out')
    out.mkdir()
    (out/'merged.gds').write_text('routed GDS\n')
    (out/'routed.cdl').write_text('routed CDL\n')
elif Path(args[0]).name == 'zpdk45_top.py':
    out = option('--out')
    out.mkdir(parents=True)
    (out/'top.gds').write_text('assembled GDS\n')
    (out/'top.cdl').write_text('assembled CDL\n')
    if '--reference' in args:
        (out/'top.lvsdb').write_text('independent LVS report\n')
        Path('used-reference.cdl').write_bytes(option('--reference').read_bytes())
elif Path(args[0]).name in ('zpdk45_drc.py', 'zpdk45_lvs.py'):
    assert option('--layout').is_file()
    option('--report').write_text('verification report\n')
else:
    raise SystemExit(f'Unexpected Python command: {args}')
'''


def waveform_times(waveform, origin_edge=0):
    """Follow the guide using the nominal deck and its single-scale waveform."""
    deck = waveform.with_suffix('.cir').read_text(encoding='utf-8')
    start = pages.one(r'^V\S+ pad_start 0 PWL\(([^)]+)\)', deck)
    pairs = start.replace('\n+', ' ').split()
    pulse = Trace([(float(time.removesuffix('p')), float(voltage))
                   for time, voltage in zip(pairs[::2], pairs[1::2], strict=True)], ['start'])
    pulse_end = pulse.samples[-1][0]
    start_rise, = pulse.crossings('start', .5, True, 0, pulse_end)
    start_fall, = pulse.crossings('start', .5, False, 0, pulse_end)

    vectors = pages.one(r'^wrdata converter\.dat (.+)$', deck).split()
    with waveform.open(encoding='utf-8') as rows:
        samples = []
        for row in rows:
            seconds, *voltages = map(float, row.split())
            samples.append((seconds * 1e12, *voltages))
    trace = Trace(samples, vectors)
    end = trace.samples[-1][0]
    clock_edges = trace.crossings('v(clk)', .5, True, start_rise, end)
    edge_zero, = (edge for edge in clock_edges if edge <= start_fall)
    origin = clock_edges[origin_edge]
    times = {}
    for vector, level in CROSSING_LEVELS.items():
        crossing = trace.crossings(vector, float(level), True, edge_zero, end)[0]
        times[vector] = (crossing - origin) / 1000
    return times


def guide_times(guide):
    return {vector: pages.one(rf'^\| `{re.escape(vector)}` \| {re.escape(level)} \| (\d+\.\d{{2}}) \|$',
                              guide)
            for vector, level in CROSSING_LEVELS.items()}


class ConverterDieGuideTests(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.checkout = Path(scratch).resolve()/'checkout'
        self.checkout.mkdir()
        self.kit = self.checkout.parent/'installed'/'renamed-kit'
        self.recipe = pages.one(
            r'(?ms)^<!-- guide: converter-die -->\n```sh\n(.*?)^```$',
            (ROOT/EXAMPLE/'README.md').read_text(encoding='utf-8'))

    def run_recipe(self, recipe):
        commands = self.checkout.parent/'bin'
        commands.mkdir()
        python = commands/'python'
        python.write_text(f'#!{sys.executable}\n' + PYTHON_STUB, encoding='utf-8')
        python.chmod(0o755)
        env = dict(PATH=f'{commands}{os.pathsep}{os.defpath}', PDK_ROOT=str(self.kit.parent),
                   PDK=self.kit.name, PYTHONDONTWRITEBYTECODE='1',
                   TMPDIR=str(self.checkout.parent))
        run = subprocess.run(['sh', '-ec', recipe], cwd=self.checkout, env=env,
                             capture_output=True, text=True, timeout=10)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertFalse((self.checkout/'build/pdk').exists())

    @staticmethod
    def calls(work):
        return [json.loads(line) for line in (work/'calls.jsonl').read_text().splitlines()]

    def check_recipe(self, recipe):
        for name in ('checks', 'env', 'examples', 'generators'):
            (self.checkout/name).symlink_to(ROOT/name, target_is_directory=True)
        install_comparator_fixture(self.kit)
        target = self.kit/IO_CDL
        target.parent.mkdir(parents=True)
        target.write_text('installed IO CDL\n', encoding='utf-8')
        self.run_recipe(recipe)
        work, = (self.checkout/'build').iterdir()
        actual = self.calls(work)
        rtl = self.checkout/'examples/digital/ramp_ctrl'
        tools = self.checkout/'tools'
        expected = [
            [str(tools/'zpdk45_flow.py'), '--pdk', str(self.kit), '--top', 'ramp_ctrl',
             '--verilog', str(rtl/'ramp_ctrl.v'), '--sdc', str(rtl/'ramp_ctrl.sdc'),
             '--hold-dont-touch', 'reset_sample', '--hold-dont-touch', 'cmp_sample', '--out', 'flow'],
            ['-m', 'examples.analog.comparator_package', '--kit', str(self.kit), '--out', '.'],
            [str(tools/'zpdk45_top.py'), 'die.json', '--pdk', str(self.kit), '--out', 'die',
             '--reference', 'schematic.cdl'],
            [str(tools/'zpdk45_drc.py'), '--layout', 'die/top.gds', '--top', 'CONVERTER',
             '--report', 'die/drc.lyrdb'],
            [str(tools/'zpdk45_lvs.py'), '--layout', 'die/top.gds', '--mixed-netlist', 'die/top.cdl',
             '--cell', 'CONVERTER', '--report', 'die/generated.lvsdb'],
        ]
        self.assertEqual(len(actual), len(expected))
        for received, wanted in zip(actual, expected):
            self.assertEqual(received, wanted, f'{Path(wanted[0]).name} arguments')

        self.assertEqual((work/'comparator.cdl').read_bytes(), (self.kit/COMPARATOR_CDL).read_bytes())
        inputs = (self.checkout/EXAMPLE/'schematic.cdl', work/'comparator.cdl',
                  work/'flow/routed.cdl', self.kit/IO_CDL)
        self.assertEqual((work/'used-reference.cdl').read_bytes(),
                         b''.join(path.read_bytes() for path in inputs))
        spec = json.loads((work/'die.json').read_text())
        self.assertEqual(spec, description(converter.connections()))
        for block in spec['blocks']:
            for field in ('gds', 'netlist'):
                self.assertTrue((work/block[field]).is_file(), block[field])

    def check_recipe_control(self, original, replacement, error):
        self.assertEqual(self.recipe.count(original), 1)
        with self.assertRaisesRegex(AssertionError, error):
            self.check_recipe(self.recipe.replace(original, replacement))

    def test_die_recipe(self):
        self.check_recipe(self.recipe)

    def test_reject_default_flow_kit(self):
        self.check_recipe_control('zpdk45_flow.py" --pdk "$PDK_ROOT/$PDK"',
                                  'zpdk45_flow.py" --pdk "$checkout/build/pdk"',
                                  r'zpdk45_flow\.py arguments')

    def test_reject_default_assembler_kit(self):
        self.check_recipe_control('die.json --pdk "$PDK_ROOT/$PDK"',
                                  'die.json --pdk "$checkout/build/pdk"',
                                  r'zpdk45_top\.py arguments')

    def test_reject_generated_reference(self):
        self.check_recipe_control('--reference schematic.cdl', '--reference die/top.cdl',
                                  r'zpdk45_top\.py arguments')

    def check_top_recipe(self, readme):
        ordinary, independent = pages.SHELL.findall(readme)
        self.kit.mkdir(parents=True)
        spec = description(converter.connections()) | {'name': 'CHIP'}
        (self.checkout/'chip.json').write_text(json.dumps(spec))
        for block in spec['blocks']:
            for field in ('gds', 'netlist'):
                path = self.checkout/block[field]
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(f'Prepared {field}\n')
        reference = self.checkout/'schematic.cdl'
        reference.write_text('.subckt CHIP\n.ends CHIP\n')

        self.run_recipe(ordinary + independent)
        expected = [
            ('ordinary zpdk45_top.py', ['tools/zpdk45_top.py', 'chip.json', '--pdk', str(self.kit),
                                       '--out', 'build/chip']),
            ('zpdk45_drc.py', ['tools/zpdk45_drc.py', '--layout', 'build/chip/top.gds',
                              '--report', 'build/chip/top.lyrdb']),
            ('zpdk45_lvs.py', ['tools/zpdk45_lvs.py', '--layout', 'build/chip/top.gds',
                              '--mixed-netlist', 'build/chip/top.cdl', '--cell', 'CHIP',
                              '--report', 'build/chip/top.lvsdb']),
            ('reference zpdk45_top.py', ['tools/zpdk45_top.py', 'chip.json', '--pdk', str(self.kit),
                                        '--out', 'build/chip-checked', '--reference', 'schematic.cdl']),
        ]
        actual = self.calls(self.checkout)
        self.assertEqual(len(actual), len(expected))
        for received, (command, wanted) in zip(actual, expected):
            self.assertEqual(received, wanted, f'{command} arguments')
        for directory, outputs in (
            ('build/chip', ('top.gds', 'top.cdl', 'top.lyrdb', 'top.lvsdb')),
            ('build/chip-checked', ('top.gds', 'top.cdl', 'top.lvsdb')),
        ):
            for output in outputs:
                path = self.checkout/directory/output
                self.assertTrue(path.read_bytes(), path)
        self.assertEqual((self.checkout/'used-reference.cdl').read_bytes(), reference.read_bytes())

    def check_top_control(self, original, replacement, error):
        readme = TOP_README.read_text(encoding='utf-8')
        self.assertEqual(readme.count(original), 1)
        with self.assertRaisesRegex(AssertionError, error):
            self.check_top_recipe(readme.replace(original, replacement))

    def test_top_recipes(self):
        self.check_top_recipe(TOP_README.read_text(encoding='utf-8'))

    def test_reject_missing_kit_in_ordinary_top_recipe(self):
        self.check_top_control(' --pdk "$PDK_ROOT/$PDK" --out build/chip',
                               ' --out build/chip', r'ordinary zpdk45_top\.py arguments')

    def test_reject_default_kit_in_reference_top_recipe(self):
        self.check_top_control('--pdk "$PDK_ROOT/$PDK" \\\n  --out build/chip-checked',
                               '--pdk build/pdk \\\n  --out build/chip-checked',
                               r'reference zpdk45_top\.py arguments')

    def test_reject_generated_cdl_in_reference_top_recipe(self):
        self.check_top_control('--reference schematic.cdl', '--reference build/chip/top.cdl',
                               r'reference zpdk45_top\.py arguments')

    def run_transient(self, guide):
        command = dict(pages.blocks(guide, pages.CONVERTER))['converter']
        python, script, *args = shlex.split(command)
        self.assertEqual((python, script), ('python', str(EXAMPLE/'simulate.py')))
        self.assertEqual(args, ['--vin', '0.625'])
        liberty = self.kit/simulate.LIBERTY_PATH
        liberty.mkdir(parents=True)
        (liberty/'record.json').touch()
        (liberty/'typical.lib').write_text('library (typical) {}\n', encoding='ascii')

        def synthesize(runner, *_args):
            (runner.out/'synth.json').write_text('{"modules": {"ramp_ctrl": {}}}')

        def ngspice(_argv, directory, log):
            log.write_text('Transient finished\n')
            (directory/'converter.dat').write_text(WAVEFORM)

        circuit = Circuit()
        circuit.voltage('pad_start', 'PWL(0p 0 14200p 0 14250p 0.5 14300p 1 16700p 1\n'
                                     '+ 16750p 0.5 16800p 0 60500p 0)')
        probes = {'cmp': 'cmp', 'core_clk': 'clk', 'ramp_en': 'pad_ramp_en', 'vramp': 'ramp'}

        with (chdir(self.checkout),
              patch.dict(os.environ, PDK_ROOT=str(self.kit.parent), PDK=self.kit.name),
              patch.object(simulate, 'read_libraries') as libraries,
              patch.object(simulate.Runner, 'stage', autospec=True, side_effect=synthesize),
              patch.object(converter, 'libraries', return_value=('', {}, {})),
              patch.object(converter, 'compose', return_value=(circuit, probes, 'model')),
              patch.object(simulate, 'assess', return_value={'code': 5, 'done_edge': 6}),
              patch.object(simulate, 'run_ngspice', side_effect=ngspice) as native,
              redirect_stdout(StringIO()) as stdout):
            libraries.return_value.path.return_value = liberty/'typical.lib'
            self.assertEqual(simulate.main(args), 0)

        return stdout.getvalue(), self.checkout/native.call_args.args[2]

    def test_transient_log_is_in_its_run_directory(self):
        guide = CONVERTER_GUIDE.read_text(encoding='utf-8')
        output, actual_log = self.run_transient(guide)
        result = verify_converter(self.checkout, guide, output)
        waveform = self.checkout/result['waveform']

        def check_log(text):
            relative_log = pages.one(r'`(spice/[^\s`]+\.log)`', text)
            declared_log = waveform.parent.parent/relative_log
            self.assertEqual(declared_log, actual_log, 'documented transient log')
            self.assertTrue(declared_log.read_bytes())
            return relative_log

        relative_log = check_log(guide)
        with self.assertRaisesRegex(AssertionError, 'documented transient log'):
            check_log(guide.replace(relative_log, 'spice/ngspice.log'))

    def test_transient_crossings_use_buffered_start_edge(self):
        guide = CONVERTER_GUIDE.read_text(encoding='utf-8')
        output, _ = self.run_transient(guide)
        result = verify_converter(self.checkout, guide, output)
        self.assertEqual((result['code'], result['done_edge']), (5, 6))
        waveform = self.checkout/result['waveform']
        stated = guide_times(guide)
        nominal = waveform_times(waveform)
        next_edge = waveform_times(waveform, origin_edge=1)
        for vector, time in stated.items():
            with self.subTest(vector=vector):
                self.assertEqual(f'{nominal[vector]:.2f}', time)
                self.assertNotEqual(f'{next_edge[vector]:.2f}', time)
