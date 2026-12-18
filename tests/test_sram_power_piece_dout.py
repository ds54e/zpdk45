# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify SRAM power-piece outputs on routed ngspice transients."""
from dataclasses import asdict, replace
import json
from math import copysign
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from checks.mixed.check import NGSPICE_TIMEOUT_S
from checks.sram.core.check import extract_loads
from checks.sram.core.reference import reference_cdl
from checks.sram.timing.replay import _installed_constraint
from generators.klayout.manifest import executable
from generators.sram.contract import _load_contract, load_contract, resolve_member
from generators.sram.core import loads
from generators.sram.core.layout import Core
from generators.sram.timing import liberty, power
from generators.sram.timing.stimulus import _spice_nodes
from generators.sram.timing.sweep import Case, GRID, MODEL_FILES, canonical, digest, integral, ngspice
from tools import zpdk45_lvs


ROOT = Path(__file__).resolve().parents[1]
READ = power.PowerCase('training', 'tt', 'read', 'cycling', 20, 2.)
HELD = replace(READ, history='held')
WRITE = power.PowerCase('training', 'tt', 'write', 'cycling', 20, 2.)
STANDBY = power.PowerCase('standby', 'tt', 'idle', 'stopped', 20., 2.)
SENSE_LOAD = b'Ctest SENSE VSS 1p\n'


