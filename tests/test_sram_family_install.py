# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise staging, relocation and Tcl loading of the selected SRAM family."""
from hashlib import sha256
import json
from pathlib import Path
from select import select
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.sram.timing.check import _release_kit, fixture
from generators.digital.liberty.characterize.identity import json_bytes
from generators.digital.liberty.config import CORNERS
from generators.digital.library import LIBERTY_PATH, read
from generators.sram import install
from generators.sram.contract import resolve_member
from generators.sram.core import schematic
from generators.sram.liberty_release import SYNTHETIC, regenerate_release, release_record
from generators.sram.timing.liberty import library_name

ROOT = Path(__file__).resolve().parents[1]
MASTER_4X2 = 'ZPDK45_SRAM_4X2'
MASTER_8X2 = 'ZPDK45_SRAM_8X2'
MASTER_8X4 = 'ZPDK45_SRAM_8X4'
LIBRARIES = {
    MASTER_4X2: Path('libs.ref/zpdk45_sram'),
    MASTER_8X2: Path('libs.ref/zpdk45_sram_8x2'),
    MASTER_8X4: Path('libs.ref/zpdk45_sram_8x4'),
}
PROVENANCE = {MASTER_8X2: SYNTHETIC, MASTER_8X4: SYNTHETIC}
LOADER = Path('libs.tech/openroad/zpdk45_sram.tcl')
STANDARD_LEFS = ('libs.tech/lef/zpdk45.tech.lef', 'libs.ref/zpdk45_std/lef/zpdk45_std.lef')


def snapshot(kit):
    paths = [kit / LOADER]
    for library in LIBRARIES.values():
        paths.extend(path for path in (kit / library).rglob('*') if path.is_file())
    return {path.relative_to(kit).as_posix(): sha256(path.read_bytes()).hexdigest()
            for path in paths}


def view(kit, master, extension):
    return kit / LIBRARIES[master] / extension / f'{master}.{extension}'


def liberty(kit, master, corner, side):
    name = library_name(resolve_member(master), corner, side)
    return kit / LIBRARIES[master] / 'liberty' / f'{name}.lib'


def fixture_release(directory, master):
    contract = resolve_member(master)
    pairs = {corner: tuple(fixture(contract, corner, side) for side in ('min', 'max'))
             for corner in CORNERS}
    record = release_record(pairs, freeze_sha256='1' * 64, collection_sha256='2' * 64,
                            contract=contract)
    directory.mkdir()
    (directory / 'record.json').write_bytes(json_bytes(record))
    for filename, raw in regenerate_release(record, contract=contract).items():
        (directory / filename).write_bytes(raw)


