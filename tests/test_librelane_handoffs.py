# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check LibreLane handoffs without running the EDA tools."""
from contextlib import redirect_stdout
from copy import copy
from dataclasses import dataclass
import io
import json
from pathlib import Path
import re
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from checks.digital.fracn import qualification
from generators.digital.flow import scripts
from generators.digital.flow.run import Runner, sha
from generators.digital.library import LIBERTY_PATH, read
from generators.digital.librelane.generate import CORNER_NAMES
from tests.library_fixture import file_inventory
from tests.librelane_steps import _load_handoffs


@dataclass(frozen=True)
class TapVector:
    x: int = 0
    y: int = 0


@dataclass(frozen=True)
class TapTransform:
    x: int
    y: int = 0
    rotated: bool = False

    def __mul__(self, offset):
        x, y = (-offset.y, offset.x) if self.rotated else (offset.x, offset.y)
        if isinstance(offset, TapVector):
            return TapVector(x, y)
        return TapTransform(self.x + x, self.y + y, self.rotated)


class LibreLaneTapGeometryTests(unittest.TestCase):
    def setUp(self):
        self.handoffs = _load_handoffs()
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        lef = work/'cells.lef'
        lef.write_text('MACRO BUF_X1\n  SIZE 1 BY 2 ;\nEND BUF_X1\n'
                       'MACRO DFF_X1\n  SIZE 1 BY 2 ;\nEND DFF_X1\n'
                       'MACRO TAP\n  SIZE 0.5 BY 2 ;\nEND TAP\n')
        self.config = {'DESIGN_NAME': 'core', 'CELL_LEFS': [lef], 'WELLTAP_CELL': 'TAP'}
        self.gds = work/'core.gds'

    @staticmethod
    def instance(name, *transforms):
        return SimpleNamespace(cell=SimpleNamespace(name=name), cell_index=name,
                               cplx_trans=transforms[0], is_regular_array=lambda: len(transforms) > 1,
                               cell_inst=SimpleNamespace(cell_index=name,
                                                         each_cplx_trans=lambda: iter(transforms)))

    def tap_handles(self, instances, expected):
        top = SimpleNamespace(each_inst=lambda: iter(instances))
        layout = Mock(dbu=0.001)
        layout.cell.return_value = top
        db = SimpleNamespace(Layout=lambda: layout, Trans=TapTransform)
        modules = {'klayout': SimpleNamespace(db=db), 'klayout.db': db}
        with patch.dict('sys.modules', modules):
            result_layout, result_top, taps = self.handoffs.tap_geometry(
                SimpleNamespace(config=self.config), {self.handoffs.DesignFormat.GDS: self.gds}, expected)
        layout.read.assert_called_once_with(str(self.gds))
        layout.cell.assert_called_once_with(self.config['DESIGN_NAME'])
        self.assertIs(result_layout, layout)
        self.assertIs(result_top, top)
        return taps

    def test_singletons_and_unlisted_instance(self):
        cell = self.instance('BUF_X1', TapTransform(0))
        tap = self.instance('TAP', TapTransform(1000))
        unlisted = self.instance('UNLISTED', TapTransform(5000))
        taps = self.tap_handles([cell, tap, unlisted], 1)
        self.assertEqual(len(taps), 1)
        self.assertIs(taps[0], tap)

    def test_matching_rotated_arrays_return_one_tap_handle(self):
        cells = self.instance('BUF_X1', TapTransform(0, 0, True), TapTransform(3000, 0, True),
                              TapTransform(0, 4000, True), TapTransform(3000, 4000, True))
        tap_array = self.instance('TAP', TapTransform(3000, 5000, True), TapTransform(0, 5000, True),
                                  TapTransform(3000, 1000, True), TapTransform(0, 1000, True))
        taps = self.tap_handles([cells, tap_array], 4)
        self.assertEqual(len(taps), 1)
        self.assertIs(taps[0], tap_array)
        with self.assertRaisesRegex(AssertionError, 'Streamed tap count differs from the routed inventory'):
            self.tap_handles([cells, tap_array], 1)

    def test_missing_extra_and_misplaced_array_taps(self):
        cells = self.instance('BUF_X1', TapTransform(0), TapTransform(3000))
        first, second = TapTransform(1000), TapTransform(4000)
        for fault, placements, routed_count in (
                ('missing', (first,), 1), ('extra', (first, second, TapTransform(7000)), 2),
                ('wrong position', (first, TapTransform(4500)), 2),
                ('wrong orientation', (first, TapTransform(4000, rotated=True)), 2)):
            with self.subTest(fault=fault):
                taps = self.instance('TAP', *placements)
                with self.assertRaisesRegex(AssertionError, 'A placed cell lacks an abutting tap'):
                    self.tap_handles([cells, taps], routed_count)

    def test_equal_positions_and_count_require_equal_multiplicity(self):
        cells = self.instance('BUF_X1', TapTransform(0), TapTransform(3000))
        repeated_cell = self.instance('BUF_X1', TapTransform(0))
        taps = self.instance('TAP', TapTransform(1000), TapTransform(4000))
        repeated_tap = self.instance('TAP', TapTransform(4000))
        with self.assertRaisesRegex(AssertionError, 'A placed cell lacks an abutting tap'):
            self.tap_handles([cells, repeated_cell, taps, repeated_tap], 3)

    def test_missing_array_tap_with_all_flops_repacked(self):
        placements = [TapTransform(x, 2000, True) for x in (0, 3000, 6000, 9000)]
        taps = self.instance('TAP', *(trans * TapTransform(1000) for trans in placements))
        instances = [self.instance('DFF_X1', *placements[:2]),
                     self.instance('DFF_X1', *placements[2:]), taps]
        self.assertEqual(self.tap_handles(instances, 4), [taps])
        with self.assertRaises(StopIteration):
            next(inst for inst in instances
                 if inst.cell.name.startswith('DFF_X') and not inst.is_regular_array())

        def cell_array(name, trans, a=TapVector(), b=TapVector(), na=1, nb=1):
            return self.instance(name, *(
                TapTransform(trans.x + i*a.x + j*b.x, trans.y + i*a.y + j*b.y, trans.rotated)
                for i in range(na) for j in range(nb))).cell_inst

        scratch_instances = [copy(inst) for inst in instances]
        top = SimpleNamespace(each_inst=lambda: iter(scratch_instances),
                              bbox=lambda: SimpleNamespace(width=lambda: 10000, height=lambda: 3000),
                              insert=lambda array: scratch_instances.append(
                                  SimpleNamespace(cell=SimpleNamespace(name=array.cell_index),
                                                  cell_inst=array)))
        scratch = Mock()
        scratch.cell.return_value = top
        layout = Mock()
        layout.dup.return_value = scratch
        streamed = Mock(dbu=0.001)
        streamed.cell.return_value = top
        db = SimpleNamespace(Layout=lambda: streamed, Trans=TapTransform,
                             Vector=TapVector, CellInstArray=cell_array)
        modules = {'klayout': SimpleNamespace(db=db), 'klayout.db': db}
        flow = SimpleNamespace(config=self.config)
        state = {self.handoffs.DesignFormat.GDS: self.gds}
        self.handoffs.State.side_effect = lambda state, *, overrides: {**state, **overrides}
        with patch.dict('sys.modules', modules):
            message = self.handoffs.missing_array_tap(self.gds.parent, flow, state, layout, 4)
        self.assertEqual(message, 'A placed cell lacks an abutting tap')
        broken = str(self.gds.with_name('missing-array-tap.gds'))
        scratch.write.assert_called_once_with(broken)
        streamed.read.assert_called_once_with(broken)
        self.assertCountEqual(
            [trans for inst in scratch_instances if inst.cell.name == 'DFF_X1'
             for trans in inst.cell_inst.each_cplx_trans()],
            [*placements, TapTransform(0, 12001, True)])
        self.assertEqual(self.tap_handles(instances, 4), [taps])


