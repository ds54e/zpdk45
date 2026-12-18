# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise both technologies and the installed thin-oxide reader from one tree."""
from decimal import Context, Decimal, localcontext
from functools import lru_cache
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from checks.digital.platform import fixture as platform_fixture
from checks.kit.inventory.check import expected_files, scan_contents, InventoryError, verify
from checks.schematic import installed
from checks.sram.timing.inputs import INSTALLED
from checks.status_inputs import input_digests, install_receipt
from generators.digital import library
from generators.digital.flow import kit_select
from generators.digital.librelane import generate as librelane
from generators.digital.stdcells import euler_v2
from generators.klayout import generate, lvs, pdk, release
from generators.klayout.set_version import checkout_files, copy_checkout
from generators.sram import install as sram_install
from generators.sram.install import check_sram_liberty_areas, install_family, install_views, verify_views
from generators.sram.liberty_release import release_source
from models.fit import limits
from models.fit.hvt import library as hvt_library
from models.mc.local_variation import project_variation
from tests.librelane_steps import misbound_liberty
from tests.release_support import FUTURE, NEWER, NEWER_NUMBER, SELECTABLE, THIN_NUMBER, THIN_RELEASE
from tools.strict_io import canonical_json
from tests.fast_kit_fixture import (MANIFEST, create_readonly_fixture, make_tech_overlay, teardown_readonly_fixture)


def make_command(root, *targets, **kwargs):
    return subprocess.run(['make', *targets, f'PYTHON={sys.executable}'], cwd=root,
                          capture_output=True, text=True, **kwargs)


def assert_installed_receipt_commands(test, kit):
    def command(*arguments):
        return subprocess.run([sys.executable, '-I', '-B', str(kit/'tools/zpdk45_cli.py'), *arguments],
                              cwd=kit.parent, capture_output=True, text=True)

    result = command('capabilities', '--check')
    test.assertEqual(result.returncode, 0, result.stdout + result.stderr)
    test.assertEqual(json.loads(result.stdout),
                     dict(missing_limit_ids=[], registry_errors=[], unmapped_limit_sections=[]))
    result = command('validate-receipt', str(kit/'models/lib/v50_receipts/sta_card_fracn.json'))
    test.assertEqual((result.returncode, result.stdout), (0, 'Receipt is valid: PASS\n'), result.stderr)


def assert_sram_receipt(test, root, bundle, sealed):
    """Check the live bundle and reproduce the 4.5 seal by changing only the bit reader."""
    raw = (bundle/'receipt.json').read_bytes()
    record = json.loads(raw)
    for field in ('files', 'traces'):
        if field in sealed:
            hashes = {name: sha256((bundle/name).read_bytes()).hexdigest() for name in sealed[field]}
            test.assertEqual(hashes, sealed[field])
            test.assertEqual(record[field], hashes)

    reader = 'examples/sram/bit/measure.py'
    current = (root/reader).read_bytes()
    test.assertEqual(current, (release.ROOT/reader).read_bytes())
    with tempfile.TemporaryDirectory() as folder:
        projected = Path(folder)/reader
        projected.parent.mkdir(parents=True)
        projected.write_bytes(current)
        pdk.restore_installed_sources(Path(folder), release.later_components((4, 5)))
        historical = projected.read_bytes()
    test.assertNotEqual(current, historical)

    dependencies = {name: sha256((root/name).read_bytes()).hexdigest() for name in (
        'tech/stack.json', 'tech/rules.json', 'tech/layers.json', 'generators/sram/v45_sram_kib.py',
        'examples/sram/bit/bench.py', 'checks/sram/core/bench.py')}

    def receipt(source):
        inputs = {**dependencies, reader: sha256(source).hexdigest()}
        body = {key: value for key, value in record.items() if key != 'receipt_sha256'}
        body['input_digest'] = sha256(canonical_json([record['files'], inputs])).hexdigest()
        return canonical_json(dict(body, receipt_sha256=sha256(canonical_json(body)).hexdigest()))

    test.assertEqual(raw, receipt(current))
    test.assertEqual(canonical_json(sealed), receipt(historical))


def write_kit_marker(root, version, pair):
    marker = root/'tech/kit.json'
    config = dict(release.read(marker), version=version, selectable_versions=pair)
    marker.write_text(json.dumps(config), encoding='utf-8')
    return marker


class SharedKitFixture:
    """Keep immutable test inputs for a class and give tests private work trees."""

    fixture_paths = None

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        build = release.ROOT/'build'
        build.mkdir(exist_ok=True)
        cls.fixture_root = Path(cls.enterClassContext(tempfile.TemporaryDirectory(dir=build)))
        cls.fixtures = {}
        cls.source = cls.source_fixture(cls.fixture_paths)

    @classmethod
    def seal(cls, source, name):
        fixture = create_readonly_fixture(source, cls.fixture_root/name)
        cls.addClassCleanup(teardown_readonly_fixture, fixture)
        manifest_digest = sha256((fixture/MANIFEST).read_bytes()).digest()
        directories = {path.relative_to(fixture) for path in fixture.rglob('*') if path.is_dir()}
        cls.fixtures[fixture] = manifest_digest, directories
        return fixture

    @classmethod
    def tearDownClass(cls):
        try:
            for fixture, (manifest_digest, directories) in cls.fixtures.items():
                manifest = (fixture/MANIFEST).read_bytes()
                if sha256(manifest).digest() != manifest_digest:
                    raise AssertionError(f'Fixture manifest changed: {fixture.name}')
                expected = json.loads(manifest)['files']
                actual, actual_directories = {}, set()
                for path in (fixture, *fixture.rglob('*')):
                    mode = path.lstat().st_mode
                    if mode == stat.S_IFDIR | 0o555:
                        if path != fixture:
                            actual_directories.add(path.relative_to(fixture))
                        continue
                    if mode != stat.S_IFREG | 0o444:
                        raise AssertionError(f'Fixture mode changed: {path}')
                    if path != fixture/MANIFEST:
                        actual[path.relative_to(fixture).as_posix()] = sha256(path.read_bytes()).hexdigest()
                if actual != expected:
                    changed = sorted(name for name in actual.keys() | expected.keys()
                                     if actual.get(name) != expected.get(name))
                    raise AssertionError(f'Fixture files changed: {fixture.name}: {changed}')
                if actual_directories != directories:
                    raise AssertionError(f'Fixture directories changed: {fixture.name}')
        finally:
            super().tearDownClass()

    @classmethod
    def source_fixture(cls, paths=None):
        source = cls.fixture_root/'source'
        if paths is None:
            copy_checkout(release.ROOT, source)
        else:
            source.mkdir()
            for name in ('tech', *paths):
                path = release.ROOT/name
                if path.is_dir():
                    shutil.copytree(path, source/name, ignore=shutil.ignore_patterns('__pycache__'))
                else:
                    shutil.copy2(path, source/name)
        cls.executables = cls.executable_modes(source)
        fixture = cls.seal(source, 'checkout')
        shutil.rmtree(source)
        return fixture

    @classmethod
    def share_liberty_samples(cls):
        from checks.liberty import history

        # A sample is determined by the library bytes, corner and the
        # checkout's unchanged standard-cell generator.
        original = history.release_sample
        cls.enterClassContext(patch.object(history, 'release_sample', lru_cache(maxsize=3)(original)))

    @staticmethod
    def executable_modes(root):
        modes = {}
        for path in root.rglob('*'):
            mode = path.stat().st_mode
            if stat.S_ISREG(mode) and mode & stat.S_IXUSR:
                modes[path.relative_to(root)] = stat.S_IMODE(mode)
        return modes

    def scratch(self):
        return Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.fixture_root)))

    @classmethod
    def create_checkout(cls, parent, *, writable=()):
        # Release link checks resolve targets and require them to stay in the
        # checkout. Digests also distinguish symlinks from ordinary files.
        # Give each test its own directory entries and copy the inputs it edits.
        # The installer copies license file modes into the kit. A subsequent
        # build into that kit needs to be able to overwrite the installed copies.
        return cls.overlay(cls.source, parent/'source', writable=('docs', 'README.md', 'LICENSES', *writable),
                           local=True, executables=cls.executables)

    def checkout(self, parent=None, *, writable=()):
        return self.create_checkout(self.scratch() if parent is None else parent, writable=writable)

    @staticmethod
    def overlay(fixture, destination, *, writable=(), local=False, executables=None):
        root = make_tech_overlay(fixture, destination)
        writable, executables = tuple(map(Path, writable)), executables or {}

        def place(source, target):
            name = target.relative_to(root)
            mode = executables.get(name)
            if mode is not None or any(name.is_relative_to(path) for path in writable):
                shutil.copyfile(source, target)
                if mode is not None:
                    target.chmod(mode)
            else:
                target.hardlink_to(source)

        for path in root.iterdir():
            if not path.is_symlink() or not (local or Path(path.name) in writable or path.name == MANIFEST):
                continue
            source = path.readlink()
            path.unlink()
            if path.name == MANIFEST:
                continue
            if source.is_dir():
                for directory, _, filenames in os.walk(source):
                    directory = Path(directory)
                    target = path/directory.relative_to(source)
                    target.mkdir()
                    for filename in filenames:
                        place(directory/filename, target/filename)
            else:
                place(source, path)
        return root


