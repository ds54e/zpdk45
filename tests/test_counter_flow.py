# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Flow refusal, receipts, connectivity and negative-control tests without EDA."""
import copy
import contextlib
import json
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.library_fixture import file_inventory
from generators.digital.library import LIBERTY_PATH, read
from generators.digital.flow import choices, scripts, validate, identity
from generators.digital.flow.run import Runner, StageFailure, run, sha, kit_modules, ROOT
from generators.digital.flow.physical import inventory, write_cdl
from checks.digital.counter.check import faulty_cdl
from checks.digital.routed import require_clean_drc, require_timing
from checks.digital.fracn.qualification import powered_rows


class FlowTests(unittest.TestCase):
    def test_identity_probes_stay_in_output_and_refuse_version_changes(self):
        import check_tools
        import digital_tools
        from generators.klayout import manifest
        from env.lock import load_lock
        pins = check_tools.digital_pins(load_lock())
        outputs = ['OpenROAD unused', pins['openroad']['version'], pins['opensta']['version'],
                   'Yosys '+pins['yosys']['version']+' (git sha1 fixture)']
        with tempfile.TemporaryDirectory() as directory, contextlib.chdir(directory), \
                patch.object(check_tools,'capture',side_effect=AssertionError('Global scratch used')) as capture, \
                patch.object(manifest,'check_python') as python_probe, \
                patch.object(identity.importlib.metadata,'version',
                             return_value=manifest.validate_manifest()['tools']['klayout']['version']) as layout_probe, \
                patch.object(digital_tools,'verify_programs'), patch.object(identity.os,'access',return_value=True), \
                patch.object(identity.subprocess,'run') as native:
            def replies(wrong=False):
                return [subprocess.CompletedProcess([],0,text,'') for text in
                        (outputs[0] if wrong else outputs[1],*outputs[2:])]
            native.side_effect = replies()
            with contextlib.redirect_stdout(io.StringIO()) as output:
                identity.verify()
            lines = output.getvalue().splitlines()
            self.assertEqual(len(lines), 2)
            self.assertEqual(lines[0], 'Digital image files: SHA-256 verified')
            self.assertEqual(json.loads(lines[1]), json.loads(Path('tool-versions.json').read_text()))
            python_probe.assert_called_once_with(manifest.validate_manifest())
            layout_probe.assert_any_call('klayout')
            self.assertEqual(json.loads(Path('tool-versions.json').read_text())['sta'],pins['opensta']['version'])
            capture.assert_not_called()
            native.side_effect = replies(wrong=True)
            with self.assertRaisesRegex(ValueError,'version mismatch'):
                identity.verify()

    def test_stage_failure_is_recorded_with_input_identity_and_log(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            source = out/'input.v';source.write_text('module broken; endmodule')
            runner = Runner(out,[source],2)
            with self.assertRaisesRegex(StageFailure,'synthesis failed:.*'):
                runner.stage('synthesis',[sys.executable,'-c',
                    'import sys; print("tool detailerror", end=""); sys.exit(3)'])
            receipt = json.loads((out/'flow.json').read_text())
            self.assertEqual(receipt['stages'][0]['exit_status'],3)
            self.assertEqual(receipt['stages'][0]['inputs'][str(source)],sha(source))
            self.assertEqual((out/'synthesis.log').read_text(),'tool detailerror')

    def test_synthesis_rejects_a_resize_warning_even_when_yosys_succeeds(self):
        warning = 'Warning: Resizing cell port resize.first.D from 2 bits to 1 bits.'
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            runner = Runner(out, [], 1)
            with self.assertRaisesRegex(StageFailure, 'Cell port width mismatch'):
                runner.stage('synthesis', [sys.executable, '-c', f'print({warning!r})'])
            row, = json.loads((out/'flow.json').read_text())['stages']
            self.assertEqual(row['exit_status'], 0)
            self.assertEqual(row['error'], 'Cell port width mismatch')
            self.assertIn(warning, (out/'synthesis.log').read_text())

    def test_synthesis_accepts_an_unrelated_warning(self):
        warning = 'ABC: Warning: Detected 3 multi-output cells.'
        with tempfile.TemporaryDirectory() as directory:
            runner = Runner(Path(directory), [], 1)
            log = runner.stage('synthesis', [sys.executable, '-c', f'print({warning!r})'])
            self.assertEqual(log, warning+'\n')
            self.assertNotIn('error', runner.receipt['stages'][0])

    def test_child_home_xdg_and_temporary_state_stay_below_output(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.dict(os.environ, {key: 'caller' for key in (
                    'HOME','TMPDIR','XDG_STATE_HOME','XDG_CACHE_HOME','XDG_CONFIG_HOME','XDG_DATA_HOME','XDG_RUNTIME_DIR')}):
            out = Path(directory).resolve()
            runner = Runner(out,[],1)
            expected = dict(HOME=out/'home',
                XDG_STATE_HOME=out/'home/.local/state',XDG_CACHE_HOME=out/'home/.cache',
                XDG_CONFIG_HOME=out/'home/.config',XDG_DATA_HOME=out/'home/.local/share',
                XDG_RUNTIME_DIR=out/'runtime')
            for key, path in expected.items():
                self.assertEqual(runner.env[key], str(path))
                self.assertTrue(path.is_dir())
            self.assertEqual(runner.env['TMPDIR'],'.')
            self.assertEqual((out/runner.env['TMPDIR']).resolve(),out)
            with patch('subprocess.Popen') as popen:
                process = popen.return_value.__enter__.return_value
                process.communicate.return_value = ('',None)
                process.returncode = 0
                runner.stage('environment',['tool'])
                self.assertEqual(popen.call_args.kwargs['env'],runner.env)
                self.assertEqual(popen.call_args.kwargs['cwd'],out)

    def test_imported_kit_modules_have_input_receipts(self):
        from tools import zpdk45_flow as cli
        inputs = kit_modules()
        required = {'tools/zpdk45_drc.py','checks/common.py','generators/klayout/manifest.py',
                    'generators/klayout/generate.py','env/python_requirement.py',
                    'generators/digital/flow/run.py','generators/digital/flow/scripts.py',
                    'generators/digital/platform/choices.py'}
        self.assertLessEqual(required, {p.relative_to(ROOT).as_posix() for p in inputs})
        with tempfile.TemporaryDirectory() as directory:
            runner = Runner(Path(directory),inputs,1)
            runner.stage('modules',[sys.executable,'-c','pass'])
            recorded = runner.receipt['stages'][0]['inputs']
            for name in required:
                self.assertEqual(recorded[str(ROOT/name)],sha(ROOT/name))
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = cli.main(['--top','counter4','--verilog','input.v','--sdc','input.sdc',
                                 '--out',str(Path(directory)/'unused'),'--pdk',str(Path(directory)/'absent')])
            self.assertEqual(code,2)
            self.assertEqual(stderr.getvalue(),
                'Missing installed kit for --pdk; run make pdk or select an installed kit.\n')

    def test_drc_requires_complete_non_density_rule_set_and_zeros(self):
        from generators.klayout.generate import load_tech, output_rules, render
        doc = load_tech()
        deck = render(doc)['drc/zpdk45.drc']
        rules = output_rules(doc)
        warnings = {r['id'] for r in rules if r['kind'] in ('density_min','density_max')}
        clean = {r['id']:0 for r in rules if r['id'] not in warnings}
        require_clean_drc(clean,deck,warnings)
        for bad in ({}, {k:v for k,v in clean.items() if k!='PRJ.WELL.TAP.1'},
                    {k:v for k,v in clean.items() if k!='PRJ.WELL.TAP.2'},
                    {**clean,'UNKNOWN':0}, {**clean,'PRJ.WELL.TAP.1':1},
                    {**clean,'PRJ.WELL.TAP.2':-1}):
            with self.subTest(counts=bad), self.assertRaises(AssertionError):
                require_clean_drc(bad,deck,warnings)
        with self.assertRaisesRegex(AssertionError,'Missing well-tap'):
            require_clean_drc({},'',set())

    def test_stage_timeout_is_not_success(self):
        with tempfile.TemporaryDirectory() as directory:
            runner = Runner(Path(directory),[],1)
            with patch('subprocess.Popen') as popen, patch('os.killpg') as kill:
                process = popen.return_value.__enter__.return_value
                process.communicate.side_effect = [subprocess.TimeoutExpired('tool',1),('partial output',None)]
                process.returncode = -9
                with self.assertRaises(StageFailure):
                    runner.stage('route',['tool'])
                kill.assert_called_once_with(process.pid,9)
                self.assertTrue(popen.call_args.kwargs['start_new_session'])
            self.assertEqual(runner.receipt['stages'][0]['exit_status'],-9)
            self.assertIn('partial output',(Path(directory)/'route.log').read_text())

    def test_success_without_required_outputs_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            runner = Runner(Path(directory),[],1)
            with self.assertRaisesRegex(StageFailure,'synthesis failed'):
                runner.stage('synthesis',[sys.executable,'-c','pass'],outputs=['synth.v'])
            self.assertEqual(runner.receipt['stages'][0]['exit_status'],0)
            self.assertIn('Missing stage outputs',runner.receipt['stages'][0]['error'])
            self.assertEqual(runner.receipt['stages'][0]['executable_sha256'],sha(sys.executable))

    def test_input_refusals_precede_tool_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            out=Path(directory);(out/'keep').write_text('unchanged')
            with patch('subprocess.Popen') as native:
                for top in ('invalid;top','valid'):
                    with self.assertRaises(ValueError):
                        run(top,[],'missing',out,'missing',1)
                native.assert_not_called()
            self.assertEqual((out/'keep').read_text(),'unchanged')

    def test_quotes_preserve_substitutions_and_refuse_brace_escape(self):
        self.assertEqual(scripts.quote('a $b [cmd]'),'{a $b [cmd]}')
        for bad in ('a}b','a{b','a\nb','a\\b'):
            with self.assertRaises(ValueError):scripts.quote(bad)
        for bad in ('a"b','a\nb','a\\b'):
            with self.assertRaises(ValueError):scripts.synthesis('top',[bad],'library')

    def test_inventory_refuses_truncation_duplicates_and_unknown_records(self):
        good='CELL\ti\tBUF\nPIN\ti\tA\ta\nPORT\ta\tmetal2\t0\t0\t10\t10\nUNITS\t2000\nNETS\t1\nUNWIRED\t0\n'
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'inventory'
            path.write_text(good)
            self.assertEqual(inventory(path)[3]['UNWIRED'],0)
            for bad in (good.replace('NETS\t1\n',''),good+'NETS\t1\n',good+'BOGUS\t1\n',good+'CELL\ti\tBUF\n',
                        good.replace('UNWIRED\t0','UNWIRED\t1'),good.replace('UNITS\t2000','UNITS\t0'),
                        good.replace('NETS\t1','NETS\t1\t2'),good.replace('0\t0\t10\t10','0\t0\t10')):
                path.write_text(bad)
                with self.assertRaises(ValueError):inventory(path)

    def timing(self):
        return ('SUMMARY max\nworst slack max 1.2\ntns max 0.0\n'
                'SUMMARY min\nworst slack min 0.03\ntns min 0.0\n'
                'LIMIT_SLEW_BEGIN\nLIMIT_SLEW_END\n'
                'LIMIT_CAPACITANCE_BEGIN\nLIMIT_CAPACITANCE_END\nTIMING_COMPLETE\n')

    def test_timing_missing_negative_and_duplicate_controls(self):
        text = self.timing()
        clean = validate.timing(text + 'OpenROAD finished.\n')
        self.assertTrue(validate.timing_met(clean))
        self.assertIsNone(clean['max_slew_ps'])
        self.assertIsNone(clean['max_capacitance_ff'])
        self.assertFalse(validate.timing_met(validate.timing(text.replace('slack max 1.2', 'slack max -0.1'))))
        diagnostic = 'Incomplete or diagnostic timing report'
        for bad, error in ((text + text, 'Duplicate timing report marker LIMIT_SLEW_BEGIN'),
                           (text.replace('1.2', 'nan'), 'Missing finite timing summary'),
                           (text + '[WARNING STA] incomplete\n', diagnostic),
                           (text + '[ERROR STA] incomplete\n', diagnostic),
                           (text + 'Error: incomplete\n', diagnostic)):
            with self.subTest(report=bad), self.assertRaisesRegex(ValueError, error):
                validate.timing(bad)

    def test_timing_requires_one_whole_line_per_marker(self):
        text = self.timing()
        for marker in ('LIMIT_SLEW_BEGIN', 'LIMIT_SLEW_END', 'LIMIT_CAPACITANCE_BEGIN',
                       'LIMIT_CAPACITANCE_END', 'TIMING_COMPLETE'):
            for replacement, reason in (('', 'Missing'), (f'{marker}\n{marker}\n', 'Duplicate'),
                                        (f'printed {marker}\n', 'Missing')):
                error = f'{reason} timing report marker {marker}$'
                with self.subTest(marker=marker, replacement=replacement), self.assertRaisesRegex(ValueError, error):
                    validate.timing(text.replace(marker + '\n', replacement))

    def test_timing_rejects_each_reversed_limit_section_with_a_violated_pin(self):
        text = self.timing()
        for name, row in (('slew', 'pin 0.16 0.175 -0.015 (VIOLATED)'),
                          ('capacitance', 'pin 0.014 0.015 -0.001 (VIOLATED)')):
            with self.subTest(section=name):
                begin, end = f'LIMIT_{name.upper()}_BEGIN', f'LIMIT_{name.upper()}_END'
                empty = f'{begin}\n{end}\n'
                result = validate.timing(text.replace(empty, f'{begin}\n{row}\n{end}\n'))
                self.assertEqual(result[f'{name}_violations'], 1)
                self.assertFalse(validate.timing_met(result))
                error = f'Out-of-order timing report marker {end}, expected {begin}$'
                with self.assertRaisesRegex(ValueError, error):
                    validate.timing(text.replace(empty, f'{end}\n{row}\n{begin}\n'))

    def test_timing_rejects_interleaved_swapped_and_unfinished_limit_sections(self):
        slew_begin, slew_end = 'LIMIT_SLEW_BEGIN', 'LIMIT_SLEW_END'
        cap_begin, cap_end = 'LIMIT_CAPACITANCE_BEGIN', 'LIMIT_CAPACITANCE_END'
        complete = 'TIMING_COMPLETE'
        summary = self.timing().split(slew_begin, 1)[0]
        cases = (
            ('interleaved sections', (slew_begin, cap_begin, slew_end, cap_end, complete), cap_begin, slew_end),
            ('swapped sections', (cap_begin, cap_end, slew_begin, slew_end, complete), cap_begin, slew_begin),
            ('early completion', (slew_begin, slew_end, cap_begin, complete, cap_end), complete, cap_end),
        )
        for case, markers, found, expected in cases:
            error = f'Out-of-order timing report marker {found}, expected {expected}$'
            with self.subTest(case=case), self.assertRaisesRegex(ValueError, error):
                validate.timing(summary + '\n'.join(markers) + '\n')

    def test_corner_receipt_keeps_peaks_from_passing_and_violating_checks(self):
        text = self.timing().replace(
            'LIMIT_SLEW_END', 'Report label: LIMIT_SLEW_END\n'
                              'x/Y 0.16 0.175 -0.015 (VIOLATED)\n'
                              'y/Y 0.20 0.182 0.018 (MET)\nLIMIT_SLEW_END').replace(
            'LIMIT_CAPACITANCE_END', 'x/Y 0.016 0.015 0.001 (MET)\nLIMIT_CAPACITANCE_END')
        result = validate.timing(text)
        self.assertEqual((result['slew_violations'], result['max_slew_ps']), (1, 182))
        self.assertEqual((result['capacitance_violations'], result['max_capacitance_ff']), (0, 15))
        with self.assertRaisesRegex(ValueError, 'Malformed slew'):
            validate.timing(text.replace('0.175', 'nan'))

    def test_every_corner_requires_clean_setup_and_hold(self):
        clean = validate.timing(self.timing())
        for corner in ('tt', 'ss', 'ff'):
            require_timing(clean, corner)
            for key in ('setup_slack_ns', 'hold_slack_ns', 'setup_tns_ns', 'hold_tns_ns'):
                with self.subTest(corner=corner, key=key), self.assertRaises(AssertionError):
                    require_timing({**clean, key: -0.001}, corner)
        electrical = {**clean, 'slew_violations': 1, 'capacitance_violations': 1}
        for corner in ('ss', 'ff'):
            require_timing(electrical, corner)
        with self.assertRaisesRegex(AssertionError, 'slew.*capacitance'):
            require_timing(electrical, 'tt')

    def power_def(self, extra_row=''):
        rows = ('ROW ROW_0 site 20 30 N DO 8 BY 1 STEP 10 0 ;\n'
                'ROW ROW_2 site 20 70 N DO 8 BY 1 STEP 10 0 ;\n')
        rails = ('SPECIALNETS 2 ;\n'
                 '    - VDD + ROUTED m1 5 + SHAPE FOLLOWPIN ( 20 50 ) ( 100 50 )\n'
                 '          NEW m1 5 + SHAPE FOLLOWPIN ( 20 90 ) ( 100 90 ) ;\n'
                 '    - VSS + ROUTED m1 5 + SHAPE FOLLOWPIN ( 20 30 ) ( 100 30 )\n'
                 '          NEW m1 5 + SHAPE FOLLOWPIN ( 20 70 ) ( 100 70 ) ;\n'
                 'END SPECIALNETS\n')
        return rows + extra_row + rails

    def test_power_receipt_requires_both_rails_on_each_row(self):
        definition = self.power_def()
        self.assertEqual(powered_rows(definition, 20, 'm1'), 2)
        first_row = definition.splitlines(keepends=True)[0]
        mirrored_row = 'ROW ROW_1 site 20 110 FS DO 8 BY 1 STEP 10 0 ;\n'
        for row, error in ((mirrored_row, 'Unsupported placement row ROW_1'),
                           (first_row, 'Duplicate placement row ROW_0')):
            with self.subTest(row=row), self.assertRaisesRegex(AssertionError, f'^{error}$'):
                powered_rows(self.power_def(row), 20, 'm1')
        for x, y in ((100, 90), (100, 70)):
            with self.subTest(row=y), self.assertRaisesRegex(AssertionError, 'Incomplete .* followpins'):
                shortened = definition.replace(f'( {x} {y} )', f'( {x-1} {y} )')
                powered_rows(shortened, 20, 'm1')

    def test_power_receipt_checks_row_after_diearea_on_same_line(self):
        definition = ('DIEAREA ( 0 0 ) ( 200 200 ) ; ROW ROW_1 site 20 110 FS DO 8 BY 1 STEP 10 0 ;\n'
                      + self.power_def())
        with self.assertRaisesRegex(AssertionError, '^Unsupported placement row ROW_1$'):
            powered_rows(definition, 20, 'm1')

    def test_power_receipt_checks_lowercase_row_keyword(self):
        definition = self.power_def('row ROW_1 site 20 110 FS DO 8 BY 1 STEP 10 0 ;\n')
        with self.assertRaisesRegex(AssertionError, '^Unsupported placement row ROW_1$'):
            powered_rows(definition, 20, 'm1')

    def test_power_receipt_names_row_after_newline(self):
        definition = self.power_def('ROW\nSPLIT site 20 110 FS DO 8 BY 1 STEP 10 0 ;\n')
        with self.assertRaisesRegex(AssertionError, '^Unsupported placement row SPLIT$'):
            powered_rows(definition, 20, 'm1')

    def test_power_receipt_ignores_row_property_definition(self):
        properties = 'PROPERTYDEFINITIONS\nROW row_weight INTEGER ;\nEND PROPERTYDEFINITIONS '
        self.assertEqual(powered_rows(properties + self.power_def(), 20, 'm1'), 2)

    def test_power_receipt_ignores_row_in_extension(self):
        extension = 'BEGINEXT "metadata"\nROW ROW_1 site 20 110 FS DO 8 BY 1 STEP 10 0 ;\nENDEXT\n'
        self.assertEqual(powered_rows(self.power_def() + extension, 20, 'm1'), 2)

    def test_power_receipt_checks_row_after_hash_in_identifier(self):
        tracks = 'TRACKS X 0 DO 1 STEP 10 LAYER m1#track ;\n'
        mirrored = 'ROW MIRRORED site 20 110 FS DO 8 BY 1 STEP 10 0 ;\n'
        definition = self.power_def(tracks + mirrored)
        with self.assertRaisesRegex(AssertionError, '^Unsupported placement row MIRRORED$'):
            powered_rows(definition, 20, 'm1')

    def test_power_receipt_ignores_comment_after_quote_in_identifier(self):
        # The ghost has distinct geometry but the same rail extents as ROW_2.
        header = ('DESIGN measured"tag ;\n'
                  '# " ; ROW GHOST site 20 70 N DO 4 BY 1 STEP 20 0 ;\n')
        self.assertEqual(powered_rows(header + self.power_def(), 20, 'm1'), 2)

    def test_power_receipt_keeps_semicolon_in_row_name(self):
        definition = self.power_def().replace('ROW_2', 'ROW_2;tag')
        self.assertEqual(powered_rows(definition, 20, 'm1'), 2)

    def test_power_receipt_reads_through_defaultcap(self):
        for header in ('DEFAULTCAP 1\nMINPINS 1 WIRECAP 0.1 ;\n', 'DEFAULTCAP 0\n'):
            with self.subTest(header=header):
                definition = header + 'END DEFAULTCAP\n' + self.power_def()
                self.assertEqual(powered_rows(definition, 20, 'm1'), 2)
        unknown = 'UNKNOWN 1 ;\n- entry ;\nEND UNKNOWN\n'
        with self.assertRaisesRegex(AssertionError, '^Expected END DESIGN in DEF$'):
            powered_rows(unknown + self.power_def(), 20, 'm1')

    def test_power_receipt_accepts_integral_defaultcap_spellings(self):
        for count, entries in (('-0', ''), ('0.0', ''), ('.0', ''),
                               ('0.1e+1', 'MINPINS 1 WIRECAP 0.1 ;\n'),
                               ('0x.8p1', 'MINPINS 1 WIRECAP 0.1 ;\n')):
            with self.subTest(count=count):
                definition = f'DEFAULTCAP {count}\n{entries}END DEFAULTCAP\n' + self.power_def()
                self.assertEqual(powered_rows(definition, 20, 'm1'), 2)

    def test_power_receipt_refuses_negative_or_fractional_defaultcap_counts(self):
        for count in ('-1', '0.5', '1.00000000000000001', '-1e-400', '0x.8'):
            with self.subTest(count=count):
                definition = f'DEFAULTCAP {count}\nEND DEFAULTCAP\n' + self.power_def()
                with self.assertRaisesRegex(AssertionError, '^Invalid DEFAULTCAP count in DEF$'):
                    powered_rows(definition, 20, 'm1')

    def test_power_receipt_refuses_duplicate_row_geometry(self):
        definition = self.power_def('ROW ROW_9 site 20 70 N DO 8 BY 1 STEP 10 0 ;\n')
        with self.assertRaisesRegex(AssertionError, '^Duplicate placement row geometry for ROW_9$'):
            powered_rows(definition, 20, 'm1')

    def circuit(self):
        synth={'modules':{'top':{'ports':{
            'clk':{'bits':[1],'direction':'input'},
            'd':{'bits':[2],'direction':'input'},
            'q':{'bits':[3],'direction':'output'}},
            'cells':{'ff':{'type':'DFF_X1','connections':{'CLK':[1],'D':[2],'Q':[3]},
                           'port_directions':{'CLK':'input','D':'input','Q':'output'}}}}}}
        cells={'ff':'DFF_X1','clock':'CLKBUF_X2','tap_ff':'TAP','tap_clock':'TAP'}
        pins={'ff':{'CLK':'buffered','D':'d','Q':'q'},'clock':{'A':'clk','Y':'buffered'},
              'tap_ff':{},'tap_clock':{}}
        ports=[(n,'metal2',(0,0,10,10)) for n in ('clk','d','q','VDD','VSS')]
        return synth,cells,pins,ports

    def test_clock_and_synth_connectivity_controls(self):
        synth,cells,pins,ports=self.circuit()
        self.assertEqual(validate.connectivity(synth,'top',cells,pins,ports,'TAP'),dict(taps=2,clock_buffers=1))
        for name,pin,net in [('ff','D','q'),('ff','CLK','clk'),('clock','A','buffered'),('clock','A','d')]:
            bad=copy.deepcopy(pins);bad[name][pin]=net
            with self.assertRaises(ValueError):validate.connectivity(synth,'top',cells,bad,ports,'TAP')
        bad=dict(cells);bad['clock']='BUF_X1'
        with self.assertRaises(ValueError):validate.connectivity(synth,'top',bad,pins,ports,'TAP')

    def wire_repair_circuit(self):
        synth, cells, pins, ports = self.circuit()
        cells.update(repair_data='BUF_X8', repair_clock='BUF_X8',
                     tap_repair_data='TAP', tap_repair_clock='TAP')
        pins.update(repair_data={'A': 'd', 'Y': 'repaired_d'},
                    repair_clock={'A': 'buffered', 'Y': 'repaired_clk'},
                    tap_repair_data={}, tap_repair_clock={})
        pins['ff'].update(D='repaired_d', CLK='repaired_clk')
        return synth, cells, pins, ports

    def test_wire_repair_accepts_listed_buf_x8(self):
        synth, cells, pins, ports = self.wire_repair_circuit()
        result = validate.connectivity(synth, 'top', cells, pins, ports, 'TAP',
                                       design_buffers=('repair_data',), clock_repair=('repair_clock',))
        self.assertEqual(result, dict(taps=4, clock_buffers=2, electrical_buffers=1))

    def test_wire_repair_refuses_unlisted_buf_x8(self):
        synth, cells, pins, ports = self.wire_repair_circuit()
        with self.assertRaisesRegex(ValueError, 'Unexpected physical cells'):
            validate.connectivity(synth, 'top', cells, pins, ports, 'TAP',
                                  clock_repair=('repair_clock',))

    def test_hold_buffers_preserve_synthesized_signal_connectivity(self):
        synth,cells,pins,ports = self.circuit()
        cells.update(hold_input='BUF_X1', hold_output='BUF_X2',
                     tap_hold_input='TAP', tap_hold_output='TAP')
        pins.update(hold_input={'A':'d','Y':'delayed_d'}, hold_output={'A':'early_q','Y':'q'},
                    tap_hold_input={}, tap_hold_output={})
        pins['ff'].update(D='delayed_d', Q='early_q')
        self.assertEqual(validate.connectivity(synth,'top',cells,pins,ports,'TAP'),
                         dict(taps=4,clock_buffers=1,hold_buffers=2))
        for name, pin, net in (
                ('hold_input','A','clk'), ('hold_input','A','VSS'),
                ('hold_input','A','q'), ('hold_input','Y','clk'),
                ('hold_input','A','delayed_d'), ('hold_input','Y','d'),
                ('hold_output','A','d'), ('ff','Q','q'), ('ff','D','d')):
            with self.subTest(name=name, pin=pin, net=net):
                bad = copy.deepcopy(pins)
                bad[name][pin] = net
                with self.assertRaises(ValueError):
                    validate.connectivity(synth,'top',cells,bad,ports,'TAP')
        for master in ('INV_X1', 'BUF_X8'):
            with self.subTest(hold_master=master), self.assertRaisesRegex(ValueError, 'Unexpected physical cells'):
                validate.connectivity(synth,'top',{**cells,'hold_input':master},pins,ports,'TAP')

    def test_cdl_matches_installed_pin_order_and_controls_are_structural(self):
        library='.subckt DFF_X1 D CLK Q VDD VSS\n.ends DFF_X1\n'
        with tempfile.TemporaryDirectory() as directory:
            out=Path(directory);(out/'cdl').mkdir()
            (out/'cdl/zpdk45_std.cdl').write_text(library)
            cells={str(n):'DFF_X1' for n in range(4)}
            pins={n:dict(D='d'+n,CLK='clk',Q='q'+n,VDD='VDD',VSS='VSS') for n in cells}
            ports=[(n,'metal2',(0,0,10,10)) for n in ('clk','VDD','VSS')]
            write_cdl('counter4',cells,pins,ports,out,out/'net.cdl')
            text=(out/'net.cdl').read_text()
            for kind in ('removed','swapped'):
                bad=faulty_cdl(text,kind)
                self.assertNotEqual(bad,text)
                self.assertEqual(bad.split('.subckt counter4')[0],text.split('.subckt counter4')[0])
            del pins['0']['CLK']
            with self.assertRaises(ValueError):write_cdl('counter4',cells,pins,ports,out,out/'bad.cdl')


class RoutedCDLTests(unittest.TestCase):
    def setUp(self):
        from generators.digital.stdcells.generate import build, cdl

        self.library = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.library/'cdl').mkdir()
        (self.library/'cdl/zpdk45_std.cdl').write_text(cdl(build('INV_X1')))

    def test_refuses_case_insensitive_net_collisions_before_writing(self):
        cells = {'inv': 'INV_X1'}
        for input_net, output_net, public_nets in (
                ('d', 'n64', ('n64',)), ('q', 'Q', ('q', 'Q'))):
            pins = {'inv': dict(A=input_net, Y=output_net, VDD='VDD', VSS='VSS')}
            ports = [(net, 'metal2', (0, 0, 10, 10)) for net in (*public_nets, 'VDD', 'VSS')]
            for existing in (False, True):
                with self.subTest(input_net=input_net, output_net=output_net, existing=existing):
                    target = self.library/f'{output_net}-{existing}.cdl'
                    original = b'previous CDL\r\n'
                    if existing:
                        target.write_bytes(original)
                    with self.assertRaisesRegex(ValueError, '^CDL net-name collision$'):
                        write_cdl('routed', cells, pins, ports, self.library, target)
                    if existing:
                        self.assertEqual(target.read_bytes(), original)
                    else:
                        self.assertFalse(target.exists())

    def test_preserves_public_names_and_distinct_encoded_private_names(self):
        pins = {
            'inv0': dict(Y='D', A='in', VDD='VDD', VSS='VSS'),
            'inv1': dict(Y='d', A='D', VDD='VDD', VSS='VSS'),
            'inv2': dict(Y='out', A='d', VDD='VDD', VSS='VSS'),
        }
        cells = dict.fromkeys(pins, 'INV_X1')
        ports = [(net, 'metal2', (0, 0, 10, 10)) for net in ('in', 'out', 'VDD', 'VSS')]
        ports.append(('out', 'metal2', (20, 0, 30, 10)))
        target = self.library/'routed.cdl'
        write_cdl('routed', cells, pins, ports, self.library, target)

        from generators.klayout.netlist_ref import subcircuits

        definitions, _ = subcircuits(target.read_text())
        _, public, instances = definitions['routed']
        self.assertEqual(public, ['VDD', 'VSS', 'in', 'out'])
        self.assertEqual([instance[1:-1] for instance in instances], [
            ['in', 'N44', 'VDD', 'VSS'],
            ['N44', 'N64', 'VDD', 'VSS'],
            ['N64', 'out', 'VDD', 'VSS'],
        ])


# Reviewed project choices, independent of the generator's values.
RECORDED_CHOICES = dict(CLOCK_BUFFERS=('CLKBUF_X1','CLKBUF_X2'), CLOCK_ROOT='CLKBUF_X2',
    CTS_OPTIONS=('-sink_clustering_enable','-sink_clustering_size','6',
                 '-sink_clustering_max_diameter','30','-dont_use_dummy_load'),
    HOLD_BUFFERS=('BUF_X1','BUF_X2','BUF_X4'), WIRE_BUFFERS=('BUF_X1','BUF_X2','BUF_X4','BUF_X8'), HOLD_MARGIN_NS=0.025, DIRECT_HOLD_MARGIN_NS=0.014,
    TAPPED_UTILIZATION=0.55,
    ELECTRICAL_MARGIN_PERCENT=15, SCALED_STRAP_PITCH_MULTIPLIER=4, CRITICAL_NETS_PERCENTAGE=0,
    WIRE_REPAIR_LENGTH_UM=75, CLOCK_WIRE_REPAIR_LENGTH_UM=60,
    STAGE_TIMEOUT_SECONDS=240, ROUTING_TIMEOUT_SECONDS=600,
    FLOW_CHECK_GRACE_SECONDS=120,
    FRACN_SETUP_SLACK_FRACTION=0.10, FRACN_PEAK_RSS_LIMIT_BYTES=3_000_000_000,
    FRACN_ADDRESS_SPACE_BYTES=4 * 1024**3)


class DerivedFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from generators.digital.platform.generate import install
        from generators.digital.techlef.generate import generate
        from generators.digital.stdcells.lef import generate as cell_lef
        cls.scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.scratch.cleanup)
        cls.pdk = Path(cls.scratch.name)/'pdk'
        file_inventory(cls.pdk/LIBERTY_PATH)
        libraries = read(cls.pdk/LIBERTY_PATH)
        install(cls.pdk)
        lef = cls.pdk/'libs.tech/lef/zpdk45.tech.lef'
        lef.parent.mkdir(parents=True)
        lef.write_text(generate())
        library = cls.pdk/'libs.ref/zpdk45_std'
        (library/'lef').mkdir(parents=True)
        (library/'lef/zpdk45_std.lef').write_text(cell_lef())
        cls.liberty = libraries.path('tt')
        cls.fast_liberty = libraries.path('ff')
        cls.slow_liberty = libraries.path('ss')
        cls.sdc = cls.pdk/'clock.sdc'

    def assert_choices(self):
        self.assertEqual({key:value for key,value in vars(choices).items() if key.isupper()},
                         RECORDED_CHOICES)

    def test_recorded_choices_and_each_changed_choice_is_detected(self):
        self.assert_choices()
        for key, value in RECORDED_CHOICES.items():
            changed = value+1 if isinstance(value,int) else value+('changed',) if isinstance(value,tuple) else 'changed'
            with self.subTest(choice=key), patch.object(choices,key,changed):
                with self.assertRaises(AssertionError):
                    self.assert_choices()

    def generated(self):
        result = dict(scripts.stages(self.pdk,'counter4',self.liberty,self.sdc))
        result['hold-repair'] = scripts.hold_repair(self.pdk,self.fast_liberty,self.sdc)
        result['hold-check'] = scripts.hold_check(self.pdk,self.fast_liberty,self.sdc)
        result['parasitics'] = scripts.parasitics(self.pdk,self.liberty,self.sdc)
        result['timing'] = scripts.timing(self.pdk,self.liberty,self.sdc)
        return result

    def test_nominal_spef_estimate_includes_propagated_clocks(self):
        propagated = 'set_propagated_clock [all_clocks]'
        estimate = 'estimate_parasitics -placement -spef_file nominal.spef'
        lines = scripts.parasitics(self.pdk, self.liberty, self.sdc).splitlines()
        sdc = next(line for line in lines if line.startswith('read_sdc '))
        self.assertLess(lines.index(sdc), lines.index(propagated))
        self.assertLess(lines.index(propagated), lines.index(estimate))
        for corner in ('tt', 'ss', 'ff'):
            lib = self.liberty.parent / self.liberty.name.replace('-tt-', f'-{corner}-')
            timing_lines = scripts.timing(self.pdk, lib, self.sdc).splitlines()
            self.assertIn('read_spef {nominal.spef}', timing_lines)

    def assert_derived(self, stages):
        # Read installed files independently of the flow's parsing helpers.
        platform = self.pdk/'libs.tech/openroad'
        config = dict(line.removeprefix('export ').split(' = ',1)
                      for line in (platform/'config.mk').read_text().splitlines() if line.startswith('export '))
        orientation = (platform/'floorplan.tcl').read_text().split('getOrient] ne "', 1)[1].split('"', 1)[0]
        self.assertIn('getOrient] ne {'+orientation+'}', stages['floorplan'])
        for name, text in stages.items():
            if name != 'floorplan':
                self.assertEqual([line.split()[-1] for line in text.splitlines() if line.startswith('set_wire_rc ')],
                                 [config['MIN_ROUTING_LAYER']]*2, name)
        bounds = (platform/'tracks.tcl').read_text().split('-signal ',1)[1].split()[0].split('-')
        directions = {}
        current = None
        for line in (self.pdk/'libs.tech/lef/zpdk45.tech.lef').read_text().splitlines():
            tokens = line.split()
            if line.startswith('LAYER '):
                current = tokens[1]
            elif tokens and tokens[0]=='DIRECTION':
                directions[current] = tokens[1]
        ordered = list(directions)
        allowed = ordered[ordered.index(bounds[0]):ordered.index(bounds[1])+1]
        horizontal, vertical = (next(n for n in allowed if directions[n]==direction)
                                for direction in ('HORIZONTAL','VERTICAL'))
        self.assertEqual([line for line in stages['placement'].splitlines() if line.startswith('place_pins ')],
                         [f'place_pins -hor_layers {horizontal} -ver_layers {vertical}'])
        for stage in ('clock-tree', 'hold-repair'):
            self.assertIn('getName] eq {'+config['TAP_CELL_NAME']+'}',stages[stage])

    def test_rc_pin_layers_and_tap_master_follow_installed_files(self):
        self.assert_derived(self.generated())
        platform = self.pdk/'libs.tech/openroad'
        # Alter each installed input, ensuring the scripts follow that input.
        for path, old, new in (
                (platform/'config.mk','MIN_ROUTING_LAYER = metal2','MIN_ROUTING_LAYER = metal4'),
                (platform/'tracks.tcl','-signal metal2-metal10','-signal metal4-metal10'),
                (self.pdk/'libs.tech/lef/zpdk45.tech.lef','DIRECTION VERTICAL','DIRECTION HORIZONTAL'),
                (platform/'floorplan.tcl','getOrient] ne "R'+'0"','getOrient] ne "TEST_ORIENT"'),
                (platform/'config.mk','TAP_CELL_NAME = TAPCELL_X1','TAP_CELL_NAME = TEST_TAP')):
            original = path.read_text()
            self.assertIn(old,original)
            # Change only the first direction so both directions remain available.
            path.write_text(original.replace(old,new,1))
            try:
                self.assert_derived(self.generated())
            finally:
                path.write_text(original)

    def test_each_wrong_derived_stage_value_is_detected(self):
        stages = self.generated()
        self.assert_derived(stages)
        pin_line = next(line for line in stages['placement'].splitlines() if line.startswith('place_pins '))
        tap = scripts.tap_master(self.pdk/'libs.tech/openroad')
        for stage, old, new in (
                ('timing','set_wire_rc -signal -layer metal2','set_wire_rc -signal -layer metal10'),
                ('timing','set_wire_rc -clock -layer metal2','set_wire_rc -clock -layer metal10'),
                ('placement',pin_line,pin_line.replace('-hor_layers ', '-hor_layers wrong_')),
                ('placement',pin_line,pin_line.replace('-ver_layers ', '-ver_layers wrong_')),
                ('clock-tree','getName] eq {'+tap+'}','getName] eq {WRONG_TAP}')):
            with self.subTest(stage=stage,value=old):
                self.assertIn(old,stages[stage])
                bad = {**stages,stage:stages[stage].replace(old,new)}
                with self.assertRaises(AssertionError):
                    self.assert_derived(bad)

    def test_flow_collects_imported_kit_modules(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(Runner,'stage',return_value=''):
            out = Path(directory)/'out'
            runner = run('counter4',[ROOT/'examples/digital/counter4/counter4.v'],
                         ROOT/'examples/digital/counter4/counter4.sdc',out,self.pdk,1)
            self.assertLessEqual(set(kit_modules()),set(runner.inputs))

    def test_cli_passes_verilog_sources_to_synthesis_in_order(self):
        from tools import zpdk45_flow as cli

        with tempfile.TemporaryDirectory() as directory, patch.object(Runner, 'stage', return_value=''):
            work = Path(directory)
            leaf, helper, top = (work/name for name in ('z leaf.v', 'a helper.v', 'top.v'))
            for source, module in ((leaf, 'leaf'), (helper, 'helper'), (top, 'top')):
                source.write_text(f'module {module}; endmodule\n')
            sdc = work/'top.sdc'
            sdc.touch()
            cases = (
                ('single', ['--verilog', str(top)], (top,)),
                ('grouped', ['--verilog', str(leaf), str(helper), str(top)], (leaf, helper, top)),
                ('repeated', ['--verilog', str(leaf), str(helper), '--verilog', str(top)],
                 (leaf, helper, top)),
            )
            for name, verilog_args, expected in cases:
                with self.subTest(form=name):
                    out = work/name
                    self.assertEqual(cli.main(['--top', 'top', *verilog_args, '--sdc', str(sdc),
                                               '--out', str(out), '--pdk', str(self.pdk)]), 0)
                    lines = (out/'synthesis.ys').read_text().splitlines()
                    read_verilog = [line for line in lines if line.startswith('read_verilog ')]
                    paths = ' '.join(f'"{source.resolve()}"' for source in expected)
                    self.assertEqual(read_verilog, [f'read_verilog {paths}'])

    def test_cli_rejects_missing_verilog_in_earlier_group_before_staging(self):
        from tools import zpdk45_flow as cli

        with tempfile.TemporaryDirectory() as directory, patch.object(Runner, 'stage', return_value='') as stage:
            work = Path(directory)
            top = work/'top.v'
            top.write_text('module top; endmodule\n')
            sdc = work/'top.sdc'
            sdc.touch()
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = cli.main(['--top', 'top', '--verilog', str(work/'missing.v'),
                                 '--verilog', str(top), '--sdc', str(sdc),
                                 '--out', str(work/'out'), '--pdk', str(self.pdk)])
            self.assertEqual(code, 2)
            self.assertEqual(stderr.getvalue(), 'Missing flow input\n')
            stage.assert_not_called()

    def test_antenna_repair_and_routed_check_order(self):
        stages = self.generated()
        names = list(stages)
        self.assertLess(names.index('global-route'), names.index('detailed-route'))
        before = stages['global-route']
        repair = 'repair_antennas TIELO -jumper_only -iterations 5 -ratio_margin 20'
        guard = ('    if {[regexp -lineanchor {^NONDEFAULTRULE } $lef]} {\n'
                 '        error "Cannot read antenna ratios from technology LEF with a non-default rule"\n'
                 '    }\n')
        restore = 'dict for {rule ratio} $saved {$rule setDiffPAR $ratio}'
        ordered = ('\nglobal_route ', 'odb::write_tech_lef $tech $path',
                   guard, 'foreach {section name} [regexp',
                   'dict set saved $rule [dict get $original [$layer getName]]',
                   '$rule setDiffPAR [$rule getPAR]', repair, restore,
                   '\nwrite_guides route.guide', '\nwrite_db global.odb')
        self.assertEqual(sorted(ordered, key=before.index), list(ordered))
        after = stages['detailed-route']
        self.assertIn('read_db {global.odb}', after)
        self.assertNotIn('read_guides', after)
        self.assertLess(after.index('\ndetailed_route '),
                        after.index('[check_antennas -report_file antennas.rpt]'))
        platform = (self.pdk/'libs.tech/openroad/route.tcl').read_text()
        route_stop = ('set zpdk45_route_drvs [detailed_route_num_drvs]\n'
                      'puts "ROUTE_DRVS $zpdk45_route_drvs"\n'
                      'if {$zpdk45_route_drvs != 0} {\n'
                      '    error "Detailed routing violations: $zpdk45_route_drvs (route.drc)"\n'
                      '}\n')
        platform_order = (*ordered[:-1], '\ndetailed_route ', route_stop,
                          '[check_antennas -report_file antennas.rpt]',
                          '\nif {$zpdk45_antenna_violations != 0} {',
                          'error "Routed antenna violations:',
                          '\nwrite_def routed.def', '\nwrite_db routed.odb')

        def assert_platform_order(text):
            for marker in platform_order:
                self.assertIn(marker, text)
            self.assertEqual(sorted(platform_order, key=text.index), list(platform_order))
            self.assertNotRegex(text[text.index(ordered[0]):text.index(restore)],
                                r'(?m)^[ \t]*write_db\b')

        assert_platform_order(platform)
        for old, new in ((guard, ''),
                         ('$zpdk45_route_drvs != 0', '$zpdk45_route_drvs > 1'),
                         (route_stop, 'write_db routed.odb\n'+route_stop),
                         ('$zpdk45_antenna_violations != 0', '$zpdk45_antenna_violations < 0'),
                         (repair, 'write_db premature.odb\n        '+repair)):
            with self.subTest(marker=old):
                self.assertIn(old, platform)
                with self.assertRaises(AssertionError):
                    assert_platform_order(platform.replace(old, new, 1))

    def test_routed_antenna_count_fails_detailed_route(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(Runner, 'stage') as stage:
            run('counter4', [ROOT/'examples/digital/counter4/counter4.v'],
                ROOT/'examples/digital/counter4/counter4.sdc', Path(directory)/'out',
                self.pdk, 1, repair_hold=False)
            detailed, = (call.args for call in stage.call_args_list if call.args[0] == 'detailed-route')
            outputs = detailed[3]
        text = self.generated()['detailed-route']
        clean = 'ROUTED_ANTENNA_VIOLATIONS 0\n'
        for log, report, reason in (
                (clean, True, None),
                (clean, False, 'Missing stage outputs: antennas.rpt'),
                ('ROUTED_ANTENNA_VIOLATIONS 2\n', True, 'Routed antenna violations: 2'),
                ('', True, 'Missing or invalid routed antenna count'),
                (clean*2, True, 'Missing or invalid routed antenna count')):
            with self.subTest(log=log, report=report), tempfile.TemporaryDirectory() as directory, \
                    patch('subprocess.Popen') as popen:
                out = Path(directory)
                for name in ('routed.odb', 'routed.def', 'routed.v', 'inventory.tsv'):
                    (out/name).touch()
                if report:
                    (out/'antennas.rpt').touch()
                process = popen.return_value.__enter__.return_value
                process.communicate.return_value = (log, None)
                process.returncode = 0
                runner = Runner(out, [], 1)
                if reason:
                    with self.assertRaisesRegex(StageFailure, 'detailed-route failed'):
                        runner.openroad('detailed-route', text, 'openroad', outputs=outputs)
                    self.assertIn(reason, runner.receipt['stages'][0]['error'])
                    self.assertIn(reason, (out/'detailed-route.log').read_text())
                else:
                    runner.openroad('detailed-route', text, 'openroad', outputs=outputs)
                    self.assertNotIn('error', runner.receipt['stages'][0])

    def test_user_flow_sets_clock_clusters_and_repairs_data_wires_at_slow_corner(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(Runner, 'stage', return_value=''):
            out = Path(directory)/'out'
            run('counter4', [ROOT/'examples/digital/counter4/counter4.v'],
                ROOT/'examples/digital/counter4/counter4.sdc', out, self.pdk, 1)
            placement = (out/'placement.tcl').read_text().splitlines()
            self.assertEqual([line for line in placement if line.startswith('read_liberty ')],
                             [f'read_liberty {{{self.slow_liberty}}}'])
            margin = choices.ELECTRICAL_MARGIN_PERCENT
            repair_design = f'repair_design -slew_margin {margin} -cap_margin {margin}'
            wire_length = f'-max_wire_length {choices.WIRE_REPAIR_LENGTH_UM}'
            repair = f'{repair_design} {wire_length}'
            self.assertLess(placement.index(' estimate_parasitics -placement'), placement.index(repair))
            self.assertLess(placement.index(repair), placement.index('if {$placement_changed} {'))
            self.assertIn(' set report [open placement-buffers.txt w]', placement)
            clock_tree = (out/'clock-tree.tcl').read_text().splitlines()
            self.assertIn(f'read_liberty {{{self.liberty}}}', clock_tree)
            buffers = ' '.join(choices.CLOCK_BUFFERS)
            cts = (f'clock_tree_synthesis -root_buf {choices.CLOCK_ROOT} -buf_list {{{buffers}}} '
                   + ' '.join(choices.CTS_OPTIONS))
            clock_repair = f'repair_clock_nets -max_wire_length {choices.CLOCK_WIRE_REPAIR_LENGTH_UM}'
            self.assertLess(clock_tree.index(cts), clock_tree.index(clock_repair))
            late = (out/'post-clock-repair.tcl').read_text().splitlines()
            self.assertEqual([line for line in late if line.startswith('read_liberty ')],
                             [f'read_liberty {{{self.slow_liberty}}}'])
            self.assertLess(late.index('read_db {clock.odb}'), late.index('set_propagated_clock [all_clocks]'))
            self.assertLess(late.index('set_propagated_clock [all_clocks]'),
                            late.index(' estimate_parasitics -placement'))
            self.assertIn(repair_design, late)
            self.assertLess(late.index('file copy placement-buffers.txt design-buffers.txt'),
                            late.index(' set report [open design-buffers.txt a]'))
            refine = 'global_placement -skip_initial_place -pad_right $tap_sites'
            self.assertNotIn(refine, placement + clock_tree)
            self.assertEqual(late.count(refine), 1)
            self.assertLess(late.index('if {$placement_changed} {'), late.index(refine))
            self.assertLess(late.index('if {[file exists scaled-floorplan.tsv]} {'), late.index(refine))
            self.assertLess(late.index('set_placement_padding -global -right $tap_sites'),
                            late.index(refine))
            self.assertLess(late.index(refine), late.index('detailed_placement'))
            self.assertIn('write_db electrical.odb', late)
            self.assertIn('read_db {electrical.odb}', (out/'hold-repair.tcl').read_text().splitlines())

    def test_flow_repairs_hold_with_fast_liberty_and_configured_margin(self):
        from tools import zpdk45_flow as cli

        def assert_hold_library(text):
            lines = text.splitlines()
            self.assertEqual([line for line in lines if line.startswith('read_liberty ')],
                             [f'read_liberty {{{self.fast_liberty}}}'])

        for margin, direct in ((choices.HOLD_MARGIN_NS, choices.DIRECT_HOLD_MARGIN_NS), (0.031, 0.019)):
            with self.subTest(margin=margin, direct=direct), tempfile.TemporaryDirectory() as directory, \
                    patch.object(Runner,'stage',return_value=''), \
                    patch.multiple(choices, HOLD_MARGIN_NS=margin, DIRECT_HOLD_MARGIN_NS=direct):
                out = Path(directory)/'out'
                self.assertEqual(cli.main(['--top','counter4','--verilog',
                    str(ROOT/'examples/digital/counter4/counter4.v'),'--sdc',
                    str(ROOT/'examples/digital/counter4/counter4.sdc'),'--out',str(out),
                    '--pdk',str(self.pdk),'--hold-dont-touch','reset_sample',
                    '--hold-dont-touch','state[2]']), 0)
                hold = (out/'hold-repair.tcl').read_text()
                check = (out/'hold-check.tcl').read_text()
                for text in (hold, check):
                    assert_hold_library(text)
                    self.assertIn(f'set margin {margin}', text.splitlines())
                    self.assertIn(f'set direct_margin {direct}', text.splitlines())
                    self.assertIn('set protected_names [list {reset_sample} {state[2]}]', text.splitlines())
                    wrong_corner = text.replace(str(self.fast_liberty), str(self.liberty))
                    with self.assertRaises(AssertionError):
                        assert_hold_library(wrong_corner)
                self.assertIn(' repair_timing -hold -hold_margin $margin', hold.splitlines())
                self.assertIn('set net [sta::find_net $name]', hold)
                self.assertIn('  set_dont_touch $net', hold.splitlines())
                self.assertIn('read_db {hold.odb}', check.splitlines())
                self.assertIn('if {$worst < $direct_margin}', check)
                for name in ('floorplan', 'clock-tree', 'power-grid', 'global-route',
                             'detailed-route', 'parasitics', 'timing-tt'):
                    lines = (out/f'{name}.tcl').read_text().splitlines()
                    self.assertEqual([line for line in lines if line.startswith('read_liberty ')],
                                     [f'read_liberty {{{self.liberty}}}'], name)

    def test_timing_stages_report_passing_and_violating_electrical_checks(self):
        expected = [
            'report_check_types -max_slew -max_count $limit_count -digits 9 -no_line_splits',
            'report_check_types -max_capacitance -max_count $limit_count -digits 9 -no_line_splits',
        ]
        lines = self.generated()['timing'].splitlines()
        self.assertIn('set limit_count [expr {[llength [get_pins -hierarchical *]]'
                      ' + [llength [get_ports *]]}]', lines)
        self.assertEqual([line for line in lines if line.startswith('report_check_types ')],
                         expected)

    def test_hold_script_requires_repair_order_and_checks(self):
        stages = self.generated()

        def assert_hold_steps(repair, check):
            repair_steps = (
                ' if {$net eq "NULL"} {error "Unknown hold repair net: $name"}',
                '  set_dont_touch $net',
                'lassign [worst_direct_hold [direct_hold_pairs]] direct_before',
                'if {$direct_before < $direct_margin} {',
                ' repair_timing -hold -hold_margin $direct_margin',
                'exclude_direct_hold_paths [direct_hold_pairs]',
                ' repair_timing -hold -hold_margin $margin',
                'check_placement -verbose',
                'foreach net $protected {unset_dont_touch $net}',
                'write_db hold.odb',
            )
            check_steps = (
                'lassign [worst_direct_hold $pairs] worst connection',
                ' if {$worst < $direct_margin} {',
                'exclude_direct_hold_paths $pairs',
                'if {[sta::worst_slack -min] < $margin} {',
                ' other_hold_error "Hold slack is below the margin after legalizing hold repair" $protected_names',
            )
            for script, steps in ((repair, repair_steps), (check, check_steps)):
                lines = script.splitlines()
                for step in steps:
                    self.assertIn(step, lines)
                positions = [lines.index(step) for step in steps]
                self.assertEqual(positions, sorted(positions))

        hold = {name: stages[f'hold-{name}'] for name in ('repair', 'check')}
        assert_hold_steps(**hold)
        faults = (
            ('repair', ' if {$net eq "NULL"} {error "Unknown hold repair net: $name"}'),
            ('repair', ' repair_timing -hold -hold_margin $direct_margin'),
            ('repair', 'exclude_direct_hold_paths [direct_hold_pairs]'),
            ('repair', 'foreach net $protected {unset_dont_touch $net}'),
            ('check', 'exclude_direct_hold_paths $pairs'),
            ('check', 'if {[sta::worst_slack -min] < $margin} {'),
        )
        for stage, line in faults:
            faulted = {**hold, stage: hold[stage].replace(line+'\n', '')}
            with self.subTest(stage=stage, line=line), self.assertRaises(AssertionError):
                assert_hold_steps(**faulted)
