# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Selected SRAM power workloads, reuse guards and a pinned simulator fixture."""
from bisect import bisect_right
from dataclasses import asdict, replace
from hashlib import sha256
from itertools import product
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from types import MappingProxyType
import unittest

from checks.common import ROOT
from checks.sram.power import routed
from env.lock import load_lock
from generators.digital.liberty.config import corner_conditions
from generators.klayout.manifest import executable
from generators.sram import contract as contracts
from generators.sram.timing.power import (
    Counts, PowerInputs, freeze_power_inventory, integrate_power_piece, power_deck, power_inventory,
    power_schedule, record_power_run, run_power_piece, validate_power_inventory, verify_power_inventory,
)
from generators.sram.timing.stimulus import _spice_nodes, ports_by_role
from generators.sram.timing.sweep import MODEL_FILES, canonical, digest, port_waves


MASTER_WIDTHS = {'ZPDK45_SRAM_4X2': 2, 'ZPDK45_SRAM_8X2': 2, 'ZPDK45_SRAM_8X4': 4}
MODES = ('read', 'write', 'idle')
CORNERS = ('tt', 'ss', 'ff')


def family_contract(master):
    if hasattr(contracts, 'resolve_member'):
        return contracts.resolve_member(master)
    legacy = contracts.load_contract()
    if master == legacy.data['master']:
        return legacy
    # Exercise the resolved interface on the branch that only ships 4x2.
    width = MASTER_WIDTHS[master]
    data = json.loads(contracts.CONTRACT_PATH.read_bytes())
    data.update(master=master, version=2, words=8, bits_per_word=width,
                library=f'libs.ref/zpdk45_sram_8x{width}/')
    sizes = {'word_address': 3, 'write_data': width, 'read_data': width}
    for port in data['ports_in_order']:
        if port['role'] in sizes:
            size = sizes[port['role']]
            port.update(width=size, range=[size - 1, 0])
    roles, bits, terminals = contracts._ports(data)
    controls = tuple(roles[role]['name'] for role in ('select', 'write_enable'))
    modes = contracts._modes(data, roles, controls)
    contracts._timing(data, roles, bits, controls, modes)
    raw = (json.dumps(data, indent=2, sort_keys=True) + '\n').encode('ascii')
    return replace(legacy, data=contracts._freeze(data), port_bits=MappingProxyType(bits),
                   terminals=terminals, sha256=digest(raw))


def piece_key(frozen, case):
    return next(key for key in frozen['shards'][case.shard]['pieces'].values() if key['case'] == asdict(case))


def candidate_receipt(key, path):
    return dict(piece_id=digest(canonical(key)), waveform_sha256=digest(path.read_bytes()))


