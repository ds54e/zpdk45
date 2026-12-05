# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.digital.routed_spef.reader import read_spef
from checks.digital.sram_ctrl import routed_spef as check
from generators.digital.rcx import geometry, routed, spef
from generators.klayout.generate import output_rules
from tools import zpdk45_drc, zpdk45_lvs


class PhysicalHandoffTests(unittest.TestCase):
    def setUp(self):
        work = Path(self.enterContext(TemporaryDirectory()))
        self.source = work / 'physical'
        self.route = self.source / 'route'
        self.route.mkdir(parents=True)
        self.kit = self.source / 'pdk'
        self.pdk = work / 'pdk'
        self.out = work / 'check'
        self.clock_driver = work / 'clock-driver'
        zpdk45_drc.deck(self.pdk)
        zpdk45_lvs.deck(self.pdk)

        # Preserve the paths recorded by the producing flow after relocating the run.
        original = work / 'original' / 'physical'
        original_route = original / 'route'
        original_kit = original / 'pdk'
        checkout = work / 'checkout'
        example = checkout / 'examples' / 'digital' / 'sram_ctrl'
        example.mkdir(parents=True)
        self.rtl = example / 'controller.v'
        self.sdc = example / 'sram_ctrl.sdc'
        self.rtl.write_text('module sram_ctrl_logic; endmodule\n')
        self.sdc.write_text('create_clock -name clk -period 2 [get_ports clk]\n')
        self.enterContext(patch.object(check, 'ROOT', checkout))
        self.enterContext(patch.multiple(check.physical.functional, CONTROLLER=self.rtl, SDC=self.sdc))
        openroad = work / 'openroad'
        openroad.write_text('pinned OpenROAD fixture')
        self.enterContext(patch.object(routed.manifest, 'executable', return_value=str(openroad)))

        contract = check.physical.resolve_member(check.physical.MASTER)
        generated = self.source / 'top.v'
        generated.write_text(check.physical.render_top(contract, clock_driver=check.physical.DRIVER))
        original_checkout = work / 'original' / 'checkout'
        source_inputs = {str(original_checkout / path.relative_to(checkout)): routed.digest(path)
                         for path in (self.rtl, self.sdc)}
        source_inputs[str(original / 'top.v')] = routed.digest(generated)

        plan = dict(instance='sram', master=check.physical.MASTER, driver=check.physical.DRIVER,
                    clock_pin='CLK', driver_instance='sram_clock', driver_net='sram_clk',
                    top_clock='clk', provenance='physical_route_only', pins={'CLK': 'sram_clk'},
                    floorplan='floorplan.tcl', power_grid='power.tcl', tracks='tracks.tcl')
        kit_inputs = {}
        for view in routed.MACRO_VIEWS:
            plan[view] = []
            for master in (plan['master'], plan['driver']):
                name = f'views/{master}.{view}'
                path = self.kit / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(name)
                plan[view].append(name)
                kit_inputs[str(original_kit / name)] = routed.digest(path)
        plan['gds_sha256'] = {master: routed.digest(self.kit / name)
                              for master, name in zip((plan['master'], plan['driver']), plan['gds'], strict=True)}
        declaration = self.source / 'macro-flow.json'
        declaration.write_text(json.dumps(plan))
        job = self.route / 'merge.json'
        job.write_text(json.dumps(dict(pdk=str(original_kit), out=str(original_route),
                                       top=check.physical.TOP, macro_manifest=str(original / declaration.name))))
        outputs = {
            'tool-identity': (),
            'synthesis': (),
            'detailed-route': ('routed.odb', 'routed.def', 'routed.v'),
            'routed-readback': ('inventory.tsv', 'terminal-boxes.tsv', 'placements.tsv'),
            'merge': ('merged.gds', 'routed.cdl', 'intended.cdl', 'pin-map.json'),
            'route-geometry': ('geometry.tsv',),
        }
        port_names = ['VDD', 'VSS', 'clk']
        inventory = (f'CELL\tsram\t{contract.data["master"]}\n'
                     'PIN\tsram\tCLK\tsram_clk\nUNITS\t2000\nNETS\t4\nUNWIRED\t0\n'
                     + ''.join(f'PORT\t{name}\tmetal1\t0\t0\t10\t10\n' for name in port_names))
        intended = f'''.subckt {check.physical.MASTER} VDD VSS CLK
M1 VDD CLK VSS VSS nfet_core L=45n W=90n
.ends {check.physical.MASTER}
.subckt {check.physical.TOP} VDD VSS clk
M1 sram_clk clk VSS VSS nfet_core L=45n W=90n
X1 VDD VSS sram_clk {check.physical.MASTER}
.ends {check.physical.TOP}
'''
        contents = {'intended.cdl': intended, 'inventory.tsv': inventory}
        stages = []
        for stage, names in outputs.items():
            for name in names:
                (self.route / name).write_text(contents.get(name, name))
            stages.append(dict(name=stage, exit_status=0, executable_sha256=routed.digest(openroad),
                               inputs=source_inputs | kit_inputs,
                               outputs={name: routed.digest(self.route / name) for name in names}))
        stages[-2]['inputs'].update({str(original_route / name): routed.digest(self.route / name)
                                     for name in ('merge.json', 'routed.def', *outputs['routed-readback'])})
        stages[-2]['inputs'][str(original / declaration.name)] = routed.digest(declaration)
        (self.route / 'flow.json').write_text(json.dumps(dict(schema_version=1, stages=stages)))

        doc, decks = check.physical.installed_decks(self.pdk)
        self.report = dict(
            status='pass', provenance='physical_route_only', sram=plan['master'], driver=plan['driver'],
            digest={name: routed.digest(self.route / name) for name in check.BINDINGS},
            verification_sources_sha256=decks,
            drc=dict(status=0, categories=len(output_rules(doc)), non_density=0, density=1,
                     markers={'PRJ.DENSITY.1': 1}),
            expanded_lvs=dict(physical_devices={'nfet_core': 2}, reference_devices={'nfet_core': 2},
                              physical_mos_with_multiplicity={'nfet_core': 2},
                              reference_mos_with_multiplicity={'nfet_core': 2},
                              physical_pins=port_names, reference_pins=port_names),
            physical_power_and_access=dict(supply_short=False, supplies=dict.fromkeys(check.SUPPLIES, True),
                                           signals=dict.fromkeys(set(contract.terminals) - check.SUPPLIES, True)))
        self.write_report()

    def write_report(self):
        (self.source / 'result.json').write_text(json.dumps(self.report))

    def reuse(self):
        check.run(self.pdk, self.out, self.clock_driver, physical_dir=self.source)

    def test_accepts_agreeing_physical_and_flow_receipts(self):
        files, *_ = check.bind_physical(self.source, self.pdk)
        self.assertEqual({name: files[name] for name in check.BINDINGS}, self.report['digest'])

    def test_rejects_substituted_artifacts_with_or_without_updated_physical_digest(self):
        for name in sorted(check.BINDINGS):
            with self.subTest(name=name):
                path = self.route / name
                good = path.read_bytes()
                path.write_bytes(good + b'changed')
                with self.assertRaisesRegex(ValueError, 'Physical SRAM controller artifact digest differs'):
                    self.reuse()
                self.report['digest'][name] = routed.digest(path)
                self.write_report()
                with self.assertRaisesRegex(ValueError, f'Routed input digest differs: {name}'):
                    self.reuse()
                path.write_bytes(good)
                self.report['digest'][name] = routed.digest(path)
                self.write_report()

    def test_rejects_intact_handoff_after_current_controller_sources_change(self):
        for path, modified in ((self.rtl, 'module changed; endmodule\n'),
                               (self.sdc, 'create_clock -name clk -period 4 [get_ports clk]\n')):
            with self.subTest(source=path.name):
                good = path.read_text()
                path.write_text(modified)
                with self.assertRaisesRegex(ValueError, f'synthesis input digest differs: {path.name}'):
                    self.reuse()
                path.write_text(good)
        with patch.object(check.physical, 'render_top', return_value='module changed; endmodule\n'):
            with self.assertRaisesRegex(ValueError, r'synthesis input digest differs: top\.v'):
                self.reuse()

    def test_rejects_detailed_route_using_a_different_sdc_from_synthesis(self):
        flow = self.route / 'flow.json'
        receipt = json.loads(flow.read_text())
        stage = next(row for row in receipt['stages'] if row['name'] == 'detailed-route')
        key = next(name for name in stage['inputs'] if Path(name).name == self.sdc.name)
        stage['inputs'][key] = 'a' * 64
        flow.write_text(json.dumps(receipt))
        with self.assertRaisesRegex(ValueError, r'detailed-route input digest differs: sram_ctrl\.sdc'):
            self.reuse()

    def test_rejects_missing_installed_decks_on_reuse(self):
        for name in self.report['verification_sources_sha256']:
            with self.subTest(name=name):
                path = self.pdk / name
                good = path.read_bytes()
                path.unlink()
                with self.assertRaisesRegex(ValueError, f'Missing installed verification source: {name}'):
                    self.reuse()
                path.write_bytes(good)

    def test_rejects_wrong_deck_digest_in_undamaged_kit(self):
        self.report['verification_sources_sha256']['libs.tech/klayout/drc/zpdk45.drc'] = 'a' * 64
        self.write_report()
        with self.assertRaisesRegex(ValueError, 'Installed verification sources differ'):
            self.reuse()

    def test_rejects_zero_drc_categories_in_otherwise_valid_handoff(self):
        self.report['drc']['categories'] = 0
        self.write_report()
        with self.assertRaisesRegex(ValueError, 'DRC category count differs from the selected deck'):
            self.reuse()

    def test_rejects_leaf_lvs_substituted_for_controller_lvs(self):
        controller = self.report['expanded_lvs']
        leaf = dict(physical_devices={'nfet_core': 1}, reference_devices={'nfet_core': 1},
                    physical_mos_with_multiplicity={'nfet_core': 1},
                    reference_mos_with_multiplicity={'nfet_core': 1},
                    physical_pins=['VDD', 'VSS', 'CLK'], reference_pins=['VDD', 'VSS', 'CLK'])
        self.report['expanded_lvs'] = leaf
        self.write_report()
        with self.assertRaisesRegex(ValueError, r'LVS MOS count differs.*\(1/2\)'):
            self.reuse()

        # A matching MOS count still cannot substitute the leaf port list.
        self.report['expanded_lvs'] = controller | {key: leaf[key] for key in ('physical_pins', 'reference_pins')}
        self.write_report()
        with self.assertRaisesRegex(ValueError, 'LVS is missing routed top ports'):
            self.reuse()

    def test_rejects_contradictory_physical_pass_results(self):
        for section, fault, message in (
                ('drc', {'status': 1}, 'DRC did not pass'),
                ('drc', {'non_density': 1}, 'DRC did not pass'),
                ('drc', {'markers': {'GRID.1': 1}}, 'DRC did not pass'),
                ('expanded_lvs', {'reference_mos_with_multiplicity': {'nfet_core': 3}}, 'LVS did not match'),
                ('physical_power_and_access', {'supply_short': True}, 'power or signal connectivity failed'),
                ('physical_power_and_access', {'supplies': {'VDD': True, 'VSS': False}}, 'connectivity failed'),
                ('physical_power_and_access', {'signals': {}}, 'connectivity failed')):
            with self.subTest(section=section, fault=fault):
                good = self.report[section]
                self.report[section] = good | fault
                self.write_report()
                with self.assertRaisesRegex(ValueError, message):
                    self.reuse()
                self.report[section] = good


