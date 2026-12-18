# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify whole-row retention and whole-word checks on a routed SRAM."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from checks.sram.core.check import extract_loads
from checks.sram.core.reference import reference_cdl
from generators.klayout.manifest import executable
from generators.sram.core import loads
from generators.sram.core.layout import Core
from generators.sram.timing.reduce_path import cell_template
from tests.test_v30_sram_reduction_equivalence import bind, fixture, stamps
from tools import sram_reduction_equivalence as harness
from tools.zpdk45_lvs import run_mixed


class ActiveRowRetentionTests(unittest.TestCase):
    def test_distributed_latch_taps_are_canonical(self):
        bundle = fixture('8x2', additional=(
            'Rq0 Q00 rc10_1 9', 'Rq1 Q00 rc10_2 9',
            'Rqb0 QB00 rc10_3 9', 'Rqb1 QB00 rc10_4 9',
        ))
        raw = bundle.circuit
        for label, q, qb in (('Mqdown', b'rc10_1', b'rc10_3'), ('Mqup', b'rc10_2', b'rc10_4'),
                             ('Mqbdown', b'rc10_1', b'rc10_3'), ('Mqbup', b'rc10_2', b'rc10_4')):
            card = bundle.cells[0, 0][label].line.encode('ascii')
            raw = raw.replace(card, card.replace(b'Q00', q).replace(b'QB00', qb))
        template = cell_template(bind(raw, bundle.aliases, bundle.contract), (0, 0))
        pins = {words[0]: tuple(words[1:3]) for words in map(str.split, template.splitlines())
                if words[0].startswith('XM')}
        self.assertEqual(pins['XMqaccess'][0], 'q')
        self.assertEqual(pins['XMqbaccess'][0], 'qb')
        for pull in ('down', 'up'):
            q, qb = pins[f'XMq{pull}']
            self.assertRegex(q, r'^q_wire\d+$')
            self.assertRegex(qb, r'^qb_wire\d+$')
            self.assertEqual(pins[f'XMqb{pull}'], (qb, q))
        self.assertEqual(len(set(pins['XMqdown'] + pins['XMqup'])), 4)

        renamed = bind(raw.replace(b'rc10_1', b'rc99_1'), bundle.aliases, bundle.contract)
        self.assertEqual(cell_template(renamed, (0, 0)), template)
        rewired = bind(raw.replace(b'Rq0 Q00 rc10_1 9', b'Rq0 rc10_2 rc10_1 9'), bundle.aliases, bundle.contract)
        self.assertNotEqual(cell_template(rewired, (0, 0)), template)

    def test_default_and_fault_retain_the_expected_sites(self):
        bundle = fixture('8x4')
        selected = {(row, col) for row in (0, 1, 7) for col in (0, 1)}
        active = {(0, col) for col in range(4)}
        self.assertEqual(harness.retained_cells(bundle, 0, 0), selected | active)
        self.assertEqual(harness.retained_cells(bundle, 0, 0, retain_active_row=False), selected)

        args = bundle, 0, 0, 'tt', stamps(bundle)
        state = (1, 0, 1, 0)
        nominal = harness.reduce_path(*args, opposing_q=state)
        fault = harness.reduce_path(*args, opposing_q=state, retain_active_row=False)
        self.assertNotIn(b'Coff_wl_0_2_0 ', nominal)
        self.assertIn(b'Coff_wl_0_2_0 ', fault)
        self.assertEqual(harness.reduce_path(*args, opposing_q=state, control=harness.UNRETAINED_CONTROL), fault)


class LiveReadbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build = harness.ROOT/'build'
        build.mkdir(exist_ok=True)
        cls.work = Path(cls.enterClassContext(TemporaryDirectory(prefix='sram-readback-', dir=build)))
        cls.probe = harness.Probe('8x4', 'tt', 0, 0, 1)
        contract = harness.resolve_member(harness.MEMBERS[cls.probe.member])
        core = Core(contract)
        layout, reference = cls.work/'core.gds', cls.work/'reference.cdl'
        core.write_gds(layout)
        master = contract.data['master']
        reference.write_text(reference_cdl(master))
        if run_mixed(layout, reference, cls.work/'core.lvsdb', executable('klayout'), master) != 0:
            raise AssertionError('The routed macro must match the independent SRAM reference')
        circuit = loads.Circuit(core)
        request = dict(points=circuit.points, coefficients=loads.cap_coefficients(core),
                       active_layer=[core.tech.layers['active']['gds_layer'], 0],
                       gds=str(layout), pitch=core.array.site.height//4)
        loaded, aliases = circuit.loaded(extract_loads(cls.work, 'nominal', request))
        cls.bundle = bind(loaded.encode('ascii'), aliases, contract)
        model_dir = cls.work/'libs.tech/ngspice'
        model_dir.mkdir(parents=True)
        for name in set(harness.MODELS.values()):
            (model_dir/name).write_bytes((harness.ROOT/'models/lib'/name).read_bytes())
        cls.sim = harness.Simulator(cls.work, cls.work)
        cls.table = harness.measure_stamps(cls.sim, cls.work/'stamps', cls.bundle, 'tt', 27)

    def transistor_sites(self, circuit):
        cards = set(circuit.decode('ascii').splitlines(keepends=True))
        return {site for site, devices in self.bundle.cells.items()
                if all(card.line in cards for card in devices.values())}

    def read_words(self, path, live):
        _, signals, _, ops, rises, widths, *_ = harness.bench(self.bundle, self.probe, None, live)
        wave = harness.sweep.wave_columns(path/'wave.dat', list(dict.fromkeys(signals.values())))
        words = {}
        for i, (mode, _, _) in enumerate(ops):
            if mode != 'read':
                continue
            start = rises[i] + widths[i] + 30
            stop = min(start + 40, rises[i+1] - 30) if i+1 < len(rises) else start + 40
            bits = []
            for pin in self.bundle.contract.port_bits['DOUT']:
                lo, hi = wave.bounds(signals[pin], start, stop)
                bits.append('1' if lo >= harness.SETTLED_HIGH else '0' if hi <= harness.SETTLED_LOW else '?')
            words[i] = ''.join(bits)
        return words

    def test_flat_and_reduced_pairs_read_every_bit(self):
        run = self.work/'pair'
        record = harness.pair_probe(self.sim, run, self.bundle, self.probe, self.table)
        expected_sites = {(row, col) for row in (0, 1, 7) for col in range(4)}
        self.assertEqual(record['retained_cell_count'], len(expected_sites))
        self.assertTrue(record['active_row_retained'])
        self.assertEqual(self.transistor_sites((run/'0/reduced/circuit.spice').read_bytes()), expected_sites)
        for side in ('flat', 'reduced'):
            with self.subTest(side=side):
                self.assertTrue(record['trials'][0][side]['passed'])
                self.assertEqual(self.read_words(run/'0'/side, expected_sites),
                                 {3: '1010', 5: '0101', 6: '1010', 7: '0101'})

    def test_omitting_unprobed_columns_on_other_rows_fails(self):
        bundle, probe = self.bundle, self.probe
        live = harness.retained_cells(bundle, probe.row, probe.col)
        reduced = harness.reduce_path(bundle, probe.row, probe.col, probe.corner, self.table,
                                       opposing_q=(0, 1, 0, 1))
        present = self.transistor_sites(reduced)
        self.assertEqual(present, live)
        self.assertEqual({(row, col) for row in (0, 1, 7) for col in range(4)} - present,
                         {(1, 2), (1, 3), (7, 2), (7, 3)})
        run = self.work/'missing-other-columns'
        result = harness.access_measure(bundle, probe, None, live, reduced, self.sim, run, flat=False)
        self.assertFalse(result['passed'])
        words = self.read_words(run, live)
        for cycle, expected in ((6, '1010'), (7, '0101')):
            with self.subTest(cycle=cycle):
                self.assertTrue(result['readbacks'][str(cycle)]['cell'])
                self.assertEqual(words[cycle][-1], expected[-1])
                self.assertNotEqual(words[cycle], expected)

    def test_planted_active_row_omission_is_detected(self):
        run = self.work/'unretained'
        record = harness.pair_probe(self.sim, run, self.bundle, self.probe, self.table, harness.UNRETAINED_CONTROL)
        self.assertFalse(record['active_row_retained'])
        self.assertEqual(record['retained_cell_count'], 6)
        self.assertTrue(record['trials'][0]['flat']['passed'])
        self.assertFalse(record['trials'][0]['reduced']['passed'])
        self.assertTrue(harness.control_detected(harness.UNRETAINED_CONTROL, [record]))


class AccessEnergyTests(unittest.TestCase):
    def test_phase_energy_limits_apply_even_when_active_energy_passes(self):
        case = harness.sweep.Case('read', 'tt', word=1)
        case_id = harness.sweep.case_path(Path(), case).stem
        for member, phase, observed in (
                ('8x2', None, (124.49, 153.40)),
                ('8x4', 'write', (135.92, 153.33)),
                ('8x4', 'read', (124.49, 164.83))):
            with self.subTest(member=member, phase=phase):
                contract = harness.resolve_member(harness.MEMBERS[member])
                timing = {pin: dict(delay_ps=100., transition_ps=20.) for pin in contract.port_bits['DOUT']}

                def metrics(write, read):
                    return harness.a2_metrics(contract, case, dict(timing=timing, energy_fj=dict(write=write, read=read)))

                row = dict(case_id=case_id, trials=[dict(offset_ps=None, flat=True, reduced=True)],
                           flat=metrics(124.49, 153.40), reduced=metrics(*observed))
                harness.validate_a2_cases([row], [case], harness.AUDIT_FRACTION, member, contract)
                summary = harness.a2_summary({member: dict(comparisons=[row])})
                energy = {r['metric']: r for r in summary['residuals'] if r['metric'].endswith('_energy_fj')}
                self.assertEqual(set(energy), {'active_energy_fj', 'write_energy_fj', 'read_energy_fj'})
                self.assertTrue(energy['active_energy_fj']['passed'])
                self.assertEqual(summary['status'], int(phase is not None))
                self.assertEqual(summary['band_failures'], [] if phase is None else [f'{member}/{case_id}/{phase}_energy_fj'])

    def test_projects_a_single_available_phase(self):
        contract = harness.resolve_member(harness.MEMBERS['8x4'])
        case = harness.sweep.Case('read', 'tt', word=1)
        self.assertEqual(harness.a2_metrics(contract, case, {'energy_fj': {'read': 150.}}),
                         {'active_energy_fj': 150., 'read_energy_fj': 150.})