class LibreLaneTimingReceiptTests(unittest.TestCase):
    def setUp(self):
        self.handoffs = _load_handoffs()
        work = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.kit = work/'pdk'
        directory = self.kit/LIBERTY_PATH
        record = file_inventory(directory, ('min', 'max'))
        for name, entry in record['files'].items():
            path = directory/name
            path.write_text(f'library ("{path.stem}") {{}}\n')
            entry['sha256'] = sha(path)
        (directory/'record.json').write_text(json.dumps(record))
        libraries = read(directory)
        self.pairs = {corner: libraries.timing(corner) for corner in CORNER_NAMES}
        self.config = {'DESIGN_NAME': 'counter4',
                       'LIB': {name: self.pairs[corner] for corner, name in CORNER_NAMES.items()},
                       'STA_CORNERS': tuple(CORNER_NAMES.values()),
                       'DEFAULT_CORNER': CORNER_NAMES['tt']}

        platform = self.kit/'libs.tech/openroad'
        platform.mkdir(parents=True)
        config_mk = platform/'config.mk'
        config_mk.write_text('export MIN_ROUTING_LAYER = metal2\n')
        rc = platform/'rc.tcl'
        rc.write_text('set_cmd_units -resistance ohm -capacitance pF -distance um\n')
        sdc = work/'counter4.sdc'
        sdc.write_text('create_clock -period 1 [get_ports clk]\n')
        runner = Runner(work/'reports', [sdc, config_mk, rc], 1)
        self.reports = runner.out
        self.spef = self.reports/'nominal.spef'
        self.spef.write_text(
            '*SPEF "ieee 1481-1999"\n*DESIGN "counter4"\n'
            '*DATE ""\n*VENDOR "ZPDK45"\n*PROGRAM "OpenROAD"\n*VERSION ""\n'
            '*DESIGN_FLOW "NAME_SCOPE LOCAL" "PIN_CAP NONE"\n'
            '*DIVIDER /\n*DELIMITER :\n*BUS_DELIMITER []\n'
            '*T_UNIT 1 NS\n*C_UNIT 1 PF\n*R_UNIT 1 OHM\n*L_UNIT 1 HENRY\n'
            '*PORTS\nclk I\n*D_NET clk 0.001\n*CONN\n*P clk I\n*CAP\n1 clk 0.001\n*END\n')
        timing_log = (
            'SUMMARY max\nworst slack max 0.1\ntns max 0\nPath Group: clk\nPath Type: max\n'
            'SUMMARY min\nworst slack min 0.01\ntns min 0\nPath Group: clk\nPath Type: min\n'
            'LIMIT_SLEW_BEGIN\nLIMIT_SLEW_END\nLIMIT_CAPACITANCE_BEGIN\nLIMIT_CAPACITANCE_END\n'
            'TIMING_COMPLETE\n')
        with patch('subprocess.Popen') as popen, redirect_stdout(io.StringIO()):
            process = popen.return_value.__enter__.return_value
            process.communicate.return_value = (timing_log, None)
            process.returncode = 0
            for corner, pair in self.pairs.items():
                runner.openroad(f'timing-{corner}', scripts.timing(self.kit, pair, sdc),
                                'openroad', inputs=pair)
        self.receipt = self.reports/'flow.json'
        self.flow = json.loads(self.receipt.read_text())

    def verify(self, stages):
        self.receipt.write_text(json.dumps({**self.flow, 'stages': stages}))
        return self.handoffs.verify_timing(self.kit, self.config, self.reports, self.spef)

    def test_receipts_allow_reordered_stages_with_additional_inputs(self):
        stages = self.flow['stages']
        results = self.handoffs.verify_timing(self.kit, self.config, self.reports, self.spef)
        self.assertEqual(set(results), {'timing_tt', 'timing_ss', 'timing_ff'})
        self.assertEqual(self.verify(list(reversed(stages))), results)

    def test_slow_corner_control_preserves_the_saved_receipt(self):
        original = self.receipt.read_bytes()
        controls = {}
        self.handoffs.verify_timing(self.kit, self.config, self.reports, self.spef, controls=controls)
        self.assertEqual(controls, {'failed_timing_stage': 'timing-ss: exit_status must be integer zero'})
        self.assertEqual(self.receipt.read_bytes(), original)

    def test_receipts_require_success_at_each_corner(self):
        stages = self.flow['stages']
        faults = (
            ('nonzero status', 'exit_status', {'exit_status': 17}),
            ('null status', 'exit_status', {'exit_status': None}),
            ('missing status', 'exit_status', {}),
            ('boolean status', 'exit_status', {'exit_status': False}),
            ('floating-point status', 'exit_status', {'exit_status': 0.0}),
            ('stage error', 'error', {'error': 'TimeoutExpired'}),
            ('null error', 'error', {'error': None}),
        )
        for index, stage in enumerate(stages):
            name = stage['name']
            for fault, field, replacement in faults:
                with self.subTest(stage=name, fault=fault):
                    receipt = stage.copy()
                    receipt.pop(field, None)
                    receipt.update(replacement)
                    changed = stages.copy()
                    changed[index] = receipt
                    with self.assertRaisesRegex(AssertionError, rf'^{name}: {field}\b'):
                        self.verify(changed)

    def test_failed_receipt_takes_precedence_over_unreadable_timing_inputs(self):
        *stages, fast = self.flow['stages']
        for path in (self.spef, self.pairs['tt'][0],
                     self.reports/'timing-tt.log', self.reports/'timing-tt.tcl'):
            path.unlink()
        with self.assertRaisesRegex(AssertionError, '^timing-ff: exit_status must be integer zero'):
            self.verify([*stages, {**fast, 'exit_status': 17}])

    def test_receipts_require_both_library_hashes_at_each_corner(self):
        stages = self.flow['stages']
        for index, stage in enumerate(stages):
            corner = stage['name'].removeprefix('timing-')
            early, late = self.pairs[corner]
            for role, path, other in (('early', early, late), ('late', late, early)):
                for fault in ('missing', 'other view'):
                    with self.subTest(corner=corner, role=role, fault=fault):
                        inputs = stage['inputs'].copy()
                        if fault == 'missing':
                            del inputs[str(path)]
                        else:
                            inputs[str(path)] = inputs[str(other)]
                        changed = stages.copy()
                        changed[index] = {**stage, 'inputs': inputs}
                        message = rf'{corner} {role} Liberty input hash for {re.escape(path.name)}'
                        with self.assertRaisesRegex(AssertionError, message):
                            self.verify(changed)

    def test_receipt_must_exist_for_each_timing_stage(self):
        *stages, missing = self.flow['stages']
        with self.assertRaisesRegex(AssertionError, f"Missing timing stage receipt for {missing['name']}"):
            self.verify(stages)

    def test_duplicate_timing_stage_is_refused_even_with_a_valid_last_row(self):
        stages = self.flow['stages']
        valid = stages[-1]
        early, _ = self.pairs[valid['name'].removeprefix('timing-')]
        inputs = valid['inputs'].copy()
        del inputs[str(early)]
        with self.assertRaisesRegex(AssertionError, f"Duplicate timing stage receipt for {valid['name']}"):
            self.verify([{**valid, 'inputs': inputs}, *stages])


