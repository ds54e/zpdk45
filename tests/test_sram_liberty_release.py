# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Regenerate and publish the SRAM release frame with synthetic values."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import asdict
import json
from pathlib import Path
import re
from shutil import copytree
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from checks.sram.timing import check as timing
from generators.digital.flow.scripts import quote
from generators.digital.library import LIBERTY_PATH, read
from generators.digital.liberty.config import CORNERS
from generators.digital.liberty.record import digest
from generators.sram import install
from generators.sram.contract import load_contract, resolve_member
from generators.sram.liberty_release import (
    SYNTHETIC, _measurement_shard, evidence_record, read_release_pairs, regenerate_release, release_record,
)
from generators.sram.timing import liberty, sweep
from generators.sram.timing.liberty import library_name
from tests.hvt_fit_fixture import FixtureHang, run_thread_fixture, wait_for_event, wait_for_future

# Keep the reader and rebuild guards. Their enclosing test took 7.734 s.
REBUILD_EVENT_SECONDS = 30
REBUILD_FUTURE_SECONDS = 40
# Five loaded installed-reader and rebuild runs took up to 4.827 s through teardown.
REBUILD_FIXTURE_SECONDS = 14.5


class SramLibertyRelease(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.contract = load_contract()
        build = timing.ROOT / 'build'
        build.mkdir(exist_ok=True)
        cls.work = Path(cls.enterClassContext(TemporaryDirectory(prefix='sram-release-', dir=build)))
        cls.fixture = cls.work / 'fixture'
        cls.measurements = timing._write_fixtures(cls.fixture, cls.contract)
        cls.source = cls.work / 'synthetic-release'
        timing._write_synthetic_release(cls.source, cls.fixture, cls.measurements, cls.contract)
        cls.original_kit = cls.work / 'original'
        timing._release_kit(cls.original_kit)
        install._install_views(cls.original_kit, cls.source, provenance=SYNTHETIC)

    def setUp(self):
        work = Path(self.enterContext(TemporaryDirectory(dir=self.work)))
        self.kit = copytree(self.original_kit, work / 'relocated kit')
        self.release = copytree(self.source, work / 'candidate')
        self.library = self.kit / self.contract.data['library']
        self.loader = self.kit / 'libs.tech/openroad/zpdk45_sram.tcl'
        self.receipt = self.release / 'record.json'
        self.early = library_name(self.contract, 'tt', 'min') + '.lib'
        self.late = library_name(self.contract, 'tt', 'max') + '.lib'
        self.slow = library_name(self.contract, 'ss', 'min') + '.lib'

    def record(self):
        return json.loads(self.receipt.read_bytes())

    def write_record(self, record):
        self.receipt.write_text(json.dumps(record), encoding='utf-8')

    def snapshot(self):
        return {path.relative_to(self.kit): digest(path.read_bytes())
                for path in [self.loader, *self.library.rglob('*')] if path.is_file()}

    def refused(self, message, *, shipped=False, source=None):
        before = self.snapshot()
        source = self.release if source is None else source
        with self.assertRaisesRegex(ValueError, re.escape(message)):
            if shipped:
                with patch.object(install, '_RELEASE_SOURCE', source):
                    install.install_views(self.kit)
            else:
                install._install_views(self.kit, source, provenance=SYNTHETIC)
        self.assertEqual(self.snapshot(), before)

    def replace_view(self, name, raw):
        record = self.record()
        binding = next(entry for entry in record['files'] if entry['filename'] == name)
        binding['sha256'] = digest(raw)
        (self.release / name).write_bytes(raw)
        self.write_record(record)

    def test_regenerates_every_fixture_view_and_installs_a_relocatable_set(self):
        record = self.record()
        self.assertEqual(record['provenance'], SYNTHETIC)
        self.assertEqual(record['contract_sha256'], self.contract.sha256)
        self.assertEqual(record['units'], dict(time='ns', slew='ps', load='fF', voltage='V',
                                               temperature='degC'))
        record['files'].reverse()
        record['values']['tt']['min']['tables'].reverse()
        rendered = regenerate_release(record, contract=self.contract)
        installed = self.library / 'liberty'
        pairs = read_release_pairs(installed, self.contract, provenance=SYNTHETIC)
        self.assertEqual(set(pairs), CORNERS.keys())
        self.assertEqual(len(rendered), 6)
        for corner, pair in pairs.items():
            self.assertEqual(tuple(path.name for path in pair),
                             tuple(library_name(self.contract, corner, view) + '.lib'
                                   for view in ('min', 'max')))
            for path in pair:
                self.assertEqual(path.read_bytes(), rendered[path.name])
                self.assertEqual(path.read_bytes(), (self.fixture / path.name).read_bytes())
        self.assertEqual((installed / 'record.json').read_bytes(), self.receipt.read_bytes())
        loader = self.loader.read_text(encoding='ascii')
        self.assertNotIn(str(self.original_kit), loader)
        self.assertNotIn(str(self.kit), loader)
        self.assertIn(f'libs.ref/zpdk45_sram/lef/{record["master"]}.lef', loader)

    def test_shipped_path_refuses_synthetic_release_and_legacy_fixture(self):
        for source in (self.release, self.fixture):
            with self.subTest(source=source.name):
                self.refused("record.json: expected measured provenance, got 'synthetic-fixture'",
                             shipped=True, source=source)
        with self.assertRaisesRegex(ValueError, 'expected measured provenance'):
            install.verify_views(self.kit)

    def test_loader_authenticates_both_pairs_before_any_liberty_read(self):
        macro = self.library / 'liberty'
        standard = read(self.kit / LIBERTY_PATH)
        script = self.kit.parent / 'load.tcl'
        script.write_text('proc read_liberty {flag path} { puts "$flag [file tail $path]" }\n'
                          f'source {quote(self.loader)}\nzpdk45::load_sram [lindex $argv 0]\n')

        def load(corner):
            return subprocess.run(['tclsh', str(script), corner], cwd=self.kit.parent,
                                  capture_output=True, text=True, timeout=30)

        for corner in CORNERS:
            with self.subTest(corner=corner):
                result = load(corner)
                self.assertEqual(result.returncode, 0, result.stderr)
                macro_pair = tuple(macro / (library_name(self.contract, corner, view) + '.lib')
                                   for view in ('min', 'max'))
                self.assertEqual(result.stdout.splitlines(),
                                 [f'-{view} {path.name}' for pair in (standard.timing(corner), macro_pair)
                                  for view, path in zip(('min', 'max'), pair, strict=True)])

        for pair in ((macro / self.early, macro / self.late), standard.timing('tt')):
            early, late = pair
            with self.subTest(pair=early.name):
                original = early.read_bytes(), late.read_bytes()
                early.write_bytes(original[1])
                late.write_bytes(original[0])
                result = load('tt')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f'{early}: SHA-256 differs from record.json', result.stderr)
                self.assertEqual(result.stdout, '')
                early.write_bytes(original[0])
                late.unlink()
                result = load('tt')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f'{late}: missing Liberty view', result.stderr)
                self.assertEqual(result.stdout, '')
                late.write_bytes(original[1])

        early = macro / self.early
        original = early.read_bytes()
        for text in (
                'library (example) { zpdk45_view : "power_only"; }',
                '/* Wrapped fixture */ library (example) { cell (macro) { '
                'ff (/* state */ IQ, IQN) { clocked_on : "CLK"; next_state : "IQ"; } } }'):
            with self.subTest(power_view=text):
                early.write_text(text, encoding='ascii')
                result = load('tt')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('SRAM power-only Liberty cannot be used for timing or synthesis', result.stderr)
                self.assertEqual(result.stdout, '')
        early.write_bytes(original)

    def test_absent_release_drops_existing_timing_and_loader(self):
        for path in self.release.iterdir():
            path.unlink()
        # Optional staging is still available to core-only fixtures.
        install._install_views(self.kit, self.release, provenance=install.MEASURED)
        self.assertFalse((self.library / 'liberty').exists())
        self.assertFalse(self.loader.exists())
        contract, views = install.verify_views(self.kit)
        self.assertEqual(contract.sha256, self.contract.sha256)
        self.assertEqual(len(views), 5)

    def test_cleanup_failure_keeps_backup_after_removing_the_release(self):
        absent = self.release.with_name('absent')
        before = self.snapshot()
        (self.library / 'gds').chmod(0o555)
        self.assertEqual(install._install_views(self.kit, absent, provenance=install.MEASURED),
                         self.library)
        self.assertFalse((self.library / 'liberty').exists())
        self.assertFalse(self.loader.exists())
        install.verify_views(self.kit)
        backup, = self.library.parent.glob('.sram-views-*')
        for path, sha256 in before.items():
            with self.subTest(path=path):
                saved = (backup / 'previous-loader' if path == self.loader.relative_to(self.kit)
                         else backup / 'previous' / path.relative_to(self.contract.data['library']))
                self.assertTrue(saved.is_file(), f'Backup is missing {path}')
                self.assertEqual(digest(saved.read_bytes()), sha256)

    @staticmethod
    def verify_synthetic_pairs(directory, contract, *, provenance):
        return read_release_pairs(directory, contract, provenance=SYNTHETIC)

    def test_verify_refuses_either_half_of_a_release(self):
        loader = self.loader.read_bytes()
        self.loader.unlink()

        with self.subTest(missing='loader'), \
                patch.object(install, 'read_release_pairs', self.verify_synthetic_pairs):
            with self.assertRaisesRegex(ValueError, r'zpdk45_sram\.tcl: missing.*liberty'):
                install.verify_views(self.kit)

        self.loader.write_bytes(loader)
        shutil.rmtree(self.library / 'liberty')
        with self.subTest(missing='liberty'):
            with self.assertRaisesRegex(ValueError, r'liberty: missing.*zpdk45_sram\.tcl'):
                install.verify_views(self.kit)

    def test_verify_refuses_altered_loader_or_missing_technology_lef(self):
        with patch.object(install, 'read_release_pairs', self.verify_synthetic_pairs):
            install.verify_views(self.kit)
            loader = self.loader.read_bytes()
            self.loader.write_bytes(b'')
            with self.subTest(damage='empty loader'):
                with self.assertRaisesRegex(ValueError, r'zpdk45_sram\.tcl: bytes differ'):
                    install.verify_views(self.kit)

            self.loader.write_bytes(loader)
            technology_lef = 'libs.tech/lef/zpdk45.tech.lef'
            (self.kit / technology_lef).unlink()
            with self.subTest(damage='missing technology LEF'):
                with self.assertRaisesRegex(ValueError, re.escape(technology_lef) + ': missing'):
                    install.verify_views(self.kit)

    def test_verify_refuses_damaged_technology_lef(self):
        name = 'libs.tech/lef/zpdk45.tech.lef'
        lef = self.kit / name
        original = lef.read_bytes()
        changed = original.replace(b'  DIRECTION HORIZONTAL ;\n', b'  DIRECTION VERTICAL ;\n', 1)
        self.assertNotEqual(changed, original)
        with patch.object(install, 'read_release_pairs', self.verify_synthetic_pairs):
            install.verify_views(self.kit)
            for damage, raw in (('empty', b''), ('changed routing direction', changed)):
                with self.subTest(damage=damage):
                    lef.write_bytes(raw)
                    with self.assertRaisesRegex(ValueError, re.escape(name) + ': bytes differ'):
                        install.verify_views(self.kit)

    def test_refuses_partial_source_release(self):
        record = self.receipt.read_bytes()
        self.receipt.unlink()
        with self.subTest(missing='record'):
            self.refused('record.json: missing or not a regular file', shipped=True)

        self.receipt.write_bytes(record)
        for view in self.release.glob('*.lib'):
            view.unlink()
        with self.subTest(missing='views'):
            self.refused(f'{self.early}: missing or not a regular file', shipped=True)

    def test_refuses_dangling_release_path_components(self):
        parent = self.release.parent
        for name, rest in (('linked-liberty', '.'), ('linked-sram', 'liberty'),
                           ('linked-root', 'sram/liberty')):
            with self.subTest(component=name):
                link = parent / name
                link.symlink_to(parent / 'missing', target_is_directory=True)
                self.refused(f'{name}: symbolic links are unsafe in an SRAM Liberty path',
                             shipped=True, source=link / rest)

    def test_refuses_regular_files_in_release_directory_path(self):
        parent = self.release.parent
        for name, rest in (('file-liberty', '.'), ('file-sram', 'liberty'),
                           ('file-root', 'sram/liberty')):
            with self.subTest(component=name):
                file = parent / name
                file.touch()
                self.refused(f'{name}: expected a regular SRAM Liberty directory',
                             shipped=True, source=file / rest)

    def test_inventory_checks(self):
        path = self.release / self.early
        raw = path.read_bytes()
        path.unlink()
        self.refused(f'{self.early}: missing or not a regular file')
        path.symlink_to(self.fixture / self.early)
        self.refused(f'{self.early}: symbolic links are unsafe')
        path.unlink()
        path.write_bytes(raw)
        extra = self.release / 'extra.lib'
        extra.write_bytes(raw)
        self.refused('extra.lib: unexpected SRAM Liberty entry')

    def test_binding_checks(self):
        original = self.receipt.read_bytes()
        for name in (f'../{self.early}', f'/{self.early}'):
            with self.subTest(name=name):
                record = json.loads(original)
                record['files'][0]['filename'] = name
                self.write_record(record)
                self.refused(f'unsafe filename {name!r}')

        record = json.loads(original)
        record['files'].pop(0)
        self.write_record(record)
        self.refused('missing SRAM Liberty bindings tt/min')

        record = json.loads(original)
        record['files'].append(record['files'][0].copy())
        self.write_record(record)
        self.refused('duplicate tt/min binding')

        record = json.loads(original)
        record['files'][0]['filename'], record['files'][1]['filename'] = self.late, self.early
        self.write_record(record)
        self.refused(f'tt/min binding expects {self.early}, got {self.late}')

    def test_stale_metadata_and_handoff_hashes(self):
        original = self.receipt.read_bytes()
        for field, replacement in (
            ('contract_sha256', '0' * 64),
            ('master', 'OTHER_SRAM'),
            ('grid', dict(name='final', slews_ps=[1], loads_ff=[2])),
            ('corners', {}),
            ('units', {**json.loads(original)['units'], 'time': 'ps'}),
        ):
            with self.subTest(field=field):
                record = json.loads(original)
                record[field] = replacement
                self.write_record(record)
                self.refused(f'stale or invalid SRAM Liberty {field}')
        for field in ('freeze_sha256', 'collection_sha256'):
            with self.subTest(field=field):
                record = json.loads(original)
                record[field] = 'invalid'
                with self.assertRaisesRegex(ValueError, f'invalid {field} SHA-256'):
                    regenerate_release(record, contract=self.contract)

    def test_refuses_unsupported_writer_units_by_name(self):
        record = self.record()
        for field, unit in (('time', 'ps'), ('slew', 'ns'), ('load', 'pF'),
                            ('capacitance', 'fF'), ('voltage', 'mV'), ('temperature', 'K')):
            with self.subTest(unit=field), patch.object(liberty, f'_{field.upper()}_UNIT', unit):
                reason = f'SRAM Liberty {field} unit {unit!r} is unsupported'
                with self.assertRaisesRegex(ValueError, re.escape(reason)):
                    release_record(self.measurements, contract=self.contract,
                                   freeze_sha256=record['freeze_sha256'],
                                   collection_sha256=record['collection_sha256'])

    def test_refuses_unsupported_record_units_by_name(self):
        original = self.receipt.read_bytes()
        for field, unit in (('time', 'ps'), ('slew', 'ns'), ('load', 'pF'),
                            ('voltage', 'mV'), ('temperature', 'K')):
            with self.subTest(unit=field):
                record = json.loads(original)
                record['units'][field] = unit
                self.write_record(record)
                self.refused(f'stale or invalid SRAM Liberty units.{field}')

    def test_refuses_altered_bytes_with_original_and_fresh_hashes(self):
        path = self.release / self.early
        modified = path.read_bytes() + b'\n'
        path.write_bytes(modified)
        self.refused(f'{self.early}: SHA-256 differs from record.json')
        self.replace_view(self.early, modified)
        self.refused(f'{self.early}: tt/min: bytes differ from regenerated record.json values')

    def test_refuses_swapped_views_with_fresh_hashes(self):
        early, late = ((self.release / name).read_bytes() for name in (self.early, self.late))
        self.replace_view(self.early, late)
        self.replace_view(self.late, early)
        self.refused(f'{self.early}: tt/min: Expected SRAM library {Path(self.early).stem}')

    def test_refuses_wrong_corner_and_view_with_matching_library_name_and_hash(self):
        for name, reason in (
            (self.slow, 'SRAM library nom_voltage'),
            (self.late, 'bytes differ from regenerated record.json values'),
        ):
            with self.subTest(name=name):
                raw = (self.release / name).read_bytes()
                renamed = raw.replace(Path(name).stem.encode(), Path(self.early).stem.encode(), 1)
                self.assertNotEqual(raw, renamed)
                self.replace_view(self.early, renamed)
                self.refused(f'{self.early}: tt/min: {reason}')

    def test_refuses_malformed_and_unordered_values_by_name(self):
        record = self.record()
        del record['values']['tt']['min']['clock_limits']['minimum_period']
        with self.assertRaisesRegex(ValueError, r'Clock limits: missing .*minimum_period'):
            regenerate_release(record, contract=self.contract)

        record = self.record()
        early = record['values']['tt']['min']
        early['clock_limits']['minimum_period'] = 2.0
        with self.assertRaisesRegex(ValueError, 'minimum_period: min exceeds max'):
            regenerate_release(record, contract=self.contract)

        record = self.record()
        entries = record['values']['tt']['min']['tables']
        for kind in ('cell_rise', 'rise_transition', 'rise_constraint'):
            with self.subTest(kind=kind):
                entry = next(entry for entry in entries if kind in entry['tables'])
                row = entry['tables'][kind][0]
                value = row[0]
                row[0] = float('nan')
                label = re.escape(f'{kind}[0,0]')
                with self.assertRaisesRegex(ValueError, label + ': expected a finite time in ns'):
                    regenerate_release(record, contract=self.contract)
                row[0] = 2.0
                with self.assertRaisesRegex(ValueError, label + ': min (?:delay )?exceeds max'):
                    regenerate_release(record, contract=self.contract)
                row[0] = value
                table = entry['tables'].pop(kind)
                with self.assertRaisesRegex(ValueError, rf'tables: missing .*{kind}'):
                    regenerate_release(record, contract=self.contract)
                entry['tables'][kind] = table

    def test_failed_loader_publish_restores_kit(self):
        before = self.snapshot()
        rename = Path.rename

        def fail_loader(source, destination):
            if source.name == 'new-loader':
                raise OSError('failed to publish loader')
            return rename(source, destination)

        with patch.object(Path, 'rename', autospec=True, side_effect=fail_loader):
            with self.assertRaisesRegex(OSError, 'failed to publish loader'):
                install._install_views(self.kit, self.release, provenance=SYNTHETIC)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(list(self.library.parent.glob('.sram-views-*')), [])


