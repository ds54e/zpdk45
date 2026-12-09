# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
import json
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

from checks.digital.sram_ctrl import physical, routed_spef, spef_handoff as handoff
from generators.digital.library import LIBERTY_PATH, read as read_libraries
from generators.digital.rcx import routed
from generators.sram.verilog import write as write_models
from tests import test_sram_ctrl_routed_spef as fixtures


SCRATCH = ('readback', 'opensta', 'counter-regression', 'faults/wrong-route',
           'faults/missing-clock', 'faults/overloaded-clock', 'physical/nominal',
           'physical/route/logs', 'min/work')


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(routed.json_text(data), encoding='utf-8')


class HandoffTests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.PhysicalHandoffTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.pdk = fixture.pdk
        self.raw = fixture.source.parent / 'raw'
        self.source = self.raw / 'physical'
        self.bundle = self.raw.with_name('bundle')
        shutil.copytree(fixture.source, self.source)
        self.kit, self.route = self.source / 'pdk', self.source / 'route'

        # The physical binding fixture supplies a real flow receipt, DRC and LVS
        # metadata. Extend it with a three-corner terminal and Liberty inventory.
        wire = fixtures.SramControllerSpefTests()
        wire.setUp()
        self.text = wire.text.replace('data', 'clk')
        self.annotations = {name.replace('data', 'clk'): sorted(pin.replace('data', 'clk') for pin in pins)
                            for name, pins in wire.terminals.items()}
        rows = ['DBU\t2000']
        for name, net in wire.inventory.nets.items():
            if net.kind != 'pg':
                rows.append(f'NET\t{name}\t{net.kind.upper()}\t1')
                for pin in net.terminals:
                    direction = {'I': 'INPUT', 'O': 'OUTPUT'}[pin.direction]
                    rows.append(f'PIN\t{pin.name}\t{direction}\t{pin.master or ""}')
        (self.route / 'geometry.tsv').write_text('\n'.join(rows).replace('data', 'clk') + '\n')

        libs = self.pdk / LIBERTY_PATH
        libs.mkdir(parents=True)
        record = json.loads((Path(__file__).resolve().parents[1] / 'liberty/record.json').read_text())
        write_json(libs / 'record.json', record)
        for name in record['files']:
            (libs / name).write_text(name)
        shutil.copytree(self.pdk, self.kit, dirs_exist_ok=True)
        contract = physical.resolve_member(physical.MASTER)
        library = self.kit / contract.data['library']
        self.behavior, _ = write_models(library / 'verilog', contract)
        self.contract_file = library / 'macro.json'
        self.contract_file.write_bytes(contract.raw)

        clock_libs = self.kit / handoff.CLOCK_LIBRARY / 'liberty'
        clock_libs.mkdir(parents=True)
        candidates = {}
        for name in handoff.DRIVER_LIBERTIES:
            path = clock_libs / name
            path.write_text(name)
            candidates[name] = routed.digest(path)
        self.enterContext(patch.object(physical, 'validate_rating', return_value=physical.DRIVER_RATING_FF))
        write_json(self.kit / handoff.QUALIFICATION, dict(
            master=physical.DRIVER, wire_ff=physical.WIRE_LIMIT_FF, candidates=candidates,
            base_liberty_sha256={name: routed.digest(libs / name) for name in record['files']},
            observations=[dict(corner=corner, design=dict(violations=[])) for corner in physical.CORNERS]))

        flow = json.loads((self.route / 'flow.json').read_text())
        job = json.loads((self.route / 'merge.json').read_text())
        flow['stages'][-1]['outputs']['geometry.tsv'] = routed.digest(self.route / 'geometry.tsv')
        flow['stages'][-1]['inputs'].update({
            str(Path(job['pdk']) / LIBERTY_PATH / path.name): routed.digest(path) for path in libs.iterdir()
        })
        write_json(self.route / 'flow.json', flow)
        report = fixture.report
        report['digest']['geometry.tsv'] = routed.digest(self.route / 'geometry.tsv')
        report['contract_sha256'] = contract.sha256
        report['controls'] = {}
        write_json(self.source / 'result.json', report)
        self.binding = routed_spef.bind_physical(self.source, self.pdk)
        macro = handoff.macro_plan(self.source / 'macro-flow.json', self.kit)
        libraries = read_libraries(self.kit / LIBERTY_PATH).timing('tt') + tuple(
            macro['liberty_min'] + macro['liberty_max'])
        self.result = dict(status='pass', provenance='physical_route_only', corners={},
                           physical={key: report[key] for key in ('drc', 'expanded_lvs', 'controls')},
                           sha256=dict(physical_result=self.binding[3], flow_receipt=self.binding[1],
                                       route=report['digest'], constraints=routed.digest(fixture.sdc),
                                       tool_lock=routed.digest(routed_spef.TOOL_LOCK),
                                       liberty={str(path.relative_to(self.kit)): routed.digest(path)
                                                for path in libraries}))
        for corner, cap in zip(routed_spef.CORNERS, (1.25, 2.25, 3.25), strict=True):
            self.write_corner(corner, cap)
        for folder in SCRATCH:
            write_json(self.raw / folder / 'scratch.json', {})

    def write_corner(self, corner, cap):
        inputs, flow_sha, kit_sha, _ = self.binding
        selector = routed_spef.CORNERS[corner]
        folder = self.raw / corner
        folder.mkdir(exist_ok=True)
        text = self.text.replace('a' * 64, flow_sha).replace('"corner":"typ"', f'"corner":"{selector}"')
        text = text.replace('*D_NET sram_clk 2.25', f'*D_NET sram_clk {cap}')
        text = text.replace('1 sram_clock:Y 2', f'1 sram_clock:Y {cap - 0.25}')
        path = folder / 'routed.spef'
        path.write_text(text, encoding='ascii')
        spef_sha = routed.digest(path)
        write_json(folder / 'extraction.json', dict(
            schema_version=1, top=physical.TOP, rc_corner=selector, route_receipt_sha256=flow_sha,
            spef_sha256=spef_sha, route_inputs=inputs, selected_kit_files=kit_sha,
            units=dict(dbu_per_micron=2000), annotations=self.annotations,
            exclusions=dict.fromkeys(physical.SUPPLIES, 'power-ground'),
            electrical_pin_locations={net: dict.fromkeys(pins, {}) for net, pins in self.annotations.items()}))
        self.result['corners'][corner] = dict(selector=selector, spef_sha256=spef_sha,
                                            extraction_receipt_sha256=routed.digest(folder / 'extraction.json'),
                                            clock=dict(wire_ff=cap))
        write_json(self.raw / 'result.json', self.result)

    def export(self):
        return handoff.export_handoff(self.raw, self.bundle, self.pdk)

    def verify(self):
        return handoff.verify_handoff(self.bundle, self.pdk)

    def test_round_trip_exports_exact_files_without_scratch(self):
        self.bundle.mkdir()
        manifest = self.export()
        self.assertEqual(self.verify(), manifest)
        self.assertEqual(manifest['flow_receipt_sha256'], self.binding[1])
        self.assertEqual(manifest['physical_result_sha256'], self.binding[3])
        self.assertEqual(manifest['corner_spef_sha256'],
                         {name: row['spef_sha256'] for name, row in self.result['corners'].items()})
        for name, digest in manifest['corner_spef_sha256'].items():
            relative = f'{name}/routed.spef'
            self.assertEqual(manifest['files'][relative], digest)
            self.assertEqual(routed.digest(self.bundle / relative), digest)
        self.assertEqual({p.relative_to(self.bundle).as_posix() for p in self.bundle.rglob('*') if p.is_file()},
                         set(manifest['files']) | {'handoff-manifest.json'})
        self.assertEqual(list(manifest['files']), sorted(manifest['files']))
        for folder in SCRATCH:
            self.assertFalse((self.bundle / folder).exists(), folder)

    def test_missing_max_spef_is_named(self):
        self.export()
        (self.bundle / 'max/routed.spef').unlink()
        with self.assertRaisesRegex(ValueError, r'Missing required handoff paths: max/routed\.spef'):
            self.verify()

    def test_tampered_typ_spef_is_rejected(self):
        self.export()
        path = self.bundle / 'typ/routed.spef'
        path.write_bytes(path.read_bytes().replace(b'sram_clk 2.25', b'sram_clk 2.26', 1))
        with self.assertRaisesRegex(ValueError, r'SHA-256 differs: typ/routed\.spef'):
            self.verify()