class LibreLaneHandoffTests(unittest.TestCase):
    def test_fracn_inventory_matches_design_controls(self):
        handoffs = _load_handoffs()
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        kit = work/'build/pdk'
        lef = kit/'libs.ref/zpdk45_std/lef/zpdk45_std.lef'
        lef.parent.mkdir(parents=True)
        lef.write_text('SITE core\n  SIZE 0.01 BY 0.02 ;\nEND core\n')
        pdn = kit/'libs.tech/openroad/pdn.tcl'
        pdn.parent.mkdir(parents=True)
        pdn.write_text('add_pdn_stripe -grid core -layer metal1 -width 0.01 -followpins\n')
        (work/'routed.def').write_text(
            'ROW ROW_0 core 20 30 N DO 8 BY 1 STEP 10 0 ;\n'
            'SPECIALNETS 2 ;\n'
            '  - VDD + ROUTED metal1 5 + SHAPE FOLLOWPIN ( 20 50 ) ( 100 50 ) ;\n'
            '  - VSS + ROUTED metal1 5 + SHAPE FOLLOWPIN ( 20 30 ) ( 100 30 ) ;\n'
            'END SPECIALNETS\nEND DESIGN\n')

        # Supply the reports consumed by check_design. Stand in for the
        # functional simulation and the unrelated routed reset-tree check.
        cells = {f'u{i}': {'type': 'DFF_X1' if i < 250 else 'BUF_X1'} for i in range(2001)}
        (work/'synth.json').write_text(json.dumps({'modules': {'fracn': {'cells': cells}}}))
        (work/'inventory.tsv').write_text('CELL\tu0\tDFF_X1\nPORT\tclk\tmetal2\t0\t0\t1\t1\n'
                                         'UNITS\t1000\nNETS\t1\nUNWIRED\t0\n')
        (work/'design-buffers.txt').touch()
        (work/'clock-repair-buffers.txt').touch()
        (work/'hold-repair.log').write_text('HOLD_PROTECTED_NET reset_sample\n'
                                           'HOLD_BEFORE\nworst slack min 0.04\nHOLD_BUFFERS 0\n')
        (work/'hold-check.log').write_text('HOLD_AFTER\nworst slack min 0.04\n'
                                          'HOLD_DIRECT 0.04 u0/Q u1/D\nHOLD_OTHER\nworst slack min 0.04\n')
        (work/'scaled-floorplan.tsv').write_text('100 100 2000 0.2\n')
        for corner in ('tt', 'ss', 'ff'):
            (work/f'timing-{corner}.log').write_text('0 setup skew\n0 hold skew\n')
        constraints = work/'fracn.sdc'
        constraints.write_text('create_clock -period 1 [get_ports clk]\n')
        (work/'functional').mkdir()
        (work/'functional/flow.json').write_text('{"stages": []}\n')
        functional = dict(serial_read_bit_flip_detected=True, mapped_verilog_controls={
            'mapped_inverted_term_detected': 'Mapped mismatch',
            'mapped_wrong_edge_detected': 'Mapped mismatch',
        })

        counts = {'timing_tt': {'setup_slack_ns': 1}}
        with (patch.object(qualification, 'ROOT', work),
              patch.object(qualification, 'reset_tree', return_value={'BUF_X1': 1}),
              patch.object(qualification, 'read') as read,
              patch.object(qualification, 'verify', return_value=functional)):
            read.return_value.path.return_value = work/'typical.lib'
            controls = handoffs.check_fracn(work, SimpleNamespace(out=work), None, 'fracn',
                                           work/'fracn.v', constraints, counts, {})
        self.assertSetEqual(handoffs.EXPECTED_CONTROLS['fracn'], set(controls))
        self.assertEqual(counts['powered_placement_rows'], 1)
