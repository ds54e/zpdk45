# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Offline runtime extraction, isolation and smoke-report failure controls."""
import copy
import io
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tarfile
import unittest

from unittest import mock

from tests.test_env import ToolPrefixTest, WorkspaceTest, ENV, ROOT, oci_archive, executable
import digital_tools as digital
import check_tools
import install_tools
import lock
from checks.digital.tools.check import (clean, slacks, database_counts, run,
                                        READLINE_NOTICE, control_detected)


def layer(entries):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode='w') as archive:
        for entry in entries:
            name, kind, payload = entry[:3]
            member = tarfile.TarInfo(name)
            member.type = kind
            member.mode = entry[3] if len(entry) == 4 else 0o755
            if kind == tarfile.REGTYPE:
                payload = payload.encode()
                member.size = len(payload)
                archive.addfile(member, io.BytesIO(payload))
            else:
                member.linkname = payload
                archive.addfile(member)
    data.seek(0)
    return tarfile.open(fileobj=data)


class ExtractionTests(WorkspaceTest):
    def apply(self, entries):
        with layer(entries) as archive:
            digital.apply_layer(archive, self.root.resolve())

    def image(self, layers):
        payloads = []
        for entries in layers:
            with layer(entries) as archive:
                archive.fileobj.seek(0)
                payloads.append(archive.fileobj.read())
        image = self.root / 'fixture.oci.tar'
        identity = oci_archive(image, layer_bytes=payloads)
        lock.verify_image(image, identity)
        return image

    def escaping_layers(self):
        # The external target is private test scratch, never a host directory.
        outside = self.root / 'outside'
        outside.mkdir()
        link = digital.TREES[0] + '/escape'
        image = self.image([[(link, tarfile.SYMTYPE, str(outside))],
                            [(link + '/attempt', tarfile.REGTYPE, 'escaped')]])
        return image, outside, link

    def test_two_layer_absolute_symlink_escape_is_refused(self):
        image, outside, _ = self.escaping_layers()
        with self.assertRaisesRegex(ValueError, 'link leaves selected runtime'):
            digital.unpack(image, self.root / 'runtime')
        self.assertEqual(list(outside.iterdir()), [])

    def test_two_layer_symlink_parent_containment_is_independent(self):
        image, outside, link = self.escaping_layers()
        root = self.root / 'runtime'
        contained = digital.contained
        creation = True

        def allow_link_creation(root, path):
            nonlocal creation
            # Bypass only the first layer's immediate link checks. The later
            # write must still be refused by the parent containment guard.
            if path == root / link and creation:
                creation = False
                return path
            return contained(root, path)

        with mock.patch.object(digital, 'link_target', return_value=str(outside)), \
             mock.patch.object(digital, 'contained', side_effect=allow_link_creation), \
             self.assertRaisesRegex(ValueError, 'archive path escapes destination'):
            digital.unpack(image, root)
        self.assertEqual(list(outside.iterdir()), [])

    def test_two_layer_final_link_sweep_is_independent(self):
        image, outside, _ = self.escaping_layers()
        apply = digital.apply_layer

        def unchecked_layer(archive, root):
            # Disable earlier checks only while applying layers, leaving the
            # final sweep real. All writes stay inside private test scratch.
            with mock.patch.object(digital, 'link_target', return_value=str(outside)), \
                 mock.patch.object(digital, 'contained', side_effect=lambda root, path: path):
                apply(archive, root)

        with mock.patch.object(digital, 'apply_layer', side_effect=unchecked_layer), \
             self.assertRaisesRegex(ValueError, 'archive path escapes destination'):
            digital.unpack(image, self.root / 'runtime')
        # Prove the later member reached the escaped target before the sweep.
        self.assertEqual((outside / 'attempt').read_text(), 'escaped')

    def test_hardlink_to_omitted_image_file_is_refused(self):
        source = 'omitted/source'
        image = self.image([[(source, tarfile.REGTYPE, 'not installed'),
                             (digital.TREES[0] + '/hardlink', tarfile.LNKTYPE, source)]])
        with self.assertRaisesRegex(ValueError, 'link leaves selected runtime'):
            digital.unpack(image, self.root / 'runtime')

    def test_hardlink_source_containment_is_independent(self):
        outside = self.root / 'outside'
        outside.mkdir()
        source = outside / 'source'
        source.write_text('private outside fixture')
        link = digital.TREES[0] + '/hardlink'
        image = self.image([[(link, tarfile.LNKTYPE, 'omitted/source')]])
        root = self.root / 'runtime'
        # Bypass link-target selection only, leaving the second-pass source
        # containment guard real. The outside file is private test scratch.
        with mock.patch.object(digital, 'link_target', return_value=str(source)), \
             self.assertRaisesRegex(ValueError, 'archive path escapes destination'):
            digital.unpack(image, root)
        self.assertFalse((root / link).exists())

    def test_later_layer_replaces_directory_file_and_symlink(self):
        tree = digital.TREES[0]
        image = self.image([
            [(tree + '/directory/stale', tarfile.REGTYPE, 'old'),
             (tree + '/file', tarfile.REGTYPE, 'old'),
             (tree + '/target/kept', tarfile.REGTYPE, 'keep'),
             (tree + '/symlink', tarfile.SYMTYPE, 'target')],
            [(tree + '/directory', tarfile.REGTYPE, 'new file'),
             (tree + '/file', tarfile.DIRTYPE, ''),
             (tree + '/file/new', tarfile.REGTYPE, 'new directory'),
             (tree + '/symlink', tarfile.DIRTYPE, ''),
             (tree + '/symlink/new', tarfile.REGTYPE, 'new directory')]])
        root = self.root / 'runtime'
        digital.unpack(image, root)
        self.assertEqual((root / tree / 'directory').read_text(), 'new file')
        self.assertFalse((root / tree / 'symlink').is_symlink())
        for name in ('file', 'symlink'):
            directory = root / tree / name
            self.assertEqual([p.name for p in directory.iterdir()], ['new'])
            self.assertEqual((directory / 'new').read_text(), 'new directory')
        self.assertEqual((root / tree / 'target/kept').read_text(), 'keep')
        self.assertFalse((root / tree / 'target/new').exists())

    def test_installed_file_permissions_mask_special_bits(self):
        entries = [(digital.TREES[0] + '/mode-' + str(mode), tarfile.REGTYPE, 'data', mode)
                   for mode in (0o7777, 0o6751, 0o1640, 0o600)]
        image = self.image([entries])
        root = self.root / 'runtime'
        digital.unpack(image, root)
        prefix = self.root / 'prefix'
        digital.install(root, prefix)
        for name, _, _, mode in entries:
            with self.subTest(mode=oct(mode)):
                self.assertEqual((prefix / digital.RUNTIME / name).stat().st_mode & 0o7777,
                                 mode & 0o777)

    def test_runtime_selection_excludes_data_and_development_files(self):
        self.assertTrue(digital.selected(digital.PROGRAMS['yosys']))
        # Both unmodified tools link this library even when the Tcl package
        # scripts are absent, so retain it as an ELF runtime dependency.
        self.assertTrue(digital.selected('usr/lib/x86_64-linux-gnu/libtclreadline-2.3.8.so'))
        for name in ('OpenROAD-flow-scripts/flow/platforms/fixture/cells.lib',
                     'OpenROAD-flow-scripts/flow/scripts/fixture.tcl',
                     'usr/lib/tcltk/x86_64-linux-gnu/tclreadline2.3.8/tclreadlineInit.tcl',
                     digital.INSTALL + 'yosys/bin/yosys-config',
                     'usr/local/lib/python3.10/package.py',
                     'usr/lib/x86_64-linux-gnu/libomp.so.5',
                     'usr/local/lib/libfixture.a'):
            self.assertFalse(digital.selected(name), name)
            self.apply([(name, tarfile.REGTYPE, 'excluded fixture')])
            self.assertFalse((self.root / name).exists())

    def test_source_record_names_the_selected_directories(self):
        record = json.loads((ROOT / 'sources/openroad-orfs-26Q2.json').read_text())
        directories = {str(Path(path).parent) for path in digital.PROGRAMS.values()}
        directories.update(digital.TREES)
        directories.update(digital.LIBRARIES)
        self.assertEqual(set(record['installation']['directories']), directories)
        self.assertEqual(record['installation']['excluded_library_aliases'], list(digital.EXCLUDED_ALIASES))

    def test_whiteouts_opaque_directories_order_and_special_files(self):
        tree = digital.TREES[0]
        self.apply([(tree + '/deleted', tarfile.REGTYPE, 'old'),
                    (tree + '/kept', tarfile.REGTYPE, 'old'),
                    (tree + '/opaque/old', tarfile.REGTYPE, 'old')])
        # Whiteouts are applied to the lower layer, even if they follow a
        # newly added file or replacement in tar order.
        self.apply([(tree + '/opaque/new', tarfile.REGTYPE, 'new'),
                    (tree + '/opaque/.wh..wh..opq', tarfile.REGTYPE, ''),
                    (tree + '/.wh.deleted', tarfile.REGTYPE, ''),
                    (tree + '/kept', tarfile.REGTYPE, 'new'),
                    (tree + '/device', tarfile.CHRTYPE, ''),
                    (tree + '/fifo', tarfile.FIFOTYPE, '')])
        self.assertFalse((self.root / tree / 'deleted').exists())
        self.assertFalse((self.root / tree / 'opaque/old').exists())
        self.assertEqual((self.root / tree / 'opaque/new').read_text(), 'new')
        self.assertEqual((self.root / tree / 'kept').read_text(), 'new')
        self.assertFalse((self.root / tree / 'device').exists())
        self.assertFalse((self.root / tree / 'fifo').exists())

    def test_absolute_library_links_rebased_and_hardlinks_copied(self):
        root = digital.LIBRARIES[0]
        self.apply([(root + '/libfixture.so.1', tarfile.REGTYPE, 'runtime'),
                    (root + '/libfixture.so', tarfile.SYMTYPE, '/lib/x86_64-linux-gnu/libfixture.so.1'),
                    (root + '/libcopy.so', tarfile.LNKTYPE, root + '/libfixture.so.1')])
        link = self.root / root / 'libfixture.so'
        self.assertEqual(os.readlink(link), 'libfixture.so.1')
        self.assertEqual(link.read_text(), 'runtime')
        self.assertEqual((self.root / root / 'libcopy.so').read_text(), 'runtime')

    def test_escape_names_links_whiteouts_and_symlink_parents_refused(self):
        tree = digital.TREES[0]
        for name, kind, payload in [('/absolute', tarfile.REGTYPE, ''),
                ('omitted/../../escape', tarfile.REGTYPE, ''),
                (tree + '/.wh...', tarfile.REGTYPE, ''),
                (tree + '/bad', tarfile.SYMTYPE, '/outside'),
                (tree + '/bad', tarfile.SYMTYPE, '../../../../../../escape'),
                (tree + '/bad', tarfile.LNKTYPE, '../escape')]:
            with self.subTest(name=name, payload=payload), self.assertRaises(ValueError):
                self.apply([(name, kind, payload)])
        (self.root / tree / 'escape').symlink_to(self.root.parent, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.apply([(tree + '/escape/attempt', tarfile.REGTYPE, 'escape')])

    def test_outer_archive_absolute_and_traversal_members_are_rejected(self):
        archive = self.root / 'unsafe.oci.tar'
        for name in ('/absolute', 'blobs/../../escape'):
            identity = oci_archive(archive)
            with tarfile.open(archive, 'a') as output:
                output.addfile(tarfile.TarInfo(name))
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'unsafe OCI'):
                lock.verify_image(archive, identity)

    def test_corrupt_digital_image_refused_before_prefix_changes(self):
        cache = self.root / 'cache'; cache.mkdir()
        image = cache / 'digital.tar'
        identity = oci_archive(image, corrupt=True)
        pins = copy.deepcopy(self.data['inputs'])
        pin = next(i for i in pins if i['name'] == 'openroad')
        pin.update(filename=image.name, sha256=identity)
        prefix = self.root / 'prefix'
        prefix.mkdir(); (prefix / 'sentinel').write_text('unchanged')
        argv = ['install_tools.py', '--cache', str(cache), '--prefix', str(prefix)]
        wheel_inputs = lock.load_lock(lock.LIBRELANE_LOCK)
        with mock.patch.object(install_tools, 'load_lock', side_effect=[pins, wheel_inputs]), \
             mock.patch.object(install_tools, 'verify_cache'), \
             mock.patch.object(install_tools, 'BUILD_ROOT', self.root / 'build'), \
             mock.patch.object(install_tools, 'run', return_value=mock.Mock(stdout='3.12.15')), \
             mock.patch.object(sys, 'argv', argv), self.assertRaisesRegex(ValueError, 'SHA-256'):
            install_tools.main()
        self.assertEqual(list(prefix.iterdir()), [prefix / 'sentinel'])
        self.assertEqual((prefix / 'sentinel').read_text(), 'unchanged')

    def test_fresh_install_files_and_inventory_match_verified_archive_bytes(self):
        cache = self.root / 'cache'; cache.mkdir()
        payloads = {path: 'project binary fixture ' + name
                    for name, path in digital.PROGRAMS.items()}
        payloads[digital.LOADER] = 'project loader fixture'
        payloads[digital.TREES[0] + '/fixture.dat'] = 'project runtime data'
        payloads[digital.TREES[1] + '/tcl8.6/init.tcl'] = 'project Tcl data'
        entries = [(name, tarfile.REGTYPE, value) for name, value in payloads.items()]
        alias = digital.LIBRARIES[0] + '/libalias.so'
        entries.append((alias, tarfile.SYMTYPE, '/' + digital.LOADER))
        with layer(entries) as archive:
            archive.fileobj.seek(0)
            layer_bytes = archive.fileobj.read()
        image = cache / 'fixture.tar'
        identity = oci_archive(image, layer_bytes=layer_bytes)
        pin = dict(name='openroad', kind='image', filename=image.name, sha256=identity)
        prepared = digital.prepare(pin, cache, self.root / 'scratch')
        prefix = self.root / 'prefix'
        digital.install(prepared, prefix)
        runtime = prefix / digital.RUNTIME
        record = json.loads((runtime / digital.INVENTORY).read_text())
        self.assertEqual(record['image_sha256'], identity)
        # Expected bytes come from the archive fixture, independently of the
        # installer's hashing and path mapping implementation.
        expected = {name + '.bin' if name in digital.PROGRAMS.values() else name:
                    (name, payload.encode()) for name, payload in payloads.items()}
        expected[alias] = (alias, payloads[digital.LOADER].encode())
        for program in digital.PROGRAMS.values():
            expected[str(Path(program).parent / '.image-loader')] = (
                digital.LOADER, payloads[digital.LOADER].encode())
        self.assertEqual(set(record['files']), set(expected))
        for installed, (source, payload) in expected.items():
            self.assertEqual((runtime / installed).read_bytes(), payload)
            self.assertEqual(record['files'][installed], dict(
                archive_path=source, sha256=hashlib.sha256(payload).hexdigest()))
        digital.verify_programs(prefix, identity)

    def test_reinstallation_replaces_old_runtime_and_links_are_relative(self):
        source = self.root / 'source'; source.mkdir()
        for name, path in digital.PROGRAMS.items():
            p = source / path; p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(digital.wrapper(name)); p.chmod(0o755)
        prefix = self.root / 'prefix'
        digital.install(source, prefix)
        (prefix / digital.RUNTIME / 'stale').touch()
        digital.install(source, prefix)
        self.assertFalse((prefix / digital.RUNTIME / 'stale').exists())
        for name, path in digital.PROGRAMS.items():
            launcher = prefix / 'bin' / name
            self.assertFalse(os.readlink(launcher).startswith('/'))
            self.assertEqual(launcher.read_text(), digital.wrapper(name))


