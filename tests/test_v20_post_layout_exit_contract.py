# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the exit decision with synthetic artifacts and one shared transient."""

import ast
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

# Isolated discovery adds the tests directory, but omits the checkout root.
if sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from checks.mixed import v20_post_layout_exit as exit_check

NS = 1e-9
PF = 1e-12
CORE_INPUTS = ('ldo.enable', 'controller.clk', 'controller.reset')
IO18_INPUTS = ('converter.clk', 'converter.rst_n', 'converter.start')
IO18_OUTPUTS = ('converter.ramp_en', 'converter.done', 'converter.data0', 'converter.data1',
                'converter.data2', 'converter.data3')
IO10_OUTPUTS = ('controller.readback[0]', 'controller.readback[1]')
SRAM_INPUTS = ('CLK', 'CS', 'WE', 'A[1]', 'A[0]', 'DIN[1]', 'DIN[0]')
SRAM_OUTPUTS = ('DOUT[1]', 'DOUT[0]')
CONTROLLER_PORTS = ('clk', 'sram_cs', 'sram_we', 'sram_addr[1]', 'sram_addr[0]',
                    'sram_din[1]', 'sram_din[0]')
ANALOG = ('converter.VIN', 'converter.VRAMP', 'converter.IBIAS')
CORNERS = {'circuit': {'model': 'tt', 'temperature_c': 27},
           'early': {'model': 'ff', 'temperature_c': -40},
           'late': {'model': 'ss', 'temperature_c': 125}}
UNITS = dict(time='s', voltage='V', current='A', resistance='ohm', capacitance='F', power='W')


def plate(pin):
    return 'pad.' + pin.translate(str.maketrans({'.': '_', '[': '_', ']': ''})).lower()


