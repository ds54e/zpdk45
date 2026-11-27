# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Probe release ownership in independent checkouts, declarations and streams."""
import gzip
from hashlib import sha256
from io import BytesIO
import json
import os
import py_compile
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import unittest
from unittest.mock import call, patch

from checks.kit.inventory.check import scan_contents
from checks.sram.timing.inputs import INSTALLED, SOURCE
from checks.status_inputs import (
    GIT_ATTRIBUTES, SRAM_TIMING_CHECKS, STATUS_INPUTS, input_digests, install_receipt, record_install, selected_install,
)
from docs.guide import generate_reference
from generators.klayout import lvs, pdk, release
from generators.symbols import generate as symbols
from models.fit import limits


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


def checkout_files(source):
    source = source.resolve()
    metadata = source/'.git'
    if metadata.is_symlink():
        raise ValueError('Unexpected symlink at checkout metadata')
    if metadata.is_file():
        # An exported worktree can retain a pointer to unavailable metadata.
        pointer = metadata.read_text(encoding='utf-8').strip()
        metadata = source/pointer.removeprefix('gitdir: ')
    if metadata.is_dir() and shutil.which('git'):
        env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        index = subprocess.check_output(['git', 'ls-files', '--cached', '-z'], cwd=source, env=env)
        yield from (Path(os.fsdecode(name)) for name in index.split(b'\0') if name)
        return

    # The repository's ignore rules are basename globs, with a trailing slash
    # for directory-only matches. Prune directories before visiting children.
    ignore = source/'.gitignore'
    if not ignore.resolve().is_relative_to(source.resolve()):
        raise ValueError('Link leaves checkout: .gitignore')
    patterns = [line for line in ignore.read_text(encoding='utf-8').splitlines()
                if line and not line.startswith('#')]
    cache = source/os.environ.get('TOOLS_CACHE', 'build/cache')
    cache_directory = cache.resolve()
    # Path.walk lists symlinks to directories in files when links are not
    # followed, so copy_checkout checks and copies the link itself.
    for directory, dirs, files in source.walk(follow_symlinks=False):
        dirs[:] = [name for name in dirs if name not in ('.git', 'build', '__pycache__')
                   and directory/name != cache_directory
                   and not any(Path(name).match(rule.rstrip('/')) for rule in patterns)]
        for name in files:
            path = directory/name
            if (name == '.git' or path == cache or name.endswith('.pyc')
                    or any(Path(name).match(rule) for rule in patterns if not rule.endswith('/'))):
                continue
            yield path.relative_to(source)


