# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
from copy import deepcopy
from hashlib import sha256
import json
from math import fsum
from pathlib import PurePosixPath
import re
import unittest

from checks.digital.sram_ctrl import exit_contract as check
from checks.digital.sram_ctrl import functional, physical, routed_power, routed_spef
from generators.digital.rcx.routed import EXTRACTOR
from generators.digital.rcx import spef


def watts(internal, switching, leakage):
    return dict(internal=internal, switching=switching, leakage=leakage,
                total=fsum((internal, switching, leakage)))


class Evidence:
    def __init__(self):
        self.artifacts = {}
        contract = physical.resolve_member(physical.MASTER)
        self.pin_map = physical.pin_bindings(contract)
        self.inputs = set()
        self.outputs = set()
        self.launch, self.capture, clocks = {}, {}, []
        self.nets = {
            'clk': spef.LogicalNet('clock', (spef.Terminal('clk', 'I'),
                                            spef.Terminal('cts/A', 'I', 'CLKBUF_X1'))),
            'cts_branch': spef.LogicalNet('clock', (spef.Terminal('cts/Y', 'O', 'CLKBUF_X1'),
                                                    spef.Terminal('sram_clock/A', 'I', physical.DRIVER))),
            'sram_clk': spef.LogicalNet('clock', (spef.Terminal('sram_clock/Y', 'O', physical.DRIVER),
                                                 spef.Terminal('sram/CLK', 'I', physical.MASTER))),
        }
        for pin, net in sorted(self.pin_map.items()):
            terminal = f'sram/{pin}'
            if pin in physical.SUPPLIES:
                self.nets[net] = spef.LogicalNet('pg', (spef.Terminal(net, 'B'),))
                continue
            output = pin.startswith('DOUT')
            (self.outputs if output else self.inputs).add(terminal)
            if pin != 'CLK':
                direction, logic_pin = ('O', 'D') if output else ('I', 'Q')
                register = f'capture_{pin[-2]}' if output else f'reg_{len(self.nets)}'
                logic = spef.Terminal(f'{register}/{logic_pin}', 'I' if output else 'O', 'DFF_X1')
                self.nets[net] = spef.LogicalNet('signal', (spef.Terminal(terminal, direction, physical.MASTER), logic))
                clocks.append(spef.Terminal(f'{register}/CLK', 'I', 'DFF_X1'))
                if output:
                    self.capture[terminal] = logic.name
                    readback = f'readback[{pin[-2]}]'
                    self.nets[readback] = spef.LogicalNet('signal', (spef.Terminal(readback, 'O'),
                                                                   spef.Terminal(f'{register}/Q', 'O', 'DFF_X1')))
                else:
                    self.launch[terminal] = logic.name
        self.nets['cts_branch'] = spef.LogicalNet('clock', (*self.nets['cts_branch'].terminals, *clocks))
        control_d = self.launch['sram/CS'].removesuffix('/Q') + '/D'
        self.nets['request'] = spef.LogicalNet('signal', (spef.Terminal('request', 'I'),
                                                        spef.Terminal(control_d, 'I', 'DFF_X1')))

        self.terminals = routed_spef.terminal_inventory(spef.Inventory(physical.TOP, self.nets))
        self.instances = {pin.rsplit('/', 1)[0] for pins in self.terminals.values() for pin in pins if '/' in pin}
        self.clock_ns = dict(minimum_period=2.0, min_pulse_width_high=1.0, min_pulse_width_low=1.0)
        self.caps = {'low': 1.0, 'typ': 2.0, 'high': 3.0}
        self.policy = self.make_policy(contract)
        self.policy_digest = self.receipt(self.policy)
        route_inputs = {name: self.add(f'Controller route {name}'.encode()) for name in check.ROUTE_FILES}
        versions = self.get(self.policy['tools_sha256'])['versions']
        self.native_versions = {name: versions[name] for name in check.ROUTING_TOOLS}
        stages = {'tool-identity': {'tool-versions.json': self.add(json.dumps(self.native_versions).encode())},
                  'synthesis': {}}
        for name, stage in check.ROUTE_STAGES.items():
            stages.setdefault(stage, {})[name] = route_inputs[name]
        merge_inputs = {f'/flow/route/{name}': route_inputs[name] for name in check.MERGE_INPUTS}
        flow = self.receipt(dict(stages=[dict(name=name, outputs=files, exit_status=0,
                                             inputs=merge_inputs if name == 'merge' else {})
                                        for name, files in stages.items()]))
        self.index = {'route_receipt_sha256': self.receipt(dict(
            policy_sha256=self.policy_digest, kit_sha256=self.policy['kit_sha256'], flow_receipt_sha256=flow,
            tools_sha256=self.policy['tools_sha256'], top=physical.TOP, sram=physical.MASTER, driver=physical.DRIVER,
            contract_sha256=contract.sha256, route_inputs=route_inputs)),
            'sta': {}, 'power': {}, 'extraction': {}, 'activity': {}}
        self.build_reports()

    def build_reports(self):
        self.route = self.get(self.index['route_receipt_sha256'])
        for name in ('extraction', 'sta', 'activity', 'power'):
            self.index[name].clear()
        self.physical = self.make_physical()
        self.rebuild_physical()
        for wire, cap in self.caps.items():
            self.replace_spef(wire, self.make_spef(wire, cap))

        self.windows = {mode: self.make_activity(mode) for mode in check.WINDOWS}
        for mode, window in self.windows.items():
            self.index['activity'][mode] = self.receipt(window)
        self.build_sta_and_power()

    def build_sta_and_power(self):
        for case in sorted(self.policy['allowed_unconstrained']):
            self.index['sta'][case] = self.receipt(self.make_sta(case))
        for case in self.policy['power_corners']:
            self.index['power'][case] = {mode: self.receipt(self.make_power(case, mode)) for mode in check.WINDOWS}

    def add(self, raw):
        digest = sha256(raw).hexdigest()
        self.artifacts[digest] = raw
        return digest

    def receipt(self, report):
        return self.add(json.dumps({'schema_version': 1, **report}, sort_keys=True).encode())

    def get(self, digest):
        return json.loads(self.artifacts[digest])

    def make_policy(self, contract):
        timing, driver_limits, macro_limits = {}, {}, {}
        for process in ('tt', 'ss', 'ff'):
            views = {group: {sense: self.add(f'{process} {group} {sense} Liberty'.encode())
                             for sense in ('min', 'max')} for group in check.TIMING_VIEWS}
            timing[process] = views
            driver_limits[process] = {sense: dict(liberty_sha256=digest, rating_ff=physical.DRIVER_RATING_FF)
                                      for sense, digest in views['driver'].items()}
            macro_limits[process] = {sense: dict(liberty_sha256=digest, clock_pin_ff=physical.MACRO_CLK_FF,
                                                clock_ns=dict.fromkeys(check.CLOCK_LIMITS, 0.75),
                                                input_slew_ns={pin: [0.01, 0.15] for pin in self.inputs},
                                                dout_load_ff={pin: [0.1, 4.0] for pin in self.outputs})
                                     for sense, digest in views['macro'].items()}
        power = {group: self.add(f'tt {group} power Liberty'.encode()) for group in check.TIMING_VIEWS}
        files = {}
        views = {}
        for master, library in ((physical.DRIVER, 'libs.ref/zpdk45_sram_clock'),
                                (physical.MASTER, contract.data['library'])):
            views[master] = {}
            paths = physical.master_views(PurePosixPath(library), master)
            verilog = paths.pop('verilog')
            paths['blackbox'] = verilog.with_name(f'{master}_blackbox.v') if master == physical.MASTER else verilog
            for view, path in paths.items():
                name = str(path)
                views[master][view] = files[name] = self.add(name.encode())
        driver_qualification = self.receipt(dict(master=physical.DRIVER, timing=driver_limits,
                                                 views=views[physical.DRIVER]))
        driver_record = self.receipt(dict(master=physical.DRIVER, qualification_sha256=driver_qualification,
                                          liberty={'tt': power['driver']}))
        macro_domain = dict(liberty_sha256=power['macro'], voltage_v=[1.0, 1.0],
                            load_ff={pin: [0.1, 4] for pin in self.outputs},
                            internal_j_per_event={'idle': [0.9e-15, 1.1e-15],
                                                  'read': [3.9e-15, 4.1e-15],
                                                  'write': [5.9e-15, 6.1e-15]})
        macro_qualification = self.receipt(dict(master=physical.MASTER, timing=macro_limits,
                                                power={'tt': macro_domain}, views=views[physical.MASTER]))
        kit = self.receipt(dict(version='1.5', files=files))
        tools = self.receipt(dict(versions={'python': 'fixture Python', 'openroad': 'fixture OpenROAD',
                                            'sta': 'fixture OpenSTA',
                                            'yosys': 'fixture Yosys', 'klayout': 'fixture KLayout',
                                            'netgen': 'fixture Netgen'}))
        windows = {mode: dict(start_tick=start, end_tick=start + 8000, duration_ticks=8000, clock_cycles=4,
                              operations=dict(zip(functional.MODES, counts, strict=True)))
                   for mode, start, counts in (('idle', 20000, (4, 0, 0)), ('active', 40000, (0, 2, 2)))}
        return dict(kit_release='1.5', kit_sha256=kit, tools_sha256=tools, timing_liberty=timing,
                    power_liberty={'tt': power}, power_corners=['tt/typ'], wire_corners=list(self.caps),
                    allowed_unconstrained={f'{pvt}/{wire}': [] for pvt in timing for wire in self.caps},
                    macro_qualification_sha256=macro_qualification, driver_qualification_sha256=driver_qualification,
                    driver_power_record_sha256=driver_record, windows=windows)

    def make_physical(self):
        route_sha = self.index['route_receipt_sha256']
        statuses = {'drc': {'passed': True}, 'lvs': {'passed': True}, 'pg': dict(
            signals=dict.fromkeys(set(self.pin_map) - set(physical.SUPPLIES), True),
            supplies=dict.fromkeys(physical.SUPPLIES, True), supply_short=False)}
        return dict(route_receipt_sha256=route_sha, exit_status=0, reports={
            name: self.receipt(dict(route_receipt_sha256=route_sha, exit_status=0, **fields))
            for name, fields in statuses.items()}, nets={
                name: dict(kind=net.kind, connected=True,
                           terminals={pin.name: [pin.direction] + ([pin.master] if pin.master else [])
                                      for pin in net.terminals}) for name, net in self.nets.items()})

    def rebuild_physical(self):
        self.index['physical_result_sha256'] = self.receipt(self.physical)

    def change_physical(self, name, edit):
        report = self.get(self.physical['reports'][name])
        edit(report)
        self.physical['reports'][name] = self.receipt(report)
        self.rebuild_physical()
        self.build_sta_and_power()

    def change_flow(self, name, edit):
        flow = self.get(self.route['flow_receipt_sha256'])
        edit(next(stage for stage in flow['stages'] if stage['name'] == name))
        route = self.route | {'flow_receipt_sha256': self.receipt(flow)}
        self.index['route_receipt_sha256'] = self.receipt(route)
        self.build_reports()

    def make_spef(self, wire, clock_ff, *, extractor=EXTRACTOR):
        networks = {}
        for row, (name, net) in enumerate(self.nets.items()):
            if net.kind == 'pg':
                networks[name] = spef.RoutedNet('pg', exclusion='power-ground')
                continue
            capacitance = clock_ff if name == physical.DRIVER_NET else 0.2
            networks[name] = spef.RoutedNet(
                kind=net.kind, nodes={1: spef.Point(0, row * 100, 'metal1'),
                                     2: spef.Point(100, row * 100, 'metal1')},
                landings={term.name: min(index, 2) for index, term in enumerate(net.terminals, 1)},
                resistors=(spef.Resistor(1, 2, 10),), ground=(spef.Ground(1, capacitance * 1e-15),))
        design = spef.Network(1, physical.TOP, 2000,
                              spef.Provenance('extracted', extractor, wire, self.route['flow_receipt_sha256']),
                              networks)
        return spef.serialize(design, spef.Inventory(physical.TOP, self.nets), release=True)

    def replace_spef(self, wire, text):
        self.index['extraction'][wire] = self.receipt(dict(
            exit_status=0, top=physical.TOP, rc_corner=wire, route_inputs=self.route['route_inputs'],
            route_receipt_sha256=self.route['flow_receipt_sha256'], tools_sha256=self.route['tools_sha256'],
            selected_kit_files=self.get(self.policy['kit_sha256'])['files'],
            annotations={net: sorted(pins) for net, pins in self.terminals.items()},
            exclusions=dict.fromkeys(physical.SUPPLIES, 'power-ground'), spef_sha256=self.add(text.encode('ascii'))))
        for case in self.index['sta']:
            if case.endswith('/' + wire):
                row = self.get(self.index['sta'][case])
                row['bindings'] = self.bound_inputs(case, 'timing')
                self.index['sta'][case] = self.receipt(row)

    def bound_inputs(self, case, kind):
        process, wire = case.split('/')
        extraction = self.index['extraction'][wire]
        return dict(policy_sha256=self.policy_digest, corner=case, liberty=self.policy[kind + '_liberty'][process],
                    extraction_receipt_sha256=extraction, spef_sha256=self.get(extraction)['spef_sha256'],
                    route_receipt_sha256=self.index['route_receipt_sha256'],
                    physical_result_sha256=self.index['physical_result_sha256'],
                    kit_sha256=self.policy['kit_sha256'], tools_sha256=self.policy['tools_sha256'])

    def make_sta(self, case):
        _, wire = case.split('/')
        cap = self.caps[wire]
        clock = dict(propagated=True, pin=routed_spef.SINK, measurements_ns=self.clock_ns,
                     capacitance_ff=dict(pin=physical.MACRO_CLK_FF, wire=cap, total=physical.MACRO_CLK_FF + cap),
                     input_slew_ns=dict.fromkeys(self.inputs, 0.05), dout_load_ff=dict.fromkeys(self.outputs, 1.0))
        timing = {}
        launch = self.launch['sram/CS']
        capture = self.capture[sorted(self.capture)[0]]
        for name, slack in (('setup', 0.2), ('hold', 0.1)):
            def path(endpoint, startpoint=launch, **extra):
                return dict(corner=case, check=name, units='ns', startpoint=startpoint, endpoint=endpoint,
                            slack=slack, **extra)

            conditions = {'sram/CS': ('always',), 'sram/WE': ('CS',),
                          **{pin: ('read', 'write') for pin in self.inputs if '/A[' in pin},
                          **{pin: ('write',) for pin in self.inputs if '/DIN[' in pin}}
            timing[name] = dict(wns_ns=slack, tns_ns=0, worst_endpoint=capture, paths={
                'all': path(capture),
                'register_to_macro': {pin: {mode: path(pin, startpoint=self.launch[pin], condition=mode)
                                            for mode in modes}
                                      for pin, modes in conditions.items()},
                'macro_to_capture': {pin: {'read': path(endpoint, startpoint=pin, condition='read')}
                                     for pin, endpoint in self.capture.items()}})
        return dict(exit_status=0, bindings=self.bound_inputs(case, 'timing'), slack_unit='ns', timing=timing,
                    clock={'min': clock, 'max': clock}, unconstrained_endpoints=[],
                    annotation=dict(terminals={net: sorted(pins) for net, pins in self.terminals.items()},
                                    unannotated_drivers=[], partially_annotated_drivers=[]))

    def make_activity(self, mode, *, select_on_edge=False):
        by_pin = {pin: ('clock' if self.nets[net].kind == 'clock' else f'net{index}')
                  for index, (net, pins) in enumerate(self.terminals.items()) for pin in pins}
        rows = ['$timescale 1ps $end', '$version Fixture replay $end',
                '$scope module bench $end', '$scope module dut $end']
        rows += [f'$var wire 1 {code} {pin} $end' for pin, code in sorted(by_pin.items()) if '/' not in pin]
        for instance in sorted({pin.split('/')[0] for pin in by_pin if '/' in pin}):
            rows.append(f'$scope module {instance} $end')
            for pin, code in sorted(by_pin.items()):
                if pin.startswith(instance + '/'):
                    rows.append(f'$var wire 1 {code} {pin.split("/")[1]} $end')
            rows.append('$upscope $end')
        counts = dict.fromkeys(by_pin.values(), 0)
        rows += ['$upscope $end', '$upscope $end', '$enddefinitions $end', '#0',
                 *(f'0{code}' for code in sorted(counts))]

        def drive(tick, values):
            rows.append(f'#{tick}')
            for pin, bit in values.items():
                code = by_pin[pin]
                rows.append(f'{bit}{code}')
                counts[code] += 1

        if mode == 'active':
            controls = {'sram/WE': 1, 'sram/A[0]': 1, 'sram/A[1]': 1, 'sram/DIN[0]': 1, 'sram/DIN[1]': 1}
            if not select_on_edge:
                controls['sram/CS'] = 1
            drive(250, controls)
        for cycle in range(4):
            if mode == 'active' and cycle == 2:
                drive(4250, {'sram/WE': 0, 'sram/A[0]': 0, 'sram/DOUT[0]': 1})
            edge = cycle * 2000 + 500
            if select_on_edge:
                drive(edge, {'clk': 1, 'sram/CS': 1})
                drive(edge + 1, {'sram/CS': 0})
            else:
                drive(edge, {'clk': 1})
            drive(cycle * 2000 + 1500, {'clk': 0})
        rows.append('#8000')
        return dict(self.policy['windows'][mode], exit_status=0, timescale='1ps', scope='bench/dut',
                    macro_scope='bench/dut/sram', route_receipt_sha256=self.index['route_receipt_sha256'],
                    tools_sha256=self.route['tools_sha256'], netlist_sha256=self.route['route_inputs']['routed.v'],
                    signal_pin_transitions={pin: counts[code] for pin, code in by_pin.items()},
                    vcd_sha256=self.add(('\n'.join(rows) + '\n').encode('ascii')))

    def change_activity(self, mode, edit):
        edit(self.windows[mode])
        self.index['activity'][mode] = self.receipt(self.windows[mode])
        for case in self.policy['power_corners']:
            self.index['power'][case][mode] = self.receipt(self.make_power(case, mode))

    def make_power(self, case, mode):
        window = self.windows[mode]
        binds = self.bound_inputs(case, 'power')
        binds.update(activity_sha256=self.index['activity'][mode], vcd_sha256=window['vcd_sha256'])
        raw = self.artifacts[binds['spef_sha256']].decode('ascii')
        zero = self.add(routed_power.zero_spef(raw).encode('ascii'))
        control = dict(exit_status=0, driver_switching_w=1e-5, bindings=binds | {'spef_sha256': zero})
        groups = {
            'controller_logic': watts(1e-6, 0.5e-6 if mode == 'active' else 0.25e-6, 0.1e-6),
            'sram_clock': watts(0.5e-6, 1.1e-5, 0.1e-6),
            'sram': watts(2.5e-6 if mode == 'active' else 0.5e-6, 0.3e-6 if mode == 'active' else 0, 0.12e-6),
        }
        instance_rows = dict.fromkeys(self.instances, watts(0, 0, 0))
        instance_rows.update(cts=groups['controller_logic'], sram_clock=groups['sram_clock'], sram=groups['sram'])
        lines = ['Internal Switching Leakage Total', 'Power Power Power Power (Watts)']
        for instance, power in sorted(instance_rows.items()):
            values = ' '.join(f'{power[key]:.12e}' for key in check.COMPONENTS)
            lines.append(f'{values} {instance}')
        native = self.receipt(dict(exit_status=0, bindings=binds,
                                   report_sha256=self.add(('\n'.join(lines) + '\n').encode('ascii'))))
        return dict(exit_status=0, bindings=binds, units='W', accounting='liberty', added_gross_w=0,
                    voltage_v=1.0, vcd_annotated_pins=sorted(window['signal_pin_transitions']), groups=groups,
                    total={key: fsum(row[key] for row in groups.values()) for key in check.COMPONENTS},
                    liberty_result_sha256=native, switched_load_control=control)

    def change_sta(self, case, edit):
        row = self.get(self.index['sta'][case])
        edit(row)
        self.index['sta'][case] = self.receipt(row)

    def change_power(self, mode, edit):
        case = 'tt/typ'
        row = self.get(self.index['power'][case][mode])
        edit(row)
        self.index['power'][case][mode] = self.receipt(row)

    def verdict(self):
        return check.verify(self.policy_digest, self.index, self.artifacts)


