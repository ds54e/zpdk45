# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
from hashlib import sha256
import json
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.digital import harvest_replay, sta_card
from checks.digital.paths.compare import MacroLiberty
from checks.digital.sram_ctrl import boundary_paths as boundary
from checks.evidence_schema import validate_receipt
from examples.digital.sram_ctrl.binding import EXAMPLE
from tools.strict_io import canonical_json, parse_strict_json

CS, READS = boundary.CONTROL_PATH, ('DOUT[0]', 'DOUT[1]')
INSTANCE = 'ZPDK45_SRAM_4X2 sram (.CLK(clk), .CS(sram_cs), .DOUT(sram_dout));'
NETLIST = f'module top (input clk, output [1:0] sram_dout);\n  wire sram_cs;\n  {INSTANCE}\nendmodule\n'
TABLE = 'cell_rise (delay) { values ("0.1"); }'
LIBERTY = f'library (std) {{ cell (DFF) {{ pin (Q) {{ timing () {{ {TABLE} }} }} }} }}\n'
HEADER, NETS = '*SPEF "IEEE 1481-1998"\n', ('sram_cs', r'sram_dout\[0\]', r'sram_dout\[1\]')
BLOCKS = {net: f'*D_NET {net} 0.2\n*CAP\n1 {net}:1 0.2\n*RES\n1 {net}:1 {net}:2 3.0\n*END\n' for net in NETS}
SPEF = HEADER + ''.join(BLOCKS.values())

def setUpModule():
    global ROOT
    unittest.addModuleCleanup((directory := TemporaryDirectory()).cleanup)
    ROOT = Path(directory.name).resolve()

def seal(body):
    return body | dict(handoff_sha256=sha256(canonical_json(body)[:-1]).hexdigest())