def copy_checkout(source, destination, *, copy_function=shutil.copy2):
    root = source.resolve()
    for name in checkout_files(source):
        path = source/name
        target = destination/name
        if not path.resolve().is_relative_to(root):
            raise ValueError(f'Link leaves checkout: {name}')
        if path.is_symlink() and not (target.parent/path.readlink()).resolve().is_relative_to(destination.resolve()):
            raise ValueError(f'Link leaves checkout: {name}')
        target.parent.mkdir(parents=True, exist_ok=True)
        copy_function(path, target, follow_symlinks=False)
    return destination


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


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ('tech', 'devices'):
            shutil.copytree(release.ROOT/name, self.root/name)
        self.change('tech/kit.json', lambda doc: doc.update(version='1.1'))

    def change(self, name, edit):
        path = self.root/name
        doc = json.loads(path.read_bytes())
        edit(doc)
        path.write_text(json.dumps(doc))

    def projection(self):
        return release.Projection(self.root/'tech')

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
                    _, faults = scan_contents(self.root, (1, 1))
                    self.assertTrue(any('unowned' in fault and 'release' in fault for fault in faults), faults)
                    (self.root/name).write_bytes(original)

    def test_unmarked_and_unknown_devices_are_refused_at_install_and_inspection(self):
        file = self.root/'devices/foreign.json'
        for fields in ({}, {'release': 'unknown'}):
            with self.subTest(fields=fields):
                file.write_text(json.dumps(dict(name='foreign', **fields)))
                with self.assertRaisesRegex(ValueError, 'devices/foreign.json.*release'):
                    pdk.install_inputs(self.root/'out', self.projection())
                _, faults = scan_contents(self.root, (1, 1))
                self.assertTrue(any(f.startswith('devices/foreign.json:') and 'release' in f for f in faults))
        file.write_text('{"name":"foreign","release":"1.1"}')
        pdk.install_inputs(self.root/'out', self.projection())
        self.assertEqual((self.root/'out/devices/foreign.json').read_bytes(), file.read_bytes())

    def test_loaded_range_inherits_oxide_ownership_and_is_never_a_device(self):
        kit = self.root/'kit'
        names = {'nfet_thkox', 'pfet_thkox'}
        pdk.install_inputs(kit, self.projection())
        self.assertFalse((kit/LOADED_RANGE).exists())
        self.assertTrue(names.isdisjoint(symbols.all_contracts(self.root)))
        (kit/LOADED_RANGE).parent.mkdir()
        shutil.copyfile(self.root/LOADED_RANGE, kit/LOADED_RANGE)
        _, faults = scan_contents(kit, (1, 1))
        self.assertIn(f'{LOADED_RANGE}: range declaration belongs to a later release', faults)

        self.change('tech/kit.json', lambda doc: doc.update(version='1.2'))
        pdk.install_inputs(kit, self.projection())
        self.assertEqual((kit/LOADED_RANGE).read_bytes(), (self.root/LOADED_RANGE).read_bytes())
        contracts = symbols.all_contracts(self.root)
        self.assertEqual({name for name in contracts if name.endswith('_thkox')}, names)
        self.assertNotIn('loaded_range', contracts)
        _, faults = scan_contents(kit, (1, 2))
        self.assertFalse(faults, faults)

    def test_loaded_range_does_not_appear_in_non_mos_devices(self):
        self.change('tech/kit.json', lambda doc: doc.update(version='1.2'))
        # Omitting a later contract makes the installer write the explicit list.
        (self.root/'devices/future_device.json').write_text(
            json.dumps(dict(name='future_device', release='1.3')))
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
        _, faults = scan_contents(kit, (1, 2))
        self.assertFalse(faults, faults)

        names.append(Path(LOADED_RANGE).stem)
        marker.write_text(json.dumps(document))
        _, faults = scan_contents(kit, (1, 2))
        self.assertEqual(faults, ['tech/kit.json: non-MOS device list differs from installed declarations'])

    def test_invalid_declarations_are_refused_by_path(self):
        self.change('tech/kit.json', lambda doc: doc.update(version='1.2'))
        range_document = release.read(self.root/LOADED_RANGE)
        for path, invalid, reason in (
                ('devices/unmarked.json', range_document, 'missing or unrecognized release'),
                (LOADED_RANGE, dict(range_document, release='unknown'), 'unrecognized release'),
                (LOADED_RANGE, dict(mode=range_document['mode'], devices=[]), 'not a range declaration'),
                (LOADED_RANGE, dict(range_document, name='loaded_range'), 'matches both a device and a range declaration'),
                ('devices/hvt/nfet_hvt.json', dict(name='pfet_hvt', release='1.2'), 'differs from its filename')):
            with self.subTest(path=path, reason=reason):
                file = self.root/path
                original = file.read_bytes() if file.exists() else None
                file.write_text(json.dumps(invalid))
                try:
                    with self.assertRaisesRegex(ValueError, f'{path}.*{reason}'):
                        pdk.install_inputs(self.root/'kit', self.projection())
                    with self.assertRaisesRegex(ValueError, f'{path}.*{reason}'):
                        symbols.all_contracts(self.root)
                    _, faults = scan_contents(self.root, (1, 2))
                    self.assertTrue(any(fault.startswith(path + ':') and reason in fault
                                        for fault in faults), faults)
                finally:
                    if original is None:
                        file.unlink()
                    else:
                        file.write_bytes(original)

    def test_truncated_range_declaration_is_refused_by_path(self):
        self.change('tech/kit.json', lambda doc: doc.update(version='1.2'))
        (self.root/LOADED_RANGE).write_text('{"mode":')
        for reader, read in (
                ('installer', lambda: pdk.install_inputs(self.root/'kit', self.projection())),
                ('symbols', lambda: symbols.all_contracts(self.root))):
            with self.subTest(reader=reader), self.assertRaisesRegex(
                    ValueError, f'{LOADED_RANGE}: invalid JSON.*Expecting value'):
                read()

    def link_rendering_inputs(self):
        for name in ('checks', 'models', 'generators', 'examples', 'liberty', 'sources', 'docs', 'env', 'NOTICE'):
            (self.root/name).symlink_to(release.ROOT/name)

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
        for kit, layout_release, loaded_release in (
                ('1.2', '1.2', '1.2'), ('1.2', '1.2', '1.3'),
                ('1.2', '1.3', '1.2'), ('1.2', None, '1.2'), ('1.2', None, None),
                ('1.1', '1.2', '1.2'), ('1.1', None, None)):
            with self.subTest(kit=kit, layout=layout_release, loaded=loaded_release):
                self.change('tech/kit.json', lambda doc: doc.update(version=kit))
                option.unlink(missing_ok=True)
                if layout_release is not None:
                    option.write_text(json.dumps(dict(LAYOUT_FIXTURE, release=layout_release)))
                loaded_range.unlink(missing_ok=True)
                if loaded_release is not None:
                    loaded_range.write_bytes(loaded_bytes)
                    self.change(LOADED_RANGE, lambda doc: doc.update(release=loaded_release))
                pages = self.thkox_pages()
                layout = kit == '1.2' and layout_release == kit
                loaded = kit == '1.2' and loaded_release == kit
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
                    if kit == '1.2':
                        self.assertIn('B lands on the tap’s `metal1`.' if layout
                                      else 'body tap. B lands on the tap’s metal1. The default layout straps S to B.',
                                      page)

                device_page = pages[1]
                for device, well in devices.items():
                    if kit == '1.1':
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
                if kit == '1.2' and loaded and not layout:
                    if deferred is None:
                        deferred = pages
                    else:
                        self.assertEqual(pages, deferred)
                if kit == '1.1':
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
        self.link_rendering_inputs()
        old = self.thkox_pages()
        self.assertIn('and which cannot be used with it.', old[0])
        self.change('tech/kit.json', lambda doc: doc.update(version='1.2'))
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
            self.change(f'devices/{name}.json', lambda doc: doc.update(release='1.2'))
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
                _, faults = scan_contents(kit, (1, 1))
                self.assertTrue(any(policy in fault and 'release' in fault for fault in faults), faults)

    def test_lvs_refuses_retained_list_that_disagrees_with_installed_devices(self):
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
        for name in ('checks', 'models', 'generators', 'examples', 'liberty', 'sources', 'docs', 'env', 'NOTICE'):
            (self.root/name).symlink_to(release.ROOT/name)
        self.change('tech/layers.json', lambda doc: next(
            row for row in doc['layers'] if row['name'] == 'inductor').update(release='1.1'))
        self.change('tech/thkox.json', lambda doc: doc.update(release='1.3'))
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
        self.assertIn('thick-oxide transistors (release 1.3)', sentence)
        self.assertIn('The square spiral is a nominal', page)

    def test_compressed_gds_names_the_excluded_layer(self):
        kit = self.root/'kit'
        projection = self.projection()
        pdk.install_inputs(kit, projection)
        number, = [n for n, name in projection.excluded_gds.items() if name == 'inductor']
        layout = kit/'winding.gds.gz'
        data = struct.pack('>HBBH', 6, 13, 2, number)
        layout.write_bytes(gzip.compress(data[:2]) + gzip.compress(data[2:]))
        _, faults = scan_contents(kit, (1, 1))
        self.assertIn(f'winding.gds.gz: inductor (GDS layer {number})', faults)