class WrapperTests(WorkspaceTest):
    def fake_runtime(self):
        root = self.root / 'original prefix' / digital.RUNTIME
        for path in digital.LIBRARIES:
            (root / path).mkdir(parents=True)
        for name, path in digital.PROGRAMS.items():
            program = root / path
            program.parent.mkdir(parents=True, exist_ok=True)
            program.write_text(digital.wrapper(name)); program.chmod(0o755)
            # A shell loader fixture checks both preflight and actual execution.
            loader = program.parent / '.image-loader'
            loader.write_text('''#!/bin/bash
set -eu
if [[ "$*" == *"--list"* ]]; then
    echo "libfixture.so => ${TCL_LIBRARY%/usr/share/tcltk/tcl8.6}/usr/local/lib/libfixture.so (0x0)"
    exit 0
fi
test -z "${LD_LIBRARY_PATH+x}${LD_PRELOAD+x}${LD_AUDIT+x}${ABC_RC+x}"
test "$TCL_LIBRARY" != poisoned
test -z "${TCLLIBPATH+x}"
test "$YOSYS_DATDIR" != poisoned
printf '%s\\n' "$@"
'''); loader.chmod(0o755)
        prefix = root.parent.parent
        (prefix / 'bin').mkdir()
        for name, path in digital.PROGRAMS.items():
            (prefix / 'bin' / name).symlink_to('../' + digital.RUNTIME + '/' + path)
        return prefix

    def test_move_copy_symlinks_cwd_isolation_and_arguments(self):
        prefix = self.fake_runtime()
        copied = self.root / 'copied prefix'
        shutil.copytree(prefix, copied, symlinks=True)
        shutil.rmtree(prefix)
        moved = self.root / 'moved prefix'; copied.rename(moved)
        for name in digital.PROGRAMS:
            symlink = self.root / ('alias-' + name)
            symlink.symlink_to(os.path.relpath(moved / 'bin' / name, symlink.parent))
            result = self.invoke([symlink, 'argument with spaces'], cwd=self.root,
                env=dict(os.environ, LD_LIBRARY_PATH='poisoned', TCL_LIBRARY='poisoned',
                         TCLLIBPATH='poisoned', YOSYS_DATDIR='poisoned', ABC_RC='poisoned'))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('argument with spaces\n', result.stdout)
            self.assertNotIn(str(prefix), result.stdout)
            self.assertIn({'openroad': '-no_init', 'sta': '-no_init',
                           'yosys': '--argv0', 'yosys-abc': '-s'}[name], result.stdout)

    def test_abc_startup_flag_is_applied_once_even_when_caller_supplies_it(self):
        prefix = self.fake_runtime()
        result = self.invoke([prefix / 'bin/yosys-abc', '-s', '-s', '-c', 'version'])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines().count('-s'), 1)

    def test_missing_runtime_directory_and_host_library_are_refused(self):
        prefix = self.fake_runtime()
        runtime = prefix / digital.RUNTIME
        missing = runtime / digital.LIBRARIES[-1]
        missing.rmdir()
        for name in digital.PROGRAMS:
            result = self.invoke([prefix / 'bin' / name, '-version'])
            self.assertEqual(result.returncode, 126)
            self.assertIn('missing library directory', result.stderr)
        missing.mkdir()
        loader = runtime / digital.PROGRAMS['openroad']
        loader = loader.parent / '.image-loader'
        loader.write_text('#!/bin/bash\necho "libfixture.so => /usr/lib/libfixture.so (0x0)"\n')
        result = self.invoke([prefix / 'bin/openroad', '-version'])
        self.assertEqual(result.returncode, 126)
        self.assertIn('library outside installation', result.stderr)


