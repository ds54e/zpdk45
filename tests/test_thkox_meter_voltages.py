# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the loaded reader with finite faults across terminal ammeters."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from generators.klayout.release import ROOT, kit_version


IO_SELECTED = kit_version() >= (1, 2)
if IO_SELECTED:
    from checks.models.thkox import criteria, loaded, loaded_bench as fixture
    from models.fit.thkox import inputs


@unittest.skipUnless(IO_SELECTED, 'Terminal ammeters require the 1.2 IO devices')
class MeterVoltageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.contracts = {p: inputs.contract(p) for p in 'np'}

    def setUp(self):
        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        self.work = Path(self.enterContext(TemporaryDirectory(dir=build)))

    def point(self, circuit, voltages, currents):
        point = {f'v({node})': float(voltage) for node, voltage in voltages.items()}
        for group in circuit.banks.values():
            for pin, net in zip(group.pins.values(), group.nets, strict=True):
                point[f'v({pin})'] = point[f'v({net})']
        point.update({f'i({branch})': currents.get(branch, 0.0) for branch in circuit.branches})
        self.assertEqual(set(point), {'v(0)', *circuit.vectors()})
        return point

    def output_point(self, circuit, drive):
        voltages = {'0': 0, 'raw': 1.8, 'celsius': 27, 'core': 1, 'drive': drive,
                    'complement': 1 - drive, 'arm': .85, 'ref_n': .55, 'ref_p': 1.25,
                    'sink': .5, 'feed': 1.3}
        high, low = ('minus', 'plus') if drive else ('plus', 'minus')
        for side, values in [(high, (1.7, .01, 1.01, 1.00, .99, .98)),
                             (low, (.1, 1.79, .62, .63, .64, .65))]:
            for node, voltage in zip(('latch', 'buffer', 'pad', 'land', 'line', 'clk'), values, strict=True):
                voltages[f'{node}_{side}'] = voltage
        return self.point(circuit, voltages, {'vraw': -.004})

    def write_table(self, circuit, label, scale, axis, points):
        vectors = circuit.vectors()
        lines = [' '.join([scale, *vectors])]
        for coordinate, point in zip(axis, points, strict=True):
            lines.append(' '.join(map(str, [coordinate, *(point[key] for key in vectors)])))
        path = self.work / f'{label}.dat'
        path.write_text('\n'.join(lines) + '\n')
        return path

    def read(self, circuit, analyses, state, *, log=''):
        audit = loaded.Audit()
        points = list(loaded.score_receipt(circuit, analyses, self.work, 0, log, audit, state))
        return points, audit.failures

    def assert_meter_failure(self, failures, state, label, index, bank, terminal, pin, net, pin_v, net_v):
        diagnostic = (f'{label}[{index}]: {bank}.{terminal.upper()} meter voltage mismatch: '
                      f'private {pin}={pin_v} V, external {net}={net_v} V')
        self.assertEqual(failures, [dict(rule='observations', state=f'{state}/{label}', device='fixture',
                                         measured=diagnostic, residual=None)])

    def test_every_output_bank_terminal(self):
        for drive in (0, 1):
            with self.subTest(drive=drive):
                circuit = fixture.output_circuit([], self.contracts, drive)
                state = f'drive={drive}'
                point = self.output_point(circuit, drive)
                self.assertEqual(circuit.banks['latch_n_plus'].nets, ('latch_plus', 'drive', '0', '0'))
                self.assertEqual(circuit.banks['ref_p'].nets, ('ref_p', 'ref_p', 'raw', 'raw'))
                self.assertEqual(len({point[f'v(steer_n_plus_{pin})'] for pin in 'dgsb'}), 4)
                self.write_table(circuit, 'op', 'v(celsius)', [point['v(celsius)']], [point])
                self.assertEqual(self.read(circuit, loaded.OP, state), ([('op', [point])], []))

                detected = set()
                cases = [(bank.name, terminal, f'v({bank.name}_{terminal})', f'v({net})')
                         for bank in circuit.banks.values()
                         for terminal, net in zip('dgsb', bank.nets, strict=True)]
                for bank, terminal, pin, net in cases:
                    with self.subTest(bank=bank, terminal=terminal, net=net):
                        voltage = point[pin]
                        offset = .025 if voltage < .9 else -.025
                        changed = round(voltage + offset, 12)
                        if (bank, terminal) == ('latch_n_plus', 'g'):
                            self.assertEqual((point[net], changed), ((0.0, .025), (1.0, .975))[drive])
                        self.write_table(circuit, 'op', 'v(celsius)', [point['v(celsius)']],
                                         [{**point, pin: changed}])
                        received, failures = self.read(circuit, loaded.OP, state)
                        self.assertEqual([label for label, _ in received], [], 'bad output table yielded points')
                        self.assert_meter_failure(failures, state, 'op', 0, bank, terminal,
                                                  pin, net, changed, point[net])
                        detected.add((bank, terminal))
                self.assertEqual(len(detected), 64)

    def test_external_gate_fault_rejects_a_whole_reverse_table(self):
        ranges = loaded.read_range(ROOT / loaded.DECLARATION, self.contracts)['devices']
        for polarity, contract in self.contracts.items():
            with self.subTest(polarity=polarity):
                target, _, _ = inputs.frozen(polarity)
                direction = criteria.fit_rows(json.loads(inputs.verified(polarity)[target]))[1]['condition']
                bounds = ranges[contract['name']]
                reverse = fixture.reverse_axis(bounds)
                width, length = fixture.loaded_geometry(contract)
                circuit, analyses = fixture.transfer_circuit([], contract, width, length, direction, bounds, reverse)
                analyses = analyses[1:3]
                sign = fixture.sign(contract)
                raw = criteria.number(contract['bench']['supply_V'])
                body = 0 if polarity == 'n' else raw
                step = sign * criteria.number(direction['gate_step_magnitude_V'])
                drain = criteria.number(direction['VDS_V'])
                expected = []
                for (label, _, count), vsb in zip(analyses, reverse[1:3], strict=True):
                    source = body + vsb
                    axis = [i * step for i in range(count)]
                    points = [self.point(circuit, {'0': 0, 'raw': raw, 'celsius': contract['bench']['temperature_C'],
                                                   'source': source, 'drain': source + drain, 'gate': source + gate},
                                         {'vdut_d': sign * i * 1e-6, 'vdut_s': -sign * i * 1e-6})
                              for i, gate in enumerate(axis)]
                    self.write_table(circuit, label, 'v-sweep', axis, points)
                    expected.append((label, points))
                state = contract['name']
                self.assertEqual(self.read(circuit, analyses, state), (expected, []))

                label, points = expected[0]
                path = self.work / f'{label}.dat'
                clean = path.read_text()
                header, *rows = clean.splitlines()
                column = header.split().index('v(gate)')
                sample = 10
                fields = rows[sample].split()
                changed = round(float(fields[column]) + sign * .025, 12)
                fields[column] = str(changed)
                rows[sample] = ' '.join(fields)
                path.write_text('\n'.join([header, *rows]) + '\n')

                received, failures = self.read(circuit, analyses, state)
                self.assertEqual([name for name, _ in received], [expected[1][0]],
                                 'bad reverse table yielded points or prevented the clean analysis')
                self.assertEqual(received, expected[1:])
                self.assert_meter_failure(failures, state, label, sample, 'dut', 'g',
                                          'v(dut_g)', 'v(gate)', points[sample]['v(dut_g)'], changed)
                path.write_text(clean)
                self.assertEqual(self.read(circuit, analyses, state), (expected, []))
