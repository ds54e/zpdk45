# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""No native tools: fill validation, output safety and deck purpose handling."""
from contextlib import chdir, redirect_stderr, redirect_stdout
import io
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from generators.fill import FillEngine
from generators.fill.gds import layer_selection, validate_region, validate_metal, MAX_SIDE_NM
from generators.klayout import generate, lvs
from tools import zpdk45_fill as cli


class FillContractTests(unittest.TestCase):
    def test_keepout_filename_at_cli(self):
        old_gds = b'previous GDS\x00'
        old_report = b'{"previous": true}\r\n'
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root/'in.gds'
            output = root/'out.gds'
            report = root/'report.json'
            source.write_bytes(b'input')
            output.write_bytes(old_gds)
            report.write_bytes(old_report)
            args = ['--layout', str(source), '--output', str(output),
                    '--report', str(report), '--layers', 'metal1']

            with patch.object(cli.subprocess, 'run') as fill_process, \
                    redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(cli.main(args + ['--keepouts', '']), 2)
            fill_process.assert_not_called()
            self.assertEqual(stdout.getvalue(), '')
            self.assertEqual(stderr.getvalue(), 'Error: --keepouts requires a non-empty filename\n')
            self.assertEqual(output.read_bytes(), old_gds)
            self.assertEqual(report.read_bytes(), old_report)

            with chdir(root), patch.object(cli.subprocess, 'run') as fill_process, \
                    redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(cli.main(args + ['--keepouts', ' ']), 2)
            fill_process.assert_not_called()
            self.assertEqual(stdout.getvalue(), '')
            self.assertEqual(stderr.getvalue(),
                             'Error: invalid fill input, technology or output destination\n')
            self.assertEqual(output.read_bytes(), old_gds)
            self.assertEqual(report.read_bytes(), old_report)

            empty_keepouts = root/'empty keepouts.json'
            full_keepouts = root/'full keepouts.json '
            rectangle = [0, 0, 1000, 1000]
            empty_keepouts.write_text('[]')
            full_keepouts.write_text(json.dumps([rectangle]))
            new_gds = b'filled GDS'
            for filename_args, expected_keepouts, shapes, residual in (
                ([], [], 25, 0),
                (['--keepouts', str(empty_keepouts)], [], 25, 0),
                (['--keepouts', str(full_keepouts)], [rectangle], 0, 1),
            ):
                with self.subTest(filename_args=filename_args):
                    output.write_bytes(old_gds)
                    report.write_bytes(old_report)
                    staged_report = {'layers': [{
                        'layer': 'metal1', 'fill_shapes': shapes, 'after': [{
                            'fraction': 0 if residual else 0.5,
                            'below_minimum': bool(residual), 'above_maximum': False,
                        }],
                    }]}

                    def produce(argv, **kwargs):
                        job = json.loads(Path(argv[-1]).read_text())
                        self.assertEqual(job['keepouts'], expected_keepouts)
                        Path(job['output']).write_bytes(new_gds)
                        Path(job['report']).write_text(json.dumps(staged_report))
                        return subprocess.CompletedProcess([], 0, b'', b'')

                    with patch.object(cli.subprocess, 'run', side_effect=produce) as fill_process, \
                            redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
                        self.assertEqual(cli.main(args + filename_args), residual)
                    fill_process.assert_called_once()
                    self.assertEqual(stdout.getvalue(),
                                     f'Fill: {shapes} shapes, {residual} density windows remain; see report\n')
                    self.assertEqual(stderr.getvalue(), '')
                    self.assertEqual(output.read_bytes(), new_gds)
                    published = dict(staged_report, output_gds_sha256=hashlib.sha256(new_gds).hexdigest())
                    self.assertEqual(report.read_bytes(),
                                     (json.dumps(published, indent=2, sort_keys=True) + '\n').encode())

    def test_zero_area_has_its_own_reader_token_before_grid(self):
        for rect in ([0,0,0,100], [0,0,100,0], [1,0,1,100]):
            with self.subTest(rect=rect), self.assertRaisesRegex(ValueError, '^ZERO_AREA$'):
                validate_metal(FillEngine(), rect)
        with self.assertRaisesRegex(ValueError, '^OFF_GRID$'):
            validate_metal(FillEngine(), [1,0,101,100])
        validate_metal(FillEngine(), [0,0,100,100])

    def test_invalid_reports_preserve_outputs_and_allow_retry(self):
        engine = FillEngine()
        region = [0, 0, 1000, 1000]
        minimum = engine.rules['PRJ.DENSITY.1']['value']
        maximum = engine.rules['PRJ.DENSITY.2']['value']

        def final_window(layer, percent):
            rects = [[0, 0, 10 * percent, 1000]] if percent else []
            ranges = engine.parameter_ranges(layer)
            tiles, [window] = engine.fill(layer, rects, region, ranges['tile_nm'][1],
                                          ranges['gap_nm'][0], keepouts=[region])
            self.assertEqual(tiles, [])
            return window

        empty = final_window('metal1', 0)
        below = final_window('metal1', minimum - 1)
        at_minimum = final_window('metal1', minimum)
        in_range = final_window('metal2', (minimum + maximum) // 2)
        at_maximum = final_window('metal2', maximum)
        above = final_window('metal2', maximum + 1)
        full = final_window('metal2', 100)
        metal1 = {'layer': 'metal1', 'fill_shapes': 2, 'after': [at_minimum]}
        metal2 = {'layer': 'metal2', 'fill_shapes': 3, 'after': [in_range]}
        invalid_layers = {
            'empty layer list': [],
            'omitted layer': [metal1],
            'repeated layer': [metal1, metal1],
            'unrequested layer': [metal1, dict(metal2, layer='metal3')],
        }
        invalid_metal2 = {
            'missing count': {'layer': 'metal2', 'after': [in_range]},
            'negative count': dict(metal2, fill_shapes=-1),
            'boolean count': dict(metal2, fill_shapes=True),
            'float count': dict(metal2, fill_shapes=1.0),
            'empty windows': dict(metal2, after=[]),
            'windows not a list': dict(metal2, after=in_range),
            'missing fraction': dict(metal2, after=[{k: v for k, v in in_range.items() if k != 'fraction'}]),
        }
        for fraction in (None, '0.5', [], {}, float('nan')):
            invalid_metal2[f'invalid fraction {fraction!r}'] = dict(metal2, after=[dict(in_range, fraction=fraction)])
        for flag, fractions in (
            ('below_minimum', {'false': False, 'negative': -0.01, 'negative infinity': -float('inf')}),
            ('above_maximum', {'true': True, 'above one': 1.01, 'infinity': float('inf'), 'huge integer': 10**400}),
        ):
            for label, fraction in fractions.items():
                invalid_metal2[f'invalid fraction {label}'] = dict(
                    metal2, after=[dict(in_range, fraction=fraction, **{flag: True})],
                )
        for flag in ('below_minimum', 'above_maximum'):
            invalid_metal2[f'missing {flag}'] = dict(metal2, after=[{k: v for k, v in in_range.items() if k != flag}])
            invalid_metal2[f'non-boolean {flag}'] = dict(metal2, after=[dict(in_range, **{flag: 0})])
            for position, window in (('empty', empty), ('in range', in_range), ('above maximum', above)):
                flipped = dict(window, **{flag: not window[flag]})
                invalid_layers[f'flipped {flag} on {position} window'] = [
                    dict(layer, after=[*layer['after'], flipped]) if layer['layer'] == window['layer'] else layer
                    for layer in (metal1, metal2)
                ]
        invalid_layers.update({fault: [metal1, record] for fault, record in invalid_metal2.items()})
        self.addCleanup(sys.set_int_max_str_digits, sys.get_int_max_str_digits())
        sys.set_int_max_str_digits(4300)
        # Each count fits the digit limit for JSON, but their sum exceeds it.
        large_count = 5 * 10**4299
        invalid_layers['total exceeds formatting limit'] = [
            dict(metal1, fill_shapes=large_count), dict(metal2, fill_shapes=large_count),
        ]

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root/'in.gds'
            output = root/'out.gds'
            report = root/'report.json'
            source.write_bytes(b'input')
            args = ['--layout', str(source), '--output', str(output), '--report', str(report),
                    '--layers', 'metal1', 'metal2']
            new_gds = b'new GDS'

            def produce(argv, **kwargs):
                job = json.loads(Path(argv[-1]).read_text())
                Path(job['output']).write_bytes(new_gds)
                Path(job['report']).write_text(json.dumps({'layers': records}))
                return subprocess.CompletedProcess([], 0, b'', b'')

            with patch.object(cli.subprocess, 'run', side_effect=produce), redirect_stderr(io.StringIO()):
                for fault, records in invalid_layers.items():
                    with self.subTest(fault=fault), redirect_stdout(io.StringIO()) as stdout:
                        output.write_bytes(b'old GDS')
                        report.write_bytes(b'old report')
                        self.assertEqual(
                            (cli.main(args), stdout.getvalue(), output.read_bytes(), report.read_bytes()),
                            (2, '', b'old GDS', b'old report'),
                        )

                for residual, after1, after2 in (
                    (0, [at_minimum], [in_range, at_maximum]),
                    (1, [dict(empty, fraction=0)], [at_maximum]),
                    (3, [at_minimum, below], [above, at_maximum, dict(full, fraction=1)]),
                ):
                    with self.subTest(residual=residual), redirect_stdout(io.StringIO()) as stdout:
                        new_gds = f'filled GDS {residual}'.encode()
                        records = [dict(metal2, after=after2), dict(metal1, after=after1)]
                        self.assertEqual(cli.main(args), int(bool(residual)))
                        self.assertEqual(stdout.getvalue(),
                                         f'Fill: 5 shapes, {residual} density windows remain; see report\n')
                        self.assertEqual(output.read_bytes(), new_gds)
                        published = json.loads(report.read_bytes())
                        self.assertEqual(published['layers'], records)
                        digest = published['output_gds_sha256']
                        self.assertEqual(digest, hashlib.sha256(output.read_bytes()).hexdigest())
                        output.write_bytes(b'another GDS')
                        self.assertNotEqual(digest, hashlib.sha256(output.read_bytes()).hexdigest())

    def test_report_staging_failures_preserve_outputs_and_allow_retry(self):
        create_staged_file = tempfile.NamedTemporaryFile

        def fail_report_write(**kwargs):
            staged = create_staged_file(**kwargs)
            write = staged.write

            def write_partial_report(data):
                write(data[:1])
                raise OSError('Injected report write failure')

            staged.write = write_partial_report
            return staged

        valid_report = {
            'layers': [{'layer': 'metal1', 'fill_shapes': 0,
                        'after': [{'fraction': 0.5, 'below_minimum': False, 'above_maximum': False}]}],
            'region_nm': [0, 0, 10000, 10000],
        }
        for fault in ('NaN', 'write'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                source = root/'in.gds'
                output = root/'gds'/'out.gds'
                report = root/'reports'/'report.json'
                sibling = report.parent/'.zpdk45-fill-existing'
                output.parent.mkdir()
                report.parent.mkdir()
                source.write_bytes(b'input')
                output.write_bytes(b'old GDS')
                report.write_bytes(b'old report')
                sibling.write_bytes(b'other fill invocation')
                reader_report = (
                    dict(valid_report, region_nm=[0, 0, float('nan'), 10000])
                    if fault == 'NaN' else valid_report
                )

                def produce(argv, **kwargs):
                    job = json.loads(Path(argv[-1]).read_text())
                    Path(job['output']).write_bytes(b'new GDS')
                    Path(job['report']).write_text(json.dumps(reader_report))
                    return subprocess.CompletedProcess([], 0, b'', b'')

                argv = ['--layout', str(source), '--output', str(output),
                        '--report', str(report), '--layers', 'metal1']
                stage_report = fail_report_write if fault == 'write' else create_staged_file
                with patch.object(cli.subprocess, 'run', side_effect=produce), \
                        redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    with patch.object(cli.tempfile, 'NamedTemporaryFile', side_effect=stage_report) as stage:
                        self.assertEqual(cli.main(argv), 2)
                        stage.assert_called_once()
                    self.assertEqual(output.read_bytes(), b'old GDS')
                    self.assertEqual(report.read_bytes(), b'old report')
                    self.assertEqual(set(output.parent.iterdir()), {output})
                    self.assertEqual(set(report.parent.iterdir()), {report, sibling})
                    self.assertEqual(sibling.read_bytes(), b'other fill invocation')

                    reader_report = valid_report
                    self.assertEqual(cli.main(argv), 0)
                self.assertEqual(output.read_bytes(), b'new GDS')
                digest = json.loads(report.read_bytes())['output_gds_sha256']
                self.assertEqual(digest, hashlib.sha256(output.read_bytes()).hexdigest())
                self.assertEqual(set(output.parent.iterdir()), {output})
                self.assertEqual(set(report.parent.iterdir()), {report, sibling})
                self.assertEqual(sibling.read_bytes(), b'other fill invocation')

    def test_keepouts_do_not_count_as_metal(self):
        engine = FillEngine()
        region = [0,0,10000,10000]
        tiles, after = engine.fill('metal1', [], region, 90, 65, keepouts=[region])
        self.assertEqual(tiles, [])
        self.assertEqual(after[0]['fraction'], 0)
        self.assertTrue(after[0]['below_minimum'])
        with self.assertRaisesRegex(ValueError, 'keepout'):
            engine.fill('metal1', [], region, 90, 65, keepouts=[[0,0,1,1]])

    def test_selection_and_extent_boundaries(self):
        doc = generate.load_tech()
        self.assertEqual(len(layer_selection(['metal1','metal10'], doc)), 2)
        for names in ([], ['metal1','metal1'], ['poly'], ['metal11']):
            with self.assertRaises(ValueError):
                layer_selection(names, doc)
        validate_region(FillEngine(), [0,0,MAX_SIDE_NM,MAX_SIDE_NM])
        with self.assertRaises(ValueError):
            validate_region(FillEngine(), [0,0,MAX_SIDE_NM+2.5,100])

    def test_purposes_come_from_technology(self):
        doc = generate.load_tech()
        metal = next(l for l in doc['layers.json']['layers'] if l['name']=='metal1')
        metal['purposes']['fill'] = 9
        deck = generate.render(doc)['drc/zpdk45.drc']
        self.assertIn('metal1_fill = input(11, 9)', deck)
        self.assertIn('metal1_with_fill.width(', deck)
        self.assertIn('metal1_with_fill.space(', deck)
        self.assertIn('metal1_with_fill.ongrid(', deck)
        self.assertIn('r2_density_markers(metal1_with_fill.data.merged', deck)
        self.assertIn('metal1_fill.interacting(metal1)', deck)
        doc = lvs.load_tech()
        next(l for l in doc['layers.json']['layers'] if l['name']=='metal1')['purposes']['fill'] = 9
        for text in (lvs.render(doc), lvs.render_api(doc)):
            self.assertIn('layout.layer(11, 9)', text)
            self.assertIn('FILL_TOUCH_metal1', text)
            self.assertNotIn('connect(metal1_fill', text)

    def test_fill_layer_mapping_is_complete(self):
        import xml.etree.ElementTree as ET
        doc=generate.load_tech();products=generate.render(doc)
        properties=ET.fromstring(products['tech/zpdk45.lyp'])
        entries={p.findtext('name'):p.findtext('source') for p in properties.findall('properties')}
        for layer in doc['layers.json']['layers']:
            if 'fill' in layer['purposes']:
                expected=f"{layer['gds_layer']}/{layer['purposes']['fill']}"
                self.assertEqual(entries[layer['name']+'.fill'],expected+'@1')
                self.assertIn(expected+' : '+layer['name']+'_fill',products['tech/zpdk45.lyt'])

    def test_lvs_touch_diagnostic_does_not_expose_tool_output(self):
        from tools.zpdk45_lvs import invoke
        result=subprocess.CompletedProcess([],1,'','ZPDK45_FILL_TOUCH\nprivate tool text\n')
        with patch.object(cli.subprocess,'run',return_value=result):
            with self.assertRaisesRegex(cli.CLIError,'^Fill touches drawn metal$'):
                invoke(['tool'])

    def test_timeout_and_refusal_preserve_existing_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); source=root/'in.gds'; output=root/'out.gds'; report=root/'report.json'
            source.write_bytes(b'input');output.write_bytes(b'previous');report.write_text('previous')
            for result in (subprocess.TimeoutExpired('tool',60), subprocess.CompletedProcess([],2,b'',b'private output')):
                with patch.object(cli.subprocess, 'run', side_effect=result if isinstance(result,Exception) else None,
                                  return_value=result), redirect_stderr(io.StringIO()) as err, redirect_stdout(io.StringIO()):
                    code=cli.main(['--layout',str(source),'--output',str(output),'--report',str(report),'--layers','metal1'])
                self.assertEqual(code,2)
                self.assertEqual(len(err.getvalue().splitlines()),1)
                self.assertNotIn(str(root),err.getvalue())
                self.assertNotIn('private output',err.getvalue())
                self.assertEqual(output.read_bytes(),b'previous');self.assertEqual(report.read_text(),'previous')
            with self.assertRaises(cli.CLIError):
                cli.run(source, source, report, ['metal1'])