class Fixture:
    def __init__(self, root):
        self.root = root
        self.approval = {}
        self.pins = {}
        self.top_rc = {}
        self.leaf_rc = {}
        self.elements = {}
        self.routes = {}
        self.shifters = {}
        self.contributions = []
        self.sources = {}
        self.local_supply = {}
        self.current = {}
        self.traces = {}
        self.pads_and_sram()
        self.power()
        physical = self.physical()
        self.approval.update(physical=physical, shifters=self.shifters, paths=self.routes,
                             parasitics=self.elements, supply_sources=self.sources)
        self.approval['timing'], self.sta = self.timing()
        self.approval['circuit'], self.circuit = self.waveform()
        self.run = exit_check.digest(physical)
        self.composition = dict(physical_run=self.run, inputs=self.inputs,
                                parasitics=self.contributions, shifters=deepcopy(self.shifters))
        self.clean = (deepcopy(self.composition), deepcopy(self.circuit), deepcopy(self.sta))

    def file(self, name, data):
        if not isinstance(data, bytes):
            data = json.dumps(data, sort_keys=True).encode('utf-8')
        (self.root / name).write_bytes(data)
        return {'path': name, 'sha256': sha256(data).hexdigest()}

    def node(self, terminal):
        return self.pins.setdefault(terminal, 'node:' + terminal)

    def element(self, identity, kind, a, b, source):
        row = {'kind': kind, 'source': source, 'nodes': [self.node(a), self.node(b)]}
        if kind in ('explicit_load', 'macro_pin_cap'):
            row['capacitance_f'] = 0.05 * PF
        self.elements[identity] = row.copy()
        if source == 'top_rc' or source.endswith('/rc'):
            row.update(origin='geometry', resistance_ohm=0.8 if source == 'top_rc' else 120)
            if kind == 'wire_rc':
                row['capacitance_f'] = 0.03 * PF
            elements = self.top_rc if source == 'top_rc' else self.leaf_rc.setdefault(source, {})
            elements[identity] = row
        self.contributions.append({'id': identity, **row})

    def route(self, label, *legs, kind='wire_rc'):
        segments = []
        for index, (a, b) in enumerate(legs):
            identity = f'{label}/segment{index}'
            self.element(identity, kind, a, b, 'top_rc')
            segments.append(identity)
        self.routes[label] = {'endpoints': [legs[0][0], legs[-1][1]], 'segments': segments}

    def pads_and_sram(self):
        for pin in (*CORE_INPUTS, *IO18_INPUTS, *IO18_OUTPUTS, *IO10_OUTPUTS, *ANALOG):
            a, b = plate(pin), pin
            if pin in (*IO18_OUTPUTS, *IO10_OUTPUTS):
                a, b = b, a
                ret = 'io18.VSS_OUT' if pin in IO18_OUTPUTS else 'io10.VSS_OUT'
                self.element(pin + '/pad_load', 'explicit_load', b, ret, 'bench')
            if pin in (*IO18_INPUTS, *IO18_OUTPUTS):
                shifter = 'shifters.' + pin.split('.')[1]
                x, y = shifter + '.A', shifter + '.Y'
                self.shifters[pin] = [x, y]
                self.route(pin, (a, x), (y, b))
            elif pin == 'controller.clk':
                self.route(pin, (a, 'route.clock_via'), ('route.clock_via', b))
            else:
                self.route(pin, (a, b))
        for pin, controller in zip(SRAM_INPUTS, CONTROLLER_PORTS):
            self.route('sram.' + pin, ('controller.' + controller, 'sram.' + pin))
            self.element('sram.' + pin + '/input_cap', 'macro_pin_cap',
                         'sram.' + pin, 'sram.VSS', 'sram/lib_max')
        for pin, bit in zip(SRAM_OUTPUTS, (1, 0)):
            self.route('sram.' + pin, ('sram.' + pin, f'controller.sram_dout[{bit}]'))
        self.element('sram/wordline_rc', 'wire_rc', 'route.wordline_driver', 'route.wordline_cell', 'sram/rc')

    def power(self):
        # Trace values use local returns, including nonzero return rise.
        self.traces['node:ldo.VOUT'] = [0.01 if t < 8 else 1.01 for t in range(101)]
        pairs = (
            ('ldo.VIN', 'ldo.VSS', 'pad.ldo_feed', 'VDD_LDO_IN', 'pad.core_return_a', 'VSS_CORE', 1.8),
            ('controller.VDD', 'controller.VSS', 'ldo.VOUT', 'VREG1', 'pad.core_return_a', 'VSS_CORE', 1.0),
            ('sram.VDD', 'sram.VSS', 'ldo.VOUT', 'VREG1', 'pad.core_return_a', 'VSS_CORE', 1.0),
            ('converter.VDD', 'converter.VSS', 'ldo.VOUT', 'VREG1', 'pad.core_return_a', 'VSS_CORE', 1.0),
            ('io10.VDD_IN', 'io10.VSS_IN', 'pad.io10_feed_a', 'VDD_IO10',
             'pad.core_return_b', 'VSS_CORE', 1.0),
            ('io10.VDD_OUT', 'io10.VSS_OUT', 'pad.io10_feed_b', 'VDD_IO10',
             'pad.core_return_b', 'VSS_CORE', 1.0),
            ('io18.VDD_IN', 'io18.VSS_IN', 'pad.io18_feed', 'VDD_IO18',
             'pad.io18_return_a', 'VSS_IO18', 1.8),
            ('io18.VDD_OUT', 'io18.VSS_OUT', 'pad.io18_feed', 'VDD_IO18',
             'pad.io18_return_b', 'VSS_IO18', 1.8),
        )
        for feed, ret, source, rail, return_plate, return_rail, volts in pairs:
            self.sources[source] = rail
            self.sources[return_plate] = return_rail
            self.route(feed, (source, feed), kind='supply_impedance')
            self.route(ret, (return_plate, ret), kind='supply_impedance')
            self.traces[self.node(ret)] = [0.01] * 101
            self.traces[self.node(return_plate)] = [0.0] * 101
            if source != 'ldo.VOUT':
                self.traces[self.node(source)] = [volts + 0.02] * 101
            self.traces[self.node(feed)] = [v - 0.005 for v in self.traces[self.node(source)]]
            self.local_supply[feed] = {'return': ret, 'bounds': [volts - 0.05, volts + 0.05]}
        for name in set(self.sources.values()) | {pin for pin, rail in self.sources.items()
                                                   if rail.startswith('VSS_')}:
            probe = 'current:' + name
            self.current[name] = dict(probe=probe, bounds=[0, 0.008])
            self.traces[probe] = [0.002] * 101
        self.traces['current:VREG1'] = [0.0 if t < 8 else 0.005 for t in range(101)]
        self.traces['current:dedicated'] = [0.0 if t < 18 or t > 96 else 0.003 for t in range(101)]

    def physical(self):
        releases = {'ldo': '1.4', 'controller': '1.5', 'sram': '1.5', 'converter': '1.6',
                    'io10': '1.7', 'io18': '1.7', 'shifters': '1.7'}
        parts = {}
        kit = '2.0'
        top = self.file('die.gds', b'synthetic routed die')
        effects = dict(coupling='grounded', unsupported=['mutual inductance'])
        extracted = self.file('die-rc.json', dict(top='mixed_die', gds_sha256=top['sha256'],
                                                  kit_version=kit, units=UNITS, effects=effects,
                                                  corner=CORNERS['circuit'], elements=self.top_rc))
        sdc = self.file('approved.sdc', b'create_clock -period 15 [get_ports controller_clk]\n')
        self.inputs = {'top_gds': top['sha256'], 'top_rc': extracted['sha256']}
        self.sdc = sdc['sha256']
        for leaf, released_kit in releases.items():
            gds = self.file(f'{leaf}.gds', f'synthetic {leaf} layout'.encode())
            parts[leaf] = dict(cell=leaf.upper(), gds=gds, kit_version=released_kit, pins={}, views={})
            for role, corner in (('subcircuit', 'circuit'), ('rc', 'circuit'),
                                 ('lib_min', 'early'), ('lib_max', 'late')):
                if role.startswith('lib_') and leaf not in ('sram', 'controller'):
                    continue
                content = dict(leaf=leaf, gds_sha256=gds['sha256'], role=role,
                               corner=CORNERS[corner], kit_version=released_kit)
                payload = (dict(content, units=UNITS, elements=self.leaf_rc.get(f'{leaf}/rc', {}))
                           if role == 'rc' else content)
                artifact = self.file(f'{leaf}-{role}.view', payload)
                parts[leaf]['views'][role] = dict(artifact=artifact, **content)
                self.inputs[f'{leaf}/{role}'] = artifact['sha256']
        top_nodes = {}
        for pin, node in self.pins.items():
            group, pin_name = pin.split('.', 1)
            if group in parts:
                parts[group]['pins'][pin_name] = node
            elif group != 'route':
                top_nodes[pin] = node
        return dict(top={'name': 'mixed_die', 'gds': top}, top_nodes=top_nodes, kit_version=kit,
                    corners=CORNERS, units=UNITS, effects=effects, partitions=parts,
                    sdc=sdc, top_rc=extracted)

    def timing(self):
        values = dict(clock_slew_s=0.2 * NS, clock_load_f=0.01 * PF, high_pulse_s=3 * NS,
                      low_pulse_s=12 * NS, period_s=15 * NS, activity=0.25, power_w=0.0002)
        limits = dict(clock_slew_s=[0, 0.5 * NS], clock_load_f=[0, 0.02 * PF],
                      high_pulse_s=[2 * NS, 4 * NS], low_pulse_s=[10 * NS, 14 * NS],
                      period_s=[14.9 * NS, 15.1 * NS], setup_slack_s=[0, 2 * NS],
                      hold_slack_s=[0, 2 * NS], activity=[0.2, 0.3], power_w=[0, 0.0003])
        case = dict(limits=limits, exceptions=[], workload='overlapping SRAM, converter and IO')
        report = dict(clock_pin=self.node('sram.CLK'), propagated_clock=True, exceptions=[],
                      workload=case['workload'], corners={
                          corner: dict(values, pin_slack={
                              self.node(f'sram.{pin}'): dict(setup_slack_s=0.1 * NS, hold_slack_s=0.08 * NS)
                              for pin in SRAM_INPUTS[1:]})
                          for corner in ('early', 'late')})
        return case, report

    def digital(self, pin, initial, edges, *, delay=0, amplitude=1.0):
        # All fixture receiver references are 10 mV above the board ground.
        voltage = initial
        samples = []
        for time in range(101):
            voltage = edges.get(time - delay, voltage)
            samples.append(voltage * amplitude + 0.01)
        self.traces[self.node(pin)] = samples

    def waveform(self):
        digital = {
            'ldo.enable': (0, {5: 1}),
            'controller.clk': (0, {25: 1, 28: 0, 40: 1, 43: 0, 55: 1, 58: 0,
                                   70: 1, 73: 0, 85: 1, 88: 0}),
            'controller.reset': (1, {14: 0}),
            'converter.clk': (0, {32: 1, 34: 0, 38: 1, 40: 0, 44: 1, 46: 0, 50: 1, 52: 0}),
            'converter.rst_n': (0, {14: 1}),
            'converter.start': (0, {35: 1, 42: 0}),
            'converter.ramp_en': (0, {36: 1, 49: 0}),
            'converter.done': (0, {54: 1, 58: 0}),
            'converter.data0': (0, {50: 1}), 'converter.data1': (0, {}),
            'converter.data2': (0, {50: 1}), 'converter.data3': (0, {}),
            'controller.readback[0]': (0, {78: 1, 93: 0}),
            'controller.readback[1]': (0, {93: 1}),
            'sram.CLK': (0, {30: 1, 33: 0, 45: 1, 48: 0, 60: 1, 63: 0,
                             75: 1, 78: 0, 90: 1, 93: 0}),
            'sram.CS': (0, {27: 1, 56: 0, 69: 1}),
            'sram.WE': (0, {27: 1, 49: 0}),
            'sram.A[1]': (0, {}), 'sram.A[0]': (0, {43: 1, 72: 0, 87: 1}),
            'sram.DIN[1]': (0, {44: 1}), 'sram.DIN[0]': (1, {44: 0}),
            'sram.DOUT[1]': (0, {91: 1}), 'sram.DOUT[0]': (0, {76: 1, 91: 0}),
        }
        for pin, (initial, edges) in digital.items():
            self.digital(pin, initial, edges)
            incoming = pin in (*CORE_INPUTS, *IO18_INPUTS)
            if pin in self.shifters:
                first, second = self.shifters[pin]
                self.digital(first, initial, edges, delay=-2 if incoming else 1,
                             amplitude=1.8 if incoming else 1.0)
                self.digital(second, initial, edges, delay=-1 if incoming else 2,
                             amplitude=1.0 if incoming else 1.8)
                self.digital(plate(pin), initial, edges, delay=-3 if incoming else 3, amplitude=1.8)
            elif pin in (*CORE_INPUTS, *IO10_OUTPUTS):
                self.digital(plate(pin), initial, edges, delay=-1 if incoming else 1)
        drivers = {
            'sram_cs': (0, {24: 1, 54: 0, 69: 1}),
            'sram_we': (0, {24: 1, 49: 0}),
            'sram_addr[1]': (0, {}),
            'sram_addr[0]': (0, {39: 1, 69: 0, 84: 1}),
            'sram_din[1]': (0, {39: 1}),
            'sram_din[0]': (1, {39: 0}),
        }
        for port, (initial, edges) in drivers.items():
            self.digital('controller.' + port, initial, edges)
        for bit in (1, 0):
            self.digital(f'controller.sram_dout[{bit}]', *digital[f'sram.DOUT[{bit}]'], delay=1)
        for pin, values in zip(ANALOG, ([0.41] * 101, [0.11 + 0.005 * t for t in range(101)],
                                        [0.61] * 101)):
            self.traces[self.node(pin)] = values
            self.traces[self.node(plate(pin))] = [value + 0.002 for value in values]
        self.traces['current:converter_bias'] = [1e-6] * 101
        events = [
            dict(edge_s=29.5 * NS, operation='write', address=[0, 0], bits=[0, 1]),
            dict(edge_s=44.5 * NS, operation='write', address=[0, 1], bits=[1, 0]),
            dict(edge_s=59.5 * NS, operation='idle'),
            dict(edge_s=74.5 * NS, operation='read', address=[0, 0], bits=[0, 1],
                 readback_pins=list(reversed(IO10_OUTPUTS)), sample_s=80 * NS),
            dict(edge_s=89.5 * NS, operation='read', address=[0, 1], bits=[1, 0],
                 readback_pins=list(reversed(IO10_OUTPUTS)), sample_s=95 * NS),
        ]
        case = dict(
            window_s=[0, 100 * NS], max_step_s=1.01 * NS,
            logic_v=dict(core=[0.2, 0.8], io10=[0.2, 0.8], io18=[0.4, 1.4]),
            digital_voltage_v=dict(core=[-0.1, 1.1], io10=[-0.1, 1.1], io18=[-0.1, 1.9]),
            pad_voltage_v=dict(io10=[-0.1, 1.1], io18=[-0.1, 1.9]),
            pad_delay_s=[0, 2 * NS], pad_transition_s=NS, current_a=self.current,
            drop_v={pin: [0, 0.03] for pin, path in self.routes.items()
                    if self.elements[path['segments'][0]]['kind'] == 'supply_impedance'},
            ldo=dict(settling_s=8 * NS, load_window_s=[20 * NS, 95 * NS],
                     dedicated_load_a=[0.001, 0.004], output_load_a=[0, 0.008],
                     load_tracking_error_a=[-1e-5, 1e-5], regulation_v=[0.99, 1.02],
                     dedicated_probe='current:dedicated', output_probe='current:VREG1',
                     local_v=self.local_supply),
            converter=dict(done_s=53.5 * NS, edge_tolerance_s=0.1 * NS, bits=[1, 0, 1, 0],
                           clock_pulses_s=[[(t - 0.5) * NS for t in pulse]
                                           for pulse in ((32, 34), (38, 40), (44, 46), (50, 52))],
                           analog={pin: dict(pin_v=[0.1, 0.8], drop_v=[0, 0.01]) for pin in ANALOG},
                           bias_probe='current:converter_bias', bias_a=[0.9e-6, 1.1e-6]),
            sram=dict(events=events, retention_s=20 * NS,
                      edge_tolerance_s=0.1 * NS, clock_delay_s=[0, 6 * NS]),
        )
        report = dict(time_s=[t * NS for t in range(101)], traces=self.traces,
                      configured_load_a=0.003, workload=self.approval['timing']['workload'])
        return case, report

    def evidence(self):
        composition = self.file('composition.json', self.composition)
        evidence = dict(physical_run=self.run, composition=composition,
                        tools={name: {'state': 'complete', 'exit_code': 0}
                               for name in ('extract', 'sta', 'circuit')})
        for name, report in (('sta', self.sta), ('circuit', self.circuit)):
            inputs = {'composition': composition['sha256'], 'top_rc': self.inputs['top_rc']}
            if name == 'sta':
                inputs['sdc'] = self.sdc
                inputs.update((k, v) for k, v in self.inputs.items() if '/lib_' in k)
            else:
                inputs.update((k, v) for k, v in self.inputs.items() if '/' in k and '/lib_' not in k)
            deck = self.file(f'{name}.deck', inputs)
            output = self.file(f'{name}.json', dict(report, physical_run=self.run,
                                                   deck_sha256=deck['sha256'], inputs=inputs))
            evidence[name] = dict(physical_run=self.run, inputs=inputs, deck=deck, report=output)
        return evidence

    def replace_leaf_rc(self, leaf, receipt):
        view = self.approval['physical']['partitions'][leaf]['views']['rc']
        view['artifact'] = self.file(view['artifact']['path'], receipt)
        self.inputs[f'{leaf}/rc'] = view['artifact']['sha256']
        self.run = exit_check.digest(self.approval['physical'])
        self.composition['physical_run'] = self.run

    def replace_top_rc(self, receipt):
        physical = self.approval['physical']
        physical['top_rc'] = self.file(physical['top_rc']['path'], receipt)
        self.inputs['top_rc'] = physical['top_rc']['sha256']
        self.run = exit_check.digest(physical)
        self.composition['physical_run'] = self.run

    def extend_waveform(self, last):
        times = self.circuit['time_s']
        previous = len(times) - 1
        times.extend(t * NS for t in range(previous + 1, last + 1))
        for trace in self.traces.values():
            trace.extend([trace[-1]] * (last - previous))

    def remove_clock_rc(self):
        self.composition['parasitics'] = [
            row for row in self.contributions if row['id'] != 'controller.clk/segment1'
        ]

    def add_short(self, a, b):
        self.composition['parasitics'].append(dict(
            id='bypass', kind='wire_rc', source='top_rc', origin='geometry',
            nodes=[self.node(a), self.node(b)], resistance_ohm=0.1, capacitance_f=0.01 * PF))


class PostLayoutExitTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.fixture = Fixture(Path(temporary.name))

    def verify(self, *, approval=None, evidence=None):
        fixture = self.fixture
        return exit_check.verify(fixture.approval if approval is None else approval,
                                 fixture.evidence() if evidence is None else evidence, fixture.root)

    def verdict(self, status, pattern, **records):
        result = self.verify(**records)
        self.assertEqual(result.status, status, result.detail)
        self.assertRegex(result.detail, pattern)

    def exact_verdict(self, status, detail, **records):
        self.assertEqual(self.verify(**records), exit_check.Verdict(status, detail))

    def invalid_before_comparing(self, pattern, **records):
        with patch.object(exit_check, 'compare', side_effect=AssertionError('comparison before validation')):
            self.verdict(2, pattern, **records)

    def test_four_subsystem_exit_passes(self):
        self.verdict(0, 'four-subsystem')

    def test_removed_clock_rc_segment_reports_coverage(self):
        self.fixture.remove_clock_rc()
        self.verdict(1, r'controller\.clk: uncovered.*segment1')

    def test_leaf_rc_from_different_accepted_layout_is_stale(self):
        fixture = self.fixture
        view = fixture.approval['physical']['partitions']['sram']['views']['rc']
        path = fixture.root / view['artifact']['path']
        original = path.read_bytes()
        foreign = json.loads(original)
        foreign['gds_sha256'] = sha256(b'different SRAM layout').hexdigest()
        fixture.file(path.name, foreign)
        self.verdict(2, 'sram/rc: stale or mismatched artifact digest')
        path.write_bytes(original)
        self.verdict(0, 'passed')

    def test_leaf_binding_rejects_foreign_layout_even_with_new_file_hash(self):
        fixture = self.fixture
        approval = deepcopy(fixture.approval)
        view = approval['physical']['partitions']['controller']['views']['rc']
        foreign = json.loads((fixture.root / view['artifact']['path']).read_bytes())
        foreign['gds_sha256'] = sha256(b'other controller geometry').hexdigest()
        view.update(gds_sha256=foreign['gds_sha256'],
                    artifact=fixture.file('other-controller-rc.view', foreign))
        self.verdict(2, 'controller/rc: stale or mismatched leaf view binding', approval=approval)

    def test_bypassed_level_shifter_names_voltage_domain_violation(self):
        fixture = self.fixture
        fixture.add_short('pad.converter_start', 'converter.start')
        self.verdict(1, r'voltage-domain violation.*conductive bypass.*converter\.start.*pad\.converter_start')
        fixture.contributions.pop()
        self.verdict(0, 'passed')

    def test_cross_signal_short_names_both_shifter_terminals(self):
        fixture = self.fixture
        fixture.add_short('shifters.start.A', 'shifters.clk.Y')
        self.verdict(1, r'voltage-domain violation.*shifters\.clk\.Y \(1\.0 V\).*shifters\.start\.A \(1\.8 V\)')
        fixture.contributions.pop()
        self.verdict(0, 'passed')

    def test_leaf_resistance_must_match_accepted_extraction(self):
        row = next(row for row in self.fixture.contributions if row['id'] == 'sram/wordline_rc')
        self.assertEqual(row['resistance_ohm'], 120)
        row['resistance_ohm'] = 1e-12
        self.verdict(1, r'sram/wordline_rc.*differs from sram/rc extraction')

    def test_leaf_rc_receipt_must_identify_the_accepted_layout(self):
        fixture = self.fixture
        receipt = json.loads((fixture.root / 'sram-rc.view').read_bytes())
        receipt['gds_sha256'] = sha256(b'older SRAM geometry').hexdigest()
        fixture.replace_leaf_rc('sram', receipt)
        self.verdict(2, r'sram/rc: stale or mismatched leaf extraction receipt')

    def test_top_rc_receipt_must_match_each_approved_binding(self):
        fixture = self.fixture
        receipt = json.loads((fixture.root / 'die-rc.json').read_bytes())
        for field, value in (
                ('top', 'other_top'),
                ('gds_sha256', sha256(b'other die').hexdigest()),
                ('corner', CORNERS['early']),
                ('kit_version', '1.0'),
                ('units', dict(UNITS, time='ns')),
                ('effects', dict(receipt['effects'], coupling='omitted'))):
            with self.subTest(field=field):
                fixture.replace_top_rc(receipt | {field: value})
                self.exact_verdict(2, 'invalid exit evidence: top_rc: stale or mismatched routed extraction binding')

    def test_composition_and_report_bindings_reject_foreign_run_or_inputs(self):
        fixture = self.fixture
        foreign = sha256(b'foreign run').hexdigest()
        with patch.dict(fixture.composition, physical_run=foreign):
            self.exact_verdict(2, 'invalid exit evidence: composition: stale or mismatched extraction inputs')
        for name in ('sta', 'circuit'):
            for field in ('physical_run', 'inputs'):
                with self.subTest(report=name, field=field):
                    evidence = fixture.evidence()
                    path = evidence[name]['report']['path']
                    report = json.loads((fixture.root / path).read_bytes())
                    report[field] = foreign if field == 'physical_run' else dict(report[field], top_rc=foreign)
                    evidence[name]['report'] = fixture.file(path, report)
                    self.exact_verdict(2, f'invalid exit evidence: {name}: stale or mismatched report binding',
                                       evidence=evidence)

    def test_sta_tool_status_inventory_and_exit_code_type(self):
        fixture = self.fixture
        evidence = fixture.evidence()
        evidence['tools'].pop('sta')
        self.exact_verdict(2, 'invalid exit evidence: incomplete or unexpected tool inventory', evidence=evidence)
        for code in (0.0, False):
            with self.subTest(code=code):
                evidence = fixture.evidence()
                evidence['tools']['sta']['exit_code'] = code
                self.exact_verdict(2, 'invalid exit evidence: sta: tool error or incomplete execution',
                                   evidence=evidence)

    def test_waveform_span_step_and_fixed_ldo_approval_guards(self):
        circuit = self.fixture.approval['circuit']
        for record, field, value, detail in (
                (circuit, 'window_s', [0, 101 * NS], 'circuit: waveform does not span approved window'),
                (circuit, 'max_step_s', 0.5 * NS, 'circuit: waveform sample gap exceeds limit'),
                (circuit['ldo'], 'dedicated_load_a', [0.001, 0.0041], 'invalid dedicated LDO load envelope')):
            with self.subTest(field=field), patch.dict(record, {field: value}):
                self.exact_verdict(2, f'invalid exit evidence: {detail}')

    def test_approved_route_segment_set_must_connect_its_endpoints(self):
        routes = self.fixture.approval['paths']
        clock, reset = routes['controller.clk'], routes['controller.reset']
        clock['segments'], reset['segments'] = reset['segments'], clock['segments']
        self.exact_verdict(1, 'controller.clk: uncovered extracted path from pad.controller_clk to controller.clk')

    def test_composed_load_fields_must_match_approval(self):
        fixture = self.fixture
        identity = 'converter.done/pad_load'
        row = next(row for row in fixture.contributions if row['id'] == identity)
        for field, value, detail in (
                ('kind', 'macro_pin_cap', 'kind differs from approval'),
                ('source', 'top_rc', 'source differs from approval'),
                ('nodes', list(reversed(row['nodes'])), 'nodes differs from approval'),
                ('capacitance_f', 0, 'requires positive capacitance'),
                ('capacitance_f', 0.06 * PF, 'capacitance differs from approval')):
            with self.subTest(field=field, value=value), patch.dict(row, {field: value}):
                self.exact_verdict(1, f'{identity}: {identity} {detail}')

    def test_top_composition_requires_geometry_coupling_and_extracted_elements(self):
        for fault in ('estimated coupling', 'missing element'):
            with self.subTest(fault=fault):
                fixture = self.fixture = Fixture(self.fixture.root)
                receipt = json.loads((fixture.root / 'die-rc.json').read_bytes())
                if fault == 'estimated coupling':
                    identity = 'converter-pad-coupling'
                    receipt['effects']['coupling'] = 'explicit'
                    fixture.approval['physical']['effects'] = receipt['effects']
                    element = dict(kind='coupling_cap', source='top_rc', origin='estimated',
                                   nodes=[fixture.node('pad.converter_data0'), fixture.node('pad.converter_data1')],
                                   capacitance_f=0.01 * PF)
                    receipt['elements'][identity] = element
                    fixture.approval['parasitics'][identity] = element
                    fixture.contributions.append(dict(element, id=identity))
                    detail = f'{identity}: {identity} requires geometry-derived coupling'
                else:
                    del receipt['elements']['controller.clk/segment0']
                    detail = 'controller.clk: controller.clk/segment0 missing from top_rc extraction'
                fixture.replace_top_rc(receipt)
                self.exact_verdict(1, detail)

    def test_clean_physical_run_detects_reversed_sram_bits(self):
        fixture = self.fixture
        traces = fixture.circuit['traces']
        high, low = (fixture.node(f'sram.DOUT[{bit}]') for bit in (1, 0))
        traces[high], traces[low] = traces[low], traces[high]
        self.verdict(1, r'SRAM read address 0 sram\.DOUT\[1\]: expected 0, observed 1')

    def test_swapped_readback_and_pad_bits_are_checked_against_written_word(self):
        fixture = self.fixture
        for pins in (IO10_OUTPUTS, tuple(map(plate, IO10_OUTPUTS))):
            a, b = map(fixture.node, pins)
            fixture.traces[a], fixture.traces[b] = fixture.traces[b], fixture.traces[a]
        self.verdict(1, r'SRAM read address 0 controller\.readback\[1\]: expected 0, observed 1')

    def test_sram_readback_checks_loaded_pad_against_written_word(self):
        fixture = self.fixture
        fixture.digital(plate('controller.readback[0]'), 0, {})
        self.verdict(1, r'SRAM read address 0 pad\.controller_readback_0: expected 1, observed 0')

    def test_sram_receiver_stuck_low_is_detected(self):
        self.fixture.digital('controller.sram_dout[0]', 0, {})
        self.verdict(1, r'SRAM read address 0 controller\.sram_dout\[0\]: expected 1, observed 0')

    def test_sram_workload_requires_a_read_with_different_bits(self):
        fixture = self.fixture
        events = fixture.approval['circuit']['sram']['events']
        for event in events:
            if event['operation'] != 'idle':
                event['bits'] = [event['address'][1]] * 2
        self.verdict(1, r'SRAM: workload requires a verified word with different bits')

    def test_sram_retention_limit_is_checked_by_address(self):
        self.fixture.approval['circuit']['sram']['retention_s'] = 50 * NS
        self.verdict(1, r'SRAM read address 0: missing retention')

    def test_sram_select_pin_is_checked(self):
        self.fixture.traces[self.fixture.node('sram.CS')][29:31] = [0.01] * 2
        self.verdict(1, r'SRAM write .*: incorrect CS')

    def test_sram_write_enable_pin_is_checked(self):
        self.fixture.traces[self.fixture.node('sram.WE')][74:76] = [1.01] * 2
        self.verdict(1, r'SRAM read address 0: incorrect WE')

    def test_sram_address_pin_is_checked(self):
        self.fixture.traces[self.fixture.node('sram.A[0]')][74:76] = [1.01] * 2
        self.verdict(1, r'SRAM read address 0: incorrect sram\.A\[0\]')

    def test_sram_routed_clock_arrival_is_checked(self):
        clock = self.fixture.traces[self.fixture.node('sram.CLK')]
        clock[30:35] = [0.01, 0.01, 1.01, 1.01, 0.01]
        self.verdict(1, r'SRAM CLK arrival from controller: .*outside')

    def test_sram_clock_pulses_must_reach_both_core_logic_thresholds(self):
        fixture = self.fixture
        node = fixture.node('sram.CLK')
        samples = fixture.traces[node]
        for low, high, threshold in ((0.41, 0.61, 'low'), (0.01, 0.61, 'high')):
            with self.subTest(threshold=threshold):
                clock = [high if value == 1.01 else low for value in samples]
                with patch.dict(fixture.traces, {node: clock}):
                    self.exact_verdict(1, f'SRAM sram.CLK: pulse does not reach the core {threshold} threshold')

    def test_controller_sram_drivers_are_checked_at_launch(self):
        fixture = self.fixture
        for port, start, stop, value, operation, expected in (
                ('sram_cs', 24, 26, 0, 'write', 1),
                ('sram_we', 0, 101, 0, 'write address 0', 1),
                ('sram_we', 69, 71, 1, 'read address 0', 0),
                ('sram_addr[1]', 69, 71, 1, 'read address 0', 0),
                ('sram_addr[0]', 39, 41, 0, 'write address 1', 1),
                ('sram_din[1]', 39, 41, 0, 'write address 1', 1),
                ('sram_din[0]', 24, 26, 0, 'write address 0', 1)):
            with self.subTest(port=port, operation=operation):
                pin = 'controller.' + port
                node = fixture.node(pin)
                samples = fixture.traces[node].copy()
                samples[start:stop] = [value + 0.01] * (stop - start)
                with patch.dict(fixture.traces, {node: samples}):
                    self.exact_verdict(1, f'SRAM {operation} {pin}: expected {expected}, observed {value}')

    def test_sram_clock_edge_counts(self):
        fixture = self.fixture
        for pins, detail in (
                (('sram.CLK',), 'SRAM CLK: missing or extra routed controller edge'),
                (('sram.CLK', 'controller.clk', plate('controller.clk')),
                 'SRAM: number of clock edges differs from approved workload')):
            with self.subTest(pins=pins), patch.dict(fixture.traces):
                for pin in pins:
                    node = fixture.node(pin)
                    fixture.traces[node] = fixture.traces[node][:84] + [0.01] * 17
                self.exact_verdict(1, detail)

    def test_sram_approved_time_load_overlap_and_read_cycle(self):
        fixture = self.fixture
        circuit = fixture.approval['circuit']
        events = circuit['sram']['events']
        actual = 29 * NS + (30 * NS - 29 * NS) / 2
        target = 30 * NS
        tolerance = circuit['sram']['edge_tolerance_s']
        for record, changes, detail in (
                (events[0], {'edge_s': target},
                 f'SRAM qualified clock edge: {actual} outside [{target - tolerance}, {target + tolerance}]'),
                (circuit['ldo'], {'load_window_s': [31 * NS, 95 * NS]},
                 f'SRAM write during dedicated LDO load: {actual} outside [{31 * NS}, {95 * NS}]'),
                (events[3], {'edge_s': 74.45 * NS, 'sample_s': 74.475 * NS},
                 'SRAM read address 0: read observation falls outside the qualified cycle')):
            with self.subTest(detail=detail), patch.dict(record, changes):
                self.exact_verdict(1, detail)

    def test_sram_workload_requires_distinct_words_and_reading_each_address(self):
        events = self.fixture.approval['circuit']['sram']['events']
        detail = 'SRAM: workload must distinguish and verify multiple retained addresses'
        for fault, changes in (
                ('same words', {1: dict(events[1], bits=[0, 1]), 4: dict(events[4], bits=[0, 1])}),
                ('unread address', {4: dict(edge_s=events[4]['edge_s'], operation='idle')})):
            with self.subTest(fault=fault):
                sram = self.fixture.approval['circuit']['sram']
                changed = [changes.get(index, event) for index, event in enumerate(events)]
                with patch.dict(sram, events=changed):
                    self.exact_verdict(1, detail)

    def test_controller_reset_is_qualified_between_sram_edges(self):
        self.fixture.traces[self.fixture.node('controller.reset')][50:54] = [1.01] * 4
        self.verdict(1, r'controller reset during SRAM activity: asserted')

    def test_clean_physical_run_rejects_perturbed_converter_completion_expectation(self):
        changed = deepcopy(self.fixture.approval)
        changed['circuit']['converter']['done_s'] += NS
        self.verdict(1, r'converter completion edge: .*outside', approval=changed)

    def test_clean_physical_run_rejects_wrong_converter_bit(self):
        changed = deepcopy(self.fixture.approval)
        changed['circuit']['converter']['bits'][2] = 0
        self.verdict(1, r'converter completion converter\.data2: expected 0, observed 1', approval=changed)

    def test_converter_checks_result_at_loaded_pad_done_edge(self):
        fixture = self.fixture
        fixture.traces[fixture.node('pad.converter_data0')][56:59] = [0.01] * 3
        self.verdict(1, r'converter completion converter\.data0 pad: expected 1, observed 0')

    def test_converter_reset_must_stay_released_from_request_to_done(self):
        self.fixture.traces[self.fixture.node('converter.rst_n')][44:49] = [0.01] * 5
        self.verdict(1, r'converter reset during conversion: asserted')

    def test_converter_requires_approved_clock_pulses(self):
        self.fixture.digital('converter.clk', 0, {})
        self.verdict(1, r'converter clock: missing or extra approved pulse')

    def test_converter_rejects_clock_pulse_moved_after_done(self):
        clock = self.fixture.traces[self.fixture.node('converter.clk')]
        clock[60:62], clock[50:52] = clock[50:52], clock[60:62]
        self.verdict(1, r'converter clock edge: .*outside')

    def test_converter_qualifies_clock_relative_to_request(self):
        fixture = self.fixture
        fixture.digital('converter.start', 0, {53: 1, 57: 0})
        self.verdict(1, r'converter clock: no complete pulse between request and completion')

    def test_converter_checks_analog_stimulus(self):
        self.fixture.traces[self.fixture.node('converter.VIN')][45] = 0.85
        self.verdict(1, r'converter\.VIN analog stimulus at .*outside')

    def test_converter_checks_bias_current(self):
        self.fixture.traces['current:converter_bias'][47] = 2e-6
        self.verdict(1, r'converter bias at .*outside')

    def test_converter_must_complete_during_dedicated_load_window(self):
        self.fixture.approval['circuit']['ldo']['load_window_s'][1] = 53 * NS
        self.verdict(1, r'converter completion during dedicated LDO load: .*outside')

    def test_enable_request_and_done_require_one_rising_edge(self):
        fixture = self.fixture
        for pin, label, first in (('ldo.enable', 'LDO startup', 5),
                                  ('converter.start', 'converter request', 35),
                                  ('converter.done', 'converter completion edge', 54)):
            for rises in ([], [first, first + 3]):
                with self.subTest(pin=pin, rises=rises), patch.dict(fixture.traces):
                    edges = {time: state for rise in rises for time, state in ((rise, 1), (rise + 2, 0))}
                    fixture.digital(pin, 0, edges)
                    crossings = [(rise - 1) * NS + (rise * NS - (rise - 1) * NS) / 2 for rise in rises]
                    self.exact_verdict(1, f'{label}: expected one rising {pin} edge, observed {crossings}')

    def test_converter_sequence_clock_polarity_and_done_pad_edge(self):
        fixture = self.fixture
        for pin, initial, edges, amplitude, detail in (
                ('converter.start', 0, {55: 1}, 1.0,
                 'converter: request must precede completion after initial reset'),
                ('converter.rst_n', 1, {}, 1.0,
                 'converter: request must precede completion after initial reset'),
                ('converter.clk', 1, {32: 0, 34: 1, 38: 0, 40: 1, 44: 0, 46: 1, 50: 0, 52: 1}, 1.0,
                 'converter clock: wrong edge polarity'),
                (plate('converter.done'), 0, {}, 1.8,
                 'converter completion edge: expected one rising done pad edge')):
            with self.subTest(pin=pin), patch.dict(fixture.traces):
                fixture.digital(pin, initial, edges, amplitude=amplitude)
                self.exact_verdict(1, detail)

    def test_converter_analog_drop_and_ramp_direction(self):
        fixture = self.fixture
        vin_pad = fixture.node(plate('converter.VIN'))
        ramp = fixture.node('converter.VRAMP')
        ramp_pad = fixture.node(plate('converter.VRAMP'))
        samples = fixture.traces[vin_pad].copy()
        samples[45] = 0.435
        for traces, detail in (
                ({vin_pad: samples},
                 f'converter.VIN analog input drop at {45 * NS}: {0.435 - 0.41} outside [0, 0.01]'),
                ({ramp: fixture.traces[ramp][::-1], ramp_pad: fixture.traces[ramp_pad][::-1]},
                 'converter.VRAMP: no rising ramp')):
            with self.subTest(detail=detail), patch.dict(fixture.traces, traces):
                self.exact_verdict(1, detail)

    def test_non_pad_digital_nodes_use_their_domains_voltage_range(self):
        fixture = self.fixture
        for pin, volts in (('shifters.start.Y', 1.81), ('converter.start', 3.3),
                           ('sram.A[0]', 1.81), ('controller.sram_addr[0]', 3.3),
                           ('shifters.data0.Y', 3.3)):
            with self.subTest(pin=pin, volts=volts):
                trace = fixture.traces[fixture.node(pin)]
                original, trace[98] = trace[98], volts + 0.01
                self.verdict(1, rf'{re.escape(pin)}.* digital voltage at .*outside')
                trace[98] = original

    def test_driving_pad_high_pulse_must_reach_its_logic_threshold(self):
        self.fixture.traces[self.fixture.node('pad.converter_start')][32:39] = [1.21] * 7
        self.verdict(1, r'pad\.converter_start steady logic level: indeterminate')

    def test_driving_pad_low_pulse_must_reach_its_logic_threshold(self):
        # The low interval between the second and third clock pulses remains below midpoint.
        self.fixture.traces[self.fixture.node('pad.converter_clk')][37:41] = [0.61] * 4
        self.verdict(1, r'pad\.converter_clk steady logic level: indeterminate')

    def test_loaded_pad_level_is_checked_away_from_pulse_midpoint(self):
        self.fixture.traces[self.fixture.node('pad.converter_data0')][65:75] = [1.0] * 10
        self.verdict(1, r'pad\.converter_data0 steady logic level: indeterminate')

    def test_loaded_pad_steady_levels_cover_the_recorded_tail(self):
        fixture = self.fixture
        fixture.extend_waveform(110)
        fixture.traces[fixture.node('pad.converter_data0')][-10:] = [1.0] * 10
        self.verdict(1, r'pad\.converter_data0 steady logic level: indeterminate')

    def test_loaded_pad_checks_interpolated_endpoints_of_steady_intervals(self):
        fixture = self.fixture
        node = fixture.node('pad.converter_data0')
        for changed, before, after, direction in (
                ({53: 1.14, 54: 1.43}, 52, 53, 1),
                ({52: 0.36, 53: 0.71}, 53, 54, -1)):
            with self.subTest(direction=direction):
                samples = fixture.traces[node].copy()
                for index, voltage in changed.items():
                    samples[index] = voltage
                a, b = before * NS, after * NS
                va, vb = samples[before] - 0.01, samples[after] - 0.01
                crossing = a + (b - a) * ((0.9 - va) / (vb - va))
                endpoint = crossing + direction * NS
                with patch.dict(fixture.traces, {node: samples}):
                    self.exact_verdict(
                        1, 'pad.converter_data0 steady logic level: '
                        f'indeterminate level on pad.converter_data0 at {endpoint}')

    def test_pad_chain_level_range_agreement_and_transition_checks(self):
        fixture = self.fixture
        constant_pad = fixture.node('pad.converter_data1')
        for trace, values, detail in (
                (fixture.node('pad.converter_data0'), {65: 1.0},
                 f'pad.converter_data0 steady logic level: indeterminate level on pad.converter_data0 at {65 * NS}'),
                (constant_pad, {65: 3.31},
                 f'converter.data1 pad voltage at {65 * NS}: {3.31 - 0.01} outside [-0.1, 1.9]'),
                (fixture.node('shifters.data1.Y'), dict.fromkeys(range(101), 1.81),
                 'converter.data1: mismatched levels at shifters.data1.A and shifters.data1.Y'),
                (constant_pad, dict.fromkeys(range(65, 70), 1.81),
                 'converter.data1: missing or extra transition at pad.converter_data1'),
                (fixture.node('pad.converter_ramp_en'),
                 {t: 0.01 if 39 <= t < 52 else 1.81 for t in range(101)},
                 'converter.ramp_en: incorrect transition direction at pad.converter_ramp_en')):
            with self.subTest(detail=detail):
                samples = fixture.traces[trace].copy()
                for index, voltage in values.items():
                    samples[index] = voltage
                with patch.dict(fixture.traces, {trace: samples}):
                    self.exact_verdict(1, detail)

    def test_loaded_pad_rejects_undriven_transitions_after_the_approved_window(self):
        fixture = self.fixture
        fixture.extend_waveform(112)
        fixture.traces[fixture.node('pad.converter_data0')][104:109] = [0.01] * 5
        self.exact_verdict(1, 'converter.data0: missing or extra transition at pad.converter_data0')

    def test_required_pad_chain_must_switch_during_the_approved_window(self):
        fixture = self.fixture
        fixture.extend_waveform(112)
        for index, pin in enumerate(('converter.ramp_en', 'shifters.ramp_en.A',
                                     'shifters.ramp_en.Y', 'pad.converter_ramp_en'), start=102):
            high = 1.01 if index < 104 else 1.81
            fixture.traces[fixture.node(pin)][:] = [0.01] * index + [high] * (113 - index)
        self.exact_verdict(1, 'converter.ramp_en: missing or extra transition at shifters.ramp_en.A')

    def test_pad_can_finish_a_driven_transition_after_the_approved_window(self):
        fixture = self.fixture
        fixture.extend_waveform(112)
        for index, pin in enumerate(('converter.data0', 'shifters.data0.A',
                                     'shifters.data0.Y', 'pad.converter_data0'), start=100):
            fixture.traces[fixture.node(pin)][index:] = [0.01] * (113 - index)
        self.exact_verdict(0, 'four-subsystem post-layout electrical exit passed')

    def test_pad_chain_checks_propagation_delay(self):
        self.fixture.digital('pad.converter_ramp_en', 0, {36: 1, 49: 0}, delay=6, amplitude=1.8)
        self.verdict(1, r'converter\.ramp_en transition delay at pad\.converter_ramp_en: .*outside')

    def test_ldo_envelope_cannot_be_widened_by_test_load(self):
        self.fixture.circuit['configured_load_a'] = 0.0041
        self.verdict(1, 'LDO dedicated load: .*outside open load range')

    def test_ldo_checks_measured_load_within_open_envelope(self):
        self.fixture.traces['current:dedicated'][54] = 0.004
        self.verdict(1, 'LDO dedicated load at .*outside open load range')

    def test_ldo_upper_ceiling_applies_before_and_after_the_active_window(self):
        load = self.fixture.traces['current:dedicated']
        for time, current in ((3, 0.0045), (19, 0.0045), (99, 0.0045), (99, 0.004)):
            with self.subTest(time=time, current=current):
                original, load[time] = load[time], current
                self.verdict(1, rf'LDO dedicated load at .*: {current} outside open load range')
                load[time] = original

    def test_ldo_lower_bound_remains_open_during_active_load(self):
        self.fixture.traces['current:dedicated'][60] = 0.001
        self.verdict(1, r'LDO dedicated load at .*: 0\.001 outside open load range')

    def test_ldo_startup_requires_regulation_and_settling_before_load(self):
        fixture = self.fixture
        ldo = fixture.approval['circuit']['ldo']
        for time, detail in ((97 * NS, 'LDO startup: no regulation interval after settling deadline'),
                             (20 * NS, 'LDO startup: settling deadline falls in the load interval')):
            with self.subTest(time=time), patch.dict(ldo, settling_s=time):
                self.exact_verdict(1, detail)
        for initial, edges in ((1, {3: 0, 5: 1}), (0, {5: 1, 95: 0})):
            with self.subTest(initial=initial), patch.dict(fixture.traces):
                fixture.digital('ldo.enable', initial, edges)
                self.exact_verdict(1, 'LDO enable: missing startup or regulation interval')

    def test_ldo_load_tracking_and_total_load_checks(self):
        fixture = self.fixture
        ldo = fixture.approval['circuit']['ldo']
        for probe, value, changes, detail in (
                ('dedicated_probe', 0.0031, {},
                 f'LDO dedicated load tracking: {0.0031 - 0.003} outside [-1e-05, 1e-05]'),
                ('output_probe', 0.006, {'output_load_a': [0, 0.0055]},
                 f'LDO output load at {60 * NS}: 0.006 outside [0, 0.0055]'),
                ('output_probe', 0.0029, {}, f'LDO output load at {60 * NS}: below dedicated load')):
            with self.subTest(detail=detail), patch.dict(ldo, changes):
                trace = ldo[probe]
                samples = fixture.traces[trace].copy()
                samples[60] = value
                with patch.dict(fixture.traces, {trace: samples}):
                    self.exact_verdict(1, detail)

    def test_ldo_regulation_is_checked_after_settling(self):
        self.fixture.traces[self.fixture.node('ldo.VOUT')][70] = 0.97
        self.verdict(1, r'LDO regulation/settling at .*outside')

    def test_ldo_local_supply_is_measured_against_local_return(self):
        self.fixture.traces[self.fixture.node('sram.VSS')][66] = 0.07
        self.verdict(1, r'sram\.VDD local differential supply at .*outside')

    def test_tool_execution_error_precedes_electrical_faults(self):
        self.fixture.circuit['configured_load_a'] = 0.0041
        for tool in ('extract', 'sta', 'circuit'):
            for state, code in (('error', 0), ('complete', 1)):
                with self.subTest(tool=tool, state=state, code=code):
                    evidence = self.fixture.evidence()
                    evidence['tools'][tool] = {'state': state, 'exit_code': code}
                    self.verdict(2, f'{tool}: tool error', evidence=evidence)

    def test_double_counted_parasitic_is_rejected(self):
        contributions = self.fixture.composition['parasitics']
        contributions.append(deepcopy(contributions[0]))
        self.verdict(1, 'double-counted parasitic')

    def test_unaccounted_composed_parasitic_is_rejected(self):
        fixture = self.fixture
        row = deepcopy(fixture.contributions[0])
        row['id'] = 'extra-load'
        fixture.contributions.append(row)
        self.verdict(1, r'unaccounted composed parasitics: .*extra-load')

    def test_unaccounted_extracted_leaf_parasitic_is_rejected(self):
        fixture = self.fixture
        receipt = json.loads((fixture.root / 'sram-rc.view').read_bytes())
        receipt['elements']['extra-rc'] = deepcopy(receipt['elements']['sram/wordline_rc'])
        fixture.replace_leaf_rc('sram', receipt)
        self.verdict(1, r'sram/rc: unaccounted extracted parasitics: .*extra-rc')

    def test_ideal_top_clock_is_rejected(self):
        rows = self.fixture.composition['parasitics']
        clock = next(row for row in rows if row['id'] == 'sram.CLK/segment0')
        clock['resistance_ohm'] = 0
        self.verdict(1, r'sram\.CLK: .*requires finite, geometry-derived resistance')

    def test_mismatched_timing_or_circuit_run_digest_is_rejected(self):
        for analysis in ('sta', 'circuit'):
            with self.subTest(analysis=analysis):
                evidence = self.fixture.evidence()
                evidence[analysis]['physical_run'] = sha256(b'another run').hexdigest()
                self.verdict(2, f'{analysis}: mismatched physical run digest', evidence=evidence)

    def test_stale_physical_run_and_composition_inputs_are_rejected(self):
        fixture = self.fixture
        evidence = fixture.evidence()
        evidence['physical_run'] = sha256(b'old run').hexdigest()
        self.verdict(2, 'stale or mismatched physical run digest', evidence=evidence)
        fixture.composition['inputs'] = dict(fixture.inputs, top_rc=sha256(b'old extraction').hexdigest())
        self.verdict(2, r'composition: stale or mismatched extraction inputs')

    def test_stale_report_deck_binding_is_rejected(self):
        fixture = self.fixture
        evidence = fixture.evidence()
        name = evidence['circuit']['report']['path']
        report = json.loads((fixture.root / name).read_bytes())
        report['deck_sha256'] = sha256(b'old circuit deck').hexdigest()
        evidence['circuit']['report'] = fixture.file(name, report)
        self.verdict(2, r'circuit: stale or mismatched report binding', evidence=evidence)

    def test_sta_deck_must_bind_both_timing_roles(self):
        evidence = self.fixture.evidence()
        evidence['sta']['inputs'].pop('sram/lib_min')
        self.verdict(2, 'sta: stale or mismatched deck inputs', evidence=evidence)

    def test_restored_clean_inputs_pass(self):
        fixture = self.fixture
        fixture.composition['shifters'].pop('converter.done')
        fixture.circuit['configured_load_a'] = 0.01
        self.verdict(1, 'voltage-domain violation')
        fixture.composition, fixture.circuit, fixture.sta = deepcopy(fixture.clean)
        self.verdict(0, 'passed')

    def test_missing_artifact_and_invalid_approval_are_distinct_from_faults(self):
        fixture = self.fixture
        evidence = fixture.evidence()
        (fixture.root / evidence['sta']['report']['path']).unlink()
        self.verdict(2, 'sta report: missing', evidence=evidence)
        changed = deepcopy(fixture.approval)
        changed['paths'].pop('controller.clk')
        self.verdict(2, 'missing critical path in approval', approval=changed)

    def test_malformed_composition_container_precedes_negative_hold_slack(self):
        fixture = self.fixture
        fixture.composition['parasitics'] = {}
        fixture.sta['corners']['early']['pin_slack'][fixture.node('sram.WE')]['hold_slack_s'] = -NS
        self.invalid_before_comparing('composition parasitics: invalid array')

    def test_malformed_approval_precedes_missing_clock_rc(self):
        fixture = self.fixture
        fixture.remove_clock_rc()
        for field, pattern in (
                ('bits', 'bits'),
                ('done_s', 'done_s'),
                ('edge_tolerance_s', 'edge_tolerance_s'),
                ('clock_pulses_s', 'clock_pulses_s')):
            with self.subTest(field=field):
                approval = deepcopy(fixture.approval)
                approval['circuit']['converter'].pop(field)
                self.invalid_before_comparing(pattern, approval=approval)
        approval = deepcopy(fixture.approval)
        approval['timing']['limits'].pop('hold_slack_s')
        self.invalid_before_comparing('missing approved timing limit', approval=approval)
        approval = deepcopy(fixture.approval)
        approval['circuit']['digital_voltage_v'].pop('core')
        self.invalid_before_comparing('incomplete digital_voltage_v voltage domains', approval=approval)

    def test_malformed_sram_read_approval_precedes_missing_clock_rc(self):
        fixture = self.fixture
        fixture.remove_clock_rc()
        read = fixture.approval['circuit']['sram']['events'][3]
        for field, value, pattern in (
                ('bits', [1, 0], 'expected word differs from preceding write'),
                ('readback_pins', list(IO10_OUTPUTS), 'invalid readback pin order'),
                ('sample_s', None, 'sample_s: expected a finite number')):
            with self.subTest(field=field):
                original, read[field] = read[field], value
                self.invalid_before_comparing(f'SRAM read address 0:?.*{pattern}')
                read[field] = original

    def test_malformed_sta_precedes_removed_shifter(self):
        fixture = self.fixture
        fixture.composition['shifters'].pop('converter.done')
        for field, value, pattern in (
                ('propagated_clock', 1, 'propagated_clock must be a boolean'),
                ('exceptions', None, 'STA report exceptions: invalid array'),
                ('corners', ['early', 'late'], 'STA corners: expected an object')):
            with self.subTest(field=field):
                original, fixture.sta[field] = fixture.sta[field], value
                self.invalid_before_comparing(pattern)
                fixture.sta[field] = original
        early = fixture.sta['corners']['early']
        power = early.pop('power_w')
        self.invalid_before_comparing('power_w')
        early['power_w'] = power
        early['pin_slack'].pop(fixture.node('sram.A[1]'))
        self.invalid_before_comparing('STA early: expected setup/hold slack at each SRAM')

    def test_malformed_circuit_data_precedes_negative_hold_slack(self):
        fixture = self.fixture
        fixture.sta['corners']['early']['pin_slack'][fixture.node('sram.WE')]['hold_slack_s'] = -NS
        for field, value, pattern in (
                ('time_s', {}, 'circuit time_s: invalid array'),
                ('time_s', [0, 0], 'invalid waveform time axis'),
                ('traces', [], 'circuit traces: expected an object')):
            with self.subTest(field=field, value=value):
                original, fixture.circuit[field] = fixture.circuit[field], value
                self.invalid_before_comparing(pattern)
                fixture.circuit[field] = original
        node = fixture.node('controller.sram_dout[0]')
        fixture.traces[node][80] = [0.01]
        self.invalid_before_comparing(r'invalid waveform for node:controller\.sram_dout\[0\]')

    def test_missing_referenced_trace_precedes_ldo_overload(self):
        fixture = self.fixture
        fixture.circuit['configured_load_a'] = 0.01
        for trace in (fixture.node('controller.sram_dout[0]'), fixture.node('sram.A[0]'),
                      fixture.node('pad.converter_vin'), 'current:converter_bias', 'current:VSS_IO18'):
            with self.subTest(trace=trace):
                samples = fixture.traces.pop(trace)
                self.invalid_before_comparing(f'circuit: missing waveform {re.escape(trace)}')
                fixture.traces[trace] = samples

    def test_nested_approval_precedes_missing_clock_rc(self):
        fixture = self.fixture
        fixture.remove_clock_rc()
        nested = []
        for _ in range(sys.getrecursionlimit() + 10):
            nested = [nested]
        fixture.approval['circuit']['converter']['bits'] = nested
        self.invalid_before_comparing('nested record exceeds recursion limit')

    def test_nested_json_receipt_precedes_ldo_overload(self):
        fixture = self.fixture
        fixture.circuit['configured_load_a'] = 0.01
        evidence = fixture.evidence()
        path = evidence['sta']['report']['path']
        depth = sys.getrecursionlimit() + 10
        data = b'{"nested":' + b'[' * depth + b'0' + b']' * depth + b'}'
        evidence['sta']['report'] = fixture.file(path, data)
        self.invalid_before_comparing(r'sta report: .*recursion', evidence=evidence)

    def test_symlink_loop_precedes_removed_shifter(self):
        fixture = self.fixture
        fixture.composition['shifters'].pop('converter.done')
        evidence = fixture.evidence()
        name = 'loop.view'
        (fixture.root / name).symlink_to(name)
        evidence['circuit']['report']['path'] = name
        self.invalid_before_comparing(r'circuit report: missing or unreadable artifact loop\.view',
                                      evidence=evidence)

    def test_sta_violation_names_corner_pin_and_slack(self):
        fixture = self.fixture
        for corner, pin, metric, pattern in (
                ('early', 'sram.WE', 'hold_slack_s', r'sram\.WE'),
                ('late', 'sram.DIN[1]', 'setup_slack_s', r'sram\.DIN\[1\]')):
            with self.subTest(corner=corner, pin=pin, metric=metric):
                slack = fixture.sta['corners'][corner]['pin_slack'][fixture.node(pin)]
                original, slack[metric] = slack[metric], -NS
                self.verdict(1, rf'STA {corner} {pattern} \(node:{pattern}\) {metric}')
                slack[metric] = original

    def test_sta_propagated_clock_is_required(self):
        self.fixture.sta['propagated_clock'] = False
        self.verdict(1, r'STA: expected a propagated clock at sram\.CLK')

    def test_sta_clock_pin_format_and_mapping(self):
        fixture = self.fixture
        for pin, status, detail in (
                ('', 2, 'invalid exit evidence: STA clock_pin: expected a nonempty identifier'),
                (fixture.node('controller.clk'), 2,
                 'invalid exit evidence: STA: clock pin does not match mapped sram.CLK')):
            with self.subTest(pin=pin), patch.dict(fixture.sta, clock_pin=pin):
                self.exact_verdict(status, detail)

    def test_each_sta_metric_obeys_its_approved_limit(self):
        fixture = self.fixture
        early = fixture.sta['corners']['early']
        limits = fixture.approval['timing']['limits']
        for metric, value in (('clock_slew_s', NS), ('clock_load_f', PF), ('high_pulse_s', NS),
                              ('low_pulse_s', 9 * NS), ('period_s', 16 * NS),
                              ('activity', 0.4), ('power_w', 0.0004)):
            with self.subTest(metric=metric), patch.dict(early, {metric: value}):
                low, high = limits[metric]
                self.exact_verdict(1, f'STA early {metric}: {value} outside [{low}, {high}]')

    def test_physical_sta_clock_metrics_must_be_positive(self):
        fixture = self.fixture
        early = fixture.sta['corners']['early']
        limits = fixture.approval['timing']['limits']
        for metric in ('clock_slew_s', 'clock_load_f', 'high_pulse_s', 'low_pulse_s', 'period_s'):
            with self.subTest(metric=metric), patch.dict(limits, {metric: [0, limits[metric][1]]}):
                with patch.dict(early, {metric: 0}):
                    self.exact_verdict(1, f'STA early: {metric} must be positive')

    def test_sta_exceptions_must_match_approval(self):
        self.fixture.sta['exceptions'] = ['set_false_path from controller.clk']
        self.verdict(1, 'STA: exceptions differ from approved SDC')

    def test_sta_workload_must_match_approval(self):
        self.fixture.sta['workload'] = 'idle controller'
        self.verdict(1, 'STA: workload differs from approval')

    def test_circuit_workload_must_match_timing_and_approval(self):
        self.fixture.circuit['workload'] = 'idle controller'
        self.verdict(1, 'circuit: workload differs from timing and approval')

    def test_differential_return_drop_is_checked(self):
        self.fixture.traces[self.fixture.node('io18.VSS_OUT')][85] = 0.05
        self.verdict(1, r'io18\.VSS_OUT IR drop')

    def test_individual_return_current_is_checked(self):
        self.fixture.traces['current:pad.io18_return_b'][85] = 0.009
        self.verdict(1, r'pad\.io18_return_b current')

    def test_each_current_budget_requires_load_during_concurrent_operation(self):
        fixture = self.fixture
        for name, spec in fixture.approval['circuit']['current_a'].items():
            with self.subTest(budget=name):
                probe = spec['probe']
                samples = fixture.traces[probe].copy()
                samples[20:96] = [0.0] * 76
                # Keep LDO output-load checks independent of the VREG1 current budget.
                ldo = fixture.approval['circuit']['ldo']
                with patch.dict(
                        fixture.traces, {probe: samples, 'current:ldo_output': fixture.traces['current:VREG1']}):
                    with patch.dict(ldo, output_probe='current:ldo_output'):
                        self.exact_verdict(1, f'{name}: no load current during concurrent operation')

    def test_verifier_imports_only_standard_library(self):
        source = Path(exit_check.__file__).read_text(encoding='utf-8')
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                modules = [alias.name.partition('.')[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                modules = [node.module.partition('.')[0]]
            else:
                continue
            self.assertLessEqual(set(modules), sys.stdlib_module_names)


PASS = 'four-subsystem post-layout electrical exit passed'


def set_levels(fixture, changes):
    for pin, start, stop, voltage in changes:
        fixture.traces[fixture.node(pin)][start:stop] = [voltage] * (stop - start)


def read_immediately_after_write(fixture):
    sram = fixture.approval['circuit']['sram']
    events = sram['events']
    events[2] = dict(events[4], edge_s=events[2]['edge_s'], sample_s=65 * NS)
    sram['retention_s'] = 10 * NS
    set_levels(fixture, (
        ('controller.sram_cs', 54, 69, 1.01),
        ('sram.CS', 56, 69, 1.01),
        ('sram.DOUT[1]', 62, 67, 1.01),
        ('controller.sram_dout[1]', 63, 68, 1.01),
        ('controller.readback[1]', 63, 68, 1.01),
        (plate('controller.readback[1]'), 64, 69, 1.01),
    ))


def observe_after_next_edge(fixture):
    events = fixture.approval['circuit']['sram']['events']
    events[3]['sample_s'] = 89.52 * NS
    events[4]['edge_s'] = 89.55 * NS


class PostLayoutExitFaultTests(unittest.TestCase):
    def new_fixture(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        return Fixture(Path(scratch.name))

    def assert_verdict(self, fixture, status, detail, *, evidence=None):
        if evidence is None:
            evidence = fixture.evidence()
        actual = exit_check.verify(fixture.approval, evidence, fixture.root)
        self.assertEqual(actual, exit_check.Verdict(status, detail))

    def test_controller_reset_must_be_released_at_first_active_launch(self):
        fixture = self.new_fixture()
        launch = 24 * NS + (25 * NS - 24 * NS) / 2
        with patch.dict(fixture.traces):
            fixture.digital('controller.reset', 1, {28: 0})
            fixture.digital(plate('controller.reset'), 1, {28: 0}, delay=-1)
            self.assert_verdict(fixture, 1, f'controller reset during SRAM activity: asserted at {launch}')
        self.assert_verdict(fixture, 0, PASS)

    def test_waveform_levels_and_recorded_span(self):
        # Put the same runt on every hop, 20% above the local logic midpoint.
        core_runt, io18_runt = (0.01 + 1.2 * midpoint for midpoint in (0.5, 0.9))
        runt = tuple((pin, 65, 66, volts) for pin, volts in (
            ('converter.data1', core_runt),
            ('shifters.data1.A', core_runt),
            ('shifters.data1.Y', io18_runt),
            (plate('converter.data1'), io18_runt),
        ))
        for fault, start, changes, status, detail in (
                ('short pad-chain pulse', 0, runt, 1,
                 f'converter.data1 steady logic level: indeterminate level on converter.data1 at {65 * NS}'),
                ('macro write data', 0, (('sram.DIN[0]', 29, 31, 0.01),), 1,
                 'SRAM write address 0 sram.DIN[0]: expected 1, observed 0'),
                ('window starts before recording', -NS, (), 2,
                 'invalid exit evidence: circuit: waveform does not span approved window'),
                ('SRAM clock pulse after window', 0, (('sram.CLK', 104, 107, 1.01),), 1,
                 'SRAM CLK: rising edge outside the approved window')):
            with self.subTest(fault=fault):
                fixture = self.new_fixture()
                fixture.extend_waveform(110)
                fixture.approval['circuit']['window_s'][0] = start
                set_levels(fixture, changes)
                self.assert_verdict(fixture, status, detail)

    def test_sram_read_qualification(self):
        for inject, detail in (
                (read_immediately_after_write, 'SRAM read address 1: missing retention through idle or other access'),
                (observe_after_next_edge, 'SRAM read address 0: read observation falls outside the qualified cycle')):
            with self.subTest(fault=inject.__name__):
                fixture = self.new_fixture()
                inject(fixture)
                self.assert_verdict(fixture, 1, detail)

    def test_controller_clock_resistance_requires_geometry(self):
        identity = 'controller.clk/segment0'
        for origin, status, detail in (
                ('geometry', 0, PASS),
                ('estimated', 1, f'controller.clk: {identity} requires finite, geometry-derived resistance')):
            with self.subTest(origin=origin):
                fixture = self.new_fixture()
                receipt = json.loads((fixture.root / 'die-rc.json').read_bytes())
                receipt['elements'][identity]['origin'] = origin
                row = next(row for row in fixture.contributions if row['id'] == identity)
                row['origin'] = origin
                fixture.replace_top_rc(receipt)
                self.assert_verdict(fixture, status, detail)

    def test_artifact_digests_reject_rewritten_files(self):
        for filename, label in (
                ('die.gds', 'top_gds'),
                ('approved.sdc', 'sdc'),
                ('sram.gds', 'leaf sram GDS'),
                ('sta.deck', 'sta deck'),
                ('circuit.deck', 'circuit deck')):
            with self.subTest(artifact=filename):
                fixture = self.new_fixture()
                evidence = fixture.evidence()
                fixture.file(filename, b'changed artifact')
                detail = f'invalid exit evidence: {label}: stale or mismatched artifact digest'
                self.assert_verdict(fixture, 2, detail, evidence=evidence)