def inputs(paths, netlist=NETLIST, stdcell_liberty=LIBERTY, spef=SPEF, nets=3):
    digests, files = dict(sdc_sha256=boundary.SDC_SHA256), {}
    for name, text in zip(boundary.ARTIFACTS, (netlist, stdcell_liberty, spef)):
        digests[f'{name}_sha256'] = digest = sha256(text.encode()).hexdigest()
        files[f'{name}_path'] = path = ROOT / f'{name}-{digest}'
        path.write_text(text)
    digests['sram_liberty_sha256'] = sha256(boundary.SRAM_LIBERTY.read_bytes()).hexdigest()
    # The bytes of canonical_json without its newline, except that a NaN record can still be sealed.
    observed = sha256(json.dumps(paths, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    handoff = seal(digests | dict(spef_annotated_nets=nets, paths_sha256=observed))
    return digests | files | dict(clock_period_ns=2.0, corner='tt_1p00V_27C', opensta_version='3.1.0',
                                  waveform_bytes_retained=0, timing_handoff=handoff)

def trusted(binding):
    return (binding['timing_handoff'] or {}).get('handoff_sha256')

def records(**change):
    """Synthetic numbers; `change` applies to the control path."""
    clean = dict(read_spef_loaded=True, unannotated_nets=0)
    read = clean | dict(early_ps=390.0, late_ps=410.0, spice_ps=400.0, row_near_ps=370.0, row_far_ps=372.0,
                        macro_cell='ZPDK45_SRAM_4X2', launch_pin='CLK', when='CS & !WE')
    control = clean | dict(arrival_early_ps=100.0, arrival_late_ps=120.0, spice_ps=110.0, setup_slack_ps=1800.0,
                           hold_slack_ps=100.0, launch_kind='register', endpoint='sram/CS', setup_check='setup_rising',
                           hold_check='hold_rising')
    return {pin: read | dict(output_pin=pin) for pin in READS} | {CS: control | change}

def run(paths=None, files=None, **change):
    """The caller here trusts whatever handoff the binding carries; trust itself is tested separately."""
    paths = records() if paths is None else paths
    binding = inputs(paths, **(files or {})) | change
    return boundary.evaluate_sram_ctrl_boundaries(binding, paths, trusted(binding))


class MacroLibertyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        repository = Path(__file__).resolve().parents[1]
        cls.std = (repository/'liberty/zpdk45_std__tt_1p00V_27C__max.lib').read_text()

    def test_shipped_sram_uses_characterized_pin_loads(self):
        liberty = MacroLiberty(self.std)
        liberty.add_macros(boundary.SRAM_LIBERTY.read_text())
        cell = 'ZPDK45_SRAM_4X2'
        for pin, rise, fall in (('A[1]', 2.62875, 2.62879), ('DIN[0]', 2.83009, 2.83013),
                                ('CLK', 21.78894, 21.08615)):
            with self.subTest(pin=pin):
                self.assertAlmostEqual(liberty.pin_load_ff(cell, pin, True), rise, places=5)
                self.assertAlmostEqual(liberty.pin_load_ff(cell, pin, False), fall, places=5)

    def test_macro_libraries_keep_independent_load_units(self):
        liberty = MacroLiberty(self.std)
        text = '''library (macro) {
            capacitive_load_unit (1, ff);
            cell (FF_MACRO) { pin (P) { capacitance : 5.0; } }
        }'''
        liberty.add_macros(text)
        liberty.add_macros(text.replace('FF_MACRO', 'PF_MACRO').replace('(1, ff)', '(0.25, pf)'))
        self.assertEqual(liberty.pin_load_ff('FF_MACRO', 'P', True), 5.)
        self.assertEqual(liberty.pin_load_ff('PF_MACRO', 'P', True), 1250.)
        for declaration in ('', 'capacitive_load_unit : ff;', 'capacitive_load_unit (1, nf);',
                            'capacitive_load_unit (0, ff);', 'capacitive_load_unit (-1, pf);',
                            'capacitive_load_unit (nan, ff);', 'capacitive_load_unit (1e308, pf);'):
            with self.subTest(declaration=declaration):
                with self.assertRaisesRegex(ValueError, 'macro Liberty capacitive_load_unit'):
                    liberty.add_macros(text.replace('FF_MACRO', 'BAD').replace(
                        'capacitive_load_unit (1, ff);', declaration))
        self.assertNotIn('BAD', liberty.cells)
        for value in ('nan', 'inf', '-inf', '1e308'):
            with self.subTest(value=value):
                invalid = text.replace('FF_MACRO', 'BAD').replace('(1, ff)', '(1, pf)').replace('5.0', value)
                malformed = MacroLiberty(self.std)
                malformed.add_macros(invalid)
                with self.assertRaisesRegex(ValueError, 'finite macro Liberty capacitance'):
                    malformed.pin_load_ff('BAD', 'P', True)

    def test_bus_child_attributes_override_inherited_attributes(self):
        text = '''library (macro) {
            capacitive_load_unit (1, ff);
            type (bits) { base_type : array; bit_from : 1; bit_to : 0; }
            cell (MACRO) {
                bus (A) { bus_type : bits; direction : input; capacitance : 3.0;
                    pin (A[1]) { rise_capacitance : 5.0; }
                    pin ("A[0]") { capacitance : 7.0; }
                }
            }
        }'''
        liberty = MacroLiberty(self.std)
        liberty.add_macros(text)
        self.assertEqual(liberty.pin('MACRO', 'A[1]').attrs['direction'], 'input')
        self.assertEqual(liberty.pin_load_ff('MACRO', 'A[1]', True), 5.)
        self.assertEqual(liberty.pin_load_ff('MACRO', 'A[1]', False), 3.)
        self.assertEqual(liberty.pin_load_ff('MACRO', 'A[0]', False), 7.)
        for child in ('A[1]', 'A[2]', 'B[0]'):
            with self.subTest(child=child):
                invalid = text.replace('MACRO', 'BAD').replace('"A[0]"', f'"{child}"')
                with self.assertRaisesRegex(ValueError, 'Invalid or duplicate bus child pin'):
                    liberty.add_macros(invalid)
        cells, scales = liberty.cells.copy(), liberty.macro_cap_scale.copy()
        for extra, error in (
            ('bus (A) { bus_type : bits; pin ("A[1]") { capacitance : 9; } }', 'repeats the bus'),
            ('pin ("A[1]") { capacitance : 9; }', 'repeats the pin'),
            ('pin (P) {} pin (P) {}', 'repeats the pin'),
        ):
            invalid = text.replace('cell (MACRO) {', 'cell (FIRST) {} cell (BAD) {')
            invalid = invalid.replace('\n            }', f'\n                {extra}\n            }}', 1)
            with self.subTest(extra=extra):
                with self.assertRaisesRegex(ValueError, error):
                    liberty.add_macros(invalid)
                self.assertTrue(liberty.cells == cells)
                self.assertEqual(liberty.macro_cap_scale, scales)
        invalid = text.replace('cell (MACRO)', 'type (bits) { bit_from : 1; bit_to : 1; } cell (BAD)')
        with self.assertRaisesRegex(ValueError, 'repeats the type'):
            liberty.add_macros(invalid)
        self.assertTrue(liberty.cells == cells)
        self.assertEqual(liberty.macro_cap_scale, scales)


class BoundaryPathTests(unittest.TestCase):
    def verdicts(self, receipt):
        return [row['verdict'] for row in receipt['paths'].values()]

    def test_sta_card_reads_the_export_and_unmeasured_stays_inconclusive(self):
        receipt = validate_receipt(run())
        self.assertEqual((receipt['verdict'], self.verdicts(receipt)), ('PASS', ['PASS'] * 3))
        self.assertTrue(all(control['passed'] for control in receipt['negative_controls']))
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        (root / 'sram_ctrl/run').mkdir(parents=True)
        export = dict(design='sram_ctrl', status='measured', macro_boundary_paths=receipt['sta_card_macro_boundary_paths'])
        (root / 'sram_ctrl/run/comparison.json').write_text(json.dumps(export))
        loaded = sta_card.comparison_paths(root, 'sram_ctrl')
        self.assertEqual([path['rows'] for path in loaded], [boundary.ROWS, boundary.ROWS, []])
        self.assertEqual(sta_card.judge(loaded)['verdict'], 'PASS')
        sdc = (EXAMPLE / 'sram_ctrl.sdc').read_bytes()
        # The sealed handoff binds the constraints before the clock-port slew was added.
        port_slew = b'set_input_transition 0.04 [get_ports clk]\n'
        self.assertEqual(sdc.count(port_slew), 1)
        original_sdc = sdc.replace(port_slew, b'', 1)
        self.assertEqual((sha256(original_sdc).hexdigest(), b'-period 2.0 ' in sdc), (boundary.SDC_SHA256, True))
        self.assertIn(f'cell ({boundary.MACRO_CELL})'.encode(), boundary.SRAM_LIBERTY.read_bytes())
        receipt = run(records(spice_ps=None))
        self.assertEqual((receipt['verdict'], self.verdicts(receipt)), ('INCONCLUSIVE', ['PASS', 'PASS', 'INCONCLUSIVE']))
        self.assertEqual((receipt['indistinguishable_candidates'], receipt['next_best_probe']['discriminates']), ([CS], [CS]))
        self.assertIsNone(receipt['sta_card_macro_boundary_paths'][2]['spice_ps'])

    def test_defects_fail_only_their_path_and_export_nothing(self):
        reads = (dict(when='CS & WE'), dict(launch_pin='WE'), dict(output_pin='DOUT'), dict(macro_cell=0), dict(row_far_ps=369),
                 dict(row_near_ps=1000, row_far_ps=1100), dict(row_near_ps=391, row_far_ps=400), dict(row_far_ps=411))
        control = (dict(setup_slack_ps=-1), dict(hold_slack_ps=-1), dict(setup_slack_ps=-1, spice_ps=None),
                   dict(spice_ps=133.0), dict(spice_ps=89.0), dict(spice_ps=float('nan')), dict(arrival_early_ps=121.0),
                   dict(unannotated_nets=False), dict(rows=['row_near']), dict(row_far_ps=1.0), dict(endpoint='other/WE'),
                   dict(launch_kind='input_port'), dict(setup_check='setup_falling'), dict(hold_check='hold_falling'))
        for name, changes in ((READS[0], reads), (READS[1], reads), (CS, control)):
            for change in changes:
                (paths := records())[name].update(change)
                receipt = run(paths)
                wanted = ['FAIL' if key == name else 'PASS' for key in (*READS, CS)]
                self.assertEqual((receipt['verdict'], self.verdicts(receipt)), ('FAIL', wanted), (name, change))
                self.assertEqual(receipt['sta_card_macro_boundary_paths'], [])
        (paths := records())[READS[0]].update(row_near_ps=390.0, row_far_ps=410.0)
        self.assertEqual(run(paths)['verdict'], 'PASS')

    def test_spice_arrival_beyond_sta_consumes_slack(self):
        # STA arrives at 100 to 120 ps. Both SPICE values are inside the 10% tolerance, so only slack decides.
        for side, spice, excess in (('setup', 130.0, 10.0), ('hold', 95.0, 5.0)):
            for slack, verdict in ((1.0, 'FAIL'), (excess, 'PASS')):
                receipt = run(records(spice_ps=spice, **{f'{side}_slack_ps': slack}))
                self.assertEqual((receipt['verdict'], self.verdicts(receipt)), (verdict, ['PASS', 'PASS', verdict]), side)
                self.assertEqual(receipt['paths'][CS][f'effective_{side}_slack_ps'], slack - excess)

    def test_input_binding_fails_closed(self):
        other = sha256(b'replacement').hexdigest()
        for key, value, reason in (('clock_period_ns', 4.0, 'SDC period'), ('sdc_sha256', other, 'controller SDC'),
                                   ('sram_liberty_sha256', other, 'shipped SRAM'), ('spef_sha256', None, 'SHA-256'),
                                   ('waveform_bytes_retained', 1, 'waveform'),
                                   *((f'{name}_sha256', other, 'timing_handoff') for name in boundary.ARTIFACTS),
                                   # A wrong, absent or directory path, and None, which is how a missing key reads.
                                   *((f'{name}_path', path, f'{name}_path') for name in boundary.ARTIFACTS
                                     for path in (boundary.SRAM_LIBERTY, ROOT / 'absent', ROOT, None))):
            receipt = run(**{key: value})
            self.assertEqual((receipt['verdict'], reason in ' '.join(receipt['levers'])), ('FAIL', True), (key, value))
        sealed = inputs(records())['timing_handoff']
        body = {key: value for key, value in sealed.items() if key != 'handoff_sha256'}
        for handoff in (None, body, sealed | {'spef_annotated_nets': 2}, seal(body | {'spef_annotated_nets': 0}),
                        seal(body | {'netlist_sha256': other}), sealed | {'extra': float('nan')},
                        seal({key: value for key, value in body.items() if key != 'spef_sha256'})):
            self.assertEqual(run(timing_handoff=handoff)['verdict'], 'FAIL', handoff)

    def test_trusted_digest_binds_artifacts_and_observations(self):
        binding = inputs(paths := records())
        reference, judge = trusted(binding), boundary.evaluate_sram_ctrl_boundaries
        self.assertEqual(judge(binding, paths, reference)['input_digests']['handoff_sha256'], reference)
        for expected in (None, '', 'z' * 64, reference.upper(), sha256(b'other').hexdigest()):
            self.assertNotIn('handoff_sha256', (receipt := judge(binding, paths, expected))['input_digests'])
            self.assertEqual(receipt['verdict'], 'FAIL', expected)
        # Digests changed in binding and handoff and sealed again: only the trusted digest can tell.
        for name, text in zip(boundary.ARTIFACTS, (NETLIST, LIBERTY, SPEF)):
            other = inputs(paths, **{name: text + '\n'})
            mixed = binding | {key: other[key] for key in (f'{name}_sha256', 'timing_handoff')}
            cases = (mixed, reference), (other, reference), (other, trusted(other))
            self.assertEqual([judge(made, paths, kept)['verdict'] for made, kept in cases], ['FAIL', 'FAIL', 'PASS'])
        later = inputs(changed := records(spice_ps=111.0))
        self.assertEqual([lever[:12] for lever in judge(binding, changed, reference)['levers']], ['paths differ'])
        self.assertEqual([judge(later, changed, kept)['verdict'] for kept in (reference, trusted(later))], ['FAIL', 'PASS'])
        self.assertEqual(judge(binding, paths | {CS: paths[CS] | {'extra': object()}}, reference)['verdict'], 'FAIL')

    def test_artifact_content_must_show_the_routed_boundary(self):
        wide, nets, cs = NETLIST.replace('4X2', '8X2'), ''.join(BLOCKS.values()), BLOCKS['sram_cs']
        stubs = {'netlist': (wide, NETLIST + wide, NETLIST.replace(INSTANCE, f'// {INSTANCE}'), f'/* {NETLIST} */',
                        *(NETLIST.replace(old, '') for old in ('.CLK(clk), ', '.CS(sram_cs), ', 'sram_dout));', 'sram_dout'))),
            'stdcell_liberty': (f'/* {LIBERTY} */', f'// {LIBERTY}', LIBERTY.replace(TABLE, ''),
                                LIBERTY.replace(TABLE, 'note : "cell_rise (t) { values (1); }";'),
                                LIBERTY.replace(TABLE, 'cell_rise (t) { }'), f'library (r) {{ timing () {{ {TABLE} }} }}',
                                *(LIBERTY.replace('"0.1"', bad) for bad in ('', '"none"', '"0.1, nan"', '"1e999"', '"1" "2"')),
                                LIBERTY.replace(TABLE, TABLE + ' fall_constraint (t) { values ("none"); }')),
            'spef': (HEADER, nets, f'{HEADER}/* {nets} */', SPEF.replace('*END\n', '', 1), SPEF + BLOCKS['sram_cs'],
                     *(SPEF.replace(BLOCKS[net], BLOCKS[net].replace(net, 'unrelated')) for net in NETS),
                     *(SPEF.replace(cs, f'*D_NET sram_cs 0.2\n*CAP\n*RES\n{r}*END\n') for r in ('', '1 launch_cs:Q 3\n')),
                     *(SPEF.replace('*RES\n', f'{bad}\n*RES\n', 1) for bad in ('1 0.2', '1 a b c 0.2', '1 a b no', 'x a 0.2')),
                     SPEF.replace('*END', '2 launch_cs:Q 3\n*END', 1), SPEF.replace('*CAP\n', '1 a:1 0.2\n*CAP\n', 1),
                     SPEF + '*D_NET x 1\n*RES\n1 a 3\n*END\n')}
        for name, texts in stubs.items():
            for text in texts:
                receipt = run(files={name: text})
                self.assertEqual((receipt['verdict'], receipt['levers'][0].split('_path')[0]), ('FAIL', name), text)
        self.assertEqual(run(files=dict(nets=4))['verdict'], 'FAIL')
        # Other spellings that routing tools write: a name map, a concatenation and bit-wise ports.
        mapped = HEADER + '*NAME_MAP\n' + ''.join(f'*{index} {net}\n' for index, net in enumerate(NETS, 1)) + '*PORTS\n*1 I\n'
        mapped += ''.join(BLOCKS[net].replace(f'*D_NET {net} ', f'*D_NET *{index} ') for index, net in enumerate(NETS, 1))
        for files in (dict(spef=mapped), dict(spef=SPEF.replace('*RES\n', '2 sram_cs:1 other:1 1e-3\n*RES\n', 1)),
                      dict(stdcell_liberty=LIBERTY.replace('("0.1")', '( \\\n "0.1, 2e-3", \\\n "-0.4, .5" )')),
                      dict(netlist=NETLIST.replace('(sram_dout)', r'({\sram_dout[1] , \sram_dout[0] })')),
                      dict(netlist=NETLIST.replace('DOUT(sram_dout)', r'DOUT[0](\sram_dout[0] ), .DOUT[1](sram_dout[1])'))):
            self.assertEqual(run(files=files)['verdict'], 'PASS', files)

    def test_negative_controls_fail_and_missing_inputs_are_unsupported(self):
        (unread := records())['DOUT[0]'].update(read_spef_loaded=False)
        self.assertEqual(self.verdicts(run(unread)), ['FAIL', 'PASS', 'PASS'])
        self.assertIn('classification', run(records(rows=boundary.ROWS))['paths'][CS]['reasons'][0])
        forced = run(records(spice_ps=None, claimed_verdict='PASS'))
        self.assertEqual((forced['verdict'], self.verdicts(forced)[2]), ('FAIL', 'FAIL'))
        # A judge that no longer rejects anything must be caught by all three controls.
        with patch.object(boundary, 'judge_path', return_value=dict(verdict='PASS')):
            self.assertEqual([control['passed'] for control in boundary.negative_controls()], [False] * 3)
        for name in (*READS, CS):
            self.assertEqual(run({key: row for key, row in records().items() if key != name})['verdict'], 'UNSUPPORTED')
        self.assertEqual(run(records() | {'DOUT': {}})['verdict'], 'UNSUPPORTED')
        for change in (dict(opensta_version='3.0.0'), dict(corner='ss_0p90V_125C')):
            self.assertEqual(run(**change)['verdict'], 'UNSUPPORTED')

    def test_receipt_is_signed_and_replays(self):
        receipt = run()
        body = {key: value for key, value in receipt.items() if key != 'sha256'}
        self.assertEqual((receipt['sha256'], receipt['metrics']['waveform_bytes_retained']),
                         (harvest_replay.body_digest(body), 0))
        with TemporaryDirectory() as directory:
            boundary.publish_receipt(out := (root := Path(directory).resolve()) / 'receipt.json', receipt)
            for verdict, tampered in (('PASS', 0), ('FAIL', 1)):
                summary = harvest_replay.replay([str(root)])
                counts = [summary['metrics'][f'{kind}_count'] for kind in ('unsigned', 'tampered', 'waveform_violation')]
                self.assertEqual((summary['verdict'], counts), (verdict, [0, tampered, 0]))
                out.write_bytes(out.read_bytes().replace(b'SRAM controller', b'SRAM Controller'))
        exact = [(count, count) for count in (1, 10 ** 12 - 1, 10 ** 12, 10 ** 15)]  # a byte count has no timing bound
        for given, recorded in (*exact, (None, -1), (False, -1), (0.0, -1), (-2, -1), (10 ** 400, -1)):
            receipt = run(waveform_bytes_retained=given)
            self.assertEqual((receipt['verdict'], receipt['metrics']['waveform_bytes_retained']), ('FAIL', recorded))
        self.assertEqual(boundary.evaluate_sram_ctrl_boundaries(None, None)['metrics']['waveform_bytes_retained'], -1)

    def test_openroad_escaped_bus_bits_match_the_spef_names(self):
        bus, spef = r'\controller.macro_read_data', SPEF.replace('sram_dout', 'controller.macro_read_data')
        for pins in (f'.DOUT({bus} )', f'.DOUT({{{bus} [1] ,\n {bus} [0] }})', f'.DOUT[0]({bus} [0]), .DOUT[1]({bus} [1])'):
            files = dict(netlist=NETLIST.replace('.DOUT(sram_dout)', pins), spef=spef)
            self.assertEqual(run(files=files)['verdict'], 'PASS', pins)
            self.assertEqual(run(files=files | dict(spef=SPEF))['verdict'], 'FAIL', pins)

    def test_publish_refuses_open_parents_links_and_overwrite(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        boundary.publish_receipt(out := root / 'receipt.json', receipt := run())
        self.assertEqual((stat.S_IMODE(out.stat().st_mode), parse_strict_json(out.read_bytes(), out.name)), (0o600, receipt))
        self.assertRaises(FileExistsError, boundary.publish_receipt, out, receipt)
        (root / 'link').symlink_to(root / 'absent')
        self.assertRaises(ValueError, boundary.publish_receipt, root / 'link', receipt)
        (root / 'open').mkdir()
        (root / 'open').chmod(0o755)
        self.assertRaisesRegex(ValueError, '0700', boundary.publish_receipt, root / 'open/receipt.json', receipt)
        self.assertEqual(sorted(path.name for path in root.iterdir()), ['link', 'open', 'receipt.json'])