def routed_inputs(contract, work):
    master = contract.data['master']
    core = Core(contract)
    circuit = loads.Circuit(core)
    work.mkdir()
    gds = work / 'core.gds'
    core.write_gds(gds)
    reference = work / 'reference.cdl'
    reference.write_text(reference_cdl(master), encoding='ascii')
    if zpdk45_lvs.run_mixed(gds, reference, work / 'core.lvsdb', executable('klayout'), master):
        raise AssertionError(f'{master} routed LVS failed')
    request = dict(points=circuit.points, coefficients=loads.cap_coefficients(core),
                   active_layer=[core.tech.layers['active']['gds_layer'], 0],
                   gds=str(gds), pitch=core.array.site.height // 4)
    loaded, _ = circuit.loaded(extract_loads(work, 'nominal', request))
    data = loaded.encode('ascii')
    rc = canonical(dict(contract_sha256=contract.sha256, files={'loaded.spice': digest(data)}))
    models = {name: (ROOT / 'models' / 'lib' / name).read_bytes() for name in set(MODEL_FILES.values())}
    binary = Path(executable('ngspice')).read_bytes()
    return power.PowerInputs(data, rc, models, '44.2', digest(binary))


def run_fault(contract, case, inputs, work, fault):
    deck, _ = power.power_deck(contract, case)
    end = f'.ends {contract.data["master"]}\n'.encode('ascii')
    if inputs.circuit.count(end) != 1:
        raise AssertionError('Expected one routed macro subcircuit ending')
    work.mkdir()
    (work / 'power.cir').write_bytes(deck.encode('ascii'))
    (work / 'circuit.cdl').write_bytes(inputs.circuit.replace(end, fault + end))
    model = MODEL_FILES[case.corner]
    (work / model).write_bytes(inputs.models[model])
    ngspice(work, 'power.cir', timeout=NGSPICE_TIMEOUT_S)
    return work / 'waveform.dat'


def output_pulse(rail, start_ps):
    return (f'Vtest fault_ctl VSS PULSE(0 1 {start_ps}p 5p 5p 150p 50n)\n'
            f'Stest DOUT[1] {rail} fault_ctl VSS test_switch\n'
            '.model test_switch sw(ron=15 roff=1e14 vt=0.5 vh=0.05)\n').encode('ascii')


def words_and_edges(contract, plan, raw):
    nodes = _spice_nodes(contract)
    pins = [f'v({nodes[pin]})' for pin in reversed(contract.port_bits['DOUT'])]
    # Each control runs at TT (1 V). A word is correct only when every bit
    # stays at its expected rail throughout the readback window.
    readbacks = []
    for stop, _, expected in plan.readbacks:
        bounds = [raw.bounds(pin, stop - 80., stop) for pin in pins]
        readbacks.append(all(lo >= .9 if expected & (1 << bit) else hi <= .1
                             for bit, (lo, hi) in enumerate(bounds)))
    edges = []
    for pin in pins:
        levels = [value >= .5 for _, value in raw.window(pin, *plan.window_ps)]
        edges.append(sum(a != b for a, b in zip(levels, levels[1:])))
    return sum(readbacks), tuple(edges)


class SramPowerPieceDout(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        work = tempfile.TemporaryDirectory(prefix='sram-power-dout-', dir=build)
        cls.addClassCleanup(work.cleanup)
        cls.work = Path(work.name)
        cls.contract = resolve_member('ZPDK45_SRAM_4X2')
        cls.inputs = routed_inputs(cls.contract, cls.work / 'routed')
        inventory = power.power_inventory(cls.contract)
        cls.frozen = power.freeze_power_inventory(cls.contract, inventory, cls.inputs)

    def key(self, case):
        pieces = self.frozen['shards'][case.shard]['pieces']
        return next(key for key in pieces.values() if key['case'] == asdict(case))

    def stock(self, case):
        key = self.key(case)
        plan = power.power_schedule(self.contract, case)
        _, signals = power.power_deck(self.contract, case)
        voltage = key['pvt']['voltage']
        work = self.work / f'{case.mode}-{case.history}'
        receipt = power.run_power_piece(self.contract, case, self.inputs, key, work)
        path = work / 'waveform.dat'
        raw = power._scheduled_power_waveform(self.contract, plan, signals, voltage, path.read_bytes())
        result = power.integrate_power_piece(self.contract, case, self.inputs, key, path, receipt=receipt)
        # Compare with direct integration of the original time and current
        # samples, the calculation used before output checking.
        original = -1000 * voltage * integral(raw.window('i(vsupply)', *plan.window_ps))
        self.assertEqual(result['supply_fj'], original)
        return plan, raw, result, path

    def test_stock_cycling_read(self):
        plan, raw, result, path = self.stock(READ)
        self.assertEqual(words_and_edges(self.contract, plan, raw), (8, (2, 2)))
        self.assertAlmostEqual(result['supply_fj'], 212.83, places=2)

        _, signals = power.power_deck(self.contract, READ)
        voltage = self.key(READ)['pvt']['voltage']
        data = path.read_bytes()
        stop, row, word = plan.readbacks[0]
        wrong_word = replace(plan, readbacks=((stop, row, word ^ 2),))
        with self.assertRaisesRegex(ValueError, r'DOUT\[1\].*failed settled readback'):
            power._scheduled_power_waveform(self.contract, wrong_word, signals, voltage, data)
        excess_edges = replace(plan, dout_activity=(plan.dout_activity[0], power.Counts(0, 0)))
        with self.assertRaisesRegex(ValueError, r'DOUT\[1\].*transitions differ'):
            power._scheduled_power_waveform(self.contract, excess_edges, signals, voltage, data)

    def assert_rejected(self, case, plan, path, diagnostic):
        key = self.key(case)
        _, signals = power.power_deck(self.contract, case)
        data = path.read_bytes()
        with self.assertRaisesRegex(ValueError, diagnostic):
            power._scheduled_power_waveform(self.contract, plan, signals, key['pvt']['voltage'], data)
        # A matching piece ID and waveform hash must still reach the output check.
        receipt = dict(piece_id=digest(canonical(key)), waveform_sha256=digest(data))
        with self.assertRaisesRegex(ValueError, diagnostic):
            power.integrate_power_piece(self.contract, case, self.inputs, key, path, receipt=receipt)
        return power._power_waveform(data, signals)

    def test_sense_load_refused(self):
        plan = power.power_schedule(self.contract, READ)
        _, signals = power.power_deck(self.contract, READ)
        voltage = self.key(READ)['pvt']['voltage']
        path = run_fault(self.contract, READ, self.inputs, self.work / 'sense-fault', SENSE_LOAD)
        raw = self.assert_rejected(READ, plan, path, 'DOUT.*failed settled readback')
        self.assertEqual(words_and_edges(self.contract, plan, raw), (0, (0, 0)))
        nodes = _spice_nodes(self.contract)
        for pin in self.contract.port_bits['DOUT']:
            self.assertGreaterEqual(raw.bounds(f'v({nodes[pin]})', *plan.window_ps)[0], .9 * voltage)

        # Expect the observed stuck word at every readback to isolate the
        # missing transitions on the same simulator output.
        transitions_only = replace(plan, initial_words=(3,) * len(plan.initial_words),
                                   readbacks=tuple((stop, row, 3) for stop, row, _ in plan.readbacks))
        with self.assertRaisesRegex(ValueError, 'DOUT.*transitions differ'):
            power._scheduled_power_waveform(self.contract, transitions_only, signals, voltage, path.read_bytes())

    def test_held_read_refuses_output_pulse(self):
        plan, raw, result, _ = self.stock(HELD)
        self.assertEqual(words_and_edges(self.contract, plan, raw), (8, (0, 0)))
        self.assertAlmostEqual(result['supply_fj'], 161.45, places=2)
        path = run_fault(self.contract, HELD, self.inputs, self.work / 'held-pulse', output_pulse('VDD', 18500))
        raw = self.assert_rejected(HELD, plan, path, r'DOUT\[1\].*transitions differ')
        self.assertEqual(words_and_edges(self.contract, plan, raw), (8, (0, 2)))

    def test_first_warmup_read_refused(self):
        plan = power.power_schedule(self.contract, READ)
        fault = output_pulse('VSS', 15880)
        path = run_fault(self.contract, READ, self.inputs, self.work / 'warmup-pulse', fault)
        raw = self.assert_rejected(READ, plan, path, r'DOUT\[1\].*failed settled readback for row 3 at 16000 ps')
        self.assertEqual(words_and_edges(self.contract, plan, raw), (8, (2, 2)))
        train = replace(plan, readbacks=((16000., 3, 2), (17600., 0, 1), (19200., 3, 2), (20800., 0, 1)))
        self.assertEqual(words_and_edges(self.contract, train, raw), (3, (2, 2)))

    def test_stock_standby_and_write(self):
        for case, expected_readbacks in ((STANDBY, 4), (WRITE, 8)):
            with self.subTest(case=case):
                plan, raw, _, _ = self.stock(case)
                self.assertEqual(words_and_edges(self.contract, plan, raw), (expected_readbacks, (0, 0)))


class PowerWaveformInputs(unittest.TestCase):
    def test_rejects_missing_nonfinite_and_nonincreasing_samples(self):
        header = b'time v(dout)\n'
        for rows in (b'', b'0 0\n', b'0 0\n1e-12 NaN\n', b'0 0\n1e-12 Inf\n',
                     b'0 0\nInf 1\n', b'0 0\n0 1\n', b'0 0\n2e-12 1\n1e-12 0\n'):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                power._power_waveform(header + rows, ['v(dout)'])


class ReplayConstraintLookup(unittest.TestCase):
    def test_resolves_contract_predicates_and_sample_edge(self):
        rising = load_contract()
        data = json.loads(rising.raw)
        data['sample']['edge'] = 'falling'
        timing = data['timing']
        timing['input_check_types'] = ['setup_falling', 'hold_falling']
        for arc in timing['propagation']:
            arc['type'] = 'falling_edge'
        falling = _load_contract(json.dumps(data).encode())
        for contract in (rising, falling):
            arcs = liberty.arc_tables(contract)
            edge = contract.data['sample']['edge']
            for pin, mode, when in (('WE', 'selected', 'CS'), ('CS', 'read', ''), ('CS', 'write', ''),
                                    ('A[1]', 'read', 'CS & !WE'), ('DIN[0]', 'write', 'CS & WE')):
                for kind, direction in (('setup', 'rise'), ('hold', 'fall')):
                    with self.subTest(edge=edge, pin=pin, mode=mode, kind=kind):
                        case = Case(kind, 'tt', pin=pin, mode=mode, direction=direction)
                        arc = liberty.Arc(pin, 'CLK', f'{kind}_{edge}', when)
                        table = f'{direction}_constraint'
                        self.assertIn(table, arcs[arc])
                        bounds = (.01, .02)
                        records = tuple(SimpleNamespace(tables={arc: {table: ((value,),)}})
                                        for value in bounds)
                        self.assertEqual(_installed_constraint(records, contract, case), bounds)

    def test_rejects_unknown_pin_or_mode(self):
        contract = load_contract()
        for pin, mode in (('unknown', 'read'), ('WE', 'unknown'), ('CS', 'idle'), ('DIN[0]', 'read')):
            with self.subTest(pin=pin, mode=mode), self.assertRaisesRegex(ValueError, 'no matching input check'):
                _installed_constraint((), contract, Case('setup', 'tt', pin=pin, mode=mode, direction='rise'))


class PowerEnergyValidation(unittest.TestCase):
    def test_decomposition_accepts_zero_and_rejects_negative_internal_energy(self):
        self.assertEqual(power.decompose(10.0, 6.0, 4.0).internal_fj, 0.0)
        self.assertEqual(power.decompose(10.0, 4.0, 3.0).internal_fj, 3.0)
        with self.assertRaisesRegex(ValueError, 'nonnegative internal energy'):
            power.decompose(10.0, 8.0, 5.0)

    def test_power_view_rejects_negative_rise_and_fall_tables(self):
        contract = load_contract()
        scalar = ((.01,),)
        propagation = tuple((.01,) * len(GRID.loads_ff) for _ in GRID.slews_ps)
        timing_tables = {arc: {kind: scalar if kind.endswith('_constraint') else propagation for kind in kinds}
                         for arc, kinds in liberty.arc_tables(contract).items()}
        limits = dict.fromkeys(contract.data['timing']['clock_limits'], 1.0)
        caps = {pin: (.004, .004) for port in contract.data['ports_in_order'] if port['direction'] == 'input'
                for pin in contract.port_bits[port['name']]}
        record = liberty.Measurements('tt', timing_tables, limits, caps, .1)
        name = liberty.library_name(contract, 'tt', 'max') + '.lib'
        timing = liberty.emit_release_pair(record, record, contract=contract)[name].encode('ascii')
        edges = power.EdgeEnergy((0.0, 3.0), (0.0, 5.0))
        table = power.ClockPower((2., 20.), dict.fromkeys(power.MODE_LEVELS, edges))
        valid = power.emit_power_view(timing, 'tt', table, .1, contract=contract)
        self.assertEqual(power.read_power_view(valid, timing, 'tt', contract=contract).clock_power, table)
        before_idle, idle_marker, idle = valid.partition('when : "!CS";')
        self.assertTrue(idle_marker)
        for edge, energy in (('rise', '0.0030'), ('fall', '0.0050')):
            with self.subTest(edge=edge):
                for value in (-3.0, float('nan'), float('inf'), True):
                    invalid = replace(edges, **{f'{edge}_fj': (0.0, value)})
                    bad_table = replace(table, modes=table.modes | {'read': invalid})
                    with self.subTest(value=value), self.assertRaises(ValueError):
                        power.emit_power_view(timing, 'tt', bad_table, .1, contract=contract)
                tampered = valid.replace(energy, '-' + energy, 1)
                self.assertNotEqual(tampered, valid)
                with self.assertRaisesRegex(ValueError, 'nonnegative internal energy'):
                    power.read_power_view(tampered, timing, 'tt', contract=contract)
                self.assertIn(energy, idle)
                for negative in ('-1e-327', '-1e-400'):
                    tampered = before_idle + idle_marker + idle.replace(energy, negative, 1)
                    with self.subTest(negative=negative), self.assertRaisesRegex(ValueError, 'nonnegative internal energy'):
                        power.read_power_view(tampered, timing, 'tt', contract=contract)
                signed_zero = before_idle + idle_marker + idle.replace(energy, '-0.0000', 1)
                parsed = power.read_power_view(signed_zero, timing, 'tt', contract=contract).clock_power
                zero = getattr(parsed.modes['idle'], f'{edge}_fj')[1]
                self.assertEqual(zero, 0.0)
                self.assertEqual(copysign(1.0, zero), -1.0)