class InstalledKitFixture(SharedKitFixture):
    @classmethod
    def build_install_fixtures(cls, cases):
        cls.installs = {}
        for version, pair in cases.items():
            with tempfile.TemporaryDirectory(dir=cls.fixture_root) as folder:
                root = cls.create_checkout(Path(folder))
                write_kit_marker(root, version, pair)
                if (root/'build').exists():
                    raise AssertionError('Expected a clean checkout for the kit build')
                result = make_command(root, 'pdk')
                if result.returncode:
                    raise AssertionError(result.stdout + result.stderr)
                kit = root/'build/pdk'
                cls.installs[version] = (cls.seal(kit, f'installed-{version}'), cls.executable_modes(kit),
                                         install_receipt(root, version).read_bytes())

    @staticmethod
    def copy_install(fixture, modes, kit, *, writable=()):
        if kit.exists():
            shutil.rmtree(kit)
        kit.parent.mkdir(exist_ok=True)
        return SharedKitFixture.overlay(fixture, kit, local=True, writable=writable, executables=modes)

    def seed_install(self, root, *, writable=()):
        version = release.read(root/'tech/kit.json')['version']
        fixture, modes, recorded = self.installs[version]
        kit = self.copy_install(fixture, modes, root/'build/pdk', writable=writable)
        receipt = install_receipt(root, version)
        receipt.parent.mkdir(exist_ok=True)
        receipt.write_bytes(recorded)
        return kit


def reuse_rendered_tables(root, cache):
    """Reuse generated limits and IO reference tables for identical inputs.

    The release command still renders the edited templates, checks all links,
    binds the status to the current inputs, and commits or rolls back its files.
    """
    from checks.status_inputs import STATUS_INPUTS
    from docs.guide import generate_reference as guide
    from models.fit import limits
    outputs = set(map(Path, (*guide.USER_PAGES, STATUS_INPUTS, 'docs/status.md', 'docs/limits.md')))
    reference = Path(guide.DIRECTORY)
    render_limits, render_io = limits.render, guide.io_page

    @lru_cache(maxsize=1)
    def source_digest(directory):
        digest = sha256()
        paths = set(checkout_files(directory))
        # A directory at the optional record path is invalid but the checkout
        # walker only yields files and links.
        record = Path('sram/liberty/record.json')
        if os.path.lexists(directory/record):
            paths.add(record)
        # Match the limits renderer's glob even for entries the walker omits.
        paths.update(path.relative_to(directory) for path in (directory/'models/targets').glob('*.json'))
        for path in sorted(paths):
            if path in outputs or path.is_relative_to(reference) or path.is_relative_to(guide.TEMPLATE_DIRECTORY):
                continue
            source = directory/path
            if not stat.S_ISREG(source.lstat().st_mode):
                # Let the renderer validate the entry and report its own error.
                return None
            if path == Path('tech/kit.json'):
                config = release.read(source)
                release.selectable_versions(config)
                del config['selectable_versions']
                data = json.dumps(config, sort_keys=True).encode()
            else:
                data = source.read_bytes()
            digest.update(os.fsencode(path) + b'\0' + sha256(data).digest())
        return digest.digest()

    def cached(name, directory, render, *, parameters=b''):
        if directory != root:
            return render()
        digest = source_digest(directory)
        if digest is None:
            return render()
        identity = sha256(digest + parameters).hexdigest()
        path = cache/f'{name}-{identity}.md'
        if not path.exists():
            contents = render()
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=cache, delete=False) as pending:
                pending.write(contents)
            temporary = Path(pending.name)
            temporary.chmod(0o444)
            temporary.replace(path)
        return path.read_bytes().decode('utf-8')

    def cached_limits(directory):
        return cached('limits', directory, lambda: render_limits(directory))

    def cached_io(directory, measurements, selection=None):
        parameters = json.dumps([measurements, selection.version if selection is not None else None]).encode()
        return cached('io', directory, lambda: render_io(directory, measurements, selection), parameters=parameters)

    limits.render = cached_limits
    guide.io_page = cached_io


class ReleasePagesFixture(SharedKitFixture):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.page_cache = cls.fixture_root/'rendered-pages'
        cls.page_cache.mkdir()

    def checkout(self, parent=None, *, writable=()):
        module = 'generators/klayout/set_version.py'
        root = super().checkout(parent, writable=(*writable, module))
        code = root/module
        program = code.read_text()
        # Load the fixture after the transaction selects the incoming marker.
        # The old marker may deliberately be a retired release.
        entry = 'def generated_pages():\n'
        hook = ("    if __name__ == '__main__':\n"
                "        from tests.test_kit_release import reuse_rendered_tables\n"
                f"        reuse_rendered_tables(ROOT, Path({str(self.page_cache)!r}))\n")
        if entry not in program:
            raise AssertionError(f'Cannot locate the page renderer in {module}')
        code.write_text(program.replace(entry, entry + hook, 1))
        return root


