# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Housekeeping regressions: refusal reasons, publication and check receipts."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from checks.fill.check import require_density_before
from generators.fill.gds import REFUSALS
from generators.klayout import lvs
from tools import zpdk45_fill as fill


class FillSafetyTests(unittest.TestCase):
    def test_density_preconditions_detect_vacuous_success(self):
        for name in ('row', 'analog', 'wide'):
            require_density_before(name, [{'rule':'PRJ.DENSITY.1'}])
            for markers in ([], [{'rule':'PRJ.DENSITY.2'}], [{'rule':'METAL1.2'}]):
                with self.subTest(name=name,markers=markers), self.assertRaisesRegex(AssertionError, 'no pre-fill density deficit'):
                    require_density_before(name, markers)

    def test_cut_guard_uses_both_adjacent_cuts_from_stack(self):
        doc=lvs.load_tech()
        for render in (lvs.render, lvs.render_api):
            text=render(doc).split('def zpdk45_guard_fill(input)',1)[1].split('\ndef ',1)[0]
            for name,adjacent in (('metal1',('contact','via1')),('metal2',('via1','via2'))):
                layer=next(l for l in doc['layers.json']['layers'] if l['name']==name)
                block=text.split(f"layout.layer({layer['gds_layer']}, {layer['purposes']['fill']})))",1)[1]
                block=block.split('touching = fill.interacting(drawing)',1)[0]
                for cut in adjacent:
                    definition=next(l for l in doc['layers.json']['layers'] if l['name']==cut)
                    self.assertIn(f"layout.layer({definition['gds_layer']}, {definition['purposes']['drawing']})",block)
                self.assertEqual(block.count('drawing = drawing + cut'),len(adjacent))

    def test_reader_reason_tokens_and_unknown_output_are_sanitized(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);source=root/'in.gds';source.write_bytes(b'fixture')
            for token in (*REFUSALS, 'untrusted\nprivate tool text'):
                result=subprocess.CompletedProcess([],2,b'',token.encode())
                with patch.object(fill.subprocess,'run',return_value=result), redirect_stderr(io.StringIO()) as error:
                    code=fill.main(['--layout',str(source),'--output',str(root/'out.gds'),
                        '--report',str(root/'report.json'),'--layers','metal1'])
                expected=token if token in REFUSALS else 'READER_FAILURE'
                self.assertEqual(code,2)
                self.assertEqual(error.getvalue(),f'Error: {expected}: {REFUSALS[expected]}\n')
                self.assertFalse((root/'out.gds').exists())
                self.assertFalse((root/'report.json').exists())

    def test_gds_replacement_failure_preserves_old_report(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);source=root/'in.gds';output=root/'out.gds';report=root/'report.json'
            source.write_bytes(b'input')
            def produce(argv, **kwargs):
                job=json.loads(Path(argv[-1]).read_text())
                Path(job['output']).write_bytes(b'new GDS')
                Path(job['report']).write_text(json.dumps({'layers': [
                    {'layer': 'metal1', 'fill_shapes': 1,
                     'after': [{'fraction': 0.5, 'below_minimum': False, 'above_maximum': False}]}
                ]}))
                return subprocess.CompletedProcess([],0,b'',b'')
            replace=fill.os.replace
            for failing in (output,report):
                output.write_bytes(b'old GDS');report.write_text('old report')
                def publish(source,target):
                    if target==failing:raise OSError('Injected publication failure')
                    replace(source,target)
                with patch.object(fill.subprocess,'run',side_effect=produce), \
                        patch.object(fill.os,'replace',side_effect=publish), \
                        redirect_stderr(io.StringIO()) as error,redirect_stdout(io.StringIO()):
                    code=fill.main(['--layout',str(source),'--output',str(output),
                        '--report',str(report),'--layers','metal1'])
                self.assertEqual(code,2)
                self.assertEqual(output.read_bytes(),b'old GDS' if failing==output else b'new GDS')
                self.assertEqual(report.read_text(),'old report')
                if failing==report:
                    self.assertIn('the output GDS was already replaced',error.getvalue())
                else:
                    self.assertNotIn('already replaced',error.getvalue())
                self.assertNotIn(str(root),error.getvalue())
                self.assertFalse(list(root.glob('.zpdk45-fill-*')))


