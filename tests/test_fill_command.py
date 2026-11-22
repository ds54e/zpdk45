# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""No native tools: fill validation, output safety and deck purpose handling."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import io
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from generators.fill import FillEngine
from generators.fill.gds import layer_selection, validate_region, validate_metal, MAX_SIDE_NM
from generators.klayout import generate, lvs
from tools import zpdk45_fill as cli


class FillContractTests(unittest.TestCase):
    def test_zero_area_has_its_own_reader_token_before_grid(self):
        for rect in ([0,0,0,100], [0,0,100,0], [1,0,1,100]):
            with self.subTest(rect=rect), self.assertRaisesRegex(ValueError, '^ZERO_AREA$'):
                validate_metal(FillEngine(), rect)
        with self.assertRaisesRegex(ValueError, '^OFF_GRID$'):
            validate_metal(FillEngine(), [1,0,101,100])
        validate_metal(FillEngine(), [0,0,100,100])

    def test_report_hash_identifies_published_gds_and_stale_pair(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);source=root/'in.gds';output=root/'out.gds';report=root/'report.json'
            source.write_bytes(b'input')
            def produce(argv, **kwargs):
                job=json.loads(Path(argv[-1]).read_text())
                Path(job['output']).write_bytes(b'new GDS')
                Path(job['report']).write_text('{"layers": []}')
                return subprocess.CompletedProcess([],0,b'',b'')
            with patch.object(cli.subprocess,'run',side_effect=produce), redirect_stdout(io.StringIO()):
                self.assertEqual(cli.run(source,output,report,['metal1']),0)
            data=json.loads(report.read_text())
            self.assertIn('output_gds_sha256',data)
            digest=data['output_gds_sha256']
            self.assertEqual(digest,hashlib.sha256(output.read_bytes()).hexdigest())
            output.write_bytes(b'another GDS')
            self.assertNotEqual(digest,hashlib.sha256(output.read_bytes()).hexdigest())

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
