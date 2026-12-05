# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Routed core interface, device loads, route comparisons and cycle controls."""
import ast
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from checks.sram.core import bench, check
from generators.sram.core import layout, loads
from generators.sram.contract import member_names, resolve_member
from generators.sram.lef import _accesses, read_layout


def klayout_stub(**attributes):
    package = ModuleType('klayout')
    db = ModuleType('klayout.db')
    db.Point = lambda x, y: (x, y)
    db.__dict__.update(attributes)
    package.db = db
    return patch.dict(sys.modules, {'klayout': package, 'klayout.db': db})


class RoutedCore(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.core = layout.Core()
        cls.circuit = loads.Circuit(cls.core)

    def test_persisted_public_access_and_cdl(self):
        with TemporaryDirectory() as tmp:
            gds = Path(tmp)/'core.gds'
            self.core.write_gds(gds)
            physical = read_layout(gds, outline_layer=layout.OUTLINE_LAYER,
                                   contract=self.core.contract, inputs=self.core.tech)
            pins = _accesses(physical, self.core.contract)
            self.assertEqual(set(pins), set(self.core.contract.terminals))
            for net, layers in pins.items():
                marker, = layers['metal4']
                self.assertEqual(marker[1], physical.outline.bottom, net)
            cdl = Path(tmp)/'core.cdl'
            text = layout.render()
            cdl.write_text(text)
            check._check_cdl(cdl, self.core.contract)
            cdl.write_text(text.replace(' CLK CS WE A[1]', ' CLK WE CS A[1]'))
            with self.assertRaisesRegex(ValueError, 'CDL port order'):
                check._check_cdl(cdl, self.core.contract)

    def test_drawn_device_geometry_body_and_guarded_models(self):
        networks = {net:dict(ports=dict.fromkeys(points,0), caps_ff=[], edges=[])
                    for net,points in self.circuit.points.items()}
        loaded, _ = self.circuit.loaded(networks)
        devices = [line.split() for line in loaded.splitlines() if line.startswith('X')]
        self.assertEqual(len(devices), 352)
        self.assertEqual(len({d[0] for d in devices}), len(devices))
        self.assertEqual(len(self.circuit.cards), len(devices))
        for words, (name,nets,_,model,params) in zip(devices,self.circuit.cards,strict=True):
            self.assertEqual(words[:6], ['X'+name,*nets,model+'_x'])
            self.assertEqual(words[6:], params)
            values = dict(p.split('=') for p in params)
            self.assertEqual((values['NF'],values['M']),('1','1'))
            self.assertTrue(all(float(values[k]) > 0 for k in ('AS','AD','PS','PD')))
            self.assertEqual(nets[3], 'VDD' if model.startswith('p') else 'VSS')

    def test_resistor_shorts_recover_written_devices_and_body_ties(self):
        nets = {n:dict(ports={key:int(key != n) for key in points}, caps_ff=[],
                       edges=[(0,1,25.)] if len(points)>1 else [])
                for n,points in self.circuit.points.items()}
        text, _ = self.circuit.loaded(nets)
        self.assertEqual(check.loaded_devices(text,self.circuit), self.circuit.junction_cdl())
        broken = text.replace(' VSS nfet_core_x', ' VDD nfet_core_x', 1)
        with self.assertRaisesRegex(AssertionError, 'body'):
            check.loaded_devices(broken,self.circuit)

    def test_reflected_access_terminals_remain_distinct_after_loading(self):
        c = self.circuit
        ports = {key for points in c.points.values() for key in points}
        self.assertEqual(sum(map(len,c.points.values())),len(ports))
        for b in range(2):
            for side, line in [('q','BL'),('qb','BLB')]:
                taps = [c.points[f'{line}{b}'][f'Xsite{r}{b}_M{side}access_S'] for r in range(4)]
                self.assertEqual(len(set(taps)),4)
                self.assertEqual([p[2] for p in taps],sorted(p[2] for p in taps))
            for r in range(4):
                for side in ('q','qb'):
                    key = f'Xsite{r}{b}_M{side}access_G'
                    self.assertEqual(c.points['WL'+str(r)][key][0],'poly')
        for net, paths in check.reference_paths().items():
            for _,source,target in paths:
                self.assertNotEqual(c.points[net][source],c.points[net][target])

    def test_klayout_load_module_parses_with_python39_grammar(self):
        ast.parse(Path(loads.__file__).read_text(),feature_version=(3,9))

    def test_route_comparison_and_bench_probes_follow_the_member(self):
        for master in member_names()[1:]:
            with self.subTest(master=master):
                contract = resolve_member(master)
                words, bits = contract.data['words'], contract.data['bits_per_word']
                circuit = loads.Circuit(layout.Core(contract))
                self.assertEqual(circuit.master, master)
                aliases = {key: key for points in circuit.points.values() for key in points}
                obs = bench.probes(aliases, words, bits)
                self.assertEqual(obs[f'wl7{bits-1}qb'], f'v(xdut.xsite7{bits-1}_mqbaccess_g)')
                for net, paths in check.reference_paths(words, bits).items():
                    for _, source, target in paths:
                        self.assertNotEqual(circuit.points[net][source], circuit.points[net][target])


class LoadQualification(unittest.TestCase):
    def test_load_point_must_be_on_its_physical_net(self):
        pya = ModuleType('pya')
        pya.Point = lambda x, y: (x, y)
        pya.Region, pya.Layout, pya.LayoutVsSchematic = Mock(), Mock(), Mock()
        database = pya.LayoutVsSchematic.return_value
        request = dict(gds='core.gds', active_layer=(1, 0),
                       points={'BL0': {'BL0': ('metal1', 0, 0), 'access': ('metal1', 1, 0)}})
        root = SimpleNamespace(cluster_id=1)
        for probe in (None, SimpleNamespace(cluster_id=2)):
            database.probe_net.side_effect = (root, root, probe)
            with (self.subTest(probe=probe), patch.dict(sys.modules, {'pya': pya}),
                  patch('generators.pex.extract.technology', return_value={'grid_nm': 1, 'dbu_nm': .5}),
                  self.assertRaisesRegex(ValueError, 'BL0: access is not connected to its physical net')):
                loads.native_loads(request, 'core.lvsdb')
        database.shapes_of_net.assert_not_called()

    def test_disconnected_far_wordline_tap_is_rejected(self):
        points = {'WL7': (), 'Xsite73_Mqbaccess_G': ()}
        network = dict(ports={'WL7': 0, 'Xsite73_Mqbaccess_G': 1}, edges=[(0, 1, 20.)],
                       caps_ff=[(1, 1.)])
        check.check_rc_connectivity('WL7', points, network)
        self.assertEqual(check.wl_tap_control(points, network, 7, 3),
                         'WL7: disconnected RC port Xsite73_Mqbaccess_G')

    def test_resistance_and_capacitance_qualification_reject_changes(self):
        wire = dict(ports={'start':0,'end':2},edges=[(0,1,20.),(1,2,30.)],
                    caps_ff=[(0,1.),(1,2.),(2,1.)],two_port={'far':50.})
        model = {'WL3':wire}
        cases = {'WL3':[('far','start','end')]}
        row = check.qualify(model,model,cases)['far']
        self.assertAlmostEqual(row['moment_ps'],.09)
        self.assertAlmostEqual(check.qualify_lumped(model,cases)['far']['wire_moment_ps'], .09)
        slow = deepcopy(model)
        slow['WL3']['caps_ff'] = [(2, 50.)]
        with self.assertRaisesRegex(AssertionError, 'omitted wire delay'):
            check.qualify_lumped(slow,cases)
        changed = deepcopy(model)
        changed['WL3']['edges'][0] = (0,1,30.)
        with self.assertRaisesRegex(AssertionError, 'two-port'):
            check.qualify(changed,model,cases)
        changed = deepcopy(model)
        changed['WL3']['caps_ff'][1] = (1,3.)
        with self.assertRaisesRegex(AssertionError, 'wire moment'):
            check.qualify(changed,model,cases)

    def test_lumped_two_port_resistance_band(self):
        wire = dict(ports={'start': 0, 'end': 1}, edges=[(0, 1, 100.9)],
                    caps_ff=[(1, 1.)], two_port={'far': 100.})
        model = {'WL3': wire}
        cases = {'WL3': [('far', 'start', 'end')]}
        self.assertAlmostEqual(check.qualify_lumped(model, cases)['far']['ohm'], 100.9)
        wire['edges'][0] = (0, 1, 101.1)
        with self.assertRaisesRegex(AssertionError, 'far local resistance'):
            check.qualify_lumped(model, cases)

    def test_routed_resistance_and_moment_bands(self):
        refined = {'WL3': dict(ports={'start': 0, 'end': 1}, edges=[(0, 1, 100.)],
                               caps_ff=[(1, 10.)], two_port={'far': 100.})}
        paths = {'WL3': [('far', 'start', 'end')]}
        nominal = deepcopy(refined)
        wire = nominal['WL3']
        for resistance in (98.9, 99.1, 100.9, 101.1):
            with self.subTest(resistance=resistance):
                wire['edges'] = [(0, 1, resistance)]
                if resistance in (99.1, 100.9):
                    row = check.qualify(nominal, refined, paths)['far']
                    self.assertAlmostEqual(row['ohm'], resistance)
                else:
                    with self.assertRaisesRegex(AssertionError, 'far: multiport'):
                        check.qualify(nominal, refined, paths)
        wire['edges'] = refined['WL3']['edges']
        for capacitance in (9.49, 9.51, 10.49, 10.51):
            with self.subTest(capacitance=capacitance):
                wire['caps_ff'] = [(1, capacitance)]
                if capacitance in (9.51, 10.49):
                    row = check.qualify(nominal, refined, paths)['far']
                    self.assertAlmostEqual(row['moment_ps'], capacitance*.1)
                else:
                    with self.assertRaisesRegex(AssertionError, 'far: wire moment'):
                        check.qualify(nominal, refined, paths)

    def test_strip_integration_rejects_twenty_percent_excess(self):
        networks = {'WL3': dict(caps_ff=[(0, 2.), (1, 3.)])}
        reference = {'WL3': 5.}
        self.assertEqual(check.qualify_capacitances(networks, reference),
                         {'WL3': dict(net_cap_ff=5., strip_reference_ff=5.)})
        networks['WL3']['caps_ff'] = [(node, 1.2*ff) for node, ff in networks['WL3']['caps_ff']]
        with self.assertRaisesRegex(AssertionError, 'WL3: nominal 6 vs strip-integrated 5 fF'):
            check.qualify_capacitances(networks, reference)

    def test_strip_integration_checks_the_lower_band_edge(self):
        caps = [(0, 2.), (1, 3.)]
        reference = {'WL3': 5.}
        networks = {'WL3': dict(caps_ff=[(node, .851*ff) for node, ff in caps])}
        report = check.qualify_capacitances(networks, reference)
        self.assertEqual(report['WL3']['strip_reference_ff'], 5.)
        self.assertAlmostEqual(report['WL3']['net_cap_ff'], 4.255)
        for scale, total in ((.849, '4.245'), (.8, '4')):
            with self.subTest(scale=scale):
                networks['WL3']['caps_ff'] = [(node, scale*ff) for node, ff in caps]
                with self.assertRaisesRegex(AssertionError, rf'WL3: nominal {total} vs strip-integrated 5 fF'):
                    check.qualify_capacitances(networks, reference)

    def test_run_refuses_the_capacitance_deficit_before_loading(self):
        core = Mock(tech=SimpleNamespace(layers={'active': {'gds_layer': 1}}))
        core.array.site.height = 400
        circuit = Mock(points={'WL3': {'start': (0, 0), 'end': (0, 1)}})
        circuit.loaded.side_effect = AssertionError('Unexpected netlist loading')
        paths = {'WL3': [('far', 'start', 'end')]}
        nominal = {'WL3': dict(caps_ff=[(0, 1.6), (1, 2.4)])}
        with (TemporaryDirectory() as tmp, klayout_stub(),
              patch.object(loads, 'Circuit', return_value=circuit),
              patch.object(loads, 'cap_coefficients', return_value={}),
              patch.multiple(check, Core=Mock(return_value=core),
                             physical=Mock(return_value=(None, {}, {})),
                             reference_paths=Mock(return_value=paths),
                             extract_loads=Mock(side_effect=(nominal, {})),
                             drawn_active=Mock(),
                             lumped_reference=Mock(return_value=({}, {})),
                             qualify=Mock(return_value={'far': {}}),
                             qualify_lumped=Mock(return_value={}),
                             reference_capacitances=Mock(return_value={'WL3': 5.}))):
            with self.assertRaisesRegex(AssertionError, 'WL3: nominal 4 vs strip-integrated 5 fF'):
                check.run(Path(tmp))
        circuit.loaded.assert_not_called()


class PhysicalJudgements(unittest.TestCase):
    # Two nMOS cards on one bitline and separate drains, with 0.5 nm DBUs.
    JUNCTION_CDL = '\n'.join(f'MXsite0{b}_Mqaccess Q0{b} WL0 BL0 VSS nfet_core W=90n L=50n '
                             'NF=1 M=1 AS=2e-14 AD=3e-14 PS=600e-9 PD=800e-9' for b in range(2))

    def test_drc_and_lvs_require_the_verdict_and_cause(self):
        def physical(work, drc_code=0, verdicts=(0, 1, 1), bridge='WL0,WL1', landing=2):
            core = Mock(contract=SimpleNamespace(terminals=['CS'], data={'master': 'core'}),
                        contacts={('Xsample_CS', 'D'): ('CS', 'metal1', (0, 0))})
            database = Mock()
            top = database.netlist.return_value.top_circuit.return_value
            top.each_net.return_value = [SimpleNamespace(name=bridge)]
            top.net_by_name.return_value = SimpleNamespace(cluster_id=1)
            database.probe_net.return_value = SimpleNamespace(cluster_id=landing)
            with (klayout_stub(LayoutVsSchematic=lambda: database),
                  patch.multiple(check, executable=Mock(), render=Mock(return_value='CDL'),
                                 _check_cdl=Mock(), read_layout=Mock(), load_tech=Mock(),
                                 _accesses=Mock(return_value={'CS': {}})),
                  patch.object(check.drc, 'run', return_value=drc_code),
                  patch.object(check.drc, 'report_counts', return_value=({'density': 3}, {'density'})),
                  patch.object(check.lvs, 'run_mixed', side_effect=verdicts)):
                return check.physical(core, work)

        with TemporaryDirectory() as tmp:
            work = Path(tmp)
            _, density, controls = physical(work)
            self.assertEqual(density, {'density': 3})
            self.assertEqual(controls, {'crossed_wordline': 'LVS', 'removed_via': 'LVS'})
            cases = [({'drc_code': 1}, 'Core DRC violations'),
                     ({'verdicts': (1, 1, 1)}, 'differs from independent transistor intent'),
                     ({'verdicts': (0, 0, 1)}, 'crossed_wordline: expected LVS mismatch'),
                     ({'verdicts': (0, 1, 0)}, 'removed_via: expected LVS mismatch'),
                     ({'bridge': 'WL1,WL2'}, 'Missing WL0/WL1 bridge'),
                     ({'landing': 1}, 'Missing open on CS')]
            for arguments, error in cases:
                with self.subTest(error=error), self.assertRaisesRegex(AssertionError, error):
                    physical(work, **arguments)

    def test_junction_area_perimeter_and_net_attribution(self):
        cdl = self.JUNCTION_CDL
        measured = {'BL0': [160000, 2400], 'Q00': [120000, 1600], 'Q01': [120000, 1600]}
        nets = [SimpleNamespace(name=name, cluster_id=i) for i, name in enumerate(measured)]
        circuit = SimpleNamespace(points={n.name: {n.name: ('metal1', n.cluster_id, 0)} for n in nets},
                                  cards=cdl.splitlines())
        database = Mock()
        top = database.netlist.return_value.top_circuit.return_value
        top.each_net.return_value = nets
        devices = [Mock(parameter=Mock(return_value=1)) for _ in circuit.cards]
        top.each_device.return_value = devices
        database.layer_by_name.side_effect = lambda layer: MagicMock() if layer == 'ptap' else layer
        database.probe_net.side_effect = lambda layer, point: nets[point[0]]

        def diffusion(net, _material):
            def in_well(well):
                area, perimeter = measured[net.name] if well == 'pwell' else (0, 0)
                merged = SimpleNamespace(area=lambda: area, perimeter=lambda: perimeter)
                return SimpleNamespace(merged=lambda: merged)

            region = MagicMock()
            region.__sub__.return_value.__and__.side_effect = in_well
            return region

        database.shapes_of_net.side_effect = diffusion
        with klayout_stub():
            self.assertEqual(check.check_junctions(database, circuit, cdl),
                             {n: {'n': values, 'p': [0, 0]} for n, values in measured.items()})
            controls = check.junction_controls(database, circuit, cdl)
            self.assertEqual(set(controls), {'junction_source_area', 'junction_access_drain'})
            self.assertTrue(controls['junction_source_area'].startswith('BL0 n:'))
            self.assertTrue(controls['junction_access_drain'].startswith('Q00 n:'))
            devices[0].parameter.return_value = 2
            with self.assertRaisesRegex(AssertionError, 'Extracted MOS count including parallel devices'):
                check.check_junctions(database, circuit, cdl)
            devices[0].parameter.return_value = 1
            damaged = cdl.replace('PS=600e-9', 'PS=601e-9', 1)
            with self.assertRaisesRegex(AssertionError, 'BL0 n: extracted junction area/perimeter'):
                check.check_junctions(database, circuit, damaged)

            # The extracted nets and port map agree, but the CDL still uses Q01.
            del circuit.points['Q01']
            top.each_net.return_value = nets[:2]
            with self.assertRaisesRegex(AssertionError, 'Missing junction nets: .*Q01'):
                check.check_junctions(database, circuit, cdl)

    def test_junction_controls_require_a_refusal_on_the_perturbed_net(self):
        source = AssertionError('BL0 n: extracted junction area/perimeter')
        drain = AssertionError('Q00 n: extracted junction area/perimeter')
        cases = [
            ([drain, drain], 'junction_source_area: unexpected junction refusal: Q00'),
            ([{}, drain], 'junction_source_area: expected a junction mismatch'),
            ([source, source], 'junction_access_drain: unexpected junction refusal: BL0'),
            ([source, {}], 'junction_access_drain: expected a junction mismatch'),
        ]
        for outcomes, reason in cases:
            with (self.subTest(reason=reason),
                  patch.object(check, 'check_junctions', side_effect=outcomes),
                  self.assertRaisesRegex(AssertionError, reason)):
                check.junction_controls(Mock(), Mock(), self.JUNCTION_CDL)

    def test_all_deliberate_faults_are_required(self):
        controls = {'crossed_wordline', 'removed_via', 'ignored_cs',
                    'junction_source_area', 'junction_access_drain', 'swapped_gate', 'swapped_body'}
        self.assertEqual(check.control_errors(controls), [])
        for missing in sorted(controls):
            with self.subTest(missing=missing):
                self.assertEqual(check.control_errors(controls-{missing}),
                                 ['Incomplete deliberate fault coverage'])

    def test_device_binding_controls_change_one_terminal_at_a_time(self):
        nets = ['Q00', 'WL0', 'BL0', 'VSS']
        circuit = SimpleNamespace(cards=[('Xsite00_Mqaccess', nets, [], 'nfet_core', [])])
        attempts = []

        def refuse(database, changed):
            attempts.append(changed.cards[0][1])
            raise AssertionError('MOS terminal bindings differ: native and written signatures')

        with patch.object(check, 'check_device_bindings', side_effect=refuse):
            self.assertEqual(set(check.device_binding_controls(Mock(), circuit)),
                             {'swapped_gate', 'swapped_body'})
        self.assertEqual(attempts, [['Q00', 'WL1', 'BL0', 'VSS'], ['Q00', 'WL0', 'BL0', 'VDD']])
        self.assertEqual(circuit.cards[0][1], ['Q00', 'WL0', 'BL0', 'VSS'])
        with (patch.object(check, 'check_device_bindings'),
              self.assertRaisesRegex(AssertionError, 'swapped_gate: expected a MOS terminal mismatch')):
            check.device_binding_controls(Mock(), circuit)


class CycleTrace(unittest.TestCase):
    def test_extended_history_writes_and_reads_every_lane_and_address(self):
        for master in member_names():
            contract = resolve_member(master)
            words, bits = contract.data['words'], contract.data['bits_per_word']
            with self.subTest(master=master):
                accesses = bench.operations(words, bits, extended=True)
                state, results = {}, []
                output = None
                for access in accesses:
                    if access.mode == 'write':
                        state[access.address] = access.data
                    if access.mode == 'read':
                        output = state[access.address]
                    values = [output >> b & 1 for b in reversed(range(bits))] if output is not None else []
                    results.append(dict(mode=access.mode, writing=access.writing, address=access.address,
                                        data=access.data, measured_dout=values))
                bench.coverage(results, words, bits, extended=True)
                mask = (1 << bits)-1
                initial = {r.address: r.data for r in accesses[:2*words] if r.mode == 'write'}
                self.assertEqual([initial[a] ^ initial[a^1] for a in range(words)], [mask]*words)
                self.assertEqual([initial[a] ^ initial[a^(words//2)] for a in range(words)], [mask]*words)
                if words == 8:
                    for address in (3, 4, 7):
                        preceding = [a for a, b in zip(results, results[1:])
                                     if a['mode'] == 'idle' and a['address'] == 0 and
                                     b['mode'] == 'read' and b['address'] == address]
                        self.assertEqual(len(preceding), 2)
                    for a, b in zip(results, results[1:]):
                        if a['mode'] == 'idle' and a['address'] == 0 and b['address'] == 4:
                            a['address'] = 4
                    with self.assertRaisesRegex(AssertionError, 'Missing idle-to-bank reads'):
                        bench.coverage(results, words, bits, extended=True)

    def test_stimulus_covers_complementary_words_immediate_reads_and_idle(self):
        rows = bench.operations()
        pairs = [(op.address,op.data) for op in rows if op.mode == 'write']
        self.assertEqual(len(pairs),8)
        for r in range(4):
            first,second = [v for address,v in pairs if address == r]
            self.assertEqual(first^second,3)
        for i,op in enumerate(rows):
            if op.mode == 'write':
                self.assertEqual((rows[i+1].mode,rows[i+1].address),('read',op.address))
        self.assertEqual({op.writing for op in rows if not op.selected},{False,True})
        self.assertEqual(set(bench.CORNERS_VT),{'tt','ss','ff','fs','sf'})
        self.assertEqual(bench.CORNERS_VT['ss'],(.9,125))
        self.assertEqual(bench.CORNERS_VT['ff'],(1.1,-40))
        self.assertEqual(bench.PERIOD_PS,800)

    def test_ignored_cs_changes_the_disabled_write_source(self):
        rows = [bench.Access(False, True, 2, 3)]
        disabled = bench.sources(rows, 1.)[1]
        ignored = bench.sources(rows, 1., ignore_cs=True)[1]
        self.assertEqual(disabled, 'Vcs cs 0 PWL(0p 0)')
        self.assertEqual(ignored, 'Vcs cs 0 PWL(0p 0 20p 0 30p 1 245p 1 255p 0)')

    def test_slow_clock_changes_only_the_edge_slew(self):
        rows = bench.operations(8, 4)
        fast, *inputs = bench.sources(rows, 1., words=8, bits=4)
        slow, *slow_inputs = bench.sources(rows, 1., words=8, bits=4, clock_slew_ps=160)
        self.assertEqual(inputs, slow_inputs)
        self.assertTrue(fast.startswith('Vclk clk 0 PWL(0p 0 145p 0 155p 1 545p 1 555p 0 '))
        fields = slow.removeprefix('Vclk clk 0 PWL(').removesuffix(')').split()
        axis = [float(at.removesuffix('p')) for at in fields[::2]]
        volts = [float(v) for v in fields[1::2]]
        for rising, center in ((True, bench.RISE), (False, bench.FALL)):
            start = bench.edge_time(axis, volts, .2 if rising else .8, rising)
            end = bench.edge_time(axis, volts, .8 if rising else .2, rising)
            self.assertAlmostEqual(end - start, 160)
            self.assertAlmostEqual((start + end) / 2, center)

    def test_slow_bank_corner_failure_reaches_core_verdict(self):
        contract = resolve_member('ZPDK45_SRAM_8X2')

        def judge(tag, volts, rows, vdd, words, bits, **kwargs):
            if tag in ('disabled-cs', 'ignored-cs'):
                errors = ['unselected WL2 high', 'write driver active during idle'] if tag == 'ignored-cs' else []
                return [dict(errors=errors)]
            errors = ['bit 0 signed differential at _sense'] if tag == 'sf-clk160' else []
            return [dict(cycle=1, mode='read', errors=errors, minimum_delta_v=.1,
                         selected_min_q_separation_v=.9, phase=[dict(sense_margin_ps=20)])]

        def simulate(work, contract, aliases, corner, rows, *, tag=None, **options):
            return tag or corner, {}

        with (TemporaryDirectory() as tmp, patch.object(bench, 'simulate', side_effect=simulate) as sim,
              patch.object(bench, 'judge', side_effect=judge), patch.object(bench, 'replay_samples'),
              patch.object(bench, 'coverage')):
            work = Path(tmp)
            corners, _, errors = bench.traces(work, contract, {}, extended=True)
            self.assertEqual(set(corners), set(bench.CORNERS_VT))
            self.assertEqual({call.args[3] for call in sim.call_args_list
                              if call.kwargs.get('clock_slew_ps') == 160}, {'ss', 'sf'})
            self.assertEqual(errors, ['sf-clk160 cycle 1 read: bit 0 signed differential at _sense'])
            slow = json.loads((work/'slow-clock-summary.json').read_text())
            self.assertEqual(slow['ss']['failed_cycles'], 0)
            self.assertEqual(slow['sf']['failed_cycles'], 1)

    def test_measured_public_inputs_must_match_the_intended_edge(self):
        row = dict(cycle=0, selected=True, writing=False, address=2, data=1,
                   errors=[], dout_v=[1., 0.])
        volts = {n:[v, v] for n,v in dict(cs=0., we=0., a1=1., a0=0.,
                                           d1=0., d0=1., clk=0.).items()}
        bench.replay_samples([row], [0., 800.], volts, 1., layout.load_contract())
        self.assertEqual(row['sampled_inputs'], [0,0,1,0,0,1])
        self.assertEqual(row['measured_dout'], [1,0])
        self.assertEqual(row['errors'], ['Public input levels at the sampling edge',
                                         'Missing public clock sampling edge'])

    def test_coverage_requires_polarities_both_idle_modes_and_immediate_pairs(self):
        rows = []
        state = {}
        for access in bench.operations():
            if access.mode == 'write':
                state[access.address] = access.data
            value = state[access.address]
            rows.append(dict(mode=access.mode, writing=access.writing, address=access.address,
                             data=access.data, measured_dout=[value>>1,value&1]))
        bench.coverage(rows)
        changed = deepcopy(rows)
        for r in changed:
            if r['mode']=='read' and r['address']==3:
                r['measured_dout'][0] = 0
        with self.assertRaisesRegex(AssertionError, 'row 3 bit 1'):
            bench.coverage(changed)
        without_idle_write = [r for r in rows if not (r['mode'] == 'idle' and r['writing'])]
        with self.assertRaisesRegex(AssertionError, 'Missing idle mode'):
            bench.coverage(without_idle_write)
        idle_read = next(r for r in rows if r['mode'] == 'idle' and not r['writing'])
        with self.assertRaisesRegex(AssertionError, 'Missing immediate addressed readbacks'):
            bench.coverage(rows[:1] + [idle_read] + rows[1:])

    def test_traces_require_a_clean_disabled_case_and_both_ignored_cs_failures(self):
        contract = layout.load_contract()
        wl_high = 'unselected WL2 high'
        driver_on = 'write driver active during idle'
        witness = [wl_high, driver_on]
        refusal = 'CS control did not distinguish a disabled edge from an active wordline and driver'
        cases = [('both witnesses', [], witness, [], {'ignored_cs': witness}, []),
                 ('disabled write active', [wl_high], witness, [], {}, [refusal]),
                 ('no WL witness', [], [driver_on], [], {}, [refusal]),
                 ('no driver witness', [], [wl_high], [], {}, [refusal]),
                 ('corner read failed', [], witness, ['DOUT[1] settled'],
                  {'ignored_cs': witness}, ['ss cycle 1 read: DOUT[1] settled'])]

        def simulate(work, contract, aliases, corner, rows, ignore_cs=False, tag=None):
            if tag is not None:
                self.assertEqual(corner, 'tt')
                self.assertEqual(rows, [bench.Access(False, True, 2, 3)])
                self.assertEqual(ignore_cs, tag == 'ignored-cs')
            return tag or corner, {}

        with TemporaryDirectory() as tmp:
            for name, disabled, ignored, corner_errors, controls, errors in cases:
                def judge(tag, volts, rows, vdd):
                    if tag in idle:
                        return [dict(errors=idle[tag])]
                    return [dict(cycle=1, mode='read', errors=corner_errors if tag == 'ss' else [],
                                 minimum_delta_v=.1, selected_min_q_separation_v=.9)]

                idle = {'disabled-cs': disabled, 'ignored-cs': ignored}
                with (self.subTest(name=name), patch.dict(os.environ, ZPDK45_JOBS='5'),
                      patch.object(bench, 'simulate', side_effect=simulate),
                      patch.object(bench, 'judge', side_effect=judge), patch.object(bench, 'replay_samples'),
                      patch.object(bench, 'coverage') as coverage):
                    summary, found, failures = bench.traces(Path(tmp), contract, {})
                    self.assertEqual(found, controls)
                    self.assertEqual(failures, errors)
                    self.assertEqual(summary['ss']['failed_cycles'], bool(corner_errors))
                    self.assertEqual(coverage.call_count, 5-bool(corner_errors))

    def test_parallel_traces_preserve_artifacts_and_pin_child_threads(self):
        contract = layout.load_contract()
        corners = tuple(bench.CORNERS_VT)
        cases = (*corners, 'disabled-cs', 'ignored-cs')

        def run_traces(work, budget):
            work.mkdir()
            started = Barrier(5, timeout=5)

            def native(argv, log, *, env, **kwargs):
                if budget == '5' and log.stem in corners:
                    started.wait()
                self.assertEqual(env['OMP_NUM_THREADS'], '1')
                self.assertEqual(env['OMP_THREAD_LIMIT'], '1')
                self.assertEqual(env['QT_QPA_PLATFORM'], 'offscreen')
                self.assertEqual(os.environ['OMP_NUM_THREADS'], '9')
                self.assertEqual(os.environ['OMP_THREAD_LIMIT'], '7')
                self.assertEqual(argv[-1], log.with_suffix('.cir').name)
                return SimpleNamespace(returncode=0, stdout='', stderr='')

            def samples(path, axis, vectors, first, last):
                return [first, last], {vector: [path.stem] for vector in vectors}

            def judge(axis, volts, rows, vdd):
                case, = volts['y0']
                if case == 'disabled-cs':
                    return [dict(errors=[])]
                if case == 'ignored-cs':
                    return [dict(errors=['unselected WL2 high'])]
                errors = [f'{case} sample'] if case in ('tt', 'ff') else []
                return [dict(cycle=1, mode='read', errors=errors, minimum_delta_v=.1,
                             selected_min_q_separation_v=.9)]

            with (patch.dict(os.environ, ZPDK45_JOBS=budget, OMP_NUM_THREADS='9', OMP_THREAD_LIMIT='7'),
                  patch('checks.mixed.execution.timed_run', side_effect=native) as invoke,
                  patch.object(bench, 'probes', return_value={'y0': 'v(y0)'}),
                  patch.object(bench, 'load_samples', side_effect=samples),
                  patch.object(bench, 'judge', side_effect=judge),
                  patch.object(bench, 'replay_samples'), patch.object(bench, 'coverage')):
                result = check.traces_with_digests(work, contract, {})
                self.assertCountEqual([call.args[1].stem for call in invoke.call_args_list], cases)
                return result

        root = Path(self.enterContext(TemporaryDirectory()))
        serial, parallel = root/'serial', root/'parallel'
        reference = run_traces(serial, '1')
        summary, controls, errors, digests = actual = run_traces(parallel, '5')
        self.assertEqual(json.dumps(actual), json.dumps(reference))
        self.assertEqual(tuple(summary), corners)
        self.assertEqual(controls, {})
        self.assertEqual(errors, ['tt cycle 1 read: tt sample', 'ff cycle 1 read: ff sample',
                                  'CS control did not distinguish a disabled edge from an active wordline and driver'])
        self.assertEqual(tuple(digests), ('stimulus.json', *(f'{corner}-trace.json' for corner in corners)))
        for name, digest in digests.items():
            self.assertEqual(digest, sha256((parallel/name).read_bytes()).hexdigest())
        for path in parallel.glob('*.json'):
            self.assertEqual(path.read_bytes(), (serial/path.name).read_bytes(), path.name)

    @staticmethod
    def fixture(words=4):
        rows = [bench.Access(True,True,0,2),bench.Access(True,False,0,0),
                bench.Access(False,False,1,3),bench.Access(False,True,0,1)]
        period = bench.PERIOD_PS
        axis = list(range(len(rows)*period+bench.RISE+1))
        volts = {}

        def draw(net, fn):
            volts[net] = [fn(t//period, t%period) for t in axis]

        for r in range(words):
            for b in range(2):
                value = int(b == 1)
                for side in ('q','qb'):
                    draw(f'wl{r}{b}{side}',lambda i,t: int(r == 0 and i<2 and 230<=t<590))
                draw(f'Q{r}{b}',lambda i,t:value)
                draw(f'QB{r}{b}',lambda i,t:1-value)
                for line in ('bl','blb'):
                    draw(f'{line}{r}{b}',lambda i,t:1 if i!=1 or t<250 else
                         (value if line=='bl' else 1-value))
        for b in range(2):
            value = int(b == 1)
            for line in ('bl','blb'):
                draw(f'{line}_sense{b}',lambda i,t:1 if i!=1 or t<250 else
                     (value if line=='bl' else 1-value))
                draw(f'pre{b}_{line}',lambda i,t:int(i<2 and 165<=t<610))
                draw(f'drive{b}_{line}',lambda i,t:int(i==0 and 200<=t<595 and
                     (line=='bl')!=bool(value)))
            draw(f'sense{b}',lambda i,t:int(i==1 and 350<=t<570))
            draw(f'out{b}',lambda i,t:value)
            draw(f'outb{b}',lambda i,t:1-value)
            draw(f'y{b}',lambda i,t:value)
        return rows, axis, volts

    def test_slow_falling_edge_tail_belongs_to_its_write_cycle(self):
        rows, axis, volts = self.fixture()
        for bit in range(2):
            for branch in ('q', 'qb'):
                volts[f'wl0{bit}{branch}'][590:810] = [1]*220
            for line in ('bl', 'blb'):
                volts[f'pre{bit}_{line}'][610:910] = [1]*300
            line = 'blb' if bit else 'bl'
            volts[f'drive{bit}_{line}'][595:810] = [1]*215
        fast = bench.judge(axis, volts, rows, 1.)
        self.assertIn('write driver active during read', fast[1]['errors'])
        slow = bench.judge(axis, volts, rows, 1., clock_slew_ps=160)
        self.assertEqual([row['errors'] for row in slow], [[]]*4)
        volts['drive0_bl'][940:942] = [1, 1]
        slow = bench.judge(axis, volts, rows, 1., clock_slew_ps=160)
        self.assertIn('write driver active during read', slow[1]['errors'])

    def test_slow_dout_observation_respects_the_qualified_settling_time(self):
        rows, axis, volts = self.fixture()
        volts['y0'][800:1630] = [1]*830
        fast = bench.judge(axis, volts, rows, 1.)
        self.assertIn('DOUT[0] settled', fast[1]['errors'])
        slow = bench.judge(axis, volts, rows, 1., clock_slew_ps=160)
        self.assertEqual([row['errors'] for row in slow], [[]]*4)
        volts['y0'][1630:1651] = [1]*21
        slow = bench.judge(axis, volts, rows, 1., clock_slew_ps=160)
        self.assertIn('DOUT[0] settled', slow[1]['errors'])

    def test_banked_sense_lead_measures_the_signed_crossing(self):
        rows, axis, volts = self.fixture(words=8)
        good = bench.judge(axis, volts, rows, 1., 8, 2)[1]
        self.assertEqual(good['errors'], [])
        for lane in good['phase']:
            self.assertAlmostEqual(lane['sense_margin_ps'], 100.15)
        volts['sense0'][1049:1150] = [1]*101
        early = bench.judge(axis, volts, rows, 1., 8, 2)[1]
        self.assertAlmostEqual(early['phase'][0]['sense_margin_ps'], -.85)
        self.assertIn('bit 0 sense precedes 50 mV crossing', early['errors'])

    def test_legacy_trace_keeps_its_shape_with_extended_diagnostics_available(self):
        rows, axis, volts = self.fixture()
        legacy = bench.judge(axis, volts, rows, 1.)
        extended = bench.judge(axis, volts, rows, 1., extended=True)
        for trace in legacy, extended:
            self.assertEqual([row['errors'] for row in trace], [[]]*4)
        self.assertEqual(set(legacy[1]['phase'][0]), {'bit', 'wl_on_ps', 'wl_off_ps', 'sense_on_ps'})
        self.assertNotIn('idle_peak_v', legacy[2])
        self.assertTrue(extended[1]['phase'][0]['differential'])
        self.assertTrue(extended[2]['idle_peak_v'])

    def test_trace_refuses_each_phase_and_data_fault(self):
        rows,axis,volts = self.fixture()
        actual = bench.judge(axis,volts,rows,1.)
        self.assertEqual([r['errors'] for r in actual],[[]]*4)
        # Each fault changes two adjacent samples. The read's differential
        # observations are at 1129.2 and 1149.2 ps, and its latch at 1339.5 ps.
        cases = [('wl00qb', 800, 1, 0, 'WL0 missing selection or release'),
                 ('wl00qb', 144, 1, 0, 'WL0 missing selection or release'),
                 ('Q00', 800, .5, 0, 'Q00 readback'),
                 ('pre0_bl', 145, 1, 0, 'precharge did not recover'),
                 ('pre0_bl', 945, 1, 0, 'precharge did not recover'),
                 ('pre0_bl', 199, 0, 0, 'precharge overlaps write drive'),
                 ('drive0_bl', 409, 0, 0, 'incorrect write drive bit 0'),
                 ('drive0_blb', 409, 1, 0, 'incorrect write drive bit 0'),
                 ('sense0', 400, 1, 0, 'sense during write'),
                 ('pre0_bl', 1100, 0, 1, 'precharge overlaps wordline'),
                 ('blb_sense0', 1029, .9, 1, 'bitlines not precharged before read'),
                 ('sense0', 1010, 1, 1, 'sense outside selected WL'),
                 ('drive0_bl', 1200, 1, 1, 'write driver active during read'),
                 ('Q00', 1200, 1, 1, 'read upset Q00'),
                 ('sense0', 1339, .5, 1, 'sense enable low at latch observation'),
                 ('out1', 1339, 0, 1, 'sense output 1'),
                 ('y0', 1660, 1, 1, 'DOUT[0] settled'),
                 ('wl10q', 1850, 1, 2, 'unselected WL1 high'),
                 ('drive0_bl', 1900, 1, 2, 'write driver active during idle'),
                 ('sense0', 1900, 1, 2, 'sense during idle'),
                 ('y0', 1900, 1, 2, 'DOUT[0] hold'),
                 ('Q01', 2100, 0, 2, 'unselected Q01 disturbed')]
        cases.extend((f'blb{tap}0', time, 0, 1, f'bit 0 signed differential at {tap}')
                     for tap in ('_sense', '0', '3') for time in (1129, 1149))
        for node,time,level,cycle,reason in cases:
            with self.subTest(node=node,time=time):
                previous = volts[node][time:time+2]
                volts[node][time:time+2] = [level,level]
                errors = bench.judge(axis,volts,rows,1.)[cycle]['errors']
                volts[node][time:time+2] = previous
                self.assertIn(reason, errors)

    def test_trace_requires_precharge_level_wordline_high_and_sense_before_release(self):
        cases = [
            ([('bl_sense0', 1029, 1031, .79), ('blb_sense0', 1029, 1031, .79)],
             1, ['bitlines not precharged before read']),
            ([('wl00qb', 230, 590, .79)], 0, ['WL0 missing selection or release']),
            # Sense and WL cross 0.2 V at the same time. The differential
            # observation is valid there, but sense must start before release.
            ([('sense0', 1150, 1370, 0), ('sense0', 1390, 1391, .2),
              ('sense0', 1391, 1410, 1), ('wl00q', 1390, 1391, .2)],
             1, ['sense outside selected WL', 'sense enable low at latch observation']),
        ]
        for edits, cycle, errors in cases:
            with self.subTest(errors=errors):
                rows, axis, volts = self.fixture()
                for node, start, stop, level in edits:
                    volts[node][start:stop] = [level]*(stop-start)
                self.assertEqual(bench.judge(axis, volts, rows, 1.)[cycle]['errors'], errors)