class SramControllerSpefTests(unittest.TestCase):
    def setUp(self):
        self.route_sha = 'a' * 64
        self.inventory = spef.Inventory('sram_ctrl', {
            'sram_clk': spef.LogicalNet('clock', (
                spef.Terminal(check.DRIVER, 'O', 'CLKBUF_X4'),
                spef.Terminal(check.SINK, 'I', 'ZPDK45_SRAM_8X2'))),
            'data': spef.LogicalNet('signal', (
                spef.Terminal('data', 'I'), spef.Terminal('sram/DIN[0]', 'I', 'ZPDK45_SRAM_8X2'))),
            **{name: spef.LogicalNet('pg', (spef.Terminal(name, 'B'),)) for name in check.SUPPLIES},
        })
        self.terminals = check.terminal_inventory(self.inventory)
        identity = dict(schema=1, top='sram_ctrl', dbu_per_micron=2000, nets={
            name: net.kind for name, net in self.inventory.nets.items()},
            exclusions=dict.fromkeys(check.SUPPLIES, 'power-ground'),
            provenance=dict(kind='extracted', extractor=routed.EXTRACTOR, route=self.route_sha, corner='typ'))
        self.text = '''*SPEF "IEEE 1481-1998"
*DESIGN "sram_ctrl"
*DATE ""
*VENDOR "ZPDK45"
*PROGRAM "ZPDK45"
*VERSION "1"
*DESIGN_FLOW "PIN_CAP NONE"
*DIVIDER /
*DELIMITER :
*BUS_DELIMITER [ ]
*T_UNIT 1 PS
*C_UNIT 1 FF
*R_UNIT 1 OHM
*L_UNIT 1 HENRY
''' + spef.METADATA + json.dumps(identity, sort_keys=True, separators=(',', ':')) + '''
*PORTS
VDD B
VSS B
data I
*D_NET data 1.25
*CONN
*P data I
*I sram:DIN[0] I *D ZPDK45_SRAM_8X2
*CAP
1 data 1
2 sram:DIN[0] sram_clk:1 0.25
*RES
1 data sram:DIN[0] 10
*END

*D_NET sram_clk 2.25
*CONN
*I sram_clock:Y O *D CLKBUF_X4
*I sram:CLK I *D ZPDK45_SRAM_8X2
*CAP
1 sram_clock:Y 2
2 sram_clk:1 sram:DIN[0] 0.25
*RES
1 sram_clock:Y sram_clk:1 10
2 sram_clk:1 sram:CLK 10
*END
'''

    def test_exact_receipt_rejects_wrong_route_even_with_matching_output_digest(self):
        with TemporaryDirectory() as folder:
            directory = Path(folder)
            receipt = dict(schema_version=1, top='sram_ctrl', rc_corner='typ',
                           route_receipt_sha256=self.route_sha,
                           annotations={net: sorted(pins) for net, pins in self.terminals.items()},
                           exclusions=dict.fromkeys(check.SUPPLIES, 'power-ground'))
            check.control_file(directory / 'good', self.text, receipt)
            routed.validate_output(directory / 'good', self.inventory, self.route_sha, 'typ')
            check.control_file(directory / 'wrong', self.text.replace(self.route_sha, 'b' * 64), receipt)
            with self.assertRaisesRegex(ValueError, 'Routed SPEF provenance differs'):
                routed.validate_output(directory / 'wrong', self.inventory, self.route_sha, 'typ')

    def test_clock_removal_keeps_other_network_valid(self):
        original = read_spef(self.text)
        check.check_network(original, self.terminals)
        modified = read_spef(check.clock_fault(self.text, overload=False))
        self.assertEqual(modified.wires.keys(), {'data'})
        self.assertEqual(modified.wires['data'].total * check.FF, 1)
        self.assertEqual(modified.wires['data'].resistors, original.wires['data'].resistors)
        self.assertEqual(modified.mutual, {})
        with self.assertRaisesRegex(ValueError, 'clock branch completeness'):
            check.check_network(modified, self.terminals)

    def test_overload_reaches_rating_check_with_unchanged_connectivity(self):
        original = read_spef(self.text)
        modified = read_spef(check.clock_fault(self.text, overload=True))
        check.check_network(modified, self.terminals)
        self.assertEqual(modified.wires['data'], original.wires['data'])
        self.assertEqual(modified.mutual, original.mutual)
        wire = float(modified.wires['sram_clk'].total * check.FF)
        self.assertEqual(wire, 34.25)
        with self.assertRaisesRegex(ValueError, 'Rated CLKBUF_X4 load bound exceeded'):
            check.check_load(wire, dict(wire=wire, pin=24.78, total=wire + 24.78))

    def test_clock_checks_are_separate_and_include_the_liberty_pin(self):
        self.assertEqual(check.check_load(4, dict(wire=4, pin=24.78, total=28.78))['total_ff'], 28.78)
        with self.assertRaisesRegex(ValueError, '4 fF budget'):
            check.check_load(4.1, dict(wire=4.1, pin=24.78, total=28.88))
        with self.assertRaisesRegex(ValueError, 'OpenSTA pin capacitance differs'):
            check.check_load(4, dict(wire=4, pin=0, total=4))

    def test_partial_or_missing_native_annotations_fail(self):
        expected = {net: sorted(pins) for net, pins in self.terminals.items()}
        result = dict(terminals=expected, unannotated_drivers=[], partially_annotated_drivers={})
        check.check_annotation(result, expected)
        for fault in (dict(unannotated_drivers=[check.DRIVER]),
                      dict(partially_annotated_drivers={check.DRIVER: [check.SINK]})):
            with self.subTest(fault=fault), self.assertRaisesRegex(ValueError, 'annotation incomplete'):
                check.check_annotation(result | fault, expected)
        with self.assertRaisesRegex(ValueError, 'inventory differs'):
            check.check_annotation(result | {'terminals': {'data': expected['data']}}, expected)

    def test_grouped_bus_bindings_keep_indices_and_reject_missing_bits(self):
        v = '''module ctrl (VDD, VSS, data);
inout VDD;
inout VSS;
input [1:0] data;
wire [1:0] \\macro.result ;
macro sram (.A({data[1], data[0]}), .Q({\\macro.result [1], \\macro.result [0]}),
            .VDD(VDD), .VSS(VSS));
endmodule'''
        masters = dict(macro=dict(zip(('A[1]', 'A[0]', 'Q[1]', 'Q[0]', 'VDD', 'VSS'),
                                      [('I', 'SIGNAL')] * 2 + [('O', 'SIGNAL')] * 2
                                      + [('B', 'POWER'), ('B', 'GROUND')], strict=True)))
        route = geometry.Route('ctrl', 2000, {'sram': ('macro', 'MX', 0, 0)}, {})
        for pin, direction, net, public in (
                ('A[1]', 'I', 'data[1]', True), ('A[0]', 'I', 'data[0]', True),
                ('Q[1]', 'O', 'macro.result[1]', False), ('Q[0]', 'O', 'macro.result[0]', False),
                ('VDD', 'B', 'VDD', True), ('VSS', 'B', 'VSS', True)):
            pins = {f'sram/{pin}': (direction, [])}
            if public:
                pins[net] = direction, []
            route.nets[net] = geometry.Net('pg' if net in check.SUPPLIES else 'signal', pins)
        inventory = geometry.logical_inventory(v, masters, route)
        self.assertEqual(inventory.nets['macro.result[1]'].terminals[0].name, 'sram/Q[1]')
        with self.assertRaisesRegex(ValueError, 'endpoints differ'):
            geometry.logical_inventory(v.replace('data[1], data[0]', 'data[0], data[1]'), masters, route)
        with self.assertRaisesRegex(ValueError, 'Missing Verilog terminal'):
            geometry.logical_inventory(v.replace('data[1], ', ''), masters, route)

    def test_pin_edge_contact_excludes_corner_touch_and_gaps(self):
        from klayout import db

        tech = {'dbu_nm': 0.5, 'layers': {'metal4': dict(type='conductor')}}
        net = geometry.Net('clock', {'sram/CLK': ('I', [('metal4', 10, 0, 20, 10)])})
        route = geometry.Route('ctrl', 2000, {}, {'sram_clk': net})

        def contacts(rect):
            regions = {'sram_clk': {'metal4': db.Region(db.Box(*rect))}}
            return geometry.contacts(route, regions, tech, db, edge_access_instance='sram')

        self.assertEqual(contacts((0, 0, 10, 10))['sram_clk']['sram/CLK'], [('metal4', db.Point(10, 5))])
        for rect in ((0, -10, 10, 0), (0, 0, 9, 10)):
            with self.subTest(rect=rect), self.assertRaisesRegex(ValueError, 'no routed contact'):
                contacts(rect)
