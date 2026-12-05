# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Pure tests for the routed SRAM controller scorer and its frozen contract."""

from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
import io
from pathlib import Path
from shutil import copytree
import tempfile
import unittest
from unittest.mock import patch

from checks.digital.sram_ctrl import power, score, sta
from generators.sram.timing.view_guard import POWER_MARKER, REFUSAL

F = score.FIXTURE.parent

VECTOR_VCD = '''$timescale 10 ps $end
$scope module tb $end
$scope module dut $end
$var wire 2 ! a [7:6] $end
$var wire 1 % fixed $end
$scope module leaf $end
$var wire 2 ! D [0:1] $end
$upscope $end
$upscope $end
$upscope $end
$enddefinitions $end
#10
$dumpvars
b0 !
0%
$end
#11
b10 !
#17
b1 !
#20
b0 !
#30
'''

VECTOR_BITS = ('a[7]', 'a[6]', 'leaf/D[0]', 'leaf/D[1]', 'fixed')


def fixture_data(name):
    return score.decode((F / name).read_bytes())


def printed(value):
    return power.Printed.read(value)


def power_row(internal, switching, leakage, total):
    return dict(zip(power.COMPONENTS, map(printed, (internal, switching, leakage, total)), strict=True))


class FixtureContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.classification, cls.cases = score.compile_cases(score.FIXTURE)
        cls.contract = fixture_data('expectations.json')
        cls.manifest = fixture_data('manifest.json')

    def test_native_case_inventory_and_bound_inputs(self):
        self.assertEqual(self.classification, 'synthetic-fixture')
        expected = {'timing': {'read', 'write', 'chip-select', 'write-enable'},
                    'power': {'read', 'write', 'clocked-idle', 'delta-load'}}
        self.assertEqual({bound: {case[-1] for case in self.cases if case[2] == bound}
                          for bound in expected}, expected)
        tool = score.lock_identity()
        markers = {case.replay_identity(tool) for case in self.cases.values()}
        self.assertEqual(len(markers), 8)
        for key, case in self.cases.items():
            script = case.script(tool)
            self.assertIn(case.replay_identity(tool), script)
            self.assertIn('report_parasitic_annotation -report_unannotated', script)
            self.assertIn('set_propagated_clock [all_clocks]', script)
            self.assertIn('read_spef', case.commands)
            self.assertIn('expectations.json', case.input_hashes)
            if key[2] == 'timing':
                self.assertEqual(script.count('read_liberty -min '), 2)
                self.assertEqual(script.count('read_liberty -max '), 2)
        self.assertNotIn('set_case_analysis 1 [zpin {memory/CS}]',
                         self.cases['fixture-1v', 'fixture-wire', 'timing', 'chip-select'].commands)
        self.assertNotIn('set_case_analysis 1 [zpin {memory/WE}]',
                         self.cases['fixture-1v', 'fixture-wire', 'timing', 'write-enable'].commands)

    def test_fixture_required_arcs_distinguish_two_address_conditions(self):
        _, modes, _, macro_nets = score.timing_contract(self.contract)
        self.assertEqual(macro_nets, {'wd', 'addr', 'cs', 'we', 'rd'})
        for mode, condition in (('read', 'CS & !WE'), ('write', 'CS & WE')):
            arcs = [path['arc']['when'] for path in modes[mode]['paths'] if path['kind'] == f'{mode}-address']
            self.assertEqual(arcs, [condition, condition])
        self.assertEqual(modes['read']['unconstrained'], {})
        self.assertIn('capture_r/D', modes['write']['unconstrained'])

    def test_rejects_case_analysis_on_checked_pin_and_missing_path_role(self):
        for mutation, message in (
            (lambda modes: modes['chip-select']['case'].update({'memory/CS': 1}), 'suppressed'),
            (lambda modes: modes['write']['paths'].pop(), 'write-data'),
        ):
            changed = deepcopy(self.contract)
            mutation(changed['modes'])
            with self.subTest(message=message), self.assertRaisesRegex(sta.Rejected, message):
                score.timing_contract(changed)

    def test_expands_modes_for_each_requested_corner(self):
        manifest = deepcopy(self.manifest)
        second = deepcopy(manifest['corners'][0])
        second.pop('power')
        second['wire_corner'] = 'another-wire'
        manifest['corners'].append(second)
        _, cases = score.compile_cases(score.FIXTURE, manifest)
        self.assertEqual({key[3] for key in cases if key[1] == 'another-wire'},
                         {'read', 'write', 'chip-select', 'write-enable'})
        second['wire_corner'] = manifest['corners'][0]['wire_corner']
        with self.assertRaisesRegex(sta.Rejected, 'Duplicate requested corner'):
            score.compile_cases(score.FIXTURE, manifest)

    def test_rejects_wrong_pvt_and_absent_required_activity(self):
        manifest = deepcopy(self.manifest)
        manifest['corners'][0]['nominal']['temperature_c'] = 100
        with self.assertRaisesRegex(sta.Rejected, 'Mismatched PVT'):
            score.compile_cases(score.FIXTURE, manifest)
        manifest = deepcopy(self.manifest)
        del manifest['corners'][0]['power']['windows'][0]['expected']['addr']
        with self.assertRaisesRegex(sta.Rejected, 'Incomplete VCD inventory'):
            score.compile_cases(score.FIXTURE, manifest)

    def test_refuses_power_only_liberty_in_timing_views(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = copytree(F, Path(directory) / 'fixture')
            view = fixture / self.manifest['corners'][0]['timing_views']['sram_early']
            view.write_bytes(f'/* {POWER_MARKER} */\n'.encode('ascii') + view.read_bytes())
            with self.assertRaisesRegex(sta.Rejected, REFUSAL):
                score.compile_cases(fixture / score.FIXTURE.name)

    def test_delta_reuses_every_input_except_spef(self):
        read = self.cases['fixture-1v', 'fixture-wire', 'power', 'read']
        loaded = self.cases['fixture-1v', 'fixture-wire', 'power', 'delta-load']
        self.assertEqual(read.vcd, loaded.vcd)
        self.assertEqual(read.mode, loaded.mode)
        self.assertEqual(read.power_views, loaded.power_views)
        original, probe = (sta.read_spef(case.spef.text) for case in (read, loaded))
        self.assertEqual(original.wires.keys(), probe.wires.keys())
        self.assertEqual({net for net in original.wires if original.wires[net] != probe.wires[net]}, {'wd'})
        self.assertEqual(probe.wires['wd'].resistors, original.wires['wd'].resistors)
        self.assertEqual(sum(probe.wires['wd'].capacitors.values())
                         - sum(original.wires['wd'].capacitors.values()), 8.0)


class NativeReports(unittest.TestCase):
    def test_diagnostics_preserve_legal_signal_names(self):
        report = '@@ net/0\nerror\t1\t0\n@@ complete\n'
        self.assertEqual(sta.reports(report, 0)['net/0'].strip(), 'error\t1\t0')
        with self.assertRaisesRegex(sta.Rejected, 'OpenSTA diagnostic'):
            sta.reports('Warning 160: missing net\n' + report, 0)
        notice = sta.READLINE_NOTICE + '\n'
        interleaved = report.replace('error', notice + 'error')
        self.assertEqual(sta.reports(interleaved, 0)['net/0'].strip(), 'error\t1\t0')
        with self.assertRaisesRegex(sta.Rejected, 'OpenSTA diagnostic'):
            sta.reports(notice + interleaved, 0)

    def test_clock_annotation_reconciles_driver_names_and_expected_terminals(self):
        cclk = fixture_data('expectations.json')['nets']['cclk']
        spef = (F / 'routed.spef').read_text()
        blocks = {'net/0': '\n'.join(f'{name}\t{1 if name == cclk["driver"] else 0}'
                                    f'\t{0 if name == cclk["driver"] else 1}' for name in cclk['terminals']),
                  'annotation': 'Found 0 unannotated drivers.\nFound 0 partially unannotated drivers.\n'}
        self.assertEqual(sta.network(blocks, {'cclk': cclk}, spef, {})['verified_nets'], ['cclk'])
        blocked = dict(blocks, annotation='Found 1 unannotated drivers.\n clockbuf/Y\n'
                                         'Found 0 partially unannotated drivers.\n')
        with self.assertRaisesRegex(sta.Rejected, 'clockbuf/Y'):
            sta.network(blocked, {'cclk': cclk}, spef, {})
        omitted = (F / 'missing-clock.spef').read_text()
        with self.assertRaisesRegex(sta.Rejected, 'Missing required SPEF block cclk'):
            sta.network(blocks, {'cclk': cclk}, omitted, {})

    def test_spef_section_headers_reject_trailing_records(self):
        spef = (F / 'routed.spef').read_text()
        for header, record in (('*CONN', '*P clk I'), ('*CAP', '100 launch_d:Q launch_a:Q 0.00006'),
                               ('*RES', '2 clk clockbuf:A 3')):
            changed = spef.replace(f'{header}\n', f'{header} {record}\n', 1)
            with self.subTest(header=header), self.assertRaisesRegex(ValueError, 'Trailing fields'):
                sta.read_spef(changed)

    def test_zero_uses_native_verdict_and_unrounded_slack(self):
        zeros = ('worst slack max 0.000000000000000\n'
                 'tns max 0.000000000000000\n'
                 'RAW 0.0 0.0\n')
        self.assertEqual(sta.native_slack(zeros, 'max')['wns_ns'], 0)
        with self.assertRaisesRegex(sta.Rejected, 'WNS'):
            sta.native_slack(zeros.replace('RAW 0.0 0.0', 'RAW -1e-27 -1e-27'), 'max')
        with self.assertRaisesRegex(sta.Rejected, 'VIOLATED'):
            sta.verdict(' -0.000000000000000 slack (VIOLATED)\n', 'pulse')

    def test_native_arc_checks_active_condition_and_both_constraints(self):
        spec = dict(name='read-address', edge='rise', launch_edge='rise',
                    arc=dict(role='constraint', edge='rise', when='CS & !WE'))
        report = ('setup\trise\trise\t0\tCS*!WE\nsetup\trise\trise\t1\tCS*WE\n'
                  'hold\trise\trise\t0\tCS*!WE\nhold\trise\tfall\t0\tCS*!WE\n')
        self.assertEqual(sta.check_arc(report, spec), spec['arc'])
        for bad in (report.replace('setup\trise\trise\t1', 'setup\trise\trise\t0'),
                    report.replace('hold\trise\trise\t0', 'hold\trise\trise\t1')):
            with self.assertRaisesRegex(sta.Rejected, 'expected active'):
                sta.check_arc(bad, spec)

    def test_unconstrained_diagnostics_are_scoped_to_exact_pin_list(self):
        report = 'Warning: There is 1 unconstrained endpoint.\n capture_r/D\n'
        self.assertEqual(sta.check_setup(report, {'capture_r/D': {}}), ['capture_r/D'])
        with self.assertRaisesRegex(sta.Rejected, 'Unconstrained endpoints'):
            sta.check_setup(report, {})
        with self.assertRaisesRegex(sta.Rejected, 'setup diagnostic'):
            sta.check_setup('Warning: There is 1 input with no input delay.\n launch_in\n', {})

    def test_annotation_is_direct_even_when_activity_is_static(self):
        positive = ('Annotated 2 pin activities.\nvcd 2\nunannotated 1\n'
                    'Annotated pins:\n vcd clk\n vcd idle_data\nUnannotated pins:\n spare\n')
        names, rest = power.annotated(positive)
        self.assertEqual(names, {'clk': 'vcd', 'idle_data': 'vcd'})
        self.assertEqual(rest, ['spare'])
        for replacement in ('default', 'propagated'):
            with self.assertRaisesRegex(sta.Rejected, 'counts, origins'):
                power.annotated(positive.replace('vcd idle_data', replacement + ' idle_data'))


class IndependentActivity(unittest.TestCase):
    def test_vector_aliases_count_physical_history_once_and_keep_constant(self):
        vcd = power.read_vcd(VECTOR_VCD, 'tb/dut', VECTOR_BITS)
        self.assertEqual(vcd.seconds, Decimal('2e-10'))
        self.assertEqual(vcd.traces['a[7]'].changes, ((10, 0), (11, 1), (17, 0)))
        self.assertEqual(vcd.traces['a[6]'].changes, ((10, 0), (17, 1), (20, 0)))
        self.assertEqual(vcd.traces['leaf/D[0]'], vcd.traces['a[7]'])
        self.assertEqual(vcd.traces['leaf/D[1]'], vcd.traces['a[6]'])
        self.assertEqual(vcd.traces['fixed'].summary(), dict(rises=0, falls=0, initial=0, final=0))

    def test_rejects_wrong_scope_unknown_or_ambiguous_history(self):
        with self.assertRaisesRegex(sta.Rejected, 'scope'):
            power.read_vcd(VECTOR_VCD, 'tb/other', VECTOR_BITS)
        for contents in (VECTOR_VCD.replace('b0 !', 'bx !', 1),
                         VECTOR_VCD.replace('b10 !', 'b10 !\nb00 !')):
            with self.assertRaisesRegex(sta.Rejected, 'history'):
                power.read_vcd(contents, 'tb/dut', VECTOR_BITS)

    def test_frozen_traces_match_independently_declared_expectations(self):
        data = fixture_data('manifest.json')['corners'][0]['power']
        nets = fixture_data('expectations.json')['nets']
        for window in data['windows']:
            with self.subTest(window=window['id']):
                names = {'fixed', 'wd_alias', *window['expected']}
                names.update(pin for spec in nets.values() for pin in spec['terminals'])
                vcd = power.read_vcd((F / window['vcd']).read_text(), window['scope'], names)
                self.assertEqual(vcd.seconds, Decimal('1.6e-8'))
                self.assertEqual(vcd.traces['fixed'].changes, ((0, 0),))
                self.assertEqual(vcd.traces['wd_alias'], vcd.traces['wd'])
                for net, expectation in window['expected'].items():
                    self.assertEqual(vcd.traces[net].summary(), expectation, net)
                    for pin in nets[net]['terminals']:
                        self.assertEqual(vcd.traces[pin], vcd.traces[net], pin)


class PowerReports(unittest.TestCase):
    def check_coupon_edges(self, config, coupon, mode, library, *, loads=None, rise_slew='0.03'):
        nets = fixture_data('expectations.json')['nets']
        blocks = {'coupon-slew/0': f'memory/CLK ^ 0.02:{rise_slew} v 0.025:0.04'}
        return power.coupon_edges(config, coupon, mode, nets, blocks, loads or {}, library)

    def test_sums_use_cumulative_half_units_and_reject_nonfinite_rows(self):
        thirds = power.summed([printed('3.33333e-07')] * 3)
        limit = power.reconcile(printed('1.00000e-06'), thirds, 'rounded sum')
        self.assertEqual(limit, Decimal('6.5e-12'))
        with self.assertRaisesRegex(sta.Rejected, 'rounded sum'):
            power.reconcile(printed('1.00001e-06'), thirds, 'rounded sum')
        for text in ('-1.00000e-06', 'nan', 'inf'):
            with self.assertRaises(ValueError):
                printed(text)

    def test_formatted_watts_by_instance_row_and_row_total(self):
        report = (' Internal Switching Leakage Total\n Power Power Power Power (Watts)\n'
                  '---------\n 1.00000e-06 2.00000e-06 4.00000e-09 3.00400e-06 memory\n')
        self.assertEqual(power.power_table(report, instances=True)['memory']['switching'].value,
                         Decimal('2e-6'))
        with self.assertRaisesRegex(sta.Rejected, 'component sum'):
            power.power_table(report.replace('3.00400', '3.01400'), instances=True)
        with self.assertRaisesRegex(sta.Rejected, 'watt units'):
            power.power_table(report.replace('Watts', 'mW'), instances=True)

    def test_exclusive_mode_cover_and_missing_characterization(self):
        cfg = fixture_data('manifest.json')['corners'][0]['power']
        coupon = fixture_data('coupon.json')
        library = power.library_at_voltage((F / 'memory-late.lib').read_text(), Decimal(1))
        power.verify_coupon(cfg, coupon, library)
        removed = power.library_at_voltage((F / 'memory-missing-read.lib').read_text(), Decimal(1))
        with self.assertRaisesRegex(sta.Rejected, r'Missing.*CS\*!WE'):
            power.verify_coupon(cfg, coupon, removed)
        coupon['modes']['read']['select'] = {'CS': 1}
        with self.assertRaisesRegex(sta.Rejected, 'overlap'):
            power.verify_coupon(cfg, coupon, library)

    def test_read_coupon_rejects_zero_skewed_and_slew_dependent_edges(self):
        cfg = fixture_data('manifest.json')['corners'][0]['power']
        coupon = fixture_data('coupon.json')
        source = (F / 'memory-late.lib').read_text()
        for rise_j, fall_j in (('0', '0.030'), ('0.001', '0.029')):
            changed = source.replace('values ("0.016")', f'values ("{rise_j}")', 1).replace(
                'values ("0.014")', f'values ("{fall_j}")', 1)
            library = power.library_at_voltage(changed, Decimal(1))
            with self.subTest(rise=rise_j), self.assertRaisesRegex(
                    sta.Rejected, r'read CLK rise coupon edge \(CS\*!WE\)') as caught:
                self.check_coupon_edges(cfg, coupon, 'read', library)
            self.assertEqual(caught.exception.category, 'model coverage')

        template = '''  power_lut_template (read_slew) {
    variable_1 : input_transition_time;
    index_1 ("0.01, 0.20, 0.30");
  }
'''
        changed = source.replace('  cell (FMEM)', template + '  cell (FMEM)', 1).replace(
            'rise_power (scalar) { values ("0.016"); }',
            'rise_power (read_slew) { values ("0, 0, 0.016"); }', 1).replace(
            'values ("0.014")', 'values ("0.030")', 1)
        library = power.library_at_voltage(changed, Decimal(1))
        with self.assertRaisesRegex(sta.Rejected, r'read CLK rise.*Liberty 0 J.*memory/CLK rise slew 0.03 ns'):
            self.check_coupon_edges(cfg, coupon, 'read', library)

        interpolated = changed.replace('0.01, 0.20, 0.30', '0.01, 0.05').replace(
            '0, 0, 0.016', '0.008, 0.024').replace('values ("0.030")', 'values ("0.014")', 1)
        restored = power.library_at_voltage(interpolated, Decimal(1))
        self.assertEqual(self.check_coupon_edges(cfg, coupon, 'read', restored)[0]['table_joules'],
                         Decimal('16e-15'))

        rise, fall = coupon['modes']['read']['energy']
        rise['joules'], fall['joules'] = 0, 30e-15
        self.assertEqual(self.check_coupon_edges(cfg, coupon, 'read', library)[0]['table_joules'], 0)

    def test_read_coupon_uses_float32_slew_grid_point(self):
        cfg = fixture_data('manifest.json')['corners'][0]['power']
        coupon = fixture_data('coupon.json')
        rise, fall = coupon['modes']['read']['energy']
        rise['joules'], fall['joules'] = 0, 30e-15
        source = (F / 'memory-late.lib').read_text()
        template = '''  power_lut_template (read_slew) {
    variable_1 : input_transition_time;
    index_1 ("0.01, 0.03, 0.20");
  }
'''
        changed = source.replace('  cell (FMEM)', template + '  cell (FMEM)', 1).replace(
            'rise_power (scalar) { values ("0.016"); }',
            'rise_power (read_slew) { values ("0.016, 0, 0"); }', 1).replace(
            'values ("0.014")', 'values ("0.030")', 1)
        library = power.library_at_voltage(changed, Decimal(1))
        # OpenSTA's report of float32(0.03), followed by the next lower float32.
        edges = self.check_coupon_edges(cfg, coupon, 'read', library, rise_slew='0.029999999329448')
        self.assertEqual([edge['table_joules'] for edge in edges], [0, Decimal('30e-15')])
        with self.assertRaisesRegex(sta.Rejected, 'read CLK rise coupon edge'):
            self.check_coupon_edges(cfg, coupon, 'read', library, rise_slew='0.029999997466803')

    def test_coupon_interpolates_slew_and_load_on_the_related_transition(self):
        cfg = fixture_data('manifest.json')['corners'][0]['power']
        coupon = fixture_data('coupon.json')
        source = (F / 'memory-late.lib').read_text()
        template = '''  power_lut_template (output_power) {
    variable_1 : total_output_net_capacitance;
    variable_2 : input_transition_time;
    index_1 ("0.002, 0.006");
    index_2 ("0.02, 0.04");
  }
'''
        group = '''      internal_power () {
        related_pin : "CLK";
        when : "CS & !WE";
        power (output_power) {
          index_2 ("0.02, 0.06");
          values ("0.001, 0.005", "0.005, 0.013");
        }
      }
'''
        source = source.replace('  cell (FMEM)', template + '  cell (FMEM)', 1).replace(
            '    pin (Q) {\n', '    pin (Q) {\n' + group, 1).replace(
            'timing_sense : non_unate;', 'timing_sense : negative_unate;', 1)
        library = power.library_at_voltage(source, Decimal(1))
        terms = coupon['modes']['read']['energy']
        for edge, joules in (('rise', 6e-15), ('fall', 4.5e-15)):
            terms.append(dict(pin='Q', related_pin='CLK', when='CS & !WE',
                              edge=edge, event_net='rd', joules=joules))
        loads = {'rd': [Decimal('0.003'), Decimal('0.004')]}
        _, _, rise, fall = self.check_coupon_edges(cfg, coupon, 'read', library, loads=loads)
        self.assertEqual((rise['slew_edge'], rise['slew_ns'], rise['load_pf'], rise['table_joules']),
                         ('fall', Decimal('0.04'), Decimal('0.004'), Decimal('6e-15')))
        self.assertEqual((fall['slew_edge'], fall['table_joules']), ('rise', Decimal('4.5e-15')))
        with self.assertRaisesRegex(sta.Rejected, r'read Q rise.*Missing routed load for memory/Q'):
            self.check_coupon_edges(cfg, coupon, 'read', library)

    def test_each_mode_checks_its_positive_terms_even_for_shared_tables(self):
        cfg = fixture_data('manifest.json')['corners'][0]['power']
        coupon = fixture_data('coupon.json')
        source = (F / 'memory-late.lib').read_text()
        group = '''      internal_power () {
        rise_power (scalar) { values ("0"); }
        fall_power (scalar) { values ("0"); }
      }
'''
        marker = '      internal_power () {'
        library = power.library_at_voltage(source.replace(marker, group + marker, 1), Decimal(1))
        for mode in coupon['modes'].values():
            mode['energy'].extend([dict(term, when='', joules=0) for term in mode['energy']])
        self.check_coupon_edges(cfg, coupon, 'read', library)

        shared_read_rise = coupon['modes']['read']['energy'][2]
        shared_read_rise['joules'] = 1.6e-14
        with self.assertRaisesRegex(sta.Rejected, r'read CLK rise coupon edge.*Liberty 0 J'):
            self.check_coupon_edges(cfg, coupon, 'read', library)

    def test_qualified_mode_does_not_use_marginal_estimates_for_mixed_enables(self):
        cfg = fixture_data('manifest.json')['corners'][0]['power']
        coupon = fixture_data('coupon.json')
        window = power.Window(Decimal('1e-9'), 0, 4, {})
        traces = {'cs': power.Trace(((0, 0),)), 'we': power.Trace(((0, 0), (1, 1), (3, 0))),
                  'cclk': power.Trace(((0, 0), (1, 1), (2, 0)))}
        library = power.library_at_voltage((F / 'memory-late.lib').read_text(), Decimal(1))
        edges = self.check_coupon_edges(cfg, coupon, 'clocked-idle', library)
        result = power.macro_power(cfg, coupon, {'mode': 'clocked-idle'}, window, traces,
                                   printed('1.75000e-06'), edges)
        self.assertEqual(result['expected_w'], Decimal('1.75e-6'))
        with self.assertRaisesRegex(sta.Rejected, 'Unsupported mixed workload'):
            power.macro_power(cfg, coupon, {'mode': 'read'}, window,
                              dict(traces, cs=power.Trace(((0, 1),))), printed('0'), [])

    def test_added_load_has_to_change_switching_not_internal_power(self):
        cfg = fixture_data('manifest.json')['corners'][0]['power']
        summary = dict(activity=dict(counts={'wd': dict(rises=4, falls=4, initial=0, final=0)},
                                     seconds=Decimal('16e-9')))
        before = dict(summary, measured_loads_pf={'wd': Decimal('0.007')})
        after = dict(summary, measured_loads_pf={'wd': Decimal('0.015')})
        base = power_row('1.00000e-05', '1.75000e-06', '1.00000e-09', '1.17510e-05')
        loaded = power_row('1.00000e-05', '3.75000e-06', '1.00000e-09', '1.37510e-05')
        result = power.compare_delta(cfg, (before, {'launch_d': base}, base),
                                     (after, {'launch_d': loaded}, loaded))
        self.assertEqual(result['expected_switching_delta_w'], Decimal('2e-6'))
        self.assertEqual(result['measured']['launch_d']['difference_w'], Decimal('2e-6'))
        wrong = dict(loaded, switching=base['switching'], internal=printed('1.20000e-05'))
        with self.assertRaisesRegex(sta.Rejected, 'added ground load'):
            power.compare_delta(cfg, (before, {'launch_d': base}, base),
                                (after, {'launch_d': wrong}, wrong))


class SavedInventory(unittest.TestCase):
    def setUp(self):
        _, self.cases = score.compile_cases(score.FIXTURE)
        self.tool = score.lock_identity()
        self.rows = [dict(case=list(case.key), binding=score.bind(case, self.tool),
                          inputs=case.input_hashes, native_exit=0, script='one.tcl',
                          script_sha256=score.digest(case.script(self.tool).encode()),
                          log='one.log', log_sha256='1'*64) for case in self.cases.values()]

    def test_missing_duplicate_malformed_and_stale_receipts(self):
        first, *rest = self.rows
        for rows, reason in (
            (rest, 'Missing native'),
            ([*self.rows, first], 'Duplicate native'),
            ([dict(first, case='broken'), *rest], 'Malformed native case identity'),
            ([dict(first, inputs={}), *rest], 'Stale native'),
            ([dict(first, native_exit=True), *rest], 'Malformed native artifacts'),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(sta.Rejected, reason):
                score.inventory(rows, self.cases, self.tool)
        self.assertEqual(score.inventory(self.rows, self.cases, self.tool).keys(), self.cases.keys())

    def test_transcript_from_another_case_fails_even_with_valid_framing(self):
        first, second, *_ = self.cases.values()
        def transcript(case):
            return f'@@ binding\n{case.replay_identity(self.tool)}\n@@ complete\n'
        with self.assertRaisesRegex(sta.Rejected, 'Native log binding differs'):
            first.evaluate(transcript(second), 0, self.tool)
        with self.assertRaisesRegex(sta.Rejected, 'exited with status 1'):
            first.evaluate(transcript(first), 1, self.tool)

    def test_transcript_binding_includes_tcl_and_tool(self):
        case = next(iter(self.cases.values()))
        transcript = f'@@ binding\n{case.replay_identity(self.tool)}\n@@ complete\n'
        changed = replace(case, commands=case.commands.replace('set_propagated_clock [all_clocks]\n', ''))
        other_tool = dict(self.tool, lock_sha256='0' * 64)
        self.assertEqual(changed.input_hashes, case.input_hashes)
        with patch.object(sta, 'evaluate', return_value={'timing': 'pass'}):
            self.assertEqual(case.evaluate(transcript, 0, self.tool), {'timing': 'pass'})
            for variant, tool in ((changed, self.tool), (case, other_tool)):
                with self.subTest(case=variant.key, tool=tool), self.assertRaisesRegex(
                        sta.Rejected, 'Native log binding differs'):
                    variant.evaluate(transcript, 0, tool)

    def test_fixture_replay_refuses_a_saved_failed_control(self):
        saved = dict(schema=score.SCHEMA, classification='synthetic-fixture', tool=self.tool,
                     status='fail', runs=self.rows,
                     failure=dict(category='control', reason='missing-clock-spef unexpectedly passed'))
        with tempfile.TemporaryDirectory() as directory:
            source, out = (Path(directory) / name for name in ('failed.json', 'replayed.json'))
            source.write_bytes(score.canonical(saved))
            args = ['score', '--fixture', '--results', str(source), '--out', str(out)]
            with patch('sys.argv', args), patch('sys.stdout', new=io.StringIO()), patch.object(score, 'run_result'):
                self.assertEqual(score.main(), 1)
            report = score.decode(out.read_bytes())
            self.assertEqual(report['status'], 'fail')
            self.assertEqual(report['failure']['category'], 'control')
            self.assertIn('fresh --fixture run', report['failure']['reason'])

    def test_duplicate_json_keys_and_nonfinite_numbers_are_refused(self):
        for raw, message in ((b'{"case": [], "case": []}', 'Duplicate JSON field'),
                             (b'{"case": NaN}', 'Malformed JSON number')):
            with self.assertRaisesRegex(sta.Rejected, message):
                score.decode(raw)
