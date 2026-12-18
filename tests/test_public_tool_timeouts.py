# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise public deadlines with stub tools and real process trees."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks.guide import pages
from generators.digital.flow import scripts
from generators.digital.flow.run import ROOT
from generators.klayout import manifest
from tools import zpdk45_drc as drc, zpdk45_fill as fill, zpdk45_flow as flow
from tools import zpdk45_lvs as lvs, zpdk45_pex as pex


DELAY = 1.5
LIMIT = 0.8


class PublicToolTimeoutTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.app = self.work/'tool'
        self.pids = self.work/'pids.json'
        self.finished = self.work/'finished'
        self.input = self.work/'input.gds'
        self.input.touch()
        self.report = self.work/'report'
        self.enterContext(patch.dict(os.environ))
        os.environ.pop('PDK_ROOT', None)
        os.environ.pop('PDK', None)

    def stub(self, body):
        child = f'''
import json, os, subprocess, sys
leaf = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep({DELAY})'],
                        start_new_session=True)
with open({str(self.pids)!r}, 'w') as output:
    json.dump([os.getppid(), os.getpid(), leaf.pid], output)
leaf.wait()
'''
        identity = manifest.validate_manifest()['tools']
        version = identity['klayout']['application']['version']
        self.app.write_text(f'''#!{sys.executable}
import json, subprocess, sys, time
from pathlib import Path

def delay():
    print(Path(sys.argv[0]).resolve(), file=sys.stderr, flush=True)
    child = subprocess.Popen([sys.executable, '-c', {child!r}], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep({DELAY})
    child.wait()
    Path({str(self.finished)!r}).touch()

if '-v' in sys.argv:
    print('KLayout {version}')
    sys.exit(0)
args = dict(arg.split('=', 1) for arg in sys.argv[1:] if '=' in arg)
{body}
''')
        self.app.chmod(0o755)

    def controls(self, main, argv, correct, wrong, timeout_message, wrong_status, wrong_message):
        for label, body, options, expected, diagnostic in (
                ('completed', correct, [], 0, ''),
                ('explicit timeout', correct, ['--timeout', str(LIMIT)], 2, timeout_message),
                ('wrong result', wrong, [], wrong_status, wrong_message)):
            with self.subTest(control=label):
                self.pids.unlink(missing_ok=True)
                self.finished.unlink(missing_ok=True)
                self.stub(body)
                with (redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as error,
                      patch.object(subprocess.Popen, 'communicate', autospec=True,
                                   side_effect=subprocess.Popen.communicate) as waits):
                    status = main(argv(label) + options)
                self.assertEqual(status, expected, output.getvalue()+error.getvalue())
                self.assertIn(diagnostic, output.getvalue()+error.getvalue())
                if options:
                    self.assertNotIn(str(self.work), error.getvalue())
                self.assertEqual(self.finished.exists(), not options)
                self.assertTrue(self.pids.is_file(), 'The delayed stub did not start')
                self.assertFalse([pid for pid in json.loads(self.pids.read_text())
                                  if Path(f'/proc/{pid}').exists()], 'A tool descendant was left behind')
                if not options:
                    # A short real sleep tests the opt-in deadline. Inspecting
                    # the launch policy also catches the old multi-hour PEX limit.
                    self.assertTrue(waits.call_args_list)
                    self.assertTrue(all(call.kwargs.get('timeout') is None for call in waits.call_args_list))

    def test_help_describes_the_opt_in_limit(self):
        for command in (drc, fill, flow, lvs, pex):
            with (self.subTest(command=command.__name__), redirect_stdout(io.StringIO()) as output,
                  self.assertRaises(SystemExit) as exit_):
                command.main(['--help'])
            self.assertEqual(exit_.exception.code, 0)
            self.assertIn('--timeout SECONDS', output.getvalue())
            self.assertIn('default: no time limit', ' '.join(output.getvalue().split()))

    def test_drc(self):
        from klayout import db

        layout = db.Layout()
        layout.dbu = 0.0005
        layout.create_cell('TOP')
        layout.write(str(self.input))
        doc = drc.generate.load_tech()
        categories = ''.join(f'<category><name>{rule["id"]}</name></category>'
                             for rule in drc.generate.output_rules(doc))
        def report(items):
            return f'<report-database><categories>{categories}</categories><items>{items}</items></report-database>'

        write = "delay()\nPath(args['report']).write_text({!r})"
        self.controls(drc.main, lambda _: ['--layout', str(self.input), '--report', str(self.report),
                                           '--klayout', str(self.app)],
                      write.format(report('')), write.format(report("<item><category>'METAL1.1'</category></item>")),
                      'Error: KLayout application could not run', 1, 'DRC: 1 violations')

    def test_lvs(self):
        reference = self.work/'reference.json'
        reference.write_text(json.dumps(dict(schema_version=1, circuit='TOP', expected_nets=[['A']])))
        identity = manifest.validate_manifest()['tools']
        klayout = identity['klayout']
        helper_identity = dict(python_version=identity['python']['version'],
                               distribution_version=klayout['version'], admitted_wheel=klayout['wheel'])
        write = f'''
if sys.argv[1] == '-I':
    print('reference')
    print({'ZPDK45_REFERENCE_IDENTITY '+json.dumps(helper_identity)!r}, file=sys.stderr)
    sys.exit(0)
delay()
Path(args['report']).write_text('fresh report')
'''
        def verdict(word):
            return write + f"print('ZPDK45_LVS_COMPARE {word}\\nZPDK45_LVS_PORTS COMPLETE\\nZPDK45_LVS_{word}')"

        with patch.object(lvs, 'tool_executable', return_value=str(self.app)):
            self.controls(lvs.main, lambda _: ['--layout', str(self.input), '--report', str(self.report),
                                               '--klayout', str(self.app), '--reference', str(reference)],
                          verdict('MATCH'), verdict('MISMATCH'),
                          'Error: KLayout application could not run', 1, 'LVS: mismatch')

    def test_fill(self):
        correct = dict(layers=[dict(layer='metal1', fill_shapes=4,
                                   after=[dict(fraction=0.5, below_minimum=False, above_maximum=False)])])
        wrong = dict(layers=[])
        write = """delay()
job = json.loads(Path(sys.argv[-1]).read_text())
Path(job['output']).write_bytes(b'filled GDS')
Path(job['report']).write_text(json.dumps({!r}))
"""
        with patch.object(fill, 'executable', return_value=str(self.app)):
            self.controls(fill.main, lambda _: ['--layout', str(self.input), '--report', str(self.report),
                                                '--output', str(self.work/'filled.gds'), '--layers', 'metal1'],
                          write.format(correct), write.format(wrong),
                          'Error: Fill exceeded its time limit or the pinned tool could not run',
                          2, 'Error: invalid fill input, technology or output destination')

    def test_fill_off_grid_drawing_boundary(self):
        from klayout import db

        layout = db.Layout()
        layout.dbu = 0.0005
        top = layout.create_cell('TOP')
        boundary = db.Box(0, 0, 16384, 8000)
        top.shapes(layout.layer(239, 0)).insert(boundary)
        layout.write(str(self.input))
        output = self.work/'filled.gds'
        args = ['--layout', str(self.input), '--report', str(self.report),
                '--output', str(output), '--layers', 'metal1']
        self.assertEqual(fill.main(args), 0)
        filled = db.Layout()
        filled.read(str(output))
        metal = next(layer['gds_layer'] for layer in drc.generate.load_tech()['layers.json']['layers']
                     if layer['name'] == 'metal1')
        tiles = [shape.bbox() for shape in filled.top_cell().shapes(filled.layer(metal, 3)).each()]
        self.assertTrue(tiles)
        for tile in tiles:
            self.assertEqual(tile & boundary, tile)
            self.assertTrue(all(v % 5 == 0 for v in (tile.left, tile.bottom, tile.right, tile.top)))
        data = json.loads(self.report.read_text())
        self.assertEqual(data['region_nm'], [0, 0, 8192, 4000])
        window, = data['layers'][0]['after']
        density = sum(tile.area() for tile in tiles) / boundary.area()
        self.assertGreaterEqual(density, 0.2)
        self.assertEqual(window['fraction'], density)
        self.assertEqual(drc.main(['--layout', str(output), '--report', str(self.work/'drc.lyrdb')]), 0)
        top.shapes(layout.layer(metal, 0)).insert(db.Box(16000, 0, boundary.right, 200))
        layout.write(str(self.input))
        with redirect_stderr(io.StringIO()) as error:
            self.assertEqual(fill.main(args), 2)
        self.assertIn('OFF_GRID', error.getvalue())

    def test_pex(self):
        write = """delay()
job = json.loads(Path(args['request']).read_text())
Path(job['output']).write_text({!r})
"""
        def argv(label):
            args = ['--layout', str(self.input), '--output', str(self.report),
                    '--klayout', str(self.app), '--design', str(ROOT/'examples/analog/design/inv.json')]
            if label == 'explicit timeout':
                args += ['--section-limit', '1000000000']
            return args

        self.controls(pex.main, argv,
                      write.format('netlist'), write.format(''),
                      f'native extraction timed out after {LIMIT} seconds with --section-limit 1000000000',
                      2, 'Native extraction did not write a valid netlist')

    def test_ota_forward_path_phase(self):
        guide = (ROOT/'docs/guide/analog-flow.md').read_text(encoding='utf-8')
        self.assertIn('non-inverting forward-path transfer phase proxy', guide)
        self.assertEqual(pages.ac_claim(guide, 'Phase margin (degrees)'), (58.40, 58.47, 0.02))

    def test_sdc_time_units_for_hold_repair(self):
        (self.work/'libs.tech/openroad').mkdir(parents=True)
        (self.work/'libs.tech/openroad/config.mk').write_text('export MIN_ROUTING_LAYER = metal1\n')
        sdc = self.work/'timing.sdc'
        setup = scripts.setup(self.work, ROOT/'liberty/zpdk45_std__tt_1p00V_27C__min.lib', sdc)
        self.assertIn(f'\nread_sdc {scripts.quote(sdc)}\nset_cmd_units -time ns\n', setup)
        if shutil.which('sta') is None:
            self.skipTest('sta is not on PATH')
        (self.work/'through.v').write_text('module through(input a, output z); assign z = a; endmodule\n')
        (self.work/'timing.tcl').write_text(f'{setup.splitlines()[0]}\nread_verilog through.v\nlink_design through\n'
                                           f'{scripts.read_sdc(sdc)}puts [sta::worst_slack -min]\n')
        for units, scale in (('ns', 1), ('ps', 1000)):
            sdc.write_text(f'set_cmd_units -time {units}\ncreate_clock -name clk -period {scale}\n'
                           f'set_input_delay -clock clk -min {0.018636*scale} [get_ports a]\n'
                           'set_output_delay -clock clk -min 0 [get_ports z]\n')
            output = subprocess.check_output(['sta', '-exit', 'timing.tcl'], cwd=self.work, text=True, timeout=10)
            self.assertAlmostEqual(float(output.splitlines()[-1]), 0.018636, places=8, msg=units)

    def test_flow(self):
        pdk = self.work/'pdk'
        config = pdk/'libs.tech/openroad/config.mk'
        config.parent.mkdir(parents=True)
        config.touch()
        sdc = self.work/'counter4.sdc'
        sdc.touch()
        liberty = self.work/'library.lib'
        liberty.touch()
        libraries = SimpleNamespace(path=lambda *_: liberty, timing=lambda _: (liberty, liberty))
        write = '''
if '-s' in sys.argv:
    outputs = ['synth.json', 'synth.v']
elif '-exit' in sys.argv:
    stage = Path(sys.argv[-1]).stem
    outputs = {'detailed-route': ['routed.odb', 'routed.def', 'routed.v', 'inventory.tsv', 'antennas.rpt'],
               'parasitics': ['nominal.spef']}.get(stage, [])
    if stage == 'detailed-route':
        delay()
        print('ROUTED_ANTENNA_VIOLATIONS @COUNT@')
else:
    outputs = (['tool-versions.json'] if sys.argv[-1].endswith('identity.py')
               else ['merged.gds', 'routed.cdl', 'physical.json'])
for output in outputs:
    Path(output).touch()
'''
        with (patch.object(manifest, 'executable', return_value=str(self.app)),
              patch('generators.digital.flow.run.read', return_value=libraries),
              patch.multiple(scripts, stages=lambda *a, **kw: [('detailed-route', '')],
                             timing=lambda *a: '', parasitics=lambda *a: '')):
            self.controls(flow.main, lambda label: ['--top', 'counter4', '--verilog', str(self.input),
                                                   '--sdc', str(sdc), '--pdk', str(pdk),
                                                   '--out', str(self.work/label)],
                          write.replace('@COUNT@', '0'), write.replace('@COUNT@', '2'),
                          'detailed-route failed:\nStage timed out; process group stopped.',
                          2, 'Routed antenna violations: 2')