class ReleaseCommandTests(unittest.TestCase):
    def run_checkout_python(self, checkout, *args):
        result = subprocess.run([sys.executable, '-B', *args], cwd=checkout,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def record_exit(self, checkout, code):
        path = checkout/'build/checks/results.json'
        record = json.loads(path.read_bytes())
        record['exit_code'] = code
        path.write_text(json.dumps(record))

    def measure(self, checkout, passing, *, publish):
        # Exercise the runner and retain its actual exit, with deterministic rows.
        script = """
import json, sys
from unittest.mock import patch
from checks import run_all as runner
passing = json.loads(sys.argv[1])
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
            self.record_exit(checkout, result.returncode)
        return (checkout/'docs/status.md').read_bytes()

    def test_committed_companion_names_the_exact_page(self):
        record = tomllib.loads((release.ROOT/STATUS_INPUTS).read_text())
        self.assertEqual(record['status_sha256'], sha256((release.ROOT/'docs/status.md').read_bytes()).hexdigest())

    def test_full_tests_digest_tracks_the_public_export(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        kit = root/'build/pdk'
        kit.mkdir(parents=True)
        marker = b'{"version":"1.2"}'
        record_install(root, kit, '1.2')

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
        (root/'tech/kit.json').write_text('{"version":"1.2"}')
        results = root/'build/checks/results.json'
        results.parent.mkdir(parents=True)
        status = root/'docs/status.md'
        status.parent.mkdir()
        companion = root/STATUS_INPUTS
        companion.write_bytes(b'previous publication')
        rows = [dict(name=name, status='pass', counts={}, wall_seconds=1) for name in runner.CHECKS]
        inputs = dict.fromkeys(runner.CHECKS, 'a' * 64)
        seconds = 1801
        table = runner.render(rows, seconds, 2).encode()
        status.write_bytes(table)
        record = dict(results=rows, wall_seconds=seconds, process_budget=2, budget_seconds=1800,
                      over_budget=True, exit_code=0, input_digests=inputs,
                      status_sha256=sha256(table).hexdigest())
        failed = [dict(row, status='fail') if row['name'] == 'drc' else row for row in rows]
        drc = next(row for row in failed if row['name'] == 'drc')
        probes = (
            dict(results=[drc], exit_code=1), dict(results=failed, exit_code=1),
            dict(results=rows[:-1] + rows[:1]), dict(input_digests={'drc': inputs['drc']}),
            dict(input_digests=dict(inputs, drc='bad digest')), dict(exit_code=1),
        )
        for changes in probes:
            with self.subTest(fields=list(changes)):
                results.write_text(json.dumps(dict(record, **changes)))
                with self.assertRaises(ValueError):
                    set_version.publish_status()
                self.assertEqual(companion.read_bytes(), b'previous publication')

        without_exit = dict(record)
        del without_exit['exit_code']
        results.write_text(json.dumps(without_exit))
        with self.assertRaises(ValueError):
            set_version.publish_status()
        self.assertEqual(companion.read_bytes(), b'previous publication')

        failed_table = runner.render(failed, seconds, 2).encode()
        status.write_bytes(failed_table)
        record.update(results=failed, status_sha256=sha256(failed_table).hexdigest(), exit_code=0)
        results.write_text(json.dumps(record))
        with self.assertRaises(ValueError):
            set_version.publish_status()
        record['exit_code'] = 1
        results.write_text(json.dumps(record))
        archive = root/'build/release-status/1.2.md'
        archive.parent.mkdir(parents=True, exist_ok=True)
        archive.write_bytes(b'previous report')
        archive.with_suffix('.toml').write_bytes(b'previous publication')
        archive.chmod(0o444)
        files = (archive, archive.with_suffix('.toml'), status, companion)

        def snapshot():
            return {path: (path.read_bytes(), path.stat().st_mode) for path in files}

        before = snapshot()
        replace = Path.replace
        expected_companion = set_version.publication_text(
            record['status_sha256'], set_version.bind_inputs(failed_table, inputs)).encode()

        def interrupt_publication(path, target):
            if target == companion:
                self.assertEqual(archive.read_bytes(), failed_table)
                self.assertEqual(archive.with_suffix('.toml').read_bytes(), expected_companion)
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
        set_version.publish_status()
        self.assertEqual(archive.read_bytes(), failed_table)
        self.assertEqual(archive.with_suffix('.toml').read_bytes(), companion.read_bytes())
        publication = set_version.read_companion(companion)
        bound = set_version.matching_inputs(publication, failed_table, runner.CHECKS)
        self.assertEqual(bound, set_version.bind_inputs(failed_table, inputs))
        self.assertIsNone(set_version.matching_inputs(publication, table, runner.CHECKS))
        promoted, _ = set_version.select_rows(table, bound, set_version.bind_inputs(table, inputs),
                                               runner.CHECKS, runner.render)
        self.assertIn(f'| {runner.CHECKS["drc"]} | not run |'.encode(), promoted)

    def test_switch_failure_restores_originals_and_removes_new_archive_files(self):
        from generators.klayout import set_version

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(set_version, 'ROOT', root))
        marker = root/'tech/kit.json'
        marker.parent.mkdir()
        marker.write_bytes(b'{"version":"1.2"}')
        marker.chmod(0o440)
        status = root/'docs/status.md'
        status.parent.mkdir()
        status.write_bytes(b'current report')
        archive = root/'build/release-status/1.2.md'
        archive.parent.mkdir(parents=True)
        archive.write_bytes(b'older report')
        archive.chmod(0o444)
        companion = archive.with_suffix('.toml')
        files = (marker, status, archive)
        before = {path: (path.read_bytes(), path.stat().st_mode) for path in files}

        def interrupt_switch():
            self.assertEqual(archive.read_bytes(), status.read_bytes())
            self.assertEqual(companion.read_bytes(), b'')
            self.assertEqual(json.loads(marker.read_bytes())['version'], '1.1')
            raise OSError('switch interrupted')

        with (patch.object(set_version, 'generated_pages', interrupt_switch),
              self.assertRaisesRegex(OSError, 'switch interrupted')):
            set_version._set_version('1.1')
        for path in files:
            self.assertEqual((path.read_bytes(), path.stat().st_mode), before[path])
        self.assertFalse(companion.exists())

    def test_companions_require_canonical_complete_contents(self):
        from checks.run_all import CHECKS
        from generators.klayout.set_version import matching_inputs, publication_text, read_companion

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        table = b'published bytes'
        bindings = dict.fromkeys(CHECKS, 'b' * 64)
        canonical = publication_text(sha256(table).hexdigest(), bindings).encode()
        for path in (root/STATUS_INPUTS, root/'build/release-status/1.2.toml'):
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
        marker = b'{"version":"1.2"}'
        record_install(root, kit, '1.2')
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
        record_install(root, kit, '1.2')
        marker = b'{"version":"1.2"}'
        receipt = install_receipt(root, '1.2')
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
        source = Path(self.enterContext(tempfile.TemporaryDirectory()))/'checkout'
        copy_checkout(release.ROOT, source)
        self.enterContext(patch.dict(os.environ, {'TOOLS_CACHE': str(source/'build/empty-cache')}))
        def make(*args):
            subprocess.run(['make', *args, f'PYTHON={sys.executable}'], cwd=source,
                           check=True, capture_output=True)

        make('kit-version', 'VERSION=1.2')
        make('pdk')
        # A complete published table in a checkout without local check results.
        from checks.run_all import CHECKS
        published = self.measure(source, {name: 1 for name in CHECKS if name not in SRAM_TIMING_CHECKS},
                                 publish=True)
        (source/'build/checks/results.json').unlink()
        status = source/'docs/status.md'
        records = source/'build/release-status'
        lef = source/'build/pdk/libs.tech/lef/zpdk45.tech.lef'
        receipt = records/'1.2.kit-sha256'
        for fault in ('intact', 'removed LEF', 'changed LEF', 'missing receipt', 'unreadable LEF'):
            with self.subTest(fault=fault):
                for suffix in ('.md', '.toml'):
                    (records/f'1.2{suffix}').unlink(missing_ok=True)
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
                    make('kit-version', 'VERSION=1.2')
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
        marker = b'{"version":"1.2"}'
        record_install(root, kit, '1.2')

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
                    record_install(root, kit, '1.2')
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
                record_install(root, kit, '1.2')

    def test_unmeasured_sram_rows_cannot_reuse_another_status_pages_digests(self):
        from checks.run_all import ALL_CHECKS

        source = Path(self.enterContext(tempfile.TemporaryDirectory()))/'checkout'
        copy_checkout(release.ROOT, source)

        def select(version):
            subprocess.run(['make', 'kit-version', f'VERSION={version}', f'PYTHON={sys.executable}'],
                           cwd=source, capture_output=True, text=True, check=True)

        status = source/'docs/status.md'
        kit = source/'build/pdk'
        shutil.copytree(source/SOURCE, kit/INSTALLED)
        (kit/'tech').mkdir()
        archive = source/'build/release-status'
        titles = [ALL_CHECKS[name] for name in sorted(SRAM_TIMING_CHECKS)]

        for version in ('1.1', '1.2'):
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
        for version in ('1.1', '1.2'):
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
        source = Path(self.enterContext(tempfile.TemporaryDirectory()))/'checkout'
        copy_checkout(release.ROOT, source)

        def make(*args):
            subprocess.run(['make', *args, f'PYTHON={sys.executable}'],
                           cwd=source, capture_output=True, text=True, check=True)

        def select(version):
            make('kit-version', f'VERSION={version}')

        status = source/'docs/status.md'
        select('1.1')
        make('pdk')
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
            self.record_exit(source, result.returncode)

        publish_results()
        measured = status.read_bytes()
        select('1.2')
        select('1.1')
        self.assertEqual(status.read_bytes(), measured)
        select('1.2')
        make('pdk')
        select('1.1')
        self.assertIn('devices for the kit version | not run | — |', status.read_text())
        self.assertIn('WELL.1 control', status.read_text())
        make('pdk')
        publish_results()
        installed = source/'build/pdk/devices/nfet_core.json'
        installed.unlink()
        select('1.1')
        self.assertIn('devices for the kit version | not run | — |', status.read_text())
        self.assertIn('WELL.1 control', status.read_text())
        self.assertIn(' | pass | 3.0 | measurements: 1200 |', status.read_text())
        make('pdk')
        # A change after measurement and before departure must not be signed
        # with the new inputs, even if every generated reference page is identical.
        publish_results()
        fixture = source/'checks/drc/fixtures.py'
        fixture.write_text(fixture.read_text() + '\n# Changed DRC fixture input.\n')
        select('1.2')
        select('1.1')
        self.assertNotIn('WELL.1 control', status.read_text())
        self.assertIn(' | pass | 3.0 | measurements: 1200 |', status.read_text())
        publish_results()
        rules = source/'tech/rules.json'
        doc = json.loads(rules.read_bytes())
        well = next(row for row in doc['rules'] if row['id'] == 'WELL.1')
        well['applies_from'] = 'v1.2'
        rules.write_text(json.dumps(doc))
        select('1.1')
        self.assertNotIn('WELL.1 control', status.read_text())
        self.assertIn('marker locations and metal density | not run | — |', status.read_text())
        self.assertIn(' | pass | 3.0 | measurements: 1200 |', status.read_text())
        self.assertNotIn('Total wall time', status.read_text())
        select('1.2')
        select('1.1')
        self.assertNotIn('WELL.1 control', status.read_text())
        self.assertIn(' | pass | 3.0 | measurements: 1200 |', status.read_text())
        select('1.2')
        metadata = source/'build/release-status/1.1.toml'
        metadata.write_text(''.join(line for line in metadata.read_text().splitlines(keepends=True)
                                    if not line.startswith('"models/grid"')))
        select('1.1')
        self.assertNotIn(' | pass | 3.0 | measurements: 1200 |', status.read_text())

    def make_release(self, checkout, *args):
        subprocess.run(['make', *args, f'PYTHON={sys.executable}'], cwd=checkout,
                       capture_output=True, check=True)

    def test_republication_of_identical_report_refreshes_archived_bindings(self):
        root = copy_checkout(release.ROOT, Path(self.enterContext(tempfile.TemporaryDirectory())))
        active = release.read(root/'tech/kit.json')['version']
        other = '1.2' if active == '1.1' else '1.1'
        self.make_release(root, 'pdk')
        passes = {'drc': 1, 'models/grid': 2}
        measured = self.measure(root, passes, publish=True)
        self.make_release(root, 'kit-version', f'VERSION={other}')
        self.make_release(root, 'kit-version', f'VERSION={active}')
        status = root/'docs/status.md'
        self.assertEqual(status.read_bytes(), measured)
        archive = root/f'build/release-status/{active}.toml'
        first = tomllib.loads(archive.read_text())['input_digests']

        fixture = root/'checks/drc/fixtures.py'
        fixture.write_bytes(fixture.read_bytes() + b'\n# Revised DRC fixture.\n')
        self.assertEqual(self.measure(root, passes, publish=True), measured)
        published = root/STATUS_INPUTS
        second = tomllib.loads(published.read_text())['input_digests']
        self.assertNotEqual(first['drc'], second['drc'])
        self.assertEqual(first['models/grid'], second['models/grid'])
        self.make_release(root, 'kit-version', f'VERSION={other}')
        self.make_release(root, 'kit-version', f'VERSION={active}')
        self.assertEqual(status.read_bytes(), measured)
        self.assertEqual(archive.read_bytes(), published.read_bytes())

    def test_older_report_with_one_shared_binding_restores_measured_rows(self):
        from generators.klayout.set_version import publication_text

        root = copy_checkout(release.ROOT, Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.make_release(root, 'kit-version', 'VERSION=1.1')
        self.make_release(root, 'pdk')
        measured = self.measure(root, {'drc': 1, 'models/grid': 2}, publish=True)
        self.make_release(root, 'kit-version', 'VERSION=1.2')
        self.make_release(root, 'pdk')
        self.measure(root, {'models/grid': 2}, publish=True)
        tracked = tomllib.loads((root/STATUS_INPUTS).read_text())
        archive = root/'build/release-status/1.1.toml'
        older = tomllib.loads(archive.read_text())
        self.assertNotEqual(older['status_sha256'], tracked['status_sha256'])
        # Bindings include the report hash. Inject an overlap on a pending
        # row, leaving both of the older report's measured rows intact.
        older['input_digests']['models'] = tracked['input_digests']['models']
        archive.write_text(publication_text(older['status_sha256'], older['input_digests']))
        self.make_release(root, 'kit-version', 'VERSION=1.1')
        self.assertEqual((root/'docs/status.md').read_bytes(), measured)

    def test_pages_and_installed_caches_across_version_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder)/'source'
            copy_checkout(release.ROOT, source)
            (source/'review').mkdir()
            (source/'review/note').write_text('local review\n')
            from checks.models.noise.verify_source import CACHED_ARCHIVE
            supplied_cache = Path(os.environ.get('TOOLS_CACHE', release.ROOT/'build/cache')).resolve()
            self.enterContext(patch.dict(os.environ, {'TOOLS_CACHE': str(source/'build/empty-cache')}))
            self.assertFalse((source/'build').exists())

            def make(*args):
                result = subprocess.run(['make', *args, f'PYTHON={sys.executable}'], cwd=source,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return result.stdout

            status = source/'docs/status.md'
            if release.kit_version(source/'tech') != (1, 2):
                make('kit-version', 'VERSION=1.2')
                shutil.rmtree(source/'build')
            pages = [source/'docs/limits.md', status, *(source/'docs/guide/reference').glob('*.md')]
            originals = {p: p.read_bytes() for p in pages}
            self.assertTrue((supplied_cache/CACHED_ARCHIVE).is_file(),
                            f'Missing pinned archive {CACHED_ARCHIVE}. Supply it in TOOLS_CACHE.')
            cached = copy_checkout(release.ROOT, Path(folder)/'cached')
            self.assertFalse((cached/'build').exists())
            with patch.dict(os.environ, {'TOOLS_CACHE': str(supplied_cache)}):
                subprocess.run(['make', 'pdk', f'PYTHON={sys.executable}'], cwd=cached,
                               check=True, capture_output=True)
                for args in (('kit-version', 'VERSION=1.1'), ('kit-version', 'VERSION=1.2')):
                    subprocess.run(['make', *args, f'PYTHON={sys.executable}'], cwd=cached,
                                   check=True, capture_output=True)
                self.assertEqual((cached/'docs/status.md').read_bytes(), originals[status])
            make('pdk')
            kit = source/'build/pdk'
            pristine = shutil.copytree(kit, source/'build/pristine')
            make('kit-version', 'VERSION=1.1')
            from generators.sram.install import verify_views
            marker = kit/'tech/kit.json'
            marker.write_text('{"version": "1.1"}')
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
                    make('kit-version', 'VERSION=1.1')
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
            make('kit-version', 'VERSION=1.2')
            for page in pages:
                self.assertEqual(page.read_bytes(), originals[page], page.name)
            make('kit-version', 'VERSION=1.1')
            self.assertEqual(status.read_text(), measured)
            archived, = [p for p in (source/'build/release-status').glob('*.md')
                         if p.read_bytes() == originals[status]]
            stale = source/'checks'/f'status-1.2-{archived.name}'
            stale.write_bytes(originals[status] + b'\nStale measurement.\n')
            # A stale archive has the same input key and row titles as the local report.
            archived.write_bytes(stale.read_bytes())
            output = make('kit-version', 'VERSION=1.2')
            self.assertIn('not run', output)
            self.assertNotIn(b' | pass | ', status.read_bytes())
            make('kit-version', 'VERSION=1.1')
            self.assertEqual(status.read_text(), measured)
            missing = next(line for line in measured.splitlines(keepends=True) if ' | not run | ' in line)
            status.write_text(measured.replace(missing, '', 1) + '\n- Total wall time: 1.0 seconds.\n')
            make('kit-version', 'VERSION=1.2')
            make('kit-version', 'VERSION=1.1')
            self.assertEqual(status.read_text(), complete)
            shutil.rmtree(source/'build')
            output = make('kit-version', 'VERSION=1.2')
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
            make('pdk')
            local = self.measure(source, {'drc': 1.2}, publish=True).decode()
            make('kit-version', 'VERSION=1.1')
            shutil.rmtree(source/'build')
            status.write_text(local)
            make('kit-version', 'VERSION=1.2')
            self.assertEqual(status.read_text(), local)

    def test_complete_saved_passes_survive_a_fresh_build_and_release_round_trip(self):
        from checks.run_all import CHECKS, render
        from generators.klayout.set_version import bind_inputs, select_rows

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {'TOOLS_CACHE': str(root/'empty-cache')}))
        source = copy_checkout(release.ROOT, root/'source')
        with (source/'.gitignore').open('a') as ignore:
            ignore.write('\nlocal-notes/\n')

        def make(checkout, *args):
            result = subprocess.run(['make', *args, f'PYTHON={sys.executable}'],
                                    cwd=checkout, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        make(source, 'pdk')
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

        make(fresh, 'pdk')
        self.assertEqual(input_digests(fresh, CHECKS), saved)
        version = json.loads((fresh/'tech/kit.json').read_bytes())['version']
        other = '1.1' if version == '1.2' else '1.2'
        make(fresh, 'kit-version', f'VERSION={other}')
        make(fresh, 'kit-version', f'VERSION={version}')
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
        make(fresh, 'kit-version', f'VERSION={other}')
        archive = fresh/'build/release-status'/f'{version}.toml'
        self.assertEqual(tomllib.loads(archive.read_text())['input_digests'], bind_inputs(measured, saved))
        make(fresh, 'kit-version', f'VERSION={version}')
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
        make(fresh, 'kit-version', f'VERSION={other}')
        make(fresh, 'kit-version', f'VERSION={version}')
        assert_pending(SRAM_TIMING_CHECKS)
        self.assertNotIn(b' | pass | ', status.read_bytes())

        reset_archive()
        published.write_bytes(original_publication.replace(
            b'[input_digests]\n', b'[input_digests]\nprobe = bool(1)\n'))
        make(fresh, 'kit-version', f'VERSION={version}')
        assert_pending(SRAM_TIMING_CHECKS)

        # A stale but otherwise valid copy cannot repair damaged evidence.
        for evidence in (published, archive):
            for damage in ('comment', 'report hash', 'row binding'):
                with self.subTest(companion=evidence.name, damage=damage):
                    reset_archive()
                    make(fresh, 'kit-version', f'VERSION={other}')
                    self.assertEqual(evidence.read_bytes(), original_publication)
                    if damage == 'comment':
                        evidence.write_bytes(original_publication + b'# unexpected comment\n')
                    elif damage == 'report hash':
                        evidence.write_bytes(original_publication.replace(
                            sha256(measured).hexdigest().encode(), b'0' * 64, 1))
                    else:
                        binding = tomllib.loads(evidence.read_text())['input_digests']['drc']
                        evidence.write_bytes(original_publication.replace(binding.encode(), b'0' * 64, 1))
                    make(fresh, 'kit-version', f'VERSION={version}')
                    self.assertNotIn(b' | pass | ', status.read_bytes())

        reset_archive()
        code = fresh/'checks/status_inputs.py'
        original_code = code.read_bytes()
        code.write_bytes(original_code.replace(b'STATUS_OUTPUTS =', b'probe = True\nSTATUS_OUTPUTS =', 1))
        make(fresh, 'kit-version', f'VERSION={other}')
        make(fresh, 'kit-version', f'VERSION={version}')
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