class LibertyProbeTests(unittest.TestCase):
    def test_all_probe_failures_are_could_not_run_with_one_sentence(self):
        from checks import common
        from checks.liberty import check
        from generators.digital.liberty import run
        failures=[dict(side_effect=FileNotFoundError('private path')),dict(side_effect=PermissionError('private path')),
                  dict(side_effect=subprocess.TimeoutExpired('ngspice',900)),
                  dict(side_effect=subprocess.CalledProcessError(1,'ngspice')),
                  dict(return_value=b'ngspice-43'),dict(return_value=b'ngspice-44.20'),dict(return_value=b'\xff')]
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            work=root/'build/liberty-regeneration';work.mkdir(parents=True)
            for corner in check.CORNERS:
                (work/(corner+'.lib')).write_text('fixture')
                (work/(corner+'.json')).write_text(json.dumps({'cells': {'INV_X1': {}}}))
            for failure in failures:
                with self.subTest(failure=failure),patch.object(check,'ROOT',root), \
                        patch.object(common,'BUILD',root/'checks'),patch.object(check.sta,'program'), \
                        patch.object(check.subprocess,'check_output',**failure) as probe, \
                        patch.object(check,'measure_key') as measure, \
                        patch('sys.argv',['check','--out',str(root/'result.json')]),redirect_stdout(io.StringIO()) as output:
                    with self.assertRaisesRegex(OSError,'^Liberty simulator version probe could not run with pinned ngspice 44.2$'):
                        check.validate(root/'direct', directory=work)
                    self.assertEqual(common.main('liberty', lambda out: check.validate(out, directory=work)), 2)
                self.assertEqual(output.getvalue(),'liberty: could not run\n')
                receipt=json.loads((root/'result.json').read_text())
                self.assertEqual(receipt['status'],'could not run')
                self.assertEqual(receipt['error'],'Liberty simulator version probe could not run with pinned ngspice 44.2; see build/checks/liberty/error.log')
                self.assertEqual(probe.call_args.kwargs['timeout'],900)
                self.assertNotIn('text',probe.call_args.kwargs)
                measure.assert_not_called()
                with patch.object(run,'ROOT',root),patch.object(check.sta,'program'), \
                        patch.object(run,'generate',return_value=dict(status='pass')), \
                        patch.object(check.record,'input_identities',return_value={}), \
                        patch.object(check.record,'publish') as publish, \
                        patch.object(check.subprocess,'check_output',**failure), \
                        patch.object(check.writer,'read_library',return_value={}), \
                        patch('sys.argv',['liberty','--out',str(root/'published')]),redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(run.main(),2)
                self.assertEqual(output.getvalue(),'Liberty regeneration could not run: Liberty simulator version probe could not run with pinned ngspice 44.2\n')
                publish.assert_not_called()