class SramFamilyInstall(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        cls.work = Path(cls.enterClassContext(TemporaryDirectory(prefix='sram-family-', dir=build)))
        cls.sources = {MASTER_4X2: ROOT / 'sram/liberty'}
        for master in PROVENANCE:
            source = cls.work / master
            fixture_release(source, master)
            cls.sources[master] = source
        cls.legacy = cls.work / 'legacy kit'
        _release_kit(cls.legacy)
        install.install_views(cls.legacy)
        cls.family = shutil.copytree(cls.legacy, cls.work / 'family kit')
        cls.installed = install.install_family(cls.family, cls.sources, provenance=PROVENANCE)

    def setUp(self):
        self.case = Path(self.enterContext(TemporaryDirectory(dir=self.work)))
        self.kit = shutil.copytree(self.family, self.case / 'relocated kit', symlinks=True)

    def load(self, kit, corner, masters=None, *, read_lef=True):
        script = self.case / 'load.tcl'
        commands = 'proc read_liberty {side path} { puts "liberty\\t$side\\t$path" }\n'
        if read_lef:
            commands += 'proc read_lef {path} { puts "lef\\t$path" }\n'
        script.write_text(commands + '''
source [lindex $argv 0]
if {[catch {zpdk45::load_sram {*}[lrange $argv 1 end]} reason]} {
    puts stderr $reason
    exit 1
}
''', encoding='ascii')
        arguments = [str(kit / LOADER), corner]
        if masters is not None:
            arguments.append(' '.join(masters))
        result = subprocess.run(['tclsh', str(script), *arguments], cwd=self.case,
                                capture_output=True, text=True, timeout=30)
        calls = [tuple(line.split('\t')) for line in result.stdout.splitlines()]
        return result, calls

    def expected_loads(self, kit, corner, masters, *, read_lef=True, legacy=False):
        def pair(paths):
            return [('liberty', f'-{side}', str(path if legacy else path.resolve()))
                    for side, path in zip(('min', 'max'), paths, strict=True)]

        calls = pair(read(kit / LIBERTY_PATH).timing(corner))
        lefs = [('lef', str(kit / name)) for name in STANDARD_LEFS]
        if read_lef and not legacy:
            calls.extend(lefs)
        for master in masters:
            calls.extend(pair(liberty(kit, master, corner, side) for side in ('min', 'max')))
            path = view(kit, master, 'lef')
            lef = ('lef', str(path if legacy else path.resolve()))
            if read_lef:
                (lefs if legacy else calls).append(lef)
        if read_lef and legacy:
            calls.extend(lefs)
        return calls

    def assert_loads(self, kit, corner, masters=None, *, read_lef=True, legacy=False):
        result, calls = self.load(kit, corner, masters, read_lef=read_lef)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, self.expected_loads(kit, corner, masters or (MASTER_4X2,),
                                                    read_lef=read_lef, legacy=legacy))

    def assert_refuses_loads(self, reason, masters, *, corner='tt'):
        result, calls = self.load(self.kit, corner, masters)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(reason, result.stderr)
        self.assertEqual(calls, [])

    def assert_verified(self, kit, masters):
        kinds = {m: PROVENANCE[m] for m in masters if m in PROVENANCE}
        verified = install.verify_family(kit, provenance=kinds)
        self.assertEqual(tuple(verified), tuple(masters))
        for master, (contract, views) in verified.items():
            library = kit / LIBRARIES[master]
            self.assertEqual(contract, resolve_member(master))
            self.assertEqual((library / 'macro.json').read_bytes(), contract.raw)
            self.assertEqual(views, (
                *(view(kit, master, extension) for extension in ('gds', 'cdl', 'lef')),
                library / 'verilog' / f'{master}.v',
                library / 'verilog' / f'{master}_blackbox.v',
            ))
            for source in self.sources[master].iterdir():
                self.assertEqual((library / 'liberty' / source.name).read_bytes(), source.read_bytes())

    def test_legacy_install_bytes_and_loader_match_baseline(self):
        files = snapshot(self.legacy)
        # Recorded from the unmodified installer using the pinned KLayout module.
        self.assertEqual(len(files), 15)
        self.assertEqual(sha256(json.dumps(files, sort_keys=True).encode('ascii')).hexdigest(),
                         '8e360bf49b3070b23fa779c5fb36f04fac6156414566e73b86250394e60b3645')
        self.assertEqual(install.verify_views(self.legacy)[0].data['master'], MASTER_4X2)
        for corner in CORNERS:
            with self.subTest(corner=corner):
                self.assert_loads(self.legacy, corner, legacy=True)
                self.assert_loads(self.kit, corner)

    def test_copied_and_moved_family(self):
        self.assertEqual(self.installed, {master: self.family / path
                                          for master, path in LIBRARIES.items()})
        self.assert_verified(self.kit, LIBRARIES)
        self.kit = self.kit.rename(self.case / 'moved kit')
        self.assert_verified(self.kit, LIBRARIES)
        self.assertEqual(len(snapshot(self.kit)), 43)
        masters = (MASTER_8X4, MASTER_4X2, MASTER_8X2)
        for corner in CORNERS:
            with self.subTest(corner=corner):
                self.assert_loads(self.kit, corner, masters)
                self.assert_loads(self.kit, corner, masters, read_lef=False)

    def test_loader_through_symlinked_kit_root(self):
        alias = self.case / 'kit alias'
        alias.symlink_to(self.kit.name, target_is_directory=True)
        paths = (alias, alias.relative_to(self.case))
        masters = tuple(LIBRARIES)
        expected = self.expected_loads(self.kit, 'tt', masters)
        for kit in paths:
            with self.subTest(kit=kit):
                result, calls = self.load(kit, 'tt', masters)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(calls, expected)

        target = view(alias, MASTER_8X4, 'lef')
        outside = target.rename(self.case / target.name)
        target.symlink_to(outside)
        for kit in paths:
            with self.subTest(kit=kit, external_link=True):
                result, calls = self.load(kit, 'tt', masters)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(f'{target.name}: resolves outside the installed kit', result.stderr)
                self.assertEqual(calls, [])

    def test_single_selected_master_replaces_family(self):
        installed = install.install_family(self.kit, {MASTER_8X2: self.sources[MASTER_8X2]},
                                           provenance={MASTER_8X2: SYNTHETIC})
        self.assertEqual(installed, {MASTER_8X2: self.kit / LIBRARIES[MASTER_8X2]})
        self.kit = self.kit.rename(self.case / 'single moved kit')
        self.assert_verified(self.kit, (MASTER_8X2,))
        self.assertFalse((self.kit / LIBRARIES[MASTER_4X2]).exists())
        self.assertFalse((self.kit / LIBRARIES[MASTER_8X4]).exists())
        self.assert_loads(self.kit, 'ff', (MASTER_8X2,))
        self.assert_refuses_loads(f'Unknown SRAM master: {MASTER_4X2}', None)

    def test_verify_relocated_selections_in_fresh_process_without_checkout_contract(self):
        code = self.case / 'verifier code'
        for package in ('generators', 'env'):
            for source in (ROOT / package).rglob('*.py'):
                destination = code / source.relative_to(ROOT)
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, destination)
        self.assertFalse((code / 'generators/sram/macro.json').exists())
        kit = shutil.copytree(self.legacy, self.case / 'initial single kit')
        synthetic = {MASTER_8X2: SYNTHETIC}
        install.install_family(kit, {MASTER_8X2: self.sources[MASTER_8X2]}, provenance=synthetic)
        kit = kit.rename(self.case / 'relocated single kit')
        script = '''
import json
import sys
sys.path.insert(0, sys.argv[1])
from generators.sram.contract import CONTRACT_PATH
from generators.sram.install import verify_family
assert not CONTRACT_PATH.exists(), CONTRACT_PATH
for master, (contract, views) in verify_family(sys.argv[2], provenance=json.loads(sys.argv[3])).items():
    assert all(path.is_file() for path in views)
    print(master, contract.data['master'], len(views))
'''
        for path, kinds, masters in ((self.kit, PROVENANCE, LIBRARIES),
                                     (kit, synthetic, synthetic)):
            with self.subTest(kit=path.name):
                result = subprocess.run(
                    [sys.executable, '-I', '-B', '-c', script, str(code), str(path), json.dumps(kinds)],
                    cwd=code, capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), [f'{m} {m} 5' for m in masters])

    def test_verify_views_accepts_measured_default_in_family(self):
        contract, views = install.verify_views(self.kit, provenance=PROVENANCE)
        self.assertEqual(contract.data['master'], MASTER_4X2)
        self.assertEqual(views[2], view(self.kit, MASTER_4X2, 'lef'))
        install.install_family(self.kit, {MASTER_4X2: self.sources[MASTER_4X2]})
        verified = install.verify_family(self.kit)
        self.assertEqual(tuple(verified), (MASTER_4X2,))
        self.assertEqual(install.verify_views(self.kit), verified[MASTER_4X2])
        self.assert_loads(self.kit, 'tt')
        loader = self.kit / LOADER
        loader.write_bytes(loader.read_bytes() + b'\n')
        with self.assertRaisesRegex(ValueError, 'bytes differ from regenerated SRAM family loader'):
            install.verify_views(self.kit)

    def test_synthetic_timing_requires_explicit_provenance(self):
        with self.assertRaisesRegex(ValueError, f'{MASTER_8X2}.*expected measured provenance'):
            install.verify_family(self.kit)
        before = snapshot(self.kit)
        with self.assertRaisesRegex(ValueError, f'{MASTER_8X2}.*expected measured provenance'):
            install.install_family(self.kit, {MASTER_8X2: self.sources[MASTER_8X2]})
        self.assertEqual(snapshot(self.kit), before)

    def test_foreign_lef_and_cdl_even_with_refreshed_hashes(self):
        directory = self.kit / LIBRARIES[MASTER_8X2]
        manifest = directory / 'views.json'
        for extension, reason in (('lef', 'expected a LEF block'), ('cdl', 'missing subcircuit')):
            with self.subTest(extension=extension):
                target = view(self.kit, MASTER_8X2, extension)
                original, original_manifest = target.read_bytes(), manifest.read_bytes()
                raw = view(self.kit, MASTER_8X4, extension).read_bytes()
                target.write_bytes(raw)
                if extension == 'lef':
                    self.assert_refuses_loads(f'{target.name}: SHA-256 differs', tuple(LIBRARIES))
                record = json.loads(original_manifest)
                record['files'][target.relative_to(directory).as_posix()] = sha256(raw).hexdigest()
                manifest.write_bytes(json_bytes(record))
                try:
                    with self.assertRaisesRegex(ValueError, f'{MASTER_8X2}.*{target.name}.*{reason}'):
                        install.verify_family(self.kit, provenance=PROVENANCE)
                finally:
                    target.write_bytes(original)
                    manifest.write_bytes(original_manifest)

    def test_foreign_liberty_even_with_refreshed_hash(self):
        target = liberty(self.kit, MASTER_8X4, 'tt', 'max')
        target.write_bytes(liberty(self.kit, MASTER_8X2, 'tt', 'max').read_bytes())
        self.assert_refuses_loads(f'{target.name}: SHA-256 differs', tuple(LIBRARIES))
        record = target.parent / 'record.json'
        bindings = json.loads(record.read_bytes())
        entry, = (entry for entry in bindings['files'] if entry['filename'] == target.name)
        entry['sha256'] = sha256(target.read_bytes()).hexdigest()
        record.write_bytes(json_bytes(bindings))
        with self.assertRaisesRegex(ValueError, f'{MASTER_8X4}.*{target.name}.*Expected SRAM library'):
            install.verify_family(self.kit, provenance=PROVENANCE)

    def test_missing_corner_side_checks_all_requested_masters_before_loading(self):
        target = liberty(self.kit, MASTER_8X4, 'ff', 'max')
        target.unlink()
        with self.assertRaisesRegex(ValueError, f'{MASTER_8X4}.*{target.name}.*missing'):
            install.verify_family(self.kit, provenance=PROVENANCE)
        self.assert_refuses_loads(f'{target.name}: missing Liberty view', tuple(LIBRARIES), corner='ff')
        self.assert_loads(self.kit, 'ff', (MASTER_8X2,))

    def test_changed_standard_timing_fails_before_loading(self):
        target = read(self.kit / LIBERTY_PATH).timing('ss')[0]
        target.write_bytes(target.read_bytes() + b'\n')
        with self.assertRaisesRegex(ValueError, f'{target.name}.*SHA-256 differs'):
            install.verify_family(self.kit, provenance=PROVENANCE)
        self.assert_refuses_loads(f'{target.name}: SHA-256 differs', tuple(LIBRARIES), corner='ss')

    def test_matching_external_links_are_refused_before_loading(self):
        paths = (
            (view(self.kit, MASTER_8X4, 'lef'), 'expected a regular SRAM view file'),
            (liberty(self.kit, MASTER_8X4, 'tt', 'min'), 'symbolic links are unsafe'),
            (read(self.kit / LIBERTY_PATH).timing('tt')[0], 'resolves outside the installed kit'),
            (self.kit / STANDARD_LEFS[0], 'resolves outside the installed kit'),
        )
        for target, reason in paths:
            with self.subTest(path=target.name):
                outside = target.rename(self.case / target.name)
                # Use a relative link followed by another link, with a sibling
                # directory name that shares the kit's full path prefix.
                sibling = self.case / (self.kit.name + ' external')
                sibling.mkdir(exist_ok=True)
                link = sibling / target.name
                link.symlink_to(outside)
                target.symlink_to(link.relative_to(target.parent.resolve(), walk_up=True))
                self.assertEqual(target.read_bytes(), outside.read_bytes())
                try:
                    self.assert_refuses_loads('resolves outside the installed kit', tuple(LIBRARIES))
                    with self.assertRaisesRegex(ValueError, reason):
                        install.verify_family(self.kit, provenance=PROVENANCE)
                finally:
                    target.unlink()
                    outside.rename(target)

    def test_matching_external_parent_link_is_refused_before_loading(self):
        target = self.kit / STANDARD_LEFS[1]
        raw = target.read_bytes()
        outside = target.parent.rename(self.case / 'external lef')
        target.parent.symlink_to(outside, target_is_directory=True)
        self.assertEqual(target.read_bytes(), raw)
        self.assert_refuses_loads('resolves outside the installed kit', tuple(LIBRARIES))
        with self.assertRaisesRegex(ValueError, 'zpdk45_std.lef: resolves outside the installed kit'):
            install.verify_family(self.kit, provenance=PROVENANCE)

    def test_matching_external_standard_cell_record_is_refused(self):
        legacy = shutil.copytree(self.legacy, self.case / 'legacy kit')
        for kit in (self.kit, legacy):
            target = kit / LIBERTY_PATH / 'record.json'
            outside = target.rename(self.case / (kit.name + '.json'))
            target.symlink_to(outside)
            self.assertEqual(target.read_bytes(), outside.read_bytes())
            reason = 'record.json: resolves outside the installed kit'
            with self.assertRaisesRegex(ValueError, reason):
                if kit == self.kit:
                    install.verify_family(kit, provenance=PROVENANCE)
                else:
                    install.verify_views(kit)

    def test_unknown_master_and_corner_are_refused_before_loading(self):
        self.assert_refuses_loads('Unknown SRAM master: OTHER', (MASTER_4X2, 'OTHER'))
        self.assert_refuses_loads('Unknown SRAM Liberty corner: invalid', None, corner='invalid')
        with self.assertRaisesRegex(ValueError, 'Unknown SRAM master.*OTHER'):
            install.install_family(self.kit, {'OTHER': self.sources[MASTER_8X2]})

    def test_manifest_and_loader_bindings_reject_relocated_changes(self):
        library = self.kit / LIBRARIES[MASTER_8X4]
        cases = (
            (library / 'macro.json', 'contract differs from catalog master'),
            (library / 'views.json', 'bytes differ from regenerated SRAM family loader'),
            (library / 'liberty/record.json', 'bytes differ from regenerated SRAM family loader'),
            (library / 'verilog' / f'{MASTER_8X4}_blackbox.v', 'SHA-256 differs'),
            (self.kit / LOADER, 'bytes differ from regenerated SRAM family loader'),
        )
        for path, reason in cases:
            with self.subTest(path=path.name):
                original = path.read_bytes()
                path.write_bytes(original + b'\n')
                try:
                    with self.assertRaisesRegex(ValueError, reason):
                        install.verify_family(self.kit, provenance=PROVENANCE)
                finally:
                    path.write_bytes(original)
        foreign = library / 'lef/foreign.lef'
        shutil.copyfile(view(self.kit, MASTER_8X2, 'lef'), foreign)
        with self.assertRaisesRegex(ValueError, 'foreign.lef: unexpected SRAM view entry'):
            install.verify_family(self.kit, provenance=PROVENANCE)
        foreign.unlink()
        view(self.kit, MASTER_8X4, 'gds').unlink()
        with self.assertRaisesRegex(ValueError, f'{MASTER_8X4}.gds: missing SRAM view file'):
            install.verify_family(self.kit, provenance=PROVENANCE)

    def test_stage_failure_leaves_legacy_install_intact_and_retry_installs_family(self):
        kit = shutil.copytree(self.legacy, self.case / 'prior kit')
        before = snapshot(kit)
        siblings = set((kit / 'libs.ref').iterdir())
        write_cdl = schematic.write_cdl

        def fail_last_member(path, contract):
            if contract.data['master'] == MASTER_8X4:
                raise OSError('injected staging failure')
            write_cdl(path, contract)

        with patch.object(schematic, 'write_cdl', side_effect=fail_last_member):
            with self.assertRaisesRegex(OSError, 'injected staging failure'):
                install.install_family(kit, self.sources, provenance=PROVENANCE)
        self.assertEqual(snapshot(kit), before)
        self.assertEqual(set((kit / 'libs.ref').iterdir()), siblings)
        install.verify_views(kit)
        self.assert_loads(kit, 'tt', legacy=True)
        install.install_family(kit, self.sources, provenance=PROVENANCE)
        self.assert_verified(kit, LIBRARIES)

    def test_staging_rejects_incomplete_replacement_liberty(self):
        source = shutil.copytree(self.sources[MASTER_8X2], self.case / 'incomplete release')
        missing = liberty(self.kit, MASTER_8X2, 'ss', 'min').name
        (source / missing).unlink()
        before = snapshot(self.kit)
        with self.assertRaisesRegex(ValueError, f'{MASTER_8X2}.*{missing}.*missing'):
            install.install_family(self.kit, {MASTER_8X2: source},
                                   provenance={MASTER_8X2: SYNTHETIC})
        self.assertEqual(snapshot(self.kit), before)
        self.assert_verified(self.kit, LIBRARIES)

    def test_publication_failure_rolls_back_libraries_and_loader(self):
        before = snapshot(self.kit)
        rename = Path.rename

        for renamed in (False, True):
            with self.subTest(renamed=renamed):
                def fail_loader(source, destination):
                    if source.name == 'new-loader':
                        if renamed:
                            rename(source, destination)
                        raise OSError('injected loader swap failure')
                    return rename(source, destination)

                with patch.object(Path, 'rename', autospec=True, side_effect=fail_loader):
                    with self.assertRaisesRegex(OSError, 'injected loader swap failure'):
                        install.install_family(self.kit, {MASTER_8X2: self.sources[MASTER_8X2]},
                                               provenance={MASTER_8X2: SYNTHETIC})
                self.assertEqual(snapshot(self.kit), before)
                self.assert_verified(self.kit, LIBRARIES)

    def test_tcl_load_stays_on_sourced_generation_during_reinstall(self):
        script = self.case / 'concurrent-load.tcl'
        script.write_text(r'''
proc check_open {path} {
    set channel [open $path rb]
    set first [read $channel 1]
    close $channel
    if {$first eq ""} { error "empty file: $path" }
}
proc read_liberty {side path} {
    if {![info exists ::started]} {
        set ::started 1
        puts "checked"
        flush stdout
        gets stdin
    }
    check_open $path
    puts "liberty\t$side\t$path"
}
proc read_lef {path} {
    check_open $path
    puts "lef\t$path"
}
source [lindex $argv 0]
zpdk45::load_sram tt [lrange $argv 1 end]
''', encoding='ascii')
        old_calls = self.expected_loads(self.kit, 'tt', LIBRARIES)
        old_lef = view(self.kit, MASTER_8X2, 'lef').resolve()
        with subprocess.Popen(['tclsh', str(script), str(self.kit / LOADER), *LIBRARIES],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as reader:
            try:
                self.assertTrue(select([reader.stdout], [], [], 30)[0], 'Tcl reader did not reach reads')
                self.assertEqual(reader.stdout.readline(), 'checked\n')
                rename = Path.rename

                def check_during_publish(source, destination):
                    if source.name == 'new-loader':
                        self.assertFalse((self.kit / LIBRARIES[MASTER_4X2]).exists())
                        result, calls = self.load(self.kit, 'tt', tuple(LIBRARIES))
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(calls, old_calls)
                    return rename(source, destination)

                with patch.object(Path, 'rename', autospec=True, side_effect=check_during_publish):
                    install.install_family(self.kit, {MASTER_8X2: self.sources[MASTER_8X2]},
                                           provenance={MASTER_8X2: SYNTHETIC})
                output, errors = reader.communicate('\n', timeout=30)
                self.assertEqual(reader.returncode, 0, errors)
                self.assertEqual([tuple(line.split('\t')) for line in output.splitlines()], old_calls)
            finally:
                if reader.poll() is None:
                    reader.kill()
        self.assert_verified(self.kit, (MASTER_8X2,))
        self.assert_loads(self.kit, 'tt', (MASTER_8X2,))
        self.assertNotEqual(view(self.kit, MASTER_8X2, 'lef').resolve(), old_lef)