def synthetic_collection(root, contract):
    """Build explicitly synthetic 8a-shaped receipts without running a simulator."""
    from collections import defaultdict
    from checks.sram.timing.samples import summarize
    from generators.sram.timing.stimulus import ports_by_role, word_bits

    jobs = root / '8a-jobs'
    collected = root / '8a-collected'
    jobs.mkdir(parents=True)
    collected.mkdir()
    version = '44.2'
    lock = digest(b'synthetic tool lock')
    tool = dict(ngspice_version=version, lock_sha256=lock)
    following = contract.data['version'] != 1
    components = ('circuit', 'layout', 'loads', 'model')
    if following:
        components += ('numbering',)
    inputs = {corner: {name: digest(f'synthetic {corner} {name}'.encode())
                       for name in components} | dict(
                           grid=digest(json.dumps(asdict(sweep.GRID), sort_keys=True).encode('ascii')),
                           tool=digest(json.dumps([version, lock]).encode('ascii')))
              for corner in CORNERS}
    shards = sweep.inventory(contract)
    frozen = dict(contract=contract.sha256, inputs=inputs, inventory={
        name: digest(sweep.canonical([asdict(case) for case in cases])) for name, cases in shards.items()})
    (jobs / 'shards.txt').write_text(''.join(
        f'{i:03} {name:37} {len(cases):4} cases   synthetic\n'
        for i, (name, cases) in enumerate(shards.items(), 1)), encoding='ascii')
    sweep.atomic_json(jobs / 'freeze.json', frozen)
    by_shard = defaultdict(dict)
    binary = digest(b'synthetic ngspice primary')
    independent_binary = digest(b'synthetic ngspice independent')
    output = contract.port_bits[ports_by_role(contract)['read_data']['name']]

    def trial(shard, case, evidence, *, offset=None, passed=True, independent=False):
        identities = inputs[case.corner]
        key = dict(identities, contract=contract.sha256,
                   corner=digest(sweep.canonical(sweep.corner_conditions(case.corner))),
                   stimulus=digest(sweep.canonical(['synthetic', asdict(case), offset, independent])),
                   history=digest(sweep.canonical([case.row, case.history])))
        receipt = sweep.receipt(key, passed, evidence, independent_binary if independent else binary)
        by_shard[shard][receipt['id']] = receipt
        return receipt['id']

    def samples(shard, case):
        position = case.row + case.history
        corner_number = tuple(CORNERS).index(case.corner)
        if case.kind == 'read':
            # Delay and transition deliberately peak in different histories.
            timing = {pin: dict(edge='rise' if bit else 'fall',
                                delay_ps=20 + position + case.clock_ps / 10 + case.load_ff + corner_number,
                                transition_ps=12 - position + case.clock_ps / 20 + case.load_ff + bit)
                      for pin, bit in word_bits(output, case.word).items()}
            evidence = dict(timing=timing, energy_fj=dict(
                read=1 + case.load_ff + position, write=8 + case.load_ff + position))
            if following and not case.history:
                for bit in timing.values():
                    bit.update(neighbor_edge='fall' if bit['edge'] == 'rise' else 'rise',
                               neighbor_delay_ps=1 if shard == 'read-ss-r2-bank' else bit['delay_ps'] + 1,
                               neighbor_transition_ps=bit['transition_ps'] + 1)
                if shard == 'read-ss-r1-adj':
                    evidence['energy_fj']['read'] = .125
        elif case.kind == 'capacitance':
            evidence = dict(capacitance_ff=case.data_ps / 100 + (case.direction == 'rise'),
                            slew_ps=case.data_ps, integration_ps=[10, 20])
        elif case.kind == 'standby':
            current = 0.11 + case.word * 0.02
            evidence = dict(standby_ua=current, leakage_uw=current * CORNERS[case.corner][0],
                            integration_ps=[10, 20])
        else:
            if case.kind == 'clock':
                base = {'minimum_period': 700, 'min_pulse_width_high': 230,
                        'min_pulse_width_low': 255}[case.pin]
                hi = base + corner_number + position + sweep.CLOCK_PAIRS.index(case.mode) + case.clock_ps / 160
            else:
                hi = (10 if case.kind == 'setup' else -22) + position + (
                    case.clock_ps + case.data_ps) / 100 + (case.mode == 'write')
            lo = hi - 0.5
            pieces = {}
            for passed, offset in ((False, lo), (True, hi)):
                if case.kind == 'clock':
                    words = {str(n): n % (1 << len(output)) for n in range(4, 10)}
                    readback = {cycle: {pin: [bit, bit] for pin, bit in word_bits(output, word).items()}
                                for cycle, word in words.items()}
                    if not passed:
                        readback['7'][output[0]] = [0.4, 0.6]
                    evidence = dict(interval_ps=offset, expected_words=words, readback=readback,
                                    clipped_clock_edges=[], failures=[] if passed else [
                                        '7: follow-up read at row 2 could not resolve expected word 3'])
                else:
                    evidence = {}
                pieces[passed] = trial(shard, case, evidence, offset=offset, passed=passed)
            return dict(case=asdict(case), resolution_ps=1, fail_ps=lo, pass_ps=hi,
                        fail_piece=pieces[False], pass_piece=pieces[True], trials=list(pieces.values()))
        return dict(case=asdict(case), evidence=evidence, piece=trial(shard, case, evidence))

    rows = []
    for shard, cases in shards.items():
        for case in cases:
            if case.kind != 'replay':
                rows.append(samples(shard, case))
                continue
            target = sweep.replay_target(contract, case)
            primary = samples(shard, target)
            if case.pin == 'read':
                offset, piece, passed = None, primary['piece'], True
            else:
                passed = case.pin.endswith('-pass')
                endpoint = 'pass' if passed else 'fail'
                offset, piece = primary[endpoint + '_ps'], primary[endpoint + '_piece']
            replay = trial(shard, target, {}, offset=offset, passed=passed, independent=True)
            rows.append(dict(case=asdict(case), piece=replay, evidence={}, primary_case=asdict(target),
                             primary=primary, primary_piece=piece, offset_ps=offset, passed=passed))
    for shard, receipts in by_shard.items():
        directory = collected / shard
        binaries = {receipt['ngspice_binary_sha256'] for receipt in receipts.values()}
        for sha256 in sorted(binaries):
            path = directory / 'qualifications' / sha256 / 'qualification-result.json'
            path.parent.mkdir(parents=True)
            sweep.atomic_json(path, dict(ngspice_binary_sha256=sha256))
        for identity, receipt in receipts.items():
            path = directory / 'pieces' / identity / 'piece.json'
            path.parent.mkdir(parents=True)
            sweep.atomic_json(path, receipt)

    report = dict(provenance=SYNTHETIC, complete=True, provisional=True,
                  completed_cases=len(rows), expected_cases=sum(map(len, shards.values())),
                  missing=[], refused=[], verified_decks=sum(map(len, by_shard.values())),
                  samples=rows, bounds=summarize(rows, contract),
                  ngspice_binaries=sorted((binary, independent_binary)),
                  verified_replay_bounds=[case.label for cases in shards.values() for case in cases
                                          if case.kind == 'replay'])
    sweep.atomic_json(collected / 'collection.json', report)
    return jobs, collected, tool


