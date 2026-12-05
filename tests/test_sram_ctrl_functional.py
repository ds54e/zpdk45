# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Pure Python tests for the controller binding, scoreboard and replay artifacts."""
import json
from pathlib import Path
import tempfile
import unittest

from checks.digital.sram_ctrl import functional
from generators.sram.contract import CONTRACT_PATH, load_contract


class ControllerFunctional(unittest.TestCase):
    def setUp(self):
        self.contract = load_contract()
        self.cycles, self.windows = functional.stimulus(self.contract)
        self.history = functional.expected_history(self.contract, self.cycles)
        self.period = functional.clock_period_ps()
        self.macro = (*functional.DUT, 'sram')

    def test_installed_interface_binding(self):
        top = functional.render_top(self.contract)
        instance = top.split('ZPDK45_SRAM_4X2 sram (', 1)[1]
        pins = ('CLK', 'CS', 'WE', 'A', 'DIN', 'DOUT', 'VDD', 'VSS')
        offsets = [instance.index(f'.{pin}(') for pin in pins]
        self.assertEqual(offsets, sorted(offsets))
        self.assertIn('.A(macro_address)', instance)
        self.assertIn('.A({macro_address[0], macro_address[1]})',
                      functional.render_top(self.contract, crossed_address=True))
        self.assertIn(".VDD(1'b1), .VSS(1'b0)", functional.bench_source(self.contract, self.cycles))
        self.assertEqual(functional.read_latency(self.contract), 1)

    def modified_contract(self, edit):
        data = json.loads(CONTRACT_PATH.read_bytes())
        edit(data)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'macro.json'
            path.write_text(json.dumps(data))
            return load_contract(path)

    def test_compatible_active_low_controls_and_unsupported_edge(self):
        def active_low(data):
            for port in data['ports_in_order']:
                if 'active' in port:
                    port['active'] = 0
            for mode, when in zip(data['modes'], ('CS', '!CS & !WE', '!CS & WE'), strict=True):
                mode['when'] = when
            data['timing']['input_checks'][2]['when'] = '!CS'

        contract = self.modified_contract(active_low)
        top = functional.render_top(contract)
        self.assertIn('.CS(~macro_request)', top)
        self.assertIn('.WE(~macro_write_enable)', top)
        rows = functional.expected_history(contract, self.cycles)
        self.assertEqual([row['pins_at_sample']['CS'] for row in rows[:5]], list('11000'))
        self.assertEqual([row['pins_at_sample']['WE'] for row in rows[:5]], list('x1100'))

        def falling_edge(data):
            data['sample']['edge'] = 'falling'
            for arc in data['timing']['propagation']:
                arc['type'] = 'falling_edge'
            data['timing']['input_check_types'] = ['setup_falling', 'hold_falling']

        with self.assertRaisesRegex(ValueError, 'Unsupported SRAM contract'):
            functional.render_top(self.modified_contract(falling_edge))

    def test_clock_and_constraints(self):
        self.assertEqual(self.period, 2000)
        sdc = [line.strip() for line in functional.SDC.read_text().splitlines()]
        for command in ('set_clock_transition 0.04 [get_clocks clk]',
                        'set_input_delay -clock clk 0.0 [get_ports {reset request write_enable address* write_data*}]',
                        'set_output_delay -clock clk 0.0 [get_ports {readback*}]',
                        'set_load 0.004 [get_ports {readback*}]'):
            self.assertIn(command, sdc)

    def test_effective_io_delays_and_setup_exceptions(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            setup, effective = work / 'setup.txt', work / 'effective.sdc'
            supplies = 'Warning: There are 2 unconstrained endpoints.\n  VDD\n  VSS\n'
            setup.write_text(supplies)
            inputs = ['address[0]', 'address[1]', 'request', 'reset', 'write_data[0]',
                      'write_data[1]', 'write_enable']
            outputs = ['readback[0]', 'readback[1]']
            lines = [f'set_{kind}_delay 0.000000000 -clock [get_clocks {{clk}}] -add_delay [get_ports {{{pin}}}]'
                     for kind, pins in [('input', inputs), ('output', outputs)] for pin in pins]
            effective.write_text('\n'.join(lines))
            self.assertEqual(functional.check_io_constraints(setup, effective, self.contract), {
                'input_ports': inputs, 'output_ports': outputs,
                'setup_exceptions': {'unconstrained endpoints': ['VDD', 'VSS']},
            })
            for category, pin in [('input ports missing set_input_delay', 'request'),
                                  ('output ports missing set_output_delay', 'readback[0]'),
                                  ('unconstrained endpoints', 'sram/CS')]:
                with self.subTest(category=category):
                    setup.write_text(f'Warning: There are 3 {category}.\n  VDD\n  VSS\n  {pin}\n')
                    with self.assertRaises(functional.TimingConstraintMismatch) as exc:
                        functional.check_io_constraints(setup, effective, self.contract)
                    self.assertEqual(str(exc.exception), f'setup.txt: {category}: {pin}')
            setup.write_text(supplies)
            effective.write_text('\n'.join(lines[:-1]))
            with self.assertRaisesRegex(functional.TimingConstraintMismatch, r"missing \['readback\[1\]'\]"):
                functional.check_io_constraints(setup, effective, self.contract)
            effective.write_text('\n'.join([*lines[:-1], lines[-1].replace('-add_delay', '-max -add_delay')]))
            with self.assertRaisesRegex(functional.TimingConstraintMismatch, 'unexpected constraint: set_output_delay'):
                functional.check_io_constraints(setup, effective, self.contract)

    def test_exact_operation_and_word_histories(self):
        self.assertEqual(self.windows, {'idle': functional.Window(11, 13), 'active': functional.Window(25, 13)})
        self.assertEqual(functional.operation_counts(self.history), {'idle': 22, 'read': 8, 'write': 9})
        writes = [row['pins_at_sample'] for row in self.history if row['operation'] == 'write']
        self.assertEqual([(row['A'], row['DIN']) for row in writes],
                         [('00', '01'), ('01', '10'), ('10', '11'), ('11', '00'),
                          ('00', '10'), ('01', '11'), ('10', '00'), ('11', '01'), ('01', '00')])
        reads = [row for row in self.history if row['operation'] == 'read']
        self.assertEqual([(row['edge'], row['pins_at_sample']['A'], row['macro_word_after_sample'])
                          for row in reads],
                         [(3, '10', 'xx'), (9, '00', '01'), (30, '00', '10'), (31, '01', '11'),
                          (32, '10', '00'), (33, '11', '01'), (35, '01', '00'), (36, '00', '10')])
        captured = [row for row in self.history if row['captured_from_edge'] is not None]
        self.assertEqual([(r['captured_from_edge'], r['edge'], r['readback_after_capture']) for r in captured],
                         [(3, 4, 'xx'), (9, 10, '01'), (30, 31, '10'), (31, 32, '11'),
                          (32, 33, '00'), (33, 34, '01'), (35, 36, '00'), (36, 37, '10')])
        self.assertEqual([r['readback_after_capture'] for r in self.history],
                         ['00'] * 3 + ['xx'] * 6 + ['01'] * 21
                         + ['10', '11', '00', '01', '01', '00', '10', '10', '10'])

    def waveform(self, path, macro=('sram',), other_scope=()):
        """Make a minimal grouped VCD fixture with separate macro and DUT scopes."""
        header = [
            '$timescale 1ps $end', '$scope module bench $end', '$var wire 1 clk clk $end',
            '$scope module dut $end', '$var wire 1 clk clk $end', '$var wire 2 q readback [1:0] $end',
            *(f'$scope module {part} $end' for part in macro), '$var wire 1 clk CLK $end',
            '$var wire 1 CS CS $end', '$var wire 1 WE WE $end', '$var wire 2 A A [1:0] $end',
            '$var wire 2 DIN DIN [1:0] $end', '$var wire 2 DOUT DOUT [1:0] $end',
            '$var wire 1 VDD VDD $end', '$var wire 1 VSS VSS $end',
            *(['$upscope $end'] * len(macro)),
        ]
        previous = {'clk': 'x', 'q': 'xx', 'DOUT': 'xx'}
        previous.update({pin: value for pin, value in self.history[0]['pins_at_sample'].items()
                         if pin != 'CLK'})
        if other_scope:
            header += [*(f'$scope module {part} $end' for part in other_scope),
                       '$var wire 1 other_cs CS $end', *(['$upscope $end'] * len(other_scope))]
            previous['other_cs'] = '1'
        header += ['$upscope $end', '$upscope $end', '$enddefinitions $end']
        events = {0: previous.copy()}

        def sample(tick, updates):
            events[tick] = {key: value for key, value in updates.items() if previous[key] != value}
            previous.update(updates)

        for row in self.history:
            tick = row['edge'] * self.period
            setup = {pin: value for pin, value in row['pins_at_sample'].items() if pin != 'CLK'}
            sample(tick - self.period // 2, dict(setup, clk='0'))
            sample(tick, {'clk': '1', 'DOUT': row['macro_word_after_sample'],
                          'q': row['readback_after_capture']})
        events[tick + 2] = {}
        functional.write_vcd(path, header, events)
        return functional.read_vcd(path)

    def test_deselected_write_preserves_initialized_word(self):
        command = self.cycles[6].command
        self.assertEqual((command.selected, command.writing, command.address, command.data), (False, True, 0, 2))
        write, deselected, read, capture = (self.history[i] for i in (3, 7, 8, 9))
        self.assertLess(capture['edge'], self.windows['idle'].first_edge)
        self.assertEqual(write['pins_at_sample']['A'], '00')
        self.assertEqual(write['pins_at_sample']['DIN'], '01')
        pins = deselected['pins_at_sample']
        self.assertEqual((deselected['operation'], pins['CS'], pins['WE'], pins['A'], pins['DIN']),
                         ('idle', '0', '1', '00', '10'))
        self.assertEqual((read['pins_at_sample']['A'], read['macro_word_after_sample']), ('00', '01'))
        self.assertEqual((capture['captured_from_edge'], capture['readback_after_capture']), (9, '01'))

        with tempfile.TemporaryDirectory() as directory:
            trace = self.waveform(Path(directory) / 'trace.vcd')
            trace.events[deselected['edge'] * self.period - self.period // 2]['CS'] = '1'
            with self.assertRaisesRegex(functional.TraceMismatch, r'Edge 8 .*sram/CS: expected 0, got 1'):
                functional.score_trace(trace, self.contract, self.history, self.period, self.macro)

    def test_literal_and_hierarchical_instance_paths(self):
        flat, nested = ('bank/renamed',), ('bank', 'renamed')
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            # Yosys emits the escaped Verilog identifier \bank/renamed
            # as the literal scope name bank/renamed.
            for chosen, other, display in [(flat, nested, 'bank%2Frenamed'), (nested, flat, 'bank/renamed')]:
                with self.subTest(macro=chosen):
                    path = work / 'instance-map.json'
                    path.write_text(json.dumps({'macro': chosen}))
                    macro = (*functional.DUT, *functional.instance_path(path))
                    self.assertEqual(macro, (*functional.DUT, *chosen))
                    trace = self.waveform(work / 'trace.vcd', chosen, other)
                    rows = functional.score_trace(trace, self.contract, self.history, self.period, macro)
                    self.assertEqual(rows[7]['pins_at_sample']['CS'], '0')
                    self.assertEqual(trace.signals[(*functional.DUT, *other, 'CS')].code, 'other_cs')
                    activity = functional.export_window(trace, rows, self.period, self.windows['active'],
                                                        work / 'active.vcd', macro)
                    self.assertEqual(activity['macro_scope'], f'bench/dut/{display}')
                    counts = activity['bit_transitions']
                    self.assertEqual({key for key in counts if key.endswith('/CS')},
                                     {'bench/dut/bank%2Frenamed/CS', 'bench/dut/bank/renamed/CS'})
                    self.assertGreater(counts[f'bench/dut/{display}/CS']['known'], 0)

    def test_vcd_windows_and_mutations(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            trace = self.waveform(work / 'trace.vcd')
            rows = functional.score_trace(trace, self.contract, self.history, self.period, self.macro)
            activity = {name: functional.export_window(trace, rows, self.period, window,
                                                        work / f'{name}.vcd', self.macro)
                        for name, window in self.windows.items()}
            for name, begin, operations in (
                    ('idle', 21500, {'idle': 13, 'read': 0, 'write': 0}),
                    ('active', 49500, {'idle': 2, 'read': 6, 'write': 5})):
                result = activity[name]
                self.assertEqual(result['operations'], operations)
                self.assertEqual(result['timescale'], '1ps')
                self.assertEqual(result['scope'], 'bench/dut')
                self.assertEqual(result['macro_scope'], 'bench/dut/sram')
                self.assertEqual(result['cycle_boundaries'], list(range(begin, begin + 26001, 2000)))
                sliced = functional.read_vcd(work / result['vcd'])
                self.assertEqual(max(sliced.events), 26000)
                self.assertEqual(sliced.events[0]['clk'], '0')
                self.assertEqual(result['bit_transitions']['bench/dut/clk'], {'known': 26, 'unknown': 0})
            self.assertEqual(activity['idle']['bit_transitions']['bench/dut/readback[0]'],
                             {'known': 0, 'unknown': 0})
            self.assertEqual(activity['active']['bit_transitions']['bench/dut/readback[0]'],
                             {'known': 5, 'unknown': 0})
            detected = functional.corrupt_traces(work, trace, self.contract, self.history, self.period, ('sram',))
            self.assertIn('Incomplete trace:', detected['truncated-trace'])
            self.assertIn('Edge 10', detected['unknown-readback'])
            self.assertIn('bench/dut/readback[0]: expected 01, got 0x', detected['unknown-readback'])

    def test_instance_identity(self):
        master = self.contract.data['master']

        def flop(out):
            return {'type': 'DFF_X1', 'connections': {'CLK': [2], 'Q': [out]}}

        cells = {'sram': {'type': master}, 'launch': flop(5), 'cap0': flop(3), 'cap1': flop(4)}
        ports = {'clk': {'bits': [2]}, 'readback': {'bits': [3, 4]}}
        modules = {functional.TOP: {'ports': ports, 'cells': cells},
                   master: {'attributes': {'blackbox': '1'}}}
        netlist = {'modules': modules}
        result = functional.mapped_instances(netlist, self.contract)
        self.assertEqual(result['capture_flops'], ['cap0', 'cap1'])
        cells.pop('sram')
        with self.assertRaisesRegex(functional.InstanceMismatch, r'instance count: expected 1, got 0'):
            functional.mapped_instances(netlist, self.contract)
        cells['bank'] = {'type': 'memory_block'}
        modules['memory_block'] = {'cells': {'renamed': {'type': master}}}
        self.assertEqual(list(functional.macro_instances(netlist, master)), [('bank', 'renamed')])
        cells.pop('bank')
        cells['bank/renamed'] = {'type': master}
        self.assertEqual(list(functional.macro_instances(netlist, master)), [('bank/renamed',)])
