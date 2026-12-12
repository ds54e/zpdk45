# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Probe release ownership in independent checkouts, declarations and streams."""
import fcntl
import gzip
from hashlib import sha256
from contextlib import ExitStack, suppress
from io import BytesIO
import json
import os
import py_compile
from pathlib import Path
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import unittest
from unittest.mock import ANY, call, patch

from checks.kit.inventory.check import scan_contents
from checks.sram.timing.inputs import INSTALLED, SOURCE
from checks.status_inputs import (
    GIT_ATTRIBUTES, SRAM_TIMING_CHECKS, STATUS_INPUTS, input_digests, install_receipt, installed_digest,
    record_install, selected_install,
)
from docs.guide import generate_reference
from generators.digital.flow import kit_select
from generators.digital.library import check_euler_areas
from generators.klayout import lvs, pdk, release
from generators.klayout.set_version import copy_checkout
from generators.symbols import generate as symbols
from models.fit import limits
from tests.hvt_fit_fixture import (
    FixtureHang, assert_detached_tree_reaped, command_tree, fixture_processes, fixture_timing,
)
from tests.release_support import (
    DEVELOPMENT, FUTURE, NEWER, NEWER_NUMBER, NONCANONICAL_NEWER, OBSOLETE, OLDER, OLDER_NUMBER,
    REFUSED_VERSIONS, SELECTABLE, SELECT_MESSAGE, THIN_NUMBER, THIN_RELEASE,
)
from tests.test_kit_release import InstalledKitFixture, ReleasePagesFixture, SharedKitFixture, make_command


LOADED_RANGE = 'devices/thkox/loaded_range.json'
LAYOUT_FIXTURE = {
    'schema_version': 1,
    'kind': 'layout_option',
    'release': '1.2',
    'bases': ['nfet_thkox', 'pfet_thkox'],
    'default': 'tied',
    'options': ['separate'],
    'unit': {
        'wells': 1, 'transistor_islands': 1, 'contacted_taps': 1,
        'B': 'tap metal1', 'parallel_connections': 'metal',
    },
    'source': {'tied': 'strapped to B', 'separate': 'tap wholly on S side'},
}

# With two processes, readiness including kit creation took up to 11.979 s.
# The parent exits, markers and lock commands each took under 0.3 s.
# Interrupted rebuild and rollback took up to 23.890 s. Retain the
# existing allowances for shared-machine load and fault cleanup.
RELEASE_SECONDS = {
    'ready': 90, 'parents': 90, 'written': 30, 'finish': 60, 'publisher exit': 30,
    'busy': 15, 'cleanup': 10, 'lock release': 10, 'overlap': 30, 'rollback': 180,
}


def wait_release_marker(path, timeout, *, exited=None):
    operation = f'release marker {path.name}'
    with release_timing(operation):
        deadline = time.monotonic() + timeout
        while not path.exists():
            if exited is not None and exited():
                if path.exists():
                    return
                raise RuntimeError(f'{operation}: process exited before writing the marker')
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise FixtureHang(operation, timeout)
            time.sleep(min(0.02, remaining))


def release_timing(operation):
    return fixture_timing(operation, os.environ.get('ZPDK45_RELEASE_TIMINGS'))


def release_fixture_command(argv, operation, timeout, *, deadline=None, **kwargs):
    with release_timing(operation), fixture_processes(operation) as children:
        end = time.monotonic() + timeout if deadline is None else deadline
        remaining = end - time.monotonic()
        if remaining <= 0:
            raise FixtureHang(operation, timeout)
        process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **kwargs)
        children.append(process)
        try:
            stdout, stderr = process.communicate(timeout=max(0, end - time.monotonic()))
        except subprocess.TimeoutExpired as exc:
            raise FixtureHang(operation, timeout, output=exc.output, stderr=exc.stderr) from exc
        finally:
            process.stdout.close()
            process.stderr.close()
        return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


class CheckoutTests(unittest.TestCase):
    def test_copy_refuses_a_link_outside_the_checkout(self):
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = scratch/'source'
        source.mkdir()
        (source/'.gitignore').touch()
        (scratch/'outside-dir').mkdir()
        for target in ('../outside', '../outside-dir', '../source/.gitignore'):
            with self.subTest(target=target):
                (source/'link').symlink_to(target)
                with self.assertRaisesRegex(ValueError, 'Link leaves checkout: link'):
                    copy_checkout(source, scratch/'copy')
                (source/'link').unlink()

    def test_copy_without_metadata_matches_the_index(self):
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = scratch/'source'
        source.mkdir()
        script = source/'tool'
        script.write_bytes(b'run\n')
        script.chmod(0o755)
        (source/'link').symlink_to('tool')
        (source/'data').mkdir()
        (source/'data/item').write_bytes(b'fixture\n')
        (source/'dir-link').symlink_to('data', target_is_directory=True)
        (source/'.policy').write_text('tracked')
        shutil.copyfile(release.ROOT/'.gitignore', source/'.gitignore')
        with (source/'.gitignore').open('a') as ignore:
            ignore.write('local-notes/\n*.tmp\n')
        tracked = {'.gitignore', '.policy', 'dir-link', 'data/item', 'link', 'tool'}

        if shutil.which('git'):
            env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
            subprocess.run(['git', 'init', '-q', str(source)], check=True, env=env)
            subprocess.run(['git', 'add', '-f', '.'], cwd=source, check=True, env=env)
            index = subprocess.check_output(['git', 'ls-files', '--cached', '-z'], cwd=source, env=env)
            tracked = {os.fsdecode(n) for n in index.split(b'\0') if n}
            extra = source/'untracked'
            extra.touch()
            indexed = copy_checkout(source, scratch/'indexed')
            self.assertFalse((indexed/extra.name).exists())
            extra.unlink()
            (source/'.git').rename(scratch/'index')
        else:
            indexed = source

        cache = source/'downloads'
        (source/'cache-alias').symlink_to(cache.name)
        self.enterContext(patch.dict(os.environ, {'TOOLS_CACHE': str(source/'cache-alias')}))
        for name in ('nested/local-notes/output', 'nested/cache.tmp', 'nested/__pycache__/data',
                     'nested/module.pyc', 'downloads/archive'):
            path = source/name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        for with_review, with_build in ((False, False), (True, False), (True, True)):
            with self.subTest(with_review=with_review, with_build=with_build):
                if with_review and not (source/'review').exists():
                    (source/'review').mkdir()
                    (source/'review/note').write_bytes(b'local review\n')
                if with_build:
                    (source/'build').mkdir()
                    (source/'build/output').touch()
                self.assertFalse((source/'.git').exists())
                self.assertEqual((source/'build').exists(), with_build)
                with patch.object(subprocess, 'check_output', side_effect=AssertionError('unexpected Git call')):
                    dest = copy_checkout(source, scratch/f'copy-{with_review}-{with_build}')
                copied = {p.relative_to(dest).as_posix() for p in dest.rglob('*')
                          if p.is_symlink() or not p.is_dir()}
                self.assertEqual(copied, tracked)
                for name in tracked:
                    self.assertEqual((dest/name).lstat().st_mode, (indexed/name).lstat().st_mode)
                    if (indexed/name).is_symlink():
                        self.assertEqual((dest/name).readlink(), (indexed/name).readlink())
                    else:
                        self.assertEqual((dest/name).read_bytes(), (indexed/name).read_bytes())