class SramMemberEvidence(unittest.TestCase):
    def test_read_shard_ownership_matches_every_inventory_case(self):
        for master, shard_count, case_count, reads in (
                ('ZPDK45_SRAM_4X2', 189, 4680, 1176),
                ('ZPDK45_SRAM_8X2', 255, 9318, 5292),
                ('ZPDK45_SRAM_8X4', 279, 9918, 5292)):
            with self.subTest(master=master):
                contract = resolve_member(master)
                shards = sweep.inventory(contract)
                self.assertEqual((len(shards), sum(map(len, shards.values()))), (shard_count, case_count))
                checked = 0
                for name, cases in shards.items():
                    for case in cases:
                        if case.kind == 'read':
                            self.assertEqual(_measurement_shard(asdict(case), contract), name, case.label)
                            checked += 1
                self.assertEqual(checked, reads)
        case = asdict(sweep.Case('read', 'ss', row=2, mode='invalid'))
        self.assertEqual(_measurement_shard(case), 'read-ss')
        with self.assertRaisesRegex(ValueError, 'unknown read mode'):
            _measurement_shard(case, resolve_member('ZPDK45_SRAM_8X2'))

    def test_member_release_regeneration_and_refusals(self):
        from generators.sram.timing import publish

        build = timing.ROOT / 'build'
        build.mkdir(exist_ok=True)
        for master in ('ZPDK45_SRAM_8X2', 'ZPDK45_SRAM_8X4'):
            with self.subTest(master=master), TemporaryDirectory(prefix='sram-member-release-', dir=build) as work:
                contract = resolve_member(master)
                jobs, collected, tool = synthetic_collection(Path(work), contract)
                freeze, collection = jobs / 'freeze.json', collected / 'collection.json'
                shards = sweep.inventory(contract)
                # The legacy publisher's coverage gate is outside the release reader.
                with patch.object(publish, '_verify_coverage'):
                    evidence = publish.compact_evidence(sweep.read_json(freeze), sweep.read_json(collection),
                                                        collected, tuple(shards), tool, contract)
                record, files = evidence_record(evidence, freeze_sha256=digest(freeze.read_bytes()),
                                                collection_sha256=digest(collection.read_bytes()), contract=contract)
                release = Path(work) / 'liberty'
                publish._write_release(release, record, files, contract)
                self.assertEqual(regenerate_release(record, contract=contract), files)
                self.assertEqual(set(read_release_pairs(release, contract, provenance=SYNTHETIC)), set(CORNERS))
                if master == 'ZPDK45_SRAM_8X2':
                    self.assert_member_refusals(record, contract)
                else:
                    self.assert_unswept_word_refused(record, contract, shards)

    def assert_unswept_word_refused(self, record, contract, shards):
        bounds = record['bounds']
        shard = 'read-ss-r2-bank'
        row = next(row for row in bounds['propagation']
                   if tuple(row['point'][:3]) == ('ss', 'DOUT[3]', 'fall')
                   and row['point'][-1] == 'delay_ps'
                   and row['earliest']['case']['word'] == 11
                   and _measurement_shard(row['earliest']['case'], contract) == shard)
        winner = row['earliest']
        case = dict(winner['case'], word=15)
        self.assertEqual(_measurement_shard(case, contract), shard)
        self.assertIn(sweep.Case(**winner['case']), shards[shard])
        self.assertNotIn(sweep.Case(**case), shards[shard])
        propagation = [dict(row, earliest=dict(winner, case=case)) if entry is row else entry
                       for entry in bounds['propagation']]
        damaged = dict(record, bounds=dict(bounds, propagation=propagation))
        with self.assertRaisesRegex(ValueError, f'winner case .* was not swept in {shard}'):
            regenerate_release(damaged, contract=contract)

    def assert_member_refusals(self, record, contract):
        bounds = record['bounds']
        row = next(row for row in bounds['propagation'] if row['earliest'].get('phase') == 'neighbor'
                   and _measurement_shard(row['earliest']['case'], contract) == 'read-ss-r2-bank')
        winner = row['earliest']
        shift = int(row['point'][1].split('[')[1].rstrip(']'))
        base_pieces = next(shard['pieces'] for shard in record['shards'] if shard['name'] == 'read-ss')
        base_piece = next(iter(base_pieces.values()))[0]
        changes = (
            (dict(winner, case=dict(winner['case'], word=winner['case']['word'] ^ (1 << shift))),
             'wrong DOUT polarity'),
            (dict(winner, case=dict(winner['case'], history=1)), 'neighbor winner requires history 0'),
            (dict(winner, piece=base_piece), 'no qualified receipt in read-ss-r2-bank'),
            (dict(winner, phase='unknown'), 'invalid winner phase'),
            ({key: value for key, value in winner.items() if key != 'phase'}, "missing .*phase"),
        )
        for changed, message in changes:
            with self.subTest(control=message):
                propagation = [dict(row, earliest=changed) if entry is row else entry
                               for entry in bounds['propagation']]
                damaged = dict(record, bounds=dict(bounds, propagation=propagation))
                with self.assertRaisesRegex(ValueError, message):
                    regenerate_release(damaged, contract=contract)

        energy = bounds['access_energy']
        minimum = next(entry['minimum'] for entry in energy if tuple(entry['point']) == ('ss', 'read', 'legal'))
        self.assertEqual(_measurement_shard(minimum['case'], contract), 'read-ss-r1-adj')
        tampered = [dict(entry, minimum=dict(minimum, piece=base_piece)) if entry['minimum'] is minimum else entry
                    for entry in energy]
        with self.assertRaisesRegex(ValueError, 'access energy.*no qualified receipt in read-ss-r1-adj'):
            regenerate_release(dict(record, bounds=dict(bounds, access_energy=tampered)), contract=contract)

        shards = record['shards']
        missing = [shard for shard in shards if shard['name'] != 'read-ss-r2-bank']
        self.assertEqual(len(missing), 254)
        with self.assertRaisesRegex(ValueError, 'expected 255 ordered shards'):
            regenerate_release(dict(record, shards=missing), contract=contract)
        reordered = [shards[1], shards[0], *shards[2:]]
        with self.assertRaisesRegex(ValueError, 'expected shard .* at position 1'):
            regenerate_release(dict(record, shards=reordered), contract=contract)
        with self.assertRaisesRegex(ValueError, 'expected 9318 complete cases'):
            regenerate_release(dict(record, cases=dict(record['cases'], completed_cases=9317)), contract=contract)