class DigitalVersionTests(ToolPrefixTest):
    def test_every_digital_wrong_or_missing_version_fails_despite_path(self):
        for name in check_tools.DIGITAL_COMMANDS:
            for missing in (False, True):
                with self.subTest(name=name, missing=missing):
                    prefix = self.fake_prefix(outputs={name: '99.99.99\n'})
                    if missing:
                        (prefix / 'bin' / name).unlink()
                    fallback = self.root / 'fallback'
                    fallback.mkdir(exist_ok=True)
                    expected = {'openroad': '26Q1-2938-g0e2d771c5e', 'sta': '3.1.0',
                                'yosys': 'Yosys 0.63+post (git sha1 fixture)'}[name]
                    executable(fallback / name, 'print(' + repr(expected) + ')\n')
                    result = self.invoke([sys.executable, self.env / 'check_tools.py', '--prefix', prefix],
                        env=dict(os.environ, PATH=str(fallback) + os.pathsep + os.environ['PATH']))
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(name + ':', result.stdout)
                    self.assertIn('FAIL', result.stdout)

    def test_changed_missing_programs_and_loaders_fail_before_execution(self):
        prefix = self.fake_prefix()
        runtime = prefix / digital.RUNTIME
        paths = [program + '.bin' for program in digital.PROGRAMS.values()]
        paths += [digital.LOADER] + sorted({str(Path(program).parent / '.image-loader')
                                           for program in digital.PROGRAMS.values()})
        for name in paths:
            path = runtime / name
            original = path.read_bytes()
            for missing in (False, True):
                with self.subTest(name=name, missing=missing):
                    if missing:
                        path.unlink()
                    else:
                        path.write_bytes(bytes([original[0] ^ 1]) + original[1:])
                    with mock.patch.object(check_tools, 'capture') as capture, \
                         mock.patch('sys.stdout', new_callable=io.StringIO) as output:
                        self.assertFalse(check_tools.check_digital(prefix, self.data['inputs']))
                    capture.assert_not_called()
                    self.assertIn('missing image file' if missing else 'SHA-256 mismatch', output.getvalue())
                    path.write_bytes(original)

    def test_missing_invalid_and_wrong_image_inventory_fail(self):
        prefix = self.fake_prefix()
        path = prefix / digital.RUNTIME / digital.INVENTORY
        record = json.loads(path.read_text())
        variants = [None, {}, [], {**record, 'files': []}, {**record, 'image_sha256': '0' * 64},
                    {**record, 'files': {}}, {**record, 'schema_version': 99}]
        for value in variants:
            with self.subTest(value=value):
                if value is None:
                    path.unlink()
                else:
                    path.write_text(json.dumps(value))
                with mock.patch.object(check_tools, 'capture') as capture, \
                     mock.patch('sys.stdout', new_callable=io.StringIO):
                    self.assertFalse(check_tools.check_digital(prefix, self.data['inputs']))
                capture.assert_not_called()

    def test_source_and_lock_disagreement_is_rejected(self):
        for field in ('version', 'commit'):
            pins = copy.deepcopy(self.data['inputs'])
            pin = next(i for i in pins if i['name'] == 'openroad')
            pin['components']['yosys'][field] = 'wrong'
            with self.assertRaisesRegex(ValueError, 'disagree'):
                check_tools.digital_pins(pins)

    def test_native_installation_does_not_open_an_image_archive(self):
        argv = ['install_tools.py', '--prefix', str(self.root / 'prefix'),
                '--cache', str(self.root / 'native-cache'), '--digital', 'omit']
        with mock.patch.object(install_tools, 'BUILD_ROOT', self.root / 'build'), \
             mock.patch.object(install_tools, 'verify_cache') as verify, \
             mock.patch.object(install_tools, 'check_rpm'), \
             mock.patch.object(install_tools, 'extract_source', return_value=self.root), \
             mock.patch.object(install_tools, 'install_klayout'), \
             mock.patch.object(install_tools, 'install_librelane_wheels'), \
             mock.patch.object(install_tools, 'run', return_value=mock.Mock(stdout='3.12.15')) as commands, \
             mock.patch.object(install_tools.digital_tools, 'prepare') as prepare, \
             mock.patch.object(install_tools.digital_tools, 'install') as install, \
             mock.patch.dict(os.environ), mock.patch.object(sys, 'argv', argv):
            install_tools.main()
        self.assertEqual(verify.call_args_list, [
            mock.call(lock.load_lock(), self.root / 'native-cache', files_only=True),
            mock.call(lock.load_lock(lock.LIBRELANE_LOCK), self.root / 'native-cache', files_only=True),
        ])
        prepare.assert_not_called()
        install.assert_not_called()
        self.assertEqual(commands.call_args.args[0][-2:], ['--digital', 'omit'])

    def test_explicit_native_only_still_checks_analog_and_reports_absence(self):
        prefix = self.fake_prefix()
        for name in digital.PROGRAMS:
            (prefix / 'bin' / name).unlink()
        command = [sys.executable, self.env / 'check_tools.py', '--prefix', prefix, '--digital', 'omit']
        result = self.invoke(command)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('digital tools: absent', result.stdout)
        (prefix / 'bin/ngspice').unlink()
        result = self.invoke(command)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('ngspice: FAIL', result.stdout)

    def test_invalid_environment_selection_cannot_skip_digital_tools(self):
        result = self.invoke([sys.executable, self.env / 'check_tools.py', '--prefix', self.fake_prefix()],
                             env=dict(os.environ, TOOLS_DIGITAL='mistyped'))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('TOOLS_DIGITAL must', result.stderr)


