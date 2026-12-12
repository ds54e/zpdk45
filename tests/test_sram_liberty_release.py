# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Regenerate and publish the SRAM release frame with synthetic values."""
from dataclasses import asdict
import json
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.sram.timing import check as timing
from generators.digital.library import Libraries
from generators.digital.liberty.config import CORNERS
from generators.digital.liberty.record import digest
from generators.sram import install
from generators.sram.contract import load_contract
from generators.sram.liberty_release import SYNTHETIC, evidence_record, read_release_pairs, regenerate_release
from generators.sram.timing import liberty, sweep
from generators.sram.timing.liberty import library_name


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

    def record(self):
        return json.loads(self.receipt.read_bytes())

    def snapshot(self):
        return {path.relative_to(self.kit): digest(path.read_bytes())
                for path in [self.loader, *self.library.rglob('*')] if path.is_file()}

    def test_loader_traces_one_file_for_both_roles_or_a_file_per_role(self):
        macro = {corner: (Path(f'{corner}-early.lib'), Path(f'{corner}-late.lib')) for corner in CORNERS}
        for views in (['default'], ['min', 'max']):
            libraries = Libraries(Path('std'), {'views': views},
                                  {(c, v): f'{c}-{v}.lib' for c in CORNERS for v in views})
            for corner, calls in timing._liberty_calls(libraries, macro).items():
                standard = [(corner, f'std/{corner}-default.lib', '0')] if views == ['default'] else [
                    (corner, f'-{view}', f'std/{corner}-{view}.lib', '0') for view in ('min', 'max')]
                macro_calls = [(corner, f'-{view}', str(path), '0')
                               for view, path in zip(('min', 'max'), macro[corner], strict=True)]
                self.assertEqual(calls, dict.fromkeys(standard + macro_calls, 1))

    def test_member_timing_accepts_string_and_path_kits(self):
        master = 'ZPDK45_SRAM_8X2'
        _, _, source = synthetic_release(self.release, timing.resolve_member(master))
        with (patch.object(timing, '_probe_timing', return_value=({}, 160, '')),
              patch.object(timing, '_check_controls', return_value=('missing-read', 'write-output')),
              patch.object(timing, 'command')):
            for kit in (str(self.kit), Path(self.kit)):
                result = timing.qualify_member_timing(self.release / 'probe', kit, master, source)
                self.assertEqual((result['path_queries'], result['negative_controls']), (480, 2))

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
