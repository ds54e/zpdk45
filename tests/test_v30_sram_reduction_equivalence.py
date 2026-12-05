# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fast topology, safety-gate, and receipt tests for the reduced SRAM harness."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import asdict
from io import StringIO
from math import inf, nextafter
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from generators.sram.contract import resolve_member
from generators.sram.timing.reduce_path import (
    OffState, cell_template, digest, load_bundle, reduce_path, retained_cells, slice_digests, verify_slice_isomorphism,
)
from tools import v30_sram_reduction_equivalence as harness


def fixture(member='8x4', additional=()):
    contract = resolve_member(harness.MEMBERS[member])
    words, bits = contract.data['words'], contract.data['bits_per_word']
    aliases = dict(VDD='VDD', VSS='VSS')
    cards = []
    line = 0
    for bit in range(bits):
        for side in ('BL', 'BLB'):
            root = f'{side}{bit}'
            aliases[root] = root
            for row in range(words):
                index = 2*bit + (side == 'BLB')
                tap = f'rc{index}_{row}'
                src = 'Mqaccess' if side == 'BL' else 'Mqbaccess'
                aliases[f'Xsite{row}{bit}_{src}_S'] = tap
                cards.extend([f'R{index}_{row} {root} {tap} 12.5', f'C{index}_{row} {tap} VSS 0.25f'])
    for row in range(words):
        gate = f'WL{row}'
        aliases[gate] = gate
        for bit in range(bits):
            q, qb = f'Q{row}{bit}', f'QB{row}{bit}'
            aliases.update({q: q, qb: qb})
            suffix = 'W=90n L=50n NF=1 M=1 AS=1e-17 AD=1e-17 PS=1e-7 PD=1e-7'
            for access, node in (('Mqaccess', q), ('Mqbaccess', qb)):
                src = f'Xsite{row}{bit}_{access}'
                aliases[f'{src}_G'] = gate
                aliases[f'{src}_D'] = node
                tap = aliases[f'{src}_S']
                cards.append(f'X{src} {node} {gate} {tap} VSS nfet_core_x {suffix}')
            for a, b, label in ((q, qb, 'Mq'), (qb, q, 'Mqb')):
                cards.extend([f'XXsite{row}{bit}_{label}down {a} {b} VSS VSS nfet_core_x {suffix}',
                              f'XXsite{row}{bit}_{label}up {a} {b} VDD VDD pfet_core_x {suffix}',
                              f'Cstorage{row}_{line} {a} VSS 0.2f'])
                line += 1
    members = ' '.join((contract.data['master'], *contract.terminals))
    raw = '\n'.join([f'.subckt {members}', *cards, *additional, '.ends '+contract.data['master'], '']).encode('ascii')
    return bind(raw, aliases, contract)


def bind(raw, aliases, contract):
    ports = harness.canonical(aliases)
    loads = harness.canonical(dict(contract_sha256=contract.sha256,
                                   files={'loaded.spice': digest(raw), 'port-nodes.json': digest(ports)}))
    return load_bundle(raw, ports, loads, contract)


def stamps(bundle, states=(0, 1), *, corner='tt', temperature=27, model_sha256='0'*64):
    keys = sorted({digest(cell_template(bundle, site).encode('ascii')) for site in bundle.cells})
    currents = ((4e-9, -1e-12), (-1e-12, 4e-9))
    return {(key, q): OffState(corner, 1., temperature, q, key, model_sha256,
                              (2e-16, 3e-16), currents[q], 1e-8, (1e-16, 2e-16))
            for key in keys for q in states}


def stamped_cells(circuit):
    currents = {}
    for line in circuit.decode('ascii').splitlines():
        if line.startswith('Ioff_bl_'):
            name, _, _, current = line.split()
            row, col, side = map(int, name.removeprefix('Ioff_bl_').split('_'))
            if float(current) > 0:
                currents[row, col] = side
    return currents


class RecordingSimulator:
    """Write enough simulator artifacts to exercise replay and diagnostic retention."""

    binary_sha256 = 'a'*64
    models = {name: b'test model' for name in set(harness.MODELS.values())}

    def run(self, path, deck, corner, circuit):
        path.mkdir()
        (path/'bench.cir').write_text(deck, encoding='ascii')
        (path/'circuit.spice').write_bytes(circuit)
        log = f'{corner} simulator output\n'
        (path/'ngspice.log').write_text(log, encoding='ascii')
        for line in deck.splitlines():
            if line.startswith('wrdata '):
                (path/line.split()[1]).write_text('test waveform\n', encoding='ascii')
        return log


def comparison(probe=None, *, failed=False, bad_timing=False):
    probe = probe or harness.Probe('4x2', 'tt', 0, 0, 1)
    if probe.axis in harness.DIAGNOSTICS:
        metrics = {harness.DIAGNOSTICS[probe.axis]: 1.}
        read = {}
    else:
        metrics = dict(delay_ps=100., slew_ps=20., retention_v=1., write_margin_v=.3, active_energy_fj=1.,
                       standby_energy_fj=1., write_energy_fj=.4, read_energy_fj=.6)
        read = {str(i): dict(mode='read', cell=True, read=1, bit=1) for i in range(8)}
    flat = dict(passed=not failed, metrics=metrics, readbacks=read,
                circuit_sha256='1'*64, deck_sha256='2'*64)
    reduced = deepcopy(flat)
    if failed:
        flat['readbacks']['5']['cell'] = False
        for name in ('delay_ps', 'slew_ps'):
            flat['metrics'].pop(name)
    if bad_timing:
        reduced['metrics']['delay_ps'] -= 3
    reduced['passed'] = True
    bits = int(probe.member[-1])
    return dict(probe=asdict(probe), trials=[dict(offset_ps=None, flat=flat, reduced=reduced)],
                estimates={}, coupling_card=None, active_row_retained=True, retained_cell_count=bits + 4)


class ReductionTests(unittest.TestCase):
    def test_exact_rc_and_coupling_cards(self):
        coupled = 'C_bl_adj   rc0_3  rc2_4   1.257f'
        storage = 'Cstorage_couple Q21 rc0_0 0.3f'
        bundle = fixture(additional=(coupled, storage))
        reduced = reduce_path(bundle, 0, 0, 'tt', stamps(bundle), opposing_q=(0, 1, 0, 1))
        lines = set(reduced.decode('ascii').splitlines())
        self.assertIn(coupled, lines)
        self.assertIn(storage, lines)
        self.assertIn((2, 1), retained_cells(bundle, 0, 0))
        for card in bundle.cards:
            if card.kind in 'RC' and any(bundle.nets[node].startswith(('BL', 'WL')) for node in card.nodes):
                self.assertIn(card.line.rstrip('\n'), lines)
        self.assertNotIn((6, 0), retained_cells(bundle, 0, 0))
        self.assertNotIn('XXsite60_Mqaccess', reduced.decode('ascii'))
        self.assertIn('Coff_bl_6_0_0 rc0_6 VSS ', reduced.decode('ascii'))
        self.assertIn('Coff_wl_0_3_0 WL0 VSS ', reduced.decode('ascii'))

    def test_asymmetry_and_renumbering(self):
        bundle = fixture()
        expected = verify_slice_isomorphism(bundle)
        renumbered = bundle.circuit.replace(b'rc0_1', b'rc81_40').replace(b'rc2_2', b'rc82_41')
        aliases = {k: {'rc0_1': 'rc81_40', 'rc2_2': 'rc82_41'}.get(v, v) for k, v in bundle.aliases.items()}
        self.assertEqual(expected, verify_slice_isomorphism(bind(renumbered, aliases, bundle.contract)))
        tampered, _ = harness.wire_tamper(bundle)
        with self.assertRaisesRegex(ValueError, 'different topology or exact wire values'):
            verify_slice_isomorphism(tampered)
        self.assertNotEqual(slice_digests(tampered), expected)

    def test_stale_bundle_and_wrong_stamp(self):
        bundle = fixture()
        ports = harness.canonical(bundle.aliases)
        manifest = harness.canonical(dict(contract_sha256=bundle.contract.sha256,
                                          files={'loaded.spice': digest(bundle.circuit),
                                                 'port-nodes.json': digest(ports)}))
        with self.assertRaisesRegex(ValueError, 'manifest does not bind'):
            load_bundle(bundle.circuit.replace(b'12.5', b'15'), ports, manifest, bundle.contract)
        swapped = dict(bundle.aliases, Xsite00_Mqaccess_S='rc0_1')
        with self.assertRaisesRegex(ValueError, 'Invalid extracted access taps'):
            bind(bundle.circuit, swapped, bundle.contract)
        with self.assertRaisesRegex(ValueError, 'exact off-state stamp'):
            reduce_path(bundle, 0, 0, 'ss', stamps(bundle), opposing_q=(0, 0, 0, 0))
        with self.assertRaisesRegex(ValueError, 'exact off-state stamp'):
            reduce_path(bundle, 0, 0, 'tt', stamps(bundle, states=(0,)), opposing_q=(0, 1, 0, 0))
        for polarity in (0, (0,), (0, True, 0, 1)):
            with self.subTest(polarity=polarity), self.assertRaisesRegex(ValueError, 'opposing state'):
                reduce_path(bundle, 0, 0, 'tt', stamps(bundle), opposing_q=polarity)
        with self.assertRaisesRegex(ValueError, 'Invalid reduced SRAM target'):
            reduce_path(bundle, True, 0, 'tt', stamps(bundle), opposing_q=(0, 0, 0, 0))

    def test_flat_initial_q_matches_every_inactive_stamp(self):
        for member in ('8x2', '8x4'):
            bundle = fixture(member)
            table = stamps(bundle)
            for col in range(bundle.bits):
                for bit in (0, 1):
                    with self.subTest(member=member, col=col, bit=bit), TemporaryDirectory() as path:
                        probe = harness.Probe(member, 'tt', 0, col, bit)
                        with patch.object(harness, 'access_measure') as measure:
                            result = harness.pair_probe(None, Path(path)/'pair', bundle, probe, table)
                        flat_args, reduced_args = (call.args for call in measure.call_args_list)
                        deck, _, word, *_ = harness.bench(*flat_args[:4])
                        initial_line = next(line for line in deck.splitlines() if line.startswith('.ic '))
                        initial = dict(node.split('=') for node in initial_line.split()[1:])
                        actual = stamped_cells(reduced_args[4])
                        inactive = bundle.cells.keys() - flat_args[3]
                        self.assertTrue(result['active_row_retained'])
                        self.assertEqual(result['retained_cell_count'], bundle.bits + 4)
                        self.assertEqual(harness.active_row_extra(bundle, probe.row),
                                         tuple((probe.row, lane) for lane in range(bundle.bits)))
                        self.assertTrue(all((probe.row, lane) not in inactive for lane in range(bundle.bits)))
                        self.assertEqual(set(actual), inactive)
                        for row, lane in inactive:
                            q, qb = (f'v(xdut.{node.lower()})' for node in bundle.cell_nodes(row, lane))
                            self.assertEqual(float(initial[q]), actual[row, lane] * probe.voltage)
                            self.assertEqual(float(initial[qb]), (1 - actual[row, lane]) * probe.voltage)
                            self.assertEqual(actual[row, lane], 1 - ((word >> lane) & 1))

    def test_planted_electric_model_changes(self):
        bundle = fixture('8x2')
        table = stamps(bundle)
        args = (bundle, 0, 0, 'tt', table)
        ordinary = reduce_path(*args, opposing_q=(0, 1))
        half = reduce_path(*args, opposing_q=(0, 1), control='half_load')
        zero = reduce_path(*args, opposing_q=(0, 1), control='zero_leakage')
        identifiers = ('Coff_bl_2_0_0 ', 'Ioff_bl_2_0_0 ', 'Coff_wl_2_0_0 ')

        def stamp(raw, label):
            return float(next(line.split()[-1] for line in raw.decode('ascii').splitlines()
                              if line.startswith(label)))

        self.assertEqual(stamp(half, identifiers[0]), stamp(ordinary, identifiers[0]) / 2)
        self.assertEqual(stamp(half, identifiers[2]), stamp(ordinary, identifiers[2]) / 2)
        self.assertEqual(stamp(zero, identifiers[1]), 0.)
        neighbor = harness.weaker_neighbor(bundle, harness.Probe('8x2', 'tt', 0, 0, 1), bundle.circuit)
        # A same-row neighbor fault leaves every extracted wire card unchanged.
        self.assertEqual([x for x in neighbor.splitlines() if x[:1] in (b'R', b'C')],
                         [x for x in bundle.circuit.splitlines() if x[:1] in (b'R', b'C')])


