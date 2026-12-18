# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.digital.sram_ctrl import routed_spef as check, score, sta
from generators.digital.flow.validate import MACRO_SCRIPTS
from generators.digital.rcx import routed, spef
from generators.klayout.generate import output_rules
from tools import zpdk45_drc, zpdk45_lvs


class BundleSourcesTests(unittest.TestCase):
    def test_reads_and_stages_contained_regular_files(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        (root / 'nested').mkdir()
        sources = score.Sources(root)
        for path in ('ok.lib', 'nested/input', 'nested/input.lib_+-1'):
            with self.subTest(path=path):
                (root / path).write_bytes(b'input')
                file = sources.read(path)
                self.assertEqual(file.raw, b'input')
                self.assertEqual(sta.quote(file.staged), '{inputs/' + file.sha + Path(path).suffix + '}')

    def test_refuses_unsafe_or_missing_bundle_files(self):
        work = Path(self.enterContext(TemporaryDirectory()))
        bundle = work / 'bundle'
        bundle.mkdir()
        outside = work / 'outside.txt'
        outside.write_text('outside')
        (bundle / 'outside.lib').symlink_to(outside)
        (bundle / 'outdir').symlink_to(work, target_is_directory=True)
        (bundle / 'inside').mkdir()
        (bundle / 'inside' / 'ok.lib').write_text('inside')
        (bundle / 'inside.lib').symlink_to('inside/ok.lib')
        (bundle / 'indir').symlink_to('inside', target_is_directory=True)
        (bundle / 'loop.lib').symlink_to('loop.lib')
        unsafe_suffix = 'bad.lib}\nputs INJECTED'
        (bundle / unsafe_suffix).write_text('unsafe suffix')
        sources = score.Sources(bundle)
        for path in (None, '', 'bad\x00.lib', '../outside.txt', str(outside), 'inside/../inside/ok.lib',
                     '.', 'inside', 'missing.lib', 'outside.lib', 'outdir/outside.txt', 'inside.lib',
                     'indir/ok.lib', 'loop.lib', unsafe_suffix):
            with self.subTest(path=path):
                with self.assertRaises(score.Rejected) as rejected:
                    sources.read(path)
                self.assertEqual(rejected.exception.category, 'inventory')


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
        for key in MACRO_SCRIPTS:
            script = self.source / plan[key]
            script.write_text(f'# {script.name}\n', encoding='utf-8')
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