class SramPowerFamilyInventory(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        models = {name: (ROOT / 'models/lib' / name).read_bytes() for name in set(MODEL_FILES.values())}
        version = next(pin['version'] for pin in load_lock() if pin['name'] == 'ngspice')
        cls.members = []
        for master in MASTER_WIDTHS:
            contract = family_contract(master)
            circuit = f'.subckt {master} {" ".join(contract.terminals)}\n.ends {master}\n'.encode('ascii')
            rc = canonical(dict(contract_sha256=contract.sha256, files={'loaded.spice': digest(circuit)}))
            inputs = PowerInputs(circuit, rc, models, version, '0' * 64)
            inventory = power_inventory(contract)
            cls.members.append((contract, inventory, inputs, freeze_power_inventory(contract, inventory, inputs)))

    def test_inventory_exact_grid_and_reservations(self):
        grid = {(slew, 2.) for slew in (2, 5, 10, 20, 40, 80, 160)}
        grid.update(product((2, 160), (.25, 4.)))
        expected = set(product(CORNERS, MODES, ('held', 'cycling'), grid))
        for contract, inventory, _, frozen in self.members:
            master = contract.data['master']
            width = MASTER_WIDTHS[master]
            with self.subTest(master=master):
                held_out = inventory.cases[:9]
                training = inventory.cases[9:207]
                standby = inventory.cases[207:]
                self.assertEqual({c.kind for c in held_out}, {'held-out'})
                self.assertEqual({c.kind for c in training}, {'training'})
                self.assertEqual({c.kind for c in standby}, {'standby'})
                self.assertEqual(len(set(inventory.cases)), len(inventory.cases))
                self.assertEqual({(c.corner, c.mode) for c in held_out}, set(product(CORNERS, MODES)))
                self.assertEqual({(c.clock_slew_ps, c.load_ff) for c in held_out}, {(30., 1.5)})
                self.assertEqual({(c.corner, c.mode, c.history, (c.clock_slew_ps, c.load_ff))
                                  for c in training}, expected)
                self.assertEqual({(c.corner, c.uniform_word) for c in standby},
                                 set(product(CORNERS, (None, *range(1 << width)))))
                self.assertEqual(len(inventory.cases), 222 if width == 2 else 258)
                self.assertEqual(len(frozen['shards']), 21)
                self.assertEqual({name: len(shard['pieces']) for name, shard in frozen['shards'].items()},
                                 {c.shard: sum(other.shard == c.shard for other in inventory.cases)
                                  for c in inventory.cases})

    def test_selected_rows_and_lanes_close_every_history(self):
        for contract, inventory, _, _ in self.members:
            coverage = inventory.coverage
            master = contract.data['master']
            width = MASTER_WIDTHS[master]
            near, far = coverage.near_row, coverage.far_row
            with self.subTest(master=master):
                self.assertEqual((near, far), (0, 3 if master.endswith('4X2') else 7))
                self.assertEqual(coverage.unsampled_rows, tuple(range(1, far)))
                self.assertEqual(coverage.lanes_lsb_first, tuple((f'DIN[{i}]', f'DOUT[{i}]') for i in range(width)))
                self.assertEqual(coverage.checkerboard_words, (1, 2) if width == 2 else (5, 10))
                self.assertEqual(set(coverage.unsampled_read_write_words),
                                 set(range(1 << width)) - set(coverage.checkerboard_words))
                self.assertEqual(coverage.unsampled_idle_controls, ((0, 1),))
                self.assertEqual(coverage.unsampled_stopped_clock_levels, (1,))
                self.assertFalse(coverage.samples_nonuniform_storage_exhaustively)
            for case in inventory.cases:
                if case.corner != 'tt' or case.kind == 'standby':
                    continue
                with self.subTest(master=master, case=case):
                    plan = power_schedule(contract, case)
                    cycling = case.history == 'cycling'
                    self.assertEqual({op[1] for op in plan.operations}, {near, far} if cycling else {near})
                    self.assertEqual({op[0] for op in plan.operations},
                                     {'idle-read' if case.mode == 'idle' else case.mode})
                    start, stop = plan.window_ps
                    self.assertEqual(stop - start, len(plan.operations) * plan.point.period_ps)
                    self.assertEqual(len([t for t, _, _ in plan.clock if start < t < stop]),
                                     2 * len(plan.operations))
                    stored = list(plan.initial_words)
                    for mode, row, word in plan.operations:
                        if mode == 'write':
                            self.assertEqual(stored[row] != word, cycling)
                            stored[row] = word
                    self.assertEqual(stored, list(plan.initial_words))
                    self.assertEqual(plan.operations[-1][1], near)
                    units = 2 if case.kind == 'held-out' else 1
                    din = units if cycling and case.mode != 'read' else 0
                    dout = units if cycling and case.mode == 'read' else 0
                    self.assertEqual(plan.din_activity, (Counts(din, din),) * width)
                    self.assertEqual(plan.dout_activity, (Counts(dout, dout),) * width)
                    self.assertEqual({row for time, row, _ in plan.readbacks if time < start}, set(range(far + 1)))
                    self.assertEqual({row for time, row, _ in plan.readbacks if time > stop}, set(range(far + 1)))

    def test_decks_use_corner_loads_and_a_dedicated_idle_train(self):
        contract, inventory, _, _ = self.members[-1]
        roles = ports_by_role(contract)
        for corner in CORNERS:
            case = next(c for c in inventory.cases if c.kind == 'training' and c.mode == 'idle'
                        and c.corner == corner and c.history == 'cycling' and c.load_ff == 4.)
            deck, signals = power_deck(contract, case)
            plan = power_schedule(contract, case)
            start, stop = plan.window_ps
            waves = port_waves(contract, plan.commands, plan.end_ps, clock_events=plan.clock)
            for role in ('select', 'write_enable'):
                points = waves[roles[role]['name']]
                settled = [level for time, level in points if time < start][-1]
                self.assertEqual(set([settled] + [level for time, level in points if start <= time <= stop]), {0})
            self.assertEqual(re.findall(r'(?m)^Cload\d+ .*? (\d+)f$', deck), ['4'] * 4)
            self.assertIn(f'.lib "{MODEL_FILES[corner]}" {corner}\n', deck)
            self.assertIn(f'.temp {corner_conditions(corner)[1]}\n', deck)
            self.assertIn(f' {contract.data["master"]}\n', deck)
            self.assertEqual(signals[-1], 'i(vsupply)')
            self.assertIn(f'wrdata waveform.dat {" ".join(signals)}', deck)
            self.assertNotIn('i(vinput0)', deck)
            self.assertNotIn('meas tran', deck)

    def test_holdout_is_a_different_stimulus_and_shard(self):
        contract, inventory, _, frozen = self.members[-1]
        for holdout in inventory.cases[:9]:
            training = next(c for c in inventory.cases if c.kind == 'training' and c.corner == holdout.corner
                            and c.mode == holdout.mode and c.history == 'cycling' and c.clock_slew_ps == 20)
            held = power_schedule(contract, holdout)
            trained = power_schedule(contract, training)
            self.assertNotEqual(held.initial_words, trained.initial_words)
            self.assertEqual(len(held.operations), 2 * len(trained.operations))
            self.assertLess(held.point.max_step_ps, trained.point.max_step_ps)
            self.assertNotEqual(held.clock[0][0], trained.clock[0][0])
            self.assertEqual(len(frozen['shards'][holdout.shard]['pieces']), 1)
            self.assertNotEqual(holdout.shard, training.shard)

    def test_refuses_contamination_and_missing_mode_history_or_corner(self):
        contract, inventory, inputs, _ = self.members[-1]
        contaminated = replace(inventory.cases[0], kind='training')
        with self.assertRaisesRegex(ValueError, 'Reserved held-out waveform'):
            freeze_power_inventory(contract, replace(inventory, cases=inventory.cases + (contaminated,)), inputs)
        for axis, value in (('mode', 'idle'), ('history', 'held'), ('corner', 'ff'), ('kind', 'held-out')):
            with self.subTest(axis=axis), self.assertRaisesRegex(ValueError, 'coverage'):
                validate_power_inventory(contract, replace(inventory, cases=tuple(
                    c for c in inventory.cases if getattr(c, axis) != value)))
        coverage = replace(inventory.coverage, lanes_lsb_first=inventory.coverage.lanes_lsb_first[:-1])
        with self.assertRaisesRegex(ValueError, 'row or lane coverage'):
            validate_power_inventory(contract, replace(inventory, coverage=coverage))

    def test_frozen_keys_bind_every_piece_and_reject_master_or_rc_swaps(self):
        ids = set()
        for contract, inventory, inputs, frozen in self.members:
            verify_power_inventory(contract, inventory, inputs, json.loads(canonical(frozen)))
            grid_sha256 = digest(canonical(asdict(inventory)))
            for name, shard in frozen['shards'].items():
                self.assertEqual(shard['sha256'], digest(canonical(shard['pieces'])))
                for piece_id, key in shard['pieces'].items():
                    self.assertNotIn(piece_id, ids)
                    ids.add(piece_id)
                    self.assertEqual(piece_id, digest(canonical(key)))
                    self.assertEqual(key['master'], inventory.master)
                    self.assertEqual(key['contract_sha256'], contract.sha256)
                    self.assertEqual(key['circuit_sha256'], digest(inputs.circuit))
                    self.assertEqual(key['rc_sha256'], digest(inputs.rc))
                    self.assertEqual(key['grid_sha256'], grid_sha256)
                    self.assertEqual(key['model_sha256'], digest(inputs.models[key['model_file']]))
                    corner = key['case']['corner']
                    voltage, temperature, _ = corner_conditions(corner)
                    self.assertEqual(key['model_section'], corner)
                    self.assertEqual(key['pvt'], dict(process=corner, voltage=voltage, temperature_c=temperature))
                    self.assertEqual(name, '-'.join(key['case'][field] for field in ('kind', 'corner', 'mode')))
        self.assertEqual(len(ids), 702)
        for index, (contract, inventory, inputs, frozen) in enumerate(self.members):
            _, _, foreign, other = self.members[(index + 1) % len(self.members)]
            with self.assertRaisesRegex(ValueError, 'master'):
                verify_power_inventory(contract, inventory, inputs, other)
            with self.assertRaisesRegex(ValueError, 'master or terminal order'):
                freeze_power_inventory(contract, inventory, replace(inputs, circuit=foreign.circuit))
            with self.assertRaisesRegex(ValueError, 'rc_sha256'):
                verify_power_inventory(contract, inventory, replace(inputs, rc=inputs.rc + b'\n'), frozen)
        contract, inventory, inputs, frozen = self.members[-1]
        with self.assertRaisesRegex(ValueError, 'tool_sha256'):
            verify_power_inventory(contract, inventory, replace(inputs, tool_binary_sha256='1' * 64), frozen)
        with self.assertRaisesRegex(ValueError, 'pinned ngspice'):
            freeze_power_inventory(contract, inventory, replace(inputs, tool_version='0.0'))
        with self.assertRaisesRegex(ValueError, 'FF model section'):
            freeze_power_inventory(contract, inventory, replace(inputs, models={
                **inputs.models, MODEL_FILES['ff']: b'.lib ss\n.endl ss\n'}))
        shards = {name: shard for name, shard in frozen['shards'].items() if name != 'held-out-tt-idle'}
        with self.assertRaisesRegex(ValueError, 'shards mismatch'):
            verify_power_inventory(contract, inventory, inputs, dict(frozen, shards=shards))

    def test_refuses_foreign_rc_before_freezing_or_verifying(self):
        for index, (contract, inventory, inputs, frozen) in enumerate(self.members):
            _, other, foreign, _ = self.members[(index + 1) % len(self.members)]
            manifest = json.loads(inputs.rc)
            other_manifest = json.loads(foreign.rc)
            for record, reason in (
                ({**other_manifest, 'master': other.master}, 'master mismatch'),
                (other_manifest, 'contract_sha256 mismatch'),
                ({**manifest, 'files': other_manifest['files']}, r'loaded\.spice digest mismatch'),
            ):
                swapped = replace(inputs, rc=canonical(record))
                with self.subTest(master=inventory.master, reason=reason):
                    with self.assertRaisesRegex(ValueError, reason):
                        freeze_power_inventory(contract, inventory, swapped)
                    with self.assertRaisesRegex(ValueError, reason):
                        verify_power_inventory(contract, inventory, swapped, frozen)

    def test_refuses_numeric_type_changes_in_inventory_and_frozen_keys(self):
        contract, inventory, inputs, frozen = self.members[-1]
        case = next(c for c in inventory.cases if c.kind == 'training' and c.corner == 'tt' and c.load_ff == 2.)
        frozen = json.loads(canonical(frozen))
        verify_power_inventory(contract, inventory, inputs, frozen)
        key = piece_key(frozen, case)
        piece_id = digest(canonical(key))
        plan = power_schedule(contract, case)
        _, signals = power_deck(contract, case)
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'waveform.dat'
            self.write_trace(path, signals, contract, plan)
            receipt = candidate_receipt(key, path)
            self.assertEqual(integrate_power_piece(contract, case, inputs, key, path, receipt=receipt)['piece_id'],
                             piece_id)
            for field, value in (('pvt', dict(key['pvt'], voltage=True)), ('case', dict(key['case'], load_ff=2))):
                with self.subTest(field=field):
                    altered = json.loads(canonical(frozen))
                    altered_key = altered['shards'][case.shard]['pieces'][piece_id]
                    altered_key[field] = value
                    with self.assertRaisesRegex(ValueError, 'shards mismatch'):
                        verify_power_inventory(contract, inventory, inputs, altered)
                    with self.assertRaisesRegex(ValueError, field):
                        integrate_power_piece(contract, case, inputs, altered_key, path, receipt=receipt)

        standby = next(c for c in inventory.cases if c.kind == 'standby' and c.uniform_word == 0)
        for original, altered in ((case, replace(case, load_ff=2)), (standby, replace(standby, uniform_word=False))):
            with self.subTest(case=altered):
                invalid = replace(inventory, cases=tuple(altered if c is original else c for c in inventory.cases))
                with self.assertRaisesRegex(ValueError, 'coverage'):
                    freeze_power_inventory(contract, invalid, inputs)
                with self.assertRaisesRegex(ValueError, 'coverage'):
                    verify_power_inventory(contract, invalid, inputs, frozen)
                with self.assertRaisesRegex(ValueError, 'outside the selected power inventory'):
                    power_schedule(contract, altered)
        coverage = replace(inventory.coverage, near_row=False)
        with self.assertRaisesRegex(ValueError, 'row or lane coverage'):
            freeze_power_inventory(contract, replace(inventory, coverage=coverage), inputs)

    def test_only_original_vdd_trace_is_integrated(self):
        contract, inventory, inputs, frozen = self.members[-1]
        case = next(c for c in inventory.cases if c.kind == 'held-out' and c.corner == 'ss')
        key, = frozen['shards'][case.shard]['pieces'].values()
        plan = power_schedule(contract, case)
        deck, signals = power_deck(contract, case)
        self.assertEqual(key['deck_sha256'], digest(deck.encode('ascii')))
        self.assertEqual(key['stimulus_sha256'], digest(canonical(asdict(plan))))
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'waveform.dat'
            for bad_signals in (signals[:-1], [*signals[:-1], 'i(vinput0)']):
                with self.subTest(signals=bad_signals):
                    self.write_trace(path, bad_signals, contract, plan)
                    receipt = candidate_receipt(key, path)
                    with self.assertRaisesRegex(ValueError, r'Missing waveform columns: .*i\(vsupply\)'):
                        record_power_run(contract, case, inputs, key, path)
                    with self.assertRaisesRegex(ValueError, r'Missing waveform columns: .*i\(vsupply\)'):
                        integrate_power_piece(contract, case, inputs, key, path, receipt=receipt)
            self.write_trace(path, signals, contract, plan)
            receipt = candidate_receipt(key, path)
            result = integrate_power_piece(contract, case, inputs, key, path, receipt=receipt)
            start, stop = plan.window_ps
            self.assertAlmostEqual(result['supply_fj'], 1000 * .9 * 2e-6 * (stop - start))
            for field in ('master', 'rc_sha256', 'model_section', 'deck_sha256', 'stimulus_sha256'):
                with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                    integrate_power_piece(contract, case, inputs, dict(key, **{field: 'swapped'}), path, receipt=receipt)

    def test_waveform_receipts_reject_cross_piece_swaps_and_current_edits(self):
        for contract, inventory, inputs, frozen in self.members:
            holdout = next(c for c in inventory.cases if (c.kind, c.corner, c.mode) == ('held-out', 'tt', 'read'))
            training = replace(holdout, kind='training', clock_slew_ps=20, load_ff=2.)
            with self.subTest(master=inventory.master), TemporaryDirectory() as directory:
                runs = []
                _, signals = power_deck(contract, training)
                for case in (training, holdout):
                    path = Path(directory) / f'{case.kind}.dat'
                    key = piece_key(frozen, case)
                    self.assertEqual(power_deck(contract, case)[1], signals)
                    self.write_trace(path, signals, contract, power_schedule(contract, case))
                    receipt = json.loads(canonical(candidate_receipt(key, path)))
                    result = integrate_power_piece(contract, case, inputs, key, path, receipt=receipt)
                    self.assertEqual(result['piece_id'], digest(canonical(key)))
                    self.assertGreater(result['supply_fj'], 0.)
                    runs.append((key, path, receipt))
                key, path, receipt = runs[0]
                _, held_path, held_receipt = runs[1]
                with self.assertRaisesRegex(ValueError, 'waveform digest mismatch'):
                    integrate_power_piece(contract, training, inputs, key, held_path, receipt=receipt)
                with self.assertRaisesRegex(ValueError, 'waveform receipt piece ID mismatch'):
                    integrate_power_piece(contract, training, inputs, key, held_path, receipt=held_receipt)
                self.write_trace(path, signals, contract, power_schedule(contract, training), current=lambda _: -4e-6)
                with self.assertRaisesRegex(ValueError, 'waveform digest mismatch'):
                    integrate_power_piece(contract, training, inputs, key, path, receipt=receipt)

    def test_checks_clock_and_driven_pin_schedules_even_with_a_matching_digest(self):
        for contract, inventory, inputs, frozen in self.members:
            case = next(c for c in inventory.cases if c.kind == 'training' and c.corner == 'tt'
                        and c.mode == 'read' and c.history == 'cycling' and c.clock_slew_ps == 20)
            plan = power_schedule(contract, case)
            key = piece_key(frozen, case)
            _, signals = power_deck(contract, case)
            shifted_clock = tuple((time + 64, level, slew) for time, level, slew in plan.clock)
            mask = (1 << MASTER_WIDTHS[inventory.master]) - 1
            complemented = tuple((time, (mode, row, word ^ mask)) for time, (mode, row, word) in plan.commands)
            with TemporaryDirectory() as directory:
                path = Path(directory) / 'waveform.dat'
                for altered, reason in (
                    (replace(plan, end_ps=plan.end_ps + plan.point.period_ps), 'waveform duration'),
                    (replace(plan, point=replace(plan.point, max_step_ps=8.)), 'time step'),
                    (replace(plan, clock=shifted_clock), 'clock edge schedule'),
                    (replace(plan, commands=complemented), 'driven pin DIN'),
                ):
                    with self.subTest(master=inventory.master, reason=reason):
                        self.write_trace(path, signals, contract, altered)
                        with self.assertRaisesRegex(ValueError, reason):
                            record_power_run(contract, case, inputs, key, path)
                        with self.assertRaisesRegex(ValueError, reason):
                            integrate_power_piece(contract, case, inputs, key, path,
                                                  receipt=candidate_receipt(key, path))

    def test_first_recording_refuses_native_held_out_waveform_under_training_key(self):
        if os.environ.get('ZPDK45_TEST_MODE') == 'fast':
            self.skipTest('The native fixture is exercised by the pinned unittest run')
        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        binary_sha256 = digest(Path(executable('ngspice')).read_bytes())
        for contract, inventory, inputs, _ in self.members:
            roles = ports_by_role(contract)
            supply, ground = (roles[role]['name'] for role in ('primary_power', 'primary_ground'))
            outputs = contract.port_bits[roles['read_data']['name']]
            circuit = inputs.circuit.replace(b'.ends', (
                f'Rpower {supply} {ground} 500k\n'
                + ''.join(f'Rout{index} {pin} {ground} 1k\n' for index, pin in enumerate(outputs))
                + '.ends').encode('ascii'))
            rc = canonical(dict(contract_sha256=contract.sha256, files={'loaded.spice': digest(circuit)}))
            inputs = replace(inputs, circuit=circuit, rc=rc, tool_binary_sha256=binary_sha256)
            self.assertEqual(inputs.tool_version, '44.2')
            frozen = freeze_power_inventory(contract, inventory, inputs)
            holdout = next(c for c in inventory.cases if (c.kind, c.corner, c.mode) == ('held-out', 'tt', 'read'))
            training = replace(holdout, kind='training', clock_slew_ps=20, load_ff=2.)
            held_key, training_key = (piece_key(frozen, c) for c in (holdout, training))
            with self.subTest(master=inventory.master), TemporaryDirectory(dir=build) as directory:
                root = Path(directory)
                held_run = root / 'held-out'
                held_receipt = run_power_piece(contract, holdout, inputs, held_key, held_run)
                held_path = held_run / 'waveform.dat'
                # Try the original first-recording call with only a raw
                # held-out trace and before running any training deck.
                raw_dir = root / 'unrecorded'
                raw_dir.mkdir()
                raw_path = raw_dir / 'waveform.dat'
                raw_path.write_bytes(held_path.read_bytes())
                with self.assertRaisesRegex(ValueError, 'waveform duration'):
                    record_power_run(contract, training, inputs, training_key, raw_path)
                with self.assertRaisesRegex(ValueError, 'waveform duration'):
                    integrate_power_piece(contract, training, inputs, training_key, raw_path,
                                          receipt=candidate_receipt(training_key, raw_path))
                with self.assertRaisesRegex(ValueError, 'receipt from a power piece launch'):
                    record_power_run(contract, holdout, inputs, held_key, raw_path)
                self.assertEqual(record_power_run(contract, holdout, inputs, held_key, held_path), held_receipt)
                result = integrate_power_piece(contract, holdout, inputs, held_key, held_path, receipt=held_receipt)
                self.assertAlmostEqual(result['supply_fj'], 12.8)

                training_run = root / 'training'
                receipt = run_power_piece(contract, training, inputs, training_key, training_run)
                training_path = training_run / 'waveform.dat'
                self.assertEqual(digest((training_run / 'power.cir').read_bytes()), training_key['deck_sha256'])
                self.assertEqual(record_power_run(contract, training, inputs, training_key, training_path), receipt)
                result = integrate_power_piece(contract, training, inputs, training_key, training_path, receipt=receipt)
                self.assertAlmostEqual(result['supply_fj'], 6.4)
                with self.assertRaises(FileExistsError):
                    run_power_piece(contract, training, inputs, training_key, held_run)
                self.assertEqual(digest(held_path.read_bytes()), held_receipt['waveform_sha256'])

                rows = training_path.read_bytes().splitlines(keepends=True)
                rows[1] = rows[1].rsplit(maxsplit=1)[0] + b' -4e-6\n'
                training_path.write_bytes(b''.join(rows))
                with self.assertRaisesRegex(ValueError, 'does not match its saved run receipt'):
                    record_power_run(contract, training, inputs, training_key, training_path)
                with self.assertRaisesRegex(ValueError, 'waveform digest mismatch'):
                    integrate_power_piece(contract, training, inputs, training_key, training_path, receipt=receipt)

    def test_stopped_clock_windows_and_leakage(self):
        contract, inventory, inputs, frozen = self.members[-1]
        case = next(c for c in inventory.cases if c.kind == 'standby' and c.corner == 'ff')
        key = piece_key(frozen, case)
        plan = power_schedule(contract, case)
        legacy = routed.make_schedule(20., 2., 4., False, corner='ff').histories[-1]
        start, stop = plan.window_ps
        fall = plan.clock[-1][0]
        self.assertEqual((start - fall, stop - fall),
                         (legacy.leak_start_ps - legacy.standby_clock_fall_ps,
                          legacy.leak_stop_ps - legacy.standby_clock_fall_ps))
        self.assertEqual(plan.operations, ())
        self.assertEqual(plan.prior_leakage_window_ps, (start - plan.point.period_ps, start))
        _, signals = power_deck(contract, case)
        clock = f'v({_spice_nodes(contract)[contract.data["sample"]["pin"]]})'
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'waveform.dat'
            self.write_trace(path, signals, contract, plan)
            receipt = candidate_receipt(key, path)
            result = integrate_power_piece(contract, case, inputs, key, path, receipt=receipt)
            self.assertAlmostEqual(result['leakage_uw'], 2.2)
            self.assertAlmostEqual(result['relative_period_drift'], 0.)
            self.write_trace(path, signals, contract, plan, levels={clock: {start: 1.1}})
            receipt = candidate_receipt(key, path)
            with self.assertRaisesRegex(ValueError, 'Clock did not remain low'):
                record_power_run(contract, case, inputs, key, path)
            with self.assertRaisesRegex(ValueError, 'Clock did not remain low'):
                integrate_power_piece(contract, case, inputs, key, path, receipt=receipt)
            self.write_trace(path, signals, contract, plan, current=lambda t: -2e-6 if t < start else -3e-6)
            receipt = candidate_receipt(key, path)
            with self.assertRaisesRegex(ValueError, 'leakage period drift'):
                integrate_power_piece(contract, case, inputs, key, path, receipt=receipt)

    def test_standby_rejects_clock_restart_before_the_final_two_periods(self):
        for contract, inventory, inputs, frozen in self.members:
            case = next(c for c in inventory.cases if c.kind == 'standby' and c.corner == 'tt')
            plan = power_schedule(contract, case)
            key = piece_key(frozen, case)
            _, signals = power_deck(contract, case)
            clock = f'v({_spice_nodes(contract)[contract.data["sample"]["pin"]]})'
            prior_start, _ = plan.prior_leakage_window_ps
            restart = prior_start - 2 * plan.point.period_ps
            pulse = {time: 1. for time in range(int(restart), int(restart + 101), 4)}
            with self.subTest(master=inventory.master), TemporaryDirectory() as directory:
                path = Path(directory) / 'waveform.dat'
                self.write_trace(path, signals, contract, plan, levels={clock: pulse})
                receipt = candidate_receipt(key, path)
                with self.assertRaisesRegex(ValueError, 'Clock did not remain low'):
                    record_power_run(contract, case, inputs, key, path)
                with self.assertRaisesRegex(ValueError, 'Clock did not remain low'):
                    integrate_power_piece(contract, case, inputs, key, path, receipt=receipt)

    def test_all_legacy_measurement_decks_match_the_baseline(self):
        contract = contracts.load_contract()
        points = [(holdout, slew, 2.) for holdout, slew in product((False, True), (2, 5, 10, 20, 40, 80, 160))]
        points.extend((True, 20, load) for load in (0, 4))
        hashes = []
        for corner, (holdout, slew, load) in product(CORNERS, points):
            step = min(slew / 2, 4) / (2 if holdout else 1)
            schedule = routed.make_schedule(slew, load, step, holdout, corner=corner)
            deck, _, _ = routed.deck(contract, schedule)
            hashes.append(sha256(deck.encode('ascii')).hexdigest())
        self.assertEqual(digest(('\n'.join(hashes) + '\n').encode('ascii')),
                         '1c117991fda6bba82438fa453761667ce617a695cef9b10208f9e23ef794b74a')

    @staticmethod
    def write_trace(path, signals, contract, plan, *, current=lambda _: -2e-6, levels=None):
        levels = levels or {}
        nodes = _spice_nodes(contract)
        voltage = corner_conditions(plan.point.corner)[0]
        waves = {f'v({nodes[pin]})': points for pin, points in
                 port_waves(contract, plan.commands, plan.end_ps, clock_events=plan.clock).items()}
        step = plan.point.max_step_ps
        times = {i * step for i in range(int(plan.end_ps / step))}
        times.update(time for points in waves.values() for time, _ in points)
        times.update(time for overrides in levels.values() for time in overrides)

        def at(points, time):
            index = min(bisect_right(points, (time, 1.)), len(points) - 1)
            start, before = points[index - 1]
            stop, after = points[index]
            return voltage * (before + (after - before) * (time - start) / (stop - start))

        rows = ['time ' + ' '.join(signals)]
        for time in sorted(times):
            values = [current(time) if signal == 'i(vsupply)' else
                      levels.get(signal, {}).get(time, at(waves[signal], time) if signal in waves else 0)
                      for signal in signals]
            rows.append(' '.join(str(value) for value in (time * 1e-12, *values)))
        path.write_text('\n'.join(rows) + '\n', encoding='ascii')
