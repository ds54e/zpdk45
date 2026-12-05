# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
import json
import os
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

    def test_run_reads_the_verified_physical_copy_before_extraction(self):
        out = self.raw.with_name('reused')
        staged = out / 'physical'

        class ReachedExtraction(Exception):
            pass

        def extract(kit, route, *args, **kwargs):
            self.assertEqual((kit, route), (staged / 'pdk', staged / 'route'))
            self.assertEqual(routed_spef.bind_physical(staged, self.pdk), self.binding)
            raise ReachedExtraction

        with (patch.object(routed_spef, 'executable', return_value='sta'),
              patch.object(routed_spef, 'sta_version'),
              patch.object(routed, 'get_geometry', side_effect=extract),
              self.assertRaises(ReachedExtraction)):
            routed_spef.run(self.pdk, out, self.raw.with_name('clock-driver'), physical_dir=self.source)
        self.assertFalse((staged / 'nominal').exists())

    def test_producer_rejects_symlinked_roots_and_ancestors_before_output(self):
        work = self.raw.parent
        output = work / 'producer'
        paths = {'pdk': self.pdk, 'physical-dir': self.source, 'out': output / 'raw',
                 'export-handoff': output / 'bundle', 'clock-driver': work / 'clock-driver'}
        ancestor = work / 'ancestor-link'
        ancestor.symlink_to(work, target_is_directory=True)
        for option in ('pdk', 'physical-dir', 'out', 'export-handoff'):
            path = paths[option]
            root_target = path
            if option in ('out', 'export-handoff'):
                root_target = work / f'{option}-target'
                root_target.mkdir()
            root = work / f'{option}-link'
            root.symlink_to(root_target, target_is_directory=True)
            for link, supplied in ((root, root), (ancestor, ancestor / path.relative_to(work))):
                with self.subTest(option=option, link=link.name):
                    args = [arg for flag, value in (paths | {option: supplied}).items()
                            for arg in (f'--{flag}', str(value))]
                    with self.assertRaisesRegex(ValueError, f'Symlink in handoff path: .*{link.name}$'):
                        routed_spef.main(args)
                    self.assertFalse(output.exists())
                    if option in ('out', 'export-handoff'):
                        self.assertEqual(list(root_target.iterdir()), [])

    def test_flat_handoff_lists_missing_physical_and_corner_paths(self):
        self.bundle.mkdir()
        shutil.copyfile(self.raw / 'result.json', self.bundle / 'result.json')
        for name in routed_spef.CORNERS:
            shutil.copyfile(self.raw / name / 'extraction.json', self.bundle / f'extraction-{name}.json')
        with self.assertRaises(ValueError) as error:
            self.verify()
        for path in ('physical/result.json', 'min/routed.spef', 'typ/routed.spef', 'max/routed.spef'):
            self.assertIn(path, str(error.exception))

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

    def assert_export_and_resealed_bundle_reject(self, path, content, message):
        manifest = self.export()
        relative = path.relative_to(self.raw)
        sealed_path = self.bundle / relative
        path.write_bytes(content)
        sealed_path.write_bytes(content)
        manifest['files'][relative.as_posix()] = routed.digest(sealed_path)
        write_json(self.bundle / 'handoff-manifest.json', manifest)
        with self.assertRaisesRegex(ValueError, message):
            self.verify()
        out = self.bundle.with_name('rejected')
        with self.assertRaisesRegex(ValueError, message):
            handoff.export_handoff(self.raw, out, self.pdk)
        self.assertFalse(out.exists())

    def test_crlf_spef_is_rejected_even_with_updated_inventory_digest(self):
        path = self.raw / 'typ/routed.spef'
        self.assert_export_and_resealed_bundle_reject(
            path, path.read_bytes().replace(b'\n', b'\r\n'), r'Raw SPEF SHA-256 differs.*typ/routed\.spef')

    def test_tampered_behavioral_verilog_is_rejected(self):
        self.assert_export_and_resealed_bundle_reject(
            self.behavior, self.behavior.read_bytes().replace(b'<=', b'=', 1),
            'SRAM behavioral Verilog differs from the generated model')

    def test_tampered_macro_json_is_rejected(self):
        self.assert_export_and_resealed_bundle_reject(
            self.contract_file, self.contract_file.read_bytes() + b'\n', r'SRAM macro\.json SHA-256 differs')

    def test_unexpected_file_is_rejected_even_if_added_to_manifest(self):
        manifest = self.export()
        planted = self.bundle / 'physical/route/extra'
        planted.write_text('unexpected file')
        with self.assertRaisesRegex(ValueError, 'Unexpected handoff paths: physical/route/extra'):
            self.verify()
        manifest['files']['physical/route/extra'] = routed.digest(planted)
        write_json(self.bundle / 'handoff-manifest.json', manifest)
        with self.assertRaisesRegex(ValueError, 'Unexpected handoff paths: physical/route/extra'):
            self.verify()

    def test_symlinks_in_source_bundle_and_output_paths_are_refused(self):
        link = self.raw / 'physical/route/link'
        link.symlink_to(self.route / 'flow.json')
        with self.assertRaisesRegex(ValueError, 'Symlink in handoff tree'):
            self.export()
        out = self.raw.with_name('reused')
        with self.assertRaisesRegex(ValueError, 'Symlink in handoff tree'):
            routed_spef.run(self.pdk, out, self.raw.with_name('clock-driver'), physical_dir=self.source)
        self.assertFalse((out / 'physical').exists())
        link.unlink()
        self.export()
        (self.bundle / 'typ/link').symlink_to(self.bundle / 'min', target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'Symlink in handoff tree'):
            self.verify()
        alias = self.bundle.with_name('alias')
        alias.symlink_to(self.bundle, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'Symlink in handoff path'):
            handoff.export_handoff(self.raw, alias / 'out', self.pdk)
        with self.assertRaisesRegex(ValueError, 'Symlink in handoff path'):
            handoff.verify_handoff(alias, self.pdk)

    def test_inverted_clock_capacitance_is_rejected_with_matching_digests(self):
        self.write_corner('min', 2.5)
        with self.assertRaisesRegex(ValueError, 'min < typ < max'):
            self.export()
        self.assertFalse(self.bundle.exists())

    def test_output_inside_source_or_pdk_is_refused(self):
        for directory in (self.raw, self.pdk):
            with self.subTest(directory=directory), self.assertRaisesRegex(ValueError, 'must be separate'):
                handoff.export_handoff(self.raw, directory / 'bundle', self.pdk)

    def test_nonempty_output_is_preserved(self):
        self.bundle.mkdir()
        existing = self.bundle / 'keep'
        existing.write_text('existing data')
        with self.assertRaisesRegex(ValueError, 'must be empty'):
            self.export()
        self.assertEqual(existing.read_text(), 'existing data')

    def test_failed_staged_verification_cleans_up_without_publishing(self):
        with (patch.object(handoff, 'verify_handoff', side_effect=ValueError('staged verification failed')),
              self.assertRaisesRegex(ValueError, 'staged verification failed')):
            self.export()
        self.assertFalse(self.bundle.exists())
        self.assertFalse((self.bundle.parent / f'.spef-handoff-{os.getpid()}').exists())

    def test_resealed_result_still_requires_the_bound_flow_receipt(self):
        manifest = self.export()
        self.result['sha256']['flow_receipt'] = '0' * 64
        path = self.bundle / 'result.json'
        write_json(path, self.result)
        manifest['files']['result.json'] = manifest['spef_result_sha256'] = routed.digest(path)
        write_json(self.bundle / 'handoff-manifest.json', manifest)
        with self.assertRaisesRegex(ValueError, 'passing three-corner.*matching bindings'):
            self.verify()

    def test_resealed_qualification_still_requires_a_passing_envelope(self):
        manifest = self.export()
        relative = (Path('physical/pdk') / handoff.QUALIFICATION).as_posix()
        path = self.bundle / relative
        qualification = json.loads(path.read_text())
        qualification['observations'][0]['design']['violations'] = ['failing design']
        write_json(path, qualification)
        manifest['files'][relative] = manifest['clock_driver_qualification_sha256'] = routed.digest(path)
        write_json(self.bundle / 'handoff-manifest.json', manifest)
        with self.assertRaisesRegex(ValueError, 'Clock driver qualification differs'):
            self.verify()

    def test_manifest_rejects_invalid_json(self):
        self.export()
        path = self.bundle / 'handoff-manifest.json'
        original = path.read_bytes()
        for token, message in ((b'"schema_version": 1', 'Duplicate JSON key'),
                               (b'"nonfinite": NaN', 'Invalid JSON constant'),
                               (b'"nonfinite": Infinity', 'Invalid JSON constant'),
                               (b'"nonfinite": 1e999', 'Invalid JSON constant'),
                               (b'"bad_utf8": "\xff"', 'utf-8')):
            with self.subTest(token=token), self.assertRaisesRegex(ValueError, message):
                path.write_bytes(b'{' + token + b',' + original[1:])
                self.verify()