def synthetic_release(root, contract):
    """Return the synthetic source paths and write the seven test files."""
    from generators.sram.timing import publish, sweep

    jobs, collected, tool = synthetic_collection(root, contract)
    freeze = jobs / 'freeze.json'
    collection = collected / 'collection.json'
    reference = sweep.read_json(freeze)
    order = publish._launch_order(jobs / 'shards.txt', reference, sweep.inventory(contract))
    evidence = publish.compact_evidence(reference, sweep.read_json(collection), collected, order, tool, contract)
    record, files = evidence_record(evidence, freeze_sha256=digest(freeze.read_bytes()),
                                    collection_sha256=digest(collection.read_bytes()), contract=contract)
    release = root / 'liberty'
    publish._write_release(release, record, files, contract)
    return jobs, collected, release


class SramMeasuredEvidence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.contract = load_contract()
        build = timing.ROOT / 'build'
        build.mkdir(exist_ok=True)
        cls.work = Path(cls.enterClassContext(TemporaryDirectory(prefix='sram-evidence-', dir=build)))
        cls.jobs, cls.collected, cls.source = synthetic_release(cls.work, cls.contract)
        cls.kit = cls.work / 'relocatable kit'
        timing._release_kit(cls.kit)
        install._install_views(cls.kit, cls.source, provenance=SYNTHETIC)
        cls.library = cls.kit / cls.contract.data['library'] / 'liberty'
        cls.loader = cls.kit / 'libs.tech/openroad/zpdk45_sram.tcl'

    def test_version_one_release_refuses_explicit_winner_phase(self):
        record = sweep.read_json(self.source / 'record.json')
        winner = record['bounds']['propagation'][0]['earliest']
        winner['phase'] = 'target'
        with self.assertRaisesRegex(ValueError, 'unexpected .*phase'):
            regenerate_release(record, contract=self.contract)

    def payload(self, kit):
        library = kit / self.library.relative_to(self.kit)
        loader = kit / self.loader.relative_to(self.kit)
        return {path.name: path.read_bytes() for path in library.iterdir()} | {
            loader.name: loader.read_bytes()}

    def test_release_verification_and_installed_replay_read_concurrently(self):
        run_thread_fixture(self.assert_concurrent_rebuild, 'SRAM installed reader and rebuild',
                           REBUILD_FIXTURE_SECONDS, preserve_failure=True)

    def assert_concurrent_rebuild(self):
        from checks.common import CheckFailure
        from checks.sram.timing import replay, samples

        work = Path(self.enterContext(TemporaryDirectory(dir=self.work)))
        kit = work/'build/pdk'
        freeze, collection = work/'jobs/freeze.json', work/'receipts/collection.json'
        for local, source in ((freeze, self.jobs/'freeze.json'),
                              (collection, self.collected/'collection.json')):
            local.parent.mkdir(parents=True)
            shutil.copyfile(source, local)
        for source in self.collected.iterdir():
            if source.is_dir():
                (collection.parent/source.name).symlink_to(source, target_is_directory=True)
        kit.parent.mkdir()
        kit.symlink_to(self.kit, target_is_directory=True)
        record = json.loads((self.library/'record.json').read_bytes())
        accepted = collection.read_bytes()
        accepted_stat = collection.stat()
        rebuilt = json.loads(accepted)
        output = work/'results'
        output.mkdir()
        checking, reader_finished = Event(), Event()

        def collect(root, reference, core, qualification, contract):
            self.assertNotEqual(root, collection.parent)
            self.assertEqual(reference, json.loads(freeze.read_bytes()))
            self.assertEqual(json.loads((root/'collection.json').read_bytes())['state'], 'checking')
            checking.set()
            wait_for_event(reader_finished, 'SRAM collector waiting for installed reader', REBUILD_EVENT_SECONDS)
            return rebuilt

        def read_installed():
            try:
                wait_for_event(checking, 'SRAM installed reader waiting for rebuild', REBUILD_EVENT_SECONDS)
                if samples_result.done():
                    samples_result.result()
                return replay._read_installed(kit, self.contract, freeze, collection)[-1]
            finally:
                reader_finished.set()

        def release_reader_if_rebuild_failed(future):
            if future.exception() is not None:
                checking.set()

        with (patch('checks.mixed.check.ngspice_version', return_value='fixture'),
              patch.object(samples, '_collect', side_effect=collect),
              patch.object(replay, 'read_release_pairs',
                           side_effect=lambda directory, contract: read_release_pairs(
                               directory, contract, provenance=SYNTHETIC)),
              ThreadPoolExecutor(max_workers=2) as pool):
            samples_result = pool.submit(samples.verify_raw, output, freeze, collection, record)
            samples_result.add_done_callback(release_reader_if_rebuild_failed)
            replay_result = pool.submit(read_installed)
            self.assertEqual(wait_for_future(replay_result, 'SRAM installed replay future',
                                             REBUILD_FUTURE_SECONDS, peer=samples_result), rebuilt)
            verified = wait_for_future(samples_result, 'SRAM samples rebuild future', REBUILD_FUTURE_SECONDS)
            self.assertEqual(verified['counts']['verified_cases'], 4680)
            self.assertEqual(collection.read_bytes(), accepted)
            report, = output.glob('*/collection.json')
            self.assertEqual(report.read_bytes(), accepted)

            # A complete private rebuild with differing evidence must fail.
            rebuilt = {**rebuilt, 'verified_decks': rebuilt['verified_decks'] + 1}
            with self.assertRaisesRegex(CheckFailure, 'Rebuilt SRAM collection differs'):
                samples.verify_raw(output, freeze, collection, record)
        self.assertEqual(collection.read_bytes(), accepted)
        self.assertEqual(collection.stat().st_ino, accepted_stat.st_ino)
        self.assertEqual(collection.stat().st_mtime_ns, accepted_stat.st_mtime_ns)

    def test_raw_verification_refusals_name_the_required_options(self):
        from checks.common import CheckFailure
        from checks.sram.timing import samples

        record = json.loads((self.library/'record.json').read_bytes())
        isolated = Path(self.enterContext(TemporaryDirectory(dir=self.work)))
        for name in ('freeze', 'collection'):
            with self.subTest(name=name):
                freeze = (self.work if name == 'freeze' else self.jobs)/'freeze.json'
                collection = (self.work if name == 'collection' else self.collected)/'collection.json'
                with self.assertRaisesRegex(CheckFailure, rf'{name}\.json.*--{name}'):
                    samples.verify_raw(isolated/'private', freeze, collection, record)
        collection = isolated/'collection.json'
        collection.write_bytes((self.collected/'collection.json').read_bytes())
        with self.assertRaisesRegex(CheckFailure, r'collection\.json.*qualifications.*--collection'):
            samples.verify_raw(isolated/'private', self.jobs/'freeze.json', collection, record)

    def test_missing_rebuild_or_reader_signal_reports_a_fixture_hang(self):
        self.assertEqual(REBUILD_EVENT_SECONDS, 30)
        self.assertEqual(REBUILD_FIXTURE_SECONDS, 14.5)
        actual_wait = wait_for_event
        for operation in ('SRAM collector waiting for installed reader',
                          'SRAM installed reader waiting for rebuild'):
            with self.subTest(operation=operation):
                def withhold(event, label, timeout):
                    if label == operation:
                        return actual_wait(Event(), label, .05)
                    return actual_wait(event, label, timeout)

                with (patch(__name__ + '.wait_for_event', new=withhold),
                      self.assertRaisesRegex(FixtureHang, operation + ' hung')):
                    self.test_release_verification_and_installed_replay_read_concurrently()

    def test_delayed_replay_and_rebuild_futures_report_fixture_hangs(self):
        from checks.sram.timing import replay, samples

        self.assertEqual(REBUILD_FUTURE_SECONDS, 40)
        actual_wait = wait_for_future
        for module, target, operation in (
            (replay, '_read_installed', 'SRAM installed replay future'),
            (samples, 'verify_raw', 'SRAM samples rebuild future'),
        ):
            original = getattr(module, target)
            release = Event()

            def delay(*args, **kwargs):
                result = original(*args, **kwargs)
                wait_for_event(release, 'SRAM delayed future waiting for test release', REBUILD_EVENT_SECONDS)
                return result

            def short_wait(future, label, timeout, **options):
                if label != operation:
                    return actual_wait(future, label, timeout, **options)
                try:
                    return actual_wait(future, label, .05, **options)
                finally:
                    release.set()

            with (self.subTest(operation=operation), patch.object(module, target, new=delay),
                  patch(__name__ + '.wait_for_future', new=short_wait),
                  self.assertRaisesRegex(FixtureHang, operation + ' hung')):
                self.test_release_verification_and_installed_replay_read_concurrently()

    def test_immediate_rebuild_failure_is_reported_to_the_reader(self):
        from checks.sram.timing import replay, samples

        reader_started = Path(self.enterContext(TemporaryDirectory(dir=self.work))) / 'reader-started'
        with (patch(__name__ + '.REBUILD_EVENT_SECONDS', .4),
              patch.object(samples, 'verify_raw', side_effect=ValueError('invalid rebuild input')),
              patch.object(replay, '_read_installed', side_effect=lambda *_: reader_started.touch()),
              self.assertRaisesRegex(ValueError, '^invalid rebuild input$') as seen):
            self.test_release_verification_and_installed_replay_read_concurrently()
        self.assertNotIn('hung', str(seen.exception))
        self.assertFalse(reader_started.exists())

    def test_raw_verification_rejects_changed_delay_and_shipped_view(self):
        from contextlib import redirect_stderr
        from io import StringIO

        from checks.sram.timing import samples
        from checks.sram.timing.inputs import SOURCE
        from generators.digital.liberty.characterize.identity import json_bytes
        from generators.sram.liberty_release import MEASURED
        from generators.sram.timing import publish, sweep

        work = Path(self.enterContext(TemporaryDirectory(dir=self.work)))
        freeze = self.jobs/'freeze.json'
        shards = sweep.inventory(self.contract)
        collected = work/'receipts'
        replay = copytree(self.collected/'replay-tt', collected/'replay-tt')
        collection = collected/'collection.json'
        shutil.copyfile(self.collected/collection.name, collection)
        for name in shards:
            if name != replay.name:
                (collected/name).symlink_to(self.collected/name, target_is_directory=True)
        assembly = sweep.read_json(collection)
        lock = work/'tool-lock'
        lock.write_bytes(b'synthetic tool lock')
        tool = dict(ngspice_version='44.2', lock_sha256=digest(lock.read_bytes()))
        qualification = sweep.qualification_paths(replay)[0]
        (qualification.parent/'loaded.spice').write_bytes(b'fixture')
        evidence = publish.compact_evidence(sweep.read_json(freeze), assembly, collected,
                                           list(shards), tool, self.contract)
        hashes = dict(freeze_sha256=digest(freeze.read_bytes()),
                      collection_sha256=digest(collection.read_bytes()))
        shipped = work/SOURCE
        accepted = work/'release-record.json'

        def verify(record):
            return publish.main(['verify', '--record', str(record), '--freeze', str(freeze),
                                 '--collection', str(collection), '--out', str(work/'private')])

        def refuse(record, message):
            errors = StringIO()
            with redirect_stderr(errors), self.assertRaises(SystemExit) as refusal:
                verify(record)
            self.assertEqual(refusal.exception.code, 1)
            self.assertIn(message, errors.getvalue())

        with (patch.object(publish, 'ROOT', work), patch.object(publish, 'DEFAULT_LOCK', lock),
              patch.object(sweep, 'qualified_numbering', return_value=[]),
              patch('checks.mixed.check.ngspice_version', return_value=tool['ngspice_version']),
              patch.object(samples, '_collect', return_value=assembly)):
            references = publish.capture_references(collected, assembly, self.contract, shards)
            record, views = evidence_record(evidence, contract=self.contract, provenance=MEASURED, **hashes)
            record['replay_reference'] = references
            publish._write_release(shipped, record, views, self.contract)
            accepted.write_bytes(json_bytes(record))
            self.assertEqual(verify(accepted), 0)

            view = shipped/f'{library_name(self.contract, "ff", "max")}.lib'
            tampered = deepcopy(evidence)
            winner = next(row['latest'] for row in tampered['bounds']['propagation']
                          if row['point'][:3] == ['ff', 'DOUT[0]', 'fall'] and row['point'][-1] == 'delay_ps')
            winner['value'] += 1
            changed, changed_views = evidence_record(tampered, contract=self.contract, provenance=MEASURED,
                                                      **hashes)
            changed['replay_reference'] = references
            self.assertNotEqual(changed_views[view.name], views[view.name])
            candidate = work/'changed-delay.json'
            candidate.write_bytes(json_bytes(changed))
            with self.subTest(input='raised FF falling delay and updated view digest'):
                refuse(candidate, f'{candidate.name}: rebuilt SRAM release record differs')

            changed_root = work/'changed-view'
            changed_shipped = copytree(shipped, changed_root/SOURCE)
            (changed_shipped/view.name).write_bytes(changed_views[view.name])
            with self.subTest(input='changed shipped view'), patch.object(publish, 'ROOT', changed_root):
                refuse(accepted, f'{SOURCE}/{view.name}: rebuilt SRAM Liberty view differs')

    def test_regenerates_and_installs_evidence_without_receipts(self):
        record = json.loads((self.library / 'record.json').read_bytes())
        files = regenerate_release(record, contract=self.contract)
        self.assertEqual(record['provenance'], SYNTHETIC)
        self.assertTrue(record['cases']['provisional'])
        self.assertEqual(len(record['cases']['verified_replay_bounds']), 30)
        self.assertEqual(len(record['shards']), 189)
        self.assertEqual(record['cases']['completed_cases'], 4680)
        self.assertEqual(record['units']['access_energy'], 'fJ/access')
        energy = {tuple(entry['point']): entry for entry in record['bounds']['access_energy']}
        self.assertEqual(energy['tt', 'read', 'legal']['minimum']['energy_fj'], 1.25)
        self.assertEqual(energy['tt', 'write', 'overload']['maximum']['energy_fj'], 28)
        self.assertEqual(energy['tt', 'write', 'overload']['maximum']['case']['load_ff'], 16)
        isolated = Path(self.enterContext(TemporaryDirectory(dir=self.work))) / 'release-only'
        copytree(self.library, isolated)
        pairs = read_release_pairs(isolated, self.contract, provenance=SYNTHETIC)

        for corner, (early, late) in pairs.items():
            for path in (early, late):
                self.assertEqual(path.read_bytes(), files[path.name])
                self.assertEqual(path.read_bytes(), (self.source / path.name).read_bytes())
                self.assertIn(b'Synthetic SRAM timing fixture', path.read_bytes())
            early, late = (liberty.read_library(path.read_text(), corner, view, contract=self.contract, measured=True)
                           for path, view in zip((early, late), ('min', 'max'), strict=True))
            constraint = liberty.Arc('A[1]', 'CLK', 'hold_rising', 'CS & WE')
            self.assertEqual(early.tables[constraint], late.tables[constraint])
            self.assertAlmostEqual(early.tables[constraint]['rise_constraint'][0][0], -0.0138)
            read = liberty.Arc('DOUT[1]', 'CLK', 'rising_edge', 'CS & !WE')
            self.assertEqual(early.tables[read]['cell_rise'][0][0],
                             (20 + 0.2 + .25 + tuple(CORNERS).index(corner)) / 1000)
            self.assertEqual(early.tables[read]['rise_transition'][0][-1], (12 - 4 + .1 + 16 + 1) / 1000)
            self.assertEqual(early.input_capacitance['CLK'], (0.0026, 0.0016))
            self.assertAlmostEqual(early.leakage_power, .17 * CORNERS[corner][0])
            self.assertEqual(early.clock_limits, late.clock_limits)
            self.assertEqual(early.clock_limits['minimum_period'], (707 + tuple(CORNERS).index(corner)) / 1000)
            clock = next(e for e in record['bounds']['minimum_period'] if e['point'] == [corner])
            source = clock['most_restrictive']
            self.assertEqual(source['case']['mode'], 'write/read')
            fail = record['clock_endpoints'][source['fail_piece']]
            self.assertEqual(fail['expected_words']['7'], 3)
            self.assertIn('7: follow-up read at row 2 could not resolve expected word 3', fail['failures'])
            self.assertTrue(any(e['most_restrictive']['value'] > source['value']
                                for e in record['bounds']['write_only_periods'] if e['point'][0] == corner))

    def test_rejects_either_stale_accepted_hash_before_collecting(self):
        from generators.sram.timing import publish

        frozen = self.jobs / 'freeze.json'
        collected = self.collected / 'collection.json'
        work = Path(self.enterContext(TemporaryDirectory(dir=self.work)))
        output = work / 'unauthorized'
        for field, reference in (('freeze_sha256', frozen), ('collection_sha256', collected)):
            with self.subTest(file=reference.name), patch.object(publish, '_verify_receipts') as verifier:
                hashes = dict(freeze_sha256=digest(frozen.read_bytes()),
                              collection_sha256=digest(collected.read_bytes()))
                hashes[field] = digest(reference.read_bytes() + b'\n')
                with self.assertRaisesRegex(ValueError, rf'Stale {re.escape(reference.name)}: SHA-256'):
                    publish.publish(self.jobs, self.collected, output, **hashes)
                verifier.assert_not_called()
                self.assertFalse(output.exists())

    def test_rejects_stale_inventory_and_replay_duplicates(self):
        from generators.sram.timing import publish, sweep

        shards = sweep.inventory(self.contract)
        freeze = sweep.read_json(self.jobs / 'freeze.json')
        first = next(iter(shards))
        freeze['inventory'][first] = '0' * 64
        with self.assertRaisesRegex(ValueError, 'launch inventory digests differ'):
            publish._launch_order(self.jobs / 'shards.txt', freeze, shards)
        collection = sweep.read_json(self.collected / 'collection.json')
        collection['verified_replay_bounds'][1] = collection['verified_replay_bounds'][0]
        with self.assertRaisesRegex(ValueError, 'all 30 distinct verified replay bounds'):
            publish._verify_coverage(collection, shards)

    def test_piece_manifest_ignores_hidden_in_flight_probe(self):
        from generators.sram.timing import publish, sweep

        shards = sweep.inventory(self.contract)
        name, cases = next(iter(shards.items()))
        temp = Path(self.enterContext(TemporaryDirectory(dir=self.work)))
        shard = copytree(self.collected / name, temp / name)
        partial = shard / 'pieces' / '.probe-interrupted'
        partial.mkdir()
        (partial / 'piece.json').write_bytes(b'incomplete receipt')
        frozen = sweep.read_json(self.jobs / 'freeze.json')
        approved = publish._piece_receipts(self.collected / name, name, cases, frozen['inputs'],
                                            self.contract.sha256)
        self.assertEqual(publish._piece_receipts(shard, name, cases, frozen['inputs'], self.contract.sha256),
                         approved)

    def test_rejects_rebuilt_bounds_that_differ_from_accepted_bytes(self):
        from generators.sram.timing import publish, sweep

        temp = Path(self.enterContext(TemporaryDirectory(dir=self.work)))
        freeze_path = self.jobs / 'freeze.json'
        collection_path = self.collected / 'collection.json'
        freeze_raw, collection_raw = freeze_path.read_bytes(), collection_path.read_bytes()

        def rebuild(work, manifest):
            self.assertNotEqual(work, self.collected)
            self.assertEqual((work / 'collection.json').read_bytes(), collection_raw)
            self.assertEqual(manifest.read_bytes(), freeze_raw)
            self.assertTrue((work / next(iter(sweep.inventory(self.contract))) / 'pieces').is_dir())
            report = json.loads(collection_raw)
            report['bounds']['propagation'][0]['earliest']['value'] += 1
            sweep.atomic_json(work / 'collection.json', report)
            return report

        with (patch.object(publish, 'ROOT', temp),
              patch('checks.mixed.check.ngspice_version', return_value='44.2'),
              patch('checks.sram.timing.samples.collect_samples', side_effect=rebuild)):
            with self.assertRaisesRegex(ValueError, 'Rebuilt collection coverage or bounds differ'):
                publish.publish(self.jobs, self.collected, temp / 'rejected',
                                freeze_sha256=digest(freeze_raw), collection_sha256=digest(collection_raw))
        self.assertEqual(collection_path.read_bytes(), collection_raw)
        self.assertEqual(freeze_path.read_bytes(), freeze_raw)
        self.assertFalse((temp / 'rejected').exists())

    def test_refuses_fixture_provenance_even_with_bound_evidence(self):
        work = Path(self.enterContext(TemporaryDirectory(dir=self.work)))
        kit = copytree(self.kit, work / 'kit')
        before = self.payload(kit)
        with patch.object(install, '_RELEASE_SOURCE', self.source):
            with self.assertRaisesRegex(ValueError, 'expected measured provenance'):
                install.install_views(kit)
        self.assertEqual(self.payload(kit), before)

    def test_refuses_changed_qualified_binary_and_clock_rail_bounds(self):
        for control in ('binary', 'clock'):
            with self.subTest(control=control):
                record = json.loads((self.source / 'record.json').read_bytes())
                if control == 'binary':
                    record['shards'][0]['qualified_binaries'] = ['0' * 64]
                    reason = 'piece ngspice binary SHA-256 has no matching qualification'
                else:
                    endpoint = next(iter(record['clock_endpoints'].values()))
                    endpoint['readback']['7']['DOUT[1]'] = [0.7, 0.3]
                    reason = 'invalid rail bounds in cycle 7'
                with self.assertRaisesRegex(ValueError, reason):
                    regenerate_release(record, contract=self.contract)

    def test_refuses_scalar_and_inverted_views_with_refreshed_hashes(self):
        def edit_table(raw, header, replacement):
            pattern = rb'(' + header + rb' \([^)]*\) \{\s*values \(\s*")[^,"]+'
            changed, count = re.subn(pattern, rb'\g<1>' + replacement, raw, count=1)
            self.assertEqual(count, 1)
            return changed

        work = Path(self.enterContext(TemporaryDirectory(dir=self.work)))
        kit = copytree(self.kit, work / 'kit')
        before = self.payload(kit)
        for table, reason in ((b'cell_rise', 'min delay exceeds max delay'),
                              (b'rise_transition', 'min exceeds max'),
                              (b'fall_constraint', 'fall_constraint differs from regenerated record.json evidence')):
            with self.subTest(table=table):
                candidate = copytree(self.source, work / table.decode('ascii'))
                receipt = candidate / 'record.json'
                record = json.loads(receipt.read_bytes())
                for binding in record['files']:
                    if binding['corner'] != 'tt' or (table != b'fall_constraint' and binding['view'] != 'min'):
                        continue
                    path = candidate / binding['filename']
                    raw = edit_table(path.read_bytes(), table, b'1.7')
                    path.write_bytes(raw)
                    binding['sha256'] = digest(raw)
                receipt.write_text(json.dumps(record), encoding='utf-8')
                with self.assertRaisesRegex(ValueError, re.escape(reason)):
                    install._install_views(kit, candidate, provenance=SYNTHETIC)
                self.assertEqual(self.payload(kit), before)