class ReleasePageCacheTests(ReleasePagesFixture, unittest.TestCase):
    def setUp(self):
        self.page_cache = self.scratch()

    def test_sram_record_symlink_is_refused_after_sibling_populates_cache(self):
        regular, linked = self.checkout(), self.checkout()
        record_path = Path('sram/liberty/record.json')
        for root in (regular, linked):
            record = root/record_path
            record.with_name('record-copy.json').hardlink_to(record)
        record = linked/record_path
        record.unlink()
        record.symlink_to('record-copy.json')
        self.assertEqual(record.read_bytes(), (regular/record_path).read_bytes())
        self.assert_refused_with_warm_cache(regular, linked, 'record.json: symbolic links are unsafe')

    def test_target_directory_is_refused_after_sibling_populates_cache(self):
        regular, invalid = self.checkout(), self.checkout()
        (invalid/'models/targets/review-input.json').mkdir()
        self.assert_refused_with_warm_cache(regular, invalid, 'Is a directory')

    def assert_refused_with_warm_cache(self, regular, invalid, error):
        marker = invalid/'tech/kit.json'
        original = marker.read_bytes()
        selected = next(version for version in SELECTABLE if version != release.read(marker)['version'])
        command = [sys.executable, '-B', '-m', 'generators.klayout.set_version', '--', selected]

        def assert_refused():
            result = subprocess.run(command, cwd=invalid, capture_output=True, text=True)
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn(error, result.stderr)
            self.assertEqual(marker.read_bytes(), original)
            return result.stderr

        cold_error = assert_refused()
        self.assertEqual(list(self.page_cache.glob('limits-*.md')), [])
        result = subprocess.run(command, cwd=regular, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(release.read(regular/'tech/kit.json')['version'], selected)
        self.assertEqual(len(list(self.page_cache.glob('limits-*.md'))), 1)
        self.assertEqual(assert_refused(), cold_error)


class SealedReleaseInputTests(unittest.TestCase):
    def test_euler_timing_serves_both_roles_and_refuses_a_changed_inventory(self):
        corners = librelane.CORNER_NAMES
        with tempfile.TemporaryDirectory() as temporary:
            kit = Path(temporary).resolve()
            shutil.copytree(release.ROOT/'liberty/v50', kit/library.LIBERTY_PATH)
            views = library.read(kit/library.LIBERTY_PATH)
            both = {key: (views.path(key),)*2 for key in corners}
            config = dict(DEFAULT_CORNER=corners['tt'], STA_CORNERS=list(corners.values()),
                          LIB={corners[key]: [str(path) for path in pair] for key, pair in both.items()})
            self.assertEqual(librelane.timing_views(kit, config), both)
            wrong = misbound_liberty(config)
            self.assertEqual(wrong[corners['tt']], [str(both['tt'][0]), str(both['ss'][1])])
            self.assertRaisesRegex(library.LibraryError, 'early/late', librelane.timing_views, kit,
                                   dict(config, LIB=wrong))
            pair = dict(config, LIB={**config['LIB'], corners['tt']: ['early.lib', 'late.lib']})
            self.assertEqual(misbound_liberty(pair)[corners['tt']], ['late.lib', 'early.lib'])
            for key in corners:
                self.assertEqual([path.name for path, _ in sram_install._standard_pair(kit, views, key)],
                                 [path.name for path in both[key]])
            config['LIB'][corners['tt']].pop()
            self.assertRaisesRegex(library.LibraryError, 'early/late', librelane.timing_views, kit, config)
            cells = views.record['cell_set']['cells']
            for changed in (cells[:-1], [*cells, 'BUF_X16'], [*cells[:-1], cells[0]]):
                record = dict(views.record, cell_set=dict(views.record['cell_set'], cells=changed))
                (views.directory/'record.json').write_text(json.dumps(record))
                self.assertRaisesRegex(library.LibraryError, 'inventory', library.read, views.directory)

    def test_euler_timing_refuses_other_units_axes_and_areas(self):
        text = (release.ROOT/'liberty/v50/zpdk45_v50_tt_1p00V_27C.lib').read_text()
        areas = {name: Decimal(area) for name, area in re.findall(r'cell \((\w+)\) \{\s+area : ([0-9.]+);', text)}
        self.assertEqual(len(areas), 56)
        library.check_euler_timing(text, areas)
        old_units = (release.ROOT/'liberty/v40/zpdk45_v40_tt_1p00V_27C.lib').read_text()
        self.assertRaisesRegex(library.LibraryError, 'units', library.check_euler_timing, old_units)
        for old, new, reason in (('time_unit : "1ns"', 'time_unit : "1ps"', 'units'),
                                 ('voltage_unit : "1V"', 'voltage_unit : "1mV"', 'units'),
                                 ('(1, pf)', '(1, ff)', 'units'),
                                 ('index_1 ("0.002,', 'index_1 ("2,', 'axis'),
                                 ('lu_table_template (constraint)', 'power_lut_template (constraint)', 'declaration'),
                                 ('rise_constraint (constraint)', 'rise_constraint (delay)', 'table template'),
                                 ('cell_rise (delay)', 'cell_rise (constraint)', 'table template'),
                                 ('rise_power (power_output)', 'rise_power (power_input)', 'table template'),
                                 ('area : 6.118;', 'area : 6.119;', 'area differs from the LEF for FA_X1')):
            with self.subTest(new=new):
                self.assertIn(old, text)
                self.assertRaisesRegex(library.LibraryError, reason, library.check_euler_timing,
                                       text.replace(old, new, 1), areas)

    def test_timing_receipts_are_the_measured_twenty_path_set(self):
        receipts = limits.v50_receipts(release.ROOT)
        self.assertEqual({name: record['verdict'] for name, record in receipts.items()},
                         {'fracn': 'PASS', 'ramp_ctrl': 'PASS', 'sram_ctrl': 'INCONCLUSIVE'})
        memory = receipts['sram_ctrl']['metrics']
        self.assertEqual((memory['boundary_path_count'], memory['judged_path_count']), (3, 1))
        self.assertEqual(sum(len(record['negative_controls']) for record in receipts.values()), 6)
        self.assertIn(receipts['sram_ctrl']['source_card_sha256'], '\n'.join(limits.v50_lines(release.ROOT)))
        faults = {
            'synthetic': lambda record: record.update(evidence_mode='synthetic-fixture'),
            'supplied': lambda record: record.update(evidence_mode='supplied-paths'),
            'tier': lambda record: record['metrics'].update(path_tier=60),
            'waveform': lambda record: record['metrics'].update(waveform_bytes_retained=1),
            'control': lambda record: record['negative_controls'][1].update(observed='PASS', passed=False),
            'source': lambda record: record.update(source_card_sha256='0'*63),
            'arrival': lambda record: next(row for row in record['paths'] if not row['boundary']).update(spice_ps=1e6),
            'boundary': lambda record: record['metrics'].update(judged_path_count=4),
            'missing': lambda record: record.pop('source_card_sha256'),
        }
        folder = Path('models/lib/v50_receipts')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            shutil.copytree(release.ROOT/folder, root/folder)
            def lines():
                return limits.v50_lines(root)

            target = root/folder/'sta_card_sram_ctrl.json'
            original = target.read_bytes()
            for name, fault in faults.items():
                with self.subTest(fault=name):
                    record = json.loads(original)
                    fault(record)
                    target.write_text(json.dumps(record))
                    with self.assertRaisesRegex(ValueError, 'sta_card_sram_ctrl|receipt'):
                        lines()
            target.write_bytes(original.replace(b'c8e4c801', b'c8e4c802'))
            with self.assertRaisesRegex(ValueError, 'one combined card'):
                lines()
            boundary = json.loads(original)
            boundary['paths'][0].update(spice_ps=1e6)
            target.write_text(json.dumps(boundary))
            self.assertRaisesRegex(ValueError, 'sta_card_sram_ctrl.json: not the sealed', lines)
            target.write_bytes(original)
            fraction = root/folder/'sta_card_fracn.json'
            sealed = json.loads(fraction.read_bytes())

            def refused(change, reason):
                record = json.loads(json.dumps(sealed))
                change(record)
                fraction.write_text(json.dumps(record))
                self.assertRaisesRegex(ValueError, reason, lines)

            def drop(record):
                record['paths'] = [row for row in record['paths'] if row['path_id'] != 'fracn/p04/ideal clocks/low']

            refused(drop, 'sta_card_fracn.json: not the sealed')
            # Rows that still add up to the stored numbers are caught by the digest of the combined card.
            refused(lambda record: record['paths'][0].update(path_id='fracn/p00/renamed'), 'one combined card')
            refused(lambda record: record['metrics'].update(min_optimism_margin_ps=1e6),
                    'sta_card_fracn.json: not the sealed')
            fraction.write_text(json.dumps(sealed))
            self.assertEqual(len(limits.v50_receipts(root)), 3)
            target.unlink()
            with self.assertRaisesRegex(ValueError, 'unreadable'):
                lines()

    def test_digital_tool_smoke_instantiates_every_signal_cell(self):
        masters = (*platform_fixture.LOGIC, *kit_select.LATER_RELEASE_MASTERS)
        self.assertEqual((len(platform_fixture.LOGIC), sorted(masters)), (49, sorted(euler_v2.NAMES)))
        netlist = platform_fixture.generate(masters)
        self.assertEqual(re.findall(r'^  (\w+) cell_\d+ ', netlist, re.M), list(masters))
        driven = re.findall(r'\.(?:Y|Q|CO|S)\((q\[\d+\])\)', netlist)
        self.assertEqual((len(driven), len(set(driven))), (53, 53))    # 52 cells, the full adder drives two

    def test_release_45_sources_are_refused_after_any_change(self):
        shipped = pdk.shipped_45_sources()
        self.assertEqual({name: len(data) for name, data in shipped.items()},
                         {'generators/mixed/v45_sar10b.py': 17538, 'tools/stage0_p1_m1_probes.py': 45640,
                          'tools/strict_io.py': 38941})
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in shipped:
                (root/name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(release.ROOT/name, root/name)
            target = root/'tools/strict_io.py'
            target.write_text(target.read_text().replace('OVERFLOW_UID = 65534', 'OVERFLOW_UID = 65535'))
            with self.assertRaisesRegex(ValueError, 'differ from the shipped files'):
                pdk.shipped_45_sources(root)


class KitReleaseTests(InstalledKitFixture, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.pairs = dict.fromkeys(SELECTABLE, SELECTABLE)
        cls.pairs.setdefault(THIN_RELEASE, (THIN_RELEASE, NEWER))
        cls.pairs.setdefault('1.2', ('1.2', '1.3'))
        cls.build_install_fixtures(cls.pairs)
        thin = cls.fixture_root/'thin-inputs'
        pdk.install_inputs(thin, release.Projection(selected=THIN_NUMBER))
        cls.thin = cls.seal(thin, 'thin')
        shutil.rmtree(thin)

    def thin_inputs(self):
        return self.overlay(self.thin, self.scratch()/'kit', local=True)

    def copy_device_contracts(self, destination):
        for name in ('tech', 'devices'):
            shutil.copytree(release.ROOT/name, destination/name)
        return destination

    def assert_inventory_fault(self, kit, selected, expected, diagnostic):
        with self.assertRaises(InventoryError) as caught:
            verify(kit, selected, expected=expected)
        self.assertIn(diagnostic, caught.exception.faults)

    def relocated_kit(self, version=NEWER):
        """A private copy of the installed kit outside the checkout."""
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        fixture, modes, _ = self.installs[version]
        return self.copy_install(fixture, modes, folder/'kit', writable=('.',))

    def test_validate_file_stages_model_libraries_for_the_installed_release(self):
        for version in ('5.5', '6.0'):
            kit, _, _ = self.installs[version]
            work = self.scratch()
            for name in ('zpdk45_mc.lib', 'zpdk45_passive.lib', hvt_library.DIRECT):
                with self.subTest(version=version, name=name):
                    source = release.ROOT/'models/lib'/name
                    relative = installed.LIBRARIES/name
                    expected = (kit/relative).read_bytes()
                    if version == '5.5':
                        self.assertEqual(expected, source.read_bytes())
                    else:
                        self.assertNotEqual(expected, source.read_bytes())
                    installed.validate_file(kit, relative, source, copy_to=work)
                    self.assertEqual((work/relative).read_bytes(), expected)

    def test_validate_file_projects_renamed_libraries_by_source_in_release_6(self):
        kit = self.scratch()
        (kit/'tech').mkdir()
        (kit/installed.LIBRARIES).mkdir(parents=True)
        original = self.installs['6.0'][0]
        shutil.copyfile(original/'tech/kit.json', kit/'tech/kit.json')
        for name, alias in (('zpdk45_mc.lib', 'mc-copy.lib'),
                            ('zpdk45_passive.lib', 'zpdk45_mc.lib'),
                            (hvt_library.DIRECT, 'zpdk45_passive.lib')):
            with self.subTest(name=name, alias=alias):
                source = release.ROOT/'models/lib'/name
                relative = installed.LIBRARIES/alias
                projected = (original/installed.LIBRARIES/name).read_bytes()
                (kit/relative).write_bytes(projected)
                work = self.scratch()
                installed.validate_file(kit, relative, source, copy_to=work)
                self.assertEqual((work/relative).read_bytes(), projected)

                (kit/relative).write_bytes(source.read_bytes())
                rejected = work/'rejected'
                with self.assertRaises(AssertionError) as caught:
                    installed.validate_file(kit, relative, source, copy_to=rejected)
                self.assertEqual(str(caught.exception),
                                 'Installed kit file differs from source: build/pdk/' + relative.as_posix())
                self.assertFalse(rejected.exists())

    def test_validate_file_rejects_raw_or_modified_mc_in_release_6(self):
        kit = self.relocated_kit('6.0')
        work = self.scratch()
        relative = installed.LIBRARIES/'zpdk45_mc.lib'
        source = release.ROOT/'models/lib'/relative.name
        path = kit/relative
        projected = path.read_bytes()
        raw = source.read_bytes()
        diagnosis = 'Installed kit file differs from source: build/pdk/' + relative.as_posix()
        for case, data, reference in (('explicit bytes', projected, raw),
                                      ('unprojected', raw, source),
                                      ('modified', projected + b'\n', source)):
            with self.subTest(case=case):
                path.write_bytes(data)
                with self.assertRaises(AssertionError) as caught:
                    installed.validate_file(kit, relative, reference, copy_to=work)
                self.assertEqual(str(caught.exception), diagnosis)
                self.assertFalse((work/relative).exists())

    def test_validate_file_requires_raw_mc_for_legacy_and_unmarked_kits(self):
        kit = self.scratch()
        relative = installed.LIBRARIES/'zpdk45_mc.lib'
        source = release.ROOT/'models/lib'/relative.name
        path = kit/relative
        path.parent.mkdir(parents=True)
        for version in (None, '5.5'):
            with self.subTest(version=version):
                if version:
                    (kit/'tech').mkdir()
                    shutil.copyfile(self.installs[version][0]/'tech/kit.json', kit/'tech/kit.json')
                path.write_bytes(source.read_bytes())
                installed.validate_file(kit, relative, source)
                shutil.copyfile(self.installs['6.0'][0]/relative, path)
                with self.assertRaises(AssertionError) as caught:
                    installed.validate_file(kit, relative, source)
                self.assertEqual(str(caught.exception),
                                 'Installed kit file differs from source: build/pdk/' + relative.as_posix())

    def test_validate_file_rejects_invalid_release_markers_before_staging(self):
        relative = installed.LIBRARIES/'zpdk45_mc.lib'
        source = release.ROOT/'models/lib'/relative.name
        outside = self.installs['5.5'][0]/'tech/kit.json'

        def expire(*_):
            self.fail('validation blocked on the release marker')

        previous = signal.signal(signal.SIGALRM, expire)
        self.addCleanup(signal.signal, signal.SIGALRM, previous)
        for case, create in (('dangling', lambda p: p.symlink_to('missing.json')),
                             ('dangling tech', lambda p: p.parent.symlink_to('absent-tech')),
                             ('loop', lambda p: p.symlink_to(p.name)),
                             ('escape', lambda p: p.symlink_to(outside)),
                             ('internal', lambda p: p.symlink_to('legacy.json')),
                             ('fifo', os.mkfifo), ('directory', Path.mkdir)):
            with self.subTest(case=case):
                kit, work = self.scratch(), self.scratch()
                (kit/relative).parent.mkdir(parents=True)
                shutil.copyfile(source, kit/relative)
                marker = kit/'tech/kit.json'
                if case != 'dangling tech':
                    marker.parent.mkdir()
                    shutil.copyfile(outside, marker.parent/'legacy.json')
                create(marker)
                reason = ('Installed kit file resolves outside kit' if case == 'escape'
                          else 'Cannot read installed kit file')
                signal.alarm(5)
                try:
                    with self.assertRaises(AssertionError) as caught:
                        installed.validate_file(kit, relative, source, copy_to=work)
                finally:
                    signal.alarm(0)
                self.assertEqual(str(caught.exception), reason + ': build/pdk/tech/kit.json')
                self.assertEqual(list(work.iterdir()), [])

    def test_validate_file_requires_source_files_before_rendering_release_6(self):
        kit = self.installs['6.0'][0]
        source_dir = self.checkout()/'models/lib'
        for name in ('zpdk45_mc.lib', 'zpdk45_passive.lib', hvt_library.DIRECT):
            source = source_dir/name
            relative = installed.LIBRARIES/name
            source.unlink()
            for case in ('missing', 'directory'):
                with self.subTest(name=name, case=case):
                    if case == 'directory':
                        source.mkdir()
                    work = self.scratch()
                    with self.assertRaises(AssertionError) as caught:
                        installed.validate_file(kit, relative, source, copy_to=work)
                    self.assertEqual(str(caught.exception),
                                     'Cannot read source view for installed kit file: build/pdk/' + relative.as_posix())
                    self.assertEqual(list(work.iterdir()), [])

    def test_relocated_kit_runs_its_own_command_without_the_checkout(self):
        probe = ('import sys; sys.path.insert(0, sys.argv[1]); from checks.kit import cold_start_ux\n'
                 'print(cold_start_ux.kit_select.installed_profile(sys.argv[1])["profile"])\n')
        for version in ('5.0', NEWER):
            with self.subTest(version=version):
                kit = self.relocated_kit(version)
                assert_installed_receipt_commands(self, kit)
                result = subprocess.run([sys.executable, '-I', '-B', '-c', probe, str(kit)], cwd=kit.parent,
                                        capture_output=True, text=True)
                self.assertEqual((result.returncode, result.stdout), (0, 'euler_v2\n'), result.stderr)
                abstracts = kit/library.LIBERTY_PATH.parent/'lef'
                for name in ('CLKBUF_X4', 'FA_X1', 'SDFFR_X1', 'FILL_X1'):
                    text = (abstracts/f'{name}.lef').read_text()
                    _, sites = kit_select.lef_parse(text)
                    self.assertEqual(sites, {'zpdk45_core': (0.19, 1.4)}, name)
                    self.assertIn('  SITE zpdk45_core ;', text)

    def test_installed_selection_refuses_other_units_and_areas_with_a_fresh_hash(self):
        kit = self.relocated_kit()
        folder = kit/library.LIBERTY_PATH
        timing = folder/'zpdk45_v50_tt_1p00V_27C.lib'
        lef = kit/'libs.ref/zpdk45_std/lef/zpdk45_std.lef'
        originals = {path: path.read_text() for path in (timing, folder/'record.json', lef)}
        self.assertEqual(kit_select.installed_profile(kit)['profile'], kit_select.EULER_V2)
        size = re.search(r'MACRO INV_X1\n(?:  .*\n)*?  SIZE 0\.38 BY 1\.4 ;', originals[lef])[0]
        for path, old, new, reason in (
                (timing, 'time_unit : "1ns"', 'time_unit : "1ps"', 'units differ'),
                (timing, 'voltage_unit : "1V"', 'voltage_unit : "1mV"', 'units differ'),
                (timing, 'area : 6.118;', 'area : 6.119;', 'area differs from the LEF for FA_X1'),
                (lef, size, size.replace('0.38 BY', '0.57 BY'), 'area differs from the LEF for INV_X1')):
            with self.subTest(new=new):
                self.assertIn(old, originals[path])
                path.write_text(originals[path].replace(old, new, 1))
                record = json.loads(originals[folder/'record.json'])
                record['files'][timing.name]['sha256'] = sha256(timing.read_bytes()).hexdigest()
                (folder/'record.json').write_text(json.dumps(record))
                self.assertRaisesRegex(ValueError, reason, kit_select.installed_profile, kit)
                for name, text in originals.items():
                    name.write_text(text)

    def test_ac_range_ownership_normalizes_paths(self):
        relative = (release.AC_RANGE, f'./{release.AC_RANGE}',
                    'devices//thkox/ac_range.json', 'devices/thkox/./ac_range.json')
        absolute = (str(release.ROOT / release.AC_RANGE),
                    f'{release.ROOT}/./devices//thkox/./ac_range.json', f'/{release.ROOT / release.AC_RANGE}')
        declaration = {'schema_version': 1}
        for spelling in (*relative, *absolute):
            for path_type in (str, Path, PurePosixPath):
                path = path_type(spelling)
                for selected in ((1, 1), (1, 2), (1, 3)):
                    with self.subTest(path=spelling, path_type=path_type, selected=selected):
                        included = selected == (1, 3)
                        self.assertEqual(release.includes(path, selected), included)
                        self.assertEqual(release.includes(path, selected, declaration), included)
                if spelling in relative:
                    self.assertIsNone(release.device_name(path, declaration))

    def test_absolute_release_paths_must_be_inside_the_kit_root(self):
        paths = (release.ROOT, release.ROOT.parent / release.AC_RANGE,
                 release.ROOT.with_name(release.ROOT.name + '-other') / release.AC_RANGE)
        for absolute in paths:
            for path_type in (str, Path, PurePosixPath):
                with self.subTest(absolute=absolute, path_type=path_type):
                    with self.assertRaisesRegex(ValueError, 'inside the kit root'):
                        release.includes(path_type(absolute), (1, 3))

    def test_absolute_release_paths_use_the_projected_kit_root(self):
        root = self.copy_device_contracts(Path(self.enterContext(tempfile.TemporaryDirectory())))
        for selected in ((1, 1), (1, 2), (1, 3)):
            with self.subTest(selected=selected):
                projection = release.Projection(root / 'tech', selected)
                self.assertEqual(projection.includes(root / release.AC_RANGE), selected == (1, 3))
                with self.assertRaisesRegex(ValueError, 'inside the kit root'):
                    projection.includes(release.ROOT / release.AC_RANGE)

    def test_absolute_release_paths_resolve_symlinks_before_checking_ownership(self):
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        kit, kit_alias = self.copy_device_contracts(scratch/'kit'), scratch / 'alias'
        kit_alias.symlink_to(kit, target_is_directory=True)
        range_alias = kit / 'range.json'
        range_alias.symlink_to(release.AC_RANGE)
        outside_file = scratch / 'outside.json'
        outside_file.touch()
        outward_link = kit_alias / 'outward.json'
        outward_link.symlink_to(outside_file)
        missing_target = kit / 'models/targets/thkox/ac13/n-fit.json'
        self.assertFalse(missing_target.exists())
        for selected in ((1, 1), (1, 2), (1, 3)):
            projection = release.Projection(kit_alias / 'tech', selected)
            for path in (kit / release.AC_RANGE, kit_alias / release.AC_RANGE, range_alias):
                with self.subTest(path=path, selected=selected):
                    self.assertEqual(projection.includes(path), selected == (1, 3))
            with self.subTest(selected=selected):
                self.assertEqual(projection.includes(missing_target), selected >= (1, 2))
            with self.subTest(path=outward_link, selected=selected):
                self.assertRaisesRegex(ValueError, 'inside the kit root', projection.includes, outward_link)

    def test_reject_parent_directory_segments_in_release_paths(self):
        paths = ('devices/thkox/../thkox/ac_range.json', 'devices/thkox/../thkox/ac13/n-fit.json',
                 'models/targets/thkox/../thkox/ac13/n-fit.json', '../tech/kit.json', '../outside.json',
                 'devices/../../etc/passwd')
        for relative in paths:
            for path_type in (str, Path, PurePosixPath):
                path = path_type(relative)
                for selected in ((1, 1), (1, 2), (1, 3)):
                    with self.subTest(relative=relative, path_type=path_type, selected=selected):
                        with self.assertRaisesRegex(ValueError, r"parent-directory segment '\.\.'"):
                            release.includes(path, selected)

    def test_reject_parent_directory_segments_in_absolute_release_paths(self):
        path = release.ROOT / 'devices/..' / release.AC_RANGE
        self.assertRaisesRegex(ValueError, r"parent-directory segment '\.\.'", release.includes, path, (1, 3))

    def test_device_name_rejects_parent_directory_segments_before_extracting_suffix(self):
        declaration = {'schema_version': 1}
        paths = ('devices/thkox/../thkox/ac_range.json', release.ROOT / 'devices/..' / release.AC_RANGE)
        for location in paths:
            with self.subTest(location=location):
                with self.assertRaisesRegex(ValueError, r"parent-directory segment '\.\.'"):
                    release.device_name(location, declaration)

    def test_ac_model_target_path_inherits_thick_oxide_release(self):
        path = PurePosixPath('models/targets/thkox/ac13/n-fit.json')
        for selected, included in (((1, 1), False), ((1, 2), True), ((1, 3), True)):
            with self.subTest(selected=selected):
                self.assertEqual(release.includes(path, selected), included)
                self.assertEqual(release.includes(release.ROOT / path, selected), included)

    def test_routed_io_setup_is_installed_only_at_1_4(self):
        with tempfile.TemporaryDirectory() as folder:
            for selected in ((1, 3), (1, 4)):
                with self.subTest(selected=selected):
                    kit, projection = Path(folder)/f'kit-{selected[1]}', release.Projection(selected=selected)
                    pdk.install_inputs(kit, projection)
                    pdk.install_netgen_setups(kit, kit/'tech')
                    enabled = selected == (1, 4)
                    for path in (lvs.ROUTED_IO_SETUP, 'checks/lvs/io_routed/check.py', 'tests/test_io_routed_lvs.py'):
                        self.assertEqual(projection.includes(path), enabled, path)
                    self.assertEqual((kit/lvs.ROUTED_IO_SETUP).is_file(), enabled)
                    core = kit/'libs.tech/klayout/lvs/zpdk45_setup.tcl'
                    self.assertTrue(core.is_file())
                    self.assertNotIn('nfet_thkox', core.read_text())
                    if enabled:
                        setup = (kit/lvs.ROUTED_IO_SETUP).read_text()
                        for device in ('nfet_thkox', 'pfet_thkox'):
                            for number in (1, 2):
                                self.assertIn(f'property "-circuit{number} {device}" parallel disable', setup)

    def test_clean_make_pdk_at_both_versions_and_installed_sram_at_1_1(self):
        self.assertTrue(release.reached('1.2', NEWER_NUMBER), 'The newer kit must reach thick oxide')
        for version, pair in self.pairs.items():
            with self.subTest(version=version):
                source = self.checkout()
                write_kit_marker(source, version, pair)
                self.assertFalse((source/'build').exists())
                # This test explicitly rebuilds over the installed kit.
                installed = self.seed_install(source, writable=('.',))
                self.assertEqual(release.kit_version(installed/'tech'), release.version(version))
                projection = release.Projection(source/'tech')
                modules = 'generators/pcells'
                expected = {p.name for p in (source/modules).glob('*.py') if projection.includes(f'{modules}/{p.name}')}
                self.assertEqual({p.name for p in (installed/modules).glob('*.py')}, expected)
                self.check_inventory_body_modes(installed, projection.version)
                receipts = list((source/'models/lib/v45_receipts').glob('*')) if projection.version >= (4, 5) else []
                installed_receipts = (installed/'models/lib/v45_receipts').glob('*')
                self.assertEqual({path.name: path.read_bytes() for path in installed_receipts},
                                 {path.name: path.read_bytes() for path in receipts})
                if projection.version >= (4, 0):
                    for name in ('models/lib/v40/zpdk45_v40.lib', 'models/lib/v40/zpdk45_v40_corner.lib',
                                 'liberty/v40/zpdk45_v40_tt_1p00V_27C.lib'):
                        self.assertEqual((installed/name).read_bytes(), (source/name).read_bytes(), name)
                    variation = 'tech/variation.json'
                    source_variation = source/variation
                    expected_variation = (
                        canonical_json(project_variation(release.read(source_variation), projection.version))
                        if projection.version >= (6, 0) else source_variation.read_bytes()
                    )
                    self.assertEqual((installed/variation).read_bytes(), expected_variation, variation)
                    probe = ('import sys\nfrom pathlib import Path\nroot = Path.cwd()\nsys.path.insert(0, str(root))\n'
                             'from generators.pcells.zpdk45_pcells import cap_mom_v40, res_poly_hr\n'
                             'for d in (res_poly_hr(W=100, L=500, root=root), '
                             'cap_mom_v40(fingers=2, L=8000, root=root)):\n'
                             '    assert len(d.terminals) == 3 and f".subckt {d.name} " in d.spice()\n')
                    subprocess.run([sys.executable, '-I', '-B', '-c', probe], cwd=installed, check=True)
                if projection.version >= (1, 3):
                    self.assertEqual((installed/release.AC_RANGE).read_bytes(), (source/release.AC_RANGE).read_bytes())
                if version == '1.2':
                    self.check_ac_leaks(installed, projection.version)
                self.assertEqual((installed/'examples/analog/ldo/bench.py').is_file(), projection.version >= (1, 4))
                if version == THIN_RELEASE:
                    self.check_thin_sram(source, installed)
                self.check_required_sram_timing(source, installed, projection)

    def test_receipts_are_sealed_complete_and_bound_to_the_shipped_benches(self):
        from checks.mixed import v45_dnwell_sub as sub
        from generators.mixed import v45_sar10b as sar
        from generators.sram import v45_sram_kib as sram
        def body(record, key='sha256', end=b'\n'):
            rest = {name: value for name, value in record.items() if name != key}
            self.assertEqual(record[key], sha256(canonical_json(rest)[:-1] + end).hexdigest())
            self.assertFalse([name for name in rest if name.startswith('placeholder_for_')])
            return rest
        paths = [release.ROOT/f'models/lib/v45_receipts/{name}_summary.json'
                 for name in ('sar10b', 'sram_kib', 'dnwell_sub')]
        converter, memory, substrate = (body(release.read(path)) for path in paths)
        self.assertEqual([sha256(path.read_bytes()).hexdigest()[:16] for path in paths],
                         ['5f0ebfdb393e3ab4', '9d0104e3d9e488c6', 'f81ab20535883bcf'])
        self.assertEqual([sar.verify(report) or report['corner'] for report in converter['reports']], list(sar.CORNERS))
        self.assertRaisesRegex(ValueError, 'SHA-256', sar.verify, dict(converter['reports'][0], enob_bits=10.5))
        work = self.scratch()
        for kind in ('compile', 'simulate'):
            for record in memory[kind]:
                size = body(record, 'receipt_sha256')['size']
                with self.subTest(kind=kind, size=size):
                    bundle = work/f'{kind}-{size}'
                    sram.publish(kind, size, 'none', bundle)
                    assert_sram_receipt(self, sram.ROOT, bundle, record)
        self.assertEqual([body(record, end=b'')['rc'] for record in memory['fault_controls']], [1]*4)
        self.assertEqual([body(report)['status'] for report in substrate['reports']], ['pass']*7 + ['fail']*2)
        harness = sha256((release.ROOT/'checks/mixed/v45_dnwell_sub.py').read_bytes()).hexdigest()
        for report in substrate['reports']:  # with the ngspice binary that measured the receipts
            inputs = dict(deck=sub.deck(report['fault'], report['psub_v'], report['dnwell_v']), harness_sha256=harness,
                          ngspice_sha256='8d76da808e470f25bd2f419f59c387da03c82a55469809524c2d5eb380b66dbd',
                          omp_thread_limit=1)
            self.assertEqual(report['input_digest'], sha256(canonical_json(inputs)).hexdigest())

    def check_ac_leaks(self, kit, selected):
        expected = {path.relative_to(kit).as_posix() for path in kit.rglob('*') if path.is_file()}
        for name, data, diagnostic in ((release.AC_RANGE, json.dumps({'schema_version': 1, 'release': '1.3'}),
                                        f'{release.AC_RANGE}: range declaration belongs to a later release'),
                                       ('tests/test_thkox_ac_grid.py', '# AC grid test fixture\n',
                                        'tests/test_thkox_ac_grid.py: unexpected installed file')):
            with self.subTest(leaked=name):
                self.assertNotIn(name, expected)
                path = kit/name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(data)
                try:
                    self.assert_inventory_fault(kit, selected, expected, diagnostic)
                    if name == release.AC_RANGE:
                        with self.assertRaisesRegex(ValueError, 'range declaration belongs to a later release'):
                            release.device_contracts(kit)
                finally:
                    path.unlink()
        verify(kit, selected, expected=expected)

    def check_inventory_body_modes(self, kit, selected):
        expected = {path.relative_to(kit).as_posix() for path in kit.rglob('*') if path.is_file()}
        verify(kit, selected, expected=expected)
        marker = kit/'tech/kit.json'
        original = marker.read_bytes()
        document, field = json.loads(original), 'thkox_body_modes'
        oxide = release.reached('1.2', selected)
        if not oxide:
            self.assertNotIn(field, document)
            document[field] = ['tied']
        else:
            del document[field]
        try:
            marker.write_text(json.dumps(document)+'\n')
            with self.assertRaises(InventoryError) as caught:
                verify(kit, selected, expected=expected)
        finally:
            marker.write_bytes(original)
        if not oxide:
            self.assertIn(f'tech/kit.json: {field}: field must be absent', caught.exception.faults)
        else:
            self.assertEqual(caught.exception.faults, [f'tech/kit.json: {field}: missing required field'])
        verify(kit, selected, expected=expected)

    def check_required_sram_timing(self, source, kit, projection):
        selected = projection.version
        self.assertFalse(projection.ownership.required_installed((1, 0), source='sram/liberty'))
        required = projection.ownership.required_installed(selected, source='sram/liberty')
        self.assertEqual(len(required), 8)
        before = {name: (kit/name).read_bytes() for name in required}
        (source/release_source(selected)).rename(source.parent/'withheld-liberty')
        rebuild = make_command(source, 'pdk')
        self.assertNotEqual(rebuild.returncode, 0)
        self.assertIn('libs.ref/zpdk45_sram/liberty/record.json: missing required SRAM timing file', rebuild.stderr)
        self.assertEqual({name: (kit/name).read_bytes() for name in required}, before)

        # A generated expectation without timing still cannot accept the kit.
        for name in required:
            (kit/name).unlink()
        core_files, _ = scan_contents(kit, selected)
        with self.assertRaises(InventoryError) as caught:
            verify(kit, selected, expected=set(core_files))
        self.assertEqual(set(caught.exception.faults), {f'{name}: missing installed file' for name in required})

    def check_thin_sram(self, source, kit):
        expected = expected_files(THIN_NUMBER)
        files = verify(kit, THIN_NUMBER, expected=expected)
        _, views = verify_views(kit)
        for view in views:
            self.assertIn(view.relative_to(kit).as_posix(), files)
        for name in ('devices/nfet_core.json', 'libs.tech/ngspice/zpdk45_hvt.lib'):
            path = kit/name
            original = path.read_bytes()
            path.unlink()
            self.assert_inventory_fault(kit, THIN_NUMBER, expected, f'{name}: missing installed file')
            path.write_bytes(original)
        extra = kit/'extra.txt'
        extra.write_text('unowned content')
        self.assert_inventory_fault(kit, THIN_NUMBER, expected, 'extra.txt: unexpected installed file')
        extra.unlink()
        reader = 'generators/pcells/hvt_rules.py'
        shutil.copyfile(source / reader, kit / reader)
        with self.assertRaises(InventoryError) as caught:
            verify(kit, THIN_NUMBER, expected=expected)
        self.assertIn(reader, {fault.partition(':')[0] for fault in caught.exception.faults})
        self.assertRaisesRegex(ValueError, r'generators/pcells/hvt_rules\.py.*kit version', verify_views, kit)

    def test_decks_and_reference_classes(self):
        for selected, later in ((THIN_NUMBER, False), (NEWER_NUMBER, True)):
            with self.subTest(selected=selected):
                projection = release.Projection(selected=selected)
                self.assertEqual(projection.includes('tech/thkox.json'), later)
                tech = generate.load_tech(projection=projection)
                outputs = generate.render(tech)
                generate.audit(outputs, tech)
                deck = outputs['drc/zpdk45.drc']
                self.assertIn('errors.output("PRJ.VT.1"', deck)
                for token in ('thkox = input(', 'inductor = input(', 'PRJ.THKOX.1'):
                    self.assertEqual(token in deck, later)
                data = lvs.load_tech(selected=selected)
                api = lvs.render_api(data)
                self.assertIn('"nfet_hvt"', api)
                for token in ('"ind_spiral"', 'ind_layer = layout.find_layer', 'thkox = owner.make'):
                    self.assertEqual(token in api, later)
                self.assertEqual('ind_spiral' in lvs.reference_helper(data), later)

    def test_projected_install_and_faults(self):
        kit = self.thin_inputs()
        for name in ('devices/ind_spiral.json', 'devices/thkox', 'tech/thkox.json',
                     'generators/inductor/geometry.py', 'generators/pcells/inductor.py'):
            self.assertFalse((kit/name).exists(), name)
        read = """import sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
from generators.pcells.contracts import load_contracts
from generators.pcells.hvt_rules import load_rules
assert set(load_contracts()) == {'nfet_core', 'pfet_core', 'nfet_hvt', 'pfet_hvt'}
tech = load_rules()
assert tech.rules['PRJ.VT.1']['excluded_layers'] == []
assert not {'inductor', 'thkox'}.intersection(tech.drawings)
"""
        def probe():
            return subprocess.run([sys.executable, '-IB', '-c', read], cwd=kit, capture_output=True, text=True)
        result = probe()
        self.assertEqual(result.returncode, 0, result.stderr)
        hvt = kit/'tech/hvt.json'
        data = json.loads(hvt.read_bytes())
        coverage, = (row for row in data['rules'] if row['kind'] == 'whole_gate_single_marker')
        coverage['device_markers']['var_nmos'] = 'vth'
        hvt.write_text(json.dumps(data))
        bad = probe()
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn('Invalid coverage replacement: PRJ.VT.1', bad.stderr)

    def test_lvs_identity_of_a_relocated_kit_is_independent_of_the_source_version(self):
        kit = self.thin_inputs()
        (kit/'libs.tech').mkdir()
        with patch.object(generate, 'KIT_RELEASE', THIN_NUMBER):
            original = lvs.render_api(lvs.load_tech(kit/'tech'))
        with patch.object(generate, 'KIT_RELEASE', NEWER_NUMBER):
            self.assertEqual(lvs.render_api(lvs.load_tech(kit/'tech')), original)

    def test_inventory_identifies_file_layer_rule_and_device(self):
        kit = self.thin_inputs()
        files, errors = scan_contents(kit, THIN_NUMBER)
        self.assertFalse(errors)
        self.assertIn('tech/rules.json', files)
        name = 'devices/ind_spiral.json'
        shutil.copyfile(release.ROOT/name, kit/name)
        cached = 'generators/pcells/__pycache__/inductor.cpython-312.pyc'
        (kit/cached).parent.mkdir(exist_ok=True)
        (kit/cached).write_bytes(b'')
        future_major, future_minor = release.version(FUTURE)
        layer_release = f'v{future_major}.{max(10, future_minor)}'
        for filename, key, row in [('layers', 'layers', {'name': 'future_layer', 'release': layer_release}),
                                   ('rules', 'rules', {'id': 'FUTURE.1', 'applies_from': f'v{FUTURE}'})]:
            path = kit/'tech'/(filename+'.json')
            data = json.loads(path.read_bytes())
            data[key].append(row)
            path.write_text(json.dumps(data))
        (kit/'devices/planted.json').write_text(json.dumps(dict(name='later_device', release=FUTURE)))
        number, = [number for number, layer in release.Projection(selected=THIN_NUMBER).excluded_gds.items()
                   if layer == 'inductor']
        (kit/'foreign.gds').write_bytes(struct.pack('>HBBH', 6, 13, 2, number))
        _, errors = scan_contents(kit, THIN_NUMBER)
        for label in (name, cached, 'future_layer', 'FUTURE.1', 'later_device', 'foreign.gds: inductor'):
            self.assertIn(label, '\n'.join(errors))

    def test_inventory_compares_installed_body_modes_with_source_projection(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = self.copy_device_contracts(root/'deferred')
        option = source/release.LAYOUT_OPTION
        option.write_text(json.dumps(dict(release.read(option), release=FUTURE)))
        cases = (
            ('selected', release.Projection(selected=NEWER_NUMBER), ['tied', 'separate'], ['separate', 'tied']),
            ('tied-only', release.Projection(source/'tech', NEWER_NUMBER), ['tied'], ['tied', 'separate']),
            ('oxide-free', release.Projection(selected=THIN_NUMBER), None, None))
        field = 'thkox_body_modes'
        for name, projection, modes, wrong_order_or_list in cases:
            with self.subTest(selection=name):
                kit = root/name
                pdk.install_inputs(kit, projection)
                marker = kit/'tech/kit.json'
                original = release.read(marker)

                def faults():
                    return scan_contents(kit, projection.version, expected_projection=projection)[1]

                self.assertEqual(faults(), [])
                without_modes = original.copy()
                without_modes.pop(field, None)
                if modes is None:
                    self.assertNotIn(field, original)
                    edits = [(original | {field: value}, 'field must be absent') for value in (['tied'], None)]
                else:
                    self.assertEqual(original[field], modes)
                    edits = [(without_modes, 'missing required field')]
                    edits.extend((original | {field: value}, f'expected {modes!r}, got {value!r}')
                                 for value in (wrong_order_or_list, [*modes, 'tied'], 'tied', None))
                for document, diagnostic in edits:
                    with self.subTest(diagnostic=diagnostic):
                        marker.write_text(json.dumps(document))
                        self.assertIn(f'tech/kit.json: {field}: {diagnostic}', faults())

    def test_current_claims_match_the_selected_kit(self):
        from checks.run_all import CHECKS, render
        from docs.guide import generate_reference
        from models.fit import limits
        active = release.includes('devices/ind_spiral.json')
        later_checks = {'models/inductor', 'examples/tank', 'models/thkox', 'models/thkox/installed'}
        self.assertEqual(later_checks & CHECKS.keys(), later_checks if active else set())
        self.assertIn('kit/inventory', CHECKS)
        rows = [dict(name=name, status='not run', counts={}) for name in CHECKS]
        table = render(rows, 0, 1)
        for label in ('Spiral inductor:', 'Passive LC tank:', 'Nominal thick-oxide thresholds'):
            self.assertEqual(label in table, active)
        pages = generate_reference.render()
        for device in ('nfet_thkox', 'pfet_thkox', 'ind_spiral'):
            self.assertEqual('## '+device in pages['devices.md'].splitlines(), active)
        for page, item in [('models.md', 'zpdk45_inductor.lib'), ('layers.md', 'inductor'), ('layers.md', 'thkox')]:
            table = '\n'.join(line for line in pages[page].splitlines() if line.startswith('|'))
            self.assertEqual(item in table, active, (page, item))
        text = limits.render()
        self.assertEqual('## Thick-oxide transistors' in text, active)
        self.assertEqual('## Thick-oxide layout' in text, active)
        self.assertEqual(text.count('cannot be used with it.'), 0 if active else 1)
        paragraphs = (' '.join(paragraph.split()) for paragraph in text.split('\n\n'))
        spiral_paragraphs = [paragraph for paragraph in paragraphs if paragraph.startswith('The square spiral ')]
        self.assertEqual(len(spiral_paragraphs), int(active))
        if active:
            spiral = spiral_paragraphs[0]
            self.assertIn('The `typ`, `high` and `low` sections of `zpdk45_inductor.lib` '
                          'use the same nominal resistance and inductance.', spiral)
            self.assertIn('The passive library `zpdk45_passive.lib` does not define `ind_spiral`.', spiral,
                          'The spiral limits must say that the passive library omits ind_spiral.')
            self.assertIn('The spiral has no characterized process corners.', spiral,
                          'The spiral limits must qualify the lack of corners as characterized process corners.')
            self.assertIn("The extractor's formula for a right-angle metal10 bend adds "
                '2·ln(2) − 1 = 0.38629 squares. The extractor gave 0.38629 squares on the ' '1.2 µm bend coupon.',
                spiral, 'The spiral limits must tie the extractor formula to a right-angle metal10 bend '
                'and give the separate coupon result.')

    def test_limits_bend_coupon_excess_matches_measurement(self):
        page = ' '.join((pdk.ROOT / 'docs/limits.md').read_text().split())
        if not release.includes('devices/ind_spiral.json'):
            self.assertNotIn('1.2 µm bend coupon.', page)
            return

        # Recorded bend result from examples/inductor/coupon/measure.py with KLayout 0.30.7.
        native_ohm, counted_ohm = 1.5115888308335965, 1.5
        sheet_ohm_per_square = 0.03
        measured = f'{(native_ohm - counted_ohm) / sheet_ohm_per_square:.5f}'

        def check_figure(text):
            figures = re.findall(r'The extractor gave (\d+\.\d{5}) squares on the 1\.2 µm bend coupon\.', text)
            self.assertEqual(len(figures), 1, 'Expected one five-place bend coupon figure in docs/limits.md.')
            stated, = figures
            self.assertEqual(stated, measured, f'docs/limits.md gives {stated} squares for the bend coupon. '
                             f'The coupon measured {measured} squares.')

        check_figure(page)
        wrong_page = page.replace(f'The extractor gave {measured} squares', 'The extractor gave 0.38630 squares')
        self.assertRaisesRegex(AssertionError, r'0\.38630.*measured 0\.38629 squares', check_figure, wrong_page)


class SramReleaseSealTests(SharedKitFixture, unittest.TestCase):
    def test_sram_area_and_status_handoff_at_5_5(self):
        root = self.checkout(writable=('sram/liberty_v55',))
        marker = write_kit_marker(root, '5.5', ('5.0', '5.5'))
        result = make_command(root, 'pdk')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        kit = root/'build/pdk'
        names = ('sram/timing', 'sram/timing/samples')
        digests = input_digests(root, names, marker=marker.read_bytes())
        self.assertEqual(digests.keys(), set(names))
        for digest in digests.values():
            self.assertRegex(digest, r'^kit:[0-9a-f]{64}$')
        selected = marker.read_bytes()
        write_kit_marker(root, '5.0', ('5.0', '5.5'))
        self.assertEqual(input_digests(root, names, marker=selected), digests)
        marker.write_bytes(selected)
        self.check_sram_lef_area_guard(kit)
        view = next((root/'sram/liberty_v55').glob('*.lib'))
        original = view.read_bytes()
        view.write_bytes(original + b'\n')
        changed = input_digests(root, names)
        self.assertEqual(changed.keys(), digests.keys())
        self.assertTrue(all(changed[name] != digests[name] for name in names))
        view.write_bytes(original)

        installed = kit/INSTALLED
        record = (installed/'record.json').read_bytes()
        with patch('generators.sram.install.release_source', return_value='sram/liberty'):
            self.assertRaisesRegex(ValueError, 'missing area', install_views, kit)
        self.assertEqual((installed/'record.json').read_bytes(), record)
        legacy = root/'sram/liberty'
        sources = {'ZPDK45_SRAM_4X2': legacy}
        self.assertRaisesRegex(ValueError, 'missing area', install_family, kit, sources)
        self.assertEqual((installed/'record.json').read_bytes(), record)
        install_family(kit, {'ZPDK45_SRAM_4X2': view.parent})
        self.assertEqual((installed/'record.json').read_bytes(), record)
        for version in ('4.5', '5.0'):
            with self.subTest(version=version):
                write_kit_marker(kit, version, ('4.5', '5.0'))
                install_family(kit, sources)
                self.assertEqual({p.name: p.read_bytes() for p in installed.iterdir()},
                                 {p.name: p.read_bytes() for p in legacy.iterdir()})

    def check_sram_lef_area_guard(self, kit):
        target = (kit/INSTALLED).parent
        lef, = (target/'lef').glob('*.lef')
        original = lef.read_text()
        line, multiline = 'SIZE 32.68 BY 40.215 ;', 'SiZe\n 32.68 bY # unused SIZE 1 BY 1 ;\n 40.215 ;'
        lef.write_text(original.replace(line, multiline))
        with localcontext(Context(prec=7)):
            check_sram_liberty_areas(kit, target)
        end_pin = ('PIN END\n    DIRECTION INPUT ;\n    PORT\n      LAYER metal4 ;\n'
                   '      RECT 0.35 -0.49 0.49 -0.35 ;\n    END\n  END END')
        lef.write_text(original.replace(line, f'{line}\n  {end_pin}'))
        check_sram_liberty_areas(kit, target)
        for replacement in ('', f'{line}\n  {line}', f'{line}\n  size 40 BY 50 ;',
                            f'pin DECOY\n  {line}\nend DECOY', f'{line}\n  {end_pin}\n  SIZE 40 BY 50 ;'):
            lef.write_text(original.replace(line, replacement))
            self.assertRaisesRegex(ValueError, 'expected one LEF SIZE', check_sram_liberty_areas, kit, target)
        for timing in ('TIMING\n  END TIMING', 'timing\n    FROMPIN CLK ;\n    TOPIN DOUT[0] ;\n  end timing'):
            lef.write_text(original.replace(line, f'{line}\n  {timing}\n  SIZE 40 BY 50 ;'))
            self.assertRaisesRegex(ValueError, 'Unsupported LEF macro TIMING', check_sram_liberty_areas, kit, target)
        for size in ('32.68024 BY 40.214705', '32.855655 BY 40',
                     '32.680000000000000000000000000001 BY 40.215', '32.679999999999999999999999999999 BY 40.215'):
            lef.write_text(original.replace(line, f'SIZE {size} ;'))
            with self.subTest(size=size), self.assertRaisesRegex(ValueError, 'LEF SIZE.*database units'):
                check_sram_liberty_areas(kit, target)
        wrong_size = original.replace(line, 'SIZE\n 40 BY 50 ;')
        lef.write_text(wrong_size)
        self.assertRaisesRegex(ValueError, 'area .* differs', check_sram_liberty_areas, kit, target)
        lef.write_text(wrong_size.replace('END LIBRARY', f'macro OTHER\n  {line}\nend OTHER\nEND LIBRARY'))
        self.assertRaisesRegex(ValueError, 'expected one LEF MACRO', check_sram_liberty_areas, kit, target)
        lef.write_text(original)


class InstalledKitImportTests(unittest.TestCase):
    """The installed kit ships partial checks and models.fit trees that must not shadow the source."""

    SCRIPT_HEADER = "import json\nfrom pathlib import Path\nimport sys\n"
    KIT_PATH = "sys.path.insert(0, sys.argv[1])\n"
    COMMON = SCRIPT_HEADER + KIT_PATH + """\
import checks.common as common
print(json.dumps({'file': str(Path(common.__file__).resolve()), 'root': str(common.ROOT),
                  'build': str(common.BUILD)}))
"""

    FIT = SCRIPT_HEADER + KIT_PATH + """\
import checks.common
import models.fit.thkox.inputs as inputs
from generators.pcells import zpdk45_pcells as api
print(json.dumps({'inputs': str(Path(inputs.__file__).resolve()), 'api': str(Path(api.__file__).resolve())}))
"""

    def run_script(self, script, *args):
        result = subprocess.run([sys.executable, '-IB', '-c', script, *map(str, args)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def put(self, base, name, text=''):
        path = Path(base)/name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def put_source_markers(self, root, text):
        for name in ('Makefile', 'tech/kit.json', 'generators/klayout/release.py'):
            self.put(root, name)
        self.put(root, 'checks/common.py', text)

    def fixture_root(self, name):
        return Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()/name

    def assert_common_checkout(self, kit, root):
        seen = self.run_script(self.COMMON, kit)
        self.assertEqual(seen, {'file': str(kit/'checks/common.py'), 'root': str(root),
                                'build': str(root/'build/checks')})

    def test_checks_common_in_the_build_kit_reports_the_checkout_as_root(self):
        text = (release.ROOT/'checks/common.py').read_text()
        root = self.fixture_root('checkout')
        self.put_source_markers(root, text)
        kit = root/'build/pdk'
        self.put(kit, 'checks/common.py', text)
        self.assert_common_checkout(kit, root)
        self.assertFalse((kit/'build').exists(), 'Loading the kit copy must not write inside the kit')
        self.assertEqual(list(kit.rglob('__pycache__')), [])

    def test_checks_common_in_a_relocated_kit_keeps_its_own_root(self):
        text = (release.ROOT/'checks/common.py').read_text()
        kit = self.fixture_root('pdk')
        self.put(kit, 'checks/common.py', text)
        seen = self.run_script(self.COMMON, kit)
        self.assertEqual(seen['root'], str(kit))
        self.assertEqual(seen['build'], str(kit/'build/checks'))

    def test_checks_common_in_a_kit_inside_an_unrelated_build_pdk_keeps_its_own_root(self):
        text = (release.ROOT/'checks/common.py').read_text()
        consumer = self.fixture_root('consumer')
        self.put(consumer, 'Makefile')
        self.put(consumer, 'checks/common.py', 'dummy = 1\n')
        kit = consumer/'build/pdk'
        self.put(kit, 'checks/common.py', text)
        self.assert_common_checkout(kit, kit)
        # Makefile and an identical common.py alone do not make the parent a ZPDK45 checkout.
        self.put(consumer, 'checks/common.py', text)
        self.assertEqual(self.run_script(self.COMMON, kit)['root'], str(kit))
        self.assertFalse((consumer/'build/checks').exists())

    def test_models_fit_in_the_kit_still_finds_the_source_modules(self):
        common = (release.ROOT/'checks/common.py').read_text()
        init = (release.ROOT/'models/fit/__init__.py').read_text()
        root = self.fixture_root('checkout')
        self.put_source_markers(root, common)
        self.put(root, 'models/fit/__init__.py', init)
        for name in ('__init__', 'inputs'):
            self.put(root, f'models/fit/thkox/{name}.py')
        kit = root/'build/pdk'
        self.put(kit, 'checks/common.py', common)
        self.put(kit, 'models/fit/__init__.py', init)
        for name in ('__init__', 'zpdk45_pcells'):
            self.put(kit, f'generators/pcells/{name}.py')
        seen = self.run_script(self.FIT, kit)
        self.assertEqual(Path(seen['inputs']), root/'models/fit/thkox/inputs.py')
        self.assertEqual(Path(seen['api']), kit/'generators/pcells/zpdk45_pcells.py')
        self.assertFalse((kit/'build').exists())
        self.assertEqual(list(kit.rglob('__pycache__')), [])

    ENTRY_POINTS = SCRIPT_HEADER + """\
import checks.common
import checks.pcells.thkox
import checks.pex.layout_ports.check
import checks.pex.layout_ports.fixtures
import generators.pcells.mos
import generators.pex.layout_ports
import models.fit.thkox
names = {'common': 'checks.common', 'fixtures': 'checks.pex.layout_ports.fixtures',
         'mos': 'generators.pcells.mos', 'ports': 'generators.pex.layout_ports', 'thkox': 'models.fit.thkox'}
seen = {key: str(Path(sys.modules[name].__file__).resolve()) for key, name in names.items()}
seen.update(root=str(checks.common.ROOT), build=str(checks.common.BUILD))
print(json.dumps(seen))
"""

    def test_real_entry_points_resolve_the_kit_and_the_checkout_from_a_clean_interpreter(self):
        root = release.ROOT.resolve()
        kit = root/'build/pdk'
        if not (kit/'checks/common.py').is_file() or \
                (kit/'checks/common.py').read_bytes() != (root/'checks/common.py').read_bytes():
            self.skipTest('build/pdk is absent or stale; run make pdk')
        before = sorted(path.relative_to(kit) for path in kit.rglob('*'))
        env = {key: value for key, value in os.environ.items() if key != 'PYTHONPATH'}
        env.update(PYTHONDONTWRITEBYTECODE='1', PYTHONPATH=os.pathsep.join([str(kit), str(root)]))
        with tempfile.TemporaryDirectory() as folder:
            result = subprocess.run([sys.executable, '-c', self.ENTRY_POINTS], cwd=folder, env=env,
                                    capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = json.loads(result.stdout)
        self.assertEqual(seen['root'], str(root))
        self.assertEqual(seen['build'], str(root/'build/checks'))
        self.assertEqual(Path(seen['common']), kit/'checks/common.py')
        self.assertEqual(Path(seen['fixtures']), kit/'checks/pex/layout_ports/fixtures.py')
        self.assertEqual(Path(seen['mos']), kit/'generators/pcells/mos.py')
        self.assertEqual(Path(seen['ports']), kit/'generators/pex/layout_ports.py')
        self.assertEqual(Path(seen['thkox']), root/'models/fit/thkox/__init__.py')
        self.assertFalse((kit/'build').exists(), 'Importing the entry points must not write inside the kit')
        self.assertEqual(sorted(path.relative_to(kit) for path in kit.rglob('*')), before)