class StrictJSONTests(unittest.TestCase):
    INVALID_VALUES = (
        ('{"nested": {"key": 0, "key": 1}}', 'duplicate key'),
        ('NaN', 'unsupported JSON constant'),
        ('Infinity', 'unsupported JSON constant'),
        ('-Infinity', 'unsupported JSON constant'),
        ('1e999', 'non-finite JSON number'),
        ('-1e999', 'non-finite JSON number'),
    )

    def test_read_requires_finite_numbers_and_unique_keys(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))/'kit.json'
        path.write_text('{"value": 1.25e2}')
        self.assertEqual(release.read(path), {'value': 125.0})
        for value, error in self.INVALID_VALUES:
            with self.subTest(value=value):
                path.write_text('{"value": ' + value + '}')
                with self.assertRaisesRegex(ValueError, rf'kit\.json: invalid JSON: {error}'):
                    release.read(path)

    def test_excessive_nesting_is_invalid_json(self):
        depth = 10_000
        with self.assertRaisesRegex(ValueError, 'JSON nesting too deep'):
            release.loads_strict('[' * depth + '0' + ']' * depth, source='fixture')

    def test_publication_reads_results_strictly(self):
        from checks import run_all as runner
        from generators.klayout import set_version

        for value, error in self.INVALID_VALUES:
            with self.subTest(value=value):
                raw = ('{"probe": ' + value + '}').encode()
                with patch.object(runner, 'read_staged', return_value=raw):
                    with self.assertRaisesRegex(ValueError, f'results.json: invalid JSON: {error}'):
                        set_version.result_inputs(b'', runner, directory=object(), publishing=True)

    def test_projection_reads_each_source_and_overlay_strictly(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        directory, overlay = root/'tech', root/'overlay'
        shutil.copytree(release.ROOT/'tech', directory)
        shutil.copytree(directory, overlay)
        overlay_files = ('layers.json', 'rules.json', 'stack.json')
        for location, files in ((directory, release.TECH_FILES), (overlay, overlay_files)):
            kwargs = {'overlay': overlay} if location == overlay else {}
            release.Projection(directory, **kwargs)
            for name in files:
                path = location/name
                original = path.read_text().rstrip()
                for value, error in self.INVALID_VALUES:
                    with self.subTest(location=location.name, name=name, value=value):
                        path.write_text(original.removesuffix('}') + ', "probe": ' + value + '}')
                        with self.assertRaisesRegex(ValueError, rf'{location.name}/{re.escape(name)}: invalid JSON: {error}'):
                            release.Projection(directory, **kwargs)
                path.write_text(original)


class SelectionTests(SharedKitFixture, unittest.TestCase):
    fixture_paths = ('devices', 'docs')

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.share_liberty_samples()

    def setUp(self):
        self.root = self.overlay(self.source, self.scratch()/'source', writable=('devices', 'docs'))
        self.change('tech/kit.json', lambda doc: doc.update(version=OLDER))

    def change(self, name, edit):
        path = self.root/name
        doc = release.read(path)
        edit(doc)
        path.write_text(json.dumps(doc))

    def select_thin_kit(self):
        self.change('tech/kit.json', lambda doc: doc.update(
            version=THIN_RELEASE, selectable_versions=[THIN_RELEASE, NEWER]))

    def projection(self):
        return release.Projection(self.root/'tech')

    def test_absolute_paths_are_inside_the_projected_root(self):
        projection = self.projection()
        for path in (self.root, release.ROOT/'tech/kit.json'):
            with self.assertRaisesRegex(ValueError, 'inside the kit root'):
                projection.includes(path)
        self.assertTrue(projection.includes(self.root/'tech/kit.json'))

    def test_source_marker_requires_a_selectable_version(self):
        tech = self.root/'tech'
        installed = self.root/'installed'
        installed.mkdir()
        for tag in REFUSED_VERSIONS:
            with self.subTest(tag=tag):
                self.change('tech/kit.json', lambda config: config.update(version=tag))
                (installed/'kit.json').write_text(json.dumps({'version': tag}))
                self.assertEqual(release.kit_version(installed), release.version(tag))
                with self.assertRaisesRegex(ValueError, re.escape(SELECT_MESSAGE)):
                    release.kit_version(tech)

    def test_release_cut_advances_the_pair_independently_of_the_active_marker(self):
        config = release.read(self.root/'tech/kit.json')
        config['selectable_versions'] = [NEWER, FUTURE]
        self.assertEqual(release.selectable_versions(config, requested=FUTURE), [NEWER, FUTURE])
        with self.assertRaisesRegex(ValueError, re.escape(f'Select {NEWER} or {FUTURE}')):
            release.selectable_versions(config)
        for pair in (None, [NEWER], [OLDER, NEWER, FUTURE], [NEWER, NEWER], [FUTURE, NEWER],
                     [NONCANONICAL_NEWER, FUTURE], [f'v{NEWER}', FUTURE], [float(NEWER), FUTURE]):
            with self.subTest(pair=pair), self.assertRaisesRegex(ValueError, 'selectable_versions'):
                release.selectable_versions(dict(config, selectable_versions=pair), requested=FUTURE)

    def test_selectable_versions_requires_string_tags(self):
        config = release.read(self.root/'tech/kit.json')
        for tag in (None, 1):
            with self.subTest(active=tag), self.assertRaisesRegex(ValueError, 'Expected a kit version string'):
                release.selectable_versions(dict(config, version=tag))
        for tag in (1, ANY):
            with self.subTest(requested=tag), self.assertRaisesRegex(ValueError, 'Expected a kit version string'):
                release.selectable_versions(config, requested=tag)

    def test_unowned_and_unrecognized_rules_and_layers(self):
        for file, kind in [('layers', 'layers'), ('layers', 'derived'), ('rules', 'rules')]:
            name = f'tech/{file}.json'
            original = (self.root/name).read_bytes()
            for tag in (None, 'unknown'):
                with self.subTest(kind=kind, tag=tag):
                    row = {'id' if kind == 'rules' else 'name': 'unowned'}
                    if tag is not None:
                        row['release'] = tag
                    self.change(name, lambda doc: doc[kind].append(row))
                    with self.assertRaisesRegex(ValueError, 'unowned.*release'):
                        self.projection()
                    _, faults = scan_contents(self.root, OLDER_NUMBER)
                    self.assertTrue(any('unowned' in fault and 'release' in fault for fault in faults), faults)
                    (self.root/name).write_bytes(original)

    def test_unmarked_and_unknown_devices_are_refused_at_install_and_inspection(self):
        file = self.root/'devices/foreign.json'
        for fields in ({}, {'release': 'unknown'}):
            with self.subTest(fields=fields):
                file.write_text(json.dumps(dict(name='foreign', **fields)))
                with self.assertRaisesRegex(ValueError, 'devices/foreign.json.*release'):
                    pdk.install_inputs(self.root/'out', self.projection())
                _, faults = scan_contents(self.root, OLDER_NUMBER)
                self.assertTrue(any(f.startswith('devices/foreign.json:') and 'release' in f for f in faults))
        file.write_text(json.dumps(dict(name='foreign', release=OLDER)))
        pdk.install_inputs(self.root/'out', self.projection())
        self.assertEqual((self.root/'out/devices/foreign.json').read_bytes(), file.read_bytes())

    def test_loaded_range_inherits_oxide_ownership_and_is_never_a_device(self):
        self.select_thin_kit()
        kit = self.root/'kit'
        names = {'nfet_thkox', 'pfet_thkox'}
        pdk.install_inputs(kit, self.projection())
        self.assertFalse((kit/LOADED_RANGE).exists())
        self.assertTrue(names.isdisjoint(symbols.all_contracts(self.root)))
        (kit/LOADED_RANGE).parent.mkdir()
        shutil.copyfile(self.root/LOADED_RANGE, kit/LOADED_RANGE)
        _, faults = scan_contents(kit, THIN_NUMBER)
        self.assertIn(f'{LOADED_RANGE}: range declaration belongs to a later release', faults)

        self.change('tech/kit.json', lambda doc: doc.update(version=NEWER))
        pdk.install_inputs(kit, self.projection())
        self.assertEqual((kit/LOADED_RANGE).read_bytes(), (self.root/LOADED_RANGE).read_bytes())
        contracts = symbols.all_contracts(self.root)
        self.assertEqual({name for name in contracts if name.endswith('_thkox')}, names)
        self.assertNotIn('loaded_range', contracts)
        _, faults = scan_contents(kit, NEWER_NUMBER)
        self.assertFalse(faults, faults)

    def test_ac_range_requires_registration_and_is_not_a_device(self):
        path = self.root/release.AC_RANGE
        self.change('tech/kit.json', lambda doc: doc.update(
            version='1.2', selectable_versions=['1.2', '1.3']))
        fixture = {'schema_version': 1, 'release': '1.3'}
        path.write_text(json.dumps(fixture))
        older = self.projection()
        self.assertFalse(older.includes(release.AC_RANGE, fixture))
        for name in ('checks/models/thkox/ac_grid.py', 'tests/test_thkox_ac_grid.py'):
            self.assertFalse(older.includes(name))
        self.change('tech/kit.json', lambda doc: doc.update(version='1.3'))
        newer = self.projection()
        self.assertTrue(newer.includes(release.AC_RANGE, fixture))
        for name in ('checks/models/thkox/ac_grid.py', 'tests/test_thkox_ac_grid.py'):
            self.assertTrue(newer.includes(name))
        self.assertIsNone(release.device_name(path, fixture))
        self.assertNotIn('ac_range', release.device_contracts(self.root))

        for edit, error in (({'release': '1.2'}, 'release must match'),
                            ({'name': 'ac_range'}, 'expected AC range data'),
                            ({'schema_version': True}, 'supported schema')):
            with self.subTest(edit=edit):
                path.write_text(json.dumps(fixture | edit))
                with self.assertRaisesRegex(ValueError, error):
                    self.projection()
        path.write_text(json.dumps(fixture))
        self.change('tech/kit.json', lambda doc: next(
            group for group in doc['components'] if group.get('name') == 'thkox_ac13').pop('range_data'))
        with self.assertRaisesRegex(ValueError, 'missing range data registration'):
            self.projection()

    def test_loaded_range_does_not_appear_in_non_mos_devices(self):
        self.change('tech/kit.json', lambda doc: doc.update(version=NEWER))
        # Omitting a later contract makes the installer write the explicit list.
        (self.root/'devices/future_device.json').write_text(
            json.dumps(dict(name='future_device', release=FUTURE)))
        kit = self.root/'kit'
        pdk.install_inputs(kit, self.projection())

        self.assertTrue((kit/LOADED_RANGE).is_file())
        marker = kit/'tech/kit.json'
        document = release.read(marker)
        names = document['non_mos_devices']
        contracts = release.device_contracts(kit)
        self.assertEqual(names, sorted(name for name, contract in contracts.items()
                                       if not contract.get('spice_model')))
        self.assertIn('guard_ring', names)
        self.assertNotIn('loaded_range', names)
        _, faults = scan_contents(kit, NEWER_NUMBER)
        self.assertFalse(faults, faults)

        names.append(Path(LOADED_RANGE).stem)
        marker.write_text(json.dumps(document))
        _, faults = scan_contents(kit, NEWER_NUMBER)
        self.assertEqual(faults, ['tech/kit.json: non-MOS device list differs from installed declarations'])

    def test_invalid_declarations_are_refused_by_path(self):
        self.change('tech/kit.json', lambda doc: doc.update(version=NEWER))
        range_document = release.read(self.root/LOADED_RANGE)
        for path, invalid, reason in (
                ('devices/unmarked.json', range_document, 'missing or unrecognized release'),
                (LOADED_RANGE, dict(range_document, release='unknown'), 'unrecognized release'),
                (LOADED_RANGE, dict(mode=range_document['mode'], devices=[]), 'not a range declaration'),
                (LOADED_RANGE, dict(range_document, name='loaded_range'),
                 'matches both a device and a range declaration'),
                ('devices/hvt/nfet_hvt.json', dict(name='pfet_hvt', release=NEWER), 'differs from its filename')):
            with self.subTest(path=path, reason=reason):
                file = self.root/path
                original = file.read_bytes() if file.exists() else None
                file.write_text(json.dumps(invalid))
                try:
                    with self.assertRaisesRegex(ValueError, f'{path}.*{reason}'):
                        pdk.install_inputs(self.root/'kit', self.projection())
                    with self.assertRaisesRegex(ValueError, f'{path}.*{reason}'):
                        symbols.all_contracts(self.root)
                    _, faults = scan_contents(self.root, NEWER_NUMBER)
                    self.assertTrue(any(fault.startswith(path + ':') and reason in fault
                                        for fault in faults), faults)
                finally:
                    if original is None:
                        file.unlink()
                    else:
                        file.write_bytes(original)

    def test_truncated_range_declaration_is_refused_by_path(self):
        self.change('tech/kit.json', lambda doc: doc.update(version=NEWER))
        (self.root/LOADED_RANGE).write_text('{"mode":')
        for reader, read in (
                ('installer', lambda: pdk.install_inputs(self.root/'kit', self.projection())),
                ('symbols', lambda: symbols.all_contracts(self.root))):
            with self.subTest(reader=reader), self.assertRaisesRegex(
                    ValueError, f'{LOADED_RANGE}: invalid JSON.*Expecting value'):
                read()

    def link_rendering_inputs(self):
        for name in ('checks', 'models', 'generators', 'examples', 'liberty', 'sources', 'env', 'NOTICE'):
            (self.root/name).symlink_to(release.ROOT/name)

    def test_rendering_docs_are_private_to_each_test(self):
        self.link_rendering_inputs()
        guide = Path('docs/guide/versions.md')
        original = (release.ROOT/guide).read_bytes()
        local = self.root/guide
        self.assertEqual(local.read_bytes(), original)
        self.assertFalse(local.samefile(release.ROOT/guide))
        edited = original + b'\nTemporary test edit.\n'
        local.write_bytes(edited)

        next_test = type(self)()
        self.addCleanup(next_test.doCleanups)
        next_test.setUp()
        next_test.link_rendering_inputs()
        self.assertEqual((next_test.root/guide).read_bytes(), original)
        self.assertEqual(local.read_bytes(), edited)
        self.assertEqual((release.ROOT/guide).read_bytes(), original)

    def thkox_pages(self):
        reference = generate_reference.render(self.root)
        return (limits.render(self.root), reference['devices.md'], reference['models.md'])

    def test_thkox_pages_follow_both_selections(self):
        self.link_rendering_inputs()
        option = self.root/release.LAYOUT_OPTION
        loaded_range = self.root/LOADED_RANGE
        loaded_bytes = loaded_range.read_bytes()
        devices = {'nfet_thkox': 'pwell', 'pfet_thkox': 'nwell'}
        legacy = None
        deferred = None
        older_oxide = OLDER_NUMBER >= (1, 2)
        historical_pair = (THIN_RELEASE, NEWER)
        for pair, kit, oxide, layout_release, loaded_release, layout, loaded in (
                (SELECTABLE, NEWER, True, '1.2', '1.2', True, True),
                (SELECTABLE, NEWER, True, '1.2', FUTURE, True, False),
                (SELECTABLE, NEWER, True, FUTURE, '1.2', False, True),
                (SELECTABLE, NEWER, True, None, '1.2', False, True),
                (SELECTABLE, NEWER, True, None, None, False, False),
                (SELECTABLE, OLDER, older_oxide, '1.2', '1.2', older_oxide, older_oxide),
                (SELECTABLE, OLDER, older_oxide, None, None, False, False),
                (historical_pair, THIN_RELEASE, False, '1.2', '1.2', False, False),
                (historical_pair, THIN_RELEASE, False, None, None, False, False)):
            with self.subTest(pair=pair, kit=kit, layout=layout_release, loaded=loaded_release):
                self.change('tech/kit.json', lambda doc: doc.update(version=kit, selectable_versions=pair))
                option.unlink(missing_ok=True)
                if layout_release is not None:
                    option.write_text(json.dumps(dict(LAYOUT_FIXTURE, release=layout_release)))
                loaded_range.unlink(missing_ok=True)
                if loaded_release is not None:
                    loaded_range.write_bytes(loaded_bytes)
                    self.change(LOADED_RANGE, lambda doc: doc.update(release=loaded_release))
                self.assertEqual(self.projection().oxide, oxide)
                pages = self.thkox_pages()
                for page in pages:
                    self.assertEqual('`body=separate`' in page, layout)
                    self.assertEqual('loaded settled DC' in page, loaded)
                    prose = ' '.join(page.split())
                    for phrase in ('0 V or 1 V latch input', 'two settled states uses both 500 Ω arms',
                                   '100 Ω differential termination',
                                   '500 Ω arms alone, disabled output and start-up remain unverified',
                                   '+0.509 V for nMOS', '−0.501 V for pMOS',
                                   '`V_SB` [0, +0.65] V', '`V_SB` [−0.75, 0] V'):
                        self.assertEqual(phrase in prose, loaded, phrase)
                    self.assertEqual(
                        'An off-rail source can be simulated. In layout, S is strapped to the body tap.' in page,
                        loaded and not layout)
                    if oxide:
                        self.assertIn('B lands on the tap’s `metal1`.' if layout
                                      else 'body tap. B lands on the tap’s metal1. The default layout straps S to B.',
                                      page)

                device_page = pages[1]
                for device, well in devices.items():
                    if not oxide:
                        self.assertNotIn(f'## {device}', device_page)
                        self.assertIn(f'<a name="{device}"></a>', device_page)
                        continue
                    section = device_page.split(f'## {device}\n', 1)[1].split('\n## ', 1)[0]
                    self.assertIn(f'| `B` | body contacted by a dedicated local tap tied to S | {well} |', section)
                    self.assertIn('| `W` | nm | 1000 to 1250 | 2.5 |', section)
                    self.assertIn('| `L` | nm | 180 or 1800 | 2.5 |', section)
                    for count in ('NF', 'M'):
                        self.assertIn(f'| `{count}` | count | 1 | 1 |', section)
                    body_arg = ", body='tied'" if layout else ''
                    self.assertIn(f'{device!r}, dict(W=1000, L=180, NF=1, M=1{body_arg})', section)
                    self.assertEqual("body='separate'" in section, layout)
                    self.assertEqual("body='tied'" in section, layout)
                if oxide and loaded and not layout:
                    if deferred is None:
                        deferred = pages
                    else:
                        self.assertEqual(pages, deferred)
                if not oxide:
                    if legacy is None:
                        legacy = pages
                    else:
                        self.assertEqual(pages, legacy)

    def test_thkox_layout_formatting_uses_declaration_fields(self):
        changed = dict(LAYOUT_FIXTURE, unit=dict(LAYOUT_FIXTURE['unit'], B='tap metal2'),
                       source=dict(LAYOUT_FIXTURE['source'], separate='tap entirely on S side'))
        with self.assertRaisesRegex(ValueError, 'unsupported layout geometry'):
            release.device_name(release.LAYOUT_OPTION, changed)
        scope = ' '.join(limits.thkox_layout_scope(changed))
        self.assertIn('B lands on the tap’s `metal2`.', scope)
        self.assertIn('tap entirely on S side', scope)
        self.assertNotIn('tap’s `metal1`', scope)

    def test_loaded_range_pages_use_the_selected_declaration(self):
        self.select_thin_kit()
        self.link_rendering_inputs()
        old = self.thkox_pages()
        self.assertIn('and which cannot be used with it.', old[0])
        self.change('tech/kit.json', lambda doc: doc.update(version=NEWER))
        before = self.thkox_pages()
        self.change(LOADED_RANGE, lambda doc: doc['devices']['nfet_thkox']['VSB_V'].__setitem__(1, .60))
        self.change(LOADED_RANGE, lambda doc: doc['devices']['nfet_thkox']['VGB_V'].__setitem__(1, 1.7999999))
        after = self.thkox_pages()
        for page, hidden, original, changed in zip(('limits', 'devices', 'models'), old, before, after, strict=True):
            with self.subTest(page=page):
                self.assertNotIn('loaded settled DC', hidden)
                self.assertIn('`V_SB` [0, +0.65] V', original)
                self.assertIn('`V_SB` [0, +0.6] V', changed)
                self.assertNotIn('`V_SB` [0, +0.65] V', changed)
                self.assertIn('`V_GB` [0, +1.8] V', original)
                self.assertIn('`V_GB` [0, +1.7999999] V', changed)
                self.assertNotIn('`V_GB` [0, +1.8] V', changed)
                self.assertIn('`V_SB` [−0.75, 0] V', changed)
                self.assertIn('Only the low-drain threshold sweep reaches the declared endpoints.', changed)
                self.assertIn('Body-effect values are unfitted BSIM4 defaults.', changed)

    def test_lvs_registers_only_projected_contracts(self):
        names = ('res_poly', 'cap_mom', 'var_nmos', 'dio_np')
        for name in names:
            self.change(f'devices/{name}.json', lambda doc: doc.update(release=NEWER))
        doc = lvs.load_tech(self.root/'tech')
        classes = lvs.device_specification(doc)['devices']
        self.assertIn('dio_pn', classes)
        self.assertTrue(set(names).isdisjoint(classes))
        deck = lvs.render_api(doc)
        registry, = [line for line in deck.splitlines() if line.startswith('mos_spec = ')]
        helper, = [line for line in lvs.reference_helper(doc).splitlines() if line.startswith('MOS_SPEC = ')]
        for name in names:
            self.assertNotIn(name, registry)
            self.assertNotIn(name, helper)
        self.assertNotIn('mos_spec.fetch("res_poly")', deck)
        self.assertNotIn('mos_spec.fetch("cap_mom")', deck)
        kit = self.root/'kit'
        pdk.install_inputs(kit, self.projection())
        (kit/'libs.tech').mkdir()
        reread = lvs.load_tech(kit/'tech')
        self.assertEqual(lvs.device_specification(reread), lvs.device_specification(doc))
        (kit/'devices/dio_pn.json').unlink()
        with self.assertRaisesRegex(FileNotFoundError, 'dio_pn.json'):
            lvs.load_tech(kit/'tech')
        self.change('devices/res_poly.json', lambda doc: doc.update(release='unknown'))
        with self.assertRaisesRegex(ValueError, 'res_poly.*unknown'):
            lvs.load_tech(self.root/'tech')

    def test_install_refuses_unowned_pcell_module(self):
        modules = 'generators/pcells'
        shutil.copytree(release.ROOT/modules, self.root/modules)
        for name in ('env', 'generators/pex'):
            (self.root/name).symlink_to(release.ROOT/name)
        (self.root/modules/'probe_cell.py').write_text('"""Unowned PCell."""\n')
        kit = self.root/'kit'
        with patch.object(pdk, 'ROOT', self.root):
            with self.assertRaisesRegex(ValueError, r'generators/pcells/probe_cell\.py.*release'):
                pdk.install_inputs(kit, self.projection())
        self.assertFalse((kit/modules/'probe_cell.py').exists())

    def test_inventory_requires_installed_policy_release(self):
        kit = self.root/'kit'
        pdk.install_inputs(kit, self.projection())
        policy = 'tech/hvt.json'
        for tag in (None, 'unknown', '1.0'):
            with self.subTest(tag=tag):
                doc = json.loads((kit/policy).read_bytes())
                if tag is None:
                    del doc['release']
                else:
                    doc['release'] = tag
                (kit/policy).write_text(json.dumps(doc))
                _, faults = scan_contents(kit, OLDER_NUMBER)
                self.assertTrue(any(policy in fault and 'release' in fault for fault in faults), faults)

    def test_lvs_refuses_retained_list_that_disagrees_with_installed_devices(self):
        # Excluding a later contract requires installation to keep the explicit list.
        (self.root/'devices/future_device.json').write_text(
            json.dumps(dict(name='future_device', release=FUTURE)))
        kit = self.root/'kit'
        pdk.install_inputs(kit, self.projection())
        (kit/'libs.tech').mkdir()
        marker = kit/'tech/kit.json'
        original = marker.read_bytes()
        for action, name in [('remove', 'res_poly'), ('append', 'nfet_core'), ('append', 'cap_mom')]:
            with self.subTest(action=action, name=name):
                doc = json.loads(original)
                getattr(doc['non_mos_devices'], action)(name)
                marker.write_text(json.dumps(doc))
                with self.assertRaisesRegex(ValueError, name):
                    lvs.load_tech(kit/'tech')

    def test_local_winding_marker_selects_all_its_views_and_changes_the_limits(self):
        self.select_thin_kit()
        self.link_rendering_inputs()
        self.assertFalse(self.projection().includes('devices/ind_spiral.json'))
        self.change('tech/layers.json', lambda doc: next(
            row for row in doc['layers'] if row['name'] == 'inductor').update(release=THIN_RELEASE))
        self.change('tech/thkox.json', lambda doc: doc.update(release=FUTURE))
        projection = self.projection()
        self.assertTrue(projection.includes('devices/ind_spiral.json'))
        self.assertIn('ind_spiral', symbols.all_contracts(self.root))
        self.assertIn('ind_spiral', lvs.device_specification(lvs.load_tech(self.root/'tech'))['devices'])
        kit = self.root/'kit'
        pdk.install_inputs(kit, projection)
        self.assertTrue((kit/'devices/ind_spiral.json').is_file())
        self.assertIn("elif device == 'ind_spiral'", (kit/'generators/pcells/zpdk45_pcells.py').read_text())
        page = limits.render(self.root)
        sentence, = [line for line in page.splitlines() if 'cannot be used with it' in line]
        self.assertNotIn('spiral', sentence)
        self.assertIn(f'thick-oxide transistors (release {FUTURE})', sentence)
        self.assertIn('The square spiral is a nominal', page)

    def test_compressed_gds_names_the_excluded_layer(self):
        self.select_thin_kit()
        kit = self.root/'kit'
        projection = self.projection()
        pdk.install_inputs(kit, projection)
        number, = [n for n, name in projection.excluded_gds.items() if name == 'inductor']
        layout = kit/'winding.gds.gz'
        data = struct.pack('>HBBH', 6, 13, 2, number)
        layout.write_bytes(gzip.compress(data[:2]) + gzip.compress(data[2:]))
        _, faults = scan_contents(kit, THIN_NUMBER)
        self.assertIn(f'winding.gds.gz: inductor (GDS layer {number})', faults)


class _ReleaseCommandBase(InstalledKitFixture, ReleasePagesFixture):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.build_install_fixtures(dict.fromkeys(SELECTABLE, SELECTABLE))

    def substitute_kit_build(self, root):
        """Supply generated bytes to the real CLI so it still records the install."""
        generator = root/'generators/klayout/pdk.py'
        program = generator.read_text()
        entry = program.rindex("\nif __name__ == '__main__':")
        version = release.read(root/'tech/kit.json')['version']
        fixture, modes, _ = self.installs[version]
        executable_modes = {str(path): mode for path, mode in modes.items()}
        code = f"""
def build(out):
    from tests.test_kit_release import InstalledKitFixture
    assert release.read(ROOT/'tech/kit.json')['version'] == {version!r}
    modes = {{Path(name): mode for name, mode in {executable_modes!r}.items()}}
    return InstalledKitFixture.copy_install(Path({str(fixture)!r}), modes, out)
"""
        generator.write_text(program[:entry] + code + program[entry:])

    def run_checkout_python(self, checkout, *args):
        result = subprocess.run([sys.executable, '-B', *args], cwd=checkout,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def install_local_results(self, checkout, code):
        # Model an older local run with a page and recorded exit but no companion of its own.
        shutil.copyfile(checkout/'build/checks/status.md', checkout/'docs/status.md')
        path = checkout/'build/checks/results.json'
        record = json.loads(path.read_bytes())
        record['exit_code'] = code
        path.write_text(json.dumps(record))

    def measure(self, checkout, passing=None, *, publish):
        # Exercise the runner and retain its actual exit, with deterministic rows.
        script = """
import json, sys
from unittest.mock import patch
from checks import run_all as runner
passing = json.loads(sys.argv[1])
if passing is None:
    passing = dict.fromkeys(runner.CHECKS, 1)
rows = [dict(name=name, status='pass', counts={}, wall_seconds=passing[name])
        if name in passing else dict(name=name, status='not run', counts={})
        for name in runner.CHECKS]
with (patch.object(runner, 'run_checks', return_value=rows),
      patch.object(runner.time, 'monotonic', side_effect=[0, 3])):
    raise SystemExit(runner.run([]))
"""
        result = subprocess.run([sys.executable, '-B', '-c', script, json.dumps(passing)],
                                cwd=checkout, capture_output=True, text=True)
        self.assertIn(result.returncode, (0, 1), result.stdout + result.stderr)
        if publish:
            self.run_checkout_python(checkout, '-m', 'generators.klayout.set_version',
                                     '--publish-status', '--runner-exit', str(result.returncode))
        else:
            self.install_local_results(checkout, result.returncode)
        return (checkout/'docs/status.md').read_bytes()

    def make_release(self, checkout, *args):
        result = make_command(checkout, *args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def select_release(self, root, version):
        return self.make_release(root, 'kit-version', f'VERSION={version}')

    def selection_state(self, root):
        paths = [root/'tech/kit.json', root/'docs/limits.md', root/'docs/status.md', root/STATUS_INPUTS,
                 *(root/'docs/guide/reference').glob('*.md')]
        archive = root/'build/release-status'
        if archive.exists():
            paths.extend(path for path in archive.iterdir() if path.is_file())
        kit = root/'build/pdk'
        return ({path: path.read_bytes() for path in paths},
                installed_digest(kit) if kit.exists() else None, archive.exists())


class ReleaseCommandTests(_ReleaseCommandBase, unittest.TestCase):
    def test_committed_companion_names_the_exact_page(self):
        record = tomllib.loads((release.ROOT/STATUS_INPUTS).read_text())
        self.assertEqual(record['status_sha256'], sha256((release.ROOT/'docs/status.md').read_bytes()).hexdigest())

    def test_full_tests_digest_tracks_the_public_export(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        kit = root/'build/pdk'
        kit.mkdir(parents=True)
        marker = json.dumps({'version': DEVELOPMENT}).encode()
        record_install(root, kit, DEVELOPMENT)

        def full_digest():
            return input_digests(root, ['full-tests'], marker=marker)['full-tests']

        (root/'tests').mkdir()
        public = root/'tests/example.py'
        public.write_text('before')
        (root/'.gitignore').write_text('local-notes/\nreview/\n*.tmp\n')
        exported = full_digest()
        (root/'local-notes').mkdir()
        (root/'local-notes/note').write_text('ignored directory')
        (root/'cache.tmp').write_text('ignored file')
        self.assertEqual(full_digest(), exported)
        (root/'.git').write_text('worktree pointer')
        self.assertEqual(full_digest(), exported)
        policy = root/'.policy'
        policy.write_text('exported dotfile')
        self.assertNotEqual(full_digest(), exported)
        policy.unlink()
        review = root/'review'
        review.symlink_to('tests', target_is_directory=True)
        self.assertNotEqual(full_digest(), exported)
        review.unlink()
        private = root/'notes'
        private.mkdir()
        note = private/'example.py'
        note.write_text('first')
        attributes = root/GIT_ATTRIBUTES
        self_rule = f'/{attributes.name} export-ignore\n'
        attributes.write_text(self_rule + '/notes/ export-ignore\n')
        self.assertEqual(full_digest(), exported)
        note.write_text('second')
        self.assertEqual(full_digest(), exported)
        public.write_text('after')
        self.assertNotEqual(full_digest(), exported)

        attributes.write_text(self_rule)
        included = full_digest()
        note.write_text('third')
        self.assertNotEqual(full_digest(), included)

    def test_publication_requires_complete_matching_runner_results(self):
        from checks import run_all as runner
        from generators.klayout import set_version

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(set_version, 'ROOT', root))
        (root/'tech').mkdir()
        marker = root/'tech/kit.json'
        config = release.read(release.ROOT/'tech/kit.json')
        marker.write_text(json.dumps(config))
        results = root/'build/checks/results.json'
        results.parent.mkdir(parents=True)
        status = root/'docs/status.md'
        status.parent.mkdir()
        status.write_bytes(b'previous report')
        staged = results.with_name('status.md')
        companion = root/STATUS_INPUTS
        companion.write_bytes(b'previous publication')
        rows = [dict(name=name, status='pass', counts={}, wall_seconds=1) for name in runner.CHECKS]
        inputs = dict.fromkeys(runner.CHECKS, 'a' * 64)
        self.enterContext(patch.object(set_version, 'input_digests', return_value=inputs))
        seconds = 3601.0
        table = runner.render(rows, seconds, 2).encode()
        staged.write_bytes(table)
        record = dict(schema_version=runner.RESULTS_SCHEMA_VERSION, results=rows, wall_seconds=seconds,
                      process_budget=2, exit_code=0, input_digests=inputs, cold=True, reused_checks=[],
                      status_sha256=sha256(table).hexdigest())
        failed = [dict(row, status='fail') if row['name'] == 'drc' else row for row in rows]
        drc = next(row for row in failed if row['name'] == 'drc')
        probes = (
            dict(results=[drc], exit_code=1), dict(results=failed, exit_code=1),
            dict(results=rows[:-1] + rows[:1]), dict(input_digests={'drc': inputs['drc']}),
            dict(input_digests=dict(inputs, drc='bad digest')), dict(exit_code=1),
            dict(input_digests=dict(inputs, drc='0' * 64)), dict(status_sha256='0' * 64),
            dict(schema_version=3), dict(wall_seconds=seconds + 0.001), dict(wall_seconds=float('inf')),
            dict(results=[dict(row, wall_seconds=1.001) if row['name'] == 'drc' else row for row in rows]),
            dict(results=[dict(row, wall_seconds=-1) if row['name'] == 'drc' else row for row in rows]),
        )
        for changes in probes:
            with self.subTest(fields=list(changes)):
                results.write_text(json.dumps(dict(record, **changes)))
                with self.assertRaises(ValueError):
                    set_version.publish_status()
                self.assertEqual(status.read_bytes(), b'previous report')
                self.assertEqual(companion.read_bytes(), b'previous publication')

        for flag in (True, 0, 'false', None):
            with self.subTest(inputs_changed_during_run=flag):
                results.write_text(json.dumps(dict(record, inputs_changed_during_run=flag)))
                with self.assertRaisesRegex(ValueError, 'inputs or tools changed during the run'):
                    set_version.publish_status()
                with self.assertRaisesRegex(ValueError, 'inputs or tools changed during the run'):
                    set_version.result_inputs(table, runner, require_current=True)
                self.assertEqual(status.read_bytes(), b'previous report')
                self.assertEqual(companion.read_bytes(), b'previous publication')
        results.write_text(json.dumps(dict(record, inputs_changed_during_run=False)))
        self.assertEqual(set_version.result_inputs(table, runner, require_current=True),
                         set_version.bind_inputs(table, inputs))

        without_exit = dict(record)
        del without_exit['exit_code']
        results.write_text(json.dumps(without_exit))
        with self.assertRaises(ValueError):
            set_version.publish_status()
        self.assertEqual(companion.read_bytes(), b'previous publication')

        failed_table = runner.render(failed, seconds, 2).encode()
        staged.write_bytes(failed_table)
        record.update(results=failed, status_sha256=sha256(failed_table).hexdigest(), exit_code=0)
        results.write_text(json.dumps(record))
        with self.assertRaises(ValueError):
            set_version.publish_status()
        record['exit_code'] = 1
        results.write_text(json.dumps(record))
        archive = root/'build/release-status'/f'{DEVELOPMENT}.md'
        archive.parent.mkdir(parents=True, exist_ok=True)
        archive.write_bytes(b'previous report')
        archive.with_suffix('.toml').write_bytes(b'previous publication')
        archive.chmod(0o444)
        files = (archive, archive.with_suffix('.toml'), status, companion)

        def snapshot():
            return {path: (path.read_bytes(), path.stat().st_mode) for path in files}

        before = snapshot()
        for tag in (OBSOLETE, FUTURE, f'0{NEWER}'):
            with self.subTest(publication=tag):
                marker.write_text(json.dumps(dict(config, version=tag)))
                with self.assertRaisesRegex(ValueError, re.escape(SELECT_MESSAGE)):
                    set_version.publish_status()
                self.assertEqual(snapshot(), before)
                self.assertFalse(any(archive.parent.glob(f'{tag}.*')))
        marker.write_text(json.dumps(config))
        replace = Path.replace
        expected_companion = set_version.publication_text(
            record['status_sha256'], set_version.bind_inputs(failed_table, inputs)).encode()

        def interrupt_publication(path, target):
            if target == companion:
                self.assertEqual(archive.read_bytes(), failed_table)
                self.assertEqual(archive.with_suffix('.toml').read_bytes(), expected_companion)
                self.assertEqual(status.read_bytes(), failed_table)
                raise OSError('publication interrupted')
            return replace(path, target)

        directory_mode = status.parent.stat().st_mode
        try:
            status.parent.chmod(0o555)
            # Privileged test processes can bypass directory permissions.
            def enforce_read_only(path, target):
                if target.parent == status.parent and os.access(status.parent, os.W_OK):
                    raise PermissionError('read-only publication directory')
                return replace(path, target)

            with patch.object(Path, 'replace', enforce_read_only), self.assertRaises(PermissionError):
                set_version.publish_status()
        finally:
            status.parent.chmod(directory_mode)
        self.assertEqual(snapshot(), before)

        with (patch.object(Path, 'replace', interrupt_publication),
              self.assertRaisesRegex(OSError, 'publication interrupted')):
            set_version.publish_status()
        self.assertEqual(snapshot(), before)

        # Deliver a real signal after the page rename in a separate publisher.
        # Also refuse the companion rename to exercise the masked rollback.
        interrupt = """
import fcntl, os, signal, sys
from pathlib import Path
from unittest.mock import patch
from checks.run_all import CHECKS
from generators.klayout import set_version

root = set_version.ROOT = Path(sys.argv[1])
sig = signal.Signals[sys.argv[2]]
def terminate(signum, frame):
    with (root/'build/release-status/lock').open() as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('publication lock held', flush=True)
    signal.signal(signum, signal.SIG_DFL)
    os.kill(os.getpid(), signum)

signal.signal(sig, signal.default_int_handler if sig == signal.SIGINT else terminate)
replace = Path.replace
def interrupt(path, target):
    if target == root/set_version.STATUS_INPUTS and sys.argv[3] == 'rollback':
        raise OSError('refused companion')
    result = replace(path, target)
    if target == root/'docs/status.md' and path.name == 'pending':
        os.kill(os.getpid(), sig)
    return result

with (patch.object(Path, 'replace', interrupt),
      patch.object(set_version, 'input_digests', return_value=dict.fromkeys(CHECKS, 'a' * 64))):
    set_version.publish_status()
"""
        for sig in (signal.SIGTERM, signal.SIGINT):
            for outcome in ('publish', 'rollback'):
                with self.subTest(signal=sig.name, outcome=outcome):
                    copy = Path(self.enterContext(tempfile.TemporaryDirectory()))
                    shutil.copytree(root, copy, dirs_exist_ok=True)
                    child = release_fixture_command(
                        [sys.executable, '-c', interrupt, str(copy), sig.name, outcome],
                        f'release atomic {outcome} {sig.name}', RELEASE_SECONDS['rollback'], cwd=release.ROOT)
                    self.assertEqual(child.returncode, -sig, child.stderr)
                    if sig == signal.SIGTERM:
                        self.assertIn('publication lock held', child.stdout)
                    actual = (copy/'docs/status.md').read_bytes(), (copy/STATUS_INPUTS).read_bytes()
                    expected = ((failed_table, expected_companion) if outcome == 'publish'
                                else (before[status][0], before[companion][0]))
                    self.assertEqual(actual, expected)

        set_version.publish_status()
        self.assertEqual(archive.read_bytes(), failed_table)
        self.assertEqual(status.read_bytes(), failed_table)
        self.assertEqual(archive.with_suffix('.toml').read_bytes(), companion.read_bytes())
        publication = set_version.read_companion(companion)
        bound = set_version.matching_inputs(publication, failed_table, runner.CHECKS)
        self.assertEqual(bound, set_version.bind_inputs(failed_table, inputs))
        self.assertIsNone(set_version.matching_inputs(publication, table, runner.CHECKS))
        promoted, _ = set_version.select_rows(table, bound, set_version.bind_inputs(table, inputs),
                                               runner.CHECKS, runner.render)
        self.assertIn(f'| {runner.CHECKS["drc"]} | not run |'.encode(), promoted)

        published = snapshot()
        markerless = {key: value for key, value in record.items() if key not in ('cold', 'reused_checks')}
        for markers in ({}, dict(cold=True), dict(reused_checks=[])):
            with self.subTest(markers=markers):
                results.write_text(json.dumps(dict(markerless, **markers)))
                with self.assertRaisesRegex(ValueError, 'Status publication requires cold check results'):
                    set_version.publish_status()
                self.assertEqual(set_version.result_inputs(failed_table, runner), bound)
                self.assertEqual(snapshot(), published)

        # Authenticate the bytes from both historical timing policies.
        legacy = dict(markerless)
        del legacy['schema_version']
        for budget, verdict in ((1800, 'over budget'), (3600, 'within budget')):
            with self.subTest(legacy_budget=budget):
                timing = b'- Total wall time: 2000.0 seconds; process budget: 2.\n'
                footer = f'- Run time budget ({budget} seconds): {verdict}.\n'.encode()
                original = failed_table.replace(
                    b'- Total wall time: 3601.0 seconds; process budget: 2.\n', timing + footer)
                legacy.update(wall_seconds=2000, budget_seconds=budget, over_budget=budget == 1800,
                              status_sha256=sha256(original).hexdigest())
                results.write_text(json.dumps(legacy))
                staged.write_bytes(original)
                with self.assertRaisesRegex(ValueError, 'Status publication requires cold check results'):
                    set_version.publish_status(runner_exit=1)
                expected_inputs = set_version.bind_inputs(original, inputs)
                self.assertEqual(set_version.result_inputs(original, runner), expected_inputs)
                if budget == 1800:
                    with self.assertRaisesRegex(ValueError, 'Invalid run timing or budget'):
                        set_version.result_inputs(original, runner, staged=True)
                else:
                    self.assertEqual(set_version.result_inputs(original, runner, staged=True), expected_inputs)

                results.write_text(json.dumps(dict(legacy, cold=True, reused_checks=[])))
                with self.assertRaisesRegex(ValueError, 'Expected the current check results format'):
                    set_version.publish_status(runner_exit=1, require_staged=True)
                staged.unlink()
                with self.assertRaises(FileNotFoundError):
                    set_version.publish_status(runner_exit=1, require_staged=True)
                for damage in (dict(over_budget=not legacy['over_budget']), dict(wall_seconds=2001),
                               dict(exit_code=0), dict(status_sha256='0' * 64)):
                    results.write_text(json.dumps(dict(legacy, **damage)))
                    with self.assertRaises(ValueError):
                        set_version.result_inputs(original, runner)
                self.assertEqual(snapshot(), published)

    def test_companions_require_canonical_complete_contents(self):
        from checks.run_all import CHECKS
        from generators.klayout.set_version import matching_inputs, publication_text, read_companion

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        table = b'published bytes'
        bindings = dict.fromkeys(CHECKS, 'b' * 64)
        canonical = publication_text(sha256(table).hexdigest(), bindings).encode()
        for path in (root/STATUS_INPUTS, root/'build/release-status'/f'{DEVELOPMENT}.toml'):
            path.parent.mkdir(parents=True)
            path.write_bytes(canonical)
            self.assertEqual(matching_inputs(read_companion(path), table, CHECKS), bindings)
            for malformed in (canonical.split(b'\n', 1)[1], canonical + b'# extra comment\n',
                              canonical.replace(b'[input_digests]', b'extra = 1\n[input_digests]'),
                              canonical + b'"extra" = "' + b'c' * 64 + b'"\n',
                              canonical.replace(b'"drc"', b'"other"'),
                              canonical.replace(b'b' * 64, b'?' * 64, 1),
                              canonical.replace(b'\n', b'\r\n'),
                              canonical[:canonical.rfind(b'\n"', 0, -1) + 1]):
                with self.subTest(path=path.name, size=len(malformed)):
                    path.write_bytes(malformed)
                    self.assertIsNone(matching_inputs(read_companion(path), table, CHECKS))

    def test_republication_of_identical_report_refreshes_archived_bindings(self):
        root = self.checkout(writable=('checks/drc/fixtures.py',))
        self.select_release(root, NEWER)
        self.seed_install(root)
        passes = {'drc': 1, 'models/grid': 2}
        measured = self.measure(root, passes, publish=True)
        self.select_release(root, OLDER)
        self.select_release(root, NEWER)
        status = root/'docs/status.md'
        self.assertEqual(status.read_bytes(), measured)
        archive = root/'build/release-status'/f'{NEWER}.toml'
        first = tomllib.loads(archive.read_text())['input_digests']

        fixture = root/'checks/drc/fixtures.py'
        fixture.write_bytes(fixture.read_bytes() + b'\n# Revised DRC fixture.\n')
        self.assertEqual(self.measure(root, passes, publish=True), measured)
        published = root/STATUS_INPUTS
        second = tomllib.loads(published.read_text())['input_digests']
        self.assertNotEqual(first['drc'], second['drc'])
        self.assertEqual(first['models/grid'], second['models/grid'])
        self.select_release(root, OLDER)
        self.select_release(root, NEWER)
        self.assertEqual(status.read_bytes(), measured)
        self.assertEqual(archive.read_bytes(), published.read_bytes())

    def test_older_report_with_one_shared_binding_restores_measured_rows(self):
        from generators.klayout.set_version import publication_text

        root = self.checkout()
        self.select_release(root, OLDER)
        self.seed_install(root)
        measured = self.measure(root, {'drc': 1, 'models/grid': 2}, publish=True)
        self.select_release(root, NEWER)
        self.seed_install(root)
        self.measure(root, {'models/grid': 2}, publish=True)
        tracked = tomllib.loads((root/STATUS_INPUTS).read_text())
        archive = root/'build/release-status'/f'{OLDER}.toml'
        older = tomllib.loads(archive.read_text())
        self.assertNotEqual(older['status_sha256'], tracked['status_sha256'])
        # Bindings include the report hash. Inject an overlap on a pending
        # row, leaving both of the older report's measured rows intact.
        older['input_digests']['models'] = tracked['input_digests']['models']
        archive.write_text(publication_text(older['status_sha256'], older['input_digests']))
        self.select_release(root, OLDER)
        self.assertEqual((root/'docs/status.md').read_bytes(), measured)


class ReleaseCommandDigestTests(_ReleaseCommandBase, unittest.TestCase):
    def test_noise_digest_uses_the_source_pin_across_cache_locations(self):
        from checks.run_all import CHECKS, render
        from checks.models.noise.verify_source import CACHED_ARCHIVE
        from generators.klayout.set_version import select_rows

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        record = root/'sources/ngspice-44.2.json'
        record.parent.mkdir()
        names = ('models/noise',)
        cache = root/'alternate-cache'
        cache.mkdir()
        archive = cache/CACHED_ARCHIVE
        data = b'pinned source member'
        member = tarfile.TarInfo('source.c')
        member.size = len(data)
        with tarfile.open(archive, 'w:gz') as bundle:
            bundle.addfile(member, BytesIO(data))
        pin = dict(sha256=sha256(archive.read_bytes()).hexdigest(),
                   noise_equation_reference=dict(members=[
                       dict(path=member.name, sha256=sha256(data).hexdigest())]))
        record.write_text(json.dumps(pin))
        with patch.dict(os.environ, {'TOOLS_CACHE': str(root/'absent-cache')}):
            absent = input_digests(root, names)
        self.assertEqual(absent.keys(), set(names))
        with patch.dict(os.environ, {'TOOLS_CACHE': str(record.parent)}):
            local = record.parent/CACHED_ARCHIVE
            shutil.copyfile(archive, local)
            read = Path.read_bytes
            with patch.object(Path, 'read_bytes', autospec=True, side_effect=read) as reads:
                current = input_digests(root, ('models/thkox', *names))
            self.assertEqual(reads.call_args_list.count(call(local)), 1)
            self.assertEqual(current['models/noise'], absent['models/noise'])
            local.unlink()
        # The other check walks sources, so it can encounter the verifier's
        # archive through a different spelling before the noise check reads it.
        nested = record.parent/'local-cache'
        for directory_link in (False, True):
            with self.subTest(directory_link=directory_link):
                if directory_link:
                    nested.symlink_to(cache, target_is_directory=True)
                else:
                    nested.mkdir()
                    (nested/CACHED_ARCHIVE).symlink_to(archive)
                with patch.dict(os.environ, {'TOOLS_CACHE': str(nested)}), patch.object(
                        Path, 'read_bytes', autospec=True, side_effect=read) as reads:
                    current = input_digests(root, ('models/thkox', *names))
                self.assertEqual(current['models/noise'], absent['models/noise'])
                self.assertEqual(sum(path.resolve() == archive for (path,), _ in reads.call_args_list), 1)
                if directory_link:
                    nested.unlink()
                else:
                    (nested/CACHED_ARCHIVE).unlink()
                    nested.rmdir()
        models = root/'models'
        models.mkdir()
        model = models/'input.lib'
        model.write_bytes(b'model input')
        with patch.dict(os.environ, {'TOOLS_CACHE': str(root/'absent-cache')}):
            with_model = input_digests(root, names)
        for local_cache in (models, models/'cache'/'downloads'):
            with self.subTest(cache=local_cache.relative_to(root)):
                local_cache.mkdir(parents=True, exist_ok=True)
                local = local_cache/CACHED_ARCHIVE
                local.hardlink_to(archive)
                with patch.dict(os.environ, {'TOOLS_CACHE': str(cache)}):
                    self.assertEqual(input_digests(root, names), with_model)
                with patch.dict(os.environ, {'TOOLS_CACHE': str(local_cache)}):
                    self.assertEqual(input_digests(root, names), with_model)
                    model.write_bytes(b'changed model')
                    self.assertNotEqual(input_digests(root, names), with_model)
                    model.write_bytes(b'model input')
                local.unlink()
        model.unlink()
        with patch.dict(os.environ, {'TOOLS_CACHE': str(cache)}):
            verified = input_digests(root, names)
            self.assertEqual(verified, absent)
            self.assertEqual(verified.keys(), set(names))
            relocated = root/'relocated-cache'
            relocated.mkdir()
            shutil.copyfile(archive, relocated/CACHED_ARCHIVE)
            with patch.dict(os.environ, {'TOOLS_CACHE': str(relocated)}):
                self.assertEqual(input_digests(root, names), verified)

            pin['noise_equation_reference']['members'][0]['sha256'] = '0' * 64
            record.write_text(json.dumps(pin))
            with patch.dict(os.environ, {'TOOLS_CACHE': str(root/'absent-cache')}):
                unchecked = input_digests(root, names)
            self.assertEqual(unchecked.keys(), set(names))
            self.assertNotEqual(unchecked, absent)
            self.assertEqual(input_digests(root, names), {})
            archive.write_bytes(b'changed archive')
            self.assertEqual(input_digests(root, names), {})

        rows = [dict(name=name, status='pass' if name in names else 'not run', counts={}) for name in CHECKS]
        table = render(rows, None, None).encode()
        for recorded, current in ((verified, absent), (absent, verified)):
            restored, pending = select_rows(table, recorded, current, CHECKS, render)
            self.assertFalse(pending)
            self.assertEqual(restored, table)
        for recorded, current in ((verified, {}), (unchecked, {})):
            restored, pending = select_rows(table, recorded, current, CHECKS, render)
            self.assertTrue(pending)
            self.assertIn(f'| {CHECKS["models/noise"]} | not run |'.encode(), restored)

    def test_install_digest_requires_access_to_every_directory(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        kit = root/'build/pdk'
        directory = kit/'layouts'
        directory.mkdir(parents=True)
        marker = json.dumps({'version': DEVELOPMENT}).encode()
        record_install(root, kit, DEVELOPMENT)
        verified = selected_install(root, marker)
        self.assertIsNotNone(verified)
        mode = directory.stat().st_mode
        try:
            directory.chmod(0)
            expected = verified if os.access(directory, os.R_OK) else None
            self.assertEqual(selected_install(root, marker), expected)
        finally:
            directory.chmod(mode)

    def test_read_errors_in_kit_or_receipt_invalidate_the_digest(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        kit = root/'build/pdk'
        kit.mkdir(parents=True)
        lef = kit/'zpdk45.tech.lef'
        lef.write_text('LEF control')
        record_install(root, kit, DEVELOPMENT)
        marker = json.dumps({'version': DEVELOPMENT}).encode()
        receipt = install_receipt(root, DEVELOPMENT)
        self.assertEqual(selected_install(root, marker), receipt.read_text())
        read = Path.read_bytes
        for unreadable in (lef, receipt):
            def read_with_error(path):
                if path == unreadable:
                    raise OSError('read failed')
                return read(path)

            with self.subTest(path=unreadable), patch.object(Path, 'read_bytes', read_with_error):
                self.assertIsNone(selected_install(root, marker))

    def test_published_kit_rows_require_the_recorded_build(self):
        source = self.checkout()
        self.enterContext(patch.dict(os.environ, {'TOOLS_CACHE': str(source/'build/empty-cache')}))
        self.select_release(source, NEWER)
        self.seed_install(source, writable=('libs.tech/lef/zpdk45.tech.lef',))
        # A complete published table in a checkout without local check results.
        from checks.run_all import CHECKS
        published = self.measure(source, {name: 1 for name in CHECKS if name not in SRAM_TIMING_CHECKS},
                                 publish=True)
        (source/'build/checks/results.json').unlink()
        status = source/'docs/status.md'
        records = source/'build/release-status'
        lef = source/'build/pdk/libs.tech/lef/zpdk45.tech.lef'
        receipt = records/f'{NEWER}.kit-sha256'
        for fault in ('intact', 'removed LEF', 'changed LEF', 'missing receipt', 'unreadable LEF'):
            with self.subTest(fault=fault):
                for suffix in ('.md', '.toml'):
                    (records/f'{NEWER}{suffix}').unlink(missing_ok=True)
                status.write_bytes(published)
                path = receipt if fault == 'missing receipt' else lef
                original = path.read_bytes()
                mode = path.stat().st_mode
                intact = fault == 'intact'
                if fault in ('removed LEF', 'missing receipt'):
                    path.unlink()
                elif fault == 'changed LEF':
                    path.write_bytes(original + b'\n')
                elif fault == 'unreadable LEF':
                    path.chmod(0)
                    # A privileged test process can still read a mode-000 file.
                    intact = os.access(path, os.R_OK)
                try:
                    self.select_release(source, NEWER)
                finally:
                    if fault == 'unreadable LEF':
                        path.chmod(mode)
                    path.write_bytes(original)
                if intact:
                    self.assertEqual(status.read_bytes(), published)
                else:
                    rows = status.read_text()
                    for title in ('Technology LEF: exact data and KLayout reading',
                                  'Installed files, rules, layers and devices for the kit version',
                                  'Digital tools: synthesis, timing and LEF/netlist reading'):
                        self.assertIn(f'| {title} | not run |', rows)
                    self.assertIn('geometry, corners and temperature | pass |', rows)

    def test_option_shaped_version_cannot_publish_status(self):
        root = self.checkout()
        status = root/'docs/status.md'
        original = status.read_bytes()
        self.seed_install(root)
        measured = self.measure(root, {'models/grid': 2}, publish=False)
        self.assertNotEqual(original, measured)
        status.write_bytes(original)
        before = self.selection_state(root)
        result = subprocess.run(['make', 'kit-version', 'VERSION=--publish-status', f'PYTHON={sys.executable}'],
                                cwd=root, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(SELECT_MESSAGE, result.stderr)
        self.assertEqual(self.selection_state(root), before)

    def test_non_string_requests_are_refused_before_creating_the_lock(self):
        from generators.klayout import set_version

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shutil.copytree(release.ROOT/'tech', root/'tech')
        marker = root/'tech/kit.json'
        original = marker.read_bytes()
        with patch.object(set_version, 'ROOT', root), patch.object(
                set_version, 'release_update', wraps=set_version.release_update) as update:
            for tag in (None, 1):
                with self.subTest(tag=tag):
                    with self.assertRaisesRegex(ValueError, 'Expected a kit version string'):
                        set_version._set_version(tag)
                    update.assert_not_called()
                    self.assertFalse((root/'build').exists())
                    self.assertEqual(marker.read_bytes(), original)


class ReleaseCommandCacheTests(_ReleaseCommandBase, unittest.TestCase):
    def test_complete_command_checks_its_publication_and_preserves_runner_failure(self):
        from checks.models.noise.verify_source import CACHED_ARCHIVE
        from checks.run_all import CHECKS
        from generators.klayout import set_version

        root = self.checkout(writable=('checks/run_all.py', 'checks/drc', 'generators/klayout/pdk.py'))
        generator = root/'generators/klayout/pdk.py'
        self.substitute_kit_build(root)
        cache = Path(os.environ.get('TOOLS_CACHE', release.ROOT/'build/cache')).resolve()
        self.assertTrue((cache/CACHED_ARCHIVE).is_file())
        self.enterContext(patch.dict(os.environ, {
            'TOOLS_CACHE': str(cache),
            'ZPDK45_RELEASE_TIMINGS': str(release.ROOT/'build/fixture-timings.log'),
        }))

        # Stand in for the slow measurements in this checkout only. Keep the
        # real runner, its exit, the publisher and the final switch in make check.
        runner = root/'checks/run_all.py'
        program = runner.read_text()
        entry = program.rindex('\nif __name__')
        measurements = """
from tests.test_release_selection import RELEASE_SECONDS, release_fixture_command
from unittest.mock import patch

def run_checks(budget):
    rows = [dict(name=name, status='pass', counts={}, wall_seconds=1) for name in CHECKS]
    if os.environ['PUBLICATION_TEST_CASE'] == 'change input':
        with (ROOT/'checks/drc/fixtures.py').open('a') as stream:
            stream.write('# Changed after measurement.\\n')
    elif os.environ['PUBLICATION_TEST_CASE'] == 'failed row':
        next(row for row in rows if row['name'] == 'drc').update(status='fail')
    elif os.environ['PUBLICATION_TEST_CASE'] == 'missing row':
        with patch(__name__ + '.section_timeout', return_value=1):
            index = next(index for index, row in enumerate(rows) if row['name'] == 'drc')
            rows[index] = run_one('drc', check_share('drc', budget))
        rows.pop()
    elif os.environ['PUBLICATION_TEST_CASE'] == 'interrupt rebuild':
        rows[0]['wall_seconds'] = 17
    elif os.environ['PUBLICATION_TEST_CASE'] == 'unwritable results':
        rows[0]['wall_seconds'] = 7
        (BUILD/'results.json').mkdir()
    return rows

if __name__ == '__main__' and os.environ['PUBLICATION_TEST_CASE'] == 'no results':
    sys.exit(1)
if __name__ == '__main__' and os.environ['PUBLICATION_TEST_CASE'] == 'interrupt runner':
    import signal
    os.kill(os.getpid(), signal.SIGINT)
if __name__ == '__main__' and os.environ['PUBLICATION_TEST_CASE'] == 'failed row':
    # Leave this invocation's failed measurements staged while a second
    # complete command attempts to use the same checkout.
    exit_code_for_run = run()
    paths = (ROOT/'docs/status.md', ROOT/'docs/status.inputs.toml', BUILD/'status.md', BUILD/'results.json')
    before = [path.read_bytes() for path in paths]
    overlap = release_fixture_command(['make', 'check', f'PYTHON={sys.executable}'],
                                      'release overlapping publication', RELEASE_SECONDS['overlap'], cwd=ROOT,
                                      env={**os.environ, 'PUBLICATION_TEST_CASE': 'no results'})
    unchanged = [path.read_bytes() for path in paths] == before
    (BUILD/'overlap.json').write_text(json.dumps([overlap.returncode, overlap.stderr, unchanged]))
    sys.exit(exit_code_for_run)
"""
        runner.write_text(program[:entry] + measurements + program[entry:])
        (root/'checks/drc/check.py').write_text("""
from pathlib import Path
import subprocess, sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tests.hvt_fit_fixture import detached_sleeping_tree

out = Path(sys.argv[-1])
out.write_text('{"name": "drc", "status": "pass", "counts": {}, "wall_seconds": 0, "tool_versions": {}}')
print('partial output before the DRC hang', flush=True)
subprocess.run(detached_sleeping_tree(out.with_suffix('.tree')), check=True)
""")

        def check(control, tools_cache=cache):
            return release_fixture_command(
                ['make', 'check', f'PYTHON={sys.executable}', f'TOOLS_CACHE={tools_cache}'],
                f'release check {control}', RELEASE_SECONDS['rollback'], cwd=root,
                env={**os.environ, 'PUBLICATION_TEST_CASE': control})

        failed = check('failed row')
        self.assertNotEqual(failed.returncode, 0)
        overlap_exit, overlap_error, unchanged = json.loads((root/'build/checks/overlap.json').read_bytes())
        self.assertNotEqual(overlap_exit, 0)
        self.assertIn('A complete check is already running in this checkout', overlap_error)
        self.assertTrue(unchanged, 'Overlapping check changed staged results or published files')
        self.assertIn('Verified the published page and companion', failed.stdout, failed.stderr)
        results = root/'build/checks/results.json'
        rows = json.loads(results.read_bytes())['results']
        self.assertEqual({row['name'] for row in rows}, CHECKS.keys())
        self.assertEqual([row['name'] for row in rows if row['status'] != 'pass'], ['drc'])
        status = root/'docs/status.md'
        self.assertIn(f'| {CHECKS["drc"]} | fail |'.encode(), status.read_bytes())
        intact = check('pass')
        self.assertEqual(intact.returncode, 0, intact.stdout + intact.stderr)
        self.assertIn(f'| {CHECKS["full-tests"]} | pass |'.encode(), status.read_bytes())

        companion = root/STATUS_INPUTS
        pair = status.read_bytes(), companion.read_bytes()
        previous_results = results.read_bytes()
        empty_cache = root/'build/empty-cache'
        missing = check('missing row', empty_cache)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn(f'Missing pinned archive {CACHED_ARCHIVE}', missing.stderr)
        self.assertEqual(results.read_bytes(), previous_results)
        self.assertEqual((status.read_bytes(), companion.read_bytes()), pair)

        for control, message in (('missing row', 'Expected one result and one input digest'),
                                 ('unwritable results', 'Is a directory')):
            with self.subTest(control=control):
                refused = check(control)
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn(message, refused.stderr)
                self.assertNotEqual(results.with_name('status.md').read_bytes(), pair[0])
                self.assertEqual((status.read_bytes(), companion.read_bytes()), pair)
                if control == 'missing row':
                    self.assertIn('drc hung', results.with_name('drc.log').read_text())
                    assert_detached_tree_reaped(self, results.with_name('drc.tree'))
                    hung = [row for row in json.loads(results.read_text())['results']
                            if row['name'] == 'drc']
                    self.assertEqual([row['status'] for row in hung], ['could not run'])
        self.assertTrue(results.is_dir())
        results.rmdir()

        # Every verification builds a fresh copy of these published sources.
        for path in (root/'checks/drc/fixtures.py', root/STATUS_INPUTS):
            with self.subTest(damaged=path.name):
                original = path.read_bytes()
                if path.name == 'fixtures.py':
                    path.write_bytes(original + b'\n# Changed after publication.\n')
                else:
                    binding = tomllib.loads(original.decode())['input_digests']['drc'].encode()
                    path.write_bytes(original.replace(binding, b'0' * 64, 1))
                try:
                    changed = subprocess.run([sys.executable, '-m', 'generators.klayout.set_version',
                                              '--verify-status'], cwd=root, capture_output=True, text=True)
                    self.assertNotEqual(changed.returncode, 0)
                    self.assertIn('Restored docs/status.md differs', changed.stderr)
                finally:
                    path.write_bytes(original)

        # Damage the clean checkout just after its final switch so the page
        # comparison passes and each of the companion checks sees its own fault.
        starting_version = release.read(root/'tech/kit.json')['version']
        run = subprocess.run
        for target, message in ((STATUS_INPUTS, 'Status companion changed during the version switch'),
                                ('checks/drc/fixtures.py',
                                 'Status companion does not match the restored page and rebuilt inputs')):
            def switch(args, **kwargs):
                result = run(args, **kwargs)
                if args[-1] == starting_version:
                    with (kwargs['cwd']/target).open('ab') as stream:
                        stream.write(b'\n# Changed after the switch.\n')
                return result

            with (self.subTest(target=target), patch.object(set_version, 'ROOT', root),
                  patch.object(subprocess, 'run', switch), self.assertRaisesRegex(ValueError, message)):
                set_version.verify_status(*pair)

        # Changing inputs during measurement invalidates the run even when every row passes.
        stale = check('change input')
        self.assertNotEqual(stale.returncode, 0)
        self.assertIn('inputs or tools changed during the run', stale.stderr)
        mutated = json.loads(results.read_bytes())
        self.assertTrue(all(row['status'] == 'pass' for row in mutated['results']))
        self.assertEqual(mutated['exit_code'], 1)
        self.assertIs(mutated['cold'], False)
        self.assertIs(mutated['inputs_changed_during_run'], True)
        self.assertNotIn('reuse_input_digests', mutated)
        archive = root/'build/release-status'/f'{starting_version}.md'
        files = (status, companion, archive, archive.with_suffix('.toml'))
        self.assertEqual(tuple(path.read_bytes() for path in files), pair + pair)

        command = [sys.executable, '-m', 'generators.klayout.set_version', '--check-and-publish']

        def interrupt(control, sig):
            return release_fixture_command(
                command, f'release {control} {sig.name}', RELEASE_SECONDS['rollback'],
                cwd=root, start_new_session=True,
                preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
                env={**os.environ, 'PUBLICATION_TEST_CASE': control,
                     'PUBLICATION_TEST_ROOT': str(root), 'PUBLICATION_TEST_SIGNAL': sig.name})

        stopped = interrupt('interrupt runner', signal.SIGINT)
        self.assertEqual(stopped.returncode, 128 + signal.SIGINT, stopped.stderr)
        self.assertIn('Check runner stopped by SIGINT', stopped.stderr)
        self.assertNotIn('No such file', stopped.stderr)
        self.assertFalse(results.with_name('status.md').exists())
        self.assertEqual(tuple(path.read_bytes() for path in files), pair + pair)

        # Interrupt the publisher's process group from inside the fresh kit
        # build, after observing the new publication in both checkouts.
        with generator.open('a') as stream:
            stream.write("""
import os
if __name__ == '__main__' and ROOT != Path(os.environ['PUBLICATION_TEST_ROOT']):
    import signal
    origin = Path(os.environ['PUBLICATION_TEST_ROOT'])
    assert (ROOT/'docs/status.md').read_bytes() == (origin/'build/checks/status.md').read_bytes()
    assert (origin/'docs/status.md').read_bytes() == (ROOT/'docs/status.md').read_bytes()
    print('Interrupting the clean kit build', flush=True)
    os.killpg(os.getpgrp(), signal.Signals[os.environ['PUBLICATION_TEST_SIGNAL']])
""")
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=sig.name):
                stopped = interrupt('interrupt rebuild', sig)
                self.assertIn('Interrupting the clean kit build', stopped.stdout, stopped.stderr)
                self.assertIn(stopped.returncode, (-sig, 128 + sig), stopped.stderr)
                self.assertNotEqual(results.with_name('status.md').read_bytes(), pair[0])
                self.assertEqual(tuple(path.read_bytes() for path in files), pair + pair)


class ReleaseSramCacheCommandTests(_ReleaseCommandBase, unittest.TestCase):
    def test_sram_timing_rows_require_the_installed_view_and_both_accepted_receipts(self):
        from checks.run_all import CHECKS, render
        from generators.klayout.set_version import select_rows

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        kit = root/'build/pdk'
        liberty = kit/'libs.ref/zpdk45_sram/liberty'
        liberty.mkdir(parents=True)
        view = liberty/'zpdk45_sram__tt_1p00V_27C__min.lib'
        view.write_bytes(b'early Liberty view')
        hashes = {name + '_sha256': sha256(name.encode()).hexdigest() for name in ('freeze', 'collection')}
        installed_record = liberty/'record.json'
        shipped_record = root/SOURCE/'record.json'
        shipped_record.parent.mkdir(parents=True)
        shutil.copyfile(view, shipped_record.parent/view.name)
        record = dict(hashes, files=[dict(filename=view.name)])
        for path in (shipped_record, installed_record):
            path.write_text(json.dumps(record))
        marker = json.dumps({'version': DEVELOPMENT}).encode()
        record_install(root, kit, DEVELOPMENT)

        names = ('sram/timing', 'sram/timing/samples')
        recorded = input_digests(root, names, marker=marker)
        self.assertEqual(recorded.keys(), set(names))
        self.assertTrue(all(digest.startswith('kit:') for digest in recorded.values()))
        rows = [dict(name=name, status='pass', wall_seconds=1, counts={}) if name in names
                else dict(name=name, status='not run', counts={}) for name in CHECKS]
        table = render(rows, None, None).encode()
        read = Path.read_bytes
        reads = []

        def trace_record(path):
            if path in (installed_record, shipped_record):
                reads.append(path)
            return read(path)

        with patch.object(Path, 'read_bytes', trace_record):
            current = input_digests(root, names, marker=marker)
        self.assertCountEqual(reads, (installed_record, shipped_record))
        intact, _ = select_rows(table, recorded, current, CHECKS, render)
        unrecorded, pending = select_rows(table, {}, current, CHECKS, render)
        self.assertTrue(pending)
        for name in names:
            self.assertIn(f'| {CHECKS[name]} | pass |'.encode(), intact)
            self.assertIn(f'| {CHECKS[name]} | not run |'.encode(), unrecorded)

        for fault in ('removed view', 'different freeze', 'different collection'):
            with self.subTest(fault=fault):
                if fault == 'removed view':
                    original = view.read_bytes()
                    view.unlink()
                    self.assertIsNone(selected_install(root, marker))
                else:
                    receipt = fault.split()[-1] + '_sha256'
                    installed_record.write_text(json.dumps(dict(record, **{receipt: '0' * 64})))
                    record_install(root, kit, DEVELOPMENT)
                    self.assertIsNotNone(selected_install(root, marker))
                current = input_digests(root, names, marker=marker)
                self.assertEqual(current, {})
                filtered, pending = select_rows(table, recorded, current, CHECKS, render)
                self.assertTrue(pending)
                for name in names:
                    self.assertIn(f'| {CHECKS[name]} | not run |'.encode(), filtered)
                if fault == 'removed view':
                    view.write_bytes(original)
                installed_record.write_bytes(shipped_record.read_bytes())
                record_install(root, kit, DEVELOPMENT)

    def test_unmeasured_sram_rows_cannot_reuse_another_status_pages_digests(self):
        from checks.run_all import ALL_CHECKS

        source = self.checkout()

        def select(version):
            subprocess.run(['make', 'kit-version', f'VERSION={version}', f'PYTHON={sys.executable}'],
                           cwd=source, capture_output=True, text=True, check=True)

        status = source/'docs/status.md'
        kit = source/'build/pdk'
        shutil.copytree(source/SOURCE, kit/INSTALLED)
        (kit/'tech').mkdir()
        archive = source/'build/release-status'
        titles = [ALL_CHECKS[name] for name in sorted(SRAM_TIMING_CHECKS)]

        for version in SELECTABLE:
            with self.subTest(version=version):
                select(version)
                shutil.copyfile(source/'tech/kit.json', kit/'tech/kit.json')
                record_install(source, kit, version)
                seeded = status.read_text()
                for title in titles:
                    pending = f'| {title} | not run | — |'
                    self.assertIn(pending, seeded)
                    seeded = seeded.replace(pending, f'| {title} | pass | 1.0 |', 1)

                status.write_text(seeded)
                select(version)
                for title in titles:
                    self.assertIn(f'| {title} | not run |', status.read_text())
                saved = archive/f'{version}.md'
                self.assertEqual(saved.read_bytes(), status.read_bytes())
                evidence = tomllib.loads(saved.with_suffix('.toml').read_text())['input_digests']
                self.assertTrue(SRAM_TIMING_CHECKS <= evidence.keys())
                self.assertFalse((source/'build/checks/results.json').exists())

                status.write_text(seeded)
                select(version)
                rows = {line.split(' | ')[0][2:]: line.split(' | ')[1]
                        for line in status.read_text().splitlines() if line.startswith('| ')}
                self.assertEqual([rows[title] for title in titles], ['not run', 'not run'])

    def test_sram_timing_rows_require_the_shipped_views(self):
        from checks.run_all import CHECKS, render
        from generators.klayout.set_version import select_rows

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        kit = root/'build/pdk'
        for directory in (root/SOURCE, kit/INSTALLED):
            shutil.copytree(release.ROOT/SOURCE, directory)
        shipped_view = root/SOURCE/'zpdk45_sram__tt_1p00V_27C__min.lib'
        original = shipped_view.read_bytes()
        table = render([dict(name=name, status='pass', wall_seconds=1, counts={})
                        if name in SRAM_TIMING_CHECKS else dict(name=name, status='not run', counts={})
                        for name in CHECKS], None, None).encode()
        for version in SELECTABLE:
            with self.subTest(version=version):
                marker = json.dumps({'version': version}).encode()
                record_install(root, kit, version)
                saved = input_digests(root, SRAM_TIMING_CHECKS, marker=marker)
                self.assertEqual(saved.keys(), SRAM_TIMING_CHECKS)
                intact, _ = select_rows(table, saved, saved, CHECKS, render)
                self.assertEqual(intact, table)
                for directory in (shipped_view.parent, shipped_view.parent.parent):
                    with self.subTest(link=directory.relative_to(root)):
                        backup = directory.rename(root/'original-directory')
                        directory.symlink_to(backup, target_is_directory=True)
                        try:
                            self.assertEqual(shipped_view.read_bytes(), original)
                            self.assertEqual(input_digests(root, SRAM_TIMING_CHECKS, marker=marker), {})
                        finally:
                            directory.unlink()
                            backup.rename(directory)
                extra = kit/INSTALLED/'unexpected'
                for create in (os.mkfifo, Path.mkdir, Path.touch):
                    with self.subTest(unexpected_entry=create.__name__):
                        create(extra)
                        try:
                            self.assertIsNone(selected_install(root, marker))
                            self.assertEqual(input_digests(root, SRAM_TIMING_CHECKS, marker=marker), {})
                            with self.assertRaises(ValueError):
                                record_install(root, kit, version)
                        finally:
                            if extra.is_dir():
                                extra.rmdir()
                            else:
                                extra.unlink()
                shipped_view.unlink()
                shipped_view.symlink_to(kit/INSTALLED/shipped_view.name)
                self.assertEqual(shipped_view.read_bytes(), original)
                self.assertEqual(input_digests(root, SRAM_TIMING_CHECKS, marker=marker), {})
                shipped_view.unlink()
                try:
                    self.assertIsNotNone(selected_install(root, marker))
                    current = input_digests(root, SRAM_TIMING_CHECKS, marker=marker)
                    self.assertEqual(current, {})
                    filtered, pending = select_rows(table, saved, current, CHECKS, render)
                    rows = {line.split(' | ')[0][2:]: line.split(' | ')[1]
                            for line in filtered.decode().splitlines() if line.startswith('| ')}
                    self.assertEqual({name: rows[CHECKS[name]] for name in SRAM_TIMING_CHECKS},
                                     dict.fromkeys(SRAM_TIMING_CHECKS, 'not run'))
                    self.assertTrue(pending)
                finally:
                    shipped_view.write_bytes(original)

    def test_saved_rows_follow_their_check_inputs(self):
        source = self.checkout(writable=('checks/drc/fixtures.py',))

        def select(version):
            return self.select_release(source, version)

        status = source/'docs/status.md'
        select(OLDER)
        self.seed_install(source)
        # Use the normal result publisher with deterministic outcomes.
        publish = """
from unittest.mock import patch
from checks import run_all as runner
rows = [dict(name=name, status='not run', counts={}) for name in runner.CHECKS]
for row in rows:
    if row['name'] == 'drc':
        row.update(status='fail', error='WELL.1 control', wall_seconds=2.0)
    elif row['name'] == 'models/grid':
        row.update(status='pass', wall_seconds=3.0, counts={'measurements': 1200})
    elif row['name'] == 'kit/inventory':
        files = sum(p.is_file() for p in (runner.ROOT/'build/pdk').rglob('*'))
        row.update(status='pass', wall_seconds=4.0, counts={'files': files})
with patch.object(runner, 'run_checks', return_value=rows):
    raise SystemExit(runner.run([]))
"""
        def publish_results():
            result = subprocess.run([sys.executable, '-B', '-c', publish], cwd=source,
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.install_local_results(source, result.returncode)

        publish_results()
        measured = status.read_bytes()
        select(NEWER)
        select(OLDER)
        self.assertEqual(status.read_bytes(), measured)
        select(NEWER)
        self.seed_install(source)
        select(OLDER)
        self.assertIn('devices for the kit version | not run | — |', status.read_text())
        self.assertIn('WELL.1 control', status.read_text())
        self.seed_install(source)
        publish_results()
        installed = source/'build/pdk/devices/nfet_core.json'
        installed.unlink()
        select(OLDER)
        self.assertIn('devices for the kit version | not run | — |', status.read_text())
        self.assertIn('WELL.1 control', status.read_text())
        self.assertIn(' | pass | 3.0 | measurements: 1200 |', status.read_text())
        self.seed_install(source)
        # A change after measurement and before departure must not be signed
        # with the new inputs, even if every generated reference page is identical.
        publish_results()
        fixture = source/'checks/drc/fixtures.py'
        fixture.write_text(fixture.read_text() + '\n# Changed DRC fixture input.\n')
        select(NEWER)
        select(OLDER)
        self.assertNotIn('WELL.1 control', status.read_text())
        self.assertIn(' | pass | 3.0 | measurements: 1200 |', status.read_text())
        publish_results()
        rules = source/'tech/rules.json'
        doc = json.loads(rules.read_bytes())
        well = next(row for row in doc['rules'] if row['id'] == 'WELL.1')
        well['applies_from'] = f'v{NEWER}'
        rules.write_text(json.dumps(doc))
        select(OLDER)
        self.assertNotIn('WELL.1 control', status.read_text())
        self.assertIn('marker locations and metal density | not run | — |', status.read_text())
        self.assertIn(' | pass | 3.0 | measurements: 1200 |', status.read_text())
        self.assertNotIn('Total wall time', status.read_text())
        select(NEWER)
        select(OLDER)
        self.assertNotIn('WELL.1 control', status.read_text())
        self.assertIn(' | pass | 3.0 | measurements: 1200 |', status.read_text())
        select(NEWER)
        metadata = source/'build/release-status'/f'{OLDER}.toml'
        metadata.write_text(''.join(line for line in metadata.read_text().splitlines(keepends=True)
                                    if not line.startswith('"models/grid"')))
        select(OLDER)
        self.assertNotIn(' | pass | 3.0 | measurements: 1200 |', status.read_text())

    def test_pages_and_installed_caches_across_version_changes(self):
        with tempfile.TemporaryDirectory(dir=self.fixture_root) as folder:
            source = self.checkout(Path(folder), writable=('checks/drc/fixtures.py',))
            (source/'review').mkdir()
            (source/'review/note').write_text('local review\n')
            from checks.models.noise.verify_source import CACHED_ARCHIVE
            supplied_cache = Path(os.environ.get('TOOLS_CACHE', release.ROOT/'build/cache')).resolve()
            self.enterContext(patch.dict(os.environ, {'TOOLS_CACHE': str(source/'build/empty-cache')}))
            self.assertFalse((source/'build').exists())

            def make(*args, checkout=source):
                result = subprocess.run(['make', *args, f'PYTHON={sys.executable}'], cwd=checkout,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return result.stdout

            def check_cached_round_trip(older, destination, expected_status):
                cached = copy_checkout(source, Path(folder)/destination)
                self.assertFalse((cached/'build').exists())
                marker = cached/'tech/kit.json'
                with patch.dict(os.environ, {'TOOLS_CACHE': str(supplied_cache)}):
                    self.seed_install(cached)
                    for version in (older, NEWER):
                        make('kit-version', f'VERSION={version}', checkout=cached)
                        self.assertEqual(release.read(marker)['version'], version)
                    self.assertEqual((cached/'docs/status.md').read_bytes(), expected_status)

            status = source/'docs/status.md'
            make('kit-version', f'VERSION={NEWER}')
            shutil.rmtree(source/'build')
            # Start with the previous publication and a changed measured source.
            fixture = source/'checks/drc/fixtures.py'
            with fixture.open('a') as stream:
                stream.write('\n# Revised DRC fixture.\n')
            self.seed_install(source, writable=('.',))
            for name in ('devices/thkox', 'generators/inductor', 'examples/inductor'):
                self.assertTrue((source/'build/pdk'/name).is_dir(), name)
            self.measure(source, publish=True)
            pages = [source/'docs/limits.md', status, *(source/'docs/guide/reference').glob('*.md')]
            self.assertTrue((supplied_cache/CACHED_ARCHIVE).is_file(),
                            f'Missing pinned archive {CACHED_ARCHIVE}. Supply it in TOOLS_CACHE.')
            check_cached_round_trip(OLDER, 'cached-selectable', status.read_bytes())

            # Switch across the historical ownership boundary to exercise
            # retirement and restoration after the released kit gains oxide.
            source_marker = source/'tech/kit.json'
            source_marker.write_text(json.dumps(dict(
                release.read(source_marker), selectable_versions=[THIN_RELEASE, NEWER])))
            make('kit-version', f'VERSION={NEWER}')
            self.measure(source, publish=True)
            originals = {p: p.read_bytes() for p in pages}
            check_cached_round_trip(THIN_RELEASE, 'cached-thin', originals[status])
            kit = source/'build/pdk'
            pristine = shutil.copytree(kit, source/'build/pristine')
            make('kit-version', f'VERSION={THIN_RELEASE}')
            from generators.sram.install import verify_views
            marker = kit/'tech/kit.json'
            marker.write_text(json.dumps({'version': THIN_RELEASE}))
            with self.assertRaisesRegex(ValueError, r'generators/pcells/hvt_rules\.py.*kit version'):
                verify_views(kit)

            modules = kit/'generators/pcells'
            caches = {}
            for name in ('mos', 'inductor', 'hvt_rules', 'zpdk45_pcells'):
                module = modules/(name+'.py')
                tagged = py_compile.compile(str(module), doraise=True)
                adjacent = py_compile.compile(str(module), cfile=str(module.with_suffix('.pyc')), doraise=True)
                caches[name] = (Path(tagged), Path(adjacent))
            shared = {path: path.read_bytes() for path in caches['mos']}
            complete = status.read_text()
            row = next(line for line in complete.splitlines(keepends=True) if ' | not run | ' in line)
            for replacement in ('', row + row):
                with self.subTest(status_row='duplicate' if replacement else 'missing'):
                    status.write_text(complete.replace(row, replacement, 1))
                    make('kit-version', f'VERSION={THIN_RELEASE}')
                    self.assertEqual(status.read_text().splitlines(), complete.splitlines())
            self.assertNotIn('LC tank', (source/'docs/status.md').read_text())
            self.assertNotIn('## ind_spiral', (source/'docs/guide/reference/devices.md').read_text())
            self.assertIn('cannot be used with it.', (source/'docs/limits.md').read_text())
            make('pdk')
            measured = self.measure(source, {'drc': 0.1}, publish=False).decode()
            for name, paths in caches.items():
                for path in paths:
                    self.assertEqual(path.exists(), name == 'mos', path)
            for path, original in shared.items():
                self.assertEqual(path.read_bytes(), original)
            for path in ('devices/thkox', 'generators/inductor', 'examples/inductor'):
                self.assertFalse((kit/path).exists(), path)
            # Exercise the guide's actual import preamble without a native tool.
            from checks.guide import pages as guide
            text = (source/'docs/guide'/guide.OWN_LAYOUT).read_text()
            draw = dict(guide.blocks(text, guide.OWN_LAYOUT))['own-layout-draw']
            preamble = draw.split("<<'PYTHON'\n", 1)[1].split('zpdk45_pcells.register(db, kit)', 1)[0]
            probe = ("import sys, types\n"
                     "sys.modules['klayout'] = types.SimpleNamespace(db=None)\n" + preamble
                     + "assert Path(zpdk45_pcells.__file__).resolve().is_relative_to(kit.resolve())\n"
                     + "assert 'nfet_hvt' in zpdk45_pcells.contracts(kit)\n")
            result = subprocess.run([sys.executable, '-B', '-c', probe], cwd=source,
                                    text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            shutil.rmtree(kit)
            pristine.rename(kit)
            make('kit-version', f'VERSION={NEWER}')
            for page in pages:
                self.assertEqual(page.read_bytes(), originals[page], page.name)
            make('kit-version', f'VERSION={THIN_RELEASE}')
            self.assertEqual(status.read_text(), measured)
            archived, = [p for p in (source/'build/release-status').glob('*.md')
                         if p.read_bytes() == originals[status]]
            stale = source/'checks'/f'status-{NEWER}-{archived.name}'
            stale.write_bytes(originals[status] + b'\nStale measurement.\n')
            # A stale archive has the same input key and row titles as the local report.
            archived.write_bytes(stale.read_bytes())
            output = make('kit-version', f'VERSION={NEWER}')
            self.assertIn('not run', output)
            self.assertNotIn(b' | pass | ', status.read_bytes())
            make('kit-version', f'VERSION={THIN_RELEASE}')
            self.assertEqual(status.read_text(), measured)
            missing = next(line for line in measured.splitlines(keepends=True) if ' | not run | ' in line)
            status.write_text(measured.replace(missing, '', 1) + '\n- Total wall time: 1.0 seconds.\n')
            make('kit-version', f'VERSION={NEWER}')
            make('kit-version', f'VERSION={THIN_RELEASE}')
            self.assertEqual(status.read_text(), complete)
            shutil.rmtree(source/'build')
            output = make('kit-version', f'VERSION={NEWER}')
            self.assertIn('not run', output)
            self.assertIn('make check', output)
            render_pending = (
                'from checks.run_all import CHECKS, render\n'
                'rows = [dict(name=name, status="not run", counts={}) for name in CHECKS]\n'
                'print(render(rows, None, None), end="")')
            pending = subprocess.check_output([sys.executable, '-B', '-c', render_pending], cwd=source)
            self.assertEqual(status.read_bytes(), pending)
            for page in pages:
                if page != status:
                    self.assertEqual(page.read_bytes(), originals[page], page.name)

            # The target release's complete local table can already be present on a fresh checkout.
            self.seed_install(source)
            local = self.measure(source, {'drc': 1.2}, publish=True).decode()
            make('kit-version', f'VERSION={THIN_RELEASE}')
            shutil.rmtree(source/'build')
            status.write_text(local)
            make('kit-version', f'VERSION={NEWER}')
            self.assertEqual(status.read_text(), local)


class ReleaseSwitchSignalCommandTests(_ReleaseCommandBase, unittest.TestCase):
    def test_switch_failure_restores_originals_and_removes_new_archive_files(self):
        from generators.klayout import set_version

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(set_version, 'ROOT', root))
        marker = root/'tech/kit.json'
        marker.parent.mkdir()
        marker.write_text(json.dumps(dict(release.read(release.ROOT/'tech/kit.json'), version=NEWER)))
        marker.chmod(0o440)
        status = root/'docs/status.md'
        status.parent.mkdir()
        status.write_bytes(b'current report')
        archive = root/'build/release-status'/f'{NEWER}.md'
        archive.parent.mkdir(parents=True)
        archive.write_bytes(b'older report')
        archive.chmod(0o444)
        companion = archive.with_suffix('.toml')
        files = (marker, status, archive)
        before = {path: (path.read_bytes(), path.stat().st_mode) for path in files}

        def interrupt_switch():
            self.assertEqual(archive.read_bytes(), status.read_bytes())
            self.assertEqual(companion.read_bytes(), b'')
            self.assertEqual(json.loads(marker.read_bytes())['version'], OLDER)
            raise OSError('switch interrupted')

        with (patch.object(set_version, 'generated_pages', interrupt_switch),
              self.assertRaisesRegex(OSError, 'switch interrupted')):
            set_version._set_version(OLDER)
        for path in files:
            self.assertEqual((path.read_bytes(), path.stat().st_mode), before[path])
        self.assertFalse(companion.exists())

    def test_selectable_kits_build_round_trip_and_refuse_other_versions(self):
        root = self.checkout()
        marker = root/'tech/kit.json'
        archive = root/'build/release-status'
        kit = root/'build/pdk'
        config = json.loads(marker.read_bytes())
        pair = config['selectable_versions']
        self.assertEqual(pair, ['4.5', '5.0'])
        refused_versions = (*REFUSED_VERSIONS, '4.0', '3.0', '2.0', '2.2', '2.1', '1.7', '1.2')
        self.assertIsInstance(pair, list)
        self.assertEqual(len(pair), 2)
        for tag in pair:
            self.assertRegex(tag, r'\A(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\Z')
        older, newer = (tuple(map(int, tag.split('.'))) for tag in pair)
        self.assertLess(older, newer)
        self.assertEqual(config['version'], DEVELOPMENT)
        self.assertIn(DEVELOPMENT, pair)
        self.assertTrue(release.reached('1.2', NEWER_NUMBER), 'The newer kit must reach the 1.2 devices')

        def refusals():
            before = self.selection_state(root)
            for tag in refused_versions:
                with self.subTest(refused=tag, populated=archive.exists()):
                    result = subprocess.run(['make', 'kit-version', f'VERSION={tag}', f'PYTHON={sys.executable}'],
                                            cwd=root, capture_output=True, text=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(SELECT_MESSAGE, result.stderr)
                    self.assertEqual(self.selection_state(root), before)

        def select_and_build(tag, *, seed=False):
            self.select_release(root, tag)
            if tag == DEVELOPMENT:
                self.assertEqual((root/'docs/limits.md').read_bytes(), (release.ROOT/'docs/limits.md').read_bytes())
            if seed:
                self.seed_install(root, writable=('.',))
            else:
                self.make_release(root, 'pdk')
            for name in ('checks/mixed/v45_dnwell_sub.py', 'generators/mixed/__init__.py',
                         'generators/mixed/v45_sar10b.py', 'generators/sram/v45_sram_kib.py'):
                self.assertTrue((kit/name).is_file(), name)
            self.assertEqual(kit_select.installed_profile(kit)['profile'],
                             kit_select.EULER_V2 if tag == NEWER else kit_select.LEGACY)
            advertised = {value for page in (root/'README.md', *root.glob('docs/**/*.md'))
                          for value in re.findall(r'kit-version\s+VERSION=([^\s`]+)', page.read_text())}
            self.assertEqual(advertised, set(pair) if tag == DEVELOPMENT else {'<version>'})
            selected_config = json.loads(marker.read_bytes())
            self.assertEqual(selected_config['selectable_versions'], pair)
            self.assertEqual(selected_config['version'], tag)
            self.assertEqual(release.read(kit/'tech/kit.json')['version'], tag)
            self.assertEqual((kit/release.AC_RANGE).exists(), release.reached('1.3', release.version(tag)))
            for device in ('ind_spiral.json', 'thkox/nfet_thkox.json', 'thkox/pfet_thkox.json'):
                self.assertEqual((kit/'devices'/device).exists(), release.reached('1.2', release.version(tag)),
                                 device)

        refusals()
        ac_range = root/release.AC_RANGE
        seed_start = ac_range.is_file()
        if not seed_start:
            ac_range.write_text(json.dumps({'schema_version': 1, 'release': NEWER}))
        select_and_build(NEWER, seed=seed_start)
        self.assertEqual((kit/release.AC_RANGE).read_bytes(), ac_range.read_bytes())
        measured = self.measure(root, {'models/grid': 2}, publish=True)
        self.assertIn(b' | pass | 2.0 |', measured)
        original_kit = installed_digest(kit)
        self.assertEqual(sum(path.is_file() for path in kit.rglob('*')), 763)
        lef = kit/'libs.ref/zpdk45_std/lef/zpdk45_std.lef'
        intact = lef.read_bytes()
        lef.write_bytes(re.sub(rb'(?s)(MACRO INV_X1\n.*?  SIZE )\S+', rb'\g<1>0.57', intact, count=1))
        with self.assertRaisesRegex(ValueError, 'area differs from the LEF for INV_X1'):
            check_euler_areas(kit)
        lef.write_bytes(intact)
        check_euler_areas(kit)
        original_receipt = install_receipt(root, NEWER).read_bytes()
        obsolete = [archive/f'{OBSOLETE}{suffix}' for suffix in ('.md', '.toml', '.kit-sha256')]
        obsolete.append(archive/f'{NONCANONICAL_NEWER}.md')
        unrelated = [archive/name for name in ('notes.md', 'local.toml', 'latest.kit-sha256', f'{OBSOLETE}.md.bak')]
        for path in obsolete + unrelated:
            path.write_text(path.name)

        select_and_build(OLDER)
        self.assertEqual(sum(path.is_file() for path in kit.rglob('*')), 716)
        # The whole 4.5 kit, the timing files and the three moved runner sources included, as shipped.
        self.assertEqual(installed_digest(kit), 'c86a7f8c76bc11932219d19212601df665ec1c3add4d13ca07d7e26cb6709d20')
        for group in release.later_components(older):
            for name in group['installed']:
                self.assertFalse((kit/name).exists(), name)
        self.assertNotIn('non_mos_devices', release.read(kit/'tech/kit.json'))
        for path in obsolete:
            self.assertFalse(path.exists(), path)
        for path in unrelated:
            self.assertEqual(path.read_text(), path.name)
        self.assertEqual((archive/f'{NEWER}.md').read_bytes(), measured)
        self.assertEqual((archive/f'{NEWER}.toml').read_bytes(), (root/STATUS_INPUTS).read_bytes())
        self.assertEqual(install_receipt(root, NEWER).read_bytes(), original_receipt)
        for tag in SELECTABLE:
            for suffix in ('.md', '.toml', '.kit-sha256'):
                self.assertTrue((archive/f'{tag}{suffix}').is_file())
        refusals()
        select_and_build(NEWER)
        self.assertEqual(installed_digest(kit), original_kit)
        self.assertEqual((root/'docs/status.md').read_bytes(), measured)
        self.run_relocated_benches(kit)

    def run_relocated_benches(self, kit):
        """Enter each bench from a copy of the kit alone, without circuit simulation."""
        with tempfile.TemporaryDirectory() as folder:
            work, moved = Path(folder), Path(folder)/'kit'
            shutil.copytree(kit, moved)
            converter, memory = (release.read(moved/f'models/lib/v45_receipts/{name}_summary.json')
                                 for name in ('sar10b', 'sram_kib'))
            (work/'sar.json').write_text(json.dumps(converter['reports'][1]))  # ss reads the corner library
            substrate = ("import sys; sys.path.insert(0, '.'); from checks.mixed.v45_dnwell_sub import main; "
                         "main(['verify', '--help'])")
            for command in (['generators/mixed/v45_sar10b.py', 'verify', '--input', str(work/'sar.json')],
                            ['generators/sram/v45_sram_kib.py', 'compile', '--size', '64x16', '--out', str(work/'sram')],
                            ['-c', substrate]):
                result = subprocess.run([sys.executable, '-I', '-B', *command], cwd=moved, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn(release.read(work/'sram/receipt.json'), memory['compile'])

    def test_interrupted_cleanup_rolls_back_then_migrates_obsolete_selection(self):
        root = self.checkout()
        marker = root/'tech/kit.json'
        self.select_release(root, NEWER)
        archive = root/'build/release-status'
        marker.write_text(json.dumps(dict(release.read(marker), version=FUTURE)))
        obsolete = [archive/f'{FUTURE}{suffix}' for suffix in ('.md', '.toml', '.kit-sha256')]
        for path in obsolete:
            path.write_text(path.name)
        before = self.selection_state(root)
        script = """
from pathlib import Path
import sys
from unittest.mock import patch
from generators.klayout import set_version

obsolete, target = sys.argv[1:]
unlink = Path.unlink
def interrupt(path, *args, **kwargs):
    unlink(path, *args, **kwargs)
    if path.parent == set_version.ROOT/'build/release-status' and path.stem == obsolete:
        assert not path.exists()
        assert set_version.release.read(set_version.ROOT/'tech/kit.json')['version'] == target
        raise KeyboardInterrupt('interrupted obsolete archive cleanup')

with patch.object(Path, 'unlink', interrupt):
    set_version._set_version(target)
"""
        result = subprocess.run([sys.executable, '-B', '-c', script, FUTURE, OLDER], cwd=root,
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('KeyboardInterrupt: interrupted obsolete archive cleanup', result.stderr)
        self.assertEqual(self.selection_state(root), before)
        self.select_release(root, OLDER)
        self.assertEqual(release.read(marker)['version'], OLDER)
        for path in obsolete:
            self.assertFalse(path.exists(), path)

    def test_stop_signals_during_cleanup_restore_the_selection(self):
        script = """
import os, signal, sys
from pathlib import Path
from unittest.mock import patch
from generators.klayout import set_version

sig = signal.Signals[sys.argv[1]]
signal.signal(sig, signal.default_int_handler if sig == signal.SIGINT else signal.SIG_DFL)
obsolete_tag, target = sys.argv[2:]
obsolete = set_version.ROOT/'build/release-status'/f'{obsolete_tag}.md'
unlink = Path.unlink
def interrupt(path, *args, **kwargs):
    unlink(path, *args, **kwargs)
    if path == obsolete:
        assert not path.exists()
        assert set_version.release.read(set_version.ROOT/'tech/kit.json')['version'] == target
        print('sending', sig.name, flush=True)
        os.kill(os.getpid(), sig)

with patch.object(Path, 'unlink', interrupt):
    set_version._set_version(target)
"""
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=sig.name):
                root = self.checkout()
                self.select_release(root, NEWER)
                archive = root/'build/release-status'
                for suffix in ('.md', '.toml', '.kit-sha256'):
                    (archive/f'{OBSOLETE}{suffix}').write_text(f'obsolete {suffix}')
                entries = set(archive.iterdir())
                before = self.selection_state(root)
                child = subprocess.run([sys.executable, '-B', '-c', script, sig.name, OBSOLETE, OLDER], cwd=root,
                                       capture_output=True, text=True)
                self.assertIn(f'sending {sig.name}', child.stdout)
                self.assertNotEqual(child.returncode, 0)
                self.assertEqual(set(archive.iterdir()), entries)
                self.assertEqual(self.selection_state(root), before)

    def test_stop_signals_at_staging_cleanup_complete_the_switch(self):
        script = """
import fcntl, os, runpy, signal, sys, tempfile
from pathlib import Path
from unittest.mock import patch

sig = signal.Signals[sys.argv[1]]
stderr_pipe, obsolete, target = sys.argv[2:]
signal.signal(sig, signal.default_int_handler if sig == signal.SIGINT else signal.SIG_DFL)
archive = Path('build/release-status').resolve()
cleanup = tempfile.TemporaryDirectory.cleanup
def interrupt(staging):
    path = Path(staging.name)
    if path.parent == archive:
        assert any(path.glob('original-*'))
        assert not (archive/f'{obsolete}.md').exists()
        if stderr_pipe != 'writable':
            reader, writer = os.pipe()
            if stderr_pipe == 'full':
                # Keep the reader open without draining the blocking pipe.
                capacity = fcntl.fcntl(writer, fcntl.F_GETPIPE_SZ)
                filled = os.write(writer, b'x' * capacity)
                assert filled == capacity
            else:
                os.close(reader)
            os.dup2(writer, 2)
            os.close(writer)
            signal.alarm(10)
        print('sending', sig.name, flush=True)
        os.kill(os.getpid(), sig)
    cleanup(staging)
    if path.parent == archive:
        assert sig in signal.sigpending()

def finish(code):
    assert sig not in signal.sigpending()
    os.kill(os.getpid(), sig)
    raise SystemExit(code)

sys.argv[1:] = ['--', target]
with patch.object(tempfile.TemporaryDirectory, 'cleanup', interrupt), patch.object(sys, 'exit', finish):
    runpy.run_module('generators.klayout.set_version', run_name='__main__')
"""
        def checkout():
            root = self.checkout()
            archive = root/'build/release-status'
            archive.mkdir(parents=True)
            for name in (f'{OBSOLETE}.md', f'{OBSOLETE}.toml', f'{OBSOLETE}.kit-sha256', 'notes.md'):
                (archive/name).write_text(name)
            return root

        reference = checkout()
        self.select_release(reference, OLDER)
        expected, _, _ = self.selection_state(reference)
        entries = {p.name for p in (reference/'build/release-status').iterdir()}
        for sig, pipe in ((signal.SIGINT, 'writable'), (signal.SIGTERM, 'writable'),
                          (signal.SIGINT, 'full'), (signal.SIGTERM, 'closed')):
            with self.subTest(signal=sig.name, stderr_pipe=pipe):
                root = checkout()
                child = subprocess.run([sys.executable, '-B', '-c', script, sig.name, pipe, OBSOLETE, OLDER], cwd=root,
                                       capture_output=True, text=True)
                self.assertIn(f'sending {sig.name}', child.stdout)
                self.assertEqual(child.returncode, 0, child.stderr)
                if pipe == 'writable':
                    self.assertEqual(child.stderr.count(f'{sig.name} received after the switch completed'), 2,
                                     child.stderr)
                self.assertEqual({p.name for p in (root/'build/release-status').iterdir()}, entries)
                actual, _, _ = self.selection_state(root)
                self.assertEqual(actual, {root/p.relative_to(reference): data for p, data in expected.items()})

    def test_completed_switch_diagnostic_preserves_inherited_stderr_flags(self):
        script = """
import errno, fcntl, os, signal
from unittest.mock import patch
from generators.klayout.set_version import report_completed_switch

write = os.write
def observe_write(fd, message):
    print(fcntl.fcntl(2, fcntl.F_GETFL))
    return write(fd, message)

# Exercise the fallback even on kernels that support RWF_NOWAIT on pipes.
with patch.object(os, 'pwritev', side_effect=OSError(errno.EOPNOTSUPP, 'unsupported')), \\
     patch.object(os, 'write', observe_write):
    signal.signal(signal.SIGTERM, report_completed_switch)
    os.kill(os.getpid(), signal.SIGTERM)
"""
        for name, open_pair in (('pipe', os.pipe), ('terminal', os.openpty)):
            with self.subTest(stderr=name):
                reader, writer = open_pair()
                try:
                    before = fcntl.fcntl(writer, fcntl.F_GETFL)
                    child = subprocess.run([sys.executable, '-B', '-c', script], stderr=writer,
                                           stdout=subprocess.PIPE, text=True, timeout=10)
                    self.assertEqual(child.returncode, 0)
                    self.assertEqual(fcntl.fcntl(writer, fcntl.F_GETFL), before)
                    self.assertEqual(child.stdout.splitlines(), [str(before)])
                    os.set_blocking(reader, False)
                    self.assertEqual(os.read(reader, 1024).splitlines(),
                                     [b'SIGTERM received after the switch completed'])
                finally:
                    os.close(writer)
                    os.close(reader)

    def test_completed_switch_diagnostic_follows_original_pipe_when_stderr_is_rebound(self):
        script = """
import errno, os, signal, sys
from unittest.mock import patch
from generators.klayout.set_version import report_completed_switch

reopen = os.open
with open(sys.argv[1], 'ab') as replacement:
    def rebind_then_open(path, flags):
        os.dup2(replacement.fileno(), 2)
        return reopen(path, flags)

    with (patch.object(os, 'pwritev', side_effect=OSError(errno.EOPNOTSUPP, 'unsupported')),
          patch.object(os, 'open', rebind_then_open)):
        signal.signal(signal.SIGTERM, report_completed_switch)
        os.kill(os.getpid(), signal.SIGTERM)
    assert os.path.samestat(os.fstat(2), os.fstat(replacement.fileno()))
"""
        with tempfile.TemporaryDirectory() as folder:
            replacement = Path(folder)/'replacement'
            original = b'previous contents\n'
            replacement.write_bytes(original)
            child = subprocess.run([sys.executable, '-B', '-c', script, replacement],
                                   capture_output=True, timeout=10)
            self.assertEqual(child.returncode, 0, child.stderr)
            self.assertEqual((child.stderr, replacement.read_bytes()),
                             (b'SIGTERM received after the switch completed\n', original))

    def test_interrupted_complete_run_keeps_lock_until_detached_worker_exits(self):
        self.check_detached_worker(signal.SIGINT)

    def test_terminated_complete_run_keeps_lock_until_detached_worker_exits(self):
        self.check_detached_worker(signal.SIGTERM)

    def test_guard_refuses_to_start_command_when_it_cannot_adopt_processes(self):
        from generators.klayout import set_version

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with ((root/'lock').open('a') as lock, patch.object(set_version.ctypes, 'CDLL') as library):
            library.return_value.prctl.return_value = -1
            result = set_version.run_under_lock(lock, ['touch', 'started'], cwd=root)
        self.assertEqual(result.returncode, 125)
        self.assertFalse((root/'started').exists())

    def check_detached_worker(self, sig):
        root = self.checkout(writable=('checks/run_all.py', 'checks/drc', 'generators/klayout/pdk.py'))
        self.substitute_kit_build(root)
        cache = Path(os.environ.get('TOOLS_CACHE', release.ROOT/'build/cache')).resolve()
        env = {**os.environ, 'TOOLS_CACHE': str(cache),
               'ZPDK45_RELEASE_TIMINGS': str(release.ROOT/'build/fixture-timings.log')}
        pair = [root/'docs/status.md', root/STATUS_INPUTS]
        before = [path.read_bytes() for path in pair]
        build = root/'build/checks'
        build.mkdir(parents=True)

        # Let the real runner launch DRC, which starts a detached subprocess.
        runner = root/'checks/run_all.py'
        program = runner.read_text()
        entry = program.rindex('\nif __name__')
        runner.write_text(program[:entry] + """
def run_checks(budget):
    return [run_one(name) if name == 'drc' else dict(name=name, status='pass', counts={}, wall_seconds=1)
            for name in CHECKS]
""" + program[entry:])
        (root/'checks/drc/check.py').write_text("""
import json, os, select, signal, subprocess, sys, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tests.hvt_fit_fixture import FixtureHang
from tests.test_release_selection import RELEASE_SECONDS, release_timing, wait_release_marker

out = Path(sys.argv[-1])
if sys.argv[1] == '--out':
    watchdog = Path(f'/proc/{os.getppid()}/stat').read_text().rsplit(')', 1)[1].split()
    runner = watchdog[1]
    child = subprocess.Popen([sys.executable, __file__, 'detached', runner, str(out)],
                             start_new_session=True, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL)
    sys.exit(child.wait())

# Write only after the check and runner have exited. Either parent could
# otherwise account for the lock.
parents = [os.pidfd_open(os.getppid()), os.pidfd_open(int(sys.argv[2]))]
signal.signal(signal.SIGTERM, signal.SIG_IGN)
ready = out.with_suffix('.ready')
pending = ready.with_suffix('.starting')
pending.write_text(str(os.getpid()))
pending.replace(ready)
deadline = time.monotonic() + RELEASE_SECONDS['parents']
for fd, name in zip(parents, ('check', 'runner'), strict=True):
    operation = f'release {name} parent exit'
    with release_timing(operation):
        if not select.select([fd], [], [], max(0, deadline - time.monotonic()))[0]:
            raise FixtureHang(operation, RELEASE_SECONDS['parents'])
    os.close(fd)
row = dict(name='drc', status='pass', counts={'orphan': 1}, tool_versions={}, wall_seconds=1)
out.write_text(json.dumps(row))
out.with_suffix('.written').touch()
wait_release_marker(out.with_suffix('.finish'), RELEASE_SECONDS['finish'])
""")

        command = [sys.executable, '-m', 'generators.klayout.set_version', '--check-and-publish']
        retry = ['make', 'check', f'PYTHON={sys.executable}', 'TOOLS_CACHE=build/no-cache']
        with ((root/'build/interrupt.log').open('w') as log,
              fixture_processes('interrupted complete check') as children):
            # A suite launched by a background shell can inherit SIGINT ignored.
            previous = signal.signal(signal.SIGINT, signal.SIG_DFL)
            try:
                first = subprocess.Popen(command, cwd=root, env=env, start_new_session=True,
                                         stdout=log, stderr=log)
                children.append(first)
            finally:
                signal.signal(signal.SIGINT, previous)
            try:
                ready = build/'drc.ready'
                wait_release_marker(ready, RELEASE_SECONDS['ready'], exited=lambda: first.poll() is not None)
                writer_pid = int(ready.read_text())
                with ExitStack() as opened:
                    writer = os.pidfd_open(writer_pid)
                    opened.callback(os.close, writer)
                    if sig == signal.SIGINT:
                        os.killpg(first.pid, sig)
                    else:
                        # Include the guard and detached writer, each in its own
                        # process group. Open descriptors before delivering signals.
                        pids = command_tree(first.pid)
                        self.assertEqual(len(pids), 6)  # publisher, lock guard, runner, watchdog, DRC, writer
                        self.assertIn(writer_pid, pids)
                        handles = []
                        for pid in pids:
                            fd = os.pidfd_open(pid)
                            handles.append(fd)
                            opened.callback(os.close, fd)
                        for fd in reversed(handles):
                            with suppress(ProcessLookupError):
                                signal.pidfd_send_signal(fd, sig)
                    with release_timing('release interrupted publisher exit'):
                        self.assertNotEqual(first.wait(timeout=RELEASE_SECONDS['publisher exit']), 0)
                    wait_release_marker(build/'drc.written', RELEASE_SECONDS['written'],
                                        exited=lambda: bool(select.select([writer], [], [], 0)[0]))
                self.assertEqual(json.loads((build/'drc.json').read_bytes())['counts'], {'orphan': 1})
                # A missing cache gives a distinct error if this run gets past
                # the checkout lock held for the detached writer.
                busy = release_fixture_command(retry, 'release held checkout lock',
                                               RELEASE_SECONDS['busy'], cwd=root)
                self.assertNotEqual(busy.returncode, 0)
                self.assertIn('A complete check is already running in this checkout', busy.stderr)
                self.assertEqual([path.read_bytes() for path in pair], before)
                self.assertFalse((build/'results.json').exists())
            finally:
                with release_timing('release interrupted publisher cleanup'):
                    (build/'drc.finish').touch()
                    if first.poll() is None:
                        with suppress(ProcessLookupError):
                            os.killpg(first.pid, signal.SIGKILL)
                        first.wait(timeout=RELEASE_SECONDS['cleanup'])

            with release_timing('release checkout lock retry interval'):
                deadline = time.monotonic() + RELEASE_SECONDS['lock release']
                while True:
                    released = release_fixture_command(retry, 'release checkout lock retry',
                                                       RELEASE_SECONDS['lock release'],
                                                       deadline=deadline, cwd=root)
                    if 'already running' not in released.stderr:
                        break
                    time.sleep(min(0.02, max(0, deadline - time.monotonic())))
            self.assertIn('Missing pinned archive', released.stderr)
            self.assertEqual([path.read_bytes() for path in pair], before)

    def test_each_release_marker_wait_names_a_hang_and_early_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ('ready', 'written', 'finish'):
                path = root/f'drc.{name}'
                with self.subTest(marker=name):
                    with self.assertRaisesRegex(FixtureHang, rf'release marker drc\.{name} hung'):
                        with fixture_processes(name) as children:
                            child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
                            children.append(child)
                            with patch.dict(RELEASE_SECONDS, {name: 0.05}):
                                wait_release_marker(path, RELEASE_SECONDS[name],
                                                    exited=lambda: child.poll() is not None)
                    self.assertEqual(child.returncode, -signal.SIGKILL)
                    with self.assertRaisesRegex(RuntimeError, rf'drc\.{name}: process exited'):
                        wait_release_marker(path, 1, exited=lambda: child.poll() is not None)

    def test_publication_retry_passes_only_the_remaining_allowance(self):
        for seconds in (0.2, 0):
            with self.subTest(seconds=seconds), self.assertRaisesRegex(FixtureHang, 'lock retry hung') as caught:
                release_fixture_command([sys.executable, '-c', 'import time; time.sleep(60)'],
                                        'lock retry', RELEASE_SECONDS['lock release'],
                                        deadline=time.monotonic() + seconds)
            if seconds:
                self.assertIsInstance(caught.exception.__cause__, subprocess.TimeoutExpired)
                self.assertLessEqual(caught.exception.__cause__.timeout, seconds)
            else:
                self.assertIsNone(caught.exception.__cause__)


class ReleaseRoundTripCommandTests(_ReleaseCommandBase, unittest.TestCase):
    def test_complete_saved_passes_survive_a_fresh_build_and_release_round_trip(self):
        from checks.run_all import CHECKS, render
        from generators.klayout.set_version import bind_inputs, select_rows

        root = self.scratch()
        self.enterContext(patch.dict(os.environ, {'TOOLS_CACHE': str(root/'empty-cache')}))
        source = self.checkout(root, writable=('.gitignore', 'checks', SOURCE))
        with (source/'.gitignore').open('a') as ignore:
            ignore.write('\nlocal-notes/\n')

        self.seed_install(source)
        self.measure(source, dict.fromkeys(CHECKS, 1), publish=True)
        path = source/'build/checks/results.json'
        saved = json.loads(path.read_bytes())['input_digests']
        (source/'local-notes').mkdir()
        (source/'local-notes/note').write_text('local file')
        fresh = copy_checkout(source, root/'fresh', copy_function=shutil.copy)
        status = fresh/'docs/status.md'
        measured = status.read_bytes()
        published = fresh/STATUS_INPUTS
        original_publication = published.read_bytes()
        self.assertFalse((fresh/'build').exists())
        self.assertFalse((fresh/'local-notes').exists())
        self.assertEqual(saved.keys(), CHECKS.keys())
        self.assertEqual(input_digests(fresh, CHECKS),
                         {name: digest for name, digest in saved.items() if not digest.startswith('kit:')})

        self.make_release(fresh, 'pdk')
        self.assertEqual(input_digests(fresh, CHECKS), saved)
        version = release.read(fresh/'tech/kit.json')['version']
        self.assertEqual(version, DEVELOPMENT)
        other, = (tag for tag in SELECTABLE if tag != version)
        self.select_release(fresh, other)
        self.select_release(fresh, version)
        self.assertEqual(input_digests(fresh, CHECKS), saved)
        self.assertEqual(status.read_bytes(), measured)
        self.assertEqual(published.read_bytes(), original_publication)
        self.assertFalse((fresh/'build/checks/results.json').exists())

        def reset_archive():
            for path in (fresh/'build/release-status').iterdir():
                if path.suffix in ('.md', '.toml'):
                    path.unlink()
            status.write_bytes(measured)
            published.write_bytes(original_publication)

        def assert_pending(names):
            for name in names:
                self.assertIn(f'| {CHECKS[name]} | not run |'.encode(), status.read_bytes())

        reset_archive()
        fixture = fresh/'checks/drc/fixtures.py'
        original_fixture = fixture.read_bytes()
        fixture.write_bytes(original_fixture + b'\n# Changed before the first switch.\n')
        self.select_release(fresh, other)
        archive = fresh/'build/release-status'/f'{version}.toml'
        self.assertEqual(tomllib.loads(archive.read_text())['input_digests'], bind_inputs(measured, saved))
        self.select_release(fresh, version)
        assert_pending(('drc',))
        self.assertIn(f'| {CHECKS["models/grid"]} | pass |'.encode(), status.read_bytes())
        fixture.write_bytes(original_fixture)

        reset_archive()
        edited = measured.replace(f'| {CHECKS["sram/timing"]} | pass | 1.0 |'.encode(),
                                  f'| {CHECKS["sram/timing"]} | pass | 999.0 |'.encode())
        self.assertNotEqual(edited, measured)
        status.write_bytes(edited)
        published.write_bytes(original_publication.replace(
            sha256(measured).hexdigest().encode(), sha256(edited).hexdigest().encode()))
        self.select_release(fresh, other)
        self.select_release(fresh, version)
        assert_pending(SRAM_TIMING_CHECKS)
        self.assertNotIn(b' | pass | ', status.read_bytes())

        reset_archive()
        published.write_bytes(original_publication.replace(
            b'[input_digests]\n', b'[input_digests]\nprobe = bool(1)\n'))
        self.select_release(fresh, version)
        assert_pending(SRAM_TIMING_CHECKS)

        # A stale but otherwise valid copy cannot repair damaged evidence.
        for evidence in (published, archive):
            for damage in ('comment', 'report hash', 'row binding'):
                with self.subTest(companion=evidence.name, damage=damage):
                    reset_archive()
                    self.select_release(fresh, other)
                    self.assertEqual(evidence.read_bytes(), original_publication)
                    if damage == 'comment':
                        evidence.write_bytes(original_publication + b'# unexpected comment\n')
                    elif damage == 'report hash':
                        evidence.write_bytes(original_publication.replace(
                            sha256(measured).hexdigest().encode(), b'0' * 64, 1))
                    else:
                        binding = tomllib.loads(evidence.read_text())['input_digests']['drc']
                        evidence.write_bytes(original_publication.replace(binding.encode(), b'0' * 64, 1))
                    self.select_release(fresh, version)
                    self.assertNotIn(b' | pass | ', status.read_bytes())

        reset_archive()
        code = fresh/'checks/status_inputs.py'
        original_code = code.read_bytes()
        code.write_bytes(original_code.replace(b'STATUS_OUTPUTS =', b'probe = True\nSTATUS_OUTPUTS =', 1))
        self.select_release(fresh, other)
        self.select_release(fresh, version)
        assert_pending(SRAM_TIMING_CHECKS)
        code.write_bytes(original_code)

        reset_archive()
        # A later read would see pristine bytes. Both SRAM rows must use the
        # first read, which also feeds the full suite's source digest.
        changing_view = """
import sys
from pathlib import Path
from unittest.mock import patch
from checks.sram.timing.inputs import SOURCE
from generators.klayout.set_version import ROOT, _set_version

view = ROOT / SOURCE / 'zpdk45_sram__tt_1p00V_27C__min.lib'
read = Path.read_bytes
original = read(view)
reads = []

def changing_bytes(path):
    if path == view:
        reads.append(path)
        return original + b'\\nDamaged Liberty view.\\n' if len(reads) == 1 else original
    return read(path)

with patch.object(Path, 'read_bytes', changing_bytes):
    _set_version(sys.argv[1])
assert len(reads) == 1, reads
"""
        self.run_checkout_python(fresh, '-c', changing_view, version)
        assert_pending(SRAM_TIMING_CHECKS | {'full-tests'})
        reset_archive()

        controls = {
            'drc': 'checks/drc/fixtures.py',
            'models/grid': 'checks/models/grid/expected.json',
            'models': 'checks/models/tt_targets.expected.json',
            'models/noise': 'docs/mos-noise.md',
            'models/thkox': 'checks/models/thkox/criteria.py',
            'sram/assembled': 'checks/sram/assembled/reference.cdl',
            'techlef': 'build/pdk/libs.tech/lef/zpdk45.tech.lef',
            'full-tests': 'README.md',
            'sram/timing': f'{SOURCE}/record.json',
            'sram/timing/samples': f'{SOURCE}/zpdk45_sram__tt_1p00V_27C__min.lib',
        }
        for name, relative in controls.items():
            if name not in CHECKS:
                continue
            with self.subTest(check=name, input=relative):
                path = fresh/relative
                original = path.read_bytes()
                try:
                    path.write_bytes(b'changed input\n' + original)
                    current = input_digests(fresh, CHECKS)
                    filtered, pending = select_rows(measured, saved, current, CHECKS, render)
                    self.assertTrue(pending)
                    changed_names = SRAM_TIMING_CHECKS if name in SRAM_TIMING_CHECKS else (name,)
                    for changed in changed_names:
                        self.assertIn(f'| {CHECKS[changed]} | not run |'.encode(), filtered)
                finally:
                    path.write_bytes(original)