class ReceiptTests(unittest.TestCase):
    def test_frozen_band_boundaries_and_planted_shifts(self):
        bands = {
            'delay_ps': (50., 1.), 'slew_ps': (100., 2.),
            'setup_ps': (50., 1.), 'hold_ps': (-256., 1.), 'min_period_ps': (1024., 1.),
            'min_pulse_width_high_ps': (512., 1.), 'min_pulse_width_low_ps': (512., 1.),
            'write_margin_v': (.3, .01), 'retention_v': (.8, .01),
        }
        bands.update({metric: (100., 5.) for metric, family in harness.METRICS.items() if family == 'energy'})
        self.assertEqual(set(bands), set(harness.METRICS))
        for metric, (reference, limit) in bands.items():
            with self.subTest(metric=metric):
                self.assertEqual(harness.allowance(metric, reference), limit)
                for sign in (-1, 1):
                    endpoint = reference + sign * limit
                    self.assertTrue(harness.residual(metric, 'spot', reference, endpoint)['passed'])
                    beyond = nextafter(endpoint, sign * inf)
                    self.assertFalse(harness.residual(metric, 'spot', reference, beyond)['passed'])
        self.assertEqual(harness.allowance('delay_ps', -200.), 2.)
        self.assertEqual(harness.allowance('slew_ps', 20.), 1.)
        for metric, shift in (('delay_ps', 1.5), ('setup_ps', 1.5),
                              ('write_margin_v', .012), ('retention_v', .012)):
            with self.subTest(planted=metric):
                reference = bands[metric][0]
                trial = dict(case_id='control', trials=[dict(flat=True, reduced=True, offset_ps=None)],
                             flat={metric: reference}, reduced={metric: reference + shift})
                result = harness.a2_summary({'8x4': {'comparisons': [trial]}})
                self.assertEqual(result['status'], 1)
                self.assertEqual(result['false_pass_count'], 0)
                self.assertEqual(result['band_failures'], [f'8x4/control/{metric}'])

    def test_hard_gate_and_signed_guardband(self):
        result = harness.aggregate([comparison(failed=True)])
        self.assertEqual(result['status'], 1)
        self.assertEqual(result['false_pass_count'], 1)
        result = harness.aggregate([comparison(bad_timing=True)])
        self.assertEqual(result['status'], 1)
        self.assertEqual(result['false_pass_count'], 0)
        self.assertEqual(result['distributions']['delay_ps']['signed_min'], -3.)
        self.assertEqual(result['distributions']['delay_ps']['guardband'], 3.)
        self.assertEqual(result['distributions']['delay_ps']['p99_abs'], 3.)

    def test_a2_fixed_stimulus_verdict_disagreement(self):
        for case_id, flat, reduced in (('replay', False, True), ('access', True, False)):
            with self.subTest(case=case_id):
                row = dict(case_id=case_id, trials=[dict(offset_ps=None, flat=flat, reduced=reduced)],
                           flat={}, reduced={})
                result = harness.a2_summary({'8x2': dict(comparisons=[row], audit_fraction=.05)})
                self.assertEqual(result['status'], 1)
                self.assertEqual(result['false_passes'], ['8x2/replay'] if reduced else [])
                self.assertEqual(result['false_pass_count'], int(reduced))
                self.assertEqual(result['failures'], ['8x2/access'] if flat else [])

    def test_coupling_control_requires_zero_false_passes(self):
        rows = [comparison(probe, bad_timing=True) for probe in harness.control_probes('coupling')]
        for row in rows:
            row['coupling_card'] = 'C_bl_adj BL0 BL1 3.8f\n'
        self.assertTrue(harness.control_detected('coupling', rows))
        rows[0] = dict(comparison(failed=True), coupling_card=rows[0]['coupling_card'])
        self.assertFalse(harness.control_detected('coupling', rows))

    def test_unretained_active_row_control_requires_energy_failure(self):
        bundle = fixture()
        probe, = harness.control_probes(harness.UNRETAINED_CONTROL)

        def measure(bundle, probe, offset, live, circuit, sim, path, *, flat):
            observation = comparison(probe)['trials'][0]['flat']
            if not flat and any(row == probe.row for row, _ in stamped_cells(circuit)):
                observation['metrics']['active_energy_fj'] = .90
            return observation

        with TemporaryDirectory() as root, patch.object(harness, 'access_measure', side_effect=measure):
            path = Path(root)
            table = stamps(bundle)
            ordinary = harness.pair_probe(None, path/'ordinary', bundle, probe, table)
            faulty = harness.pair_probe(None, path/'fault', bundle, probe, table, harness.UNRETAINED_CONTROL)
        self.assertEqual(harness.aggregate([ordinary])['status'], 0)
        self.assertTrue(ordinary['active_row_retained'])
        self.assertEqual(ordinary['retained_cell_count'], 8)
        self.assertFalse(faulty['active_row_retained'])
        self.assertEqual(faulty['retained_cell_count'], 6)
        result = harness.aggregate([faulty])
        self.assertEqual(result['status'], 1)
        self.assertEqual(result['band_failures'], [f'{probe.label}/active_energy_fj'])
        self.assertTrue(harness.control_detected(harness.UNRETAINED_CONTROL, [faulty]))
        self.assertFalse(harness.control_detected(harness.UNRETAINED_CONTROL, [ordinary]))

    def test_trial_integer_and_json_strictness(self):
        result = comparison()
        result['trials'][0]['flat']['readbacks']['0']['bit'] = True
        with self.assertRaisesRegex(ValueError, 'Invalid readback evidence'):
            harness.aggregate([result])
        for raw in (b'{"status":1,"status":0}', b'{"value":NaN}', b'{"value":1e99999}', b'{"a":"\xff"}'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                harness.parse(raw)

    def test_parent_permissions_and_no_replace(self):
        with TemporaryDirectory() as path:
            base = Path(path)
            output, stage = base/'output', base/'stage'
            output.mkdir()
            stage.mkdir()
            (output/'original').touch()
            with harness.directory(base) as fd, self.assertRaises(FileExistsError):
                harness.publish(output, stage.name, fd)
            self.assertTrue((output/'original').is_file())
            (base/'link').symlink_to(stage)
            with self.assertRaisesRegex(ValueError, 'Symlink'):
                with harness.directory(base/'link'):
                    self.fail('Accepted a symlink')
            base.chmod(0o777)
            try:
                with self.assertRaisesRegex(ValueError, 'Untrusted'):
                    with harness.directory(base):
                        self.fail('Accepted a world-writable parent')
            finally:
                base.chmod(0o700)

    def test_receipt_digest_before_schema(self):
        with TemporaryDirectory() as path:
            receipt = Path(path)/harness.RECEIPT
            receipt.write_bytes(harness.seal({'summary': {}}).replace(b'summary', b'changed'))
            with self.assertRaisesRegex(ValueError, 'digest or canonical encoding'):
                harness.verify(receipt)
            receipt.write_bytes(harness.seal({'summary': {}}))
            with self.assertRaisesRegex(ValueError, 'unexpected fields'):
                harness.verify(receipt)

    def test_comparison_exception_publishes_diagnostics(self):
        with TemporaryDirectory() as path, patch('sys.stderr', new_callable=StringIO) as stderr:
            out = Path(path)/'output'
            with harness.directory(out.parent) as parent:
                with self.assertRaisesRegex(ValueError, 'unreadable waveform'):
                    with harness.calibration_stage(out, parent) as stage:
                        trial = stage/'probe-000/0/flat'
                        trial.mkdir(parents=True)
                        (trial/'ngspice.log').write_text('diagnostic\n', encoding='ascii')
                        (trial/'wave.dat').write_bytes(b'partial')
                        raise ValueError('unreadable waveform')
            trial = out/'probe-000/0/flat'
            self.assertEqual((trial/'ngspice.log').read_text(encoding='ascii'), 'diagnostic\n')
            self.assertEqual((trial/'wave.dat').read_bytes(), b'partial')
            self.assertEqual(list(out.parent.iterdir()), [out])
            self.assertIn('Incomplete calibration diagnostics', stderr.getvalue())

    def test_constraint_safety_uses_a_shared_trial_inventory(self):
        probe = harness.Probe('4x2', 'tt', 0, 0, 1, 'setup')
        results = {}

        def measure(direction, at):
            if at not in results:
                trial = dict(offset_ps=at)
                for name, threshold in (('flat', 0.), ('reduced', -.5)):
                    passes = at >= threshold
                    readbacks = {str(i): dict(cell=True, mode='read', read=1, bit=1) for i in range(5)}
                    readbacks['1']['read'] = int(passes)
                    trial[name] = dict(passed=passes, metrics={}, readbacks=readbacks,
                                       deck_sha256='1'*64, circuit_sha256='2'*64)
                results[at] = trial
            return results[at][direction]['passed']

        estimates = {name: harness.bisect_constraint(lambda at: measure(name, at), -64., 64.)
                     for name in ('flat', 'reduced')}
        record = dict(probe=asdict(probe), coupling_card=None, estimates=estimates,
                      active_row_retained=True, retained_cell_count=6,
                      trials=[results[at] for at in sorted(results)])
        result = harness.aggregate([record])
        self.assertEqual(result['status'], 0)
        self.assertEqual(result['false_pass_count'], 0)
        with self.assertRaisesRegex(ValueError, 'bisection observation'):
            harness.aggregate([dict(record, trials=record['trials'][1:])])

    def test_reference_member_inventory(self):
        shard_counts = [len(harness.sweep.inventory(resolve_member(harness.MEMBERS[member])))
                        for member in ('8x2', '8x4')]
        self.assertEqual(shard_counts, [255, 279])
        fault = harness.slice_control(fixture('8x4'))
        self.assertEqual(fault['status'], 2)
        self.assertNotEqual(fault['before'][1], fault['after'][1])

    def test_sealed_a2_capture_is_read_only_and_binds_freeze(self):
        contract = resolve_member(harness.MEMBERS['8x2'])
        case = harness.sweep.Case('read', 'tt')
        shards = {'read-tt': [case]}
        expected = {'tt': {'circuit': '7'*64}}
        sample = dict(case=asdict(case), piece='8'*64, evidence={})
        with TemporaryDirectory() as path, patch.object(harness.sweep, 'inventory', return_value=shards):
            root = Path(path)
            shard = root/'collected/read-tt'
            (shard/'cases').mkdir(parents=True)
            data = harness.canonical(harness.sweep.freeze(contract, {}, shards) | {'inputs': expected})
            (root/'freeze.json').write_bytes(data)
            (shard/'freeze.json').write_bytes(data)
            raw = harness.canonical(dict(complete=True, expected_cases=1, completed_cases=1,
                                         missing=[], refused=[], samples=[sample]))
            (root/'collected/collection.json').write_bytes(raw)
            case_path = harness.sweep.case_path(shard, case)
            case_path.write_bytes(harness.canonical(sample))
            (root/'pipeline-result.json').write_bytes(harness.canonical(dict(
                status='pass', master=contract.data['master'], freeze_sha256=digest(data),
                collection_sha256=digest(raw),
            )))
            before = {file: file.read_bytes() for file in root.rglob('*.json')}
            with harness.directory(root) as fd:
                metadata, records = harness.sealed_cases('8x2', fd, contract, expected)
                self.assertEqual(metadata['freeze_sha256'], digest(data))
                self.assertEqual(records[case_path.name], sample)
                with self.assertRaisesRegex(ValueError, 'does not bind the live extracted macro'):
                    harness.sealed_cases('8x2', fd, contract, {'tt': {'circuit': '0'*64}})
            self.assertEqual(before, {file: file.read_bytes() for file in root.rglob('*.json')})


class SpotMatrixTests(unittest.TestCase):
    def run_matrix(self, out, *, fault=False):
        sim = RecordingSimulator()
        bundles = {member: fixture(member) for member in harness.MEMBERS}

        def capture(member):
            bundle = bundles[member]
            inputs = dict.fromkeys(('port-nodes.json', 'loads.json', 'core.gds', 'core.cdl'), '1'*64)
            return bundle, inputs | {'contract': bundle.contract.sha256, 'loaded.spice': digest(bundle.circuit)}

        def measure_stamps(sim, path, bundle, corner, temperature):
            self.assertIn(corner, ('sf', 'fs'))
            self.assertIn(temperature, (25, 125))
            return stamps(bundle, corner=corner, temperature=temperature,
                          model_sha256=digest(sim.models['zpdk45_corner.lib']))

        def measure_access(bundle, probe, offset, live, circuit, sim, path, *, flat):
            deck, _, _, ops, *_ = harness.bench(bundle, probe, offset, live)
            self.assertIn(f'.lib "zpdk45_corner.lib" {probe.corner}\n.temp {probe.temperature_c}\n', deck)
            self.assertIn('Vsupply vdd 0 1.0', deck)
            sim.run(path, deck, probe.corner, circuit)
            passed = offset is None or offset >= 340
            metrics = comparison(probe)['trials'][0]['flat']['metrics'] if offset is None else {}
            point = (probe.member, probe.corner, probe.temperature, probe.bit)
            if fault and not flat and point == ('8x4', 'fs', 125, 0):
                metrics['retention_v'] += .012
            readbacks = {str(i): dict(cell=passed, mode=mode, bit=(word >> probe.col) & 1,
                                     read=(word >> probe.col) & 1 if mode == 'read' else None)
                         for i, (mode, _, word) in enumerate(ops)}
            return dict(passed=passed, metrics=metrics, readbacks=readbacks,
                        deck_sha256=digest(deck.encode('ascii')), circuit_sha256=digest(circuit))

        def measure_leakage(bundle, probe, live, circuit, sim, path, *, flat, leakage):
            deck = '\n'.join(harness.spice_header(probe.corner, probe.temperature))
            sim.run(path, deck, probe.corner, circuit)
            energy = .04 if flat or stamped_cells(circuit) else 0.
            return dict(passed=True, metrics={'off_leakage_energy_fj': energy}, readbacks={},
                        deck_sha256=digest(deck.encode('ascii')), circuit_sha256=digest(circuit))

        output = StringIO()
        with (patch.object(harness, 'Simulator', return_value=sim),
              patch.object(harness, 'capture_bundle', side_effect=capture),
              patch.object(harness, 'measure_stamps', side_effect=measure_stamps),
              patch.object(harness, 'access_measure', side_effect=measure_access),
              patch.object(harness, 'off_bitline_measure', side_effect=measure_leakage),
              redirect_stdout(output), redirect_stderr(output)):
            status = harness.main(['sffs-matrix', '--pdk', str(out.parent/'pdk'), '--out', str(out), '--jobs', '2'])
        self.assertEqual(status, int(fault), output.getvalue())
        self.assertEqual(harness.verify(out), status)
        return (out/harness.RECEIPT).read_bytes()

    def test_complete_live_path_inventory_and_verified_controls(self):
        with TemporaryDirectory() as root:
            out = Path(root)/'matrix'
            payload = harness.parse(self.run_matrix(out))['payload']
            self.assertTrue(payload['sffs_matrix'])
            self.assertEqual(payload['band_policy'], 'sram_reduction_bands_v1')
            self.assertEqual(payload['summary']['false_pass_count'], 0)
            self.assertIsNone(payload['a2'])
            probes = [harness.parse_probe(row['probe']) for row in payload['comparisons']['calibration']]
            contexts = {(p.member, p.corner, p.temperature) for p in probes}
            self.assertEqual(contexts, {(m, c, t) for m in harness.MEMBERS for c in ('sf', 'fs') for t in (25, 125)})
            for context in contexts:
                point = [p for p in probes if (p.member, p.corner, p.temperature) == context]
                self.assertEqual({p.bit for p in point if p.axis == 'access'}, {0, 1})
                self.assertEqual(sum(p.axis == 'min_period' for p in point), 1)
            self.assertEqual(len({p.label for p in probes}), len(probes))
            control = payload['summary']['controls'][harness.SKEW_CONTROL]
            self.assertTrue(control['detected'])
            self.assertEqual(control['status'], 1)
            self.assertEqual(len(control['band_failures']), 2)
            self.assertFalse(list(out.rglob('*.dat')))

            for key, value, message in (('band_policy', 'provisional', 'qualification status'),
                                        ('ran_controls', True, 'spot matrix selection')):
                with self.subTest(key=key), self.assertRaisesRegex(ValueError, message):
                    harness.verify_payload(payload | {key: value})
            probes = payload['comparisons']['calibration']
            with self.assertRaisesRegex(ValueError, 'missing, extra or unordered probes'):
                harness.verify_payload(payload | {'comparisons': payload['comparisons'] | {'calibration': probes[1:]}})
            bad_context = deepcopy(payload)
            for stamp in bad_context['stamps'][0]['values']:
                stamp['temperature_c'] = 27
            with self.assertRaisesRegex(ValueError, 'Unexpected off-state stamp context'):
                harness.verify_payload(bad_context)
            bad_reference = deepcopy(payload)
            control = bad_reference['comparisons'][harness.SKEW_CONTROL][0]
            control['trials'][0]['flat']['deck_sha256'] = '3'*64
            with self.assertRaisesRegex(ValueError, 'Skew control does not match the flat reference'):
                harness.verify_payload(bad_reference)
            probes[0]['active_row_retained'] = False
            with self.assertRaisesRegex(ValueError, 'active-row retention evidence'):
                harness.verify_payload(payload)

    def test_neighbor_disturb_is_checked_before_victim_readback(self):
        bundle = fixture()
        probe = harness.Probe('8x4', 'sf', 7, 3, 0, temperature_c=125)
        victim, _, _ = harness.targets(bundle, probe.row, probe.col)
        extra = harness.active_row_extra(bundle, probe.row)
        live = retained_cells(bundle, probe.row, probe.col, extra=extra)
        _, signals, _, ops, rises, widths, *_ = harness.bench(bundle, probe, None, live)
        victim_window = rises[4] + widths[4] + 30

        def bounds(signal, start, stop):
            if signal.startswith('DOUT'):
                cycle = int(start // harness.PERIOD) - 1
                bit = (ops[cycle][2] >> probe.col) & 1
                return bit, bit
            return 0., 1.

        def cell_pass(wave, row, col, bit, start, stop):
            return (row, col, start) != (victim, probe.col, victim_window)

        with (TemporaryDirectory() as root,
              patch.object(harness, 'load_samples', return_value=([], dict.fromkeys(signals.values(), []))),
              patch.object(harness, 'Waveform') as wave,
              patch.object(harness, 'integrate', return_value=-.001),
              patch.object(harness, 'cell_pass', side_effect=cell_pass)):
            wave.return_value.bounds.side_effect = bounds
            result = harness.access_measure(bundle, probe, None, live, bundle.circuit, RecordingSimulator(),
                                            Path(root)/'probe', flat=True)
        self.assertFalse(result['passed'])
        self.assertFalse(result['readbacks']['4']['cell'])
        self.assertTrue(result['readbacks']['6']['cell'])

    def test_failing_matrix_probe_keeps_diagnostics(self):
        with TemporaryDirectory() as root:
            out = Path(root)/'matrix'
            payload = harness.parse(self.run_matrix(out, fault=True))['payload']
            summary = payload['summary']
            self.assertEqual(summary['false_pass_count'], 0)
            self.assertEqual(summary['calibration']['band_failures'], ['8x4/fs/125C/r7/c3/q0/access/retention_v'])
            files = list(out.rglob('wave.dat'))
            self.assertEqual(len(files), 2)
            self.assertTrue(all(path.with_name('ngspice.log').is_file() for path in files))

    def test_sffs_receipt_hash_seed_parity(self):
        script = """
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.test_v30_sram_reduction_equivalence import SpotMatrixTests

with TemporaryDirectory() as root:
    print(SpotMatrixTests().run_matrix(Path(root)/'matrix').hex())
"""
        receipts = [subprocess.run([sys.executable, '-B', '-c', script], cwd=harness.ROOT,
                                   env=os.environ | {'PYTHONHASHSEED': seed}, check=True, capture_output=True).stdout
                    for seed in ('1', '42')]
        self.assertEqual(*receipts)


class A2TerminalRetryTests(unittest.TestCase):
    def setUp(self):
        self.bundle = fixture('8x2')
        self.contract = self.bundle.contract
        self.table = {('tt', 27): stamps(self.bundle)}
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.sim = harness.Simulator.__new__(harness.Simulator)
        self.sim.binary = 'ngspice'
        self.sim.env = {}
        self.sim.models = RecordingSimulator.models
        self.launch = self.enterContext(patch.object(harness.subprocess, 'run'))
        self.set_case(harness.sweep.Case('clock', 'tt', pin='minimum_period', mode='write/read'), 395)

    def set_case(self, case, offset):
        self.case, self.offset = case, offset
        self.plan = harness.sweep.plan_for(self.contract, case, offset)

    def simulate(self, *attempts):
        outcomes = iter(attempts)

        def run(args, *, cwd, stdout, **kwargs):
            outcome = next(outcomes)
            deck = (cwd/'bench.cir').read_text(encoding='ascii')
            for line in deck.splitlines():
                if line.startswith('wrdata '):
                    _, filename, *signals = line.split()
                    stop = outcome.get(filename, self.plan.end_ps)
                    values = ''.join(' -1e-6' if signal == 'i(vsupply)' else ' 0' for signal in signals)
                    (cwd/filename).write_text(f'time {" ".join(signals)}\n0{values}\n{stop*1e-12:.16e}{values}\n')
            if 'abort_ps' in outcome:
                time = outcome['abort_ps'] * 1e-12
                log = (' Reference value :  9.99700e-09\rdoAnalyses: TRAN:  Timestep too small; '
                       f'time = {time:.15g}, timestep = 1.25e-24: trouble with node "vsupply#branch"\n\n'
                       'run simulation(s) aborted\n' + outcome.get('extra_error', ''))
                stdout.write(log.encode('ascii'))
            return subprocess.CompletedProcess(args, outcome.get('returncode', 0))

        self.launch.reset_mock()
        self.launch.side_effect = run

    def trial(self, path):
        return harness.a2_trial(self.sim, path, self.bundle, self.case, self.offset, self.table)

    def assert_decks(self, path, *decks):
        self.assertEqual(self.launch.call_count, len(decks))
        for attempt, (call, deck) in enumerate(zip(self.launch.call_args_list, decks, strict=True)):
            run_dir = path if attempt == 0 else path/f'retry-{attempt}'
            self.assertEqual(call.kwargs['cwd'], run_dir)
            expected = deck.replace('.control\n', '.control\nset klu\n').replace('"circuit.cdl"', '"circuit.spice"')
            self.assertEqual((run_dir/'bench.cir').read_text(), expected)
            self.assertEqual((run_dir/'circuit.spice').read_bytes(), (path/'circuit.spice').read_bytes())

    def test_terminal_abort_retries_without_terminal_points(self):
        self.set_case(harness.sweep.Case('standby', 'tt'), None)
        self.simulate(dict(abort_ps=self.plan.end_ps), {})
        path = self.root/'trial'
        passed, evidence = self.trial(path)
        self.assertTrue(passed)
        self.assertAlmostEqual(evidence['leakage_uw'], 1.)
        self.assert_decks(path, harness.sweep.deck_for(self.contract, self.plan),
                          harness.sweep.deck_for(self.contract, self.plan, terminal_points=False))

    def test_second_terminal_abort_uses_padded_clock_evidence(self):
        stop = harness.sweep.padded_stop(self.plan)
        abort = dict(abort_ps=self.plan.end_ps)
        self.simulate(abort, abort, {'waveform.dat': stop, 'supply.dat': stop})
        path = self.root/'trial'
        evidence = (True, {'interval_ps': self.offset})
        with (patch.object(harness.sweep, 'measure') as measure,
              patch.object(harness.sweep, 'clock_evidence', return_value=evidence) as clock_evidence):
            self.assertEqual(self.trial(path), evidence)
        measure.assert_not_called()
        clock_evidence.assert_called_once()
        run_dir, contract, plan, wave = clock_evidence.call_args.args
        self.assertEqual((run_dir, contract, plan), (path/'retry-2', self.contract, self.plan))
        self.assertAlmostEqual(wave.times[-1], stop)
        self.assert_decks(path, harness.sweep.deck_for(self.contract, self.plan),
                          harness.sweep.deck_for(self.contract, self.plan, terminal_points=False),
                          harness.sweep.clock_deck(self.contract, self.plan, terminal_points=False, stop_ps=stop))

    def test_nonzero_exit_with_complete_terminal_abort_is_not_retried(self):
        for returncode in (1, -11):
            with self.subTest(returncode=returncode):
                abort = dict(abort_ps=self.plan.end_ps, returncode=returncode)
                self.simulate(abort, abort, abort)
                path = self.root/f'trial-{returncode}'
                with self.assertRaisesRegex(ValueError, 'ngspice refused') as raised:
                    self.trial(path)
                self.assertEqual(self.launch.call_count, 1)
                self.assertEqual(raised.exception.returncode, returncode)
                self.assertTrue(harness.a2_terminal_abort(path, self.contract, self.plan))

    def test_read_terminal_abort_is_not_retried(self):
        self.set_case(harness.sweep.Case('read', 'tt'), None)
        self.simulate(dict(abort_ps=self.plan.end_ps))
        path = self.root/'trial'
        with self.assertRaisesRegex(ValueError, 'ngspice refused trial'):
            self.trial(path)
        self.launch.assert_called_once()
        self.assertTrue(harness.a2_terminal_abort(path, self.contract, self.plan))

    def test_setup_terminal_abort_on_both_decks_is_raised(self):
        pin = self.contract.port_bits['DIN'][-1]
        self.set_case(harness.sweep.Case('setup', 'tt', pin=pin, mode='write', direction='rise'), 10.)
        abort = dict(abort_ps=self.plan.end_ps)
        self.simulate(abort, abort)
        path = self.root/'trial'
        with self.assertRaisesRegex(ValueError, 'ngspice refused retry-1'):
            self.trial(path)
        self.assert_decks(path, harness.sweep.deck_for(self.contract, self.plan),
                          harness.sweep.deck_for(self.contract, self.plan, terminal_points=False))

    def test_incomplete_or_unexpected_abort_is_not_retried(self):
        end = self.plan.end_ps
        invalid = (
            dict(abort_ps=end/2),
            {'abort_ps': end, 'waveform.dat': end/2},
            {'abort_ps': end, 'supply.dat': end/2},
            dict(abort_ps=end, extra_error='Error: unexpected simulator failure\n'),
        )
        for index, outcome in enumerate(invalid):
            with self.subTest(outcome=outcome):
                self.simulate(outcome)
                with self.assertRaisesRegex(ValueError, 'ngspice refused trial'):
                    self.trial(self.root/f'trial-{index}')
                self.launch.assert_called_once()

    def test_padded_clock_requires_both_traces_at_padded_stop(self):
        stop = harness.sweep.padded_stop(self.plan)
        abort = dict(abort_ps=self.plan.end_ps)
        for filename, other in (('waveform.dat', 'supply.dat'), ('supply.dat', 'waveform.dat')):
            with self.subTest(truncated=filename), patch.object(harness.sweep, 'clock_evidence') as measure:
                self.simulate(abort, abort, {other: stop})
                path = self.root/f'trial-{filename}'
                with self.assertRaisesRegex(ValueError, 'Incomplete padded clock transient'):
                    self.trial(path)
                self.assertEqual(self.launch.call_count, 3)
                measure.assert_not_called()


class A2ReplayTests(unittest.TestCase):
    def test_trial_stamps_each_column_for_access_and_programmed_standby(self):
        sim = RecordingSimulator()
        for member in ('8x2', '8x4'):
            bundle = fixture(member)
            table = {('tt', 27): stamps(bundle)}
            word = 0b1101 & ((1 << bundle.bits)-1)
            for kind in ('read', 'standby'):
                with self.subTest(member=member, kind=kind), TemporaryDirectory() as root:
                    case = harness.sweep.Case(kind, 'tt', word=word)
                    path = Path(root)/'trial'
                    with patch.object(harness.sweep, 'measure', return_value=(True, {})) as measure:
                        self.assertEqual(harness.a2_trial(sim, path, bundle, case, None, table), (True, {}))
                    plan = measure.call_args.args[2]
                    keep = retained_cells(bundle, plan.address, 0, extra=harness.active_row_extra(bundle, plan.address))
                    if kind == 'read':
                        keep |= {(row, col) for _, row, _ in plan.cycles() for col in range(bundle.bits)}
                    expected = {(row, col): ((word >> col) & 1) ^ (kind == 'read')
                                for row, col in bundle.cells.keys() - keep}
                    self.assertTrue(expected)
                    self.assertEqual(stamped_cells((path/'circuit.spice').read_bytes()), expected)
                    self.assertIn('.include "circuit.spice"', (path/'bench.cir').read_text(encoding='ascii'))

    def test_comparison_replays_saved_constraint_bracket(self):
        bundle = fixture('8x2')
        pin = bundle.contract.port_bits['DIN'][-1]
        case = harness.sweep.Case('setup', 'tt', pin=pin, mode='write', direction='rise')
        limits = harness.sweep.search_range(case)
        saved = harness.bisect_constraint(lambda at: at >= 10., *limits)
        table = {('tt', 27): stamps(bundle)}

        def measure(path, contract, plan):
            return plan.constraint.offset_ps >= 10., {}

        with TemporaryDirectory() as root, patch.object(harness.sweep, 'measure', side_effect=measure) as mock:
            record = harness.a2_comparison(RecordingSimulator(), Path(root)/'setup', bundle, case, saved, table, 0)
        self.assertEqual(record['trials'], [
            dict(offset_ps=saved['fail_ps'], flat=False, reduced=False),
            dict(offset_ps=saved['pass_ps'], flat=True, reduced=True),
        ])
        self.assertEqual(record['flat'], {'setup_ps': saved['estimate_ps']})
        self.assertEqual(record['reduced'], record['flat'])
        offsets = [call.args[2].constraint.offset_ps for call in mock.call_args_list]
        self.assertEqual(offsets[:2], [saved['fail_ps'], saved['pass_ps']])
        self.assertEqual(len(offsets), 2)
        self.assertEqual(record['constraint'], dict(bracket_mode='reused_1ps', audit_mismatch=False,
                                                    spices_saved=7, search_trials=[]))

    def test_warm_fallback_accepts_adjacent_clock_leaves(self):
        for pin, shift in (('minimum_period', -.944), ('min_pulse_width_high', .9746)):
            with self.subTest(pin=pin):
                case = harness.sweep.Case('clock', 'tt', pin=pin, mode='write/write')
                case_id = harness.sweep.case_path(Path(), case).stem
                limits = harness.sweep.search_range(case)
                saved = harness.bisect_constraint(lambda at: at >= sum(limits) / 2, *limits)
                threshold = saved['fail_ps'] if shift < 0 else nextafter(saved['pass_ps'], inf)
                row = harness.constraint_comparison(case_id, case, saved, lambda at: at >= threshold, .05)
                harness.validate_constraint(row, case, .05)
                self.assertEqual([(t['flat'], t['reduced']) for t in row['trials']],
                                 [(False, shift < 0), (True, shift < 0)])
                result = harness.a2_summary({'8x2': dict(comparisons=[row], audit_fraction=.05)})
                self.assertAlmostEqual(result['residuals'][0]['signed'], shift, places=4)
                self.assertEqual(result['status'], 0)
                self.assertEqual(result['false_pass_count'], 0)
                self.assertEqual(result['failures'], [])
                self.assertEqual(result['band_failures'], [])
                self.assertEqual(result['constraint_stats'], dict(
                    total_constraints=1, reused_1ps=0, audited_full=0, warm_fallback=1,
                    audit_mismatches=0, spices_saved=0, endpoint_fail_flips=int(shift < 0),
                    endpoint_pass_flips=int(shift > 0)))

    def test_warm_fallback_rejects_nonmonotone_reduced_response_inside_band(self):
        case = harness.sweep.Case('setup', 'tt')
        case_id = harness.sweep.case_path(Path(), case).stem
        saved = dict(fail_ps=9, pass_ps=10, estimate_ps=9.5)
        row = harness.constraint_comparison(case_id, case, saved, lambda at: at == 9 or at > 10, .05)
        harness.validate_constraint(row, case, .05)
        self.assertEqual(row['reduced'], {'setup_ps': 10.5})
        self.assertEqual(row['constraint']['bracket_mode'], 'warm_fallback')
        self.assertFalse(row['constraint']['audit_mismatch'])

        result = harness.a2_summary({'8x2': dict(comparisons=[row], audit_fraction=.05)})
        self.assertNotEqual(result['status'], 0)
        self.assertEqual(result['failures'], [f'8x2/{case_id}'])
        self.assertEqual(result['band_failures'], [])
        self.assertEqual(result['false_pass_count'], 0)

    def test_warm_fallback_estimate_band_and_missing_bracket(self):
        # Isolate the summary's estimate and missing-bracket gates from deep-fail probes.
        for estimate, false_pass, band_failure in (
            (8.052, 1, True), (8.99, 1, True), (11.01, 0, True), (11.948, 0, True), (None, 0, False),
        ):
            with self.subTest(estimate=estimate):
                row = dict(case_id='clock', flat={'min_period_ps': 10.},
                           reduced={'min_period_ps': estimate} if estimate is not None else {},
                           trials=[dict(offset_ps=9.5, flat=False, reduced=True),
                                   dict(offset_ps=10.5, flat=True, reduced=True)],
                           constraint=dict(bracket_mode='warm_fallback', audit_mismatch=False,
                                           spices_saved=0, search_trials=[]))
                result = harness.a2_summary({'8x2': dict(comparisons=[row], audit_fraction=.05)})
                self.assertEqual(result['status'], 1)
                self.assertEqual(result['false_pass_count'], false_pass)
                self.assertEqual(result['band_failures'], ['8x2/clock/min_period_ps'] if band_failure else [])
                self.assertEqual(result['failures'], ['8x2/clock'] if estimate is None else [])

    def test_deep_fail_cutoff_is_inclusive_even_with_in_band_estimate(self):
        # Isolate the summary's probe gate by keeping the estimate in band in every case.
        for offset, unsafe in ((8., True), (8.5, True), (nextafter(8.5, inf), False)):
            with self.subTest(offset=offset):
                row = dict(case_id='clock', flat={'min_period_ps': 10.}, reduced={'min_period_ps': 9.},
                           trials=[dict(offset_ps=9.5, flat=False, reduced=True),
                                   dict(offset_ps=10.5, flat=True, reduced=True)],
                           constraint=dict(bracket_mode='warm_fallback', audit_mismatch=False, spices_saved=0,
                                           search_trials=[dict(offset_ps=offset, reduced=True)]))
                result = harness.a2_summary({'8x2': dict(comparisons=[row], audit_fraction=.05)})
                self.assertEqual(result['status'], int(unsafe))
                self.assertEqual(result['false_passes'], ['8x2/clock'] if unsafe else [])
                self.assertEqual(result['false_pass_count'], int(unsafe))
                self.assertEqual(result['band_failures'], [])

    def test_default_audit_fails_closed_on_nonmonotonic_crossing(self):
        contract = resolve_member(harness.MEMBERS['8x2'])
        setup = ((case, harness.sweep.case_path(Path(), case).stem) for case in harness.a2_cases(contract, ['tt'])
                 if case.kind == 'setup')
        case, case_id = next((case, case_id) for case, case_id in setup if harness.should_audit_constraint(case_id))
        saved = dict(fail_ps=9, pass_ps=10, estimate_ps=9.5)
        for predicate, mismatch in ((lambda at: at >= 10, False), (lambda at: at >= 8 and at != 9, True)):
            with self.subTest(mismatch=mismatch):
                row = harness.constraint_comparison(case_id, case, saved, predicate, .05)
                harness.validate_constraint(row, case, .05)
                self.assertEqual(row['constraint']['bracket_mode'], 'audited_full')
                self.assertIs(row['constraint']['audit_mismatch'], mismatch)
                summary = harness.a2_summary({'8x2': dict(comparisons=[row], audit_fraction=.05)})
                self.assertEqual(summary['status'], int(mismatch))
                self.assertEqual(summary['false_pass_count'], int(mismatch))
                self.assertEqual(summary['failures'], [f'8x2/{case_id}'] if mismatch else [])
                self.assertEqual(summary['constraint_stats']['audit_mismatches'], int(mismatch))
                if mismatch:
                    self.assertEqual(summary['band_failures'], [f'8x2/{case_id}/setup_ps'])
                else:
                    # Check the audit gate in isolation with an in-band estimate and clean probes.
                    in_band = dict(row, constraint=row['constraint'] | {'audit_mismatch': True})
                    audit_only = harness.a2_summary({'8x2': dict(comparisons=[in_band], audit_fraction=.05)})
                    self.assertEqual(audit_only['band_failures'], [])
                    self.assertEqual(audit_only['false_pass_count'], 0)
                    self.assertEqual(audit_only['failures'], [])
                    self.assertEqual(audit_only['status'], 1)

    def test_leaf_reuse_and_disagreement_match_full_search_across_frozen_inventory(self):
        counts = dict(setup=0, hold=0, clock=0)
        for member in harness.A2_MEMBERS:
            contract = resolve_member(harness.MEMBERS[member])
            comparisons = []
            cases = [case for case in harness.a2_cases(contract, ['tt', 'ss', 'ff'])
                     if case.kind in harness.A2_CONSTRAINTS]
            for index, case in enumerate(cases):
                counts[case.kind] += 1
                case_id = harness.sweep.case_path(Path(), case).stem
                low, high = harness.sweep.search_range(case)
                flat_threshold = low + (high - low) * (.25 + (index % 512) / 1024)
                saved = harness.bisect_constraint(lambda at: at >= flat_threshold, low, high)
                fail, passed = saved['fail_ps'], saved['pass_ps']
                metric = harness.constraint_metric(case)
                for threshold, fraction, mode in (
                    (flat_threshold, 0, 'reused_1ps'),
                    (flat_threshold, 1, 'audited_full'),
                    (fail, 0, 'warm_fallback'),
                    (nextafter(passed, inf), 0, 'warm_fallback'),
                ):
                    with self.subTest(member=member, case=case.label, threshold=threshold, fraction=fraction):
                        offsets = []

                        def simulate(at):
                            offsets.append(at)
                            return at >= threshold

                        full = harness.bisect_constraint(simulate, low, high)
                        cached_offsets = list(dict.fromkeys([fail, passed, *offsets]))
                        offsets.clear()

                        row = harness.constraint_comparison(case_id, case, saved, simulate, fraction)
                        comparisons.append(row)
                        self.assertEqual(row['reduced'], {metric: full['estimate_ps']})
                        self.assertEqual(row['trials'], [
                            dict(offset_ps=fail, flat=False, reduced=fail >= threshold),
                            dict(offset_ps=passed, flat=True, reduced=passed >= threshold),
                        ])
                        details = row['constraint']
                        self.assertEqual(details['bracket_mode'], mode)
                        self.assertFalse(details['audit_mismatch'])
                        if mode == 'reused_1ps':
                            self.assertEqual((full['fail_ps'], full['pass_ps']), (fail, passed))
                            self.assertEqual(offsets, [fail, passed])
                            self.assertEqual(details['spices_saved'], len(cached_offsets) - 2)
                        else:
                            self.assertEqual(offsets, cached_offsets)
                            self.assertEqual(details['spices_saved'], 0)
            summary = harness.a2_summary({member: dict(comparisons=comparisons)})
            self.assertEqual(summary['status'], 0, (summary['failures'], summary['band_failures'],
                                                   summary['false_passes']))
        self.assertEqual(counts, dict(setup=2880, hold=2880, clock=2016))

    def test_agreeing_safety_probes_on_non_leaf_use_frozen_search(self):
        for case, fail, passed, threshold in (
            (harness.sweep.Case('setup', 'tt'), -2., 2., 0.),
            (harness.sweep.Case('hold', 'tt'), 9.5, 10.5, 10.),
            (harness.sweep.Case('clock', 'tt', pin='minimum_period', mode='write/write'), 300, 301, 300.5),
        ):
            with self.subTest(case=case.label):
                case_id = harness.sweep.case_path(Path(), case).stem
                offsets = []

                def simulate(at):
                    offsets.append(at)
                    return at >= threshold

                full = harness.bisect_constraint(simulate, *harness.sweep.search_range(case))
                expected_offsets = list(dict.fromkeys([fail, passed, *offsets]))
                offsets.clear()
                saved = dict(fail_ps=fail, pass_ps=passed, estimate_ps=(fail + passed) / 2)
                row = harness.constraint_comparison(case_id, case, saved, simulate, 0)
                harness.validate_constraint(row, case, 0)
                self.assertEqual(row['constraint']['bracket_mode'], 'warm_fallback')
                self.assertEqual(row['reduced'], {harness.constraint_metric(case): full['estimate_ps']})
                self.assertEqual(offsets, expected_offsets)

    def test_jobs_and_audit_fraction_validation(self):
        with patch.object(harness.os, 'cpu_count', return_value=20), patch.dict(os.environ, {}, clear=True):
            self.assertEqual(harness.worker_count(), 12)
            os.environ['ZPDK45_JOBS'] = '16'
            self.assertEqual(harness.worker_count(), 16)
            self.assertEqual(harness.worker_count(30), 20)
            self.assertEqual(harness.worker_count(8), 8)
            for value in (0, -1, True, 3.5, 'false'):
                with self.subTest(jobs=value), self.assertRaises(ValueError):
                    harness.worker_count(value)
        for value in (float('nan'), float('inf'), -0.01, 1.01, True):
            with self.subTest(fraction=value), self.assertRaises(ValueError):
                harness.should_audit_constraint('case', value)
        self.assertFalse(harness.should_audit_constraint('case', 0))
        self.assertTrue(harness.should_audit_constraint('case', 1))

    def test_evaluate_validates_inventory_and_retains_planted_false_pass(self):
        bundles = {member: fixture(member) for member in ('8x2', '8x4')}
        cases = [harness.sweep.Case('read', 'tt', word=2),
                 harness.sweep.Case('replay', 'tt', pin='read', mode='on-grid')]
        shard_inventory = {'read-tt': cases[:1], 'replay-tt': cases[1:]}
        filenames = [harness.sweep.case_path(Path(), case).name for case in cases]
        archived, inputs, tables = {}, {}, {}
        for member, bundle in bundles.items():
            circuit_hash = digest(bundle.circuit)
            inputs[member] = {'loaded.spice': circuit_hash}
            metadata = dict(freeze_sha256='1'*64, collection_sha256='2'*64, loaded_spice_sha256=circuit_hash,
                            cases=2, shard_sha256={shard: '3'*64 for shard in shard_inventory})
            evidence = {'timing': {pin: dict(delay_ps=100., transition_ps=20.)
                                   for pin in bundle.contract.port_bits['DOUT']}}
            archived[member] = metadata, {
                filenames[0]: dict(evidence=evidence),
                filenames[1]: dict(primary_case=asdict(cases[0]), offset_ps=None,
                                   passed=member == '8x2', evidence=evidence),
            }
            tables[member, 'tt', 27] = stamps(bundle)

        def measure(path, contract, plan):
            return True, {'timing': {pin: dict(delay_ps=100., transition_ps=20.)
                                     for pin in contract.port_bits['DOUT']}}

        def independent(path, contract, plan):
            self.assertEqual((path/'spice.log').read_bytes(), (path/'ngspice.log').read_bytes())
            self.assertIn('wrdata waveform.dat', (path/'bench.cir').read_text(encoding='ascii'))
            return measure(path, contract, plan)

        with (TemporaryDirectory() as root, ThreadPoolExecutor(max_workers=2) as pool,
              patch.object(harness.sweep, 'inventory', return_value=shard_inventory),
              patch.object(harness.sweep, 'measure', side_effect=measure),
              patch.object(harness.sweep, 'independent_evidence', side_effect=independent)):
            report = harness.evaluate_a2(archived, RecordingSimulator(), Path(root), bundles, tables, ['tt'], pool)
            harness.validate_a2_report(report, inputs, ['tt'])
            with self.assertRaisesRegex(ValueError, 'incorrect A2 comparison inventory'):
                harness.validate_a2_report(report, inputs, ['ss'])
            case_id = Path(filenames[1]).stem
            failed = Path(root)/f'a2-8x4-{case_id}/0'
            waveforms = list(Path(root).rglob('*.dat'))
            self.assertEqual(waveforms, [failed/'waveform.dat'])
            self.assertEqual(len(list(Path(root).rglob('ngspice.log'))), 4)
        result = harness.a2_summary(report)
        self.assertEqual(result['status'], 1)
        self.assertEqual(result['false_pass_count'], 1)
        self.assertEqual(result['false_passes'], [f'8x4/{case_id}'])
        self.assertEqual(result['band_failures'], [])
        self.assertEqual(result['failures'], [])
        summary = harness.summarize(dict(comparisons={'calibration': [comparison()]}, a2=report,
                                         slice_control=None))
        self.assertEqual(summary['status'], 1)
        self.assertEqual(summary['false_pass_count'], 1)


class DistributedA2Tests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(TemporaryDirectory()))
        self.pdk = self.root/'pdk'
        self.store = self.root/'store'
        self.shards = self.root/'shards'
        self.pdk.mkdir()
        self.shards.mkdir()
        self.plan = self.root/'plan'/'plan.json'
        self.out = self.root/'report'
        self.sim = RecordingSimulator()
        self.bundles = {member: fixture(member) for member in harness.A2_MEMBERS}
        self.inputs = {}
        self.inventories = {}
        for member, bundle in self.bundles.items():
            contract = bundle.contract
            self.inputs[member] = dict.fromkeys(
                ('loaded.spice', 'port-nodes.json', 'loads.json', 'core.gds', 'core.cdl'), digest(bundle.circuit))
            self.inputs[member]['contract'] = contract.sha256
            pin = contract.port_bits['DIN'][-1]
            self.inventories[member] = {
                'setup-tt': [harness.sweep.Case('setup', 'tt', pin=pin, mode='write', direction='rise')],
                'read-ss': [harness.sweep.Case('read', 'ss', word=1)],
                'read-tt': [harness.sweep.Case('read', 'tt', word=2)],
                'hold-tt': [harness.sweep.Case('hold', 'tt', pin=pin, mode='write', direction='fall')],
            }
            self.seal_member(member, bundle, self.inventories[member])
        stack.enter_context(patch.object(harness, 'Simulator', return_value=self.sim))
        stack.enter_context(patch.object(harness, 'capture_bundle',
                                        side_effect=lambda member: (self.bundles[member], self.inputs[member])))
        stack.enter_context(patch.object(harness, 'frozen_inputs', side_effect=self.frozen_inputs))
        stack.enter_context(patch.object(harness.sweep, 'inventory', side_effect=self.inventory))
        self.stamps = stack.enter_context(patch.object(harness, 'measure_stamps', return_value={}))
        self.trial = stack.enter_context(patch.object(harness, 'a2_trial', side_effect=self.trial_result))

    def inventory(self, contract):
        return self.inventories[contract.data['master'].removeprefix('ZPDK45_SRAM_').lower()]

    @staticmethod
    def frozen_inputs(sim, member, bundle, inputs):
        return {'tt': {'circuit': inputs['loaded.spice']}}

    @staticmethod
    def timing(contract, delay):
        return {'timing': {pin: dict(delay_ps=delay, transition_ps=20.) for pin in contract.port_bits['DOUT']}}

    def seal_member(self, member, bundle, inventory):
        def threshold(at):
            return at >= 10.

        base = self.store/harness.MEMBERS[member].lower()
        live = self.frozen_inputs(self.sim, member, bundle, self.inputs[member])
        frozen = harness.canonical(harness.sweep.freeze(bundle.contract, {}, inventory) | {'inputs': live})
        samples = []
        for name, cases in inventory.items():
            path = base/'collected'/name
            (path/'cases').mkdir(parents=True)
            (path/'freeze.json').write_bytes(frozen)
            for case in cases:
                data = (harness.bisect_constraint(threshold, *harness.sweep.search_range(case))
                        if case.kind in harness.A2_CONSTRAINTS else dict(evidence=self.timing(bundle.contract, 100.)))
                record = dict(case=asdict(case), **data)
                harness.sweep.case_path(path, case).write_bytes(harness.canonical(record))
                samples.append(record)
        collected = harness.canonical(dict(complete=True, expected_cases=len(samples), completed_cases=len(samples),
                                           missing=[], refused=[], samples=samples))
        (base/'collected'/'collection.json').write_bytes(collected)
        (base/'pipeline-result.json').write_bytes(harness.canonical(dict(
            status='pass', master=bundle.contract.data['master'],
            freeze_sha256=digest(frozen), collection_sha256=digest(collected))))

    def trial_result(self, sim, path, bundle, case, offset, table, **kwargs):
        path.mkdir()
        (path/'ngspice.log').touch()
        (path/'waveform.dat').touch()
        if case.kind in harness.A2_CONSTRAINTS:
            return offset >= 10., None
        return True, self.timing(bundle.contract, 100. + .5*case.word)

    def command(self, *args):
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors:
            status = harness.main([str(arg) for arg in args])
        self.diagnostic = errors.getvalue()
        return status

    def plan_fixture(self, *extra):
        return self.command('plan-a2', '--pdk', self.pdk, '--a2-store', self.store,
                            '--out', self.plan.parent, '--corners', 'tt,ss', '--shards-per-job', 2, *extra)

    def run_job(self, job_id):
        return self.command('run-a2-shard', '--plan', self.plan, '--shard-id', job_id, '--pdk', self.pdk,
                            '--a2-store', self.store, '--out', self.shards/job_id, '--jobs', 2)

    def reduce_fixture(self, *extra):
        return self.command('reduce-a2', '--plan', self.plan, '--shards-dir', self.shards, '--out', self.out, *extra)

    def run_jobs(self, *extra):
        self.assertEqual(self.plan_fixture(*extra), 0, self.diagnostic)
        plan = harness.parse(self.plan.read_bytes())['payload']
        for job_id in reversed(plan['jobs']):
            self.assertEqual(self.run_job(job_id), 0, self.diagnostic)
        return plan

    def test_distributed_output_matches_serial_summary_and_evidence(self):
        plan = self.run_jobs('--wq-shards-dir', self.shards, '--wq-work-root', self.root/'wq',
                             '--wq-archive-sha', 'f'*40)
        self.assertEqual(len(plan['jobs']), 6)
        self.assertEqual(self.stamps.call_count, 6)
        self.assertEqual(stat.S_IMODE(self.plan.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.plan.stat().st_mode), 0o600)
        for path in self.shards.iterdir():
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((path/harness.SHARD_RESULT).stat().st_mode), 0o600)
            self.assertFalse(list(path.rglob('*.dat')))
            self.assertTrue(list(path.rglob('ngspice.log')))
        queue = self.plan.parent/'wq-shards.jsonl'
        rows = [harness.parse(line) for line in queue.read_bytes().splitlines()]
        self.assertEqual([row['name'] for row in rows], sorted(plan['jobs']))
        self.assertTrue(all('run-a2-shard' in row['cmd'] for row in rows))
        self.assertTrue(all(row['archive_sha'] == 'f'*40 for row in rows))
        archived = harness.audit_a2(self.store, self.sim, self.bundles, self.inputs)
        with ThreadPoolExecutor(max_workers=1) as pool:
            direct = harness.evaluate_a2(archived, self.sim, self.root, self.bundles, {}, plan['corners'], pool)
        self.assertEqual(self.reduce_fixture(), 0, self.diagnostic)
        self.assertEqual(self.command('verify', '--receipt', self.out), 0, self.diagnostic)
        receipt = self.out/harness.RECEIPT
        self.assertEqual(stat.S_IMODE(receipt.stat().st_mode), 0o600)
        payload = harness.parse(receipt.read_bytes())['payload']
        self.assertEqual(payload['band_policy'], 'sram_reduction_bands_v1')
        with self.assertRaisesRegex(ValueError, 'Unknown A2 receipt schema'):
            harness.verify_payload(payload | {'band_policy': 'provisional'})
        self.assertEqual(harness.canonical(payload['a2']), harness.canonical(direct))
        self.assertEqual(harness.canonical(payload['summary']), harness.canonical(harness.a2_summary(direct)))
        self.assertEqual(payload['summary']['false_pass_count'], 0)
        self.assertEqual(payload['summary']['constraint_stats']['total_constraints'], 4)
        payload['summary']['constraint_stats']['spices_saved'] += 1
        receipt.write_bytes(harness.seal(payload))
        self.assertEqual(self.command('verify', '--receipt', self.out), 2)
        self.assertIn('Receipt summary differs', self.diagnostic)

    def test_warm_fallback_shards_reduce_and_verify_with_both_endpoint_flips(self):
        def shifted_trial(sim, path, bundle, case, offset, table, **kwargs):
            passed, evidence = self.trial_result(sim, path, bundle, case, offset, table, **kwargs)
            if case.kind in harness.A2_CONSTRAINTS:
                return offset >= (9. if case.kind == 'setup' else 11.), evidence
            return passed, evidence

        self.trial.side_effect = shifted_trial
        self.run_jobs('--members', '8x2')
        self.assertEqual(self.reduce_fixture(), 0, self.diagnostic)
        self.assertEqual(self.command('verify', '--receipt', self.out), 0, self.diagnostic)
        receipt = self.out/harness.RECEIPT
        payload = harness.parse(receipt.read_bytes())['payload']
        self.assertEqual(harness.verify_a2_payload(payload), 0)
        summary = payload['summary']
        self.assertEqual(summary['false_pass_count'], 0)
        self.assertEqual(summary['constraint_stats'], dict(
            total_constraints=2, reused_1ps=0, audited_full=0, warm_fallback=2,
            audit_mismatches=0, spices_saved=0, endpoint_fail_flips=1, endpoint_pass_flips=1))
        summary['constraint_stats']['endpoint_fail_flips'] = 0
        with self.assertRaisesRegex(ValueError, 'Receipt summary differs'):
            harness.verify_a2_payload(payload)

    def test_reduce_refuses_missing_duplicate_or_tampered_shard(self):
        plan = self.run_jobs()
        job_id = next(iter(plan['jobs']))
        path = self.shards/job_id
        missing = self.root/'missing'
        path.rename(missing)
        self.assertEqual(self.reduce_fixture(), 2)
        self.assertFalse(self.out.exists())
        missing.rename(path)
        duplicate = self.shards/'extra'
        duplicate.mkdir(mode=0o700)
        self.assertEqual(self.reduce_fixture(), 2)
        self.assertFalse(self.out.exists())
        duplicate.rmdir()
        result = path/harness.SHARD_RESULT
        result.write_bytes(result.read_bytes().replace(b'"schema":1', b'"schema":2'))
        self.assertEqual(self.reduce_fixture(), 2)
        self.assertIn('shard digest mismatch', self.diagnostic)
        self.assertFalse(self.out.exists())

    def test_false_pass_shard_and_receipt_fail_with_diagnostics(self):
        def faulty_trial(sim, path, bundle, case, offset, table, **kwargs):
            passed, evidence = self.trial_result(sim, path, bundle, case, offset, table, **kwargs)
            if case.kind == 'setup' and offset >= 8:
                passed = True
            return passed, evidence

        self.trial.side_effect = faulty_trial
        self.assertEqual(self.plan_fixture('--members', '8x2'), 0, self.diagnostic)
        plan = harness.parse(self.plan.read_bytes())['payload']
        setup = harness.sweep.case_path(Path(), self.inventories['8x2']['setup-tt'][0]).stem
        for job_id, job in plan['jobs'].items():
            fails = setup in job['case_ids']
            self.assertEqual(self.run_job(job_id), int(fails), self.diagnostic)
            if fails:
                diagnostics = self.shards/job_id/f'a2-8x2-{setup}'/'0'
                self.assertTrue((diagnostics/'waveform.dat').exists())
                self.assertTrue((diagnostics/'ngspice.log').exists())
        self.assertEqual(self.reduce_fixture(), 1, self.diagnostic)
        self.assertEqual(self.command('verify', '--receipt', self.out), 1, self.diagnostic)
        payload = harness.parse((self.out/harness.RECEIPT).read_bytes())['payload']
        self.assertEqual(payload['summary']['false_pass_count'], 1)

    def test_audit_mismatch_returns_cli_exit_one(self):
        audited_case = self.inventories['8x2']['hold-tt'][0]
        case_id = harness.sweep.case_path(Path(), audited_case).stem
        self.assertTrue(harness.should_audit_constraint(case_id))

        def faulty_trial(sim, path, bundle, case, offset, table, **kwargs):
            passed, evidence = self.trial_result(sim, path, bundle, case, offset, table, **kwargs)
            return passed or (case == audited_case and offset == 8.), evidence

        self.trial.side_effect = faulty_trial
        self.assertEqual(self.plan_fixture('--members', '8x2'), 0, self.diagnostic)
        plan = harness.parse(self.plan.read_bytes())['payload']
        for job_id, job in plan['jobs'].items():
            self.assertEqual(self.run_job(job_id), int(case_id in job['case_ids']), self.diagnostic)
        self.assertEqual(self.reduce_fixture(), 1, self.diagnostic)
        self.assertEqual(self.command('verify', '--receipt', self.out), 1, self.diagnostic)
        payload = harness.parse((self.out/harness.RECEIPT).read_bytes())['payload']
        summary = payload['summary']
        self.assertEqual(summary['constraint_stats']['audit_mismatches'], 1)
        self.assertEqual(summary['false_pass_count'], 1)
        self.assertEqual(summary['band_failures'], [f'8x2/{case_id}/hold_ps'])

    def test_plan_and_reduce_refuse_unsafe_inputs(self):
        self.assertEqual(self.plan_fixture('--audit-fraction', 'nan'), 2)
        self.assertEqual(self.plan_fixture('--audit-fraction', 'inf'), 2)
        self.assertEqual(self.plan_fixture('--corners', 'sf'), 2)
        self.assertFalse(self.plan.parent.exists())
        plan = self.run_jobs()
        path = self.shards/next(iter(plan['jobs']))/harness.SHARD_RESULT
        raw = path.read_bytes()
        for invalid in (b'{"k":true,"k":1}', b'{"a":NaN}', b'{"a":"\xff"}'):
            with self.subTest(invalid=invalid):
                path.write_bytes(invalid)
                self.assertEqual(self.reduce_fixture(), 2)
                self.assertFalse(self.out.exists())
        payload = harness.parse(raw)['payload']
        path.write_bytes(harness.canonical(harness.sealed_document('shard', dict(payload, schema=True))))
        self.assertEqual(self.reduce_fixture(), 2)
        self.assertFalse(self.out.exists())
        path.write_bytes(raw)
        moved = self.root/'moved-result'
        path.rename(moved)
        path.symlink_to(moved)
        self.assertEqual(self.reduce_fixture(), 2)
        self.assertFalse(self.out.exists())
        path.unlink()
        moved.rename(path)
        self.shards.chmod(0o777)
        try:
            self.assertEqual(self.reduce_fixture(), 2)
            self.assertFalse(self.out.exists())
        finally:
            self.shards.chmod(0o700)
        self.assertEqual(self.reduce_fixture(), 0, self.diagnostic)
        before = (self.out/harness.RECEIPT).read_bytes()
        self.assertEqual(self.reduce_fixture(), 2)
        self.assertEqual((self.out/harness.RECEIPT).read_bytes(), before)

    def test_hash_seed_canonical_outputs(self):
        script = """
from tests.test_v30_sram_reduction_equivalence import DistributedA2Tests
from tools import v30_sram_reduction_equivalence as harness

fixture = DistributedA2Tests()
try:
    fixture.setUp()
    plan = fixture.run_jobs()
    assert fixture.reduce_fixture() == 0, fixture.diagnostic
    print(fixture.plan.read_bytes().hex())
    for job_id in sorted(plan['jobs']):
        print((fixture.shards/job_id/harness.SHARD_RESULT).read_bytes().hex())
    print((fixture.out/harness.RECEIPT).read_bytes().hex())
finally:
    fixture.doCleanups()
"""
        results = [subprocess.run([sys.executable, '-B', '-c', script], cwd=harness.ROOT,
                                  env=os.environ | {'PYTHONHASHSEED': seed}, check=True, capture_output=True)
                   for seed in ('1', '42')]
        self.assertEqual(len(results[0].stdout.splitlines()), 8)
        self.assertEqual(results[0].stdout, results[1].stdout)
