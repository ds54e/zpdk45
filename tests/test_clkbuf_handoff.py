# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the clock-driver handoff with generated views and deliberately broken bindings."""

from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.liberty.sram_clock_grid import candidate_grid
from checks.liberty.sram_clock_views import render_view, truncate_load_column
from generators.digital.liberty.config import CORNERS
from generators.digital.library import LIBERTY_PATH
from generators.digital.rcx.routed import digest, json_text
from generators.digital.stdcells.gds import encode
from generators.digital.stdcells.generate import build, cdl
from generators.digital.stdcells.lef import generate as lef
from tests.test_sram_clock_load import clock_piece
from tools import clkbuf_handoff as handoff


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def write_json(path, value):
    write(path, json_text(value).encode('utf-8'))


def refresh_manifest(root):
    """Re-seal the payload after a mutation so semantic checks must catch it."""
    path = root / handoff.MANIFEST
    manifest = json.loads(path.read_bytes())
    files = {name: digest(root / name) for name in manifest['files']}
    manifest.update(files=files, qualification_sha256=files['qualification.json'],
                    physical_result_sha256=files['physical/result.json'],
                    netlist_sha256=next(sha for name, sha in files.items() if name.endswith('.cdl')),
                    timing_views_sha256={name: files[f'liberty/{name}'] for name in manifest['timing_views_sha256']})
    write_json(path, manifest)


class ClkbufHandoffTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cell = build('CLKBUF_X4')
        cls.physical = {'gds': encode(cell), 'lef': lef((cell,)).encode(), 'cdl': cdl(cell).encode()}
        cls.base_liberties, cls.timing = {}, {}
        grid = candidate_grid(26.0)
        for corner, (_, _, tag) in CORNERS.items():
            piece = clock_piece(corner, grid)
            for mode in ('min', 'max'):
                cls.base_liberties[f'zpdk45_std__{tag}__{mode}.lib'] = f'base {tag} {mode}\n'.encode()
                cls.timing[f'zpdk45_clock_driver__{tag}__{mode}.lib'] = render_view(piece, mode).encode('ascii')

    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.pdk = self.root / 'build/pdk'
        self.source = self.root / 'work'
        self.out = self.root / 'sealed'
        self.power = self.root / 'power'
        self.view = f'zpdk45_clock_driver__{CORNERS["ss"][2]}__max.lib'
        self.timing_path = Path('liberty') / self.view
        self.physical_paths = {kind: Path('physical/pdk') / LIBERTY_PATH.parent / kind / f'CLKBUF_X4.{kind}'
                               for kind in self.physical}
        for name, data in self.base_liberties.items():
            write(self.pdk / LIBERTY_PATH / name, data)
        write(self.pdk / 'technology.txt', b'base technology\n')
        for kind, path in self.physical_paths.items():
            write(self.source / path, self.physical[kind])
        for name, data in self.timing.items():
            write(self.source / 'liberty' / name, data)
        self.physical_result = dict(master='CLKBUF_X4', tapped_drc='pass', lvs='match', junction_geometry='match',
                                    truth_table='pass', netlist_sha256=sha256(self.physical['cdl']).hexdigest())
        write_json(self.source / 'physical/result.json', self.physical_result)
        write_json(self.source / 'electrical/result.json', {'master': 'CLKBUF_X4'})
        write_json(self.source / 'grid/summary.json', {'master': 'CLKBUF_X4'})
        write(self.source / 'grid/scratch.log', b'unsealed simulation output\n')
        self.qualification = dict(
            master='CLKBUF_X4', wire_ff=4,
            observations=[dict(corner=corner, design={'violations': []}) for corner in CORNERS],
            evidence_sha256={name: digest(self.source / name)
                             for name in ('physical/result.json', 'electrical/result.json', 'grid/summary.json')},
            base_liberty_sha256={name: sha256(data).hexdigest() for name, data in self.base_liberties.items()},
            candidates={name: sha256(data).hexdigest() for name, data in self.timing.items()},
        )
        write_json(self.source / 'qualification.json', self.qualification)

    def export(self, **kwargs):
        return handoff.export_handoff(self.source, self.out, self.pdk, **kwargs)

    def verify(self, **kwargs):
        return handoff.verify_handoff(self.out, self.pdk, **kwargs)

    def create_power_views(self):
        entries = {}
        for name, data in self.timing.items():
            power = data.replace(b'  lu_table_template', b'  power_lut_template (test) {}\n  lu_table_template', 1)
            power = power.replace(b'  cell (CLKBUF_X4) {',
                                  b'  cell (CLKBUF_X4) {\n    leakage_power () { value : 0.02; }', 1)
            power = power.replace(b'    pin (Y) {', b'    pin (Y) {\n      internal_power () {}', 1)
            self.assertNotEqual(data, power)
            write(self.power / name, power)
            entries[name] = dict(timing_sha256=sha256(data).hexdigest(), candidate_sha256=sha256(power).hexdigest())
        record = dict(qualification_sha256=digest(self.source / 'qualification.json'), files=entries)
        write_json(self.power / 'power-record.json', record)
        return record

    def test_exact_inventory_manifest_and_cli(self):
        stdout = StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(handoff.main(['export', '--source', str(self.source), '--out', str(self.out),
                                           '--pdk', str(self.pdk)]), 0)
            self.assertEqual(handoff.main(['verify', '--handoff-dir', str(self.out), '--pdk', str(self.pdk)]), 0)
        manifest = self.verify()
        files = {path.relative_to(self.out).as_posix() for path in self.out.rglob('*') if path.is_file()}
        expected = {'qualification.json', 'physical/result.json', *(p.as_posix() for p in self.physical_paths.values()),
                    *(f'liberty/{name}' for name in self.timing)}
        self.assertEqual(files, expected | {'handoff-manifest.json'})
        self.assertEqual(len(files), 12)
        base = {path.relative_to(self.pdk).as_posix(): digest(path)
                for path in self.pdk.rglob('*') if path.is_file()}
        self.assertEqual(manifest, dict(
            schema_version=1, master='CLKBUF_X4', wire_ff=4, driver_rating_ff=32,
            pdk_sha256=sha256(json_text(base).encode()).hexdigest(),
            qualification_sha256=digest(self.source / 'qualification.json'),
            physical_result_sha256=digest(self.source / 'physical/result.json'),
            netlist_sha256=sha256(self.physical['cdl']).hexdigest(),
            timing_views_sha256=self.qualification['candidates'],
            files={name: digest(self.source / name) for name in expected},
        ))
        self.assertEqual((self.out / handoff.MANIFEST).read_bytes(), json_text(manifest).encode())
        for line in stdout.getvalue().splitlines():
            self.assertIn('12 files', line)
            self.assertIn(manifest['qualification_sha256'], line)
            self.assertIn(digest(self.out / handoff.MANIFEST), line)

    def test_flat_or_incomplete_sources(self):
        flat = self.root / 'flat'
        write_json(flat / 'qualification.json', self.qualification)
        for name, data in self.timing.items():
            write(flat / name, data)
        with self.assertRaisesRegex(ValueError, 'physical/result.json'):
            handoff.export_handoff(flat, self.out, self.pdk)
        (self.source / 'liberty').rename(self.source / 'flat-timing')
        with self.assertRaisesRegex(ValueError, 'liberty/'):
            self.export()
        self.assertFalse(self.out.exists())

    def test_missing_slow_max_view_in_export_and_verify(self):
        self.export()
        (self.source / self.timing_path).unlink()
        (self.out / self.timing_path).unlink()
        with self.assertRaisesRegex(ValueError, self.view):
            handoff.export_handoff(self.source, self.root / 'second', self.pdk)
        with self.assertRaisesRegex(ValueError, self.view):
            self.verify()

    def test_timing_corner_mode_conditions_and_master_with_refreshed_digests(self):
        self.export()
        tt_max = f'zpdk45_clock_driver__{CORNERS["tt"][2]}__max.lib'
        ss_min = self.view.replace('__max.lib', '__min.lib')
        original = self.timing[self.view]
        for changed, diagnostic in (
                (self.timing[tt_max], 'operating conditions differ for ss'),
                (self.timing[ss_min], 'library identity differs'),
                (original.replace(b'nom_process : 1', b'nom_process : 2'), 'operating conditions differ for ss'),
                (original.replace(b'voltage : 0.9;', b'voltage : 1;', 1), 'operating conditions differ for ss'),
                (original.replace(b'default_operating_conditions : ss', b'default_operating_conditions : tt'),
                 'operating conditions differ for ss'),
                (original.replace(b'{ process : 1;', b'{ process : 2;'), 'operating conditions differ for ss'),
                (original.replace(b'cell (CLKBUF_X4)', b'cell (BUF_X4)'), 'Expected exactly one CLKBUF_X4 cell')):
            with self.subTest(diagnostic=diagnostic, header=changed[:250]):
                self.assertNotEqual(changed, original)
                self.qualification['candidates'][self.view] = sha256(changed).hexdigest()
                for root in (self.source, self.out):
                    write(root / self.timing_path, changed)
                    write_json(root / handoff.QUALIFICATION, self.qualification)
                refresh_manifest(self.out)
                with self.assertRaisesRegex(ValueError, diagnostic):
                    handoff.export_handoff(self.source, self.root / 'second', self.pdk)
                with self.assertRaisesRegex(ValueError, diagnostic):
                    self.verify()
        self.assertFalse((self.root / 'second').exists())

    def test_gds_and_lef_tamper_with_refreshed_manifest(self):
        self.export()
        for kind in ('gds', 'lef'):
            with self.subTest(kind=kind):
                path = self.out / self.physical_paths[kind]
                raw = path.read_bytes()
                path.write_bytes(bytes((raw[0] ^ 1,)) + raw[1:])
                refresh_manifest(self.out)
                with self.assertRaisesRegex(ValueError, f'{kind.upper()} differs from the qualified generated view'):
                    self.verify()
                path.write_bytes(raw)
                refresh_manifest(self.out)

    def test_cdl_tamper_and_rehashed_physical_receipt(self):
        self.export()
        cdl_path = self.out / self.physical_paths['cdl']
        raw = cdl_path.read_bytes()
        cdl_path.write_bytes(bytes((raw[0] ^ 1,)) + raw[1:])
        refresh_manifest(self.out)
        with self.assertRaisesRegex(ValueError, 'CDL differs from qualification'):
            self.verify()
        receipt = self.out / 'physical/result.json'
        write_json(receipt, dict(self.physical_result, netlist_sha256=digest(cdl_path)))
        self.qualification['evidence_sha256']['physical/result.json'] = digest(receipt)
        write_json(self.out / handoff.QUALIFICATION, self.qualification)
        refresh_manifest(self.out)
        with self.assertRaisesRegex(ValueError, 'CDL differs from the generated netlist'):
            self.verify()

    def test_physical_receipt_must_show_each_pass(self):
        self.export()
        receipt = self.out / 'physical/result.json'
        for field in ('master', 'tapped_drc', 'lvs', 'junction_geometry', 'truth_table'):
            with self.subTest(field=field):
                write_json(receipt, dict(self.physical_result, **{field: 'failed'}))
                self.qualification['evidence_sha256']['physical/result.json'] = digest(receipt)
                write_json(self.out / handoff.QUALIFICATION, self.qualification)
                refresh_manifest(self.out)
                with self.assertRaisesRegex(ValueError, 'Clock driver physical result'):
                    self.verify()

    def test_raw_timing_digests_detect_one_byte_and_crlf_changes(self):
        self.export()
        path = self.out / self.timing_path
        raw = path.read_bytes()
        for changed in (bytes((raw[0] ^ 1,)) + raw[1:], raw.replace(b'\n', b'\r\n')):
            with self.subTest(length=len(changed)):
                path.write_bytes(changed)
                refresh_manifest(self.out)
                with self.assertRaisesRegex(ValueError, 'Qualified timing-view SHA-256'):
                    self.verify()

    def test_truncated_load_rating_and_non_ascii_with_all_digests_refreshed(self):
        self.export()
        path = self.out / self.timing_path
        raw = path.read_bytes()
        short = truncate_load_column(raw.decode('ascii')).encode('ascii')
        for changed, diagnostic in ((short, 'rating differs'),
                                    (short.replace(b'max_capacitance : 0.032', b'max_capacitance : 0.026'),
                                     'load rating differs from 32 fF'),
                                    (raw + b'/* \xff */\n', 'ascii')):
            with self.subTest(diagnostic=diagnostic):
                path.write_bytes(changed)
                self.qualification['candidates'][self.view] = digest(path)
                write_json(self.out / handoff.QUALIFICATION, self.qualification)
                refresh_manifest(self.out)
                with self.assertRaisesRegex(ValueError, diagnostic):
                    self.verify()

    def test_extra_file_even_if_sealed_and_extra_directory(self):
        self.export()
        extra = self.out / 'extra'
        extra.write_bytes(b'extra')
        path = self.out / handoff.MANIFEST
        manifest = json.loads(path.read_bytes())
        manifest['files']['extra'] = digest(extra)
        write_json(path, manifest)
        with self.assertRaisesRegex(ValueError, 'Unexpected paths'):
            self.verify()
        extra.unlink()
        (self.out / 'extra-dir').mkdir()
        with self.assertRaisesRegex(ValueError, 'Unexpected paths'):
            self.verify()
        write(self.source / 'liberty/extra.lib', b'extra')
        with self.assertRaisesRegex(ValueError, 'Unexpected paths in the qualified timing views'):
            handoff.export_handoff(self.source, self.root / 'second', self.pdk)

    def test_symlink_arguments_and_ancestors_refused_before_resolve(self):
        self.export()
        self.create_power_views()
        link = self.root / 'link'
        command = handoff.export_handoff
        verify = handoff.verify_handoff
        cases = (
            (self.source, command, (link, self.root / 'other', self.pdk), {}),
            (self.pdk, command, (self.source, self.root / 'other', link), {}),
            (self.root / 'absent', command, (self.source, link, self.pdk), {}),
            (self.out, verify, (link, self.pdk), {}),
            (self.power, verify, (self.out, self.pdk), {'power_dir': link}),
            (self.root, command, (link / 'work', self.root / 'other', self.pdk), {}),
            (self.root, command, (self.source, link / 'other', self.pdk), {}),
            (self.root, command, (self.source, link / '..' / 'other', self.pdk), {}),
            (self.root, command, (self.source, self.root / 'nonexistent/../link/other', self.pdk), {}),
            (self.root / 'build', verify, (self.out, link / 'pdk'), {}),
            (self.source, handoff.build_handoff, (self.pdk, self.root / 'other'), {'work': link}),
            (self.root, handoff.build_handoff, (self.pdk, self.root / 'other'), {'reuse_work': link / 'work'}),
        )
        with patch.object(handoff, 'ROOT', self.root):
            for target, function, args, kwargs in cases:
                with self.subTest(target=target.name, args=args, kwargs=kwargs):
                    link.symlink_to(target, target_is_directory=True)
                    try:
                        with self.assertRaisesRegex(ValueError, 'Symlink in handoff path'):
                            function(*args, **kwargs)
                    finally:
                        link.unlink()

    def test_symlink_fifo_and_output_collisions(self):
        self.export()
        symlink = self.out / 'scratch-link'
        symlink.symlink_to(self.source)
        with self.assertRaisesRegex(ValueError, 'Symlink in handoff tree'):
            self.verify()
        symlink.unlink()
        fifo = self.source / 'pipe'
        os.mkfifo(fifo)
        with self.assertRaisesRegex(ValueError, 'Special file in handoff tree'):
            handoff.export_handoff(self.source, self.root / 'other', self.pdk)
        fifo.unlink()
        empty = self.root / 'empty'
        empty.mkdir()
        for path, error in ((self.out, 'already exists'), (empty, 'already exists'),
                            (self.source / 'child', 'must be separate'), (self.pdk / 'child', 'must be separate'),
                            (Path(f'/{self.source}/child'), 'must be separate')):
            with self.subTest(path=path.name), self.assertRaisesRegex(ValueError, error):
                handoff.export_handoff(self.source, path, self.pdk)
        self.assertEqual(list(empty.iterdir()), [])

    def test_refuses_file_replaced_between_inventory_and_open(self):
        self.export()
        path = self.out / self.timing_path
        moved = self.root / 'original'
        raw = path.read_bytes()
        open_entry = os.open
        for symlink, diagnostic in ((False, 'path changed during capture'), (True, 'Cannot open inspected')):
            with self.subTest(symlink=symlink):
                def swap_file(name, flags, *args, **kwargs):
                    if name == self.view and kwargs.get('dir_fd') is not None:
                        path.rename(moved)
                        if symlink:
                            path.symlink_to(moved)
                        else:
                            path.write_bytes(raw)
                    return open_entry(name, flags, *args, **kwargs)

                with patch.object(handoff.os, 'open', side_effect=swap_file):
                    with self.assertRaisesRegex(ValueError, diagnostic):
                        self.verify()
                path.unlink()
                moved.rename(path)

    def test_native_validation_export_and_verify_use_captured_bytes_after_replacement(self):
        gds = self.physical_paths['gds']
        lib_name, lib_raw = next(iter(self.base_liberties.items()))
        lib = LIBERTY_PATH / lib_name
        native_verify = handoff.physical.qualified_driver

        def swap_after_capture(snapshot, base):
            self.assertNotEqual(snapshot, root)
            (root / gds).write_bytes(b'replacement GDS')
            (root / self.timing_path).write_bytes(b'replacement Liberty')
            (self.pdk / lib).write_bytes(b'replacement base Liberty')
            self.assertEqual((snapshot / gds).read_bytes(), self.physical['gds'])
            self.assertEqual((snapshot / self.timing_path).read_bytes(), self.timing[self.view])
            self.assertEqual((snapshot / 'installed-pdk' / lib).read_bytes(), lib_raw)
            self.assertEqual(base[lib], sha256(lib_raw).hexdigest())
            return native_verify(snapshot, base)

        for root, command in ((self.source, self.export), (self.out, self.verify)):
            with self.subTest(root=root.name):
                with patch.object(handoff.physical, 'qualified_driver', side_effect=swap_after_capture) as validate:
                    manifest = command()
                validate.assert_called_once()
                self.assertEqual(manifest['files'][gds.as_posix()], sha256(self.physical['gds']).hexdigest())
                self.assertEqual(manifest['timing_views_sha256'][self.view], sha256(self.timing[self.view]).hexdigest())
                with self.assertRaisesRegex(ValueError, 'base Liberty SHA-256'):
                    self.verify()
                (self.pdk / lib).write_bytes(lib_raw)
                if root == self.source:
                    self.assertEqual((self.out / gds).read_bytes(), self.physical['gds'])
                    self.assertEqual((self.out / self.timing_path).read_bytes(), self.timing[self.view])
                    self.assertEqual(self.verify(), manifest)
                else:
                    with self.assertRaisesRegex(ValueError, 'GDS differs'):
                        self.verify()

    def test_failed_stage_verification_does_not_publish(self):
        write_files = handoff._write_files

        def corrupt_stage(root, files):
            write_files(root, files)
            if handoff.MANIFEST in files:
                (root / self.timing_path).write_bytes(b'changed after staging')

        with patch.object(handoff, '_write_files', side_effect=corrupt_stage):
            with self.assertRaisesRegex(ValueError, 'Staged handoff differs'):
                self.export()
        self.assertFalse(self.out.exists())
        self.assertEqual(list(self.root.glob('.clkbuf-handoff-*')), [])

    def test_atomic_publication_preserves_a_competing_empty_directory(self):
        rename = handoff._rename_noreplace
        competing_inode = None

        def create_competitor(parent_fd, staged_name, out_name):
            nonlocal competing_inode
            os.mkdir(out_name, dir_fd=parent_fd)
            competing_inode = os.stat(out_name, dir_fd=parent_fd).st_ino
            return rename(parent_fd, staged_name, out_name)

        with patch.object(handoff, '_rename_noreplace', side_effect=create_competitor):
            with self.assertRaisesRegex(FileExistsError, 'Output already exists'):
                self.export()
        self.assertEqual(self.out.stat().st_ino, competing_inode)
        self.assertEqual(list(self.out.iterdir()), [])
        self.assertEqual(list(self.root.glob('.clkbuf-handoff-*')), [])

    def test_base_liberty_tamper_and_incomplete_base_binding(self):
        self.export()
        path = self.pdk / LIBERTY_PATH / next(iter(self.base_liberties))
        raw = path.read_bytes()
        path.write_bytes(bytes((raw[0] ^ 1,)) + raw[1:])
        with self.assertRaisesRegex(ValueError, 'base Liberty SHA-256'):
            self.verify()
        path.write_bytes(raw)
        self.qualification['base_liberty_sha256'].clear()
        write_json(self.out / handoff.QUALIFICATION, self.qualification)
        refresh_manifest(self.out)
        with self.assertRaisesRegex(ValueError, 'base Liberty SHA-256'):
            self.verify()

    def test_base_liberty_inventory_must_contain_exactly_the_expected_six(self):
        self.export()
        missing = next(iter(self.base_liberties))
        installed = self.pdk / LIBERTY_PATH
        (installed / missing).rename(installed / 'wrong.lib')
        bindings = self.qualification['base_liberty_sha256']
        bindings['wrong.lib'] = bindings.pop(missing)
        for root in (self.source, self.out):
            write_json(root / handoff.QUALIFICATION, self.qualification)
        refresh_manifest(self.out)
        with self.assertRaisesRegex(ValueError, 'base Liberty SHA-256'):
            handoff.export_handoff(self.source, self.root / 'second', self.pdk)
        with self.assertRaisesRegex(ValueError, 'base Liberty SHA-256'):
            self.verify()

    def test_installed_pdk_non_liberty_bytes_are_bound(self):
        self.export()
        (self.pdk / 'technology.txt').write_bytes(b'different technology\n')
        with self.assertRaisesRegex(ValueError, 'manifest differs'):
            self.verify()

    def test_build_refuses_alternate_pdk_and_wire_allocation(self):
        alternate = self.root / 'other-kit'
        alternate.mkdir()
        stderr = StringIO()
        with redirect_stderr(stderr), patch.object(handoff, 'ROOT', self.root):
            self.assertEqual(handoff.main(['build', '--pdk', str(alternate), '--out', str(self.out)]), 2)
            self.assertIn('build requires --pdk ROOT/build/pdk', stderr.getvalue())
            self.assertEqual(handoff.main(['build', '--pdk', str(self.pdk), '--out', str(self.out),
                                           '--wire-ff', '5']), 2)
            self.assertIn('requires --wire-ff 4', stderr.getvalue())
        self.assertFalse(self.out.exists())

    def test_build_reuses_completed_work_and_refuses_tampered_evidence(self):
        with patch.object(handoff, 'ROOT', self.root):
            built = handoff.build_handoff(self.pdk, self.out, reuse_work=self.source)
            self.assertEqual(built, self.verify())
            summary = self.source / 'grid/summary.json'
            summary.write_bytes(summary.read_bytes() + b' ')
            with self.assertRaisesRegex(ValueError, 'Reused work evidence SHA-256'):
                handoff.build_handoff(self.pdk, self.root / 'other', reuse_work=self.source)

    def test_power_bindings_and_power_only_scope(self):
        record = self.create_power_views()
        self.assertEqual(self.export(power_dir=self.power), self.verify(power_dir=self.power))
        record_path = self.power / 'power-record.json'
        entry = record['files'][self.view]
        for target, key, diagnostic in ((record, 'qualification_sha256', 'qualification SHA-256'),
                                        (entry, 'timing_sha256', 'timing parent SHA-256'),
                                        (entry, 'candidate_sha256', 'candidate SHA-256')):
            with self.subTest(field=key):
                original = target[key]
                target[key] = '0' * 64
                write_json(record_path, record)
                with self.assertRaisesRegex(ValueError, diagnostic):
                    self.verify(power_dir=self.power)
                target[key] = original
        candidate = self.power / self.view
        self.assertIn(b'values ("0.05', candidate.read_bytes())
        candidate.write_bytes(candidate.read_bytes().replace(b'values ("0.05', b'values ("0.06', 1))
        entry['candidate_sha256'] = digest(candidate)
        write_json(record_path, record)
        with self.assertRaisesRegex(ValueError, 'changes its qualified timing AST'):
            self.verify(power_dir=self.power)

    def test_power_min_max_payloads_must_match_with_refreshed_digest(self):
        record = self.create_power_views()
        self.export(power_dir=self.power)
        name = f'zpdk45_clock_driver__{CORNERS["tt"][2]}__max.lib'
        candidate = self.power / name
        raw = candidate.read_bytes()
        for before, after in ((b'value : 0.02', b'value : 0.03'),
                              (b'power_lut_template (test)', b'power_lut_template (other)'),
                              (b'internal_power () {}', b'internal_power () { related_pin : A; }')):
            with self.subTest(group=before):
                self.assertIn(before, raw)
                candidate.write_bytes(raw.replace(before, after, 1))
                record['files'][name]['candidate_sha256'] = digest(candidate)
                write_json(self.power / 'power-record.json', record)
                diagnostic = 'Minimum and maximum Liberty power payloads differ at tt'
                with self.assertRaisesRegex(ValueError, diagnostic):
                    handoff.export_handoff(self.source, self.root / 'second', self.pdk, power_dir=self.power)
                with self.assertRaisesRegex(ValueError, diagnostic):
                    self.verify(power_dir=self.power)
        self.assertFalse((self.root / 'second').exists())

    def test_duplicate_keys_nonfinite_numbers_and_non_utf8_json(self):
        self.create_power_views()
        self.export()
        record_path = self.power / 'power-record.json'
        raw = record_path.read_bytes()
        for fragment, diagnostic in ((b'"nested": {"x": 1, "x": 2}, ', 'Duplicate JSON key'),
                                     (b'"x": NaN, ', 'Nonfinite JSON number'),
                                     (b'"x": Infinity, ', 'Nonfinite JSON number'),
                                     (b'"x": 1e9999, ', 'Nonfinite JSON number'),
                                     (b'"x": "\xff", ', 'utf-8')):
            with self.subTest(fragment=fragment):
                record_path.write_bytes(b'{' + fragment + raw[1:])
                with self.assertRaisesRegex(ValueError, diagnostic):
                    self.verify(power_dir=self.power)
        for relative in (handoff.QUALIFICATION, handoff.PHYSICAL_RESULT, handoff.MANIFEST):
            with self.subTest(relative=relative):
                path = self.out / relative
                raw = path.read_bytes()
                path.write_bytes(b'{"extra": 0, "extra": 1, ' + raw[1:])
                with self.assertRaisesRegex(ValueError, 'Duplicate JSON key'):
                    self.verify()
                path.write_bytes(raw)