class ExitContractTests(unittest.TestCase):
    def setUp(self):
        self.valid = Evidence()

    def assert_pass(self, evidence):
        self.assertEqual(evidence.verdict(), (0, 'Routed SRAM controller exit contract passed'))

    def assert_fault(self, evidence, status, diagnostic):
        self.assertEqual(evidence.verdict(), (status, diagnostic))
        self.assert_pass(self.valid)

    def assert_fault_matches(self, evidence, status, diagnostic):
        actual_status, actual_diagnostic = evidence.verdict()
        self.assertEqual(actual_status, status, actual_diagnostic)
        self.assertRegex(actual_diagnostic, diagnostic)
        self.assert_pass(self.valid)

    def add_slew_fault(self, evidence):
        evidence.change_sta('ff/high', lambda row: row['clock']['min']['input_slew_ns'].update({'sram/CLK': 5}))

    def test_approved_pvt_wire_matrix_and_clean_restoration(self):
        self.assertEqual(len(self.valid.index['sta']), 9)
        self.assert_pass(self.valid)
        case = 'tt/high'
        before = self.valid.index['sta'][case]
        self.valid.change_sta(case, lambda row: row.update(exit_status=-11))
        self.assertEqual(self.valid.verdict(), (2, 'Invalid exit evidence: tt/high STA tool exited with status -11'))
        self.valid.index['sta'][case] = before
        self.assert_pass(self.valid)

    def test_placement_spef_with_updated_receipts_is_refused(self):
        bad = deepcopy(self.valid)
        bad.replace_spef('high', bad.make_spef('high', 3, extractor='placement'))
        self.assert_fault(bad, 2, 'Invalid exit evidence: high routed SPEF provenance differs from route and corner')

    def test_missing_final_clock_branch_is_detected(self):
        bad = deepcopy(self.valid)
        routed = bad.make_spef('high', 3)
        bad.replace_spef('high', routed_spef.clock_fault(routed, overload=False))
        self.assert_fault(bad, 1, 'high SPEF annotation missing SRAM clock branch sram_clk')

    def test_missing_upstream_clock_branch_is_detected(self):
        bad = deepcopy(self.valid)
        before, _, branch = bad.make_spef('high', 3).partition('*D_NET cts_branch ')
        _, _, after = branch.partition('*END\n')
        bad.replace_spef('high', before + after)
        self.assert_fault(bad, 1, "high SPEF annotation net inventory differs: missing ['cts_branch'], unexpected []")

    def test_routed_clock_overload_reaches_driver_rating(self):
        bad = deepcopy(self.valid)
        routed = bad.make_spef('high', 3)
        bad.replace_spef('high', routed_spef.clock_fault(routed, overload=True))

        def report_load(row):
            for entry in row['clock'].values():
                entry['capacitance_ff'].update(wire=35, total=physical.MACRO_CLK_FF + 35)

        for process in ('tt', 'ss', 'ff'):
            bad.change_sta(f'{process}/high', report_load)
        self.assert_fault(bad, 1, 'ff/high min electrical: rated CLKBUF_X4 load bound exceeded')

    def test_idle_routed_vcd_rebound_as_active_is_detected(self):
        bad = deepcopy(self.valid)
        bad.change_activity('active', lambda window: window.update(vcd_sha256=bad.windows['idle']['vcd_sha256']))
        self.assert_fault(bad, 1, 'active activity: macro read/write counts differ from approved workload')

    def test_unqualified_macro_power_liberty_is_refused(self):
        bad = deepcopy(self.valid)
        bad.change_power('active', lambda row: row['bindings']['liberty'].update(
            macro=bad.add(b'unqualified SRAM power Liberty')))
        self.assert_fault(bad, 2,
                          'Invalid exit evidence: tt/typ active power input or macro power view binding differs')

    def test_gross_access_energy_added_to_reconciled_liberty_is_detected(self):
        bad = deepcopy(self.valid)

        def double_count(row):
            delta = 1e-6
            row['added_gross_w'] = delta
            for power in (row['groups']['sram'], row['total']):
                power['internal'] += delta
                power['total'] += delta

        bad.change_power('active', double_count)
        self.assert_fault(bad, 1, 'tt/typ active power: gross J/access double counts Liberty power')

    def test_late_tool_crash_takes_precedence_over_an_electrical_fault(self):
        bad = deepcopy(self.valid)
        self.add_slew_fault(bad)
        self.assertEqual(bad.verdict(), (1, 'ff/high min electrical: sram/CLK slew outside characterized bounds'))
        bad.change_power('active', lambda row: row.update(exit_status=-11))
        self.assert_fault(bad, 2, 'Invalid exit evidence: tt/typ active power tool exited with status -11')

    def test_missing_path_report_takes_precedence_over_annotation(self):
        bad = deepcopy(self.valid)
        bad.replace_spef('high', routed_spef.clock_fault(bad.make_spef('high', 3), overload=False))
        bad.change_sta('tt/typ', lambda row: row['timing']['setup']['paths'].pop('macro_to_capture'))
        self.assert_fault(bad, 2, 'Invalid exit evidence: tt/typ STA setup path reports fields differ')

    def test_missing_one_address_condition_is_a_missing_report(self):
        bad = deepcopy(self.valid)

        def remove_condition(row):
            row['timing']['hold']['paths']['register_to_macro']['sram/A[2]'].pop('write')

        bad.change_sta('tt/low', remove_condition)
        self.assert_fault(bad, 2, 'Invalid exit evidence: tt/low STA hold sram/A[2] path conditions fields differ')

    def test_partial_native_annotation_is_detected(self):
        bad = deepcopy(self.valid)
        bad.change_sta('ff/high', lambda row: row['annotation']['partially_annotated_drivers'].append('sram_clock/Y'))
        self.assert_fault(bad, 1, "ff/high STA annotation: OpenSTA annotation incomplete: unannotated [], "
                                  "partially annotated ['sram_clock/Y']")

    def test_late_clock_must_be_propagated(self):
        bad = deepcopy(self.valid)
        bad.change_sta('ff/high', lambda row: row['clock']['max'].update(propagated=False))
        self.assert_fault(bad, 1, 'ff/high max STA clock is not propagated')

    def test_malformed_power_number_takes_precedence_over_timing(self):
        bad = deepcopy(self.valid)
        bad.change_sta('ff/high', lambda row: row['clock']['min']['dout_load_ff'].update({'sram/DOUT[0]': 5}))
        bad.change_power('active', lambda row: row['total'].update(total=True))
        self.assert_fault(bad, 2, 'Invalid exit evidence: Invalid tt/typ active power total total number')

    def test_negative_slack_reports_signed_value_and_endpoint(self):
        bad = deepcopy(self.valid)

        def timing_fault(row):
            hold = row['timing']['hold']
            hold.update(wns_ns=-0.125, tns_ns=-0.25)
            hold['paths']['all']['slack'] = -0.125

        bad.change_sta('ff/high', timing_fault)
        self.assert_fault(bad, 1, 'ff/high STA hold capture_0/D: slack -0.125 ns, TNS -0.25 ns')

    def test_power_group_sum_and_switched_load_are_independent(self):
        scenarios = (
            (lambda row: row['total'].update(total=0), 'total watt components do not sum'),
            (lambda row: row['switched_load_control'].update(driver_switching_w=1.09e-5),
             'independent switched-load control differs from SPEF and VCD'),
        )
        for edit, diagnostic in scenarios:
            with self.subTest(diagnostic=diagnostic):
                bad = deepcopy(self.valid)
                bad.change_power('active', edit)
                self.assert_fault(bad, 1, f'tt/typ active power: {diagnostic}')

    def test_substituted_route_artifact_fails_byte_verification(self):
        bad = deepcopy(self.valid)
        bad.artifacts[bad.route['route_inputs']['routed.odb']] = b'Other routed controller'
        self.assert_fault(bad, 2, 'Invalid exit evidence: SHA-256 differs for routed.odb')

    def test_merge_input_def_must_match_the_detailed_route_output(self):
        for slew_fault in (False, True):
            with self.subTest(slew_fault=slew_fault):
                bad = deepcopy(self.valid)
                old_def = bad.route['route_inputs']['routed.def']
                new_def = bad.add(b'Different but selected routed DEF')
                bad.route['route_inputs']['routed.def'] = new_def
                bad.change_flow('detailed-route', lambda stage: stage['outputs'].update({'routed.def': new_def}))
                merge = next(row for row in bad.get(bad.route['flow_receipt_sha256'])['stages']
                             if row['name'] == 'merge')
                self.assertEqual(merge['inputs']['/flow/route/routed.def'], old_def)
                if slew_fault:
                    self.add_slew_fault(bad)
                self.assert_fault(bad, 2, 'Invalid exit evidence: Routed merge does not bind routed.def')

    def test_disconnected_spef_does_not_mask_a_later_charge_error(self):
        bad = deepcopy(self.valid)
        start, net, rest = bad.make_spef('high', 3).partition('*D_NET clk ')
        clock, stop, end = rest.partition('*END\n')
        clock, _, resistors = clock.partition('*RES\n')
        self.assertTrue(resistors.strip())
        disconnected = start + net + clock + '*RES\n' + stop + end
        bad.replace_spef('high', disconnected)
        self.assert_fault_matches(bad, 1, '^high SPEF annotation: Connectivity error on clk:')
        malformed = re.sub(r'(?m)^\*D_NET sram_clk .+$', '*D_NET sram_clk 9', disconnected)
        self.assertNotEqual(disconnected, malformed)
        bad.replace_spef('high', malformed)
        self.assert_fault_matches(bad, 2, '^Invalid exit evidence: high routed SPEF container: Charge total differs')

    def test_deep_spef_identity_is_refused(self):
        for slew_fault in (False, True):
            with self.subTest(slew_fault=slew_fault):
                bad = deepcopy(self.valid)
                nested = '[' * 12_000 + '0' + ']' * 12_000
                malformed = '\n'.join(spef.METADATA + nested if line.startswith(spef.METADATA) else line
                                      for line in bad.make_spef('high', 3).splitlines()) + '\n'
                bad.replace_spef('high', malformed)
                if slew_fault:
                    self.add_slew_fault(bad)
                self.assert_fault_matches(bad, 2, '^Invalid exit evidence: high routed SPEF provenance: .*recursion')

    def test_unterminated_vcd_enddefinitions_is_refused(self):
        for slew_fault in (False, True):
            with self.subTest(slew_fault=slew_fault):
                bad = deepcopy(self.valid)
                raw = bad.artifacts[bad.windows['active']['vcd_sha256']]
                malformed = raw.replace(b'$enddefinitions $end', b'$enddefinitions')
                self.assertNotEqual(raw, malformed)
                bad.change_activity('active', lambda window: window.update(vcd_sha256=bad.add(malformed)))
                if slew_fault:
                    self.add_slew_fault(bad)
                self.assert_fault(bad, 2, 'Invalid exit evidence: active activity window VCD container: '
                                         'Malformed VCD directive $enddefinitions')

    def test_malformed_vcd_header_directives_are_refused(self):
        for directive, old, new in (
            ('$version', b'$version Fixture replay $end', b'$version Fixture replay'),
            ('$scope', b'$scope module dut $end', b'$scope invalid dut $end'),
            ('$upscope', b'$upscope $end', b'$upscope extra $end'),
            ('$var', b'$var wire 1 clock clk $end', b'$var wire 1 clock clk $comment'),
        ):
            with self.subTest(directive=directive):
                bad = deepcopy(self.valid)
                raw = bad.artifacts[bad.windows['active']['vcd_sha256']]
                self.assertIn(old, raw)
                malformed = raw.replace(old, new, 1)
                bad.change_activity('active', lambda window: window.update(vcd_sha256=bad.add(malformed)))
                self.assert_fault(bad, 2, 'Invalid exit evidence: active activity window VCD container: '
                                         f'Malformed VCD directive {directive}')

    def test_macro_control_is_sampled_before_rising_edge(self):
        bad = deepcopy(self.valid)
        bad.change_activity('active', lambda window: window.update(bad.make_activity('active', select_on_edge=True)))
        self.assert_fault(bad, 1, 'active activity: macro read/write counts differ from approved workload')

    def test_conditional_path_ends_must_use_routed_pins_for_their_roles(self):
        for group, pin, mode, field, endpoint in (
            ('register_to_macro', 'sram/CS', 'always', 'startpoint', 'sram/CS'),
            ('macro_to_capture', 'sram/DOUT[0]', 'read', 'endpoint', 'ghost/D'),
            ('macro_to_capture', 'sram/DOUT[0]', 'read', 'endpoint',
             self.valid.launch['sram/CS'].removesuffix('/Q') + '/D'),
        ):
            with self.subTest(group=group, endpoint=endpoint):
                bad = deepcopy(self.valid)

                def change_endpoint(row):
                    row['timing']['setup']['paths'][group][pin][mode][field] = endpoint

                bad.change_sta('tt/typ', change_endpoint)
                self.assert_fault(bad, 2, f'Invalid exit evidence: tt/typ STA setup {pin} {mode} path report '
                                         f'{field} {endpoint} is not a routed controller register pin')

    def test_duplicate_readback_endpoint_leaves_a_capture_register_uncovered(self):
        for timing_check in ('setup', 'hold'):
            for slew_fault in (False, True):
                with self.subTest(timing_check=timing_check, slew_fault=slew_fault):
                    bad = deepcopy(self.valid)

                    def duplicate_endpoint(row):
                        paths = row['timing'][timing_check]['paths']['macro_to_capture']
                        paths['sram/DOUT[1]']['read']['endpoint'] = paths['sram/DOUT[0]']['read']['endpoint']

                    bad.change_sta('ss/low', duplicate_endpoint)
                    if slew_fault:
                        self.add_slew_fault(bad)
                    self.assert_fault(bad, 2, f'Invalid exit evidence: ss/low STA {timing_check} '
                                             "missing routed capture register endpoints: ['capture_1/D']")

    def test_gross_energy_folded_into_sram_switching_is_detected(self):
        bad = deepcopy(self.valid)

        def fold_gross_energy(row):
            window = bad.windows['active']
            accesses = window['operations']['read'] + window['operations']['write']
            delta = 8e-15 * accesses / (window['duration_ticks'] * 1e-12)
            for power in (row['groups']['sram'], row['total']):
                power['switching'] += delta
                power['total'] += delta

        bad.change_power('active', fold_gross_energy)
        self.assert_fault(bad, 1, 'tt/typ active power: sram components differ from native Liberty result')

    def test_native_liberty_result_is_bound_to_the_window_before_scoring(self):
        bad = deepcopy(self.valid)
        self.add_slew_fault(bad)
        idle = bad.get(bad.index['power']['tt/typ']['idle'])
        bad.change_power('active', lambda row: row.update(liberty_result_sha256=idle['liberty_result_sha256']))
        self.assert_fault(bad, 2, 'Invalid exit evidence: tt/typ active power native Liberty binding differs')

    def test_missing_activity_pin_preempts_sta_fault(self):
        bad = deepcopy(self.valid)
        self.add_slew_fault(bad)
        bad.change_activity('active', lambda window: window['signal_pin_transitions'].pop('sram/CS'))
        self.assert_fault(bad, 2, 'Invalid exit evidence: active activity window transitions fields differ')

    def test_missing_vcd_pin_preempts_sta_fault(self):
        bad = deepcopy(self.valid)
        self.add_slew_fault(bad)
        raw = bad.artifacts[bad.windows['active']['vcd_sha256']]
        missing, count = re.subn(rb'(?m)^\$var wire 1 \S+ CS \$end\n', b'', raw)
        self.assertEqual(count, 1)
        bad.change_activity('active', lambda window: window.update(vcd_sha256=bad.add(missing)))
        self.assert_fault(bad, 2, "Invalid exit evidence: active activity window: missing routed VCD pins ['sram/CS']")

    def test_normal_exit_physical_failures_are_scored(self):
        for report, edit, diagnostic in (
            ('drc', lambda row: row.update(passed=False), 'DRC did not pass'),
            ('lvs', lambda row: row.update(passed=False), 'LVS did not pass'),
            ('pg', lambda row: row.update(supply_short=True), 'Physical power grid has a supply short'),
            ('pg', lambda row: row['supplies'].update(VDD=False), 'Physical power grid has an open supply VDD'),
            ('pg', lambda row: row['signals'].update(CS=False), 'Physical macro connectivity failed on sram/CS'),
        ):
            with self.subTest(diagnostic=diagnostic):
                bad = deepcopy(self.valid)
                bad.change_physical(report, edit)
                self.assert_fault(bad, 1, diagnostic)

    def test_failed_physical_tools_and_malformed_receipts_preempt_scoring(self):
        for report, edit, diagnostic in (
            ('drc', lambda row: row.update(exit_status=-11), 'DRC tool exited with status -11'),
            ('lvs', lambda row: row.update(exit_status=True), 'Invalid LVS tool exit status'),
            ('drc', lambda row: row.update(passed=0), 'Invalid DRC pass flag'),
            ('pg', lambda row: row.update(supply_short='false'), 'Invalid physical supply short flag'),
            ('pg', lambda row: row.pop('supplies'), "'supplies'"),
        ):
            with self.subTest(diagnostic=diagnostic):
                bad = deepcopy(self.valid)
                bad.change_physical('lvs', lambda row: row.update(passed=False))
                bad.change_physical(report, edit)
                self.add_slew_fault(bad)
                self.assert_fault(bad, 2, f'Invalid exit evidence: {diagnostic}')

    def test_qualification_view_must_match_the_named_kit_file(self):
        for group, master in (('macro', physical.MASTER), ('driver', physical.DRIVER)):
            with self.subTest(group=group):
                bad = deepcopy(self.valid)
                key = f'{group}_qualification_sha256'
                qualification = bad.get(bad.policy[key])
                qualification['views']['lef'] = qualification['views']['gds']
                bad.policy[key] = bad.receipt(qualification)
                bad.policy_digest = bad.receipt(bad.policy)
                self.assert_fault(bad, 2, f'Invalid exit evidence: {master} lef view differs from selected kit')

    def test_flow_tool_identity_must_match_approved_versions(self):
        bad = deepcopy(self.valid)
        versions = bad.native_versions | {'openroad': 'different OpenROAD'}
        identity_sha = bad.add(json.dumps(versions).encode())
        bad.change_flow('tool-identity', lambda stage: stage['outputs'].update({'tool-versions.json': identity_sha}))
        self.assert_fault(bad, 2, 'Invalid exit evidence: Routed flow tool versions differ from approved policy')

    def test_flow_tool_identity_rejects_unapproved_tool_with_null_version(self):
        for slew_fault in (False, True):
            with self.subTest(slew_fault=slew_fault):
                bad = deepcopy(self.valid)
                versions = bad.native_versions | {'extra_tool': None}
                identity_sha = bad.add(json.dumps(versions).encode())
                bad.change_flow('tool-identity', lambda stage: stage['outputs'].update({
                    'tool-versions.json': identity_sha}))
                if slew_fault:
                    self.add_slew_fault(bad)
                self.assert_fault(bad, 2,
                                  'Invalid exit evidence: Routed flow tool versions differ from approved policy')
