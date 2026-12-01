# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the installed AC checker and its controls without ngspice."""
from collections import Counter
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.models.thkox import ac_controls, ac_criteria, ac_installed, ac_replay, loaded
from generators.klayout import release


def centered_row(reference):
    cdb = float(reference['targets']['Cdb'])
    return dict(values={name: float(value) for name, value in reference['targets'].items()},
                Cdb_definition=ac_installed.JUNCTION,
                diagnostics=dict(on_B_from_D_F=cdb, off_B_from_D_F=cdb))


class InstalledACTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.points, cls.references = ac_installed.inventory(ac_installed.ROOT)

    def group(self, key):
        references = {k: row for k, row in self.references.items() if k[1][:-1] == key[1][:-1]}
        return references, {k: centered_row(row) for k, row in references.items()}

    def test_full_frozen_inventory_and_release_ownership(self):
        counts = Counter((t, key.wrapper[0]) for t, key in self.points)
        self.assertEqual(counts, {(t, p): 1920 for p in 'np' for t in (25, 27)})
        self.assertEqual(self.points.keys(), self.references.keys())
        self.assertEqual({point.use for point in self.points.values()}, {'fit', 'holdout', 'nominal', 'check'})
        self.assertEqual({key.W_nm for _, key in self.points}, {1000, 1010, Decimal('1107.5'), 1250})
        ownership = release.checkout_ownership()
        for path in ('checks/models/thkox/ac_installed.py', 'checks/models/thkox/ac_controls.py',
                     'tests/test_thkox_ac_installed.py'):
            self.assertFalse(ownership.includes(path, (1, 2)))
            self.assertTrue(ownership.includes(path, (1, 3)))

    def test_omitted_row_requires_independent_row_set_guard(self):
        references, rows = self.group(next(iter(self.references)))
        dropped = [(key, row) for key, row in rows.items() if key[0] == 27 or key[1].frequency_Hz != 300000]
        self.assertEqual(ac_controls.omission(references, dropped)['detected'], 1)
        with patch.object(ac_installed, 'row_set_errors', return_value=[]):
            with self.assertRaisesRegex(AssertionError, 'expected KEY.missing'):
                ac_controls.omission(references, dropped)
        self.assertFalse(ac_installed.score(references, rows.items())[2])

    def test_duplicate_foreign_and_nonfinite_samples(self):
        references, rows = self.group(next(iter(self.references)))
        key = next(iter(rows))
        t, point = key
        extra = (t, point._replace(frequency_Hz=101000))
        failures = ac_installed.score(references, [*rows.items(), (key, rows[key]), (extra, rows[key])])[2]
        self.assertCountEqual([item['reason'] for item in failures], ['KEY.duplicate', 'KEY.foreign'])
        bad = ac_controls.changed_value(rows[key], 'gds', float('inf'))
        self.assertRegex(ac_installed.row_errors(key, references[key], bad)[0]['reason'], 'nonfinite')

    def test_each_observable_uses_its_own_exact_band(self):
        for polarity in 'np':
            key = next(k for k in self.references if k[1].wrapper.startswith(polarity))
            reference = self.references[key]
            row = centered_row(reference)
            for name in ac_installed.NAMES:
                lo, hi = ac_criteria.band(name, reference['targets'][name])
                for value in (lo, hi):
                    with self.subTest(key=key, name=name, at_edge=value):
                        edge = ac_controls.changed_value(row, name, value)
                        self.assertFalse(ac_installed.row_errors(key, reference, edge))
                fault = ac_controls.changed_value(row, name, hi + (hi - lo))
                failures = ac_installed.row_errors(key, reference, fault)
                self.assertEqual([item['observable'] for item in failures], [name])
            row['Cdb_definition'] = 'D<-B'
            self.assertEqual(ac_installed.row_errors(key, reference, row)[0]['reason'], 'Cdb.definition')

    def test_off_state_cdb_band_and_saturation_witness_are_enforced(self):
        key, reference = next((key, row) for key, row in self.references.items() if row['regime'] == 'saturation')
        row = centered_row(reference)
        self.assertFalse(ac_installed.row_errors(key, reference, row))
        lo, hi = ac_criteria.band('Cdb', reference['targets']['Cdb'])
        excessive = hi + (hi - lo)
        row['diagnostics'].update(off_B_from_D_F=excessive, on_B_from_D_F=excessive)
        failures = ac_installed.row_errors(key, reference, row)
        self.assertEqual([item['observable'] for item in failures], ['Cdb.off_B_from_D'])

        row['diagnostics']['off_B_from_D_F'] = row['values']['Cdb']
        failures = ac_installed.row_errors(key, reference, row)
        self.assertEqual([item['observable'] for item in failures], ['saturation_Cdb_difference'])

    def test_known_temperature_limit_is_narrow_and_two_sided(self):
        listed = {(label, name) for member in ac_replay.HOLDOUT_LIMITS.values() for label, name in member}
        self.assertEqual(len(listed), 18)
        covered = set()
        for key in self.references:
            label = ac_replay.key_id(*key)
            if (label, 'temperature difference gds') in listed:
                covered.add(label)
                self.assertEqual(
                    ac_installed.known_limit(dict(id=label, observable='temperature difference gds')), 1.05)
                for name in ('gds', 'temperature difference gm', 'frequency spread gds'):
                    self.assertEqual(ac_installed.known_limit(dict(id=label, observable=name)), 1.0)
        self.assertEqual(covered, {label for label, _ in listed})
        known = next(key for key in self.references if (ac_replay.key_id(*key), 'temperature difference gds') in listed)
        unknown = next(key for key in self.references if key[0] == 27 and key[1].total_uA == 3000
                       and (ac_replay.key_id(*key), 'temperature difference gds') not in listed)
        for key, excessive in ((known, 1.051), (unknown, 1.001)):
            references, rows = self.group(key)
            for residual in (excessive, -excessive):
                with self.subTest(key=key, residual=residual):
                    self.assertEqual(ac_controls.temperature_fault(references, rows, key, residual)['detected'], 3)
        references, rows = self.group(known)
        for sign in (-1, 1):
            altered = []
            for key, row in rows.items():
                target = row['values']['gds']
                peak = max(target, rows[25, key[1]]['values']['gds'])
                shifted = target + sign * 1.04 * peak * ac_criteria.TEMPERATURE_RELATIVE
                altered.append((key, ac_controls.changed_value(row, 'gds', shifted) if key[0] == 27 else row))
            _, _, errors, limits = ac_installed.score(references, altered)
            self.assertFalse(errors)
            self.assertEqual(len(limits), 3)
            for item in limits:
                self.assertAlmostEqual(item['signed_residual'], sign * 1.04)

    def test_complex_drive_and_frequency_readback(self):
        with TemporaryDirectory() as directory:
            work = Path(directory)
            phase = complex(0.8660254037844386, 0.5)
            amps = complex(3e-6, 5e-9)
            values = [amps*phase, -amps*phase, 0j, 0j, 0j, phase, 0j, 0j, 0j, 0j]
            line = ' '.join(str(part) for value in values for part in (value.real, value.imag))
            path = work/'drain.dat'
            path.write_text(f'100000 {line}\n')
            measured = ac_installed.responses(work, 'drain', 'D', (100000,))[100000]
            self.assertAlmostEqual(measured['device'].real, amps.real, places=19)
            self.assertAlmostEqual(measured['device'].imag, amps.imag, places=19)
            self.assertEqual(measured['loaded'], measured['device'])
            with self.assertRaisesRegex(ValueError, 'FREQUENCY.vector'):
                ac_installed.responses(work, 'drain', 'D', (300000,))
            with self.assertRaisesRegex(ValueError, 'AC.clamp'):
                ac_installed.responses(work, 'drain', 'G', (100000,))
            path.write_text(f'100000 {line.replace("0.0", "nan", 1)}\n')
            with self.assertRaisesRegex(ValueError, 'invalid vector row'):
                ac_installed.responses(work, 'drain', 'D', (100000,))

    def test_parallel_count_and_tied_circuit_topology(self):
        point = next(p for p in self.points.values() if p.N > 1 and p.comparison_key.body == 'tied')
        deck = ac_installed.bank_deck(Path('installed.lib'), point, (100000,), 0.6)
        self.assertEqual(ac_installed.bank_count(deck, point, tied=True), point.N)
        self.assertEqual(ac_installed.bank_count(deck, point, tied=False), point.N)
        prefix = f'Xtbank_{point.N} '
        with self.assertRaisesRegex(ValueError, 'BANK.count'):
            ac_installed.bank_count([line for line in deck if not line.startswith(prefix)], point, tied=True)
        broken = [line.replace('tsi tsi', 'tsi bi') if line.startswith(prefix) else line for line in deck]
        with self.assertRaisesRegex(ValueError, 'BANK.topology'):
            ac_installed.bank_count(broken, point, tied=True)

    def test_release_selected_loaded_dc_reach(self):
        for selected, wanted in ((False, {'n': .509, 'p': -.501}), (True, {'n': .582, 'p': -.542})):
            expected = loaded.expected_vsb_reach(selected)
            self.assertEqual(expected, wanted)
            contracts = {p: {'name': p} for p in 'np'}
            states = [dict(devices={p: dict(model=p, VSB_V=v) for p, v in wanted.items()})]
            audit = loaded.Audit()
            self.assertEqual(loaded.check_output_reach(audit, states, contracts, expected), wanted)
            self.assertFalse(audit.failures)
            states[0]['devices']['n']['VSB_V'] += .002
            loaded.check_output_reach(audit, states, contracts, expected)
            self.assertEqual([failure['rule'] for failure in audit.failures], ['loaded_vsb_reach'])