class SharedMergeTests(unittest.TestCase):
    def test_def_reader_configuration_inventory_and_missing_master(self):
        from collections import Counter
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        import sys
        from generators.digital.flow import physical
        from checks.digital.platform import physical as platform
        self.assertIs(platform.read_def,physical.read_def)
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);(root/'tech').mkdir();(root/'libs.tech/openroad').mkdir(parents=True)
            (root/'tech/layers.json').write_text(json.dumps(dict(database_unit_nm=dict(value=.5))))
            (root/'libs.tech/openroad/def-gds-map.json').write_text(json.dumps({'metal2':dict(layer=12,datatype=0)}))
            for fault in (None,'top','dbu','inventory','empty'):
                with self.subTest(fault=fault):
                    db=MagicMock();macros=MagicMock();layout=MagicMock();top=MagicMock();master=MagicMock()
                    master.name='BUF_X1';master.is_empty.return_value=fault=='empty'
                    layout.dbu=.002 if fault=='dbu' else .0005
                    top.each_inst.return_value=[] if fault=='inventory' else [SimpleNamespace(cell_index=1)]
                    layout.cell.side_effect=lambda name: (None if fault=='top' else top) if name=='TOP' else master
                    db.Layout.side_effect=[macros,layout]
                    with patch.dict(sys.modules,{'klayout':SimpleNamespace(db=db),'klayout.db':db}):
                        if fault:
                            with self.assertRaises(ValueError):
                                physical.read_def(root/'route.def',root,'TOP',Counter(BUF_X1=1),root/'def.map')
                        else:
                            result=physical.read_def(root/'route.def',root,'TOP',Counter(BUF_X1=1),root/'def.map')
                            self.assertEqual(result,(layout,top,Counter(BUF_X1=1)))
                    conf=db.LoadLayoutOptions.return_value.lefdef_config
                    self.assertEqual(conf.dbu,.0005)
                    self.assertEqual(conf.macro_resolution_mode,2)
                    self.assertEqual(conf.macro_layouts,[macros])
                    for flag in ('obstructions','lef_pins','labels','lef_labels','cell_outlines',
                                 'placement_blockages','regions','blockages','fills'):
                        self.assertIs(getattr(conf,'produce_'+flag),False)
                    for flag in ('pins','routing','special_routing','via_geometry'):
                        self.assertIs(getattr(conf,'produce_'+flag),True)
                    macros.read.assert_called_once_with(str(root/'libs.ref/zpdk45_std/gds/BUF_X1.gds'))
                    self.assertEqual((root/'def.map').read_text(),'metal2 PIN,NET,SPNET,VIA 12 0\n')

    def test_both_merge_callers_use_the_shared_reader(self):
        from collections import Counter
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        import sys
        from generators.digital.flow import physical, validate, scripts
        from checks.digital.platform import physical as platform
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);source=root/'routed.def';source.write_text('COMPONENTS 1 ;\n- inst BUF_X1 ;\nEND COMPONENTS\n')
            layout=MagicMock();top=MagicMock();actual=Counter(BUF_X1=1)
            db=MagicMock()
            # Supply a usable native-reader fixture too: a reverted caller
            # must fail because it bypasses read_def, rather than on setup.
            (root/'libs.tech/openroad').mkdir(parents=True)
            (root/'libs.tech/openroad/def-gds-map.json').write_text('{}')
            master=MagicMock();master.name='BUF_X1';master.is_empty.return_value=False
            layout.dbu=.0005
            layout.cell.side_effect=lambda name: top if name in ('route_fixture','TOP') else master
            top.each_inst.side_effect=lambda: iter([SimpleNamespace(cell_index=1)])
            db.Layout.side_effect=lambda: layout
            with patch.dict(sys.modules,{'klayout':SimpleNamespace(db=db),'klayout.db':db}), \
                    patch.object(platform,'read_def',return_value=(layout,top,actual)) as reader:
                self.assertEqual(platform.merge(source,root/'routed.gds',root),dict(actual))
            reader.assert_called_once_with(source,root,'route_fixture',actual,root/'routed.map')
            layout.write.assert_called_once()
            with patch.object(platform,'read_def',side_effect=ValueError('Merged cell inventory differs')):
                with self.assertRaisesRegex(AssertionError,'Merged cell inventory differs'):
                    platform.merge(source,root/'routed.gds',root)
            (root/'tech').mkdir()
            (root/'tech/layers.json').write_text(json.dumps(dict(database_unit_nm=dict(value=.5),
                layers=[dict(name='metal2',gds_layer=12,purposes=dict(label=1))])))
            (root/'synth.json').write_text('{}')
            with patch.dict(sys.modules,{'klayout':SimpleNamespace(db=db),'klayout.db':db}), \
                    patch.object(physical,'inventory',return_value=(dict(inst='BUF_X1'),{},
                        [('P','metal2',(0,0,10,10))],dict(UNITS=2000,NETS=1,UNWIRED=0))), \
                    patch.object(validate,'connectivity',return_value=dict(taps=1)), \
                    patch.object(scripts,'tap_master',return_value='TAPCELL_X1'), \
                    patch.object(physical,'write_cdl'), \
                    patch.object(physical,'read_def',return_value=(layout,top,actual)) as reader:
                physical.merge(root,root,'TOP')
            reader.assert_called_once_with(source,root,'TOP',actual,root/'def.map')
            self.assertEqual(json.loads((root/'physical.json').read_text())['cells_by_type'],dict(actual))