class SmokeProtocolTests(WorkspaceTest):
    GOOD_TIMING_REPORT = 'SETUP\nworst slack max 1.2\nHOLD\nworst slack min -0.1\n'

    def test_controls_require_the_specific_fault_diagnostic(self):
        messages = {
            'unknown-cell': '[ERROR ORD-2013] instance bad LEF master MISSING_FIXTURE_CELL not found.',
            'liberty-syntax': 'Error: 164 broken.lib line 1, syntax error',
            'missing-library': 'digital runtime: missing library directory',
        }
        for name, message in messages.items():
            code = 126 if name == 'missing-library' else 0
            with self.subTest(name=name):
                result = subprocess.CompletedProcess([], code, '', message + '\n')
                self.assertTrue(control_detected(name, result))
                terminated = copy.copy(result)
                terminated.returncode = -signal.SIGTERM
                self.assertFalse(control_detected(name, terminated))
                for unrelated in ('Error: unrelated fault', READLINE_NOTICE,
                                  message.replace('missing', 'other').replace('syntax', 'other')
                                  .replace('MISSING_FIXTURE_CELL', 'OTHER_CELL')):
                    self.assertFalse(control_detected(name,
                        subprocess.CompletedProcess([], code, '', unrelated + '\n')))
        self.assertFalse(control_detected('missing-library',
            subprocess.CompletedProcess([], 0, '', messages['missing-library'] + '\n')))

    def test_diagnostics_fail(self):
        self.assertTrue(clean(subprocess.CompletedProcess([], 0, 'ok', '')))
        for code, text in [(1, 'ok'), (0, 'Warning: invalid input'), (0, '[ERROR STA] bad')]:
            self.assertFalse(clean(subprocess.CompletedProcess([], code, text, '')))

    def test_slacks_accept_signed_values_and_whitespace(self):
        expected = dict(setup_slack_ns=1.2, hold_slack_ns=-0.1)
        self.assertEqual(slacks(self.GOOD_TIMING_REPORT), expected)
        self.assertEqual(slacks('OpenSTA 3.1.0\r\n\tSETUP \r\n\r\n worst  slack\tmax +1.2E+0 \r\n'
                                ' HOLD\t\r\nworst slack min -1e-1\t\r\n'), expected)

    def test_slacks_require_complete_unambiguous_readings(self):
        for kind, delay, value in (('SETUP', 'max', '1.2'), ('HOLD', 'min', '-0.1')):
            marker = kind + '\n'
            row = f'worst slack {delay} {value}\n'
            block = marker + row
            malformed_row = row.replace(value, value + 'garbage')
            faults = {
                'damaged marker': 'NO_' + block,
                'numeric suffix': marker + malformed_row,
                'incomplete exponent': marker + row.replace(value, value + 'e'),
                'extra number': marker + row.replace(value, value + ' 0'),
                'missing row': marker,
                'line between marker and row': marker + 'Timing report\n' + row,
                'overflow': marker + row.replace(value, '1e999'),
                'repeated row': block + row,
                'repeated marker': block + block,
                'repeated marker without a row': block + marker,
                'repeated marker with a malformed row': block + marker + malformed_row,
            }
            for fault, replacement in faults.items():
                with self.subTest(kind=kind, fault=fault), self.assertRaisesRegex(
                        AssertionError, f'\\b{kind} slack\\b'):
                    slacks(self.GOOD_TIMING_REPORT.replace(block, replacement))

    def test_slacks_reject_interleaved_readings(self):
        setup, setup_row, hold, hold_row = self.GOOD_TIMING_REPORT.splitlines(keepends=True)
        with self.assertRaisesRegex(AssertionError, r'\bSETUP slack\b'):
            slacks(setup + hold + setup_row + hold_row)

    def test_only_one_exact_readline_notice_is_allowed_for_sta(self):
        notice = READLINE_NOTICE + '\n'
        result = subprocess.CompletedProcess([], 0, notice, '')
        self.assertFalse(clean(result))
        self.assertTrue(clean(result, allow_readline=True))
        for output in (notice + notice, 'prefix ' + notice, notice.rstrip() + ' suffix\n',
                       notice + 'Warning: other problem\n', notice.replace('.tcl', '.so')):
            self.assertFalse(clean(subprocess.CompletedProcess([], 0, output, ''),
                                   allow_readline=True), output)
        self.assertFalse(clean(subprocess.CompletedProcess([], 1, notice, ''), allow_readline=True))

    def test_missing_program_result_is_could_not_run(self):
        from checks import common
        from generators.digital.library import LIBERTY_PATH
        from tests.library_fixture import file_inventory
        file_inventory(self.root/'build/pdk'/LIBERTY_PATH)
        report = self.root / 'result.json'
        # Keep the pure test independent of concurrently running native checks.
        with mock.patch.object(common, 'BUILD', self.root / 'work'), \
             mock.patch('checks.digital.tools.check.ROOT', self.root), \
             mock.patch.dict(os.environ, TOOLS_PREFIX=str(self.root / 'absent')), \
             mock.patch.object(sys, 'argv', ['check.py', '--out', str(report)]), \
             mock.patch('sys.stdout', new_callable=io.StringIO):
            code = common.main('digital/tools', run)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(report.read_text())['status'], 'could not run')

    def test_counts_mismatch_and_missing_programs_are_detected(self):
        expected = dict(layers=21, vias=12, library_cells=38, instances=8)
        self.assertEqual(database_counts('COUNTS 21 12 38 8\n', expected), expected)
        with self.assertRaises(AssertionError):
            database_counts('COUNTS 21 12 38 7\n', expected)
        from generators.digital.library import LIBERTY_PATH
        from tests.library_fixture import file_inventory
        file_inventory(self.root/'build/pdk'/LIBERTY_PATH)
        with (mock.patch.dict(os.environ, TOOLS_PREFIX=str(self.root / 'absent')),
              mock.patch('checks.digital.tools.check.ROOT', self.root)):
            with self.assertRaisesRegex(FileNotFoundError, 'missing prefix program'):
                run(self.root)
